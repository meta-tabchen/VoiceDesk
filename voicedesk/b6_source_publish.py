"""Source-local B6 candidate publication, independent of unrelated ASR writes.
Only a verified exact same-policy staged run can be published. Not auto-enabled
by the CPU cache. Global activation remains the authoritative batch fallback.
"""
from contextlib import closing
from pathlib import Path
import json,time
from identity_overlay import read_db,write_db,overlay_path,canonical,digest,revision,active_rows,gallery_matches
from voice_workflow import correction_path,segment_fingerprint
from b6_automatic import family,row_for,active_run
from b6_overlay import MODEL,JOINED_POLICY


def gallery_groups_now(db,gallery_sources):
    with closing(read_db(db)) as c:sources=[tuple(r) for r in c.execute('select asset,sha from sources')]
    parent={s:s for _,s in sources};owners={}
    def find(s):
        while parent[s]!=s:s=parent[s]
        return s
    for a,s in sources:
        if a in owners:parent[find(s)]=find(owners[a])
        else:owners[a]=s
    components={}
    for s in parent:components.setdefault(find(s),[]).append(s)
    group={s:digest(sorted(g)) for g in components.values() for s in g}
    return {s:group[s] for s in sorted(set(gallery_sources))}


def proof_many(db,shas,model,gallery_sources):
    db=Path(db);shas=set(shas);gallery=set(gallery_sources);by_source={};chunks_by={s:[] for s in shas};decisions_by={s:[] for s in shas}
    with closing(read_db(db)) as c:
        c.execute('BEGIN');sources=[tuple(r) for r in c.execute('select asset,revision,sha,duration,state from sources')];parents={r[2]:r[2] for r in sources};owners={}
        def find(s):
            while parents[s]!=s:s=parents[s]
            return s
        for row in sources:
            a,_,s,_,_=row
            if s in shas:by_source.setdefault(s,[]).append(row)
            if a in owners:parents[find(s)]=find(owners[a])
            else:owners[a]=s
        components={}
        for s in parents:components.setdefault(find(s),[]).append(s)
        groups={s:digest(sorted(g)) for g in components.values() for s in g}
        gallery_groups={s:groups[s] for s in sorted(gallery)}
        ordered=sorted(shas)
        for i in range(0,len(ordered),500):
            q=ordered[i:i+500];marks=','.join('?' for _ in q)
            for r in c.execute(f'select sha,idx,start,duration,result from chunks where sha in ({marks}) and model=? order by sha,idx',(*q,model)):chunks_by[r[0]].append(tuple(r)[1:])
    cp=correction_path(db)
    if cp.is_file():
        with closing(read_db(cp)) as c:
            for i in range(0,len(ordered),500):
                q=ordered[i:i+500];marks=','.join('?' for _ in q)
                for r in c.execute(f'select * from decisions where sha in ({marks}) order by sha,id',q):decisions_by[r['sha']].append(tuple(r))
    proofs={}
    for sha in shas:
        selected=by_source.get(sha,[]);chunks=chunks_by[sha]
        if not selected or not chunks or not any(r[4]=='complete' and r[3] is not None for r in selected):continue
        anchors=[(i,j,segment_fingerprint(seg),seg.get('global_id')) for i,_,_,raw in chunks for j,seg in enumerate(json.loads(raw).get('segments',[]))]
        scoped={**gallery_groups,sha:groups[sha]};proofs[sha]={'digest':digest([sorted(selected),chunks,scoped,decisions_by[sha],model]),'core_digest':digest([sorted(selected),chunks,scoped,model]),'anchors':anchors,'source_group':scoped[sha],'gallery_groups':gallery_groups}
    return proofs


def proof(db,sha,model,gallery_sources):
    r=proof_many(db,[sha],model,gallery_sources)
    if sha not in r:raise ValueError('source incomplete or missing committed chunks')
    return r[sha]


def schema(c):
    c.execute('CREATE TABLE IF NOT EXISTS b6_source_publications(id INTEGER PRIMARY KEY AUTOINCREMENT,sha TEXT NOT NULL,run_id TEXT NOT NULL,model TEXT NOT NULL,proof TEXT NOT NULL,root_run TEXT NOT NULL,created REAL NOT NULL,operation TEXT NOT NULL,authority TEXT NOT NULL DEFAULT "cuda")')
    if not any(r[1]=='authority' for r in c.execute('pragma table_info(b6_source_publications)')):c.execute('alter table b6_source_publications add column authority TEXT NOT NULL DEFAULT "cuda"')
    if not any(r[1]=='core_proof' for r in c.execute('pragma table_info(b6_source_publications)')):c.execute('alter table b6_source_publications add column core_proof TEXT')
    c.execute('CREATE INDEX IF NOT EXISTS b6_source_publications_sha ON b6_source_publications(sha,id)')


