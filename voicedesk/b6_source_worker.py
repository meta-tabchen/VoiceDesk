"""Durable bounded single-source CPU B6 worker. Off unless exact CPU backend
validation and runtime are explicitly enabled; no GPU, no full-corpus replay.
A failed source/near-boundary result is held without blocking another source.
"""
from pathlib import Path
from contextlib import closing
import sqlite3,json,time,uuid,sys,subprocess,os
from b6_incremental import active_base,read_db,load_runtime,child_runner,digest,canonical
from b6_prefetch import collect
from b6_source_publish import proof,proof_many,publish,cpu_validation_valid
from b6_overlay import stage_b6_overlay,JOINED_POLICY,MODEL_SHA,THRESHOLD,MARGIN
from b6_policy_c import POLICY_C,HIGH_THRESHOLD,HIGH_MARGIN,compose
from identity_overlay import active,overlay_path,gallery_matches
from identity_workflow import read_identity,raw_profiles
from identity_overlay import read_db as identity_db
from task_control import project_lock,TaskConflict
from analytics_engine import preferred_model


def state_for(db):
    # This worker runs in the audio environment, independent of the web router.
    with closing(identity_db(db)) as c:
        return read_identity(db,raw_profiles(c))

def queue_path(db):return Path(db).with_name('b6-source-processing.sqlite')
def connect(db,timeout=5):
    c=sqlite3.connect(queue_path(db),timeout=timeout);c.row_factory=sqlite3.Row;c.execute('''CREATE TABLE IF NOT EXISTS source_jobs(id TEXT PRIMARY KEY,sha TEXT NOT NULL,model TEXT NOT NULL,proof TEXT NOT NULL,base_run TEXT NOT NULL,identity_revision INTEGER NOT NULL,enrollment_revision INTEGER NOT NULL,state TEXT NOT NULL,attempt INTEGER NOT NULL,next_at REAL NOT NULL,run_id TEXT,reason TEXT,updated REAL NOT NULL)''')
    cols={r[1] for r in c.execute('pragma table_info(source_jobs)')}
    if 'observed_at' not in cols:c.execute('alter table source_jobs add column observed_at REAL')
    if 'completion_kind' not in cols:c.execute('alter table source_jobs add column completion_kind TEXT')
    if 'window_done' not in cols:c.execute('alter table source_jobs add column window_done INTEGER NOT NULL DEFAULT 0')
    if 'window_total' not in cols:c.execute('alter table source_jobs add column window_total INTEGER NOT NULL DEFAULT 0')
    c.execute('create table if not exists source_complete_events(sha TEXT NOT NULL,asset TEXT NOT NULL,revision TEXT NOT NULL,model TEXT NOT NULL,completed_at REAL NOT NULL,primary key(sha,asset,revision,model))');c.commit();return c

def note_complete(db,sha,asset,revision,model):
    # Tiny outbox only after MOSS commit; short timeout never blocks its writer.
    # If the app crashes or contention occurs, durable source polling still
    # discovers the work, explicitly without a precise MOSS timestamp.
    try:
        with closing(connect(db,timeout=.1)) as c,c:c.execute('insert or ignore into source_complete_events values(?,?,?,?,?)',(sha,asset,revision,model,time.time()))
    except sqlite3.Error:pass


