"""Scoped canonical evidence from our locally derived speech, with transparent phone fallback."""
from contextlib import closing
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
import json
import sqlite3
import hashlib
import re

from assistant_engine import spans_for
from analytics_engine import preferred_model, seconds
from voice_workflow import present_segment, latest_corrections, valid_span, correction_path
from identity_workflow import IdentitySnapshot, events_from, manual_profiles
from insights_engine import InsightsError

SHA=re.compile(r"^[a-f0-9]{64}$")


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(",",":"),sort_keys=True).encode()).hexdigest()


def stamp(value):
    try:
        return datetime.fromisoformat(value.replace("Z","+00:00"))
    except (AttributeError,ValueError):
        return None


def in_period(t,p):
    if not t:
        return False
    return p["date"]<=t.date().isoformat()<p["end_date"] and (p["hour"] is None or t.hour==p["hour"])


def intersects(t,end,p):
    lower=datetime.fromisoformat(p["date"]).replace(tzinfo=t.tzinfo)
    if p["hour"] is not None:
        lower+=timedelta(hours=p["hour"])
        upper=lower+timedelta(hours=1)
    else:
        upper=datetime.fromisoformat(p["end_date"]).replace(tzinfo=t.tzinfo)
    return end>lower and t<upper


def source_generation(db):
    from identity_overlay import overlay_path,cpu_authority_signature
    paths=(db,db.with_name("person-context.json"),db.with_name("voice-release.json"),correction_path(db),db.with_name("history-plan.json"),overlay_path(db))
    def stat(p):
        try:
            s=p.stat()
            return s.st_size,s.st_mtime_ns
        except FileNotFoundError:
            return None
    def wal(p):
        value=stat(p.with_name(p.name+"-wal"))
        return value if value and value[0]>0 else None
    return tuple((stat(p),wal(p)) for p in paths)+(cpu_authority_signature(db),)


class ScopedIdentity:
    """Resolve only observed speaker IDs and explicit human identity-event endpoints.

    The speaker SQLite table also holds biometric vectors; selecting four tiny columns
    from every row still touches the large underlying table pages. Preserve all merge
    and rename events but hydrate profiles by indexed ID, only when text exists.
    """
    def __init__(self,con,history_db,shas=None):
        self.con=con;self.rows={};self.loaded=set();self.events=[];self.snapshot=None;self.overlay=None;self.overlay_db=Path(history_db).with_name("identity-enrollment.sqlite");self.overlay_shas=shas
        path=correction_path(history_db)
        if path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as event_db:
                event_db.row_factory=sqlite3.Row;self.events=events_from(event_db)
                # Name-only identities are explicitly registered in the correction sidecar,
                # not the biometric speakers table. Include these rows in the scoped view.
                self.rows.update((r["id"],r) for r in manual_profiles(event_db));self.loaded.update(self.rows)
        self.endpoints={e[k] for e in self.events for k in ("source_id","target_id") if e.get(k)}

    def resolve(self,segments,decisions):
        ids={s.get("global_id") for s in segments if s.get("global_id")}
        ids.update(e["speaker_id"] for e in decisions.values() if e.get("speaker_id"))
        missing=sorted((ids|self.endpoints)-self.loaded)
        if missing or self.snapshot is None:
            for i in range(0,len(missing),250):
                batch=missing[i:i+250];marks=','.join('?' for _ in batch)
                self.rows.update((r["id"],dict(r)) for r in self.con.execute(
                    f"SELECT id,name,seconds,samples FROM speakers WHERE id IN ({marks})",batch))
            from voice_release import current
            release=current(self.overlay_db)
            if release:
                self.rows.update((k,release.virtual[k]) for k in missing if k in release.virtual)
            self.loaded.update(missing)
            self.snapshot=IdentitySnapshot(self.rows.values(),self.events)
            if self.overlay is None:
                from identity_overlay import OverlayView
                self.overlay=OverlayView(self.overlay_db,self.snapshot,self.overlay_shas)
                targets={r["target_id"] for r in self.overlay.rows.values()}-self.loaded
                if targets:
                    for i in range(0,len(targets),250):
                        batch=sorted(targets)[i:i+250];marks=','.join('?' for _ in batch)
                        self.rows.update((r["id"],dict(r)) for r in self.con.execute(f"SELECT id,name,seconds,samples FROM speakers WHERE id IN ({marks})",batch))
                    if release:
                        self.rows.update((k,release.virtual[k]) for k in targets if k in release.virtual)
                    self.loaded.update(targets);self.snapshot=IdentitySnapshot(self.rows.values(),self.events)
            self.overlay.state=self.snapshot
        return self.snapshot,{sid:self.snapshot.names.get(sid) for sid in self.snapshot.groups}


