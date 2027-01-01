"""Durable local-file transcription queue, distinct from read-only Auday history.

The sole history BF16 supervisor owns processing. This module never starts a
model/service, inserts history sources or modifies global speaker identity.
"""
from pathlib import Path
from contextlib import closing
import hashlib,json,math,re,sqlite3,time,uuid,shutil

PROFILE="moss-vllm-bf16-c4-bf16-kv"
SERVICE_PROFILE="vllm0271-v1-flashinfer-bf16-audit-s8-ctx12288-mem060"
MODEL="itazap/MOSS-Transcribe-Diarize-HF"
UPLOAD_RATE=16000
MAX_UPLOAD_SECONDS=12*3600  # independent long-file queue, not phone/native limit
COPY_BLOCK=1024*1024
STATES=("queued","processing","failed","completed","review_required")
ID=re.compile(r"[a-f0-9]{32}")


def db_path(root):return Path(root)/"data"/"voicedesk.sqlite"


def digest(path):
    with Path(path).open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()


def ensure_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS local_import_jobs(
        recording_id TEXT PRIMARY KEY, profile TEXT NOT NULL, state TEXT NOT NULL,
        original_sha TEXT NOT NULL, wav_sha TEXT NOT NULL, created REAL NOT NULL,
        updated REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        owner_token TEXT, owner_pid INTEGER, error_code TEXT, provenance TEXT,
        unplaced TEXT, evidence TEXT, processed_seconds REAL NOT NULL DEFAULT 0, chunks_done INTEGER NOT NULL DEFAULT 0)""")
    columns={r[1] for r in c.execute("PRAGMA table_info(local_import_jobs)")}
    for name,definition in (("evidence","TEXT"),("processed_seconds","REAL NOT NULL DEFAULT 0"),("chunks_done","INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:c.execute(f"ALTER TABLE local_import_jobs ADD COLUMN {name} {definition}")


def configured(root):
    try:
        p=json.loads((Path(root)/"data"/"history-plan.json").read_text(encoding="utf-8-sig"))
        return p.get("model")==MODEL and p.get("execution_profile")==PROFILE
    except (OSError,ValueError,TypeError,AttributeError):return False


def queue_counts(root):
    result={s:0 for s in STATES}
    path=db_path(root)
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as c:
            c.execute("PRAGMA query_only=ON")
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_import_jobs'").fetchone():
                for state,n in c.execute("SELECT state,COUNT(*) FROM local_import_jobs GROUP BY state"):
                    if state in result:result[state]=n
    result["remaining"]=result["queued"]+result["processing"]
    return result


def enqueue_recording(root,rid,title,duration,model,original_path,wav_path):
    if not ID.fullmatch(rid) or model!=MODEL or not math.isfinite(duration) or duration<=0:raise ValueError("Invalid local recording")
    root=Path(root).resolve()
    original=Path(original_path).resolve();wav=Path(wav_path).resolve()
    if original!=root/"data"/"originals"/rid or wav!=root/"data"/"audio"/(rid+".wav"):raise ValueError("Unexpected local recording path")
    original_sha=digest(original);wav_sha=digest(wav);now=time.time()
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c, c:
        ensure_table(c)
        c.execute("INSERT INTO recordings VALUES(?,?,?,?,?,?,?)",(rid,title,now,duration,"queued",model,None))
        c.execute("""INSERT INTO local_import_jobs(recording_id,profile,state,original_sha,wav_sha,created,updated)
            VALUES(?,?,?,?,?,?,?)""",(rid,PROFILE,"queued",original_sha,wav_sha,now,now))


def prepare_upload(root,fileobj,title):
    """Stream original bytes then incremental decode. No whole-file RAM load.
    On decode failure retain exact completed original and expose an import_failed row.
    """
    import av
    import numpy as np
    import soundfile as sf
    root=Path(root).resolve();rid=uuid.uuid4().hex
    original=root/"data"/"originals"/rid
    wav=root/"data"/"audio"/(rid+".wav")
    raw_part=original.with_suffix(".partial");wav_part=wav.with_suffix(".wav.partial")
    size=0
    with raw_part.open("xb") as out:
        while True:
            b=fileobj.read(COPY_BLOCK)
            if not b:break
            if size==0 or size//(64*COPY_BLOCK)!=(size+len(b))//(64*COPY_BLOCK):
                if shutil.disk_usage(original.parent).free<2*1024**3:raise OSError("Insufficient storage for original")
            out.write(b);size+=len(b)
    if not size:raise ValueError("空文件")
    raw_part.rename(original)
    count=0
    try:
        with av.open(str(original)) as container, sf.SoundFile(wav_part,mode="w",samplerate=UPLOAD_RATE,channels=1,subtype="PCM_16",format="WAV") as out:
            rs=av.AudioResampler(format="fltp",layout="mono",rate=UPLOAD_RATE)
            def write(frames):
                nonlocal count
                for v in frames:
                    samples=v.to_ndarray().reshape(-1).astype(np.float32,copy=False)
                    if not np.all(np.isfinite(samples)):raise ValueError("Invalid decoded samples")
                    previous=count;count+=len(samples)
                    if previous==0 or (2*previous)//(64*COPY_BLOCK)!=(2*count)//(64*COPY_BLOCK):
                        if shutil.disk_usage(wav.parent).free<512*COPY_BLOCK:raise OSError("Insufficient storage for derived audio")
                    if count>MAX_UPLOAD_SECONDS*UPLOAD_RATE:raise ValueError("文件超过本机队列 12 小时上限")
                    out.write(np.clip(samples,-1.,1.))
            for frame in container.decode(audio=0):write(rs.resample(frame))
            write(rs.resample(None))
        if count<=0:raise ValueError("Empty audio")
        wav_part.rename(wav)
    except Exception:
        # Only remove our own incomplete derived wave. Original remains intact.
        if wav_part.is_file():wav_part.unlink()
        with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
            c.execute("INSERT INTO recordings VALUES(?,?,?,?,?,?,?)",(rid,title,time.time(),0.,"import_failed",MODEL,
              "原始文件已保存；未能生成有效音频，或超过 12 小时上限。可下载原件。"))
        return rid
    enqueue_recording(root,rid,title,count/UPLOAD_RATE,MODEL,original,wav)
    return rid


def _lease(root,token,pid,require_ready=True):
    if not isinstance(token,str) or not ID.fullmatch(token) or not isinstance(pid,int) or pid<=0:
        raise ValueError("Invalid supervisor identity")
    data=Path(root)/"data"
    try:
        lease=json.loads((data/"history-vllm-lease.json").read_text(encoding="utf-8-sig"))
        heartbeat=json.loads((data/"history-vllm-heartbeat.json").read_text(encoding="utf-8-sig"))
    except (OSError,ValueError,TypeError) as exc:raise RuntimeError("Local import requires an active BF16 owner") from exc
    if any(x.get("lease_token")!=token or x.get("worker_pid")!=pid for x in (lease,heartbeat)):
        raise RuntimeError("Local import owner mismatch")
    if require_ready and (lease.get("state")!="ready" or lease.get("audit_verified") is not True
         or lease.get("execution_profile")!=PROFILE or lease.get("profile")!=SERVICE_PROFILE
         or lease.get("client_concurrency")!=4 or not 0<=time.time()-float(heartbeat.get("updated_unix",0))<=30):
        raise RuntimeError("Local import BF16 owner not ready")
    return lease


def claim_next(root,lease_token,worker_pid):
    root=Path(root).resolve();_lease(root,lease_token,worker_pid)
    if not db_path(root).is_file():return None
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
        c.row_factory=sqlite3.Row;ensure_table(c);c.execute("BEGIN IMMEDIATE")
        # Previous-owner processing can be reclaimed only under a newly
        # verified unique owner; the same active owner never claims twice.
        row=c.execute("""SELECT j.*,r.duration,r.engine FROM local_import_jobs j JOIN recordings r ON r.id=j.recording_id
          WHERE j.profile=? AND (j.state='queued' OR (j.state='processing' AND (j.owner_token IS NULL OR j.owner_token<>?)))
          ORDER BY j.created,j.recording_id LIMIT 1""",(PROFILE,lease_token)).fetchone()
        if row is None:return None
        rid=row["recording_id"]
        if not ID.fullmatch(rid) or row["engine"]!=MODEL:raise RuntimeError("Unexpected local recording identity")
        # A previously populated/edited record must never be silently replaced.
        if c.execute("SELECT 1 FROM segments WHERE recording_id=? LIMIT 1",(rid,)).fetchone():
            raise RuntimeError("Local import already has transcript rows")
        c.execute("""UPDATE local_import_jobs SET state='processing',owner_token=?,owner_pid=?,attempts=attempts+1,updated=?,error_code=NULL,processed_seconds=0,chunks_done=0
            WHERE recording_id=?""",(lease_token,worker_pid,time.time(),rid))
        c.execute("UPDATE recordings SET status='processing',error=NULL WHERE id=?",(rid,))
    job={"id":rid,"wav_path":root/"data"/"audio"/(rid+".wav"),"original_path":root/"data"/"originals"/rid,
         "duration":float(row["duration"]),"model":MODEL,"execution_profile":PROFILE,
         "wav_sha256":row["wav_sha"],"original_sha256":row["original_sha"],"attempt":row["attempts"]+1}
    try:
        if digest(job["wav_path"])!=job["wav_sha256"] or digest(job["original_path"])!=job["original_sha256"]:
            raise ValueError("Input integrity mismatch")
    except (ValueError,OSError):
        fail(root,job,lease_token,worker_pid,"input_integrity_failed")
        return claim_next(root,lease_token,worker_pid)
    return job


def _owned_row(c,job,token,pid):
    row=c.execute("""SELECT j.recording_id,r.duration FROM local_import_jobs j JOIN recordings r ON r.id=j.recording_id
       WHERE j.recording_id=? AND j.state='processing' AND j.owner_token=? AND j.owner_pid=?""",(job["id"],token,pid)).fetchone()
    if not row:raise RuntimeError("Local import claim no longer owned")
    return float(row[1])


def _code(code):
    return code if isinstance(code,str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}",code) else "processing_failed"


def report_progress(root,job,lease_token,worker_pid,processed_seconds,chunks_done):
    _lease(root,lease_token,worker_pid)
    seconds=float(processed_seconds)
    if not math.isfinite(seconds) or seconds<0 or not isinstance(chunks_done,int) or chunks_done<0:
        raise ValueError("Invalid local import progress")
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
        c.execute("BEGIN IMMEDIATE");duration=_owned_row(c,job,lease_token,worker_pid)
        if seconds>duration+.1:raise ValueError("Local progress exceeds recording")
        c.execute("""UPDATE local_import_jobs SET processed_seconds=MAX(processed_seconds,?),
             chunks_done=MAX(chunks_done,?),updated=? WHERE recording_id=?""",
             (min(seconds,duration),chunks_done,time.time(),job["id"]))


def release(root,job,lease_token,worker_pid):
    _lease(root,lease_token,worker_pid,require_ready=False)
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
        c.execute("BEGIN IMMEDIATE");_owned_row(c,job,lease_token,worker_pid)
        c.execute("UPDATE local_import_jobs SET state='queued',owner_token=NULL,owner_pid=NULL,processed_seconds=0,chunks_done=0,updated=? WHERE recording_id=?",(time.time(),job["id"]))
        c.execute("UPDATE recordings SET status='queued',error=NULL WHERE id=?",(job["id"],))


def fail(root,job,lease_token,worker_pid,code):
    _lease(root,lease_token,worker_pid,require_ready=False)
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
        c.execute("BEGIN IMMEDIATE");_owned_row(c,job,lease_token,worker_pid)
        c.execute("UPDATE local_import_jobs SET state='failed',owner_token=NULL,owner_pid=NULL,updated=?,error_code=? WHERE recording_id=?",
                  (time.time(),_code(code),job["id"]))
        c.execute("UPDATE recordings SET status='failed',error=? WHERE id=?",("本机后台转录未完成，原始音频已保存。",job["id"]))


def complete(root,job,lease_token,worker_pid,segments,provenance,*,review_required=False,unplaced_segments=None):
    _lease(root,lease_token,worker_pid)
    if not isinstance(provenance,dict) or provenance.get("execution_profile")!=PROFILE:
        raise ValueError("Actual BF16 profile provenance required")
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
        c.execute("BEGIN IMMEDIATE");duration=_owned_row(c,job,lease_token,worker_pid)
        if c.execute("SELECT 1 FROM segments WHERE recording_id=? LIMIT 1",(job["id"],)).fetchone():
            raise RuntimeError("Existing local transcript preserved")
        accepted=[];unplaced=[]
        def keep_unplaced(row):
            if isinstance(row,dict) and isinstance(row.get("text"),str) and row["text"].strip():
                unplaced.append({k:row[k] for k in ("text","speaker","raw_start","raw_end","part_offset","chunk_index","chunk_offset","chunk_idx","chunk_offset_s","offset_seconds","timebase","raw_fragment","reason") if k in row})
        for row in segments:
            try:
                start=float(row["start"]);end=float(row["end"]);speaker=row["speaker"];text=row["text"]
                valid=(math.isfinite(start) and math.isfinite(end) and 0<=start<duration and start<end<=duration+.1 and
                       isinstance(speaker,str) and bool(speaker.strip()) and isinstance(text,str) and bool(text.strip()))
            except (KeyError,TypeError,ValueError):valid=False
            if not valid:keep_unplaced(row);review_required=True;continue
            accepted.append((job["id"],start,min(end,duration),speaker,text))
        for row in unplaced_segments or []:keep_unplaced(row)
        review_required=bool(review_required or unplaced)
        # No empty "completed" result without a factual no-speech determination.
        no_speech=provenance.get("no_speech_detected") is True
        if not accepted and not no_speech:review_required=True
        status="review_required" if review_required else "completed"
        allowed=("execution_profile","profile","backend","chunks","fallback_count","no_speech_detected","repair_count","review_chunks")
        public={k:provenance[k] for k in allowed if k in provenance}
        public["global_identity_pending"]=True
        public["review_required"]=review_required
        c.executemany("INSERT INTO segments(recording_id,start,end,speaker,text) VALUES(?,?,?,?,?)",accepted)
        evidence=provenance.get("chunk_provenance")
        c.execute("""UPDATE local_import_jobs SET state=?,owner_token=NULL,owner_pid=NULL,updated=?,provenance=?,unplaced=?,evidence=?,processed_seconds=?
              WHERE recording_id=?""",(status,time.time(),json.dumps(public,ensure_ascii=False),json.dumps(unplaced,ensure_ascii=False),
                 json.dumps(evidence,ensure_ascii=False) if evidence is not None else None,duration,job["id"]))
        c.execute("UPDATE recordings SET status=?,error=? WHERE id=?",(status,"部分输出待核查；原件及可验证片段已保留。" if review_required else None,job["id"]))


def retry(root,rid):
    with closing(sqlite3.connect(db_path(root),timeout=20)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        r=c.execute("SELECT state FROM local_import_jobs WHERE recording_id=?",(rid,)).fetchone()
        if r is None:return False
        if r[0]!="failed":raise ValueError("Only failed queued imports can be retried")
        c.execute("UPDATE local_import_jobs SET state='queued',owner_token=NULL,owner_pid=NULL,error_code=NULL,processed_seconds=0,chunks_done=0,updated=? WHERE recording_id=?",(time.time(),rid))
        c.execute("UPDATE recordings SET status='queued',error=NULL WHERE id=?",(rid,))
        return True


def info(c,rid,detail=False):
    row=c.execute("SELECT profile,state,attempts,provenance,unplaced,processed_seconds,chunks_done FROM local_import_jobs WHERE recording_id=?",(rid,)).fetchone()
    if row is None:return None
    result={"profile":row[0],"state":row[1],"attempts":row[2],"processing_backend":None,"global_identity_pending":True,"processed_seconds":row[5],"chunks_done":row[6]}
    if row[3]:
        value=json.loads(row[3]);result["processing_backend"]=value.get("backend");result["provenance"]=value
    if detail and row[4]:result["unplaced_segments"]=json.loads(row[4])
    return result
