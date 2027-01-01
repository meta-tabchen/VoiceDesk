"""Bounded, local-only advisory sample inspection and pending-review queue."""
from contextlib import closing
import hashlib
import io
import json
import math
import re
import sqlite3
import time
import wave
from pathlib import Path
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Literal
from speaker_sample_quality import ClipQuality, assess, measure_pcm


class Anchor(BaseModel):
    sha: str = Field(min_length=64,max_length=64)
    start: float
    end: float


class CheckBody(BaseModel):
    clips: list[Anchor] = Field(min_length=1,max_length=8)


class ReviewBody(BaseModel):
    clip: Anchor
    evidence_id: str = Field(min_length=64,max_length=64)
    operation: Literal["request_review","withdraw"]
    confirmed: bool


def read_only(path):
    c=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)
    c.row_factory=sqlite3.Row
    return c


def require_person(db,sid):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",sid):
        raise HTTPException(404,"Unknown person")
    with closing(read_only(db)) as c:
        exists=c.execute("SELECT 1 FROM speakers WHERE id=?",(sid,)).fetchone()
    if not exists:
        manual=Path(db).with_name("history-corrections.sqlite")
        if manual.is_file():
            with closing(read_only(manual)) as c:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_people'").fetchone():
                    exists=c.execute("SELECT 1 FROM manual_people WHERE id=?",(sid,)).fetchone()
    if not exists: raise HTTPException(404,"Unknown person")


def anchor_membership(db,sid,sha,start,end):
    """Resolve existing attribution for one SHA only, never infer identity."""
    from identity_workflow import IdentitySnapshot, events_from
    from voice_workflow import latest_corrections, present_segment, valid_span
    with closing(read_only(db)) as c:
        people=[dict(r) for r in c.execute("SELECT id,name,seconds,samples FROM speakers")]
        models=c.execute("SELECT model,SUM(duration) AS covered FROM chunks WHERE sha=? GROUP BY model ORDER BY covered DESC,model",(sha,)).fetchall()
        if not models:return None
        preferred=None
        plan=Path(db).with_name("history-plan.json")
        if plan.exists():preferred=json.loads(plan.read_text(encoding="utf-8-sig")).get("model")
        model=next((r["model"] for r in models if r["model"]==preferred),models[0]["model"])
        chunks=c.execute("SELECT sha,model,idx,start,duration,result FROM chunks WHERE sha=? AND model=? AND start<=? AND start+duration>=?",(sha,model,start,end)).fetchall()
    events=[]
    side=Path(db).with_name("history-corrections.sqlite")
    if side.is_file():
        with closing(read_only(side)) as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_people'").fetchone():
                people.extend(dict(id=r[0],name=None,seconds=0.,samples=0) for r in c.execute("SELECT id FROM manual_people"))
            events=events_from(c)
    state=IdentitySnapshot(people,events)
    target=state.canonical(sid)
    corrections=latest_corrections(db,sha)
    matches=[]
    for row in chunks:
        for i,raw in enumerate(json.loads(row["result"]).get("segments",[])):
            span=valid_span(raw.get("start"),raw.get("end"),row["start"],row["start"]+row["duration"])
            if not span or start<span[0]-.00001 or end>span[1]+.00001:continue
            effective=present_segment(raw,sha,model,row["idx"],i,corrections,state.names,state)
            if effective["global_id"]==target:
                matches.append("human_confirmed" if effective["corrected"] and effective["assigned_global_id"]==sid else "weak")
            else:matches.append(None)
    # Ambiguous or mismatched overlapping attribution is not a valid anchor.
    if not matches or None in matches:return None
    return "human_confirmed" if all(m=="human_confirmed" for m in matches) else "weak"



def normalized_anchor(a):
    if not re.fullmatch(r"[0-9a-f]{64}",a.sha) or not (math.isfinite(a.start) and math.isfinite(a.end) and 0<=a.start<a.end and a.end-a.start<=20.0):
        raise HTTPException(422,"Supply a valid local SHA and clip no longer than 20 seconds")
    lo,hi=round(a.start*1e6),round(a.end*1e6)
    if hi<=lo: raise HTTPException(422,"Empty clip")
    return a.sha,lo,hi


