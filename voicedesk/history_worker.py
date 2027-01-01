"""Durable, local-only historical retrancription and anonymous cross-record voice candidates."""
import local_settings as machine
from pathlib import Path
from contextlib import contextmanager,ExitStack
import argparse, hashlib, io, json, os, sqlite3, subprocess, time, uuid
import numpy as np
import soundfile as sf
import av
import httpx

ROOT=Path(__file__).resolve().parents[1]
ARCHIVE=ROOT/"data"/"auday"
DB=ROOT/"data"/"history.sqlite"
CHUNK_SECONDS=180
RATE=16000
CAMP=machine.MODELS/"official"/"campplus-zh-en-16k-advanced.onnx"
DEFAULT_THRESHOLD=.48
DEFAULT_MARGIN=.08
RECOGNITION="ReDimNet2plus+CAMPPlus-v1"
REDIM=machine.MODELS/"official"/"redimnet2plus-lmft-16k-4s.onnx"
_redim=None
_encoder=None

@contextmanager
def connection(path=DB):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path,timeout=30);c.row_factory=sqlite3.Row
    try:yield c;c.commit()
    finally:c.close()

def init(path=DB):
    with connection(path) as c:c.executescript("""
    CREATE TABLE IF NOT EXISTS sources(asset TEXT,revision TEXT,sha TEXT,path TEXT,timeline TEXT,duration REAL,state TEXT,PRIMARY KEY(asset,revision));
    CREATE TABLE IF NOT EXISTS chunks(sha TEXT,model TEXT,idx INTEGER,start REAL,duration REAL,result TEXT,PRIMARY KEY(sha,model,idx));
    CREATE TABLE IF NOT EXISTS track_chunks(sha TEXT,idx INTEGER,tracks TEXT,PRIMARY KEY(sha,idx));
    CREATE TABLE IF NOT EXISTS speakers(id TEXT PRIMARY KEY,name TEXT,vector TEXT,seconds REAL NOT NULL,samples INTEGER NOT NULL,encoder TEXT NOT NULL,created REAL);
    CREATE TABLE IF NOT EXISTS evidence(sha TEXT,idx INTEGER,label TEXT,speaker_id TEXT,exclusive_seconds REAL,vector TEXT,PRIMARY KEY(sha,idx,label));
    CREATE TABLE IF NOT EXISTS failures(asset TEXT,revision TEXT,model TEXT,error TEXT,updated REAL,PRIMARY KEY(asset,revision,model));
    """)

def cli(*args):
    exe=machine.SYNC_PY
    script=machine.CLI
    env=dict(os.environ,USERPROFILE=str(ROOT/"data"/"sync-user"),LOCALAPPDATA=str(ROOT/"data"/"sync-user"/"Local"),PYTHONUTF8="1",PYTHONIOENCODING="utf-8",AUDAY_HOME=str(ARCHIVE),AUDAY_RUNTIME_ROOT=str(ROOT/"models"/"auday-runtime"),TEMP=str(ROOT/"tmp"),TMP=str(ROOT/"tmp"))
    p=subprocess.run([str(exe),str(script),"--home",str(ARCHIVE),*args],env=env,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf-8",creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),timeout=3600)
    if p.returncode:raise RuntimeError("Official local archive CLI failed")
    return json.loads(p.stdout)

def assets():
    # The official snapshot was verified and the phone can now be disconnected.
    # Read the canonical local catalogue only, never the transcript bodies.
    plan=ROOT/"data"/"history-plan.json"
    if plan.is_file():
        saved=json.loads(plan.read_text(encoding="utf-8-sig"))
        if isinstance(saved.get("verified_assets"),list) and saved.get("catalog_fingerprint"):
            # Frozen union of current and retained verified source revisions. A
            # later phone snapshot cannot remove a queued source from this run.
            yield from saved["verified_assets"]
            return
    p=ARCHIVE/"default"/"library.sqlite"
    db=sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True)
    try:rows=[json.loads(r[0]) for r in db.execute("SELECT body FROM assets ORDER BY id")]
    finally:db.close()
    yield from rows

