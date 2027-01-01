"""Local derived history library and speaker review. Raw Auday originals stay read-only."""
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from typing import Literal
import json
import re
import threading
from collections import OrderedDict
from history_worker import DB, ARCHIVE, init, connection, status
from voice_workflow import (
    THRESHOLD_SECONDS, append_decision, latest_corrections, present_segment, correction_path,
    representative_clips, speaker_state, valid_span, segment_fingerprint, CorrectionIdentityConflict,
)

from identity_workflow import (
    IdentityConflict,raw_profiles,evidence_sources,read_identity,change_identity,
    vector_profiles,compare_groups,daily_speaker_evidence,confirmed_name_events,source_timeline_map,assign_segment_name,
)

from history_daily_index import DailyEvidenceIndex

from review_workflow import (
    ReviewConflict,raw_review_items,review_queue,review_counts,review_summary,append_review_decisions,
)

router=APIRouter(prefix="/api/history")


def ensure_history():
    if not Path(DB).is_file():
        init(DB)


def source_hash(sha):
    if not re.fullmatch(r"[a-f0-9]{64}",sha):
        raise HTTPException(404,"录音不存在")


def require_speaker(c,speaker_id):
    row=c.execute("SELECT id,name,seconds,samples FROM speakers WHERE id=?",(speaker_id,)).fetchone()
    if not row:raise HTTPException(404,"说话人不存在")
    return dict(row)


_daily_lock=threading.Lock()
_daily_key=None
_daily_rows=None
_daily_index=DailyEvidenceIndex()
_review_lock=threading.Lock()
_review_key=None
_review_rows=None
_speaker_rows_lock=threading.Lock()
_speaker_rows_cache=OrderedDict()


def history_view_signature():
    """Include model choice and all append-only identity/correction DB revisions."""
    from identity_overlay import overlay_path,cpu_authority_signature
    paths=(Path(DB),correction_path(DB),Path(DB).with_name("history-plan.json"),overlay_path(DB),Path(DB).with_name("voice-release.json"))
    def stat(p):
        try:
            st=p.stat();return st.st_size,st.st_mtime_ns,st.st_dev,st.st_ino
        except FileNotFoundError:return None
    def wal(p):
        value=stat(p.with_name(p.name+"-wal"))
        return value if value and value[0]>0 else None
    # A read-only connection can create an empty WAL; its presence is not a
    # committed generation change. Nonempty WAL and DB identities still invalidate.
    return tuple((str(p.resolve()),stat(p),wal(p)) for p in paths)+(cpu_authority_signature(DB),)


def identity_snapshot(c,with_daily=True):
    global _daily_key,_daily_rows
    from voice_release import current
    release=current(DB)
    if release:return release.decorate(read_identity(DB,raw_profiles(c)))
    if not with_daily:return read_identity(DB,raw_profiles(c))
    with _daily_lock:
        before=history_view_signature()
        state=read_identity(DB,raw_profiles(c))
        if before==_daily_key:
            state.daily=_daily_rows
        else:
            raw=before[0][1]
            # A replaced DB file cannot inherit any immutable-row cache.
            file_identity=(str(Path(DB).resolve()),raw[2:] if raw else None)
            state.daily=_daily_index.read(c,file_identity,before[0],state,primary_models(c),latest_corrections(DB))
            if history_view_signature()==before:_daily_key,_daily_rows=before,state.daily
        return state


def cached_review_summary(c):
    global _review_key,_review_rows
    with _review_lock:
        before=history_view_signature()
        if before==_review_key:return _review_rows
        result=review_summary(c,DB)
        if history_view_signature()==before:_review_key,_review_rows=before,result
        return result


def name_map(identity):
    return {k:identity.names.get(k) for k in identity.groups}


def configured_model():
    path=Path(DB).with_name("history-plan.json")
    if not path.exists():return None
    return json.loads(path.read_text(encoding="utf-8-sig")).get("model")


def primary_models(c, shas=None):
    preferred=configured_model()
    out={}
    where="" if shas is None else " WHERE sha IN (SELECT value FROM json_each(?))"
    args=() if shas is None else (json.dumps(sorted(shas)),)
    for r in c.execute("SELECT sha,model,SUM(duration) AS covered FROM chunks"+where+" GROUP BY sha,model ORDER BY covered DESC,model",args):
        sha=r["sha"]
        if sha not in out or r["model"]==preferred:out[sha]=r["model"]
    return out


def source_rows(c, shas=None):
    """Deduplicate physical audio, but preserve all observed recording dates."""
    by={}
    for r in c.execute("SELECT sha,duration,state,timeline,ROWID AS ordinal FROM sources ORDER BY ordinal DESC"):
        sha=r["sha"]
        if shas is not None and sha not in shas:continue
        item=by.setdefault(sha,{"sha":sha,"duration":None,"state":r["state"],"source_count":0,"dates":{},"ordinal":r["ordinal"]})
        item["source_count"]+=1
        if r["duration"] is not None:
            item["duration"]=max(item["duration"] or 0,r["duration"])
        # A completed source with the same verified bytes supplies the derived result.
        if r["state"]=="complete" or (r["state"]=="processing" and item["state"]=="failed"):
            item["state"]=r["state"]
        for span in json.loads(r["timeline"] or "[]"):
            stamp=span.get("recordedStart") if isinstance(span,dict) else None
            if not isinstance(stamp,str):continue
            try:dt=datetime.fromisoformat(stamp.replace("Z","+00:00"))
            except ValueError:continue
            if dt.tzinfo is not None:item["dates"][stamp]=dt
    metrics=c.execute("SELECT sha,COUNT(*) AS chunks,MAX(start+duration) as processed_end FROM chunks GROUP BY sha")
    for r in metrics:
        if r["sha"] in by:by[r["sha"]].update(chunks=r["chunks"],processed_end=r["processed_end"])
    for item in by.values():
        dates=item.pop("dates")
        observed=sorted(dates,key=lambda s:dates[s])
        first=observed[0] if observed else None
        item.update(recorded_start=first,recorded_starts=observed,
                    date=dates[first].date().isoformat() if first else None)
        item.setdefault("chunks",0);item.setdefault("processed_end",0)
    return by


