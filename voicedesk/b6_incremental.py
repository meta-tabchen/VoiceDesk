"""Local durable verified-source B6 job queue. No runtime is assumed installed.

Only an explicitly configured, hash-pinned extractor/scorer runs. Production
history gets GPU priority; a successful worker creates an inactive B6 preview.
"""
from pathlib import Path
from contextlib import closing,contextmanager
import hashlib,json,os,sqlite3,subprocess,time,uuid
from identity_overlay import active,overlay_path,read_db,canonical,digest
from b6_overlay import MODEL,MODEL_SHA,JOINED_POLICY,stage_b6_overlay
from b6_policy_c import POLICY_C
from assistant_search_index import signature
from analytics_engine import preferred_model

def queue_path(db):return Path(db).with_name("b6-processing.sqlite")
def runtime_path(db):return Path(db).with_name("b6-runtime.json")
def queue_db(db):
    p=queue_path(db);p.parent.mkdir(parents=True,exist_ok=True);c=sqlite3.connect(p,timeout=20);c.row_factory=sqlite3.Row
    c.executescript("""CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,snapshot TEXT NOT NULL,shas TEXT NOT NULL,base_run TEXT,state TEXT NOT NULL,attempt INTEGER NOT NULL,next_at REAL NOT NULL,token TEXT,owner_pid INTEGER,reason TEXT,run_id TEXT,created REAL NOT NULL,updated REAL NOT NULL,owner_boot REAL);""")
    if not any(r[1]=="owner_boot" for r in c.execute("PRAGMA table_info(jobs)")):c.execute("ALTER TABLE jobs ADD COLUMN owner_boot REAL");c.commit()
    return c

def boot_time():
    try:
        import psutil
        return float(psutil.boot_time())
    except (ImportError,OSError,ValueError):return None