_asset_sidecars=None
def local_asset(a):
    global _asset_sidecars
    audio_root=ARCHIVE/"default"/"audio"
    if a.get("receipt") and a.get("file"):
        # Verified plan paths are leaf names only. Re-check actual bytes before
        # use; the receipt, catalogue identity and SHA must still agree.
        if Path(a["receipt"]).name!=a["receipt"] or Path(a["file"]).name!=a["file"]:
            raise ValueError("Unsafe verified audio path")
        side=(audio_root/a["receipt"]).resolve();p=(audio_root/a["file"]).resolve()
        if not side.is_relative_to(audio_root.resolve()) or not p.is_relative_to(audio_root.resolve()):
            raise ValueError("Unsafe verified audio path")
        meta=json.loads(side.read_text(encoding="utf-8-sig"))
        if any(meta.get(k)!=a.get(k) for k in ("id","contentRevision","sha256","size")):
            raise ValueError("Verified source receipt changed")
        with p.open("rb") as f:sha=hashlib.file_digest(f,"sha256").hexdigest()
        if sha!=a["sha256"] or p.stat().st_size!=a["size"]:raise ValueError("Cached source hash mismatch")
        return p,sha,meta.get("timeline",[])
    if _asset_sidecars is None:
        _asset_sidecars={}
        for side in audio_root.glob("*.asset.json"):
            m=json.loads(side.read_text(encoding="utf-8-sig"))
            _asset_sidecars[(m.get("id"),m.get("contentRevision"))]=(side,m)
    side,meta=_asset_sidecars[(a["id"],a.get("contentRevision"))]
    prefix=side.name.removesuffix(".asset.json")
    paths=[x.resolve() for x in audio_root.glob(prefix+".*") if x!=side and x.is_file()]
    if len(paths)!=1 or not paths[0].is_relative_to(audio_root.resolve()):raise ValueError("Missing cached audio source")
    p=paths[0]
    h=hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda:f.read(1024*1024),b""):h.update(b)
    sha=h.hexdigest()
    if meta["sha256"]!=sha or meta["size"]!=p.stat().st_size:raise ValueError("Cached source hash mismatch")
    return p,sha,meta.get("timeline",[])


def audio_chunks(path,chunk_seconds=CHUNK_SECONDS):
    """Decode into one bounded reusable buffer; cuts and original offsets are unchanged."""
    with av.open(str(path)) as container:
        resampler=av.AudioResampler(format="fltp",layout="mono",rate=RATE)
        capacity=min(300,chunk_seconds+20)*RATE
        target=chunk_seconds*RATE
        buf=np.empty(capacity,np.float32);size=0;offset=0
        def append(frames):
            nonlocal size,offset
            for f in frames:
                a=f.to_ndarray().reshape(-1).astype(np.float32,copy=False)
                pos=0
                while pos<len(a):
                    take=min(capacity-size,len(a)-pos)
                    buf[size:size+take]=a[pos:pos+take]
                    size+=take;pos+=take
                    if size==capacity:
                        from long_audio import select_cut
                        n=select_cut(buf,target)
                        x=buf[:n].copy()
                        rest=size-n
                        if rest:buf[:rest]=buf[n:size].copy()
                        size=rest
                        yield offset/RATE,x;offset+=n
        for frame in container.decode(audio=0):yield from append(resampler.resample(frame))
        yield from append(resampler.resample(None))
        if size:yield offset/RATE,buf[:size].copy()


def prepared_chunks(chunks, completed, classify, prefetch=False):
    """Overlap CPU preparation of next chunk with current GPU work; preserve order."""
    from concurrent.futures import ThreadPoolExecutor
    items=iter(enumerate(chunks))
    def prepare():
        item=next(items,None)
        if item is None:return None
        idx,(offset,x)=item
        start=time.perf_counter()
        turns=None if idx in completed else classify(x)
        return idx,offset,x,turns,time.perf_counter()-start
    if not prefetch:
        while (item:=prepare()) is not None:yield item
        return
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(prepare)
        while (item:=future.result()) is not None:
            future=pool.submit(prepare)
            yield item