def ordered_recordings(items):
    def key(item):
        stamp=item["recorded_start"]
        dt=datetime.fromisoformat(stamp.replace("Z","+00:00")).timestamp() if stamp else float("-inf")
        return (dt,item.get("ordinal",0),item["sha"])
    out=sorted(items,key=key,reverse=True)
    for item in out:item.pop("ordinal",None)
    return out


def present_chunks(rows,decisions,identity,overlay=None):
    names=name_map(identity)
    for r in rows:
        result=json.loads(r["result"])
        for i,segment in enumerate(result.get("segments",[])):
            yield r,present_segment(segment,r["sha"],r["model"],r["idx"],i,decisions,names,identity,overlay)


def merged_seconds(spans):
    total=0.;last=None
    for a,b in sorted(spans):
        if last is None or a>last:
            total+=b-a
            last=b
        elif b>last:
            total+=b-last
            last=b
    return round(total,3)


def visible_groups(identity):
    return [k for k in identity.groups if not hasattr(identity,"voice_turns") or identity.voice_turns.get(k,0)>0 or identity.names.get(k)]

def identity_status(s,identity):
    groups=visible_groups(identity)
    candidates=sum(identity.profile(k)["state"]=="candidate" for k in groups)
    return dict(s,raw_speakers=s["speakers"],raw_candidates_7min=s["candidates_7min"],
                speakers=len(groups),candidates_7min=candidates,identity_revision=identity.revision)


def review_status(s,counts):
    return dict(s,review_chunks=counts["review_total"],failures=counts["failure_total"],
                review_unreviewed_chunks=counts["unreviewed_total"],
                review_reviewed_chunks=counts["reviewed_total"],
                review_unreviewed_failures=counts["unreviewed_failure_total"],
                review_reviewed_failures=counts["reviewed_failure_total"],
                review_progress=counts)


@router.get("/status")
def history_status():
    ensure_history()
    with connection(DB) as c:
        counts=cached_review_summary(c);identity=identity_snapshot(c)
    return review_status(identity_status(status(DB,review_chunks=counts["review_total"]),identity),counts)


@router.get("/workflow")
def workflow():
    ensure_history()
    with connection(DB) as c:
        identity=identity_snapshot(c)
        count={"candidates":0,"confirmed":0,"collecting":0}
        for sid in visible_groups(identity):
            state=identity.profile(sid)["state"]
            count["candidates" if state=="candidate" else state]+=1
        states={r["state"]:r["cnt"] for r in c.execute("SELECT state,COUNT(*) AS cnt FROM sources GROUP BY state")}
        counts=cached_review_summary(c)
    s=status(DB,review_chunks=counts["review_total"])
    return {"status":review_status(identity_status(s,identity),counts),"speakers":count,
            "recordings":{k:states.get(k,0) for k in ("complete","processing","failed")},
            "review":{"chunks":counts["review_total"],"failures":counts["failure_total"],
                      "pending_chunks":counts["unreviewed_total"],"reviewed_chunks":counts["reviewed_total"],
                      "pending_failures":counts["unreviewed_failure_total"],"reviewed_failures":counts["reviewed_failure_total"]},
            "threshold_seconds":THRESHOLD_SECONDS,"identity_revision":identity.revision}


@router.get("/speakers/names")
def confirmed_names():
    """Only the canonical confirmed-name roster; no daily/evidence scan."""
    ensure_history()
    with connection(DB) as c:
        state=identity_snapshot(c,with_daily=False)
        return sorted((dict(id=k,name=state.names[k],identity_revision=state.revision) for k in state.groups if state.names.get(k)),key=lambda x:(x["name"].casefold(),x["id"]))


import person_context as pc
from insights_routes import local_only
from fastapi import Depends

@router.get("/speakers/{speaker_id}/context",dependencies=[Depends(local_only)])
def profile_context(speaker_id:str):
    return dict(context=pc.read(DB).get(speaker_id),summary=pc.story(DB,speaker_id))

@router.post("/speakers/{speaker_id}/context",dependencies=[Depends(local_only)])
def edit_context(speaker_id:str,body:pc.Card):
    with connection(DB) as c:
        state=identity_snapshot(c,with_daily=False)
        require_identity(state,speaker_id,canonical=True)
        result=pc.update(DB,speaker_id,body,state.names)
        from voice_refresh import schedule
        schedule(speaker_id)
        return result

@router.get("/speakers")
def candidates(scope:Literal["candidate","confirmed","collecting","all","legacy"]="legacy"):
    ensure_history()
    with connection(DB) as c:
        identity=identity_snapshot(c);sources=evidence_sources(c)
        rows=[identity.profile(k,sources) for k in identity.groups
              if not hasattr(identity,"voice_turns") or identity.voice_turns.get(k,0)>0 or identity.names.get(k)]
    cards=pc.read(DB)
    for row in rows:
        if row['id'] in cards:row['context']=cards[row['id']]
    rows=[r for r in rows if scope=="all" or (scope=="legacy" and r.get("context")) or r["state"]==scope or
           (scope=="legacy" and r["state"] in ("candidate","confirmed"))]
    return sorted(rows,key=lambda r:(r["name"] is not None,-r["seconds"],r["id"]))


