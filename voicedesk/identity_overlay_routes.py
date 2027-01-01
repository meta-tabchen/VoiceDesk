"""Explicit local identity enrollment/reconciliation operations; no automatic activation."""
from pathlib import Path
from contextlib import closing
from collections import Counter,defaultdict
import json,subprocess,sys,threading,re
from fastapi import APIRouter,HTTPException,Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from identity_overlay import (overlay_path,read_db,active,NamedMatcher,create_overlay,activate_overlay,deactivate_overlay,revoke,revision)
from identity_workflow import read_identity,raw_profiles
from assistant_search_index import signature
from analytics_engine import preferred_model
from voice_workflow import correction_path,latest_corrections,segment_fingerprint


def frozen_signature(db):return [signature(db),signature(correction_path(db)),signature(Path(db).with_name('history-plan.json'))]
def state_for(db):
    with closing(read_db(db)) as c:return read_identity(db,raw_profiles(c))

_prepare_guard=threading.Lock()

def prepare_history_overlay(db):
    if not _prepare_guard.acquire(blocking=False):raise ValueError("Identity reconciliation already running")
    try:return _prepare_history_overlay(db)
    finally:_prepare_guard.release()

def _prepare_history_overlay(db):
    """Named lane over existing evidence, exact source/index/segment, no ASR rerun."""
    db=Path(db);reg=overlay_path(db);before=frozen_signature(db);state=state_for(db);matcher=NamedMatcher(reg,state)
    if any(r['encoder']=='redimnet2_b6_cn_lm' for r in active(reg)[0]):raise ValueError('B6 results pending; legacy matching disabled')
    if not matcher.rows:raise ValueError('No approved templates; review clean reference clips first')
    decisions=latest_corrections(db);rows=[];reasons=Counter();candidates=defaultdict(list);preferred=preferred_model(db)
    with closing(read_db(db)) as c:
        for e in c.execute('SELECT sha,idx,label,speaker_id,vector FROM evidence'):
            old=state.canonical(e['speaker_id'])
            if state.names.get(old):
                candidates[(e['sha'],e['idx'])].append(dict(label=e['label'],named=old));continue
            v=json.loads(e['vector']) if e['vector'] else None;m=matcher.match(v,e['sha']);reasons[m['reason']]+=1
            if m['identity']:candidates[(e['sha'],e['idx'])].append(dict(label=e['label'],original=e['speaker_id'],**m))
        for (sha,idx),group in candidates.items():
            targets=Counter(r.get('identity') or r.get('named') for r in group)
            proposals={r['label']:r for r in group if r.get('identity') and targets[r['identity']]==1}
            reasons['local_label_conflict']+=sum(bool(r.get('identity')) and targets[r['identity']]>1 for r in group)
            if not proposals:continue
            model=c.execute('SELECT model FROM chunks WHERE sha=? GROUP BY model ORDER BY (model=?) DESC,SUM(duration) DESC,model LIMIT 1',(sha,preferred)).fetchone()
            if not model:continue
            model=model[0];chunk=c.execute('SELECT result FROM chunks WHERE sha=? AND idx=? AND model=?',(sha,idx,model)).fetchone()
            if not chunk:continue
            for i,s in enumerate(json.loads(chunk[0]).get('segments',[])):
                r=proposals.get(s.get('speaker'))
                if not r or s.get('global_id')!=r['original'] or (sha,model,idx,i) in decisions:continue
                rows.append(dict(sha=sha,model=model,chunk_idx=idx,segment_idx=i,segment_revision=segment_fingerprint(s),original_id=s.get('global_id'),target_id=r['identity'],score=r['score'],gap=r['gap'],template_ids=r['template_ids']))
    if frozen_signature(db)!=before:raise ValueError('History changed during reconciliation; retry')
    run=create_overlay(reg,rows,before,state,matcher.rev)
    return dict(run_id=run,rows=len(rows),proposed_by_identity=dict(Counter(r['target_id'] for r in rows)),reasons=dict(reasons),active=False)

