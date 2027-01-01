import local_settings as machine
from pathlib import Path
import io, json, math, os, sqlite3, threading, uuid, time, wave
from contextlib import contextmanager
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, JSONResponse
from pydantic import BaseModel
import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
AUDIO = DATA / "audio"
AUDIO.mkdir(exist_ok=True)
ORIGINAL = DATA / "originals"
ORIGINAL.mkdir(exist_ok=True)
DB = DATA / "voicedesk.sqlite"
MODEL_ID = "itazap/MOSS-Transcribe-Diarize-HF"
DEFAULT_MODEL = ("Qwen/Qwen3-ASR-1.7B" if (machine.MODELS/"qwen17"/"READY.txt").is_file()
                 and (not (machine.MODELS/"moss"/"model.safetensors").is_file() or
                      os.getenv("VOICEDESK_OSS_CPU") == "1") else MODEL_ID)
SUPPORTED_MODELS = [MODEL_ID, "Qwen/Qwen3-ASR-1.7B", "Qwen/Qwen3-ASR-0.6B"]
MODEL_PATH = machine.MODELS / "moss"
# Explicit activation follows a successful local quality/speed benchmark. Never
# silently load a second GPU model while the WSL service is resident.
GPU_BENCHMARK_FLAG = DATA / "gpu-benchmark.flag"
from task_control import history_vllm_reserved
import local_import_queue as local_queue
ACCEL_CONFIG_PATH = DATA / "accel-backend.json"
ACCEL_CONFIG = json.loads(ACCEL_CONFIG_PATH.read_text(encoding="utf-8-sig")) if ACCEL_CONFIG_PATH.exists() else {}
ACCEL_ENABLED = ACCEL_CONFIG.get("backend") == "sglang-dflash"
if ACCEL_ENABLED:
    os.environ["VOICEDESK_OSS_ACCEL_TRANSPORT"] = ACCEL_CONFIG.get("transport", "http")

SPEAKER_PATH = machine.MODELS / "official" / "campplus-zh-en-16k-advanced.onnx"
os.environ["HF_HOME"] = str(DATA / "hf")
MAX_SECONDS = 1800

@contextmanager
def db():
    c = sqlite3.connect(DB, timeout=20)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()

