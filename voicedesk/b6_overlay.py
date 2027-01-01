"""B6-only named matching and frozen, reviewable overlay import.

No model execution, source modification, global cluster merge, or implicit activation.
The scorer's numerical vectors are replayed against explicitly enrolled B6 templates.
"""
from collections import Counter
from contextlib import closing,nullcontext
from pathlib import Path
import hashlib,json,math,re,time,uuid
import numpy as np
from b6_policy_c import POLICY_C,HIGH_THRESHOLD,HIGH_MARGIN,compose
from identity_overlay import (active_rows,canonical,digest,read_db,write_db,revision,overlay_path,quality_valid)
from voice_workflow import latest_corrections,segment_fingerprint
from analytics_engine import preferred_model

MODEL="redimnet2_b6_cn_lm"
MODEL_SHA="287365f6f485b19e65e5176554f8f7123bfa8d85185f3d2c040eab51acec9868"
DIM=192;THRESHOLD=.5355037634689137;MARGIN=.08;SHARE=.75;MIN_VOTES=2
STRICT_POLICY='strict_two_window_v1'
VECTOR_SHADOW_POLICY='group_vector_shadow_v1'
JOINED_POLICY='strict_joined_two_window_v1'
HEX=re.compile(r"^[a-f0-9]{64}$")