def status(db):
    p=queue_path(db)
    if not p.is_file():return {'state':'awaiting_cpu_validation' if not Path(db).with_name('b6-cpu-validation.json').is_file() else 'not_queued','pending':0,'published':0,'held':0,'no_segments':0,'cpu':True}
    with closing(read_db(p)) as c:
        counts=dict(c.execute('select state,count(*) from source_jobs group by state'));cols={r[1] for r in c.execute('pragma table_info(source_jobs)')};last=None;oldest=None
        if 'observed_at' in cols:
            last=c.execute("select updated-observed_at,completion_kind from source_jobs where state='published' and observed_at is not null order by updated desc limit 1").fetchone();oldest=c.execute("select min(observed_at) from source_jobs where state in ('pending','retry','running')").fetchone()[0]
        partial=c.execute("select coalesce(sum(window_done),0),coalesce(sum(window_total),0) from source_jobs where state in ('pending','retry','running')").fetchone() if 'window_done' in cols else (0,0)
        waiting=bool(c.execute("select 1 from source_jobs where state in ('pending','retry') and reason='waiting_moss_cpu_budget' limit 1").fetchone());admitted=Path(db).with_name('b6-cpu-validation.json').is_file() or Path(db).with_name('b6-source-research.flag').is_file();return {'state':'running' if counts.get('running') else 'awaiting_cpu_validation' if not admitted else 'waiting_moss_cpu_budget' if waiting else 'pending' if counts.get('pending') or counts.get('retry') else 'complete' if counts.get('published') else 'waiting','pending':sum(counts.get(k,0) for k in ('pending','retry','running')),'published':counts.get('published',0),'held':counts.get('held',0),'failed':counts.get('failed',0),'no_segments':counts.get('no_segments',0),'last_visible_seconds':last[0] if last else None,'last_latency_basis':last[1] if last else None,'oldest_pending_seconds':max(0,time.time()-oldest) if oldest else None,'window_done':partial[0],'window_total':partial[1],'cpu':True}


def context(db,r,research=False):
    b=active_base(db)
    if not b or r.get('joined_policy')!=JOINED_POLICY:return None
    with closing(read_db(overlay_path(db))) as c:
        cfg=json.loads(c.execute('select policy from overlay_run_metadata where run_id=?',(b['id'],)).fetchone()[0])
    if cfg.get('match_policy')!=r.get('match_policy'):return None
    if not research and not cpu_validation_valid(db,cfg):return None
    rows,rev=active(overlay_path(db));state=state_for(db);model=preferred_model(db)
    if b['enrollment_revision']!=rev or b['audit'].get('asr_model')!=model or not gallery_matches(state,rows):return None
    gallery=[t['source_sha'] for t in rows if t['encoder']=='redimnet2_b6_cn_lm']
    if not gallery:return None
    try:
        from b6_source_publish import gallery_groups_now
        current=gallery_groups_now(db,gallery)
        if current!=b['audit'].get('gallery_groups'):return None
    except (ValueError,KeyError):return None
    return b,state,rev,model,gallery


def baseline_contains(sha,proof,identity_revision,enrollment_revision,baseline=None,baseline_core=None):
    if baseline_core is not None:
        return baseline_core.get(sha)==digest([proof['core_digest'],enrollment_revision])
    return (baseline or {}).get(sha)==digest([proof['digest'],identity_revision,enrollment_revision])


def discover(db,c,ctx,limit=8,exclude=(),baseline=None,baseline_core=None):
    b,state,rev,model,gallery=ctx;exclude=set(exclude);baseline=baseline or {};rows=[(s,d) for s,d in collect(db,model,b) if s not in exclude];added=0;proofs=proof_many(db,[s for s,_ in rows],model,gallery)
    # Corrections or unrelated manual identities do not change approved gallery
    # acoustics. New core baseline is tied to immutable source+DSU+model and
    # enrollment revision; context separately checks approved template names.
    skipped={sha for sha,dur in rows if sha in proofs and baseline_contains(sha,proofs[sha],state.revision,rev,baseline,baseline_core)}
    if skipped:
        now=time.time()
        c.executemany("update source_jobs set state='superseded',reason='verified_existing_core',updated=? where sha=? and state in ('pending','retry')",[(now,sha) for sha in sorted(skipped)])
    # Preserve prior queue/feedback audit. Only genuinely changed or new input
    # gets a new job, with the full current source/identity proof at publication.
    for sha,dur in rows:
        if sha in exclude:continue
        if sha not in proofs:continue
        p=proofs[sha]['digest']
        if sha in skipped:continue
        i=digest([sha,p,model,state.revision,rev,b['id']]);old=c.execute('select state from source_jobs where id=?',(i,)).fetchone()
        if old:continue
        event=c.execute("select max(completed_at) from source_complete_events where sha=? and model=?",(sha,model)).fetchone()[0]
        now=time.time();c.execute("insert into source_jobs(id,sha,model,proof,base_run,identity_revision,enrollment_revision,state,attempt,next_at,run_id,reason,updated,observed_at,completion_kind) values(?,?,?,?,?,?,?,'pending',0,?,NULL,NULL,?,?,?)",(i,sha,model,p,b['id'],state.revision,rev,now,now,event or now,'durable_source_event' if event else 'discovery'));c.execute("update source_jobs set state='superseded',reason='source changed' where sha=? and id<>? and state in ('pending','retry','published','held','failed','no_segments')",(sha,i));added+=1
        if added>=limit:break
    c.commit()