def require_identity(state,sid,canonical=False):
    if sid not in state.rows:raise HTTPException(404,"说话人不存在")
    if canonical and state.canonical(sid)!=sid:raise HTTPException(409,"说话人已合并，请刷新后选择保留组")
    return sid


def identity_change(revision,operation):
    ensure_history()
    with connection(DB) as c:rows=raw_profiles(c)
    try:
        result=change_identity(DB,rows,revision,operation)
        from voice_refresh import schedule
        schedule()
        return result
    except IdentityConflict as e:raise HTTPException(409,"说话人列表已更新，请刷新后确认") from e


class NameConfirmation(BaseModel):
    name:str
    confirmed:bool
    revision:int|None=Field(default=None,ge=0)


@router.post("/speakers/{speaker_id}/name")
def name_speaker(speaker_id:str,body:NameConfirmation):
    name=body.name.strip()
    if not body.confirmed or not name or len(name)>100:
        raise HTTPException(400,"请确认说话人姓名")
    outcome={}
    def transform(state):
        require_identity(state,speaker_id,True)
        events,target,merged=confirmed_name_events(state,speaker_id,name)
        outcome.update(canonical_id=target,merged_ids=merged,
                       merge_positions=[i for i,e in enumerate(events) if e[0]=='merge'])
        return events
    result=identity_change(body.revision,transform)
    positions=outcome.pop('merge_positions')
    return dict(result,**outcome,merge_event_ids=[result['event_ids'][i] for i in positions])


class IdentityConfirmation(BaseModel):
    confirmed:bool
    revision:int=Field(ge=0)


class MergeConfirmation(IdentityConfirmation):
    source_id:str
    target_id:str
    confirm_name_conflict:bool=False


class UndoConfirmation(IdentityConfirmation):
    event_id:int=Field(gt=0)


class AliasConfirmation(IdentityConfirmation):
    speaker_id:str
    alias:str
    operation:Literal["add","remove"]


@router.get("/identity/changes")
def identity_changes():
    ensure_history()
    with connection(DB) as c:
        state=identity_snapshot(c)
        sources=evidence_sources(c)
    return {"revision":state.revision,"events":state.event_view(),
            "groups":[state.profile(k,sources) for k in sorted(state.groups)]}


@router.post("/identity/merge")
def merge_identity(body:MergeConfirmation):
    if not body.confirmed:raise HTTPException(400,"请人工确认同一说话人")
    def transform(state):
        a=require_identity(state,body.source_id,True);b=require_identity(state,body.target_id,True)
        if a==b:raise HTTPException(400,"两个说话人已经属于同一组")
        source_name,target_name=state.names.get(a),state.names.get(b)
        if source_name and not target_name:
            raise HTTPException(400,"请将已命名说话人设为保留组")
        if source_name and target_name and source_name!=target_name and not body.confirm_name_conflict:
            raise HTTPException(409,"两组已有不同人工姓名，请确认保留姓名")
        return [("merge",a,b,None,None)]
    return identity_change(body.revision,transform)


@router.post("/identity/undo")
def undo_identity(body:UndoConfirmation):
    if not body.confirmed:raise HTTPException(400,"请确认撤销合并")
    def transform(state):
        event=next((e for e in state.events if e["id"]==body.event_id and e["operation"]=="merge"),None)
        if event is None:raise HTTPException(404,"合并记录不存在")
        if event["id"] in state.undone:raise HTTPException(409,"该合并已撤销")
        return [("undo",event["source_id"],event["target_id"],None,event["id"])]
    return identity_change(body.revision,transform)


@router.post("/identity/alias")
def alias_identity(body:AliasConfirmation):
    alias=body.alias.strip()
    if not body.confirmed or not alias or len(alias)>100:
        raise HTTPException(400,"请确认别名")
    def transform(state):
        sid=require_identity(state,body.speaker_id,True)
        members=state.members(sid)
        owners=[k for k in members if alias in state.aliases[k]]
        if body.operation=="add":
            return [] if owners else [("alias_add",sid,None,alias,None)]
        return [("alias_remove",k,None,alias,None) for k in owners]
    return identity_change(body.revision,transform)


def raw_speaker_sources(c,members):
    """Cheap candidate filter, followed by the original exact JSON membership test.

    Stored chunks are JSON from the history writer. ASCII IDs with any escaped
    character may use a JSON ASCII Unicode escape sequence; keep those rows conservatively.
    Complex IDs and very large merge groups use the original unrestricted scan.
    Text containing an ID is only a coarse candidate, never evidence of identity.
    """
    members=tuple(members)
    if not members:return set()
    placeholders=",".join("?" for _ in members)
    prefilter=""
    args=members
    if len(members)<=32 and all(re.fullmatch(r"[A-Za-z0-9_:-]+",sid) for sid in members):
        terms=" OR ".join("instr(ch.result,?)>0" for _ in members)
        prefilter=f"({terms} OR instr(ch.result,?)>0) AND "
        args=(*members,r"\u00",*members)
    return {r[0] for r in c.execute(f"""
        SELECT DISTINCT ch.sha FROM chunks ch CROSS JOIN json_each(ch.result,'$.segments') seg
        WHERE {prefilter}json_extract(seg.value,'$.global_id') IN ({placeholders})
    """,args)}


