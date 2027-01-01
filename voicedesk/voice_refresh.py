"""Supplemental speaker references, isolated from the approved base gallery."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
import json
import sqlite3
import threading

from identity_workflow import raw_profiles, read_identity
from voice_release import current, is_speech
from voice_release_build import ro, gallery, export_file
from voice_workflow import segment_fingerprint, latest_corrections
import person_context

LOCK = threading.Lock()
ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/history.sqlite"

def roster(history):
    with closing(ro(history)) as db:
        db.row_factory = sqlite3.Row
        state = read_identity(history, raw_profiles(db))
    enrolled = history.with_name("identity-enrollment.sqlite")
    base = set()
    if enrolled.exists():
        with closing(ro(enrolled)) as db:
            base = {r[1] for r in gallery(db)[0]}
    cards = person_context.read(history)
    with closing(ro(history.with_name("history-corrections.sqlite"))) as events:
        named = {r[0] for r in events.execute("select distinct source_id from identity_events where operation='name' and length(trim(value))>0")}
    eligible = {}
    for sid, name in state.names.items():
        if not name or sid != state.canonical(sid) or sid in base:
            continue
        card = cards.get(sid, {})
        if card.get("media") or sid not in named or card.get("use") is False:
            continue
        eligible[sid] = state.members(sid) or [sid]
    return eligible

def candidates(history, members, limit=16):
    release = current(history)
    corrections = latest_corrections(history)
    spans = {}
    with closing(ro(history)) as db:
        paths = {s:(Path(p),t) for s,p,t in db.execute("select sha,path,timeline from sources where state='complete'")}
        if release:
            with closing(ro(release.file)) as view:
                for member in members:
                    # Only use a human-named anonymous group, never previous predictions.
                    if not member.startswith("vdw-"):
                        continue
                    for sha,model,idx,pos,rev in view.execute(
                        "select sha,model,chunk_idx,segment_idx,revision from turns where target_id=? and seconds>=4 order by seconds desc limit 160",(member,)):
                        spans[sha,model,idx,pos] = rev
        else:
            for member in members:
                for sha,model,idx,result in db.execute(
                    "select c.sha,c.model,c.idx,c.result from chunks c join evidence e on e.sha=c.sha and e.idx=c.idx where e.speaker_id=? order by e.exclusive_seconds desc limit 80",(member,)):
                    for pos,s in enumerate(json.loads(result).get("segments",[])):
                        if s.get("global_id")==member and s["end"]-s["start"]>=4:
                            spans[sha,model,idx,pos] = segment_fingerprint(s)
        for key,event in corrections.items():
            if event["operation"] == "reset":
                continue
            spans.pop(key,None)
            if event["operation"] == "assign" and event["speaker_id"] in members:
                spans[key] = event["fingerprint"]
        selected = {}
        for (sha,model,idx,pos),rev in spans.items():
            if sha not in paths or sha in selected:
                continue
            path,timeline = paths[sha]
            if not path.is_absolute() or not path.resolve().is_relative_to(history.parent.resolve()) or not path.is_file():
                continue
            row=db.execute("select result from chunks where sha=? and model=? and idx=?",(sha,model,idx)).fetchone()
            if not row:
                continue
            items=json.loads(row[0]).get("segments",[])
            if pos>=len(items):
                continue
            seg=items[pos]
            a,b=seg["start"],seg["end"]
            if b-a<4 or not is_speech(seg.get("text")) or segment_fingerprint(seg)!=rev:
                continue
            if any(i!=pos and min(b,x["end"])-max(a,x["start"])>0.05 for i,x in enumerate(items)):
                continue
            selected[sha]=dict(sha=sha,start=a,end=b,path=str(path),day=json.loads(timeline)[0]["recordedStart"][:10])
            if len(selected)>=limit:
                break
    return list(selected.values())

def reassign(history, eligible, since=None):
    from auto_reference import make_matcher, summary
    active = {k for k,v in summary(history).items() if k in eligible and v["active"]}
    matcher = make_matcher(history,active)
    rows = []
    with closing(ro(history)) as db:
        # Retain the exact ASR chunk scope of each local speaker label.
        for sha,idx,label,seconds,vector,stamp in db.execute(
            "select e.sha,e.idx,e.label,e.exclusive_seconds,e.vector,s.timeline from evidence e join sources s on e.sha=s.sha where s.state='complete' and e.exclusive_seconds>=4 order by s.rowid desc"):
            if not active:
                break
            if since and json.loads(stamp)[0]["recordedStart"][:10]<since:
                continue
            import numpy as np
            pair = np.asarray(json.loads(vector), dtype=np.float32)
            if pair.shape!=(2,192):
                continue
            result=matcher(pair,exclude_sha=sha)
            if not result:
                continue
            for model,raw in db.execute("select model,result from chunks where sha=? and idx=?",(sha,idx)):
                for pos,seg in enumerate(json.loads(raw).get("segments",[])):
                    if seg.get("speaker")==label and is_speech(seg.get("text")):
                        rows.append((sha,model,idx,pos,segment_fingerprint(seg),result["sid"],float(result["score"])))
    with closing(sqlite3.connect(history.with_name("auto-matches.sqlite"),timeout=20)) as dest, dest:
        dest.execute("create table if not exists matches(sha text,model text,chunk_idx integer,segment_idx integer,revision text,sid text,score real,primary key(sha,model,chunk_idx,segment_idx))")
        if not since:
            dest.execute("delete from matches")
        dest.executemany("insert or replace into matches values(?,?,?,?,?,?,?)",rows)
    return len(rows)

def refresh(history=DB, only=None, since=None):
    from auto_reference import accept, summary, forget
    people=roster(history)
    prior=summary(history)
    for sid in set(prior)-set(people):
        forget(history,sid)
    stats=[]
    for sid,members in people.items():
        if only and sid!=only:
            continue
        if prior.get(sid,{}).get("active") and not only:
            continue
        clips=candidates(history,members)
        if clips:
            stats.append(accept(history,sid,clips))
    people=roster(history)
    return dict(persons=len(stats),matches=reassign(history,people,since),results=stats)

def enabled():
    from local_settings import read
    return read().get("auto_enroll") is True

def reset():
    from auto_reference import forget, summary
    path=DB.with_name("auto-matches.sqlite")
    if path.exists():
        with closing(sqlite3.connect(path,timeout=20)) as db, db:
            db.execute("pragma secure_delete=on")
            db.execute("delete from matches")
    for sid in summary(DB):
        forget(DB,sid)

def signature():
    from voice_release import dbsig, sig
    from voice_release_build import digest
    return digest([dbsig(DB),dbsig(DB.with_name("history-corrections.sqlite")),
                   sig(DB.with_name("person-context.json")),sig(DB.with_name("voice-release.json"))])

def schedule(only=None):
    if not DB.is_file() or not DB.with_name('history-corrections.sqlite').is_file():
        return
    if not enabled() and not DB.with_name("auto-voice.sqlite").is_file():
        return
    def work():
        with LOCK:
            log=DB.with_name("auto-reference-status.json")
            try:
                if not enabled():
                    reset()
                    export_file(log,dict(state="off"))
                    return
                version=signature()
                if log.exists() and not only:
                    old=json.loads(log.read_text("utf8"))
                    if old.get("state")=="complete" and old.get("revision")==version:
                        return
                export_file(log,dict(state="checking",at=datetime.now().isoformat()))
                result=refresh(only=only)
                if not enabled():
                    reset()
                    export_file(log,dict(state="off"))
                    return
                export_file(log,dict(state="complete",at=datetime.now().isoformat(),revision=version,**result))
            except Exception as error:
                export_file(log,dict(state="pending",reason=type(error).__name__,at=datetime.now().isoformat()))
    threading.Thread(target=work,daemon=True,name="voice-references").start()