def grant_context(c,run,base,state,*,read_only=False):
    current=active_run(c);b=row_for(c,current) if current else None;r=row_for(c,run)
    if not b or not r or current!=base:return None
    chain=c.execute('select root_run from b6_auto_activations where run_id=?',(base,)).fetchone();root=chain[0] if chain else base
    auth=c.execute('select policy_family from b6_auto_grants where root_run=?',(root,)).fetchone();cfg=json.loads(r['policy']);bcfg=json.loads(b['policy'])
    if not auth or cfg.get('joined_policy')!=JOINED_POLICY or family(cfg)!=auth[0] or family(bcfg)!=auth[0] or r['enrollment_revision']!=revision(c) or b['enrollment_revision']!=revision(c):return None
    if r['identity_revision']!=state.revision:
        if not read_only or not gallery_matches(state,active_rows(c)):return None
    return root,r,json.loads(r['audit']),json.loads(b['audit'])


def cpu_validation_valid(db,cfg):
    p=Path(db).with_name('b6-cpu-validation.json')
    if not p.is_file():return False
    try:
        r=json.loads(p.read_text('utf8'))
        from identity_overlay import file_digest
        evidence=Path(r['evidence_path']).resolve()
        if not evidence.is_file() or file_digest(evidence)!=r.get('evidence_sha'):return False
        return r.get('approved') is True and r.get('validation_level')=='cpu_cuda_decision_equivalence' and r.get('model_sha')==cfg['model_sha'] and r.get('policy_family_digest')==family(cfg) and r.get('max_threads') in (1,2) and len(r.get('evidence_sha',''))==64
    except (ValueError,KeyError,OSError):return False


def isolate_conflicts(c,db,run,sha,model):
    """Mark conflict and overlapping accepted groups held in this staged run only.
    All spans are exact source-relative MOSS anchors; no speaker-id propagation.
    """
    groups={r[0]:json.loads(r[1]) for r in c.execute('select group_id,details from b6_group_audit where run_id=?',(run,))}
    bad={gid for gid,g in groups.items() if g.get('manual_conflict') or g.get('reason')=='conflict' or g.get('window_errors',0)}
    if not bad:return set()
    import math
    with closing(read_db(db)) as history:
        chunks={i:json.loads(raw).get('segments',[]) for i,raw in history.execute('select idx,result from chunks where sha=? and model=?',(sha,model))}
    spans={gid:[] for gid in groups}
    for idx,j,gid in c.execute('select chunk_idx,segment_idx,group_id from b6_evaluated where run_id=? and sha=? and model=?',(run,sha,model)):
        seg=chunks[idx][j];a,b=float(seg['start']),float(seg['end'])
        if not math.isfinite(a) or not math.isfinite(b) or b<a:raise ValueError('Invalid source span')
        spans[gid].append((a,b))
    if any(not spans[g] for g in groups):raise ValueError('Missing group anchors')
    blocked=set(bad)
    # Stronger than evidence-window overlap: hold any accepted group whose
    # entire labelled speech overlaps a conflict, including transitive overlap.
    accepted={g for g,v in groups.items() if v.get('decision')=='accepted'}
    while True:
        held_spans=[span for g in blocked for span in spans[g]]
        extra={g for g in accepted-blocked if any(a<d and c<b for a,b in spans[g] for c,d in held_spans)}
        if not extra:break
        blocked|=extra
    for gid in blocked:
        c.execute('delete from overlay_rows where run_id=? and exists (select 1 from b6_evaluated e where e.run_id=overlay_rows.run_id and e.sha=overlay_rows.sha and e.model=overlay_rows.model and e.chunk_idx=overlay_rows.chunk_idx and e.segment_idx=overlay_rows.segment_idx and e.group_id=?)',(run,gid))
        c.execute('delete from b6_joined_rows where run_id=? and exists (select 1 from b6_evaluated e where e.run_id=b6_joined_rows.run_id and e.sha=b6_joined_rows.sha and e.model=b6_joined_rows.model and e.chunk_idx=b6_joined_rows.chunk_idx and e.segment_idx=b6_joined_rows.segment_idx and e.group_id=?)',(run,gid))
        c.execute("update b6_evaluated set status='held' where run_id=? and group_id=?",(run,gid))
        details={**groups[gid],'publication_hold_reason':'group_conflict_or_failed_window' if gid in bad else 'overlaps_held_group'}
        c.execute('update b6_group_audit set details=? where run_id=? and group_id=?',(canonical(details),run,gid))
    return blocked