def speaker_segments(c,speaker_id,decisions,identity):
    """Effective segments of one best-covered/selected version per recording."""
    canonical=identity.canonical(speaker_id)
    members=identity.members(canonical)
    if not members:return []
    corrected={k for k,v in decisions.items() if v["operation"]=="assign" and v["speaker_id"] in members}
    from identity_overlay import OverlayView,overlay_path
    path=overlay_path(DB)
    candidates=OverlayView(path,identity,None,target_id=canonical)
    if getattr(candidates,"voice",None) or (candidates.b6 and identity.names.get(canonical)):
        # B6 rejects legacy automatic names, even when its gallery is stale.
        # A named person appears only through an exact accepted overlay row or
        # an explicit current turn correction. Preserve the full recording
        # totals/filter semantics while avoiding unrelated segment parsing.
        keys=set(candidates.rows)|corrected
        models=primary_models(c,{k[0] for k in keys})
        chunks={}
        for sha,model,idx,i in keys:
            if models.get(sha)==model:chunks.setdefault((sha,model,idx),[]).append(i)
        names=name_map(identity);rows=[]
        for (sha,model,idx),indexes in sorted(chunks.items()):
            r=c.execute("SELECT sha,model,idx,start,duration,result FROM chunks WHERE sha=? AND model=? AND idx=?",(sha,model,idx)).fetchone()
            if r is None:continue
            segments=json.loads(r["result"]).get("segments",[])
            for i in sorted(indexes):
                if not 0<=i<len(segments):continue
                seg=present_segment(segments[i],sha,model,idx,i,decisions,names,identity,candidates)
                if seg["display_global_id"]==canonical:rows.append((r,seg))
        return rows
    # Unnamed/legacy identities still require raw candidates and exact B6
    # abstention vs pending provenance. Restrict the snapshot to those sources.
    shas=raw_speaker_sources(c,members)|{k[0] for k in corrected}|candidates.target_shas(canonical)
    if not shas:return []
    models=primary_models(c,shas)
    overlay=OverlayView(path,identity,shas)
    rows=[]
    for sha in sorted(shas):
        if sha not in models:continue
        selected=c.execute("SELECT sha,model,idx,start,duration,result FROM chunks WHERE sha=? AND model=? ORDER BY idx",(sha,models[sha]))
        for r,seg in present_chunks(selected,decisions,identity,overlay):
            if seg["display_global_id"]==canonical:rows.append((r,seg))
    return rows


def grouped_spans(segments):
    grouped={}
    for r,s in segments:
        span=valid_span(s.get("start"),s.get("end"),r["start"],r["start"]+r["duration"])
        if span:grouped.setdefault(r["sha"],[]).append(span)
    return grouped


def source_audio_availability(c,shas):
    archive=Path(ARCHIVE).resolve()
    available={}
    for r in c.execute("SELECT sha,path FROM sources WHERE sha IN (SELECT value FROM json_each(?))",(json.dumps(sorted(shas)),)):
        if not available.get(r["sha"]):
            p=Path(r["path"]).resolve()
            available[r["sha"]]=p.is_relative_to(archive) and p.is_file()
    return available


def cached_speaker_transcript_rows(c,canonical,decisions,identity,generation):
    key=(generation,canonical,identity.revision)
    with _speaker_rows_lock:
        rows=_speaker_rows_cache.get(key)
        if rows is not None:_speaker_rows_cache.move_to_end(key)
    if rows is not None:
        # Audio can be removed independently of the database. Playback reflects
        # the current filesystem, even for cached transcript text.
        availability=source_audio_availability(c,{x["sha"] for x in rows})
        return [dict(x,audio_available=availability.get(x["sha"],False)) if x["audio_available"]!=availability.get(x["sha"],False) else x for x in rows]
    rows=speaker_transcript_rows(c,speaker_segments(c,canonical,decisions,identity))
    if history_view_signature()==generation:
        with _speaker_rows_lock:
            _speaker_rows_cache[key]=rows;_speaker_rows_cache.move_to_end(key)
            while len(_speaker_rows_cache)>4:_speaker_rows_cache.popitem(last=False)
    return rows


def speaker_transcript_rows(c,segments):
    """One row per effective timed transcript; no guessed wall-clock date."""
    shas={r["sha"] for r,_ in segments}
    if not shas:return []
    sources={}
    for r in c.execute("SELECT sha,timeline,path FROM sources WHERE sha IN (SELECT value FROM json_each(?))",(json.dumps(sorted(shas)),)):
        sources.setdefault(r["sha"],[]).append(r)
    archive=Path(ARCHIVE).resolve()
    mapped={}
    for sha,rows in sources.items():
        mapping=source_timeline_map([json.loads(r["timeline"] or "[]") for r in rows])
        cached=any((p:=Path(r["path"]).resolve()).is_relative_to(archive) and p.is_file() for r in rows)
        mapped[sha]=(mapping,cached)
    out=[]
    seen=set()
    for r,s in segments:
        span=valid_span(s.get("start"),s.get("end"),r["start"],r["start"]+r["duration"])
        text=s.get("text")
        if not span or not isinstance(text,str) or not text.strip():continue
        a,b=span
        sha=r["sha"]
        key=(sha,a,b,text)
        if key in seen:continue
        seen.add(key)
        mapping,cached=mapped.get(sha,([],False))
        point=round(a*1_000_000)
        wall=next(((point+origin)/1_000_000 for lo,hi,origin in mapping if lo<=point<hi),None)
        stamp=datetime.fromtimestamp(wall,timezone(timedelta(hours=8))).isoformat() if wall is not None else None
        out.append({"sha":sha,"start":a,"end":b,"text":text,"recorded_at":stamp,
                    "date":stamp[:10] if stamp else None,"audio_available":cached,
                    "speaker_id":s["display_global_id"],"confirmed_name":s["confirmed_name"],"recognized_name":s["recognized_name"],"identity_source":s["identity_source"],"identity_overlay_run":s["identity_overlay_run"],"identity_lane":s.get("identity_lane"),
                    "speaker_number":s.get("speaker_number"),"identity_prediction_model":s.get("identity_prediction_model"),
                    "corrected":s["corrected"],"model":r["model"],"segment_ref":s["segment_ref"]})
    out.sort(key=lambda x:(x["recorded_at"] is None,
                           -(datetime.fromisoformat(x["recorded_at"]).timestamp()) if x["recorded_at"] else 0,
                           x["sha"],x["start"]))
    return out