def recover_rebooted(db):
    """Only an observed system reboot proves all prior own child PIDs exited.
    Never remove another lease or assume a same-boot crashed scorer is idle."""
    boot=boot_time()
    if boot is None or not queue_path(db).is_file():return
    with closing(queue_db(db)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT * FROM jobs WHERE state='running'").fetchone()
        if not row or row["owner_boot"] is None or abs(boot-row["owner_boot"])<2:return
        p=Path(db).parent/"gpu-benchmark.flag";value="b6-incremental:"+str(row["token"])
        if p.is_file() and p.read_text("utf-8")==value:p.unlink()
        c.execute("UPDATE jobs SET state='retry',reason='rebooted owner; resume verified artifact',next_at=?,token=NULL,owner_pid=NULL,updated=? WHERE id=?",(time.time(),time.time(),row["id"]))

def source_snapshot(db):
    with closing(read_db(db)) as c:
        rows=sorted(tuple(r) for r in c.execute("SELECT asset,revision,sha,duration,state FROM sources"))
    return dict(sources=rows,history_signature=signature(db),asr_model=preferred_model(db))

def active_base(db):
    path=overlay_path(db)
    if not path.is_file():return None
    with closing(read_db(path)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='overlay_run_metadata'").fetchone():return None
        r=c.execute("""SELECT r.id,r.enrollment_revision,m.audit FROM overlay_events e JOIN overlay_runs r ON r.id=e.run_id JOIN overlay_run_metadata m ON m.run_id=r.id
                         WHERE e.id=(SELECT MAX(id) FROM overlay_events)""").fetchone()
        return dict(id=r[0],enrollment_revision=r[1],audit=json.loads(r[2])) if r else None

def status(db):
    if not queue_path(db).is_file():return dict(state="not_queued",pending=0,model=MODEL,model_sha=MODEL_SHA)
    with closing(read_db(queue_path(db))) as c:
        row=c.execute("SELECT state,attempt,reason,run_id,shas FROM jobs ORDER BY created DESC LIMIT 1").fetchone()
        pending=c.execute("SELECT count(*) FROM jobs WHERE state IN ('pending','running','retry')").fetchone()[0]
    return dict(state=row["state"] if row else "not_queued",pending=pending,model=MODEL,model_sha=MODEL_SHA,
                source_count=len(json.loads(row["shas"])) if row else 0,attempt=row["attempt"] if row else 0,reason=row["reason"] if row else None,
                run_id=row["run_id"] if row else None,legacy_fallback=False)

def enqueue_verified(db,*,force_full=False):
    recover_rebooted(db)
    rows,revision=active(overlay_path(db))
    if not any(r["encoder"]==MODEL for r in rows):return dict(state="no_b6_gallery")
    snap=source_snapshot(db);snap["enrollment_revision"]=revision
    if any(r[4]!="complete" for r in snap["sources"]):return dict(state="waiting_for_verified_moss")
    base=active_base(db)
    if base and (base["enrollment_revision"]!=revision or base["audit"].get('asr_model')!=snap['asr_model']):base=None
    if force_full:base=None
    prior={tuple(r) for r in base["audit"].get("source_snapshot",[]) if r[2] in set(base["audit"].get("covered_source_shas",[]))} if base else set()
    shas=sorted({r[2] for r in snap["sources"] if tuple(r) not in prior})
    # Old active snapshot already covered this immutable source set.
    if base and not shas:
        old_signature=(base['audit'].get('source_freeze') or [None,None])[1]
        if old_signature and canonical(old_signature[0])==canonical(snap['history_signature']):return dict(state='up_to_date',pending=0,base_run=base['id'])
        base=None;shas=sorted({r[2] for r in snap['sources']})
    if not shas:return dict(state="nothing_verified")
    ident=digest([snap,base["id"] if base else None,shas,MODEL_SHA]);now=time.time()
    with closing(queue_db(db)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM jobs WHERE snapshot=? AND base_run IS NULL AND state IN ('pending','retry','running')",(canonical(snap),)).fetchone():return status(db)
        c.execute("INSERT OR IGNORE INTO jobs(id,snapshot,shas,base_run,state,attempt,next_at,token,owner_pid,reason,run_id,created,updated) VALUES(?,?,?,?, 'pending',0,?,NULL,NULL,NULL,NULL,?,?)",(ident,canonical(snap),canonical(shas),base["id"] if base else None,now,now,now))
        # Keep running jobs untouched. Idle stale jobs no longer represent the newest snapshot.
        c.execute("UPDATE jobs SET state='superseded',reason='new verified source snapshot',updated=? WHERE id<>? AND state IN ('pending','retry')",(now,ident))
    return status(db)

def file_hash(p):
    with Path(p).open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()

def load_runtime(db):
    p=runtime_path(db)
    if not p.is_file():return None
    r=json.loads(p.read_text("utf-8-sig"))
    if r.get("enabled") is not True:return None
    if r.get("model")!=MODEL or r.get("model_sha")!=MODEL_SHA:raise ValueError("Runtime model differs from frozen B6")
    if r.get("match_policy") not in (None,POLICY_C):raise ValueError("Unknown named matching policy")
    if r.get("joined_policy") not in (None,JOINED_POLICY):raise ValueError("Unknown joined policy")
    keys=("extractor","scorer","extractor_python","scorer_python","model_path","gallery","gallery_embeddings")
    if r.get("joined_policy")==JOINED_POLICY:keys+=("joined_extractor",)
    if r.get("match_policy")==POLICY_C:keys+=("match_policy_script",)
    if r.get("match_policy")==POLICY_C and Path(r["match_policy_script"]).resolve()!=Path(__file__).with_name("b6_policy_c.py").resolve():raise ValueError("C policy runtime must use pinned project script")
    if r.get("source_cache"):keys+=("source_cache_script","prefetch_script")
    if r.get("source_cpu_enabled"):keys+=("source_cpu_worker","source_publish_script")
    for key in keys:
        path=Path(r[key]).resolve()
        if not path.is_file() or file_hash(path)!=r["hashes"][key]:raise ValueError("Runtime artifact changed: "+key)
    if r.get("source_cache") and (Path(r["source_cache_script"]).resolve()!=Path(__file__).with_name("b6_source_cache.py").resolve() or Path(r["prefetch_script"]).resolve()!=Path(__file__).with_name("b6_prefetch.py").resolve()):raise ValueError("Source cache runtime differs from pinned local scripts")
    if r.get("source_cpu_enabled") and (Path(r["source_cpu_worker"]).resolve()!=Path(__file__).with_name("b6_source_worker.py").resolve() or Path(r["source_publish_script"]).resolve()!=Path(__file__).with_name("b6_source_publish.py").resolve()):raise ValueError("Source CPU runtime differs from pinned local scripts")
    if r["hashes"]["model_path"]!=MODEL_SHA:raise ValueError("B6 model weights changed")
    if int(r.get('timeout_seconds',3600))<3120:raise ValueError('B6 wrapper deadline requires a bounded drain window')
    if int(r.get('min_free_mib',7000))<7000:raise ValueError('B6 runtime minimum GPU headroom is 7000 MiB')
    return r

def guard_available(db):
    d=Path(db).parent
    return not any((d/n).exists() for n in ("gpu-benchmark.flag","history-vllm-lease.json","history-vllm-heartbeat.json"))

def production_preflight(db,r):
    from urllib.request import urlopen
    # The app and model provider must both be idle enough for this independent
    # benchmark-style lease. Do not guess that an unreachable app is idle.
    try:
        with urlopen("http://127.0.0.1:18765/api/status",timeout=3) as f:app=json.load(f)
        with urlopen("http://127.0.0.1:18765/api/tasks/status",timeout=3) as f:task=json.load(f)
        if app.get("moss_loaded") or app.get("gpu_benchmark") or app.get("history_vllm_reserved") or task.get("state") not in ("complete","stopped","paused"):return False
        smi=subprocess.run(["nvidia-smi","--query-gpu=memory.free,utilization.gpu","--format=csv,noheader,nounits"],capture_output=True,text=True,timeout=4,check=True)
        free,util=map(float,smi.stdout.strip().splitlines()[0].split(","))
        return free>=int(r.get("min_free_mib",7000)) and util<=int(r.get("max_background_util",8))
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):return False

@contextmanager
def gpu_lease(db,token):
    p=Path(db).parent/"gpu-benchmark.flag";value="b6-incremental:"+token
    if not guard_available(db):raise BlockingIOError("GPU owner busy")
    fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL)
    preserve=False
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:f.write(value)
        if any((p.parent/n).exists() for n in ("history-vllm-lease.json","history-vllm-heartbeat.json")):raise BlockingIOError("History owner busy")
        yield
    except subprocess.TimeoutExpired:
        # Windows wrapper timeout does not prove its WSL child drained.
        preserve=True;raise
    finally:
        if not preserve and p.is_file() and p.read_text("utf-8")==value:p.unlink()

def child_runner(cmd,timeout):
    result=subprocess.run(cmd,timeout=timeout,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)|getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0))
    if result.returncode:raise ValueError("B6 tool exited "+str(result.returncode))