with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS recordings(id TEXT PRIMARY KEY,title TEXT NOT NULL,created REAL,duration REAL,status TEXT NOT NULL,engine TEXT,error TEXT);
    CREATE TABLE IF NOT EXISTS segments(id INTEGER PRIMARY KEY,recording_id TEXT NOT NULL,start REAL,end REAL,speaker TEXT,text TEXT,confirmed_name TEXT);
    CREATE TABLE IF NOT EXISTS profiles(name TEXT PRIMARY KEY,created REAL);
    CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY,name TEXT NOT NULL,embedding TEXT NOT NULL,created REAL);
    """)
    local_queue.ensure_table(c)

def decode_audio(data: bytes):
    try:
        a, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
        x = a.mean(axis=1)
    except Exception:
        import av
        with av.open(io.BytesIO(data)) as container:
            rs = av.AudioResampler(format="fltp", layout="mono", rate=16000)
            chunks = []
            for frame in container.decode(audio=0):
                for processed in rs.resample(frame):
                    chunks.append(processed.to_ndarray().reshape(-1))
            for processed in rs.resample(None):
                chunks.append(processed.to_ndarray().reshape(-1))
            if not chunks:
                raise ValueError("音频中没有可读取的采样")
            x = np.concatenate(chunks).astype(np.float32)
            sr = 16000
    if not len(x):
        raise ValueError("空音频")
    if len(x) / sr > MAX_SECONDS:
        raise ValueError("此预览单文件上限 30 分钟，请分段导入")
    if sr != 16000:
        g = math.gcd(sr, 16000)
        x = resample_poly(x, 16000 // g, sr // g).astype(np.float32)
    if not np.all(np.isfinite(x)):
        raise ValueError("无效音频采样")
    return np.clip(x, -1, 1).astype(np.float32)

class SegmentBatch(list):
    def __init__(self,items,unplaced=None,truncated=False):
        super().__init__(items)
        self.unplaced=unplaced or []
        self.truncated=truncated


def normalise_segments(raw, duration, truncated=False):
    valid=[];unplaced=[]
    for item in raw:
        text=str(item.get("Content","")).strip()
        if not text:continue
        try:
            start,end=float(item["Start"]),float(item["End"])
            usable=math.isfinite(start) and math.isfinite(end) and 0<=start<end and end<=duration+.1
        except (KeyError,TypeError,ValueError):
            usable=False
        speaker=item.get("Speaker")
        try:label=f"S{int(speaker):02d}" if speaker is not None else "未知"
        except (ValueError,TypeError):label="未知"
        if usable and min(end,duration)>start:
            valid.append({"start":start,"end":min(end,duration),"speaker":label,"text":text})
        else:
            # Retain the model's text and original untrusted times separately;
            # never fabricate timestamps or silently lose the valid sibling segments.
            unplaced.append({"text":text,"raw_start":str(item.get("Start")),"raw_end":str(item.get("End")),"speaker":label})
    return SegmentBatch(sorted(valid,key=lambda d:d["start"]),unplaced,truncated)


_lock = threading.Lock()
_model = _processor = _extractor = None

def transcribe_moss(samples):
    global _model, _processor
    if not np.any(samples):
        return []
    with _lock:
        import torch
        from transformers import AutoProcessor, AutoModelForCausalLM
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA 模型环境尚未就绪；不自动切换到 CPU")
        if _model is None:
            if not (MODEL_PATH/"model.safetensors").is_file():
                raise RuntimeError("MOSS 权重未准备完毕，请等待 setup 下载完成")
            _processor = AutoProcessor.from_pretrained(str(MODEL_PATH), trust_remote_code=False, local_files_only=True)
            _model = AutoModelForCausalLM.from_pretrained(str(MODEL_PATH), dtype=torch.bfloat16, trust_remote_code=False, local_files_only=True).to("cuda").eval()
        started=time.perf_counter()
        inputs = _processor.apply_transcription_request(samples)
        inputs = inputs.to(_model.device, dtype=_model.dtype)
        torch.cuda.synchronize()
        prepared=time.perf_counter()
        budget=min(32768,max(512,int(len(samples)/16000*16)))
        with torch.inference_mode():
            out = _model.generate(**inputs, do_sample=False, max_new_tokens=budget)
        torch.cuda.synchronize()
        finished=time.perf_counter()
        generated = out[:, inputs.input_ids.shape[1]:]
        truncated=generated.shape[1] >= budget
        parsed = _processor.decode(generated, return_format="parsed")[0]
        # Aggregate timing/token counts only: no audio, text or identifiers in logs.
        print("MOSS_TIMING",json.dumps({"audio_s":round(len(samples)/16000,3),
            "prepare_s":round(prepared-started,3),"generate_s":round(finished-prepared,3),
            "parse_s":round(time.perf_counter()-finished,3),"input_tokens":int(inputs.input_ids.shape[1]),
            "generated_tokens":int(generated.shape[1]),"budget":budget,"budget_exhausted":bool(truncated),
            "tokens_s":round(generated.shape[1]/max(.001,finished-prepared),2),
            "segments":len(parsed),"allocated_mib":round(torch.cuda.memory_allocated()/2**20,1)}),flush=True)
        if not parsed:
            raise RuntimeError("非纯静音音频没有返回有效带时间戳文本，请试听确认")
        return normalise_segments(parsed,len(samples)/16000,truncated=bool(truncated))

_gpu_lock = threading.Lock()
_active_model = None

def ensure_transcription_available():
    if history_vllm_reserved(DATA):
        raise HTTPException(503,"历史 FP8 转录占用 GPU；暂停历史任务并确认释放后再开始转录。")
    if GPU_BENCHMARK_FLAG.exists():
        raise HTTPException(503,"显卡正在进行本机公开样例性能测试，请稍后开始转录")
def transcribe(samples, model=DEFAULT_MODEL, language=None, annotate=False):
    global _model, _processor, _active_model
    def result(segments,backend):
        unplaced=getattr(segments,"unplaced",[])
        truncated=bool(getattr(segments,"truncated",False))
        if not annotate:
            if unplaced or truncated:raise RuntimeError("部分转录时间戳无效或生成截断，请缩短片段后重试")
            return segments
        value={"segments":segments,"backend":backend}
        if unplaced or truncated:
            value.update(asr_review_required=True,review_reason="invalid_timestamp_or_token_limit",
                         unplaced_segments=unplaced,generation_truncated=truncated)
        return value
    if not np.any(samples):
        return result([],"silent-input")
    ensure_transcription_available()
    with _gpu_lock:
        ensure_transcription_available()
        if ACCEL_ENABLED:
            if model != MODEL_ID:
                raise RuntimeError("MOSS 加速引擎正在占用显卡，其他 GPU 模型需在切回原生引擎后使用")
            from accel_backend import transcribe_wav
            payload=io.BytesIO()
            sf.write(payload,samples,16000,format="WAV",subtype="PCM_16")
            value=transcribe_wav(payload.getvalue())
            return result(value["segments"],"sglang-dflash")
        import qwen_engine as q
        if model == MODEL_ID:
            if _active_model and _active_model != MODEL_ID:q.unload()
            _active_model = MODEL_ID
            return result(transcribe_moss(samples),"native-transformers")
        if model not in q.QWEN_MODELS:
            raise ValueError("暂不支持所选模型")
        if _model is not None:
            _model = _processor = None
            import gc,torch
            gc.collect();torch.cuda.empty_cache()
        _active_model = model
        return result(q.qwen(samples,model,language),"native-qwen")


def embed(samples):
    global _extractor
    if len(samples) < 3*16000:
        raise ValueError("请选至少 3 秒无重叠的清晰语音；建议 10–20 秒")
    if not SPEAKER_PATH.is_file():
        raise RuntimeError("中文说话人向量模型尚未下载")
    import sherpa_onnx
    if _extractor is None:
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(SPEAKER_PATH), num_threads=2, provider="cpu")
        _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    stream = _extractor.create_stream()
    stream.accept_waveform(16000, samples)
    stream.input_finished()
    if not _extractor.is_ready(stream):
        raise ValueError("采样不够")
    v = np.array(_extractor.compute(stream), dtype=np.float32)
    n = np.linalg.norm(v)
    if not n:
        raise ValueError("未获得语音向量")
    return v/n

def rank_profiles(vector, rows):
    by_name = {}
    for row in rows:
        v = np.array(json.loads(row["embedding"]), dtype=np.float32)
        if v.shape == vector.shape:
            by_name.setdefault(row["name"], []).append(v)
    vals = []
    for name, vs in by_name.items():
        centroid = np.mean(vs, axis=0)
        norm = np.linalg.norm(centroid)
        if norm:
            vals.append({"name": name, "score": float(vector @ (centroid/norm))})
    return sorted(vals, key=lambda x: x["score"], reverse=True)

def get_record(rid):
    with db() as c:
        r = c.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
        if not r:
            raise HTTPException(404, "录音不存在")
        seg = c.execute("SELECT * FROM segments WHERE recording_id=? ORDER BY start,id", (rid,)).fetchall()
        rec = dict(r)
        rec["segments"] = [dict(s) for s in seg]
        rec["queue"] = local_queue.info(c,rid,detail=True)
    return rec

def overlap(segment, all_segments):
    return any(x["speaker"] != segment["speaker"] and min(x["end"], segment["end"]) - max(x["start"],segment["start"]) > .1 for x in all_segments)

def cluster_audio(rid, label, selected_ids=None):
    r = get_record(rid)
    selected = [s for s in r["segments"] if s["speaker"] == label and (selected_ids is None or s["id"] in selected_ids) and not overlap(s,r["segments"])]
    samples, sr = sf.read(AUDIO / (rid+".wav"), dtype="float32")
    assert sr == 16000
    if not selected:
        raise ValueError("没有非重叠候选片段")
    parts = [samples[int(s["start"]*sr):int(s["end"]*sr)] for s in selected]
    return np.concatenate(parts)[:30*sr]

app = FastAPI(title="VoiceDesk Local", version="0.1.0")
from setup_routes import router as setup_router
app.include_router(setup_router)

@app.middleware("http")
async def local_boundary(request: Request, call_next):
    host = request.headers.get("host","").lower()
    origin = request.headers.get("origin")
    if host not in {"127.0.0.1:18765","localhost:18765","[::1]:18765"} or (origin and origin != "http://" + host):
        return JSONResponse({"detail":"Local access only"},status_code=403)
    return await call_next(request)
from auday_bridge import router as sync_router
app.include_router(sync_router)
from history_routes import router as history_router
app.include_router(history_router)
from parity_routes import router as parity_router
app.include_router(parity_router)
from insights_routes import router as insights_router
app.include_router(insights_router)
from assistant_routes import router as assistant_router
app.include_router(assistant_router)
from analytics_routes import router as analytics_router
app.include_router(analytics_router)
from export_routes import router as export_router
app.include_router(export_router)
from task_routes import router as task_router
app.include_router(task_router)
from local_model_routes import router as local_model_router
app.include_router(local_model_router)

# Modules stay independent source files; prepare the small immutable HTML shell
# once per process. No file/stat/threadpool work on the hot static request path.
from ui_shell import UiShell
ui_shell=UiShell(ROOT/"web")


@app.get("/ui/{name}")
async def reader_ui(name: str,request:Request):
    return ui_shell.resource(name,request)


@app.get("/")
async def home(request:Request):
    return ui_shell.home.response(request,cache_control="no-store")

import voice_terms
class VoiceTerms(BaseModel):
    lines: list[str]
    revision: str

@app.get("/api/voice-terms")
def read_voice_terms():
    return voice_terms.fetch()

@app.post("/api/voice-terms")
def write_voice_terms(payload: VoiceTerms):
    try:
        return voice_terms.save(payload.lines,payload.revision)
    except ValueError as e:
        raise HTTPException(400,str(e))

@app.get("/api/ui-version")
async def ui_version():
    return JSONResponse(ui_shell.version_info(),headers={"Cache-Control":"no-store"})


@app.get("/api/voice-release")
def voice_release_status():
    from voice_visibility import overview as speaker_status
    return JSONResponse(speaker_status(DATA/"history.sqlite"), headers={"Cache-Control":"no-store"})


@app.get("/api/voice-registration/{sid}")
def registration_status(sid: str):
    from voice_visibility import registration
    return JSONResponse(registration(DATA/"history.sqlite",sid), headers={"Cache-Control":"no-store"})

@app.get("/api/status")
def status():
    try:
        import torch
        cuda = os.getenv("VOICEDESK_OSS_CPU") != "1" and torch.cuda.is_available()
        gpu = torch.cuda.get_device_name(0) if cuda else None
    except ImportError:
        cuda, gpu = False, None
    from parity_routes import DEFAULT_ARCHIVE_DB, RETAINED_ARCHIVE_DB
    qwen_available = ("torch" in locals() and SPEAKER_PATH.is_file()
                      and (SPEAKER_PATH.parent/"pyannote-segmentation-3.0-fp32.onnx").is_file()
                      and (machine.MODELS/"aligner"/"READY.txt").is_file())
    return {"qwen_available":qwen_available,"archive_ready":any(p.is_file() for p in (DEFAULT_ARCHIVE_DB, RETAINED_ARCHIVE_DB)),"cuda":cuda,"gpu":gpu,"model":DEFAULT_MODEL,"qwen17_ready":(machine.MODELS/"qwen17"/"READY.txt").is_file(),"qwen06_ready":(machine.MODELS/"qwen06"/"READY.txt").is_file(),"aligner_ready":(machine.MODELS/"aligner"/"READY.txt").is_file(),"backend":"sglang-dflash" if ACCEL_ENABLED else "native-transformers","moss_loaded":_model is not None,"accel_configured":ACCEL_ENABLED,"gpu_benchmark":GPU_BENCHMARK_FLAG.exists(),"history_vllm_reserved":history_vllm_reserved(DATA),"local_import_profile":local_queue.PROFILE if local_queue.configured(ROOT) else None,"local_import_queue":local_queue.queue_counts(ROOT),"moss_ready":(MODEL_PATH/"model.safetensors").is_file(),"speaker_model":SPEAKER_PATH.is_file()}

@app.get("/api/recordings")
def recordings():
    with db() as c:
        return [dict(r,queue=local_queue.info(c,r["id"])) for r in c.execute("SELECT * FROM recordings ORDER BY created DESC")]

def import_and_process(file_content, title, model=DEFAULT_MODEL):
    samples = decode_audio(file_content)
    rid = uuid.uuid4().hex
    duration = len(samples)/16000
    (ORIGINAL/rid).write_bytes(file_content)
    sf.write(AUDIO/(rid+".wav"),samples,16000,subtype="PCM_16")
    with db() as c:
        c.execute("INSERT INTO recordings VALUES (?,?,?,?,?,?,?)", (rid,title,time.time(),duration,"processing",model,None))
    try:
        segments = transcribe(samples,model)
        with db() as c:
            c.executemany("INSERT INTO segments(recording_id,start,end,speaker,text) VALUES(?,?,?,?,?)",[(rid,s["start"],s["end"],s["speaker"],s["text"]) for s in segments])
            c.execute("UPDATE recordings SET status='completed' WHERE id=?", (rid,))
    except Exception as e:
        with db() as c:
            c.execute("UPDATE recordings SET status='failed',error=? WHERE id=?", (str(e),rid))
        raise HTTPException(503, f"录音已保存在本地，转写失败：{e}")
    return get_record(rid)

@app.post("/api/recordings")
def ingest(file:UploadFile=File(...),model:str=Form(DEFAULT_MODEL)):
    if model not in SUPPORTED_MODELS: raise HTTPException(400,"未知模型")
    queue_for_bf16 = model == MODEL_ID and local_queue.configured(ROOT)
    if not queue_for_bf16:
        ensure_transcription_available()
    try:
        title=Path(file.filename or "录音").name
        if queue_for_bf16:
            return get_record(local_queue.prepare_upload(ROOT,file.file,title))
        return import_and_process(file.file.read(),title,model)
    except ValueError as e:
        raise HTTPException(400,str(e))

@app.get("/api/recordings/{rid}")
def detail(rid:str):
    return get_record(rid)

@app.post("/api/recordings/{rid}/retry")
def retry(rid:str):
    r = get_record(rid)
    if r["status"] != "failed":
        raise HTTPException(409,"仅失败的录音可重试")
    if r.get("queue"):
        local_queue.retry(ROOT,rid)
        return get_record(rid)
    ensure_transcription_available()
    samples, _ = sf.read(AUDIO/(rid+".wav"),dtype="float32")
    with db() as c:
        c.execute("UPDATE recordings SET status='processing',error=NULL WHERE id=?",(rid,))
    try:
        segments = transcribe(samples,r["engine"])
        with db() as c:
            c.executemany("INSERT INTO segments(recording_id,start,end,speaker,text) VALUES(?,?,?,?,?)",[(rid,s["start"],s["end"],s["speaker"],s["text"]) for s in segments])
            c.execute("UPDATE recordings SET status='completed' WHERE id=?",(rid,))
    except Exception as e:
        with db() as c:
            c.execute("UPDATE recordings SET status='failed',error=? WHERE id=?",(str(e),rid))
        raise HTTPException(503,str(e))
    return get_record(rid)

@app.get("/api/recordings/{rid}/original")
def original_audio(rid:str):
    recording=get_record(rid)
    path=ORIGINAL/rid
    if not path.is_file():raise HTTPException(404,"原件不存在")
    return FileResponse(path,media_type="application/octet-stream",filename=Path(recording["title"] or "录音").name)

@app.get("/api/recordings/{rid}/audio")
def audio(rid:str):
    get_record(rid)
    return FileResponse(AUDIO/(rid+".wav"), media_type="audio/wav")

class Edit(BaseModel):
    text:str
    name:str|None=None

@app.patch("/api/segments/{sid}")
def edit(sid:int, action:Edit):
    with db() as c:
        cur=c.execute("UPDATE segments SET text=?,confirmed_name=? WHERE id=?", (action.text,action.name or None,sid))
        if not cur.rowcount:
            raise HTTPException(404,"片段不存在")
    return {"ok":True}

class Confirm(BaseModel):
    speaker:str
    name:str
    enroll:bool=False
    consent:bool=False
    selected_ids:list[int]|None=None

@app.post("/api/recordings/{rid}/identify")
def identify(rid:str, action:Confirm):
    if not action.name.strip():
        raise HTTPException(400,"请输入名称")
    r=get_record(rid)
    matching=[s for s in r["segments"] if s["speaker"] == action.speaker]
    if not matching:
        raise HTTPException(404,"匿名说话人不存在")
    v=None
    if action.enroll:
        if not action.consent:
            raise HTTPException(400,"全局声纹注册需要本人授权")
        try:
            samples=cluster_audio(rid,action.speaker,action.selected_ids)
            v=embed(samples)
        except (ValueError,RuntimeError) as e:
            raise HTTPException(400,str(e))
    with db() as c:
        if v is not None:
            c.execute("INSERT OR IGNORE INTO profiles VALUES(?,?)",(action.name,time.time()))
            c.execute("INSERT INTO samples(name,embedding,created) VALUES(?,?,?)",(action.name,json.dumps(v.tolist()),time.time()))
        # Detected overlapping utterances remain unresolved until individually confirmed.
        for s in matching:
            if not overlap(s,r["segments"]):
                c.execute("UPDATE segments SET confirmed_name=? WHERE id=?",(action.name,s["id"]))
    return get_record(rid)

@app.get("/api/recordings/{rid}/suggest")
def suggest(rid:str,speaker:str):
    with db() as c:
        rows=c.execute("SELECT * FROM samples").fetchall()
    if not rows:
        return {"suggestions":[],"note":"未注册全局说话人"}
    try:
        vals=rank_profiles(embed(cluster_audio(rid,speaker)),rows)
        return {"suggestions":vals[:3],"note":"仅相似度候选，未经本人确认不写入身份"}
    except (ValueError,RuntimeError) as e:
        raise HTTPException(400,str(e))

@app.get("/api/profiles")
def profiles():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT p.name,p.created,COUNT(s.id) AS samples FROM profiles p LEFT JOIN samples s ON p.name=s.name GROUP BY p.name")]

@app.delete("/api/profiles/{name}")
def delete_profile(name:str):
    with db() as c:
        c.execute("DELETE FROM samples WHERE name=?",(name,))
        c.execute("DELETE FROM profiles WHERE name=?",(name,))
    return {"ok":True}

@app.get("/api/search")
def search(q:str=Query(min_length=1)):
    with db() as c:
        return [dict(s) for s in c.execute("SELECT s.*,r.title FROM segments s JOIN recordings r ON s.recording_id=r.id WHERE instr(s.text,?)>0 OR instr(COALESCE(s.confirmed_name,''),?)>0 ORDER BY r.created DESC,s.start LIMIT 200",(q,q))]

def timestamp(t):
    return f"{int(t)//3600:02d}:{int(t)%3600//60:02d}:{int(t)%60:02d}"

@app.get("/api/recordings/{rid}/markdown",response_class=PlainTextResponse)
def export(rid:str):
    rec=get_record(rid)
    out=[f"# {rec['title']}",""]
    for s in rec["segments"]:
        who=s["confirmed_name"] or f"未知（{s['speaker']}）"
        out.append(f"[{timestamp(s['start'])}] **{who}**：{s['text']}")
    return PlainTextResponse("\n\n".join(out),media_type="text/markdown",headers={"Content-Disposition":f'attachment; filename="{rid}.md"'})

from phone_protocol import create_router
def phone_transcribe(samples,model,language):
    if not np.any(samples):
        return []
    return transcribe(samples,model,language,annotate=True)
app.include_router(create_router(phone_transcribe,decode_audio,SUPPORTED_MODELS,before_submit=ensure_transcription_available))

if __name__=="__main__":
    from auday_bridge import start_auto_sync
    if (DATA/"auday"/"default"/"connection.json").is_file():
        start_auto_sync()
    from voice_refresh import schedule
    schedule()
    import uvicorn
    uvicorn.run(app,host="127.0.0.1",port=18765,access_log=False)