def wsl(p):
    p=Path(p).resolve();return '/mnt/'+p.drive[0].lower()+p.as_posix()[2:]


class CpuDeferred(Exception):pass


def moss_rate(db):
    from urllib.request import urlopen
    try:
        with urlopen('http://127.0.0.1:18765/api/tasks/status',timeout=2) as f:t=json.load(f)
        r=t.get('rate') or {};v=r.get('audio_seconds_per_wall_second');observed=r.get('observed_audio_seconds')
        if t.get('state')!='running' or not t.get('worker',{}).get('verified') or not t.get('history_vllm_reserved') or t.get('local_import_queue',{}).get('remaining',0):return None
        if not isinstance(v,(int,float)) or v<=0 or not isinstance(observed,(int,float)) or observed<60:return None
        return float(v)
    except (OSError,ValueError,KeyError):return None


def admissible(asr_busy,cpu_percent,rate,enabled=True):
    # MOSS-heavy sessions get priority. A low-CPU, healthy recent commit
    # window can admit just one bounded source; not a zero-impact promise.
    return bool(enabled and cpu_percent<=20 and rate is not None) if asr_busy else cpu_percent<=40


def monitor_score(cmd,rd,db,baseline):
    import psutil
    process=subprocess.Popen(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0));start=time.monotonic();pressure=0;stop=False
    while process.poll() is None:
        cpu=psutil.cpu_percent(interval=1);v=moss_rate(db);pressure=pressure+1 if cpu>40 or (v is not None and v<baseline*.8) else 0
        if pressure>=2 or time.monotonic()-start>45:
            for lane in ('','joined'):(rd/lane/'score-stop.flag').touch()
            stop=True
        if time.monotonic()-start>85:raise subprocess.TimeoutExpired(cmd,85)
    if stop:raise CpuDeferred('MOSS pressure or microbatch deadline')
    if process.returncode:raise ValueError('B6 CPU scorer failed')


def score_pair(r,rd,token,flag,threads,runner,asr_context=None):
    limit='60s' if asr_context else '180s';cmd=['wsl.exe','-d',os.getenv('VOICEDESK_OSS_SPEAKER_WSL','VoiceDesk-OSS-Speaker'),'--','timeout','--signal=TERM','--kill-after=5',limit,'nice','-n','19','env','CUDA_VISIBLE_DEVICES=','OMP_NUM_THREADS='+str(threads),'MKL_NUM_THREADS='+str(threads),'PYTHONPATH=/opt/speaker/round2-deps','/opt/speaker/venv/bin/python',wsl(r['scorer']),'--inner','--device','cpu','--cpu-source-local-research','--cpu-threads',str(threads),'--cpu-both-lanes','--max-new-windows','8' if asr_context else '32','--run-dir',wsl(rd),'--gallery',wsl(r['gallery']),'--gallery-embeddings',wsl(r['gallery_embeddings']),'--model-path',wsl(r['model_path']),'--guard-file',wsl(flag),'--guard-token',token]
    if asr_context and runner is child_runner:monitor_score(cmd,rd,*asr_context)
    else:runner(cmd,85 if asr_context else 210)


def recover_owner(guard):
    """Do not clear a possibly live WSL/Windows child after a crash/timeout."""
    if not guard.exists():return True
    import psutil
    try:
        g=json.loads(guard.read_text('utf8'));rd=Path(g['run']).resolve();token=g['token'];boot=psutil.boot_time()
        if rd.parent!=guard.parent.resolve() or not token.startswith('cpu-source-research:'):return False
        if abs(boot-g['boot'])<2:
            if psutil.pid_exists(int(g['pid'])):return False
            for p in psutil.process_iter(['cmdline']):
                if any(str(rd) in str(x) for x in p.info['cmdline'] or []):return False
            result=subprocess.run(['wsl.exe','-d',os.getenv('VOICEDESK_OSS_SPEAKER_WSL','VoiceDesk-OSS-Speaker'),'--','ps','-eo','args'],capture_output=True,text=True,timeout=5,check=True)
            if wsl(rd) in result.stdout or token in result.stdout:return False
        flag=rd/'cpu-owner.flag'
        if flag.is_file() and flag.read_text('utf8')==token:flag.unlink()
        guard.rename(guard.with_name('released-'+uuid.uuid4().hex+'.json'));return True
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):return False


