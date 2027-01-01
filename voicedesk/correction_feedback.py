"""Append-only human feedback alongside existing decisions (local only)."""
import hashlib,json,time
from datetime import datetime,timezone

def schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS correction_feedback(
        decision_id INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
        created_utc TEXT NOT NULL, payload TEXT NOT NULL)""")

def snapshot(history_db,history,keys,state):
    """Capture presentation before correction, including active overlay and source revisions."""
    from identity_overlay import OverlayView,overlay_path
    from voice_workflow import latest_corrections,present_segment
    decisions=latest_corrections(history_db)
    shas=sorted({key[0] for key,segment in keys});overlay=OverlayView(overlay_path(history_db),state,shas)
    sources={}
    for sha in shas:
        sources[sha]=[dict(asset_id=r[0],revision=r[1]) for r in history.execute("SELECT asset,revision FROM sources WHERE sha=? ORDER BY asset,revision",(sha,))]
    out={}
    for key,seg in keys:
        shown=present_segment(seg,*key,decisions,state.names,state,overlay)
        out[key]=dict(source_revisions=sources[key[0]],prediction=dict(original_id=seg.get("global_id"),display_id=shown.get("display_global_id"),display_name=shown.get("display_name"),
            model=shown.get("identity_prediction_model"),model_version=shown.get("identity_prediction_version"),score=shown.get("identity_prediction_score"),source=shown.get("identity_source"),overlay_run=shown.get("identity_overlay_run"),
            asr_model=key[1],local_label=seg.get("speaker")))
    return out

def append(c,decision_id,key,segment,fingerprint,operation,speaker_id,previous,context=None,*,scope="single",batch_id=None,undo_of=None,target_name=None):
    sha,model,chunk,idx=key;context=context or {}
    event=dict(event_id="decision-"+str(decision_id),decision_id=decision_id,created_utc=datetime.now(timezone.utc).isoformat(),
        source_sha=sha,source_revisions=context.get("source_revisions",[]),model=model,chunk_index=chunk,segment_index=idx,segment_revision=fingerprint,
        start=segment.get("start"),end=segment.get("end"),original_id=segment.get("global_id"),original_local_label=segment.get("speaker"),
        previous_decision_id=previous,old_label=context.get("prediction",dict(original_id=segment.get("global_id"),display_id=None,display_name=None,model=None,score=None,source="missing",asr_model=model)),
        operation=operation,target_person_id=speaker_id,target_name=target_name,scope=scope,batch_id=batch_id,undo_of=undo_of,
        human_label=operation in ("assign","unknown") and undo_of is None,human_confirmation="explicit_selected_turn" if undo_of is None else "undo",quality_confirmed=False,clean_confirmed=False,voiceprint_enrolled=False)
    c.execute("INSERT INTO correction_feedback VALUES(?,?,?,?)",(decision_id,event["event_id"],event["created_utc"],json.dumps(event,ensure_ascii=False,sort_keys=True)))
    return event

def export_feedback(c,history=None):
    """Frozen source-connected split; no audio payload or transmission."""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='correction_feedback'").fetchone():return dict(version=1,events=[],groups=0)
    rows=[json.loads(r[0]) for r in c.execute("SELECT payload FROM correction_feedback ORDER BY decision_id")]
    latest={tuple(r[:4]):r[4] for r in c.execute("SELECT sha,model,chunk_idx,segment_idx,MAX(id) FROM decisions GROUP BY sha,model,chunk_idx,segment_idx")}
    parent={}
    def find(x):
        parent.setdefault(x,x)
        if parent[x]!=x:parent[x]=find(parent[x])
        return parent[x]
    def union(a,b):
        a,b=find(a),find(b)
        if a!=b:parent[max(a,b)]=min(a,b)
    for r in rows:
        sha="sha:"+r["source_sha"];find(sha)
        for ref in r["source_revisions"]:
            if ref.get("asset_id"):union(sha,"asset:"+ref["asset_id"])
    undone={r['undo_of'] for r in rows if r.get('undo_of') is not None}
    chunks={}
    if history is not None:from voice_workflow import segment_fingerprint
    for r in rows:
        group=find("sha:"+r["source_sha"]);n=int(hashlib.sha256(("feedback-split-v1:"+group).encode()).hexdigest(),16)%10
        r["source_group"]=group;r["split"]="test" if n<2 else "calibration" if n<4 else "train"
        key=(r["source_sha"],r["model"],r["chunk_index"],r["segment_index"])
        # Exact audio/ASR segment anchor; a mutable row position cannot carry
        # a human label across repaired boundaries.
        anchor_current=None
        if history is not None:
            chunk_key=key[:3]
            if chunk_key not in chunks:
                found=history.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",chunk_key).fetchone()
                chunks[chunk_key]=json.loads(found[0]).get("segments",[]) if found else []
            segments=chunks[chunk_key];idx=key[3]
            anchor_current=0<=idx<len(segments) and segment_fingerprint(segments[idx])==r["segment_revision"]
        r["anchor_current"]=anchor_current
        r["active"]=latest.get(key)==r["decision_id"] and anchor_current is not False
        r["revoked"]=r["decision_id"] in undone
        r["event_state"]="revoked" if r["revoked"] else "superseded_source_revision" if anchor_current is False else "undo" if r.get("undo_of") is not None or r["operation"]=="reset" else "active" if r["active"] else "superseded"
        r["active_human_label"]=r["active"] and r["human_label"] and not r["revoked"]
        r["training_eligible"]=r["active_human_label"] and anchor_current is True and r["quality_confirmed"]
    return dict(version=1,events=rows,groups=len({r["source_group"] for r in rows}),note="Human feedback is not a clean voiceprint enrollment; re-review required.")