def exclusive_spans(turns):
    times=sorted({t[k] for t in turns for k in ("start","end")})
    by={}
    for a,b in zip(times,times[1:]):
        active={t["speaker"] for t in turns if t["start"]<b and t["end"]>a}
        if len(active)==1:
            s=next(iter(active));arr=by.setdefault(s,[])
            if arr and abs(arr[-1][1]-a)<.001:arr[-1][1]=b
            else:arr.append([a,b])
    return by

def norm(x):
    x=np.asarray(x,dtype=np.float32)
    n=np.linalg.norm(x)
    return x/n if n else None

def embed(x):
    global _encoder,_redim
    import sherpa_onnx as so
    import onnxruntime as ort
    if len(x)!=4*RATE:return None
    if _encoder is None:
        _encoder=so.SpeakerEmbeddingExtractor(so.SpeakerEmbeddingExtractorConfig(model=str(CAMP),num_threads=2,provider="cpu"))
    if _redim is None:
        options=ort.SessionOptions();options.intra_op_num_threads=2;options.inter_op_num_threads=1
        _redim=ort.InferenceSession(str(REDIM),sess_options=options,providers=["CPUExecutionProvider"])
    st=_encoder.create_stream();st.accept_waveform(RATE,x);st.input_finished()
    if not _encoder.is_ready(st):return None
    v1=norm(_encoder.compute(st))
    v2=norm(_redim.run(None,{_redim.get_inputs()[0].name:x.astype(np.float32)[None,:]})[0][0])
    if v1 is None or v2 is None:return None
    return np.stack([v1,v2])

def normalize_pair(v):
    return np.stack([norm(v[0]),norm(v[1])])

def representative(x,spans):
    voices=[]
    for a,b in sorted(spans,key=lambda ab:ab[1]-ab[0],reverse=True):
        s=x[round(a*RATE):round(b*RATE)]
        if len(s)>=4*RATE:
            for i in range(0,len(s)-4*RATE+1,4*RATE):
                v=embed(s[i:i+4*RATE])
                if v is not None:voices.append(v)
                if len(voices)>=3:break
        if len(voices)>=3:break
    if not voices:
        usable=[x[round(a*RATE):round(b*RATE)] for a,b in spans if b-a>=.5]
        if usable:
            z=np.concatenate(usable)
            if len(z)>=4*RATE:
                v=embed(z[:4*RATE])
                if v is not None:voices.append(v)
    return normalize_pair(np.mean(voices,axis=0)) if voices else None


def assign(c,sha,idx,lab,v,seconds,used,threshold=DEFAULT_THRESHOLD):
    # The same canonical audio chunk does not inflate candidate duration on reruns.
    old=c.execute("SELECT speaker_id FROM evidence WHERE sha=? AND idx=? AND label=?",(sha,idx,lab)).fetchone()
    if old:return old[0]
    if v is None:return None
    from voice_identity_policy import named_raw_ids,identity_signature
    identity_before=identity_signature(c);protected=named_raw_ids(c)
    ranks=[]
    for row in c.execute("SELECT * FROM speakers WHERE encoder=?",(RECOGNITION,)):
        if row["id"] in used or row["id"] in protected:continue
        per_model=np.sum(v*np.asarray(json.loads(row["vector"]),np.float32),axis=1)
        score=float(per_model.mean())
        # Agree on both independent encoders; lower confidence is a new anonymous candidate.
        if per_model[0]>=.36 and per_model[1]>=.40:
            ranks.append((score,row))
    ranks.sort(key=lambda t:t[0],reverse=True)
    # A concurrent identity decision must not update a now-protected center.
    if identity_signature(c)!=identity_before:ranks=[]
    if ranks and ranks[0][0]>=threshold and (len(ranks)==1 or ranks[0][0]-ranks[1][0]>=DEFAULT_MARGIN):
        old=ranks[0][1];cid=old["id"]
        center=normalize_pair(np.asarray(json.loads(old["vector"]),np.float32)*min(old["samples"],20)+v)
        c.execute("UPDATE speakers SET vector=?,seconds=seconds+?,samples=samples+1 WHERE id=?",(json.dumps(center.tolist()),seconds,cid))
    else:
        cid="P-"+uuid.uuid4().hex[:12]
        c.execute("INSERT INTO speakers VALUES(?,?,?,?,?,?,?)",(cid,None,json.dumps(v.tolist()),seconds,1,RECOGNITION,time.time()))
    c.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?)",(sha,idx,lab,cid,seconds,json.dumps(v.tolist())))
    used.add(cid)
    return cid