def publish(db,run,base,state,expected,*,research_cpu=False,isolate_group_conflicts=False):
    """Publish a one-source stage only after exact source and root grant checks.
    No mutation of the globally active pointer, no cross-source naming.
    """
    with closing(write_db(overlay_path(db))) as c,c:
        schema(c);c.commit();c.execute('BEGIN IMMEDIATE');g=grant_context(c,run,base,state)
        if not g:return {'published':False,'reason':'policy_or_gallery_changed'}
        root,r,a,b=g
        cfg=json.loads(r["policy"]);authority="cuda"
        if cfg.get("inference_device")=="cpu":
            if research_cpu and Path(db).with_name("b6-source-research.flag").is_file():authority="research"
            elif cpu_validation_valid(db,cfg):authority="validated"
            else:return {"published":False,"reason":"cpu_backend_not_production_validated"}
        if a.get('base_run') or a.get('decision_policy')!=JOINED_POLICY or a.get('source_local_proof')!=expected:return {'published':False,'reason':'not_verified_source_stage'}
        shas=a.get('covered_source_shas',[])
        if len(shas)!=1:return {'published':False,'reason':'not_single_source'}
        sha=shas[0];model=a['asr_model'];gallery=list(a['gallery_groups'])
        if sha in b.get('covered_source_shas',[]):return {'published':False,'reason':'already_covered_by_global'}
        now=proof(db,sha,model,gallery)
        if now['digest']!=expected or now['gallery_groups']!=a['gallery_groups']:return {'published':False,'reason':'source_or_gallery_changed'}
        anchors=[tuple(x) for x in c.execute('select chunk_idx,segment_idx,segment_revision,original_id from b6_evaluated where run_id=? and sha=? and model=? order by chunk_idx,segment_idx',(run,sha,model))]
        if anchors!=now['anchors']:return {'published':False,'reason':'incomplete_anchors'}
        for x in c.execute('select details from b6_group_audit where run_id=?',(run,)):
            gd=json.loads(x[0])
            if not isolate_group_conflicts and (gd.get('manual_conflict') or gd.get('reason')=='conflict' or gd.get('window_errors',0)):return {'published':False,'reason':'new_group_conflict_or_failed_window'}
        old=c.execute('select run_id,proof,operation from b6_source_publications where sha=? order by id desc limit 1',(sha,)).fetchone()
        if old and tuple(old)==(run,expected,'publish'):return {'published':True,'reason':'already_published'}
        # Re-evaluate before commit; human correction and source revisions made
        # after this check are rejected by the read-time proof as well.
        if proof(db,sha,model,gallery)['digest']!=expected:return {'published':False,'reason':'source_changed_before_commit'}
        held=isolate_conflicts(c,db,run,sha,model) if isolate_group_conflicts else set()
        if held:
            a['publication']={'held_groups':len(held),'statuses':dict(c.execute('select status,count(*) from b6_evaluated where run_id=? group by status',(run,))),'named_rows':c.execute('select count(*) from overlay_rows where run_id=?',(run,)).fetchone()[0]}
            c.execute('update overlay_run_metadata set audit=? where run_id=?',(canonical(a),run))
        c.execute("insert into b6_source_publications(sha,run_id,model,proof,root_run,created,operation,authority,core_proof) values(?,?,?,?,?,?,'publish',?,?)",(sha,run,model,expected,root,time.time(),authority,now['core_digest']))
        return {'published':True,'reason':'verified_single_source','held_groups':len(held)}


def rollback(db,sha):
    with closing(write_db(overlay_path(db))) as c,c:
        schema(c);r=c.execute('select sha,run_id,model,proof,root_run,operation,authority from b6_source_publications where sha=? order by id desc limit 1',(sha,)).fetchone()
        if r and r['operation']=='publish':c.execute("insert into b6_source_publications(sha,run_id,model,proof,root_run,created,operation,authority) values(?,?,?,?,?,?,'rollback',?)",(*tuple(r)[:5],time.time(),r['authority']))


def valid_publications(c,db,state,global_run,shas=None):
    if not c.execute("select 1 from sqlite_master where type='table' and name='b6_source_publications'").fetchone():return []
    b=row_for(c,global_run)
    if not b:return []
    covered=set(json.loads(b['audit']).get('covered_source_shas',[]));allowed=set(shas) if shas is not None else None;result=[];pending={}
    for row in c.execute("select p.* from b6_source_publications p where p.id=(select max(id) from b6_source_publications where sha=p.sha) and p.operation='publish'"):
        if row['sha'] in covered or (allowed is not None and row['sha'] not in allowed):continue
        g=grant_context(c,row['run_id'],global_run,state,read_only=True)
        if not g or g[0]!=row['root_run']:continue
        cfg=json.loads(g[1]['policy'])
        if cfg.get('inference_device')=='cpu':
            if row['authority']=='research' and not Path(db).with_name('b6-source-research.flag').is_file():continue
            elif row['authority']=='validated' and not cpu_validation_valid(db,cfg):continue
            elif row['authority'] not in ('research','validated'):continue
        a=g[2];key=(row['model'],tuple(sorted(a['gallery_groups'])));pending.setdefault(key,[]).append((row,a))
    for (model,gallery),items in pending.items():
        try:now=proof_many(db,[row['sha'] for row,_ in items],model,gallery)
        except (ValueError,KeyError):continue
        for row,a in items:
            p=now.get(row['sha'])
            if p and (p['core_digest']==row['core_proof'] if 'core_proof' in row.keys() and row['core_proof'] else p['digest']==row['proof']) and p['gallery_groups']==a['gallery_groups']:result.append((row['sha'],row['run_id']))
    return result


