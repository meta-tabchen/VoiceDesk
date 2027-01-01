"""Complete-source CPU prefetch. Poll the durable MOSS completion rows, never
chunk-in-progress. This only prepares audio windows; CUDA and official overlay
activation still require their existing independent verified batch.
"""
from contextlib import closing
from pathlib import Path
import json,sqlite3,time,subprocess,sys
from b6_incremental import active_base,read_db,load_runtime,child_runner,canonical,digest,MODEL_SHA
from task_control import project_lock,TaskConflict


def collect(db,model,base):
    covered=set(base['audit'].get('covered_source_shas',[])) if base else set()
    # Reading only committed, complete physical SHAs makes repeated discovery
    # idempotent even if phone aliases arrive or app exits between polls.
    with closing(read_db(db)) as c:
        rows=c.execute("SELECT sha,MAX(duration) FROM sources WHERE state='complete' AND duration IS NOT NULL GROUP BY sha ORDER BY MIN(rowid)").fetchall()
    return [(r[0],float(r[1])) for r in rows if r[0] not in covered]


def eligible_prefetch(db,model,base,r):
    rows=collect(db,model,base)
    if not r.get('source_cpu_enabled'):return rows
    # Use exactly the same source proof and baseline as the durable CPU queue.
    # A historic source is eligible only when its concrete source or gallery
    # revision changes; do not populate a cache for the initial skipped corpus.
    from b6_source_worker import context,baseline_contains
    from b6_source_publish import proof_many
    ctx=context(db,r)
    if ctx is None:return []
    _,state,rev,_,gallery=ctx
    proofs=proof_many(db,[s for s,_ in rows],model,gallery)
    baseline=r.get('source_cpu_baseline_proofs') or {}
    new=[(s,d) for s,d in rows if s in proofs and not baseline_contains(s,proofs[s],state.revision,rev,baseline,r.get('source_cpu_baseline_core_proofs'))]
    if not new:return []
    from b6_source_publish import valid_publications
    from identity_overlay import overlay_path
    with closing(read_db(overlay_path(db))) as c:published=dict(valid_publications(c,db,state,base['id'],[s for s,d in new]))
    return [(s,d) for s,d in new if s not in published]


def pending(c,rows,model):
    now=time.time()
    with c:
        c.executemany('INSERT OR IGNORE INTO items(sha,model,duration,state,next_at) VALUES(?,?,?,\'pending\',?)',[(s,model,d,now) for s,d in rows])
    eligible={s for s,_ in rows}
    return [r[0] for r in c.execute("SELECT sha FROM items WHERE model=? AND state IN ('pending','retry') AND next_at<=? ORDER BY rowid",(model,now)) if r[0] in eligible][:4]


def run_once(db,r=None,runner=child_runner):
    from analytics_engine import preferred_model
    db=Path(db);r=r or load_runtime(db)
    if not r or not r.get('source_cache'):return {'state':'disabled'}
    # A single low-priority CPU preparation owner across Windows process restarts.
    # No GPU lease, no CUDA call, no write to original DB or identity registry.
    root=Path(r['run_root']).resolve()/'source-prefetch';root.mkdir(parents=True,exist_ok=True)
    cache=Path(r['source_cache']).resolve();cache.mkdir(parents=True,exist_ok=True)
    try:
        with project_lock(Path(r['run_root']).resolve()/'source-cpu-budget.lock'),project_lock(root/'worker.lock'):
            import psutil
            if psutil.cpu_percent(interval=.25)>(25 if (db.parent/"history-vllm-lease.json").exists() else 40) or psutil.virtual_memory().available<3*1024**3:return {'state':'cpu_busy'}
            if sum(p.stat().st_size for p in cache.glob('*/*/*.npy'))>4*1024**3:return {'state':'cache_limit'}
            model=preferred_model(db);base=active_base(db)
            if not base or base['audit'].get('asr_model')!=model:return {'state':'full_replay_not_prefetched'}
            with closing(sqlite3.connect(root/'queue.sqlite',timeout=5)) as c:
                c.execute("CREATE TABLE IF NOT EXISTS items(sha TEXT NOT NULL,model TEXT NOT NULL,duration REAL NOT NULL,state TEXT NOT NULL,next_at REAL NOT NULL,PRIMARY KEY(sha,model))")
                shas=pending(c,eligible_prefetch(db,model,base,r),model)
                if (db.parent/"history-vllm-lease.json").exists():shas=shas[:1]
                if not shas:return {'state':'up_to_date'}
                # A fresh scratch batch has cache-only headers; a killed process
                # cannot publish or poison official runs. Source cache content is
                # independently verified against each new frozen chunk.
                rd=root/(digest([shas,model,MODEL_SHA,time.time_ns()]));rd.mkdir();a=rd/'sha-allowlist.json';a.write_text(canonical(shas),'utf8')
                try:
                    runner([r['extractor_python'],r['extractor'],'--root',str(db.parent.parent),'--run-dir',str(rd),'--sha-allowlist',str(a),'--model',model,'--cache-only','--source-cache',str(cache)],300)
                    rp=json.loads((rd/'extract-progress.json').read_text('utf8'));assert rp['complete'] and rp['snapshot']['cache_only']
                    if r.get('joined_policy'):
                        runner([r['extractor_python'],r['joined_extractor'],'--root',str(db.parent.parent),'--run-dir',str(rd),'--source-cache',str(cache)],300)
                        assert json.loads((rd/'joined'/'extraction-complete.json').read_text('utf8'))['complete']
                    with c:c.executemany("UPDATE items SET state='prepared' WHERE sha=? AND model=?",[(s,model) for s in shas])
                    return {'state':'prepared','sources':len(shas),'groups':rp['groups'],'windows':rp['counts'].get('windows',0)}
                except (OSError,ValueError,AssertionError,KeyError,subprocess.TimeoutExpired):
                    with c:c.executemany("UPDATE items SET state='retry',next_at=? WHERE sha=? AND model=?",[(time.time()+120,s,model) for s in shas])
                    return {'state':'retry'}
    except TaskConflict:return {'state':'worker_owned'}


def kick(db):
    p=Path(db).with_name('b6-runtime.json')
    if not p.is_file():return
    try:
        r=json.loads(p.read_text('utf-8-sig'))
        if r.get('enabled') is not True or not r.get('source_cache'):return
        subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'--db',str(db)],cwd=str(Path(__file__).resolve().parents[1]),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0))
    except (OSError,ValueError):return

if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,required=True);a=p.parse_args();print(json.dumps(run_once(a.db)))
