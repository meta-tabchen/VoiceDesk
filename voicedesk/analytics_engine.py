"""Read-only, timestamped recording/speech aggregates. Never reads audio or embeddings."""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from functools import lru_cache
import json
import math
import re
import sqlite3

from voice_workflow import latest_corrections, segment_fingerprint, correction_path
from identity_workflow import IdentitySnapshot, events_from
from sqlite_read_revision import sqlite_revision,UnstableRevision

_SHA = re.compile(r"[0-9a-fA-F]{64}")
_ZERO = 1e-6


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def span(a, b, lo=0., hi=float("inf")):
    a, b = number(a), number(b)
    if a is None or b is None:
        return None
    a, b = max(a, lo), min(b, hi)
    return (a, b) if b > a + _ZERO else None


def merged(intervals):
    result = []
    for a, b in sorted(intervals):
        if result and a <= result[-1][1] + _ZERO:
            result[-1] = (result[-1][0], max(result[-1][1], b))
        else:
            result.append((a, b))
    return result


def seconds(intervals):
    return sum(b - a for a, b in merged(intervals))


def roundsec(value):
    return round(value, 3)


def decode_list(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return result if isinstance(result, list) else None


def read_only(path):
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def table_exists(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def report_zone(value):
    if value == "UTC":
        return timezone.utc, "+00:00"
    m = re.fullmatch(r"([+-])(\d\d):(\d\d)", value)
    if not m or int(m[2]) > 14 or int(m[3]) >= 60 or (int(m[2]) == 14 and int(m[3])):
        raise ValueError("tz must be UTC or a fixed offset such as +08:00")
    delta = timedelta(hours=int(m[2]), minutes=int(m[3]))
    return timezone(delta if m[1] == "+" else -delta), value


def report_range(from_day=None, to_day=None, tz="+08:00"):
    zone, label = report_zone(tz)
    end = date.fromisoformat(to_day) if to_day else datetime.now(zone).date()
    start = date.fromisoformat(from_day) if from_day else end - timedelta(days=29)
    if end < start or (end - start).days > 730:
        raise ValueError("date range must be ordered and no longer than 731 days")
    return start, end, zone, label


def timeline(value, duration=None):
    """File coordinate and original offset-aware wall timestamp for each unique mapped span."""
    intervals = []
    for row in decode_list(value) or []:
        if not isinstance(row, dict):
            continue
        ab = span(row.get("fileStart"), row.get("fileEnd"), hi=duration if duration is not None else float("inf"))
        if ab is None:
            continue
        try:
            stamp = datetime.fromisoformat(row["recordedStart"].replace("Z", "+00:00"))
            if stamp.utcoffset() is None:
                continue
            origin = stamp.timestamp()
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
            continue
        # recordedStart is when original fileStart occurred, not time zero of a concatenated file.
        original_start = number(row.get("fileStart"))
        offset = origin - original_start
        intervals.append((ab[0], ab[1], offset))
    # Canonicalize duplicate/overlapping file offsets once; stable earlier wall mapping wins.
    chosen = []
    for a, b, shift in sorted(set(intervals), key=lambda t: (t[0], t[0]+t[2], -t[1])):
        remain = [(a, b)]
        for x, y, _ in chosen:
            remain = [(u, v) for p, q in remain for u, v in ((p, min(q,x)), (max(p,y), q)) if v > u + _ZERO]
        chosen += [(p,q,shift) for p,q in remain]
    return sorted(chosen)


def normsha(value):
    return value.lower() if isinstance(value, str) and _SHA.fullmatch(value) else None


def read_archive_rows(path):
    if not path or not Path(path).is_file():return ()
    with closing(read_only(path)) as con:
        if not table_exists(con,"assets"):return ()
        return tuple(tuple(r) for r in con.execute("""SELECT id,json_extract(body,'$.contentRevision'),
            json_extract(body,'$.sha256'),json_extract(body,'$.duration'),json_extract(body,'$.timeline')
            FROM assets WHERE json_valid(body) ORDER BY id"""))


@lru_cache(maxsize=1)
def archive_catalogue_rows(path,stamp):
    return read_archive_rows(path)


def history_catalogue_rows(history_db):
    if not history_db or not Path(history_db).is_file():return (),()
    with closing(read_only(history_db)) as con:
        con.execute("BEGIN")
        rows=tuple(tuple(r) for r in con.execute("SELECT asset,revision,sha,duration,state,timeline FROM sources ORDER BY asset,revision")) if table_exists(con,"sources") else ()
        failures=tuple(tuple(r) for r in con.execute("SELECT DISTINCT asset,revision FROM failures ORDER BY asset,revision")) if table_exists(con,"failures") else ()
        return rows,failures


def collect_sources(history_db, archive_db):
    # A narrow source-metadata snapshot (not chunks/WAL mtime) means an unrelated
    # ASR commit does not invalidate all five years of catalogue quality statistics.
    # Cache only immutable inputs; same-file descriptor edits invalidate archive rows.
    p=str(Path(archive_db).resolve()) if archive_db else None
    history_rows,failures=history_catalogue_rows(history_db)
    try:stamp=sqlite_revision(p)
    except (UnstableRevision,OSError):
        # No trustworthy commit generation: fresh exact catalogue, never reuse
        # an earlier descriptor projection just because file size is unchanged.
        sources,quality=_collect_sources(read_archive_rows(p),history_rows,failures)
    else:sources,quality=_collect_sources_cached(p,stamp,history_rows,failures)
    return sources,dict(quality)


@lru_cache(maxsize=1)
def _collect_sources_cached(archive_path,stamp,history_rows,failures):
    return _collect_sources(archive_catalogue_rows(archive_path,stamp),history_rows,failures)


def _collect_sources(archive_rows,history_rows,failures):
    rows={}
    for id,revision,sha,duration,tl in archive_rows:
        rows[(id,str(revision or ""))]=dict(id=id,revision=revision,sha=sha,duration=duration,timeline=tl,state="pending")
    for id,revision,sha,duration,state,tl in history_rows:
        key=(id,str(revision or ""));old=rows.get(key,{})
        same=not normsha(old.get("sha")) or normsha(old.get("sha"))==normsha(sha)
        rows[key]=dict(id=id,revision=revision,sha=sha,state=state,
                       duration=duration if duration is not None else (old.get("duration") if same else None),
                       timeline=tl if decode_list(tl) else (old.get("timeline") if same else tl))
    for id,revision in failures:
        key=(id,str(revision or ""))
        if key in rows and rows[key]["state"]!="complete":rows[key]["state"]="failed"
    states = {"complete":3, "processing":2, "failed":1, "pending":0}
    groups = defaultdict(list)
    unverified = 0
    for row in rows.values():
        sha = normsha(row.get("sha"))
        if not sha:
            unverified += 1
            continue
        groups[sha].append(row)
    quality = {"duplicate_sources":sum(len(v)-1 for v in groups.values()),"conflicting_timeline_hashes":0,
               "undated_hashes":0,"unmapped_audio_seconds":0.,"unverified_assets":unverified,
               "unknown_duration_hashes":0,"catalogue_audio_seconds":0.,"catalogue_mapped_audio_seconds":0.,"scope":"all_local_catalogue_metadata"}
    sources = {}
    for sha, group in groups.items():
        durations = [n for row in group if (n := number(row.get("duration"))) is not None and n > 0]
        duration = max(durations) if durations else None
        alternatives = [timeline(r.get("timeline"), duration) for r in group]
        valid = {tuple(t) for t in alternatives if t}
        if len(valid) > 1:
            quality["conflicting_timeline_hashes"] += 1
        # Greatest mapped file coverage, then earliest real time; no repeated count of one hash.
        best = min(valid, key=lambda t:(-seconds((a,b) for a,b,_ in t),min(a+s for a,b,s in t),t)) if valid else ()
        if not best:
            quality["undated_hashes"] += 1
        if duration is None:
            quality["unknown_duration_hashes"] += 1
        else:
            quality["catalogue_audio_seconds"] += duration
            quality["unmapped_audio_seconds"] += max(0.,duration-seconds((a,b) for a,b,_ in best))
        quality["catalogue_mapped_audio_seconds"] += seconds((a,b) for a,b,_ in best)
        state = max((r.get("state","pending") for r in group),key=lambda s:states.get(s,0))
        sources[sha] = {"duration":duration,"timeline":best,"state":state}
    for field in ("unmapped_audio_seconds","catalogue_audio_seconds","catalogue_mapped_audio_seconds"):
        quality[field]=roundsec(quality[field])
    quality["unique_verified_hashes"] = len(sources)
    return sources, quality


def preferred_model(db):
    if db:
        path=Path(db).with_name("history-plan.json")
        if path.is_file():
            with path.open(encoding="utf-8-sig") as f:
                return json.load(f).get("model")
    return None


def batches(values, size=250):
    values=list(values)
    for i in range(0,len(values),size):
        yield values[i:i+size]


def history_evidence(db, shas, preferred=None):
    """Read minimal timed evidence. Segment text is read only to validate an existing explicit correction."""
    chunks = defaultdict(list)
    speakers = {}
    if not db or not Path(db).is_file() or not shas:
        return chunks, speakers
    with closing(read_only(db)) as con:
        if not table_exists(con,"chunks"):
            return chunks, speakers
        decisions = latest_corrections(db)
        # SQLite JSONB keeps each selected chunk document parsed once inside SQLite;
        # neither transcript strings nor vectors cross into Python (except an explicit
        # correction's exact segment fingerprint). JSON text works on older SQLite.
        decoder="jsonb" if sqlite3.sqlite_version_info >= (3,45,0) else "json"
        has_tracks = table_exists(con,"track_chunks")
        for batch in batches(shas):
            marks=",".join("?" for _ in batch)
            evidence=con.execute(f"""WITH decoded AS MATERIALIZED (
                 SELECT sha,model,idx,start,duration,{decoder}(result) doc
                 FROM chunks WHERE sha IN ({marks}) AND json_valid(result)
               )
               SELECT sha,model,idx,start,duration,
                 json_extract(doc,'$.no_speech_detected') no_speech,
                 json_extract(doc,'$.asr_review_required') review,
                 json_extract(doc,'$.tail_speech_review_seconds') tail,
                 NULL segment_idx,NULL segment_start,NULL segment_end,NULL global_id
                 FROM decoded
               UNION ALL
               SELECT ch.sha,ch.model,ch.idx,NULL,NULL,NULL,NULL,NULL,
                 CAST(s.key AS INTEGER),json_extract(s.value,'$.start'),
                 json_extract(s.value,'$.end'),json_extract(s.value,'$.global_id')
                 FROM decoded ch,json_each(ch.doc,'$.segments') s
                 WHERE json_type(ch.doc,'$.segments')='array' AND s.type='object'""",batch)
            by_model=defaultdict(lambda:defaultdict(list));segrows=[]
            for row in evidence:
                if row["segment_idx"] is not None:segrows.append(row);continue
                d=number(row["duration"]);a=number(row["start"])
                if a is None or a<0 or d is None or d<=0:continue
                by_model[row["sha"]][row["model"]].append(dict(row,span=(a,a+d),segments=[],tracks=None))
            selected={}
            for sha,models in by_model.items():
                model=preferred if preferred in models else min(models,key=lambda m:(-seconds(r["span"] for r in models[m]),m))
                for r in models[model]:
                    chunks[sha].append(r);selected[(sha,model,r["idx"])]=r
            for s in segrows:
                key=(s["sha"],s["model"],s["idx"]);row=selected.get(key)
                if row is None:continue
                ab=span(s["segment_start"],s["segment_end"],*row["span"])
                if not ab:continue
                uid=s["global_id"]
                event=decisions.get((*key,s["segment_idx"]))
                if event and event["operation"]!="reset":
                    original=con.execute("SELECT json_extract(result, ?) FROM chunks WHERE sha=? AND model=? AND idx=?",
                        (f'$.segments[{s["segment_idx"]}]',*key)).fetchone()[0]
                    if original and segment_fingerprint(json.loads(original))==event["fingerprint"]:
                        uid=event["speaker_id"] if event["operation"]=="assign" else None
                row["segments"].append((ab,uid))
            if has_tracks:
                for tr in con.execute(f"SELECT sha,idx,tracks FROM track_chunks WHERE sha IN ({marks})",batch):
                    models=by_model.get(tr["sha"],{})
                    # track_chunks has no model key; only safely align a single-model source.
                    if len(models)!=1:
                        continue
                    model=next(iter(models))
                    row=selected.get((tr["sha"],model,tr["idx"]))
                    if not row:
                        continue
                    # Joint ASR overwrites turns for MOSS/VibeVoice; not independent VAD.
                    tracklist=decode_list(tr["tracks"])
                    if tracklist is not None:
                        a,b=row["span"]
                        row["tracks"]=[ab for t in tracklist if isinstance(t,dict)
                            and (local:=span(t.get("start"),t.get("end"),0,b-a))
                            and (ab:=(a+local[0],a+local[1]))]
        # Scope profile reads to observed speaker IDs plus explicit identity-event
        # endpoints. The speakers table also stores large vectors; a global table
        # scan is expensive even when selecting only names.
        ids={uid for rows in chunks.values() for row in rows for _,uid in row["segments"] if uid is not None}
        events=[];path=correction_path(db)
        if ids and path.is_file():
            with closing(read_only(path)) as review:
                events=events_from(review)
            ids.update(e[k] for e in events for k in ("source_id","target_id") if e.get(k))
        raw=[]
        if ids and table_exists(con,"speakers"):
            for batch in batches(ids):
                marks=','.join('?' for _ in batch)
                raw.extend(dict(r) for r in con.execute(f"SELECT id,name FROM speakers WHERE id IN ({marks})",batch))
        identity=IdentitySnapshot(raw,events)
        speakers={uid:identity.names.get(uid) for uid in identity.groups}
        for rows in chunks.values():
            for row in rows:
                row["segments"]=[(ab,identity.canonical(uid) if uid in identity.rows else None) for ab,uid in row["segments"]]
    return chunks,speakers


class Aggregate:
    def __init__(self):
        self.audio=defaultdict(list); self.asr=defaultdict(list)
        self.wall=[]; self.detection=[]; self.speech=[]; self.confirmed=[]; self.anonymous=[]
        self.review=[]; self.states={}; self.people=defaultdict(list); self.person_shas=defaultdict(set); self.person_states={}

    def add_audio(self, sha, file_span, wall_span, state):
        self.audio[sha].append(file_span); self.wall.append(wall_span); self.states[sha]=state

    def add_metric(self, sha, kind, file_span, wall_span, uid=None):
        if kind=="asr": self.asr[sha].append(file_span)
        else: getattr(self,kind).append(wall_span)
        if uid is not None:
            self.people[uid].append(wall_span);self.person_shas[uid].add(sha);self.person_states[uid]=kind

    def absorb(self, other):
        for dst,src in ((self.audio,other.audio),(self.asr,other.asr),(self.people,other.people)):
            for k,v in src.items():dst[k].extend(v)
        for name in ("wall","detection","speech","confirmed","anonymous","review"):
            getattr(self,name).extend(getattr(other,name))
        self.states.update(other.states); self.person_states.update(other.person_states)
        for k,v in other.person_shas.items():self.person_shas[k].update(v)

    def coalesce(self):
        # Each day's exact interval unions can be reused by week/month/total;
        # still union again across days and aliases, never sum person seconds.
        for groups in (self.audio,self.asr,self.people):
            for key,intervals in groups.items():groups[key]=merged(intervals)
        for name in ("wall","detection","speech","confirmed","anonymous","review"):
            setattr(self,name,merged(getattr(self,name)))

    def result(self, *, coalesced=False):
        if not coalesced:self.coalesce()
        def duration(intervals):return sum(b-a for a,b in intervals)
        audio=sum(duration(v) for v in self.audio.values())
        asr=sum(duration(v) for v in self.asr.values())
        det=duration(self.detection)
        attr_known=asr>_ZERO and bool(self.detection)
        speech=duration(self.speech);attributed=seconds(self.confirmed+self.anonymous)
        events=sorted((t,delta) for intervals in self.people.values() for a,b in intervals for t,delta in ((a,1),(b,-1)))
        active=0; last=None; overlap=0.
        for t,delta in events:
            if last is not None and active>=2:overlap+=t-last
            active+=delta;last=t
        # Each person/category uses a wall-time union. Multiple categories can overlap.
        return {"recording_count":len(self.states),"audio_seconds":roundsec(audio),
                "recorded_seconds":roundsec(duration(self.wall)),
                "asr_processed_seconds":roundsec(asr),
                "asr_ratio":round(asr/audio,6) if audio>_ZERO else None,
                "detected_speech_seconds":roundsec(speech) if det>_ZERO else None,
                "speech_detection_coverage_seconds":roundsec(det),
                "confirmed_speech_seconds":roundsec(duration(self.confirmed)) if attr_known else None,
                "anonymous_speech_seconds":roundsec(duration(self.anonymous)) if attr_known else None,
                "unattributed_speech_seconds":roundsec(max(0.,speech-attributed)) if attr_known else None,
                "attributed_speech_seconds":roundsec(attributed) if attr_known else None,
                "speaker_overlap_seconds":roundsec(overlap) if attr_known else None,
                "speaker_attribution_ratio":round(attributed/speech,6) if attr_known and speech>_ZERO else None,
                "confirmed_speaker_count":sum(v=="confirmed" for v in self.person_states.values()),
                "anonymous_speaker_count":sum(v=="anonymous" for v in self.person_states.values()),
                "review_seconds":roundsec(duration(self.review)),
                "failed_recordings":sum(v=="failed" for v in self.states.values()),
                "complete_recordings":sum(v=="complete" for v in self.states.values()),
                "pending_recordings":sum(v not in ("failed","complete") for v in self.states.values())}


def mapped_parts(file_interval, mapping, start, end, zone):
    lo,hi=file_interval
    for a,b,shift in mapping:
        x,y=max(a,lo,start-shift),min(b,hi,end-shift)
        if y<=x+_ZERO:
            continue
        while x<y-_ZERO:
            day=datetime.fromtimestamp(x+shift,zone).date()
            midnight=datetime.combine(day+timedelta(days=1),time.min,zone).timestamp()
            stop=min(y,midnight-shift)
            if stop<=x+_ZERO:
                break
            yield day,(x,stop),(x+shift,stop+shift),shift
            x=stop


def summary(history_db, archive_db=None, from_day=None, to_day=None, tz="+08:00", preferred=None):
    start_day,end_day,zone,label=report_range(from_day,to_day,tz)
    lo=datetime.combine(start_day,time.min,zone).timestamp()
    hi=datetime.combine(end_day+timedelta(days=1),time.min,zone).timestamp()
    src,quality=collect_sources(history_db,archive_db)
    days={start_day+timedelta(days=i):Aggregate() for i in range((end_day-start_day).days+1)}
    included={}
    for sha,s in src.items():
        mapping=s["timeline"]
        if not mapping:continue
        parts=[]
        for day,f,w,shift in mapped_parts((0,float("inf")),mapping,lo,hi,zone):
            days[day].add_audio(sha,f,w,s["state"]);parts.append((day,f,shift))
        if parts:included[sha]=dict(s,parts=parts)
    chunks,people=history_evidence(history_db,included,preferred if preferred is not None else preferred_model(history_db))
    # A previous model may have been fully committed while the preferred run is partial.
    # Source state alone must not mark a selected-model partial run as complete.
    for sha,s in included.items():
        full=s["duration"]
        covered=seconds(r["span"] for r in chunks.get(sha,[]))
        if s["state"]=="complete" and (full is None or covered<full-.01):
            for day,_,_ in s["parts"]:days[day].states[sha]="pending"
    for sha, rows in chunks.items():
        parts=included[sha]["parts"]
        def add(kind,ab,uid=None):
            for day,(a,b),shift in parts:
                x,y=max(a,ab[0]),min(b,ab[1])
                if y>x+_ZERO:days[day].add_metric(sha,kind,(x,y),(x+shift,y+shift),uid)
        for row in rows:
            add("asr",row["span"])
            tracks=row["tracks"]
            # Timed evidence, not proof of perfect VAD recall. Uncertain empty detections remain review.
            valid_segments=row["segments"]
            explicit_silence=bool(row["no_speech"]) and not bool(row["review"])
            independent_tracks=tracks is not None and not any(x in row["model"].lower() for x in ("moss","vibevoice"))
            if valid_segments or tracks or explicit_silence or (independent_tracks and not row["review"]):
                add("detection",row["span"])
            if row["review"] or (number(row["tail"]) or 0)>0 or (not valid_segments and not tracks and not explicit_silence):
                add("review",row["span"])
            for ab,uid in valid_segments:
                add("speech",ab)
                if uid is not None:
                    add("confirmed" if people.get(uid) is not None else "anonymous",ab,uid)
            # Any track-only activity is included in speech, but not attributed to a person.
            for ab in tracks or []:add("speech",ab)
    total=Aggregate(); weeks=defaultdict(Aggregate); months=defaultdict(Aggregate)
    daily=[]
    for day,agg in days.items():
        agg.coalesce()
        total.absorb(agg)
        weeks[day-timedelta(days=day.weekday())].absorb(agg)
        months[day.replace(day=1)].absorb(agg)
        daily.append({"date":day.isoformat(),**agg.result(coalesced=True)})
    def period_rows(periods, ending):
        return [{"from":max(day,start_day).isoformat(),"to":min(ending(day),end_day).isoformat(),**agg.result()}
                for day,agg in periods.items()]
    def month_end(d):
        return (d.replace(day=28)+timedelta(days=4)).replace(day=1)-timedelta(days=1)
    total.coalesce()
    top=[{"id":uid,"name":people[uid],"state":"confirmed" if people[uid] is not None else "anonymous",
          "speech_seconds":roundsec(sum(b-a for a,b in v)),"recording_count":len(total.person_shas[uid])} for uid,v in total.people.items()]
    top.sort(key=lambda x:(-x["speech_seconds"],x["id"]))
    return {"range":{"from":start_day.isoformat(),"to":end_day.isoformat(),"tz":label},
            "totals":total.result(coalesced=True),"daily":daily,
            "weekly":period_rows(weeks,lambda d:d+timedelta(days=6)),
            "monthly":period_rows(months,month_end),"top_speakers":top[:30],"quality":quality,
            "measurement_basis":"timed_speech_evidence",
            "notes":{"speech":"observed union of valid timed speech; joint MOSS tracks are not independent VAD",
                     "review":"wall-clock coverage of chunks needing review, not omitted-speech duration",
                     "quality":"catalogue-wide metadata issues, not restricted to selected dates",
                     "overlap":"speaker evidence overlaps; never sum person seconds to infer elapsed speaking time; unattributed excludes all attributed time",
                     "asr":"committed selected-model audio coverage, including review-marked chunks"}}