def rows_for_period(archive, history_db, p, fallback_sql, args):
    """Only scoped text; all-history scan limited to lightweight source metadata.
    Each local segment appears once at its observed start, never guessed/clipped words.
    """
    history_db=Path(history_db)
    import person_context as pc
    cards=pc.read(history_db)
    # Original phone text contains no authoritative local speaker assignment.
    orig = []
    # Date-first index is critical on a retained multi-year archive: SQLite otherwise
    # prefers the kind-first index and visits all transcripts. Exact old asset revision
    # binding also prevents a same-ID replacement from suppressing historical text.
    has_binding=archive.execute("SELECT 1 FROM source.sqlite_master WHERE name='record_asset_links' AND type='table'").fetchone()
    binding_join="LEFT JOIN source.record_asset_links l ON l.record_id=m.id AND l.asset_id=m.asset_id" if has_binding else ""
    revision_guard="AND l.revision=json_extract(a.body,'$.contentRevision')" if has_binding else ""
    sql=f"""SELECT m.id,m.start,m.asset_id,r.body,
      json_extract(a.body,'$.contentRevision') rev,json_extract(a.body,'$.sha256') asset_sha,a.id available_asset
      FROM meta_records m INDEXED BY meta_day_hour_kind_start CROSS JOIN source.records r ON r.id=m.id
      {binding_join} LEFT JOIN source.assets a ON a.id=m.asset_id {revision_guard} WHERE {fallback_sql}"""
    for r in archive.execute(sql,args):
        body=json.loads(r[3])
        orig.append(dict(id=r[0],start=r[1],end=body.get("end"),text=body.get("text") or "",
                         origin="auday_fallback",asset_id=r[2],asset_revision=r[4],asset_sha=r[5],
                         revision=digest(body),catalogued=bool(r[6])))
    processing=set();quality_review=set();mapping_review=set()
    local=[]; pending=set(); complete=set(); represented=set(); aliases={}; complete_silence=set(); mapped_coverage=defaultdict(list)
    if history_db.is_file():
        with closing(sqlite3.connect(history_db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
            con.row_factory=sqlite3.Row
            con.execute("BEGIN")
            tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "sources" in tables and "chunks" in tables:
                groups=defaultdict(list)
                for r in con.execute("SELECT asset,revision,sha,timeline,duration,state FROM sources"):
                    if not SHA.fullmatch(r["sha"] or ""):
                        continue
                    spans=list(spans_for(json.loads(r["timeline"] or "[]")))
                    if not any(intersects(t,t+timedelta(seconds=b-a),p) for a,b,t in spans):
                        continue
                    groups[r["sha"]].append((dict(r),spans))
                    aliases[(r["asset"],str(r["revision"] or ""))]=r["sha"]
                if groups:
                    scoped_identity=None
                    preferred=preferred_model(history_db)
                    for sha,source_group in groups.items():
                        # Prefer the longest mapped timeline, stable earlier observation on ties.
                        source,spans=min(source_group,key=lambda pair:(-seconds((a,b) for a,b,_ in pair[1]),
                                                min(t.isoformat() for _,_,t in pair[1]),pair[0]["asset"]))
                        # A source hash aliases byte-identical copies; select one wall observation.
                        # If overlapping timeline spans map a segment to distinct times, omit as ambiguous.
                        meta=list(con.execute("SELECT model,idx,start,duration FROM chunks WHERE sha=? ORDER BY model,idx",(sha,)))
                        by_model=defaultdict(list)
                        for r in meta:
                            by_model[r["model"]].append(r)
                        model=preferred if preferred in by_model else min(by_model,key=lambda m:(-seconds((r["start"],r["start"]+r["duration"]) for r in by_model[m]),m)) if by_model else None
                        if model is None:
                            pending.add(sha);processing.add(sha);continue
                        source_complete=any(x["state"]=="complete" for x,_ in source_group)
                        expected=max((float(x["duration"] or 0) for x,_ in source_group),default=0)
                        covers=seconds((r["start"],r["start"]+r["duration"]) for r in by_model[model])
                        done=source_complete and expected>0 and covers>=expected-0.1
                        if not done:
                            processing.add(sha)
                        decisions=latest_corrections(history_db,sha)
                        represented_before=len(local)
                        has_window_chunk=False
                        for r in by_model[model]:
                            ca,cb=r["start"],r["start"]+r["duration"]
                            if not any(max(a,ca)<min(b,cb) and intersects(t+timedelta(seconds=max(a,ca)-a),
                                    t+timedelta(seconds=min(b,cb)-a),p) for a,b,t in spans):
                                continue
                            has_window_chunk=True
                            result=json.loads(con.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",
                                                        (sha,model,r["idx"])).fetchone()[0])
                            if result.get("asr_review_required") or result.get("tail_speech_review_seconds",0):
                                quality_review.add(sha)
                                done=False
                            segments=result.get("segments",[])
                            if not segments:continue
                            if scoped_identity is None:scoped_identity=ScopedIdentity(con,history_db,groups.keys())
                            identity,names=scoped_identity.resolve(segments,decisions)
                            for i,segment in enumerate(segments):
                                s=present_segment(segment,sha,model,r["idx"],i,decisions,names,identity,scoped_identity.overlay)
                                ab=valid_span(s.get("start"),s.get("end"),ca,cb)
                                text=str(s.get("text") or "").strip()
                                if not ab or not text:
                                    continue
                                a,b=ab
                                mapped=set()
                                for lo,hi,t in spans:
                                    if lo<=a<hi:
                                        start=t+timedelta(seconds=a-lo)
                                        end=t+timedelta(seconds=b-lo) if b<=hi else None
                                        mapped.add((start.isoformat(),end.isoformat() if end else None))
                                if len(mapped)!=1:
                                    mapping_review.add(sha)
                                    done=False
                                    continue
                                t0,t1=next(iter(mapped))
                                if not in_period(stamp(t0),p):
                                    continue
                                ref=s["segment_ref"]
                                # identity revision is for navigation; effective speaker changes alone
                                # determine the scoped fingerprint, not unrelated global edits.
                                revision=digest([ref["revision"],s.get("display_name"),
                                                 s.get("display_global_id") if s.get("display_name") else None,
                                                 t0,t1,sha]+([s["identity_source"]] if s.get("recognized_name") else []))
                                context=pc.background(cards.get(s.get("display_global_id")))
                                local.append(dict(**({"person_context":context} if context else {}),id=f"local:{sha}:{digest([model,r['idx'],i])[:24]}",
                                    origin="local_asr",start=t0,end=t1,text=text,sha=sha,segment_ref=ref,
                                    speaker_name=s.get("display_name"),speaker_id=s.get("display_global_id") if s.get("display_name") else None,
                                    **({"identity_source":s["identity_source"],"identity_overlay_run":s["identity_overlay_run"]} if s.get("recognized_name") else {}),
                                    file_start=a,file_end=b,detail_url="/api/history/recordings/"+sha,
                                    revision=revision,asset_id=source["asset"],asset_revision=source["revision"]))
                        if len(local)>represented_before:
                            represented.add(sha)
                        # Map completed chunk timing into wall clock. Do not infer
                        # continuous coverage across pauses inside packed files.
                        for r in by_model[model]:
                            ca,cb=r["start"],r["start"]+r["duration"]
                            for lo,hi,t in spans:
                                a,b=max(lo,ca),min(hi,cb)
                                if a<b:
                                    mapped_coverage[sha].append((t+timedelta(seconds=a-lo),t+timedelta(seconds=b-lo)))
                        if done:
                            complete.add(sha)
                            if has_window_chunk and sha not in represented:
                                complete_silence.add(sha)
                        else:
                            pending.add(sha)
    # A phone record linked by exact source revision or verified SHA is the same
    # recording: prefer local evidence, do not include both representations.
    chosen=list(local);missing=0;provisional=0;suppressed=0
    for r in orig:
        sha=aliases.get((r["asset_id"],str(r["asset_revision"] or "")))
        if not sha and SHA.fullmatch(r["asset_sha"] or ""):
            sha=r["asset_sha"]
        t0,t1=stamp(r["start"]),stamp(r.get("end"))
        observed=bool(t0 and t0.tzinfo and any(a<=t0<b and (not t1 or (t1.tzinfo and t1<=b))
                      for a,b in mapped_coverage.get(sha,())))
        if sha and observed and (sha in represented or sha in complete_silence):
            suppressed+=1
            continue
        r["fallback_reason"]=("awaiting_local_asr" if r["catalogued"] or sha else
                              "missing_audio_catalogue" if r["asset_id"] else "no_audio_reference")
        if r["fallback_reason"]=="awaiting_local_asr":
            provisional+=1
        else:
            missing+=1
        chosen.append(r)
    coverage=dict(local_asr_records=len(local),phone_fallback_records=missing+provisional,
                  phone_text_only_records=missing,phone_pending_records=provisional,
                  suppressed_duplicate_phone_records=suppressed,
                  local_audio_complete=len(complete),local_audio_pending=len(pending),
                  provisional=bool(provisional or pending),policy="local_asr_primary_v1",
                  timing_policy="whole segment assigned once by recorded start; boundary crossing not word-aligned")
    chosen.sort(key=lambda r:(r["start"] or "",r["id"]))
    # Stable across unrelated sync/model or identity edits. Pending source hashes are
    # included even for periods with no text yet, so later local processing invalidates.
    basis=digest([[(r["id"],r["revision"],r.get("fallback_reason")) for r in chosen],
                  sorted(pending),sorted(complete),coverage])
    # Preserve the v1 evidence digest and suppression rules. A review warning still
    # prevents assuming silence, but it does not put a completed file back in queue.
    coverage.update(local_audio_pending=len(processing),
                    local_audio_complete=len((complete|pending)-processing),
                    quality_review_sources=len(quality_review),
                    mapping_review_sources=len(mapping_review),
                    provisional=bool(processing or provisional),
                    coverage_schema=2)
    return basis,chosen,coverage


def candidate_periods(history_db,from_date,to_date,granularity,period_factory):
    # Metadata-only planning for workers: includes audios without synced text.
    # Exact transcript count is returned by evidence, not guessed here.
    if not history_db.is_file():
        return {}
    out=defaultdict(set)
    with closing(sqlite3.connect(history_db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='sources'").fetchone():
            return {}
        for sha,timeline in con.execute("SELECT sha,timeline FROM sources"):
            if not SHA.fullmatch(sha or ""):
                continue
            for a,b,t in spans_for(json.loads(timeline or "[]")):
                end=t+timedelta(seconds=b-a)
                lo=max(t,datetime.fromisoformat(from_date).replace(tzinfo=t.tzinfo))
                hi=min(end,datetime.fromisoformat(to_date).replace(tzinfo=t.tzinfo))
                if lo>=hi:
                    continue
                if granularity=="hour":
                    cur=lo.replace(minute=0,second=0,microsecond=0)
                    step=timedelta(hours=1)
                else:
                    cur=lo.replace(hour=0,minute=0,second=0,microsecond=0)
                    step=timedelta(days=1)
                while cur<hi:
                    p=period_factory(granularity,cur.date().isoformat(),cur.hour if granularity=="hour" else None)
                    key=(p["date"],p["hour"] if p["hour"] is not None else -1)
                    out[key].add(sha)
                    cur+=step
    return {k:len(v) for k,v in out.items()}