@router.get("/speakers/{speaker_id}/transcripts")
def speaker_transcripts(speaker_id:str,q:str=Query("",max_length=200),
                        from_date:date|None=None,to_date:date|None=None,
                        sha:str|None=None,audio:Literal["all","available","missing"]="all",limit:int=Query(60,ge=1,le=200),
                        offset:int=Query(0,ge=0),order:Literal["newest","oldest"]="newest"):
    if from_date and to_date and from_date>to_date:raise HTTPException(422,"起止日期不正确")
    if sha is not None:source_hash(sha)
    ensure_history()
    generation=history_view_signature()
    decisions=latest_corrections(DB)
    with connection(DB) as c:
        identity=identity_snapshot(c,with_daily=False);require_identity(identity,speaker_id)
        canonical=identity.canonical(speaker_id)
        rows=cached_speaker_transcript_rows(c,canonical,decisions,identity,generation)
        name=identity.names.get(canonical)
        revision=identity.revision
    def included(x):
        if sha and x["sha"]!=sha:return False
        if audio!="all" and x["audio_available"]!=(audio=="available"):return False
        day=x["date"]
        if from_date and (not day or day<from_date.isoformat()):return False
        if to_date and (not day or day>to_date.isoformat()):return False
        return all(word.casefold() in x["text"].casefold() for word in q.split())
    filtered=[x for x in rows if included(x)]
    if order=="oldest":
        dated=sorted((x for x in filtered if x["recorded_at"]),key=lambda x:(x["recorded_at"],x["sha"],x["start"]))
        filtered=dated+[x for x in filtered if not x["recorded_at"]]
    # Keep unknown calendar dates explicit, including ambiguous duplicate-source metadata.
    observed={}
    for x in rows:
        item=observed.setdefault(x["sha"],{"sha":x["sha"],"segment_count":0,"recorded_at":None})
        item["segment_count"]+=1
        if x["recorded_at"] and (not item["recorded_at"] or x["recorded_at"]<item["recorded_at"]):
            item["recorded_at"]=x["recorded_at"]
    def seconds(items):
        by={}
        for x in items:by.setdefault(x["sha"],[]).append((x["start"],x["end"]))
        return round(sum(merged_seconds(v) for v in by.values()),3)
    return {"speaker":{"id":canonical,"name":name},"identity_revision":revision,
            "items":filtered[offset:offset+limit],"total":len(filtered),
            "all_segments":len(rows),"recording_count":len(observed),
            "audio_available_count":sum(x["audio_available"] for x in rows),
            "audio_missing_count":sum(not x["audio_available"] for x in rows),
            "matched_seconds":seconds(filtered),"all_matched_seconds":seconds(rows),
            "recordings":list(observed.values()),
            "next_offset":offset+limit if offset+limit<len(filtered) else None}