def validation_ready(db,run_id):
    # Written only after independent positive/negative review, never by the UI.
    marker=Path(db).parent/'identity-review'/'validated_overlay.json'
    if not marker.is_file() or not run_id:return False
    try:r=json.loads(marker.read_text('utf-8'))
    except (OSError,ValueError):return False
    path=overlay_path(db)
    if path.is_file():
        with closing(read_db(path)) as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='overlay_run_metadata'").fetchone():
                b6=c.execute("SELECT policy FROM overlay_run_metadata WHERE run_id=?",(run_id,)).fetchone()
                if b6:
                    from b6_overlay import MODEL_SHA
                    from identity_overlay import digest
                    if r.get('model_sha')!=MODEL_SHA or r.get('policy_digest')!=digest(json.loads(b6[0])):return False
    return (r.get('run_id')==run_id and r.get('source_signature')==frozen_signature(db)
            and type(r.get('positive_reviewed')) is int and r['positive_reviewed']>=2 and type(r.get('negative_reviewed')) is int and r['negative_reviewed']>=2
            and r.get('false_accepts')==0 and type(r.get('false_rejects')) is int and 0<=r['false_rejects']<=r['positive_reviewed'] and r.get('passed') is True
            and bool(re.fullmatch(r'[a-f0-9]{64}',str(r.get('holdout_manifest_sha','')))))

def status(db):
    path=overlay_path(db);rows,rev=active(path);result=dict(enrolled_templates=len(rows),enrolled_identities=len({r['speaker_id'] for r in rows}),enrollment_revision=rev,latest_run=None,active_run=None,active_rows=0,active_rows_scope="overlay entries; original anchor and human locks still checked",validation_ready=False,templates=[{k:r[k] for k in ("id","speaker_id","source_sha","start","end","review_provenance")} for r in rows])
    if not path.is_file():return result
    state=state_for(db)
    for t in result["templates"]:t["name"]=state.names.get(t["speaker_id"])
    with closing(read_db(path)) as c:
        has_b6=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='overlay_run_metadata'").fetchone()
        query="SELECT r.* FROM overlay_runs r WHERE NOT EXISTS(SELECT 1 FROM overlay_run_metadata m WHERE m.run_id=r.id AND json_extract(m.audit,'$.source_local_proof') IS NOT NULL) ORDER BY r.created DESC LIMIT 1" if has_b6 else 'SELECT * FROM overlay_runs ORDER BY created DESC LIMIT 1'
        r=c.execute(query).fetchone();e=c.execute('SELECT run_id FROM overlay_events ORDER BY id DESC LIMIT 1').fetchone()
        if r:result['latest_run']={'id':r['id'],'rows':c.execute('SELECT count(*) FROM overlay_rows WHERE run_id=?',(r['id'],)).fetchone()[0],'source_current':r['source_signature']==json.dumps(frozen_signature(db),ensure_ascii=False,sort_keys=True,separators=(',',':')) and r['identity_revision']==state.revision and r['enrollment_revision']==rev}
        result['validation_ready']=validation_ready(db,r['id']) if r else False
        if e and e[0]:
            a=c.execute('SELECT * FROM overlay_runs WHERE id=?',(e[0],)).fetchone()
            from identity_overlay import gallery_matches
            b6=bool(has_b6 and c.execute('SELECT 1 FROM overlay_run_metadata WHERE run_id=?',(e[0],)).fetchone())
            identity_ok=gallery_matches(state,rows) if b6 else a['identity_revision']==state.revision
            if identity_ok and a['enrollment_revision']==rev:
                result['active_run']=e[0];result['active_rows']=c.execute('SELECT count(*) FROM overlay_rows WHERE run_id=?',(e[0],)).fetchone()[0]
                if has_b6:
                    from b6_source_publish import valid_publications,visible_publication_count
                    from voice_workflow import latest_corrections
                    decisions={}
                    for key,event in latest_corrections(db).items():decisions.setdefault(key[0],{})[key]=event
                    local=valid_publications(c,db,state,e[0]);result['source_local']={'sources':len(local),'named_rows':sum(visible_publication_count(c,state,run,sha,decisions.get(sha,{})) for sha,run in local),'evaluated_rows':sum(c.execute('select count(*) from b6_evaluated where run_id=? and sha=?',(run,sha)).fetchone()[0] for sha,run in local)}
    return result

def prepare_if_changed(db):
    path=overlay_path(db)
    if not path.is_file():return None
    s=status(db)
    if any(r['encoder']=='redimnet2_b6_cn_lm' for r in active(path)[0]):
        from b6_incremental import enqueue_verified,kick
        queued=enqueue_verified(db);kick(db);return queued
    if s['enrolled_templates']<2 or (s['latest_run'] and s['latest_run']['source_current']):return None
    return prepare_history_overlay(db)

class Confirm(BaseModel):confirmed:bool=False
class Review(Confirm):review:dict
class Activate(Confirm):run_id:str
class Revoke(Confirm):template_id:str