def process_once(db,*,runtime=None,runner=child_runner,stage=stage_b6_overlay,preflight=production_preflight):
    """One owned job only. A pending preview never enables itself."""
    db=Path(db);recover_rebooted(db);r=runtime or load_runtime(db)
    if not r:return dict(state="awaiting_pinned_b6_runtime")
    base=active_base(db)
    if base:
        with closing(read_db(overlay_path(db))) as c:active_policy=json.loads(c.execute("select policy from overlay_run_metadata where run_id=?",(base["id"],)).fetchone()[0]).get("match_policy")
        if active_policy!=r.get("match_policy"):return dict(state="awaiting_pinned_matching_policy",reason="verified_policy_must_not_downgrade")
    joined=r.get("joined_policy")==JOINED_POLICY
    if base and base["audit"].get("decision_policy")==JOINED_POLICY and not joined:
        return dict(state="awaiting_pinned_joined_runtime",reason="verified_policy_must_not_downgrade")
    if not queue_path(db).is_file():return dict(state="nothing_queued")
    token=uuid.uuid4().hex;now=time.time()
    with closing(queue_db(db)) as c,c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():return dict(state="worker_owned")
        job=c.execute("SELECT * FROM jobs WHERE state IN ('pending','retry') AND next_at<=? ORDER BY created DESC LIMIT 1",(now,)).fetchone()
        if not job:return dict(state="nothing_due")
        c.execute("UPDATE jobs SET state='running',token=?,owner_pid=?,owner_boot=?,updated=? WHERE id=?",(token,os.getpid(),boot_time(),now,job["id"]))
    ident=job["id"];snap=json.loads(job["snapshot"]);shas=json.loads(job["shas"]);run_dir=Path(r["run_root"]).resolve()/ident
    run_dir.mkdir(parents=True,exist_ok=True);allowlist=run_dir/"sha-allowlist.json";allowlist.write_text(canonical(shas),encoding="utf-8")
    root=db.parent.parent;timeout=int(r.get("timeout_seconds",3600))
    def current():
        s=source_snapshot(db);s["enrollment_revision"]=active(overlay_path(db))[1];return canonical(s)==canonical(snap)
    try:
        if not current():raise ValueError("Verified source changed; enqueue newest snapshot")
        if not guard_available(db):raise BlockingIOError("GPU owner busy")
        # Use verified per-source CPU evidence already prepared while MOSS ran.
        cache_args=["--source-cache",str(Path(r["source_cache"]).resolve())] if r.get("source_cache") else []
        # Keep GPU available for any production history work during CPU extraction.
        runner([r["extractor_python"],r["extractor"],"--root",str(root),"--run-dir",str(run_dir),"--sha-allowlist",str(allowlist),"--model",snap["asr_model"]]+cache_args,timeout)
        progress=json.loads((run_dir/"extract-progress.json").read_text("utf-8-sig"))
        if progress.get("complete") is not True:raise ValueError("B6 extraction incomplete")
        if joined:
            runner([r["extractor_python"],r["joined_extractor"],"--root",str(root),"--run-dir",str(run_dir)]+cache_args,timeout)
            jp=json.loads((run_dir/"joined"/"extraction-complete.json").read_text("utf-8-sig"))
            if jp.get("complete") is not True:raise ValueError("B6 joined extraction incomplete")
        if not current():raise ValueError("Verified source changed during extraction")
        if not preflight(db,r):raise BlockingIOError('Production GPU busy or not verifiable')
        cmd=[r["scorer_python"],r["scorer"],"--run-dir",str(run_dir),"--gallery",r["gallery"],"--gallery-embeddings",r["gallery_embeddings"],"--model-path",r["model_path"],"--guard-file",str(db.parent/"gpu-benchmark.flag")]
        with gpu_lease(db,token):
            runner(cmd,timeout)
            if joined:
                if not current():raise ValueError("Verified source changed before joined scoring")
                runner(cmd+["--joined"],timeout)
                result_marker=json.loads((run_dir/"joined"/"b6-shadow-progress.json").read_text("utf-8-sig"))
                if result_marker.get("complete") is not True:raise ValueError("B6 joined scoring incomplete")
        if not current():raise ValueError("Verified source changed during scoring")
        join_args=dict(joined_research_db=run_dir/"joined"/"b6-shadow.sqlite",joined_batch_paths=sorted((run_dir/"joined"/"batches").glob("batch-*.json"))) if joined else {}
        policy_args={"match_policy":r["match_policy"]} if r.get("match_policy") else {}
        result=stage(db,run_dir/"b6-shadow.sqlite",sorted((run_dir/"batches").glob("batch-*.json")),run_dir/"source-groups.json",base_run=job["base_run"],expected_new_shas=set(shas),**join_args,**policy_args)
        from b6_automatic import try_activate_incremental
        try:activation=try_activate_incremental(db,result["run_id"],job["base_run"])
        except (ValueError,KeyError,sqlite3.Error):activation=dict(activated=False,reason="activation_revalidation_failed")
        final="active" if activation["activated"] else "preview_ready"
        with closing(queue_db(db)) as c,c:c.execute("UPDATE jobs SET state=?,run_id=?,reason=?,token=NULL,owner_pid=NULL,updated=? WHERE id=? AND token=?",(final,result["run_id"],activation["reason"],time.time(),ident,token))
        return dict(state=final,active=activation["activated"],run_id=result["run_id"],reason=activation["reason"])
    except (OSError,ValueError,KeyError,sqlite3.Error,subprocess.TimeoutExpired) as e:
        # A timeout while holding our marker leaves the child release unverified.
        guard=db.parent/"gpu-benchmark.flag"
        if isinstance(e,subprocess.TimeoutExpired) and guard.is_file() and guard.read_text("utf-8")=="b6-incremental:"+token:
            with closing(queue_db(db)) as c,c:c.execute("UPDATE jobs SET reason=?,updated=? WHERE id=? AND token=?",("GPU child release unverified after wrapper timeout",time.time(),ident,token))
            return dict(state="worker_owned",reason="gpu_child_release_unverified")
        # A busy or stale owner is never killed or cleared by this worker.
        if job['base_run'] and isinstance(e,ValueError) and str(e).startswith('B6 base '):
            with closing(queue_db(db)) as c,c:c.execute("UPDATE jobs SET state='superseded',reason='full verified replay required',token=NULL,owner_pid=NULL,updated=? WHERE id=? AND token=?",(time.time(),ident,token))
            enqueue_verified(db,force_full=True);return dict(state='full_replay_queued')
        attempts=job["attempt"]+(0 if isinstance(e,BlockingIOError) else 1)
        with closing(queue_db(db)) as c,c:c.execute("UPDATE jobs SET state='retry',attempt=?,reason=?,next_at=?,token=NULL,owner_pid=NULL,updated=? WHERE id=? AND token=?",(attempts,type(e).__name__,time.time()+min(900,60*2**min(4,attempts)),time.time(),ident,token))
        return dict(state="retry",reason=type(e).__name__,attempt=attempts)

def kick(db):
    """App tick may start one pinned worker when explicitly enabled. No model
    loading in the app. Missing configuration simply leaves a durable queue."""
    if not runtime_path(db).is_file():return
    try:
        recover_rebooted(db)
        r=json.loads(runtime_path(db).read_text("utf-8-sig"))
        if r.get("enabled") is not True or not guard_available(db):return
        if status(db)["state"] not in ("pending","retry"):return
        import sys
        subprocess.Popen([sys.executable,str(Path(__file__).resolve()),"--db",str(db),"--run-once"],cwd=str(Path(__file__).resolve().parents[1]),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)|getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0))
    except (OSError,ValueError):return

if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser();p.add_argument("--db",type=Path,required=True);p.add_argument("--run-once",action="store_true")
    args=p.parse_args()
    if not args.run_once:raise SystemExit("Explicit --run-once required")
    print(json.dumps(process_once(args.db),ensure_ascii=False))
