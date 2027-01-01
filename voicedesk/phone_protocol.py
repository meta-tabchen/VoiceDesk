"""Independent implementation of Auday's published transcription protocol (2026-12-15).
Only documented features are advertised. Job receipt and input are durable before 202.
"""
from pathlib import Path
from contextlib import contextmanager
import hashlib,hmac,json,math,os,re,secrets,sqlite3,threading,time
import numpy as np
from fastapi import APIRouter,Request,HTTPException,UploadFile,File,Form
from fastapi.responses import JSONResponse,Response
from pydantic import BaseModel

ROOT=Path(__file__).resolve().parents[1]
JOB_DIR=ROOT/"data"/"phone-jobs"
JOB_DIR.mkdir(parents=True,exist_ok=True)
JOB_DB=JOB_DIR/"jobs.sqlite"
TTL=86400
ATTEMPT_TTL=21600
HEX=re.compile(r"^[a-f0-9]{64}$")
def initialize(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS jobs(task TEXT PRIMARY KEY, credential TEXT, key TEXT, fingerprint TEXT, token TEXT,duration REAL,created REAL,state TEXT,result TEXT,model TEXT,language TEXT,format TEXT,finished REAL);
    CREATE TABLE IF NOT EXISTS attempts(credential TEXT,key TEXT,attempt TEXT,task TEXT,created REAL,PRIMARY KEY(credential,key,attempt));
    """)
    c.execute("UPDATE jobs SET state='failed',finished=? WHERE state='processing'",(time.time(),))

def protected(request):
    configured=os.environ.get("VOICEDESK_OSS_API_KEY","")
    supplied=request.headers.get("Authorization","")
    if configured and not hmac.compare_digest(supplied,"Bearer "+configured):
        raise HTTPException(401,"需要有效 API Key")
    return hashlib.sha256(supplied.encode()).hexdigest() if configured else "local"

def receipt(row):
    return {"auday_async":1,"task_id":row["task"],"result_token":row["token"],"duration_seconds":row["duration"]}

def expired(row):
    return row["finished"] is not None and time.time()-row["finished"]>TTL

def output(result,duration):
    backend=result.get("backend") if isinstance(result,dict) else None
    records=result["segments"] if isinstance(result,dict) else result
    seg=[{k:s[k] for k in ("start","end","text","speaker","words") if k in s} for s in records]
    out={"text":"".join(s["text"] for s in seg),"segments":seg,"duration":duration}
    if backend in {"sglang-dflash","native-transformers","native-qwen","silent-input"}:
        out["backend"]=backend
    if isinstance(result,dict) and result.get("asr_review_required"):
        out.update(asr_review_required=True,review_reason=result.get("review_reason"),
                   unplaced_segments=result.get("unplaced_segments",[]),
                   generation_truncated=bool(result.get("generation_truncated")))
    return out

def create_router(transcribe, decode, model_ids, job_dir=JOB_DIR, before_submit=None):
    job_dir=Path(job_dir);job_dir.mkdir(parents=True,exist_ok=True)
    job_db=job_dir/"jobs.sqlite"
    joblock=threading.Lock()
    @contextmanager
    def conn():
        c=sqlite3.connect(job_db,timeout=20)
        c.row_factory=sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()
    with conn() as c:
        initialize(c)
        finished=[r["task"] for r in c.execute("SELECT task FROM jobs WHERE state IN ('completed','failed')")]
    for task in finished:
        if HEX.fullmatch(task):
            (job_dir/(task+".pcm")).unlink(missing_ok=True)
    router=APIRouter()
    worker_ready=threading.Event()
    def worker():
        last_prune=0
        while True:
            row=None
            if time.time()-last_prune>=60:
                now=time.time()
                with joblock,conn() as c:
                    # Erase expired transcription payloads while retaining task tombstones.
                    c.execute("UPDATE jobs SET result=NULL WHERE finished<? AND result IS NOT NULL",(now-TTL,))
                    c.execute("DELETE FROM attempts WHERE created<? AND task IN (SELECT task FROM jobs WHERE finished<?)",(now-ATTEMPT_TTL,now-TTL))
                last_prune=now
            with joblock,conn() as c:
                row=c.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
                if row:
                    c.execute("UPDATE jobs SET state='processing' WHERE task=?",(row["task"],))
            if not row:
                worker_ready.wait(2);worker_ready.clear();continue
            task=row["task"]
            try:
                samples=np.fromfile(job_dir/(task+".pcm"),dtype="<i2").astype(np.float32)/32768
                result=output(transcribe(samples,row["model"],row["language"]),row["duration"])
                s=json.dumps(result,ensure_ascii=False,allow_nan=False)
                if len(s.encode("utf-8"))>16000000:raise ValueError("result exceeds contract")
                with conn() as c:
                    c.execute("UPDATE jobs SET result=?,state='completed',finished=? WHERE task=?",(s,time.time(),task))
            except Exception:
                with conn() as c:
                    c.execute("UPDATE jobs SET state='failed',finished=? WHERE task=?",(time.time(),task))
            finally:
                (job_dir/(task+".pcm")).unlink(missing_ok=True)
    threading.Thread(target=worker,daemon=True,name="auday-job-worker").start()

    @router.get("/v1/models")
    def models(request:Request):
        protected(request)
        return {"object":"list","data":[{"id":x,"object":"model","owned_by":"local"} for x in model_ids]}

    @router.options("/v1/audio/transcriptions")
    @router.options("/inference")
    def options(request:Request):
        protected(request)
        return Response(status_code=204,headers={"X-Auday-Audio-Formats":"wav, flac","Cache-Control":"no-store"})

    @router.post("/v1/audio/transcriptions")
    @router.post("/inference")
    def submit(request:Request,file:UploadFile=File(...),model:str|None=Form(None),language:str|None=Form(None),
               response_format:str=Form("verbose_json"),chunking_strategy:str|None=Form(None)):
        cred=protected(request)
        if before_submit is not None:before_submit()
        model=model or model_ids[0]
        if model not in model_ids: raise HTTPException(400,"所选模型未启用")
        if response_format not in ("verbose_json","diarized_json","json"):
            raise HTTPException(400,"不支持的 response_format")
        raw=file.file.read(100_000_001)
        if len(raw)>100_000_000:raise HTTPException(413,"音频文件过大")
        try: samples=decode(raw)
        except Exception: raise HTTPException(400,"不能读取音频")
        duration=len(samples)/16000
        if duration>300: raise HTTPException(413,"Auday 自建服务单片上限 300 秒")
        # Canonical signed PCM16 makes WAV versus lossless FLAC the same audio identity.
        pcm=np.rint(np.clip(samples,-1,32767/32768)*32768).astype("<i2").tobytes()
        language=None if language in (None,"","auto") else language
        if request.headers.get("X-Auday-Async")!="1":
            if not any(pcm):return {"text":"","segments":[],"duration":duration}
            try:return output(transcribe(np.frombuffer(pcm,dtype="<i2").astype(np.float32)/32768,model,language),duration)
            except Exception as e:
                import logging
                import traceback
                frames=traceback.extract_tb(e.__traceback__)[-4:]
                where=" > ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)
                logging.getLogger("uvicorn.error").warning("Local ASR failed (%s) at %s",type(e).__name__,where)
                raise HTTPException(503,"本地推理尚未完成或失败；请查看工作台") from None
        key=request.headers.get("Idempotency-Key","")
        attempt=request.headers.get("X-Auday-Attempt-Id","")
        if not HEX.fullmatch(key) or not HEX.fullmatch(attempt):raise HTTPException(400,"需要有效的幂等键和尝试 ID")
        fingerprint=hashlib.sha256(pcm+json.dumps([model,language,response_format,chunking_strategy],separators=(",",":")).encode()).hexdigest()
        with joblock,conn() as c:
            prior=c.execute("SELECT * FROM jobs WHERE credential=? AND key=? ORDER BY created DESC LIMIT 1",(cred,key)).fetchone()
            if prior and prior["fingerprint"]!=fingerprint:raise HTTPException(409,"同一幂等键内容不一致")
            same=c.execute("SELECT j.* FROM attempts a JOIN jobs j ON a.task=j.task WHERE a.credential=? AND a.key=? AND a.attempt=?",(cred,key,attempt)).fetchone()
            if same:
                if expired(same):raise HTTPException(410,"expired")
                return JSONResponse(receipt(same),202)
            if prior and prior["state"] in ("queued","processing","completed") and not expired(prior):
                c.execute("INSERT INTO attempts VALUES(?,?,?,?,?)",(cred,key,attempt,prior["task"],time.time()))
                return JSONResponse(receipt(prior),202)
            active=c.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','processing')").fetchone()[0]
            if active>=1:return JSONResponse({"error":{"code":"auday_queue_full"}},429)
            task=secrets.token_hex(32); token=secrets.token_hex(32)
            f=job_dir/(task+".pcm")
            with f.open("wb") as handle:
                handle.write(pcm);handle.flush();os.fsync(handle.fileno())
            c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(task,cred,key,fingerprint,token,duration,time.time(),"queued",None,model,language,response_format,None))
            c.execute("INSERT INTO attempts VALUES(?,?,?,?,?)",(cred,key,attempt,task,time.time()))
            row=c.execute("SELECT * FROM jobs WHERE task=?",(task,)).fetchone()
        worker_ready.set()
        return JSONResponse(receipt(row),202)

    class Poll(BaseModel):
        wait_seconds:float=0

    @router.post("/v1/audio/transcriptions/jobs/{task}/status")
    @router.post("/inference/jobs/{task}/status")
    def status(task:str,poll:Poll):
        if not HEX.fullmatch(task):raise HTTPException(404,"unknown task")
        if not math.isfinite(poll.wait_seconds) or not 0<=poll.wait_seconds<=20:
            raise HTTPException(400,"wait_seconds 必须为 0–20")
        deadline=time.monotonic()+poll.wait_seconds
        first=None
        while True:
            with conn() as c: row=c.execute("SELECT * FROM jobs WHERE task=?",(task,)).fetchone()
            if not row:raise HTTPException(404,"unknown task")
            if expired(row):raise HTTPException(410,"expired")
            if first is None:first=row["state"]
            if row["state"] in ("completed","failed") or row["state"]!=first or time.monotonic()>=deadline:break
            time.sleep(min(.2,max(0,deadline-time.monotonic())))
        return {"state":row["state"],"duration_seconds":row["duration"],"processed_seconds":row["duration"] if row["state"]=="completed" else 0}

    @router.get("/v1/audio/transcriptions/jobs/{task}/result")
    @router.get("/inference/jobs/{task}/result")
    def result(task:str,request:Request):
        cred=protected(request)
        with conn() as c: row=c.execute("SELECT * FROM jobs WHERE task=?",(task,)).fetchone()
        if not row:raise HTTPException(404,"unknown task")
        if not hmac.compare_digest(row["token"],request.headers.get("X-Auday-Result-Token","")) or cred!=row["credential"]:
            raise HTTPException(403,"invalid result token")
        if expired(row):raise HTTPException(410,"expired")
        if row["state"]!="completed":raise HTTPException(409,"result not ready")
        return JSONResponse(json.loads(row["result"]))

    @router.get("/v1/auday/info")
    def info(request:Request):
        protected(request)
        # No pretend delivery of proprietary companion capabilities.
        return {"product":"voicedesk","version":1,"features":[],"archiveEnabled":False}

    return router