def build_tracks(c,sha,idx,x,threshold,segments,model,independent=None,*,assigner=None,before_assign=None):
    assigner=assign if assigner is None else assigner
    row=c.execute("SELECT tracks FROM track_chunks WHERE sha=? AND idx=?",(sha,idx)).fetchone()
    if row:return json.loads(row[0])
    from qwen_engine import diarize
    turns=diarize(x) if independent is None else independent
    spans=exclusive_spans(turns)
    if "moss" in model.lower() or "vibevoice" in model.lower():
        # Use the selected joint ASR's local speaker attribution. Pyannote is
        # an independent veto for mixed/silent portions of a voice sample.
        pure=sorted(ab for intervals in spans.values() for ab in intervals)
        turns=[{"start":float(t["start"]),"end":float(t["end"]),"speaker":t["speaker"]} for t in segments if t.get("speaker") and t["speaker"]!="未知"]
        joint=exclusive_spans(turns)
        spans={}
        for lab,intervals in joint.items():
            spans[lab]=[[max(a,c),min(b,d)] for a,b in intervals for c,d in pure if min(b,d)-max(a,c)>.05]
        spans={lab:ss for lab,ss in spans.items() if ss}
    used_by_part={};mapping={}
    # Compute all speaker embeddings before taking the identity sidecar view.
    # This is the same extraction/order, but human name/merge writes are never
    # blocked on diarization or CPU model inference.
    prepared=[(lab,ss,representative(x,ss)) for lab,ss in
              sorted(spans.items(),key=lambda p:sum(b-a for a,b in p[1]),reverse=True)]
    if prepared and before_assign is not None:before_assign()
    for lab,ss,voice in prepared:
        seconds=sum(b-a for a,b in ss)
        part=lab.split("/",1)[0] if lab.startswith("part") and "/" in lab else "joint"
        used=used_by_part.setdefault(part,set())
        # Never assign a real-world name automatically. Preserve anonymous candidate.
        mapping[lab]=assigner(c,sha,idx,lab,voice,seconds,used,threshold)
    tracks=[dict(t,global_id=mapping.get(t["speaker"])) for t in turns]
    c.execute("INSERT INTO track_chunks VALUES(?,?,?)",(sha,idx,json.dumps(tracks)))
    return tracks

def attach_global(segments,tracks,offset):
    def match(seg):
        by={}
        for t in tracks:
            n=t.get("global_id")
            if not n:continue
            d=max(0,min(t["end"],seg["end"])-max(t["start"],seg["start"]))
            by[n]=by.get(n,0)+d
        rank=sorted(by.items(),key=lambda kv:kv[1],reverse=True)
        if rank and rank[0][1]>=.70*(seg["end"]-seg["start"]) and (len(rank)==1 or rank[1][1]<=.10*(seg["end"]-seg["start"])):
            return rank[0][0]
    for s in segments:
        s["global_id"]=match(s)
        s["start"]+=offset;s["end"]+=offset
        for w in s.get("words",[]):w["start"]+=offset;w["end"]+=offset
    return segments

def transcribe(c,model,x):
    if not np.any(x):return {"text":"","segments":[]}
    b=io.BytesIO();sf.write(b,x,RATE,format="WAV",subtype="PCM_16")
    r=c.post("/v1/audio/transcriptions",data={"model":model,"response_format":"diarized_json"},
        files={"file":("local-history.wav",b.getvalue(),"audio/wav")})
    r.raise_for_status()
    return r.json()

def tail_speech(independent,segments):
    """Independent speaker activity after the last ASR segment; silence isn't missing text."""
    last=max((float(s["end"]) for s in segments),default=0.0)
    intervals=sorted((max(last,t["start"]),t["end"]) for t in independent if t["end"]>last)
    merged=[]
    for a,b in intervals:
        if merged and a<=merged[-1][1]:merged[-1][1]=max(merged[-1][1],b)
        else:merged.append([a,b])
    return sum(b-a for a,b in merged)