def create_identity_overlay_router(db_getter,archive_getter,importer=None):
    router=APIRouter(prefix='/identity-overlay');guard=threading.Lock()
    def check(request,body):
        if request.client is None or request.client.host not in ('127.0.0.1','::1'):raise HTTPException(403,'Local use only')
        if not body.confirmed:raise HTTPException(400,'Explicit confirmation required')
    def guarded(fn):
        if not guard.acquire(blocking=False):raise HTTPException(409,'Identity maintenance already running')
        try:return fn()
        except (ValueError,KeyError,OSError) as exc:raise HTTPException(409,str(exc)) from None
        finally:guard.release()
    @router.get('/status')
    def get_status():return status(db_getter())
    @router.post('/import-review')
    def import_review(body:Review,request:Request):
        check(request,body)
        def work():
            db=Path(db_getter());root=db.parent.parent
            if importer:return importer(db,body.review)
            if not (root/"voicedesk"/'identity_overlay_import.py').is_file():raise HTTPException(503,'未安装可选声纹复核工具')
            cmd=[str(root/'.venv/Scripts/python.exe'),str(root/"voicedesk"/'identity_overlay_import.py')]
            proc=subprocess.run(cmd,input=json.dumps(body.review),encoding='utf-8',capture_output=True,timeout=180,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0))
            if proc.returncode:raise ValueError('Review import failed quality/source/approval checks')
            return json.loads(proc.stdout.strip())
        return guarded(work)
    @router.post('/prepare')
    def prepare(body:Confirm,request:Request):check(request,body);return guarded(lambda:prepare_history_overlay(db_getter()))
    @router.post('/activate')
    def activate(body:Activate,request:Request):
        check(request,body)
        def work():
            db=Path(db_getter());
            if not validation_ready(db,body.run_id):raise ValueError("Independent positive/negative validation not yet approved")
            activate_overlay(overlay_path(db),body.run_id,frozen_signature(db),state_for(db),confirmed=True)
            marker=Path(db).parent/'identity-review'/'validated_overlay.json'
            from b6_automatic import grant
            if marker.is_file():grant(db,body.run_id,json.loads(marker.read_text('utf-8')))
            return status(db)
        return guarded(work)
    @router.post('/deactivate')
    def deactivate(body:Confirm,request:Request):
        check(request,body)
        def work():
            db=Path(db_getter());deactivate_overlay(overlay_path(db),confirmed=True);return status(db)
        return guarded(work)
    @router.post('/revoke')
    def revoke_template(body:Revoke,request:Request):
        check(request,body)
        def work():
            db=Path(db_getter());revoke(overlay_path(db),body.template_id,confirmed=True);return status(db)
        return guarded(work)
    @router.get('/manage',response_class=HTMLResponse)
    def manage():return '''<!doctype html><meta charset="utf-8"><title>声纹审核与识别层</title><style>body{font:16px/1.7 system-ui;max-width:700px;margin:32px auto;padding:16px;background:#f8f7f2;color:#252b28}button,input{padding:9px;margin:5px}pre{white-space:pre-wrap}</style><h1>声纹审核与识别层</h1><p>只导入明确确认身份且清晰的参考片段。先准备历史身份建议，检查少量正负例，再明确启用；不会重新转录或覆盖人工纠正。</p><input id="review" type="file" accept="application/json"><button id="imp">导入已审核 JSON</button><button id="prep">生成未启用的历史识别建议</button><button id="enable">启用已审核建议</button><button id="disable">撤销识别层</button><br><select id="templates"></select><button id="revoke">撤销所选声纹基底</button><pre id="status"></pre><script>const root='/api/history/identity-overlay/',out=document.querySelector('#status');let current;async function refresh(){current=await(await fetch(root+'status')).json();out.textContent=JSON.stringify(current,null,2);document.querySelector('#enable').disabled=!current.validation_ready;const sel=document.querySelector('#templates');sel.replaceChildren(...(current.templates||[]).map(t=>{let o=document.createElement('option');o.value=t.id;o.textContent=(t.name||t.speaker_id)+' · '+t.start.toFixed(1)+'s';return o}))}async function run(path,data={}){if(!confirm('确认此操作？'))return;out.textContent='处理中…';try{let r=await fetch(root+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...data,confirmed:true})});let d=await r.json();if(!r.ok)throw Error(d.detail||'操作失败');await refresh()}catch(e){out.textContent=e.message}}document.querySelector('#imp').onclick=async()=>{let f=document.querySelector('#review').files[0];if(f)run('import-review',{review:JSON.parse(await f.text())})};document.querySelector('#prep').onclick=()=>run('prepare');document.querySelector('#enable').onclick=()=>current?.latest_run&&run('activate',{run_id:current.latest_run.id});document.querySelector('#disable').onclick=()=>run('deactivate');document.querySelector('#revoke').onclick=()=>{let id=document.querySelector('#templates').value;if(id)run('revoke',{template_id:id})};refresh()</script>'''
    return router