def near_cpu_boundary(rd,epsilon=.004,match_policy=None):
    """Do not turn numerical CPU-vs-CUDA edge cases into authoritative names.
    Hold the source for later exact GPU adjudication; never lower B6 gates.
    """
    groups=[];accepted=set();by_group={}
    for lane in ('','joined'):
        with closing(read_db(rd/lane/'b6-shadow.sqlite')) as c:
            for row in c.execute('select result from groups'):
                r=json.loads(row[0]);groups.append(r);by_group.setdefault(r['group_id'],{})[lane]=r.get('windows',[])
                if r.get('raw_candidate'):accepted.add(r['group_id'])
    if match_policy==POLICY_C:
        accepted={gid for gid,lanes in by_group.items() if compose(lanes.get('',[]),lanes.get('joined'))['target']}
    for r in groups:
        # Raw evidence can veto a joined candidate; check both lanes even
        # when only the other lane accepted this group.
        if r['group_id'] not in accepted:continue
        for w in r.get('windows',[]):
            top=w.get('top2') or [];vals=[(w.get('top_margin'),MARGIN),(w.get('second_margin'),MARGIN)]
            if top:vals.extend([(top[0].get('score'),THRESHOLD),(top[0].get('secondary'),THRESHOLD)])
            if match_policy==POLICY_C:
                vals.append((w.get('top_margin'),HIGH_MARGIN))
                if top:vals.append((top[0].get('score'),HIGH_THRESHOLD))
            if any(v is not None and abs(v-t)<=epsilon for v,t in vals):return True
    return False