def transcribe_or_review(client,model,x,independent):
    # Exact zero samples cannot contain speech. For nonzero audio, both
    # independent detectors must find no speech; preserve original and explicitly
    # nominate uncertain no-speech regions for human listening, never silently discard.
    if not np.any(x):
        return {"text":"","segments":[],"no_speech_detected":True,"backend":"silent-input",
                "tail_speech_review_seconds":0.0}
    if not independent:
        from long_audio import speech_spans
        if not speech_spans(x):
            return {"text":"","segments":[],"no_speech_detected":True,
                    "asr_review_required":True,"tail_speech_review_seconds":0.0,
                    "review_reason":"no_speech_both_detectors","backend":"dual-vad-no-speech"}
    return transcribe(client,model,x)


def repair_in_two(client,model,x,independent):
    from long_audio import select_cut
    cut=select_cut(x,len(x)//2);parts=[];requires_review=False;backends=set();unplaced=[];truncated=False
    for i,(offset,z) in enumerate(((0,x[:cut]),(cut/RATE,x[cut:]))):
        end=offset+len(z)/RATE
        local=[dict(t,start=max(t["start"],offset)-offset,end=min(t["end"],end)-offset)
               for t in independent if t["end"]>offset and t["start"]<end]
        r=transcribe_or_review(client,model,z,local)
        requires_review=requires_review or bool(r.get("asr_review_required"))
        if r.get("backend"):backends.add(r["backend"])
        truncated=truncated or bool(r.get("generation_truncated"))
        unplaced.extend(dict(item,part_offset=offset) for item in r.get("unplaced_segments",[]))
        for seg in r.get("segments",[]):
            seg["start"]+=offset;seg["end"]+=offset
            seg["speaker"]=f"part{i}/"+seg.get("speaker","未知")
            for w in seg.get("words",[]):w["start"]+=offset;w["end"]+=offset
        parts.extend(r.get("segments",[]))
    result={"text":"".join(z["text"] for z in parts),"segments":parts,
            "tail_speech_review_seconds":round(tail_speech(independent,parts),2)}
    if backends:
        result["backend"]=next(iter(backends)) if len(backends)==1 else "+".join(sorted(backends))
    if requires_review:
        reason="invalid_timestamp_or_token_limit" if unplaced or truncated else "partial_no_speech_after_asr_error"
        result.update(asr_review_required=True,review_reason=reason)
    if unplaced or truncated:
        result.update(unplaced_segments=unplaced,generation_truncated=truncated)
    return result


def transcribe_with_tail_check(client,model,x,independent):
    try:
        result=transcribe_or_review(client,model,x,independent)
    except httpx.HTTPStatusError as exc:
        # A single bounded retry for the native model's 503: shorter real audio
        # can recover from invalid/empty output. Other errors remain failures.
        if exc.response.status_code!=503 or "moss" not in model.lower() or len(x)<100*RATE:
            raise
        result=repair_in_two(client,model,x,independent)
        result.update(repair="failed_split",initial_error="HTTP503")
        return result
    gap=tail_speech(independent,result.get("segments",[]))
    result["tail_speech_review_seconds"]=round(gap,2)
    timing_problem=bool(result.get("unplaced_segments") or result.get("generation_truncated"))
    if "moss" not in model.lower() or (gap<6 and not timing_problem) or len(x)<100*RATE:return result
    # When an independent detector identifies substantial omitted late speech,
    # use a shorter retry only if it actually improves coverage.
    try:
        repaired=repair_in_two(client,model,x,independent)
    except httpx.HTTPStatusError:
        result["repair"]="tail_split_failed"
        return result
    timing_improved=timing_problem and (
        len(repaired.get("unplaced_segments",[]))<len(result.get("unplaced_segments",[]))
        or (result.get("generation_truncated") and not repaired.get("generation_truncated")))
    if repaired["tail_speech_review_seconds"]<=gap-3 or (timing_improved and repaired["tail_speech_review_seconds"]<=gap+2):
        repaired.update(repair="timing_split" if timing_improved else "tail_split",initial_joint_result=result)
        return repaired
    result["repair"]="tail_split_no_improvement"
    return result


def completed_source_duration(c,asset,revision,sha,model):
    source=c.execute("SELECT state,duration FROM sources WHERE asset=? AND revision=? AND sha=?",
                     (asset,revision,sha)).fetchone()
    if not source or source["state"]!="complete" or source["duration"] is None:return None
    duration=float(source["duration"])
    row=c.execute("SELECT COUNT(*) n,MIN(idx) first_idx,MAX(idx) last_idx,MIN(start) first_start,"
                  "MAX(start+duration) final_end,SUM(duration) covered FROM chunks WHERE sha=? AND model=?",
                  (sha,model)).fetchone()
    if row["n"] and row["first_idx"]==0 and row["last_idx"]==row["n"]-1 and abs(row["first_start"])<.0001 and abs(row["final_end"]-duration)<.0001 and abs(row["covered"]-duration)<.0001:
        return duration
    return None


def run(model,db=DB,threshold=DEFAULT_THRESHOLD,fixture=None,prefetch=False):
    if fixture is None or Path(db).resolve()==DB.resolve():
        raise ValueError("Legacy native history run is retired; only isolated benchmark fixtures are supported.")
    init(db)
    chunk_seconds=CHUNK_SECONDS
    if fixture:
        sha=hashlib.sha256(Path(fixture).read_bytes()).hexdigest()
        items=[{"id":"public-fixture","contentRevision":sha,"fixture":str(fixture)}]
    else:items=assets()
    with httpx.Client(base_url="http://127.0.0.1:18765",timeout=1800,trust_env=False) as client:
        if not fixture:
            # Let the desktop service load its history endpoints before the long batch.
            until=time.monotonic()+900
            print("WAITING_FOR_HISTORY_UI",flush=True)
            while time.monotonic()<until:
                try:
                    if client.get("/api/history/status",timeout=5).is_success:break
                except httpx.RequestError:pass
                time.sleep(5)
            hold=ROOT/"data"/"history-benchmark-hold.flag"
            if hold.exists():print("WAITING_FOR_REQUESTED_BENCHMARK",flush=True)
            while hold.exists() and time.time()-hold.stat().st_mtime<7200:
                time.sleep(10)
            plan=ROOT/"data"/"history-plan.json"
            if plan.exists():
                selected=json.loads(plan.read_text(encoding="utf-8-sig"))
                model=selected.get("model",model)
                chunk_seconds=int(selected.get("chunk_seconds",CHUNK_SECONDS))
            if not 45<=chunk_seconds<=300:raise ValueError("Chunk limit")
            print("HISTORY_BATCH_RUNNING",flush=True)
        for a in items:
            aid=a["id"];rev=str(a.get("contentRevision") or a.get("sha256") or "unknown")
            try:
                if fixture:p,sha,timeline=Path(a["fixture"]),a["contentRevision"],[]
                else:p,sha,timeline=local_asset(a)
                with connection(db) as c:
                    c.execute("INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?,?,?)",(aid,rev,sha,str(p),json.dumps(timeline),None,"processing"))
                    complete=completed_source_duration(c,aid,rev,sha,model)
                if complete is not None:
                    print("ASSET_ALREADY_COMPLETE",round(complete,1),flush=True)
                    continue
                duration=0
                with connection(db) as c:
                    completed={r[0] for r in c.execute("SELECT idx FROM chunks WHERE sha=? AND model=?",(sha,model))}
                from qwen_engine import diarize
                for idx,offset,x,independent,prep_s in prepared_chunks(audio_chunks(p,chunk_seconds),completed,diarize,prefetch):
                    duration=offset+len(x)/RATE
                    if idx in completed:continue
                    t=time.perf_counter()
                    result=transcribe_with_tail_check(client,model,x,independent)
                    infer_s=time.perf_counter()-t
                    t=time.perf_counter()
                    from voice_identity_policy import hold_identity_view
                    with ExitStack() as identity_view,connection(db) as c:
                        tracks=build_tracks(c,sha,idx,x,threshold,result.get("segments",[]),model,independent,
                                            before_assign=lambda:identity_view.enter_context(hold_identity_view(db)))
                        result["segments"]=attach_global(result.get("segments",[]),tracks,offset)
                        c.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?)",(sha,model,idx,offset,len(x)/RATE,json.dumps(result,ensure_ascii=False)))
                    print("CHUNK_COMPLETE",idx,round(duration,1),flush=True)
                    print("STAGE_SECONDS",json.dumps({"audio":round(len(x)/RATE,3),"cpu_prepare":round(prep_s,3),
                        "gpu_asr_and_possible_retry":round(infer_s,3),"speaker_and_store":round(time.perf_counter()-t,3),
                        "repair":result.get("repair"),"review":bool(result.get("asr_review_required")),
                        "tail_review_s":result.get("tail_speech_review_seconds")}),flush=True)
                    if not fixture and (ROOT/"data"/"history-pause.flag").exists():
                        print("HISTORY_PAUSED_AT_COMMITTED_CHUNK",flush=True);return
                with connection(db) as c:
                    c.execute("UPDATE sources SET duration=?,state='complete' WHERE asset=? AND revision=?",(duration,aid,rev))
                    c.execute("DELETE FROM failures WHERE asset=? AND revision=? AND model=?",(aid,rev,model))
                print("ASSET_COMPLETE",round(duration,1),flush=True)
            except Exception as e:
                error=type(e).__name__
                if isinstance(e,httpx.HTTPStatusError):error+=f"({e.response.status_code})"
                with connection(db) as c:
                    c.execute("INSERT OR REPLACE INTO failures VALUES(?,?,?,?,?)",(aid,rev,model,error,time.time()))
                    c.execute("UPDATE sources SET state='failed' WHERE asset=? AND revision=?",(aid,rev))
                print("ASSET_FAILED",error,flush=True)

