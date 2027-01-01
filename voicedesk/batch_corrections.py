"""Atomic selected-turn corrections; no edits to model evidence or voiceprints."""
import json
import sqlite3
import uuid
from voice_workflow import correction_path,decision_schema,insert_decision,segment_fingerprint
from identity_workflow import identity_schema,IdentitySnapshot,manual_profiles,events_from
import time

class BatchConflict(ValueError):
    pass

def schema(c):
    identity_schema(c);decision_schema(c)
    c.execute("""CREATE TABLE IF NOT EXISTS correction_batches(
        id TEXT PRIMARY KEY, items TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0)""")
    c.commit()

def latest(c,key):
    return c.execute("""SELECT * FROM decisions WHERE sha=? AND model=? AND chunk_idx=? AND segment_idx=?
                        ORDER BY id DESC LIMIT 1""",key).fetchone()

def batch_assign(history_db,rows,revision,items,operation,speaker_id,name,*,feedback_by_key=None,selection_scope="selected"):
    # items contain only verified segment fingerprints and exact per-turn CAS refs.
    path=correction_path(history_db);path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path,timeout=30);c.row_factory=sqlite3.Row
    try:
        schema(c);c.execute("BEGIN IMMEDIATE")
        state=IdentitySnapshot([*rows,*manual_profiles(c)],events_from(c))
        if state.revision!=revision:raise BatchConflict("identity changed")
        checked=[];seen=set()
        for key,segment,expected in items:
            if key in seen:raise BatchConflict("duplicate segment")
            seen.add(key);old=latest(c,key)
            if (old["id"] if old else 0)!=expected:raise BatchConflict("correction changed")
            valid=old and old["fingerprint"]==segment_fingerprint(segment)
            checked.append((key,segment,old["operation"] if valid else "reset",old["speaker_id"] if valid else None))
        created=False;new_rev=state.revision
        if operation=="assign":
            target=state.canonical(speaker_id)
            if target not in state.groups or not state.names.get(target):raise BatchConflict("unknown named person")
        else:
            matches=[k for k in state.groups if (state.names.get(k) or "").strip()==name]
            if len(matches)>1:raise BatchConflict("ambiguous existing name")
            if matches:target=matches[0]
            else:
                target="M-"+uuid.uuid4().hex;created=True;now=time.time()
                c.execute("INSERT INTO manual_people(id,created) VALUES(?,?)",(target,now))
                new_rev=c.execute("""INSERT INTO identity_events(operation,source_id,target_id,value,undo_id,created)
                    VALUES('name',?,NULL,?,NULL,?)""",(target,name,now)).lastrowid
        entry=[];batch=uuid.uuid4().hex
        for key,segment,prior,prior_id in checked:
            ident=insert_decision(c,*key,segment,"assign",target,feedback=(feedback_by_key or {}).get(key),scope="batch_"+selection_scope,batch_id=batch,target_name=state.names.get(target) or name)
            entry.append([list(key),segment_fingerprint(segment),ident,prior,prior_id])
        c.execute("INSERT INTO correction_batches(id,items) VALUES(?,?)",(batch,json.dumps(entry)))
        c.commit()
        return dict(ok=True,batch_id=batch,count=len(entry),canonical_id=target,identity_revision=new_rev,created_identity=created,voiceprint_enrolled=False)
    finally:c.close()

def batch_undo(history_db,batch,verify):
    path=correction_path(history_db)
    if not path.exists():raise BatchConflict("batch not found")
    c=sqlite3.connect(path,timeout=30);c.row_factory=sqlite3.Row
    try:
        schema(c);c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT items,undone FROM correction_batches WHERE id=?",(batch,)).fetchone()
        if not row or row["undone"]:raise BatchConflict("batch not available")
        items=json.loads(row["items"])
        for key,fingerprint,ident,prior,sid in items:
            old=latest(c,key)
            if not old or old["id"]!=ident or not verify(key,fingerprint):raise BatchConflict("segment changed")
        for key,fingerprint,ident,prior,sid in items:
            ident_new=c.execute("""INSERT INTO decisions(sha,model,chunk_idx,segment_idx,fingerprint,operation,speaker_id,created)
                VALUES(?,?,?,?,?,?,?,?)""",(*key,fingerprint,prior,sid,time.time())).lastrowid
            from correction_feedback import append
            saved=c.execute("SELECT payload FROM correction_feedback WHERE decision_id=?",(ident,)).fetchone()
            old_payload=json.loads(saved[0]) if saved else {}
            seg=dict(start=old_payload.get("start"),end=old_payload.get("end"),global_id=old_payload.get("original_id"),speaker=old_payload.get("original_local_label"))
            context=dict(source_revisions=old_payload.get("source_revisions",[]),prediction=dict(display_id=old_payload.get("target_person_id"),display_name=old_payload.get("target_name"),source="human_confirmed"))
            prior_saved=c.execute("SELECT payload FROM correction_feedback WHERE decision_id=?",(old_payload.get("previous_decision_id"),)).fetchone()
            prior_name=json.loads(prior_saved[0]).get("target_name") if prior_saved else None
            append(c,ident_new,key,seg,fingerprint,prior,sid,ident,context,scope="batch_undo",batch_id=batch,undo_of=ident,target_name=prior_name)
        c.execute("UPDATE correction_batches SET undone=1 WHERE id=?",(batch,))
        c.commit();return dict(ok=True,count=len(items))
    finally:c.close()