def inspect_anchor(db,archive,sid,a,decode):
    sha,lo,hi=normalized_anchor(a)
    evidence_id=hashlib.sha256(json.dumps([sid,sha,lo,hi],separators=(",",":")).encode()).hexdigest()
    start,end=lo/1e6,hi/1e6
    membership=anchor_membership(db,sid,sha,start,end)
    if membership is None:raise HTTPException(409,"Clip is not a current attributed segment of this person")
    window_end=min(end,start+4)
    out={"evidence_id":evidence_id,"sha":sha,"start":start,"end":end,"playable":False,
        "quality_status":"review","reasons":[],"missing":[],"metrics":None,
        "registration_status":"not_activated","membership":membership,"analysis_start":start,"analysis_end":window_end,"playable_scope":"analysis_window",
        "review_only":True}
    archive=Path(archive).resolve()
    with closing(read_only(db)) as c:
        rows=c.execute("SELECT path,duration FROM sources WHERE sha=?",(sha,)).fetchall()
    path=None
    for r in rows:
        candidate=Path(r["path"]).resolve()
        if candidate.is_relative_to(archive) and candidate.is_file() and (
                r["duration"] is not None and end<=float(r["duration"])+.001):
            path=candidate;break
    if path is None:
        out.update(quality_status="reject",reasons=["source_unavailable_or_span_invalid"])
        return out
    try:
        wav=decode(path,start,window_end)
        with wave.open(io.BytesIO(wav),"rb") as f:
            rate,channels,width,n=f.getframerate(),f.getnchannels(),f.getsampwidth(),f.getnframes()
            pcm=f.readframes(n)
        if width!=2 or rate<1 or channels<1 or n<1 or abs(n/rate - (window_end-start))>.05:
            raise ValueError("unsupported or truncated PCM")
        import array
        ints=array.array("h")
        ints.frombytes(pcm)
        import sys
        if sys.byteorder!="little": ints.byteswap()
        stats=measure_pcm((i/32768. for i in ints),rate*channels)
        out.update(playable=True,metrics=stats)
        quality=assess(ClipQuality(evidence_id,sha,start,window_end,membership,clipping_ratio=stats["clipping_ratio"]))
        out["missing"]=quality["unknown"]
        out["reasons"]=quality["failures"]
        # A short bounded clip physically cannot contain minimum required speech.
        if n/rate < 3.2: out["reasons"].append("clip_too_short_for_reference")
        out["quality_status"]="reject" if out["reasons"] else "review"
    except Exception:
        # Local decoding or invalid source must remain a represented failure,
        # not leak file paths or claim a playable sample.
        out.update(playable=False,quality_status="reject",reasons=["clip_decode_failed"])
    return out


def pending_list(path,sid):
    if not Path(path).is_file():return []
    with closing(read_only(path)) as c:
        return [dict(r) for r in c.execute("""
          SELECT evidence_id,sha,start,end,operation,created FROM events
          WHERE speaker_id=? AND id IN
            (SELECT MAX(id) FROM events WHERE speaker_id=? GROUP BY evidence_id)
          ORDER BY id DESC""",(sid,sid))]


def create_quality_router(db,archive,decode=None):
    """The returned router is mounted under the existing local history prefix.
    Constructor doesn't read or create files; only explicit calls do work.
    """
    router=APIRouter()
    sidecar=Path(db).with_name("speaker-quality-review.sqlite")
    if decode is None:
        def decode(path,start,end):
            from speaker_clip import pcm_excerpt
            return pcm_excerpt(path,start,end)

    @router.post("/speakers/{speaker_id}/quality/check")
    def check(speaker_id:str,body:CheckBody):
        require_person(db,speaker_id)
        if len({normalized_anchor(a) for a in body.clips}) != len(body.clips):
            raise HTTPException(422,"Duplicate clips")
        decisions={r["evidence_id"]:r["operation"] for r in pending_list(sidecar,speaker_id)}
        items=[inspect_anchor(db,archive,speaker_id,a,decode) for a in body.clips]
        for row in items:
            row["review_status"]="pending" if decisions.get(row["evidence_id"])=="request_review" else "not_requested"
        return {"speaker_id":speaker_id,"items":items,"registration_status":"not_activated"}

    @router.get("/speakers/{speaker_id}/quality/review")
    def review(speaker_id:str):
        require_person(db,speaker_id)
        return {"speaker_id":speaker_id,"items":pending_list(sidecar,speaker_id),"registration_status":"not_activated"}

    @router.post("/speakers/{speaker_id}/quality/review")
    def decide(speaker_id:str,body:ReviewBody):
        require_person(db,speaker_id)
        if not body.confirmed:raise HTTPException(400,"Explicit confirmation required")
        if body.operation=="withdraw":
            sha,lo,hi=normalized_anchor(body.clip)
            evidence_id=hashlib.sha256(json.dumps([speaker_id,sha,lo,hi],separators=(",",":")).encode()).hexdigest()
            if evidence_id!=body.evidence_id:raise HTTPException(409,"Clip anchor changed")
            row=next((r for r in pending_list(sidecar,speaker_id) if r["evidence_id"]==evidence_id and r["operation"]=="request_review"),None)
            if row is None:raise HTTPException(409,"No pending request")
        else:
            row=inspect_anchor(db,archive,speaker_id,body.clip,decode)
            if row["evidence_id"]!=body.evidence_id:raise HTTPException(409,"Clip anchor changed")
            if not row["playable"] or row["quality_status"]=="reject":
                raise HTTPException(409,"Clip is not suitable for pending review")
        # This sidecar stores intent only. Neither operation is enrollment.
        with closing(sqlite3.connect(sidecar,timeout=5)) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,
                speaker_id TEXT NOT NULL,evidence_id TEXT NOT NULL,sha TEXT NOT NULL,
                start REAL NOT NULL,end REAL NOT NULL,operation TEXT NOT NULL,created REAL NOT NULL)""")
            c.execute("INSERT INTO events(speaker_id,evidence_id,sha,start,end,operation,created) VALUES(?,?,?,?,?,?,?)",
                (speaker_id,row["evidence_id"],row["sha"],row["start"],row["end"],body.operation,time.time()))
            c.commit()
        return {"evidence_id":row["evidence_id"],"review_status":"pending" if body.operation=="request_review" else "withdrawn",
                "registration_status":"not_activated"}

    return router
