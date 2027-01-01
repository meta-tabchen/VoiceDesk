"""Local history attribution overlay. The model's original chunks/tracks/evidence stay immutable.

User corrections are presentation decisions, not voiceprint training labels. Each
decision is append-only and bound to a fingerprint of the segment at the time
of review, so re-transcription cannot silently move an old correction to a new turn.
"""
from pathlib import Path
import hashlib
import json
import math
import sqlite3
import time

THRESHOLD_SECONDS = 420


class CorrectionIdentityConflict(ValueError):
    pass


def segment_fingerprint(segment):
    payload=json.dumps(segment, sort_keys=True, ensure_ascii=False, separators=(",",":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def correction_path(history_db):
    return Path(history_db).with_name("history-corrections.sqlite")


def latest_corrections(history_db, sha=None):
    path=correction_path(history_db)
    if not path.exists():
        return {}
    con=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)
    con.row_factory=sqlite3.Row
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone():
            return {}
        where="WHERE sha=?" if sha else ""
        args=(sha,) if sha else ()
        rows=con.execute(f"""
            SELECT e.* FROM decisions e JOIN (
                SELECT MAX(id) AS id FROM decisions {where} GROUP BY sha,model,chunk_idx,segment_idx
            ) latest ON latest.id=e.id
        """,args)
        return {(r["sha"],r["model"],r["chunk_idx"],r["segment_idx"]):dict(r) for r in rows}
    finally:
        con.close()


def decision_schema(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha TEXT NOT NULL, model TEXT NOT NULL,
            chunk_idx INTEGER NOT NULL, segment_idx INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('assign','unknown','reset')),
            speaker_id TEXT, created REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS decisions_segment ON decisions(sha,model,chunk_idx,segment_idx,id);
        """)
    from correction_feedback import schema
    schema(con);con.commit()

def insert_decision(con,sha,model,chunk_idx,segment_idx,segment,operation,speaker_id,*,feedback=None,scope="single",batch_id=None,target_name=None,undo_of=None):
    key=(sha,model,chunk_idx,segment_idx)
    old=con.execute("SELECT id,fingerprint,operation,speaker_id FROM decisions WHERE sha=? AND model=? AND chunk_idx=? AND segment_idx=? ORDER BY id DESC LIMIT 1",key).fetchone()
    fingerprint=segment_fingerprint(segment)
    if old and tuple(old[1:])==(fingerprint,operation,speaker_id) and scope=="single" and undo_of is None:return old[0]
    ident=con.execute("""
        INSERT INTO decisions(sha,model,chunk_idx,segment_idx,fingerprint,operation,speaker_id,created)
        VALUES(?,?,?,?,?,?,?,?)
    """,(*key,fingerprint,operation,speaker_id,time.time())).lastrowid
    from correction_feedback import append
    append(con,ident,key,segment,fingerprint,operation,speaker_id,old[0] if old else None,feedback,scope=scope,batch_id=batch_id,target_name=target_name,undo_of=undo_of)
    return ident


def append_decision(history_db, sha, model, chunk_idx, segment_idx, segment, operation, speaker_id, identity_revision=None,*,feedback=None,target_name=None,correction_revision=None):
    path=correction_path(history_db)
    path.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=30)
    try:
        decision_schema(con)
        con.execute("BEGIN IMMEDIATE")
        if identity_revision is not None:
            exists=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_events'").fetchone()
            revision=con.execute("SELECT COALESCE(MAX(id),0) FROM identity_events").fetchone()[0] if exists else 0
            if revision!=identity_revision:raise CorrectionIdentityConflict("identity revision changed")
        old=con.execute('SELECT COALESCE(MAX(id),0) FROM decisions WHERE sha=? AND model=? AND chunk_idx=? AND segment_idx=?',(sha,model,chunk_idx,segment_idx)).fetchone()[0]
        if correction_revision is not None and old!=correction_revision:raise CorrectionIdentityConflict('correction changed')
        ident=insert_decision(con,sha,model,chunk_idx,segment_idx,segment,operation,speaker_id,feedback=feedback,target_name=target_name,undo_of=old if operation=='reset' and old else None)
        con.commit();return ident
    finally:
        con.close()


def present_segment(segment, sha, model, chunk_idx, segment_idx, decisions, names, identity=None, overlay=None):
    out=dict(segment)
    original=segment.get("global_id")
    key=(sha,model,chunk_idx,segment_idx)
    event=decisions.get(key)
    stale=bool(event and event["fingerprint"]!=segment_fingerprint(segment))
    applied=bool(event and not stale and event["operation"]!="reset")
    effective=original
    if applied:
        effective=event["speaker_id"] if event["operation"]=="assign" else None
    assigned=effective
    if identity is not None:effective=identity.canonical(assigned)
    out.update(
        segment_ref={"model":model,"chunk_index":chunk_idx,"segment_index":segment_idx,
                     "revision":segment_fingerprint(segment),
                     "identity_revision":identity.revision if identity is not None else 0,
                     "correction_revision":event["id"] if event else 0},
        original_global_id=original,assigned_global_id=assigned,global_id=effective,confirmed_name=names.get(effective),
        identity_revision=identity.revision if identity is not None else 0,
        corrected=applied,correction_stale=stale,
    )
    # Keep human-confirmed identity distinct from a model-recognized overlay.
    hit=overlay.resolve({"sha":sha,"model":model,"chunk_idx":chunk_idx,"segment_idx":segment_idx,"revision":out["segment_ref"]["revision"]},original,manual_locked=applied) if overlay is not None else None
    out.update(display_global_id=hit["identity"] if hit else effective,
               display_name=hit["name"] if hit else out["confirmed_name"],
               recognized_name=hit["name"] if hit else None,identity_source=hit["source"] if hit else "human_confirmed" if out["confirmed_name"] else "anonymous",
               identity_overlay_run=hit["run_id"] if hit else None,identity_lane=hit.get("identity_lane") if hit else None,identity_prediction_model=hit.get("model") if hit else None,identity_prediction_score=hit.get("score") if hit else None,identity_prediction_version=hit.get("model_version") if hit else None)
    if getattr(overlay,"voice",None):
        out["speaker_number"]=overlay.voice.numbers.get(out["display_global_id"])
        if not applied:
            out["confirmed_name"]=None
            if out["identity_source"]=="w2v_pending":
                from voice_release import is_speech
                if not is_speech(segment.get("text")):
                    out.update(identity_source="non_speech",identity_lane=None,identity_prediction_model=None,
                               identity_prediction_version=None,identity_overlay_run=None)
    return out


def speaker_state(name, peak_day_seconds):
    if name is not None:return "confirmed"
    return "candidate" if peak_day_seconds>THRESHOLD_SECONDS else "collecting"


def valid_span(start,end,lo,hi):
    """Reject malformed timing; clip floating-point edges to the source chunk."""
    try:
        a,b=float(start),float(end)
        if not math.isfinite(a) or not math.isfinite(b):return None
        a,b=max(a,lo),min(b,hi)
        return (a,b) if a<b else None
    except (TypeError,ValueError):
        return None


def representative_clips(clips, limit):
    """Prioritize diverse source recordings before filling remaining slots."""
    ordered=sorted(clips,key=lambda x:(-x["duration"], x["sha"], x["start"]))
    result=[];seen=set();unique=set()
    for clip in ordered:
        key=(clip["sha"],round(clip["start"],4),round(clip["end"],4))
        if key in unique:continue
        unique.add(key)
        if clip["sha"] in seen:continue
        result.append(clip);seen.add(clip["sha"])
        if len(result)>=limit:return result
    used={(x["sha"],round(x["start"],4),round(x["end"],4)) for x in result}
    for clip in ordered:
        key=(clip["sha"],round(clip["start"],4),round(clip["end"],4))
        if key in used:continue
        result.append(clip);used.add(key)
        if len(result)>=limit:break
    return result