def manual_group_holds(c,state,run,decisions,shas=None):
    """Current exact manual assignments disagreeing with accepted machine groups.
    An abstained group's new human name is not machine propagation evidence.
    Only exact anchor + local group membership from this immutable run qualify.
    """
    allowed=set(shas) if shas is not None else None;held=set()
    for key,event in decisions.items():
        if (allowed is not None and key[0] not in allowed) or event['operation']=='reset':continue
        e=c.execute('select group_id,segment_revision,status from b6_evaluated where run_id=? and sha=? and model=? and chunk_idx=? and segment_idx=?',(run,*key)).fetchone()
        if not e or e['status']!='accepted' or e['segment_revision']!=event['fingerprint']:continue
        g=c.execute('select details from b6_group_audit where run_id=? and group_id=?',(run,e['group_id'])).fetchone()
        if not g:continue
        a=json.loads(g[0]);target=a.get('target');human=state.canonical(event['speaker_id']) if event['operation']=='assign' else None
        if target and a.get('decision')=='accepted' and target!=human:held.add(e['group_id'])
    return held


def migrate_core_proofs(db,proof_db=None):
    """Backfill only an independently verified original full proof, without
    modifying publication pointers, prior evidence, or human decisions.
    A pre-correction read-only snapshot may prove a currently changed correction
    set; its underlying exact core must still equal the live source core.
    """
    db=Path(db);prior=Path(proof_db) if proof_db else db;updated=0;unverified=[]
    with closing(write_db(overlay_path(db))) as c,c:
        schema(c);c.commit();c.execute('BEGIN IMMEDIATE');base=active_run(c)
        from identity_overlay_routes import state_for
        state=state_for(db)
        rows=list(c.execute("select p.* from b6_source_publications p where p.id=(select max(id) from b6_source_publications where sha=p.sha) and p.operation='publish' and p.core_proof is null"));groups={}
        for row in rows:
            if not grant_context(c,row['run_id'],base,state,read_only=True):unverified.append(row['sha']);continue
            a=json.loads(row_for(c,row['run_id'])['audit']);groups.setdefault((row['model'],tuple(sorted(a['gallery_groups']))),[]).append((row,a))
        for (model,gallery),items in groups.items():
            shas=[row['sha'] for row,a in items];now=proof_many(db,shas,model,gallery);old=proof_many(prior,shas,model,gallery) if prior!=db else now
            for row,a in items:
                p=now.get(row['sha']);q=old.get(row['sha']);verified=p if p and p['digest']==row['proof'] else q if q and q['digest']==row['proof'] else None
                if not verified or not p or p['core_digest']!=verified['core_digest'] or p['gallery_groups']!=a['gallery_groups']:
                    unverified.append(row['sha']);continue
                anchors=[tuple(x) for x in c.execute('select chunk_idx,segment_idx,segment_revision,original_id from b6_evaluated where run_id=? and sha=? and model=? order by chunk_idx,segment_idx',(row['run_id'],row['sha'],model))]
                if anchors!=p['anchors']:unverified.append(row['sha']);continue
                c.execute('update b6_source_publications set core_proof=? where id=? and core_proof is null',(p['core_digest'],row['id']));updated+=1
    return {'updated':updated,'unverified':unverified}


def visible_publication_count(c,state,run,sha,decisions):
    total=c.execute('select count(*) from overlay_rows where run_id=? and sha=?',(run,sha)).fetchone()[0]
    if not decisions:return total
    held=manual_group_holds(c,state,run,decisions,[sha]);masked=set()
    for gid in held:
        masked.update((r['sha'],r['model'],r['chunk_idx'],r['segment_idx']) for r in c.execute('select sha,model,chunk_idx,segment_idx from b6_evaluated where run_id=? and group_id=?',(run,gid)))
    masked_count=0
    for key in masked|set(decisions):
        if key[0]!=sha:continue
        event=decisions.get(key);row=c.execute('select segment_revision from overlay_rows where run_id=? and sha=? and model=? and chunk_idx=? and segment_idx=?',(run,*key)).fetchone()
        if row and (key in masked or (event and event['operation']!='reset' and event['fingerprint']==row['segment_revision'])):masked_count+=1
    return total-masked_count