@router.get("/speakers/{speaker_id}/recordings")
def speaker_recordings(speaker_id:str,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    ensure_history()
    decisions=latest_corrections(DB)
    with connection(DB) as c:
        identity=identity_snapshot(c,with_daily=False);require_identity(identity,speaker_id)
        grouped=grouped_spans(speaker_segments(c,speaker_id,decisions,identity))
        meta=source_rows(c,set(grouped))
    rows=[]
    for sha,spans in grouped.items():
        if sha not in meta:continue
        rows.append(dict(meta[sha],segment_count=len(spans),matched_seconds=merged_seconds(spans),
                         canonical_id=identity.canonical(speaker_id)))
    return ordered_recordings(rows)[offset:offset+limit]


def speaker_evidence(c,speaker_id,decisions,identity,limit,segments=None):
    canonical=identity.canonical(speaker_id);members=identity.members(canonical)
    clips=[]
    if segments is None:segments=speaker_segments(c,speaker_id,decisions,identity)
    for r,s in segments:
        # Recognized overlay labels must not feed themselves back into enrollment.
        if s.get("identity_source")=="approved_reference_overlay":continue
        span=valid_span(s.get("start"),s.get("end"),r["start"],r["start"]+r["duration"])
        if not span:continue
        a,b=span;b=min(b,a+20)
        if b-a<1:continue
        clips.append({"sha":r["sha"],"start":a,"end":b,"duration":b-a,
                      "source":"manual_segment" if s["corrected"] else "model_segment",
                      "speaker_id":canonical,"assigned_global_id":s["assigned_global_id"],
                      "original_global_id":s["original_global_id"],"purity_verified":False})
    if not clips:
        placeholders=",".join("?" for _ in members)
        for r in c.execute(f"""
            SELECT t.sha,t.idx,t.tracks,MIN(ch.start) AS offset,MAX(ch.start) AS last_offset,
                    MIN(ch.duration) AS duration,MAX(ch.duration) AS last_duration
            FROM track_chunks t JOIN chunks ch ON ch.sha=t.sha AND ch.idx=t.idx
            WHERE EXISTS(SELECT 1 FROM evidence e WHERE e.sha=t.sha AND e.idx=t.idx AND e.speaker_id IN ({placeholders}))
            GROUP BY t.sha,t.idx
        """,members):
            if r["offset"]!=r["last_offset"] or r["duration"]!=r["last_duration"]:continue
            if any(k[0]==r["sha"] and k[2]==r["idx"] and v["operation"]!="reset" for k,v in decisions.items()):continue
            for track in json.loads(r["tracks"]):
                if track.get("global_id") not in members:continue
                span=valid_span(track.get("start"),track.get("end"),0,r["duration"])
                if not span:continue
                a,b=span;b=min(b,a+20)
                if b-a>=1:
                    clips.append({"sha":r["sha"],"start":a+r["offset"],"end":b+r["offset"],"duration":b-a,
                                  "source":"model_track","speaker_id":canonical,"assigned_global_id":track.get("global_id"),
                                  "original_global_id":track.get("global_id"),"purity_verified":False})
    return representative_clips(clips,limit)


@router.get("/speakers/{speaker_id}/evidence")
def evidence(speaker_id:str,limit:int=Query(8,ge=1,le=30)):
    ensure_history()
    decisions=latest_corrections(DB)
    with connection(DB) as c:
        identity=identity_snapshot(c,with_daily=False);require_identity(identity,speaker_id)
        return speaker_evidence(c,speaker_id,decisions,identity,limit)


@router.get("/speakers/{speaker_id}/summary")
def speaker_summary(speaker_id:str,limit:int=Query(8,ge=1,le=30)):
    ensure_history();decisions=latest_corrections(DB)
    with connection(DB) as c:
        identity=identity_snapshot(c);require_identity(identity,speaker_id)
        segments=speaker_segments(c,speaker_id,decisions,identity)
        grouped=grouped_spans(segments)
        profile=identity.profile(speaker_id,evidence_sources(c))
        clips=speaker_evidence(c,speaker_id,decisions,identity,limit,segments)
        return {"revision":identity.revision,"speaker":profile,"clips":clips,
                "recording_count":len(grouped),
                "matched_seconds":round(sum(merged_seconds(v) for v in grouped.values()),3)}


COMPARISON_METHOD="dual_encoder_centroid_cosine_max_pair"


@router.get("/speakers/{speaker_id}/duplicates")
def duplicates(speaker_id:str,limit:int=Query(8,ge=1,le=30)):
    ensure_history()
    with connection(DB) as c:
        identity=identity_snapshot(c);require_identity(identity,speaker_id)
        canonical=identity.canonical(speaker_id);sources=evidence_sources(c)
        vectors=vector_profiles(c)
        items=[]
        for sid in identity.groups:
            if sid==canonical:continue
            result=compare_groups(identity,canonical,sid,vectors)
            if result["suggested"]:
                items.append(dict(result,speaker=identity.profile(sid,sources)))
    items.sort(key=lambda r:(-r["score"],r["speaker"]["id"]))
    return {"revision":identity.revision,"method":COMPARISON_METHOD,
            "items":items[:limit],"requires_human_confirmation":True}


def overlap_seconds(left,right):
    shared=set(left)&set(right)
    total=0.
    for sha in shared:
        intersections=[]
        for a,b in left[sha]:
            for c,d in right[sha]:
                lo=max(a,c);hi=min(b,d)
                if hi>lo:intersections.append((lo,hi))
        total+=merged_seconds(intersections)
    return sorted(shared),round(total,3)


@router.get("/speakers/{speaker_id}/compare")
def compare(speaker_id:str,other_id:str,limit:int=Query(4,ge=1,le=12)):
    ensure_history();decisions=latest_corrections(DB)
    with connection(DB) as c:
        identity=identity_snapshot(c)
        require_identity(identity,speaker_id);require_identity(identity,other_id)
        a=identity.canonical(speaker_id);b=identity.canonical(other_id)
        if a==b:raise HTTPException(400,"两个说话人已属于同一组")
        sources=evidence_sources(c)
        vectors=vector_profiles(c,set(identity.members(a)+identity.members(b)))
        scores=compare_groups(identity,a,b,vectors)
        def describe(sid):
            segments=speaker_segments(c,sid,decisions,identity);grouped=grouped_spans(segments)
            return {"speaker":identity.profile(sid,sources),"clips":speaker_evidence(c,sid,decisions,identity,limit,segments),
                    "recording_count":len(grouped),"matched_seconds":round(sum(merged_seconds(v) for v in grouped.values()),3)},grouped
        left,left_spans=describe(a);right,right_spans=describe(b)
    shared,overlap=overlap_seconds(left_spans,right_spans)
    return dict(scores,revision=identity.revision,method=COMPARISON_METHOD,left=left,right=right,
                shared_recordings=shared,overlap_seconds=overlap,requires_human_confirmation=True)


@router.get("/recordings")
def recordings(limit:int=Query(30,ge=1,le=100),offset:int=Query(0,ge=0)):
    ensure_history()
    with connection(DB) as c:rows=source_rows(c)
    return ordered_recordings(rows.values())[offset:offset+limit]


@router.get("/recordings/{sha}")
def derived(sha:str):
    from identity_overlay import OverlayView,overlay_path
    source_hash(sha)
    ensure_history()
    decisions=latest_corrections(DB,sha)
    with connection(DB) as c:
        rows=c.execute("SELECT sha,model,idx,start,duration,result FROM chunks WHERE sha=? ORDER BY model,idx",(sha,)).fetchall()
        if not rows:raise HTTPException(404,"录音尚未转录")
        identity=identity_snapshot(c,with_daily=False)
        versions={};untimed={}
        for r in rows:
            versions.setdefault(r["model"],[])
            result=json.loads(r["result"])
            for item in result.get("unplaced_segments",[]):
                untimed.setdefault(r["model"],[]).append({
                    "chunk_index":r["idx"],"window_start":r["start"],"window_duration":r["duration"],
                    "text":item.get("text"),"raw_start":item.get("raw_start"),"raw_end":item.get("raw_end"),
                    "model_speaker":item.get("speaker"),"part_offset":item.get("part_offset"),
                    "review_reason":"invalid_timestamp_or_token_limit"})
        for r,s in present_chunks(rows,decisions,identity,OverlayView(overlay_path(DB),identity,[sha])):versions[r["model"]].append(s)
        meta=source_rows(c,{sha}).get(sha,{})
        meta.pop("ordinal",None)
    return {"source_hash":sha,"versions":versions,"untimed_versions":untimed,"recording":meta,"identity_revision":identity.revision}


class CorrectionConfirmation(BaseModel):
    model:str=Field(min_length=1,max_length=200)
    chunk_index:int=Field(ge=0)
    segment_index:int=Field(ge=0)
    revision:str=Field(pattern=r"^[a-f0-9]{64}$")
    identity_revision:int|None=Field(default=None,ge=0)
    correction_revision:int|None=Field(default=None,ge=0)
    operation:Literal["assign","assign_name","unknown","reset"]
    speaker_id:str|None=None
    name:str|None=Field(default=None,max_length=100)
    confirmed:bool


@router.post("/recordings/{sha}/corrections")
def confirm_correction(sha:str,body:CorrectionConfirmation):
    source_hash(sha)
    if not body.confirmed:raise HTTPException(400,"请确认修改说话人")
    if (body.operation=="assign")!=bool(body.speaker_id) or (body.operation=="assign_name")!=bool(body.name and body.name.strip()):
        raise HTTPException(400,"选择有效的说话人或标记未知")
    ensure_history()
    with connection(DB) as c:
        row=c.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",(sha,body.model,body.chunk_index)).fetchone()
        if row is None:raise HTTPException(404,"录音分片不存在")
        segments=json.loads(row["result"]).get("segments",[])
        if body.segment_index>=len(segments):raise HTTPException(404,"语音片段不存在")
        state=identity_snapshot(c,with_daily=False)
        if body.speaker_id:require_identity(state,body.speaker_id)
        rows=raw_profiles(c) if body.operation=="assign_name" else None
        segment=segments[body.segment_index]
        if segment_fingerprint(segment)!=body.revision:
            raise HTTPException(409,"片段已更新，请刷新录音后重新确认")
        from correction_feedback import snapshot
        key=(sha,body.model,body.chunk_index,body.segment_index);feedback=snapshot(DB,c,[(key,segment)],state)[key]
        target_name=state.names.get(state.canonical(body.speaker_id)) if body.speaker_id else None
    if body.operation=="assign_name":
        if body.identity_revision is None:raise HTTPException(400,"Identity revision required")
        try:return assign_segment_name(DB,rows,body.identity_revision,sha,body.model,body.chunk_index,body.segment_index,segment,body.name.strip(),feedback=feedback,correction_revision=body.correction_revision)
        except IdentityConflict as e:raise HTTPException(409,"Identity list changed; refresh and retry") from e
    try:append_decision(DB,sha,body.model,body.chunk_index,body.segment_index,segment,body.operation,body.speaker_id,body.identity_revision,feedback=feedback,target_name=target_name,correction_revision=body.correction_revision)
    except CorrectionIdentityConflict as e:raise HTTPException(409,"说话人列表已更新，请刷新后确认") from e
    return {"ok":True}


class BatchCorrectionRef(BaseModel):
    sha:str=Field(pattern=r"^[a-f0-9]{64}$")
    model:str=Field(min_length=1,max_length=200)
    chunk_index:int=Field(ge=0)
    segment_index:int=Field(ge=0)
    revision:str=Field(pattern=r"^[a-f0-9]{64}$")
    identity_revision:int=Field(ge=0)
    correction_revision:int=Field(ge=0)


class BatchCorrectionRequest(BaseModel):
    selection_scope:Literal["selected","same_speaker_selection"]="selected"
    items:list[BatchCorrectionRef]=Field(min_length=1,max_length=2000)
    operation:Literal["assign","assign_name"]
    speaker_id:str|None=None
    name:str|None=Field(default=None,max_length=100)
    confirmed:bool


class BatchUndoRequest(BaseModel):
    confirmed:bool


def batch_source(c,key,cache):
    sha,model,chunk_idx,idx=key
    k=(sha,model,chunk_idx)
    if k not in cache:
        row=c.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",k).fetchone()
        cache[k]=json.loads(row["result"]).get("segments",[]) if row else []
    segments=cache[k]
    return segments[idx] if 0<=idx<len(segments) else None


@router.post("/corrections/batch")
def confirm_batch(body:BatchCorrectionRequest):
    from batch_corrections import batch_assign,BatchConflict
    if not body.confirmed or (body.operation=="assign")!=bool(body.speaker_id) or (body.operation=="assign_name")!=bool(body.name and body.name.strip()):
        raise HTTPException(400,"Confirm an exact selected-turn assignment")
    ensure_history()
    with connection(DB) as c:
        c.execute("BEGIN")
        cache={};items=[];revision=body.items[0].identity_revision
        for r in body.items:
            key=(r.sha,r.model,r.chunk_index,r.segment_index)
            segment=batch_source(c,key,cache)
            if segment is None or segment_fingerprint(segment)!=r.revision or r.identity_revision!=revision:
                raise HTTPException(409,"Segment changed; refresh")
            items.append((key,segment,r.correction_revision))
        from correction_feedback import snapshot
        state=identity_snapshot(c,with_daily=False);feedback=snapshot(DB,c,[(key,seg) for key,seg,_ in items],state)
        try:return batch_assign(DB,raw_profiles(c),revision,items,body.operation,body.speaker_id,(body.name or "").strip(),feedback_by_key=feedback,selection_scope=body.selection_scope)
        except BatchConflict as e:raise HTTPException(409,"Selection changed; refresh and retry") from e


@router.post("/corrections/batch/{batch}/undo")
def undo_batch(batch:str,body:BatchUndoRequest):
    from batch_corrections import batch_undo,BatchConflict
    if not body.confirmed or not re.fullmatch(r"[a-f0-9]{32}",batch):raise HTTPException(400,"Confirm undo")
    ensure_history()
    with connection(DB) as c:
        c.execute("BEGIN");cache={}
        def verify(key,fingerprint):
            segment=batch_source(c,key,cache)
            return segment is not None and segment_fingerprint(segment)==fingerprint
        try:return batch_undo(DB,batch,verify)
        except BatchConflict as e:raise HTTPException(409,"A selected turn changed; nothing undone") from e


@router.get("/corrections/feedback")
def feedback_export():
    from correction_feedback import export_feedback
    from contextlib import closing
    path=correction_path(DB)
    if not path.is_file():return {"version":1,"events":[],"groups":0}
    import sqlite3
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c, closing(sqlite3.connect(Path(DB).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as history:
        return export_feedback(c,history)


@router.get("/review")
def review(limit:int=Query(30,ge=1,le=100),offset:int=Query(0,ge=0),
           state:Literal["all","pending","reviewed"]="all"):
    ensure_history()
    with connection(DB) as c:
        chunks,failures=review_queue(c,DB)
    counts=review_counts(chunks,failures)
    selected=[r for r in chunks if state=="all" or r["state"]==state]
    selected_failures=[r for r in failures if state=="all" or r["state"]==state]
    return dict(counts,items=selected[offset:offset+limit],total=counts["review_total"],
                failure_items=selected_failures[offset:offset+limit],
                filtered_total=len(selected),filtered_failure_total=len(selected_failures))


class ReviewReference(BaseModel):
    kind:Literal["chunk","failure"]
    key:str=Field(pattern=r"^[a-f0-9]{64}$")
    revision:str=Field(pattern=r"^[a-f0-9]{64}$")
    decision_revision:int=Field(ge=0)


class ReviewConfirmation(BaseModel):
    operation:Literal["confirm","revoke"]
    items:list[ReviewReference]=Field(min_length=1,max_length=100)
    confirmed:bool


@router.post("/review/decisions")
def decide_review(body:ReviewConfirmation):
    if not body.confirmed:raise HTTPException(400,"请人工确认所选复核操作")
    requested=[r.model_dump() for r in body.items]
    keys={(r["kind"],r["key"]) for r in requested}
    if len(keys)!=len(requested):raise HTTPException(400,"请勿重复选择同一复核条目")
    ensure_history()
    with connection(DB) as c:
        chunks,failures=raw_review_items(c)
    current={(r["kind"],r["key"]):r["revision"] for r in chunks+failures}
    if any(current.get((r["kind"],r["key"]))!=r["revision"] for r in requested):
        raise HTTPException(409,"录音或失败任务已更新，请刷新复核列表")
    try:return append_review_decisions(DB,chunks+failures,body.operation,requested)
    except ReviewConflict as e:raise HTTPException(409,"复核状态已更新，请刷新后确认") from e


@router.get("/audio/{sha}/clip")
def audio_clip(sha:str,start:float=Query(ge=0),end:float=Query(gt=0)):
    source_hash(sha)
    ensure_history()
    from speaker_clip import MAX_CLIP_SECONDS,pcm_excerpt
    if not 0<end-start<=MAX_CLIP_SECONDS:raise HTTPException(422,"片段长度需在120秒以内")
    with connection(DB) as c:rows=c.execute("SELECT path FROM sources WHERE sha=?",(sha,)).fetchall()
    for r in rows:
        path=Path(r["path"]).resolve()
        if path.is_relative_to(ARCHIVE.resolve()) and path.is_file():
            try:return Response(pcm_excerpt(path,start,end),media_type="audio/wav",headers={"Cache-Control":"private, max-age=3600"})
            except (ValueError,OSError,RuntimeError) as exc:
                raise HTTPException(422,"该原音片段无法读取，请打开完整录音重试") from exc
    raise HTTPException(404,"原始录音未缓存")


@router.get("/audio/{sha}")
def audio(sha:str):
    source_hash(sha)
    ensure_history()
    with connection(DB) as c:rows=c.execute("SELECT path FROM sources WHERE sha=?",(sha,)).fetchall()
    for r in rows:
        p=Path(r["path"]).resolve()
        if p.is_relative_to(ARCHIVE.resolve()) and p.is_file():
            from audio_playback import browser_audio
            path,mime=browser_audio(p,sha)
            return FileResponse(path,media_type=mime)
    raise HTTPException(404,"原始录音未缓存")


from speaker_quality_routes import create_quality_router
router.include_router(create_quality_router(DB, ARCHIVE))

from identity_overlay_routes import create_identity_overlay_router
router.include_router(create_identity_overlay_router(lambda:DB,lambda:ARCHIVE))