def run_once(db,*,runtime=None,research=False,runner=child_runner,scorer=score_pair,stage=stage_b6_overlay,clock=time.time):
    db=Path(db);r=runtime or load_runtime(db)
    if not r or (not research and r.get('source_cpu_enabled') is not True):return {'state':'disabled'}
    if research and not db.with_name('b6-source-research.flag').is_file():return {'state':'research_isolation_missing'}
    root=Path(r['run_root']).resolve()/'source-cpu';root.mkdir(parents=True,exist_ok=True);guard=root/'active-owner.json'
    try:
        with project_lock(Path(r['run_root']).resolve()/'source-cpu-budget.lock'),project_lock(root/'worker.lock'):
            import psutil
            # CPU work never claims a GPU flag. Avoid contention with the ASR
            # decoder and I/O workers; one short low-priority source batch only.
            asr_busy=any(db.with_name(n).exists() for n in ('history-vllm-lease.json','history-vllm-heartbeat.json'))
            if psutil.virtual_memory().available<4*1024**3:return {'state':'cpu_busy'}
            if not recover_owner(guard):return {'state':'owner_release_unverified'}
            ctx=context(db,r,research)
            if not ctx:return {'state':'validation_or_gallery_changed'}
            b,state,rev,model,gallery=ctx
            with closing(connect(db)) as c:
                # A process that exited before scoring/publishing is safe to
                # resume only when its owned child marker was released. The
                # source proof and immutable research key are rechecked.
                c.execute("update source_jobs set state='retry',next_at=? where state='running'",(clock(),));c.commit();discover(db,c,ctx,exclude=r.get('source_cpu_exclude_shas',[]) if research else (),baseline=r.get('source_cpu_baseline_proofs'),baseline_core=r.get('source_cpu_baseline_core_proofs'))
                job=c.execute("select * from source_jobs where state in ('pending','retry') and next_at<=? order by updated limit 1",(clock(),)).fetchone()
                if not job:return status(db)
                rate=moss_rate(db) if asr_busy else None
                if asr_busy and not admissible(True,psutil.cpu_percent(interval=.25),rate,r.get('source_cpu_during_moss',True)):
                    with c:c.execute("update source_jobs set reason='waiting_moss_cpu_budget' where id=?",(job['id'],))
                    return {**status(db),'state':'waiting_moss_cpu_budget'}
                if psutil.cpu_percent(interval=.25)>(35 if asr_busy else 40):return {**status(db),'state':'cpu_busy'}
                ident=job['id'];sha=job['sha'];expected=job['proof']
                # Recover a commit acknowledged by the reader before the
                # worker persisted its queue success; never score it twice.
                from b6_source_publish import valid_publications
                with closing(read_db(overlay_path(db))) as overlay:
                    visible=valid_publications(overlay,db,state,b['id'],[sha])
                if visible:
                    with c:c.execute("update source_jobs set state='published',reason='recovered_commit',run_id=?,updated=? where id=?",(visible[0][1],clock(),ident))
                    return {'state':'published','reason':'recovered_commit'}
                rd=root/ident;rd.mkdir(exist_ok=True);allow=rd/'sha-allowlist.json'
                if not allow.exists():allow.write_text(canonical([sha]),'utf8')
                else:assert json.loads(allow.read_text('utf8'))==[sha]
                # Previous exact owner was released under worker lock. Remove
                # only this run's cooperative stop flags before continuation.
                for lane in ('','joined'):
                    stop=rd/lane/'score-stop.flag'
                    if stop.is_file():stop.unlink()
                flag=rd/'cpu-owner.flag';token='cpu-source-research:'+uuid.uuid4().hex
                current=proof(db,sha,model,gallery)
                if job['base_run']!=b['id'] or current['digest']!=expected:
                    with c:c.execute("update source_jobs set state='superseded',reason='stale proof' where id=?",(ident,))
                    return {'state':'superseded'}
                if not current['anchors']:
                    with c:c.execute("update source_jobs set state='no_segments',reason='no_local_evaluated_segments',updated=? where id=?",(clock(),ident))
                    return {'state':'no_segments'}
                with c:c.execute("update source_jobs set state='running',updated=? where id=?",(clock(),ident))
                guard.write_text(canonical({'job':ident,'token':token,'pid':os.getpid(),'boot':psutil.boot_time(),'run':str(rd)}),'utf8');flag.write_text(token,'utf8');preserve=False
                def progress():
                    done=total=0;complete=True
                    for lane,ex in (('',rd/'extract-progress.json'),('joined',rd/'joined/extraction-complete.json')):
                        if not ex.is_file():complete=False;continue
                        total+=json.loads(ex.read_text('utf8'))['counts'].get('windows',0);p=rd/lane/'b6-shadow-progress.json'
                        if not p.is_file():complete=False;continue
                        a=json.loads(p.read_text('utf8'));done+=a.get('cached_windows',0);complete=complete and a.get('complete',False)
                    with c:c.execute('update source_jobs set window_done=?,window_total=? where id=?',(done,total,ident))
                    return complete
                try:
                    cache_args=['--source-cache',r['source_cache']] if r.get('source_cache') else []
                    if not (rd/'extraction-complete.json').is_file():runner([r['extractor_python'],r['extractor'],'--root',str(db.parent.parent),'--run-dir',str(rd),'--sha-allowlist',str(allow),'--model',model,'--source-local']+cache_args,180)
                    if not (rd/'joined/extraction-complete.json').is_file():runner([r['extractor_python'],r['joined_extractor'],'--root',str(db.parent.parent),'--run-dir',str(rd)]+cache_args,180)
                    threads=1 if asr_busy else 2 if psutil.cpu_percent(interval=.25)<25 else 1
                    if not research:threads=min(threads,json.loads(db.with_name('b6-cpu-validation.json').read_text('utf8'))['max_threads'])
                    if asr_busy:
                        rp=json.loads((rd/'extract-progress.json').read_text('utf8'));jp=json.loads((rd/'joined/extraction-complete.json').read_text('utf8'));windows=rp['counts'].get('windows',0)+jp['counts'].get('windows',0)
                        if not admissible(True,psutil.cpu_percent(interval=.25),moss_rate(db),r.get('source_cpu_during_moss',True)):raise CpuDeferred('MOSS priority')
                    scorer(r,rd,token,flag,threads,runner,(db,rate) if asr_busy else None)
                    if not progress():
                        with c:c.execute("update source_jobs set state='pending',reason='continuing_cpu_windows',next_at=?,updated=? where id=?",(clock()+10,clock(),ident))
                        return {'state':'continuing_cpu_windows'}
                    if near_cpu_boundary(rd,match_policy=r.get('match_policy')):
                        with c:c.execute("update source_jobs set state='held',reason='cpu_numeric_boundary_requires_gpu_review',updated=? where id=?",(clock(),ident))
                        return {'state':'held','reason':'cpu_numeric_boundary_requires_gpu_review'}
                    if proof(db,sha,model,gallery)['digest']!=expected:raise ValueError('source proof changed')
                    result=stage(db,rd/'b6-shadow.sqlite',sorted((rd/'batches').glob('batch-*.json')),rd/'source-groups.json',joined_research_db=rd/'joined/b6-shadow.sqlite',joined_batch_paths=sorted((rd/'joined/batches').glob('batch-*.json')),expected_new_shas={sha},source_local=True,**({'match_policy':r['match_policy']} if r.get('match_policy') else {}))
                    x=publish(db,result['run_id'],b['id'],state,expected,research_cpu=research,isolate_group_conflicts=True);final='published' if x['published'] else 'held'
                    with c:c.execute('update source_jobs set state=?,reason=?,run_id=?,updated=? where id=?',(final,x['reason'],result['run_id'],clock(),ident))
                    return {'state':final,'reason':x['reason'],'run_id':result['run_id']}
                except CpuDeferred:
                    progress()
                    with c:c.execute("update source_jobs set state='pending',reason='waiting_moss_cpu_budget',next_at=?,updated=? where id=?",(clock()+60,clock(),ident))
                    return {'state':'waiting_moss_cpu_budget'}
                except subprocess.TimeoutExpired:
                    preserve=True
                    with c:c.execute("update source_jobs set reason='child_release_unverified',updated=? where id=?",(clock(),ident))
                    return {'state':'owner_release_unverified'}
                except (ValueError,KeyError,OSError,AssertionError,sqlite3.Error) as e:
                    attempts=job['attempt']+1
                    with c:c.execute('update source_jobs set state=?,attempt=?,reason=?,next_at=?,updated=? where id=?',('failed' if attempts>=3 else 'retry',attempts,type(e).__name__,clock()+120*attempts,clock(),ident))
                    return {'state':'retry' if attempts<3 else 'failed'}
                finally:
                    if not preserve and guard.exists() and json.loads(guard.read_text('utf8')).get('token')==token and flag.is_file() and flag.read_text('utf8')==token:flag.unlink();guard.unlink()
    except TaskConflict:return {'state':'worker_owned'}


def kick(db):
    p=Path(db).with_name('b6-runtime.json')
    if not p.is_file():return False
    try:
        r=json.loads(p.read_text('utf-8-sig'))
        if r.get('source_cpu_enabled') is not True:return False
        if not Path(db).with_name('b6-cpu-validation.json').is_file():return True
        root=Path(r['run_root']).resolve()/'source-cpu'
        if (root/'active-owner.json').exists():
            import psutil
            try:
                owner=json.loads((root/'active-owner.json').read_text('utf8'))
                if abs(psutil.boot_time()-owner['boot'])<2 and psutil.pid_exists(int(owner['pid'])):return True
            except (OSError,ValueError,KeyError):return True
        root.mkdir(parents=True,exist_ok=True)
        # Durable completion is already in history. Throttle redundant wakeups
        # while the reader's periodic reconciliation is the recovery fallback.
        stamp=root/'last-kick'
        if stamp.exists() and time.time()-stamp.stat().st_mtime<10:return True
        stamp.touch()
        subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'--db',str(db)],cwd=str(Path(__file__).resolve().parents[1]),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0));return True
    except (ValueError,OSError):return False

if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,required=True);a=p.parse_args();print(json.dumps(run_once(a.db)))