def status(db=DB,*,review_chunks=None):
    init(db)
    plan={}
    if Path(db).resolve()==DB.resolve():
        pp=ROOT/"data"/"history-plan.json"
        if pp.exists():plan=json.loads(pp.read_text(encoding="utf-8-sig"))
    with connection(db) as c:
        processed=c.execute("SELECT COALESCE(SUM(duration),0) FROM chunks WHERE model=?",(plan["model"],)).fetchone()[0] if plan.get("model") else c.execute("SELECT COALESCE(SUM(duration),0) FROM chunks").fetchone()[0]
        return {"catalog_assets":plan.get("assetCount"),"catalog_seconds":plan.get("estimatedSeconds"),"selected_model":plan.get("model"),"processed_seconds":processed,
                "sources":c.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
                "completed_sources":c.execute("SELECT COUNT(*) FROM sources WHERE state='complete'").fetchone()[0],
                "chunks":c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
                "review_chunks":review_chunks if review_chunks is not None else c.execute("SELECT COUNT(*) FROM chunks WHERE json_extract(result,'$.tail_speech_review_seconds')>=6 OR json_extract(result,'$.asr_review_required')=1").fetchone()[0],
                "audio_seconds":c.execute("SELECT COALESCE(SUM(duration),0) FROM (SELECT sha,MAX(duration) AS duration FROM sources GROUP BY sha)").fetchone()[0],
                "speakers":c.execute("SELECT COUNT(*) FROM speakers").fetchone()[0],
                "candidates_7min":c.execute("SELECT COUNT(*) FROM speakers WHERE name IS NULL AND seconds>=420").fetchone()[0],
                "failures":c.execute("SELECT COUNT(*) FROM failures").fetchone()[0]}

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--status",action="store_true")
    p.add_argument("--prefetch",action="store_true",help="Overlap CPU analysis with next GPU chunk")
    p.add_argument("--model")
    p.add_argument("--threshold",type=float,default=DEFAULT_THRESHOLD)
    p.add_argument("--fixture",type=Path)
    p.add_argument("--db",type=Path,default=DB)
    args=p.parse_args()
    if args.fixture and args.db.resolve()==DB.resolve():p.error("Public fixture requires separate database")
    if args.status:print(json.dumps(status(args.db)))
    elif args.model:run(args.model,args.db,args.threshold,args.fixture,args.prefetch)
    else:p.error("Choose --status or --model after benchmark")
