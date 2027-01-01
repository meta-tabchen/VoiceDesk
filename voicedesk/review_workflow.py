"""Append-only human QA acknowledgements over derived review flags.

The worker's detection is never user confirmation. Every decision references
a specific raw-result/failure revision; updated or retried material returns to
pending automatically. Reviewing a failed task never marks it repaired.
"""
import hashlib
import json
import sqlite3
import time
from voice_workflow import correction_path

REVIEW_CONDITION="(json_extract(result,'$.tail_speech_review_seconds')>=6 OR json_extract(result,'$.asr_review_required')=1)"


class ReviewConflict(ValueError):
    pass


def digest(values):
    payload=json.dumps(values,ensure_ascii=False,separators=(",",":"),sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def raw_review_items(c):
    """Read worker flags, retain content only as an internal version hash."""
    chunks=[]
    for r in c.execute(f"""
        SELECT sha,model,idx,start,duration,result,
            json_extract(result,'$.tail_speech_review_seconds') AS tail_speech_review_seconds,
            json_extract(result,'$.repair') AS repair,
            json_extract(result,'$.asr_review_required') AS asr_review_required,
            json_extract(result,'$.review_reason') AS review_reason
        FROM chunks WHERE {REVIEW_CONDITION}
        ORDER BY tail_speech_review_seconds DESC,sha,idx
    """):
        item=dict(r);raw=item.pop("result")
        key=digest(["chunk",r["sha"],r["model"],r["idx"]])
        revision=digest([key,r["start"],r["duration"],raw])
        reason=r["review_reason"]
        reasons=[]
        if reason:reasons.append(reason)
        if (r["tail_speech_review_seconds"] or 0)>=6 and "tail_gap" not in reasons:reasons.append("tail_gap")
        if not reasons:reasons.append("asr_review_required")
        item.update(kind="chunk",key=key,revision=revision,review_reason=reasons[0],reason_codes=reasons)
        chunks.append(item)
    failures=[]
    # Failures can occur before a usable source has been committed. Retain
    # those entries too, exposing only the existing SHA (if any), not IDs.
    for r in c.execute("""
        SELECT f.asset,f.revision AS source_revision,f.model,f.error,f.updated,s.sha
        FROM failures f LEFT JOIN sources s ON s.asset=f.asset AND s.revision=f.revision
        ORDER BY f.updated DESC,f.asset,f.revision,f.model
    """):
        key=digest(["failure",r["asset"],r["source_revision"],r["model"]])
        revision=digest([key,r["error"],r["updated"],r["sha"]])
        failures.append({"sha":r["sha"],"model":r["model"],"error":r["error"],"updated":r["updated"],
                         "kind":"failure","key":key,"revision":revision,"review_reason":"failed_task",
                         "reason_codes":["failed_task"],"task_state":"failed","audio_reference_available":bool(r["sha"])})
    return chunks,failures


def review_events(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_events'").fetchone():return {}
    rows=con.execute("""
        SELECT e.* FROM review_events e JOIN(
            SELECT MAX(id) AS id FROM review_events GROUP BY kind,item_key
        ) latest ON latest.id=e.id
    """)
    return {(r["kind"],r["item_key"]):dict(r) for r in rows}


def latest_reviews(history_db):
    path=correction_path(history_db)
    if not path.exists():return {}
    con=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)
    con.row_factory=sqlite3.Row
    try:return review_events(con)
    finally:con.close()


def present_review(item,events):
    event=events.get((item["kind"],item["key"]))
    stale=bool(event and event["revision"]!=item["revision"])
    reviewed=bool(event and not stale and event["operation"]=="confirm")
    out={k:v for k,v in item.items() if k not in ("key","revision")}
    out.update(state="reviewed" if reviewed else "pending",review_stale=stale,
               reviewed_at=event["created"] if reviewed else None,
               review_ref={"kind":item["kind"],"key":item["key"],"revision":item["revision"],
                           "decision_revision":event["id"] if event else 0})
    return out


def review_queue(c,history_db):
    chunks,failures=raw_review_items(c)
    events=latest_reviews(history_db)
    return [present_review(r,events) for r in chunks],[present_review(r,events) for r in failures]


def review_counts(chunks,failures):
    reviewed=sum(r["state"]=="reviewed" for r in chunks)
    failure_reviewed=sum(r["state"]=="reviewed" for r in failures)
    return {"review_total":len(chunks),"unreviewed_total":len(chunks)-reviewed,"reviewed_total":reviewed,
            "failure_total":len(failures),"unreviewed_failure_total":len(failures)-failure_reviewed,
            "reviewed_failure_total":failure_reviewed}


def review_summary(c,history_db):
    events=latest_reviews(history_db)
    if not events:
        # No human decisions exist yet: counts alone, no raw result hash scan.
        chunks=c.execute(f"SELECT COUNT(*) FROM chunks WHERE {REVIEW_CONDITION}").fetchone()[0]
        failures=c.execute("SELECT COUNT(*) FROM failures").fetchone()[0]
        return {"review_total":chunks,"unreviewed_total":chunks,"reviewed_total":0,
                "failure_total":failures,"unreviewed_failure_total":failures,"reviewed_failure_total":0}
    chunks,failures=raw_review_items(c)
    return review_counts([present_review(r,events) for r in chunks],[present_review(r,events) for r in failures])


def append_review_decisions(history_db,items,operation,requested):
    # The worker snapshot is read-only and may advance. Old acknowledgements
    # never apply to newer result revisions, even if a new result arrives
    # immediately after this request's snapshot.
    by={(r["kind"],r["key"]):r for r in items}
    path=correction_path(history_db);path.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=30);con.row_factory=sqlite3.Row
    try:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS review_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK(kind IN ('chunk','failure')),
            item_key TEXT NOT NULL, revision TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('confirm','revoke')),
            created REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS review_events_latest ON review_events(kind,item_key,id);
        """)
        con.execute("BEGIN IMMEDIATE")
        events=review_events(con)
        keys=[]
        for reference in requested:
            key=(reference["kind"],reference["key"])
            item=by.get(key)
            if not item or item["revision"]!=reference["revision"]:
                raise ReviewConflict("review item version changed")
            current=present_review(item,events)
            if current["review_ref"]["decision_revision"]!=reference["decision_revision"]:
                raise ReviewConflict("review decision changed")
            expected="pending" if operation=="confirm" else "reviewed"
            if current["state"]!=expected:raise ReviewConflict("review state changed")
            keys.append(key)
        ids=[]
        stamp=time.time()
        for key in keys:
            r=by[key]
            event=con.execute("INSERT INTO review_events(kind,item_key,revision,operation,created) VALUES(?,?,?,?,?)",
                              (key[0],key[1],r["revision"],operation,stamp))
            ids.append(event.lastrowid)
        con.commit()
        return {"ok":True,"count":len(ids),"event_ids":ids}
    finally:
        con.close()