def b6_schema(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS overlay_run_metadata(run_id TEXT PRIMARY KEY,policy TEXT NOT NULL,audit TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS b6_evaluated(run_id TEXT NOT NULL,sha TEXT NOT NULL,model TEXT NOT NULL,chunk_idx INTEGER NOT NULL,segment_idx INTEGER NOT NULL,segment_revision TEXT NOT NULL,original_id TEXT,status TEXT NOT NULL,group_id TEXT NOT NULL,PRIMARY KEY(run_id,sha,model,chunk_idx,segment_idx));
    CREATE INDEX IF NOT EXISTS b6_evaluated_by_group ON b6_evaluated(run_id,group_id);
    CREATE TABLE IF NOT EXISTS b6_group_audit(run_id TEXT NOT NULL,group_id TEXT NOT NULL,details TEXT NOT NULL,PRIMARY KEY(run_id,group_id));
    CREATE TABLE IF NOT EXISTS b6_joined_rows(run_id TEXT NOT NULL,sha TEXT NOT NULL,model TEXT NOT NULL,chunk_idx INTEGER NOT NULL,segment_idx INTEGER NOT NULL,PRIMARY KEY(run_id,sha,model,chunk_idx,segment_idx));
    CREATE TABLE IF NOT EXISTS b6_enrollment_imports(id TEXT PRIMARY KEY,review_sha TEXT NOT NULL,audit TEXT NOT NULL,created REAL NOT NULL);""")

def unit(v):
    x=np.asarray(v,dtype=np.float32)
    if x.shape!=(DIM,) or not np.isfinite(x).all():raise ValueError("Invalid B6 embedding dimension")
    norm=float(np.linalg.norm(x))
    if not .5<norm<1.5:raise ValueError("Invalid B6 unit vector")
    return x/norm


def register_b6_templates(path,rows,state,review_sha,verify_original,*,confirmed=False):
    """Rows must be independently linked to explicit human yes+clean decisions.
    The validator rechecks approved source and central4 WAV/PCM hashes; the
    caller is responsible for supplying the frozen B6-vector artifact hash.
    """
    if not confirmed or not HEX.fullmatch(str(review_sha)):raise ValueError("Explicit frozen review required")
    checked=[];skipped=Counter();ids=set();now=time.time()
    for r in rows:
        if r["id"] in ids:raise ValueError("Duplicate review template ID")
        ids.add(r["id"])
        if r.get("decision")!="yes" or r.get("clean_confirmed") is not True:skipped["not_human_clean_approved"]+=1;continue
        if not quality_valid(r.get("quality",{})):skipped["human_approved_machine_ineligible"]+=1;continue
        sid=r["speaker_id"];sha=r["source_sha"];group=r["source_group"]
        if state.canonical(sid)!=sid or not state.names.get(sid) or not group or not HEX.fullmatch(sha) or not HEX.fullmatch(r["audio_sha"]) or not HEX.fullmatch(r["window_sha"]) or r.get("model_sha")!=MODEL_SHA or not all(HEX.fullmatch(str(r.get(k,""))) for k in ("gallery_sha","gallery_embedding_sha","source_groups_sha")) or not verify_original(r):raise ValueError("Reviewed source/model/hash changed")
        emb=unit(r["embedding"]).tolist()
        provenance=dict(kind="explicit_clip_identity_and_clean_approval",speaker_name=state.names[sid],identity_revision=state.revision,source_group=group,model_sha=MODEL_SHA,window_sha=r["window_sha"],review_id=r["id"],gallery_sha=r["gallery_sha"],gallery_embedding_sha=r["gallery_embedding_sha"],source_groups_sha=r["source_groups_sha"])
        checked.append((r["id"],sid,sha,r["start"],r["end"],r["audio_sha"],MODEL,canonical(emb),canonical(r["quality"]),review_sha,canonical(provenance),now))
    with closing(write_db(path)) as c,c:
        b6_schema(c);c.execute("BEGIN IMMEDIATE")
        added=0
        for entry in checked:
            old=c.execute("SELECT * FROM enrollment_templates WHERE id=?",(entry[0],)).fetchone()
            if old:
                if tuple(old[k] for k in ("speaker_id","source_sha","encoder","embedding","review_digest","review_provenance"))!=tuple(entry[i] for i in (1,2,6,7,9,10)):raise ValueError("Template id conflict")
                if c.execute("SELECT operation FROM enrollment_events WHERE template_id=? ORDER BY id DESC LIMIT 1",(entry[0],)).fetchone()[0]!="approve":raise ValueError("Reference revoked")
                continue
            c.execute("INSERT INTO enrollment_templates VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",entry);c.execute("INSERT INTO enrollment_events(template_id,operation,created) VALUES(?,'approve',?)",(entry[0],now));added+=1
        audit=dict(activated=added,eligible=len(checked),skipped=dict(skipped),source_review_sha=review_sha,model=MODEL,model_sha=MODEL_SHA)
        c.execute("INSERT OR IGNORE INTO b6_enrollment_imports VALUES(?,?,?,?)",(digest([review_sha,sorted(ids),MODEL_SHA]),review_sha,canonical(audit),now))
        return {**audit,"revision":revision(c)}


class B6Matcher:
    def __init__(self,rows,state,source_groups=None):
        self.rows=[]
        for r in rows:
            if r["encoder"]!=MODEL:continue
            p=json.loads(r["review_provenance"])
            if p.get("model_sha")!=MODEL_SHA or not p.get("source_group") or state.canonical(r["speaker_id"])!=r["speaker_id"] or state.names.get(r["speaker_id"])!=p.get("speaker_name"):continue
            if source_groups is not None:
                if r["source_sha"] not in source_groups:raise ValueError("Enrolled source missing from new source snapshot")
                p={**p,"source_group":source_groups[r["source_sha"]]}
            self.rows.append((r,p,unit(json.loads(r["embedding"]))))
        if not self.rows:raise ValueError("No B6 reviewed gallery")
    def rank(self,embedding,source_sha,source_group):
        q=unit(embedding);groups={}
        for r,p,v in self.rows:
            if r["source_sha"]==source_sha or p["source_group"]==source_group:continue
            score=float(q@v);g=groups.setdefault(r["speaker_id"],{})
            key=p["source_group"]
            if key not in g or score>g[key][0]:g[key]=(score,r["id"],r["source_sha"])
        ranks=[]
        for sid,g in groups.items():
            distinct=[];seen=set()
            for score,tid,sha in sorted(g.values(),reverse=True):
                if sha not in seen:seen.add(sha);distinct.append((score,tid))
            if distinct:ranks.append((distinct[0][0],sid,distinct))
        ranks.sort(reverse=True)
        if len(ranks)<2:return dict(vote=None,strong=None,reason="missing_competitor",score=None,gap=None,template_ids=[],top2=[])
        score,sid,support=ranks[0];other=ranks[1][0];strong=sid if score>=THRESHOLD and score-other>=MARGIN else None
        second=support[1][0] if len(support)>=2 else None;gap=second-other if second is not None else None
        vote=sid if strong and second is not None and second>=THRESHOLD and gap>=MARGIN else None
        return dict(vote=vote,strong=strong,reason="two_source_pass" if vote else "insufficient_or_ambiguous",score=second,gap=gap,template_ids=[x[1] for x in support[:2]],top2=[dict(identity=person,score=value,secondary=items[1][0] if len(items)>1 else None,source_support=[dict(score=v,template=t) for v,t in items]) for value,person,items in ranks[:2]])
    def group(self,windows,sha,source_group,*,joined=False):
        votes=Counter();counts=Counter();strong=set();total=0.;details=[];seen=set();spans=[];weighted=[]
        for w,embedding in windows:
            wid=w["window_id"];seconds=float(w["speech_seconds"])
            if wid in seen or not 0<seconds<=4.001 or not w.get("quality",{}).get("exclusive"):raise ValueError("Invalid or duplicate quality window")
            if joined:
                current=[(x['start_s'],x['end_s']) for x in w['source_slices']]
                if len(current)<2 or abs(sum(b-a for a,b in current)-4)>.001 or not w.get('quality',{}).get('joined_not_contiguous'):raise ValueError('Invalid joined speech window')
            else:
                if abs(w["end_s"]-w["start_s"]-4)>.015:raise ValueError("Invalid continuous quality window")
                current=[(w['start_s'],w['end_s'])]
            for x,y in current:
                if any(x<b-0.0001 and y>a+0.0001 for a,b in spans):raise ValueError('Overlapping windows cannot count as separate votes')
                spans.append((x,y))
            seen.add(wid);q=unit(embedding);weighted.append(seconds*q);r=self.rank(q,sha,source_group);total+=seconds
            if r["strong"]:strong.add(r["strong"])
            if r["vote"]:votes[r["vote"]]+=seconds;counts[r["vote"]]+=1
            details.append(dict(window_id=wid,speech_seconds=seconds,**r,**({"source_slices":w["source_slices"],"window_sha":w["sha256"]} if joined else {})))
        winner=max(votes,key=votes.get) if votes else None
        accepted=winner if winner and counts[winner]>=MIN_VOTES and votes[winner]/total>=SHARE and strong=={winner} else None
        supported=[x for x in details if x["vote"]==accepted] if accepted else []
        vector_rank=None
        if weighted:
            centroid=np.sum(weighted,axis=0);norm=float(np.linalg.norm(centroid))
            if norm>1e-9:vector_rank=self.rank(centroid/norm,sha,source_group)
        vector_candidate=vector_rank["vote"] if vector_rank and vector_rank["vote"] and strong<={vector_rank["vote"]} else None
        # Keep alternative evidence independently; only the frozen strict
        # policy is activated in this run. A separately validated strategy can
        # later choose vector candidates without rerunning neural embeddings.
        return dict(target=accepted,decision_policy=JOINED_POLICY if joined else STRICT_POLICY,group_vector=vector_rank,
                    group_vector_shadow_candidate=vector_candidate,group_vector_policy=VECTOR_SHADOW_POLICY,reason="accepted" if accepted else "conflict" if len(strong)>1 else "abstain",
                    windows=details,net_seconds=total,votes=dict(votes),strong=sorted(strong),vote_counts=dict(counts),
                    score=min(x["score"] for x in supported) if supported else None,gap=min(x["gap"] for x in supported) if supported else None,
                    template_ids=sorted({i for x in supported for i in x["template_ids"]}))


def verify_config(cfg):
    if cfg.get("model")!=MODEL or cfg.get("model_sha")!=MODEL_SHA or any(abs(float(cfg.get(k,-1))-v)>1e-10 for k,v in (("threshold",THRESHOLD),("margin",MARGIN),("vote_share",SHARE),("min_votes",MIN_VOTES))):raise ValueError("Unapproved B6 model or policy")


def joined_groups(paths,source_freeze,identity_revision,source_proof=None):
    out={}
    for path in paths:
        batch=json.loads(Path(path).read_text('utf-8-sig'))
        if (source_proof is not None and batch.get('source_local_proof')!=source_proof) or batch.get('cache_only') or batch.get('schema')!='identity-joined-batch-v1' or (batch['source_manifest_sha'],batch['source_signature'])!=source_freeze or batch['identity_revision']!=identity_revision:raise ValueError('Stale joined extraction snapshot')
        for group in batch['groups']:
            if group['group_id'] in out:raise ValueError('Duplicate joined group')
            out[group['group_id']]=group
    return out


def joined_replay(matcher,research,g,j,segments,raw):
    # Source coordinates are real original media, not the concatenated PCM clock.
    for key in ('group_id','source_sha','source_group','asset_revision','model','chunk_idx','local_label','identity_revision','segment_refs'):
        if j.get(key)!=g.get(key):raise ValueError('Joined scope/anchor changed')
    if len(g['windows'])>=2 or j.get('primary_window_count')!=len(g['windows']) or j.get('join_kind')!='same_scope_noncontiguous_speech':raise ValueError('Joined lane not eligible')
    record=research.execute('SELECT input_digest,result FROM groups WHERE id=?',(j['group_id'],)).fetchone()
    if not record or record[0]!=hashlib.sha256(json.dumps(j,sort_keys=True).encode()).hexdigest():raise ValueError('Joined research input changed')
    result=json.loads(record[1]);windows=[]
    refs={r['segment_idx']:r for r in g['segment_refs']};used=[(w['start_s'],w['end_s']) for w in g['windows']]
    for w in j['windows']:
        slices=w['source_slices'];quality=w['quality'];spans=[]
        if (w.get('join_kind')!='same_scope_noncontiguous_speech' or w.get('audio_seconds')!=4 or abs(w['speech_seconds']-4)>.001
            or not quality.get('exclusive') or not quality.get('joined_not_contiguous') or quality.get('ratio')!=1 or not 0<=quality.get('clipping',1)<=.005
            or len(slices)<2 or w['window_id']!=digest([g['group_id'],'joined4',slices])):raise ValueError('Invalid joined quality/hash')
        for x in slices:
            i=x['segment_idx'];a,b=float(x['start_s']),float(x['end_s'])
            ref=refs.get(i)
            if not ref or not math.isfinite(a) or not math.isfinite(b) or not ref['start_s']-.0001<=a<b<=ref['end_s']+.0001:raise ValueError('Joined slice outside exact source segment')
            if any(a<y-.0001 and b>x+.0001 for x,y in used):raise ValueError('Joined slice overlaps prior raw/joined evidence')
            if any(str(s.get('speaker') or '')!=g['local_label'] and isinstance(s.get('start'),(int,float)) and isinstance(s.get('end'),(int,float)) and a<s['end']-.0001 and b>s['start']+.0001 for s in segments):raise ValueError('Joined slice overlaps other speaker')
            used.append((a,b));spans.append((a,b))
        if not any(x[0]-y[1]>.01 for y,x in zip(spans,spans[1:])) or abs(sum(b-a for a,b in spans)-4)>.001 or abs(w['start_s']-spans[0][0])>.0001 or abs(w['end_s']-spans[-1][1])>.0001:raise ValueError('Joined samples/bounds not reproducible')
        z=research.execute('SELECT input_sha,embedding FROM windows WHERE id=?',(w['window_id'],)).fetchone()
        if not z or z[0]!=w['sha256']:raise ValueError('Joined window hash changed')
        windows.append((w,np.frombuffer(z[1],dtype='<f4')))
    joined=matcher.group(windows,g['source_sha'],g['source_group'],joined=True)
    if joined['target']!=result.get('raw_candidate'):raise ValueError('Joined scorer differs from replay')
    winner=joined['target']
    if winner and set(raw['strong'])<={winner} and raw['target'] is None:
        return {**joined,'raw_lane':raw,'identity_lane':'joined_strict','joined_lane':joined}
    return {**raw,'identity_lane':'raw_strict','joined_lane':joined,'joined_veto':bool(winner and set(raw['strong'])-{winner})}


def stage_b6_overlay(db,research_db,batch_paths,source_groups,*,base_run=None,expected_new_shas=None,registry_path=None,joined_research_db=None,joined_batch_paths=(),source_local=False,match_policy=None):
    """Product importer only. No model loads. Validate exact research key,
    manifest, window vectors, complete source revision/segment and replay votes."""
    from identity_overlay_routes import frozen_signature,state_for
    if match_policy not in (None,POLICY_C):raise ValueError('Unknown B6 named matching policy')
    if source_local and (base_run or not expected_new_shas or len(expected_new_shas)!=1 or not joined_research_db):raise ValueError("Source-local stage requires one source and both lanes")
    before=frozen_signature(db);state=state_for(db);reg=Path(registry_path).resolve() if registry_path is not None else overlay_path(db);run=uuid.uuid4().hex
    decisions=latest_corrections(db);summary=Counter();seconds=Counter();seen=set();keys_seen=set();source_freeze=None;new_source_shas=set();carried_covered=set()
    with closing(read_db(research_db)) as research,closing(read_db(joined_research_db)) if joined_research_db else nullcontext() as secondary,closing(read_db(db)) as history,closing(write_db(reg)) as out,out:
        research.execute("BEGIN");history.execute("BEGIN");b6_schema(out);out.execute("BEGIN IMMEDIATE")
        cfg=json.loads(research.execute("SELECT v FROM meta WHERE k='config'").fetchone()[0]);verify_config(cfg)
        if cfg.get("inference_device") not in (None,"cuda","cpu") or (cfg.get("inference_device")=="cpu" and not source_local):raise ValueError("Only CUDA global and explicit CPU source-local stage")
        jgroups=None
        if secondary:
            secondary.execute("BEGIN")
            jc=json.loads(secondary.execute("SELECT v FROM meta WHERE k='config'").fetchone()[0]);verify_config(jc)
            if any(jc.get(k)!=cfg.get(k) for k in ('model','model_sha','threshold','margin','vote_share','min_votes','gallery_sha','gallery_embedding_sha','source_groups_sha','inference_device')):raise ValueError('Joined gallery/source policy differs')
            cfg={**cfg,'joined_policy':JOINED_POLICY}
        if match_policy==POLICY_C:cfg={**cfg,'match_policy':POLICY_C,'high_threshold':HIGH_THRESHOLD,'high_margin':HIGH_MARGIN}
        mapping_bytes=Path(source_groups).read_bytes()
        if hashlib.sha256(mapping_bytes).hexdigest()!=cfg.get('source_groups_sha'):raise ValueError('Source groups artifact changed')
        source_groups=json.loads(mapping_bytes);source_groups=source_groups.get('source_groups',source_groups)
        sources=[tuple(r) for r in history.execute('SELECT asset,revision,sha,duration,state FROM sources')]
        frozen_sources=digest(sorted(sources))
        parents={r[2]:r[2] for r in sources};owners={}
        def find(s):
            while parents[s]!=s:s=parents[s]
            return s
        for asset,_,sha,_,_ in sources:
            if asset in owners:parents[find(sha)]=find(owners[asset])
            else:owners[asset]=sha
        components={}
        for sha in parents:components.setdefault(find(sha),[]).append(sha)
        expected_groups={sha:digest(sorted(group)) for group in components.values() for sha in group}
        if not source_local and source_groups!=expected_groups:raise ValueError("Source grouping not reproducible from frozen source revisions")
        if source_local:
            relevant=set(expected_new_shas)|{r["source_sha"] for r in active_rows(out) if r["encoder"]==MODEL}
            if any(source_groups.get(s)!=expected_groups.get(s) or s not in expected_groups for s in relevant):raise ValueError("Source-local grouping changed")
        matcher=B6Matcher(active_rows(out),state,source_groups);rev=revision(out)
        if source_local:
            from b6_source_publish import proof
            scoped=proof(db,next(iter(expected_new_shas)),preferred_model(db),[r["source_sha"] for r,_,_ in matcher.rows])
        # A future sync may extend or merge source components; use the new
        # exact map for exclusion, but the reviewed reference vectors stay fixed.
        if any(any(p.get(k)!=cfg.get(k) for k in ('gallery_sha','gallery_embedding_sha')) for _,p,_ in matcher.rows):raise ValueError('Registered B6 gallery artifact mismatch')
        out.execute("INSERT INTO overlay_runs VALUES(?,?,?,?,?)",(run,canonical(before),state.revision,rev,time.time()))
        for path in batch_paths:
            batch=json.loads(Path(path).read_text("utf-8-sig"))
            if batch.get("cache_only"):raise ValueError("CPU cache-only artifact cannot be published")
            freeze=(batch["source_manifest_sha"],batch["source_signature"])
            if source_freeze is None:
                source_freeze=freeze
                if secondary:jgroups=joined_groups(joined_batch_paths,freeze,state.revision,scoped["digest"] if source_local else None)
            if freeze!=source_freeze or batch["identity_revision"]!=state.revision:raise ValueError("Mixed/stale extraction snapshot")
            if source_local:
                if batch.get("source_local_proof")!=scoped["digest"]:raise ValueError("Exact source-local input proof changed")
            elif batch["source_manifest_sha"]!=frozen_sources or canonical(batch["source_signature"][0])!=canonical(before[0]):raise ValueError("Mixed/stale extraction snapshot")
            for g in batch["groups"]:
                gid=g["group_id"];sha=g["source_sha"];source_group=g["source_group"];idx=g["chunk_idx"];model=g["model"];label=g["local_label"]
                if gid in seen or source_groups.get(sha)!=source_group or not model or g["identity_revision"]!=state.revision:raise ValueError("Duplicate or stale source group")
                key_group=(sha,g['asset_revision'],model,idx,label)
                if key_group in keys_seen:raise ValueError('Duplicate local source group')
                keys_seen.add(key_group);seen.add(gid);new_source_shas.add(sha)
                if expected_new_shas is not None and sha not in expected_new_shas:raise ValueError('Unexpected source in incremental batch')
                if not history.execute("SELECT 1 FROM sources WHERE sha=? AND revision=? AND state='complete'",(sha,g["asset_revision"])).fetchone():raise ValueError("Source revision changed")
                chunk=history.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",(sha,model,idx)).fetchone()
                if not chunk:raise ValueError("Chunk changed")
                segments=json.loads(chunk[0]).get("segments",[]);record=research.execute("SELECT input_digest,result FROM groups WHERE id=?",(gid,)).fetchone()
                if not record or record[0]!=hashlib.sha256(json.dumps(g,sort_keys=True).encode()).hexdigest():raise ValueError("Research input changed")
                research_result=json.loads(record[1]);windows=[]
                for w in g["windows"]:
                    z=research.execute("SELECT input_sha,embedding FROM windows WHERE id=?",(w["window_id"],)).fetchone()
                    if not z or z[0]!=w["sha256"]:raise ValueError("Window hash changed")
                    windows.append((w,np.frombuffer(z[1],dtype="<f4")))
                result=matcher.group(windows,sha,source_group)
                if result["target"]!=research_result.get("raw_candidate"):raise ValueError("Frozen B6 scorer/gallery differs from replay")
                raw_result=result
                if jgroups is not None and gid in jgroups:
                    result=joined_replay(matcher,secondary,g,jgroups.pop(gid),segments,result)
                    summary['joined_evaluated']+=1
                    if result.get('identity_lane')=='joined_strict':summary['joined_candidate']+=1
                    if result.get('joined_veto'):summary['joined_raw_conflict']+=1
                else:result['identity_lane']='raw_strict'
                if match_policy==POLICY_C:
                    result={**result,**compose(raw_result['windows'],result.get('joined_lane',{}).get('windows')),'match_policy':POLICY_C}
                # Human conflict is audit only for inference, but don't broadcast
                # across an explicit conflicting or unknown human turn.
                manual_conflict=False;checked=[]
                for ref in g["segment_refs"]:
                    i=ref["segment_idx"];seg=segments[i]
                    if seg.get("speaker")!=label or segment_fingerprint(seg)!=ref["segment_revision"] or seg.get("global_id")!=ref.get("original_id"):raise ValueError("Exact segment group changed")
                    event=decisions.get((sha,model,idx,i))
                    if event and event["fingerprint"]==ref["segment_revision"] and event["operation"]!="reset":
                        target=state.canonical(event["speaker_id"]) if event["operation"]=="assign" else None
                        if target!=result["target"]:manual_conflict=True
                    checked.append((ref,seg,event if event and event['fingerprint']==ref['segment_revision'] and event['operation']!='reset' else None))
                target=None if manual_conflict else result["target"]
                kind="manual_conflict" if manual_conflict else result["reason"];summary[kind]+=1
                if target and result.get('identity_lane')=='joined_strict':summary['joined_accepted']+=1
                if result['group_vector_shadow_candidate']:summary['vector_shadow_candidate']+=1
                if result['group_vector_shadow_candidate'] and not target:summary['vector_shadow_only']+=1
                for ref,seg,event in checked:
                    ident=ref["segment_idx"];duration=max(0.,float(seg["end"])-float(seg["start"]));seconds[kind]+=duration;summary[kind+"_segments"]+=1
                    if target and result.get('identity_lane')=='joined_strict':summary['joined_accepted_segments']+=1;seconds['joined_accepted']+=duration
                    out.execute("INSERT INTO b6_evaluated VALUES(?,?,?,?,?,?,?,?,?)",(run,sha,model,idx,ident,ref["segment_revision"],ref["original_id"],"accepted" if target else "abstain",gid))
                    if target and not event:
                        out.execute("INSERT INTO overlay_rows VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(run,sha,model,idx,ident,ref["segment_revision"],ref["original_id"],target,state.names[target],result["score"],result["gap"],canonical(result["template_ids"])))
                        if result.get('identity_lane')=='joined_strict':out.execute("INSERT INTO b6_joined_rows VALUES(?,?,?,?,?)",(run,sha,model,idx,ident))
                out.execute("INSERT INTO b6_group_audit VALUES(?,?,?)",(run,gid,canonical({**result,"decision":kind,"manual_conflict":manual_conflict,"input_status":g.get("status"),"window_errors":g.get("window_errors",0),"source_sha":sha,"source_revision":g["asset_revision"],"source_group":source_group,"model":model,"chunk_idx":idx,"local_label":label})))
        if jgroups:raise ValueError("Unmatched joined source groups")
        gallery_groups={r["source_sha"]:p["source_group"] for r,p,_ in matcher.rows}
        if base_run:
            base=out.execute("SELECT r.*,m.policy,m.audit FROM overlay_runs r JOIN overlay_run_metadata m ON m.run_id=r.id WHERE r.id=?",(base_run,)).fetchone()
            if not base or base["enrollment_revision"]!=rev:raise ValueError("B6 base gallery changed; full replay required")
            old_config=json.loads(base["policy"]);old_audit=json.loads(base["audit"]);carried_covered=set(old_audit.get('covered_source_shas',[]))
            if any(old_config.get(k)!=cfg.get(k) for k in ("model","model_sha","threshold","margin","vote_share","min_votes","gallery_sha","gallery_embedding_sha","joined_policy","match_policy","high_threshold","high_margin")) or old_audit.get("gallery_groups")!=gallery_groups:
                raise ValueError("B6 base matching scope changed; full replay required")
            for prior in out.execute("SELECT * FROM b6_group_audit WHERE run_id=?",(base_run,)).fetchall():
                r=json.loads(prior["details"]);sha=r["source_sha"]
                if expected_new_shas is not None and sha in expected_new_shas:continue
                group_key=(sha,r["source_revision"],r["model"],r["chunk_idx"],r["local_label"])
                if group_key in keys_seen:continue
                if source_groups.get(sha)!=r["source_group"] or not history.execute("SELECT 1 FROM sources WHERE sha=? AND revision=? AND state='complete'",(sha,r["source_revision"])).fetchone():
                    raise ValueError("B6 base source group/revision changed; re-extract source")
                chunk=history.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",(sha,r["model"],r["chunk_idx"])).fetchone()
                if not chunk:raise ValueError("B6 base chunk changed; re-extract source")
                segs=json.loads(chunk[0]).get("segments",[]);target=r["target"];manual_conflict=False;checked=[]
                for e in out.execute("SELECT * FROM b6_evaluated WHERE run_id=? AND group_id=?",(base_run,prior["group_id"])).fetchall():
                    i=e["segment_idx"];seg=segs[i]
                    if e["sha"]!=sha or e["model"]!=r["model"] or e["chunk_idx"]!=r["chunk_idx"] or seg.get("speaker")!=r["local_label"] or segment_fingerprint(seg)!=e["segment_revision"] or seg.get("global_id")!=e["original_id"]:raise ValueError("B6 base segment changed; re-extract source")
                    event=decisions.get((sha,r["model"],r["chunk_idx"],i));locked=bool(event and event["fingerprint"]==e["segment_revision"] and event["operation"]!="reset")
                    if locked and (state.canonical(event["speaker_id"]) if event["operation"]=="assign" else None)!=target:manual_conflict=True
                    checked.append((e,seg,locked))
                target=None if manual_conflict else target;kind="manual_conflict" if manual_conflict else r["reason"]
                summary[kind]+=1;summary["carried_groups"]+=1
                if target and r.get('identity_lane')=='joined_strict':summary['joined_accepted']+=1
                if r.get("group_vector_shadow_candidate"):summary["vector_shadow_candidate"]+=1
                if r.get("group_vector_shadow_candidate") and not target:summary["vector_shadow_only"]+=1
                for e,seg,locked in checked:
                    span=max(0.,float(seg["end"])-float(seg["start"]));seconds[kind]+=span;summary[kind+"_segments"]+=1
                    if target and r.get('identity_lane')=='joined_strict':summary['joined_accepted_segments']+=1;seconds['joined_accepted']+=span
                    out.execute("INSERT INTO b6_evaluated VALUES(?,?,?,?,?,?,?,?,?)",(run,sha,e["model"],e["chunk_idx"],e["segment_idx"],e["segment_revision"],e["original_id"],"accepted" if target else "abstain",prior["group_id"]))
                    if target and not locked:
                        out.execute("INSERT INTO overlay_rows VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(run,sha,e["model"],e["chunk_idx"],e["segment_idx"],e["segment_revision"],e["original_id"],target,state.names[target],r["score"],r["gap"],canonical(r["template_ids"])))
                        if r.get('identity_lane')=='joined_strict':out.execute("INSERT INTO b6_joined_rows VALUES(?,?,?,?,?)",(run,sha,e["model"],e["chunk_idx"],e["segment_idx"]))
                r.update(decision=kind,manual_conflict=manual_conflict,carried_from=base_run)
                out.execute("INSERT INTO b6_group_audit VALUES(?,?,?)",(run,prior["group_id"],canonical(r)));seen.add(prior["group_id"])
        if not seen or (not source_local and frozen_signature(db)!=before):raise ValueError("History changed during B6 replay")
        audit=dict(groups=len(seen),decision_policy=JOINED_POLICY if secondary else STRICT_POLICY,shadow_policy=VECTOR_SHADOW_POLICY,source_group_schema='source-connected-dsu-v1',counts=dict(summary),seconds=dict(seconds),source_freeze=source_freeze or (frozen_sources,before[:2]),source_snapshot=sources,asr_model=preferred_model(db),gallery_groups=gallery_groups,base_run=base_run,new_source_shas=sorted(new_source_shas),covered_source_shas=sorted(carried_covered|new_source_shas|set(expected_new_shas or ())))
        if source_local:
            if proof(db,next(iter(expected_new_shas)),preferred_model(db),list(gallery_groups))["digest"]!=scoped["digest"]:raise ValueError("Source changed during local stage")
            audit["source_local_proof"]=scoped["digest"]
        out.execute("INSERT INTO overlay_run_metadata VALUES(?,?,?)",(run,canonical(cfg),canonical(audit)))
        return dict(run_id=run,active=False,**audit)


if __name__=="__main__":
    import argparse
    a=argparse.ArgumentParser(description="Stage verified B6 research result; no activation")
    a.add_argument("--db",type=Path,required=True);a.add_argument("--research",type=Path,required=True)
    a.add_argument("--batches",type=Path,required=True);a.add_argument("--source-groups",type=Path,required=True);a.add_argument("--confirmed",action="store_true")
    args=a.parse_args()
    if not args.confirmed:raise SystemExit("Explicit staging confirmation required")
    print(json.dumps(stage_b6_overlay(args.db,args.research,sorted(args.batches.glob("batch-*.json")),args.source_groups),ensure_ascii=False))
