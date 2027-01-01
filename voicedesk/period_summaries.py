"""Versioned, local-only summaries. Source archive remains read-only."""
from collections import OrderedDict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import base64
import json
import sqlite3
import threading

from insights_engine import InsightsError
from parity_routes import indexed_reader, parse_day

GRANULARITIES = ("hour", "day", "week", "month")


def period(granularity, day, hour=None):
    try:
        start = parse_day(day)
        if granularity not in GRANULARITIES:
            raise ValueError()
        if granularity == "hour":
            if type(hour) is not int or not 0 <= hour <= 23:
                raise ValueError()
        elif hour is not None:
            raise ValueError()
        if granularity == "week":
            start -= timedelta(days=start.weekday())
        if granularity == "month":
            start = start.replace(day=1)
            end = date(start.year + (start.month == 12), (start.month % 12) + 1, 1)
        else:
            end = start + timedelta(days=7 if granularity == "week" else 1)
    except (TypeError, ValueError, OverflowError):
        raise InsightsError("Invalid period: use YYYY-MM-DD and an hour 0–23 only for hourly summaries") from None
    return dict(granularity=granularity, date=start.isoformat(), end_date=end.isoformat(), hour=hour)


def where(p):
    if p["granularity"] in ("hour","day"):
        sql = "m.day=? AND m.kind='transcript'"
        args = [p["date"]]
    else:
        sql = "m.day>=? AND m.day<? AND m.kind='transcript'"
        args = [p["date"], p["end_date"]]
    if p["hour"] is not None:
        sql += " AND m.hour=?"
        args.append(p["hour"])
    return sql, args


def pack(value):
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def unpack(value):
    try:
        if len(value) > 4096:
            raise ValueError()
        return json.loads(base64.urlsafe_b64decode(value))
    except (ValueError, TypeError, UnicodeError):
        raise InsightsError("Invalid evidence cursor") from None


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class PeriodSummaries:
    def __init__(self, archive, store, history_db=None):
        self.archive = Path(archive)
        self.history_db = Path(history_db) if history_db else None
        self.canonical_cache = OrderedDict()
        self.db_path = Path(store) / "period_summaries.sqlite"
        self.cache = OrderedDict()
        self.cache_lock = threading.Lock()

    def db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS summaries(
            id TEXT PRIMARY KEY, granularity TEXT NOT NULL, date TEXT NOT NULL, hour INTEGER NOT NULL,
            created_at TEXT NOT NULL, worker TEXT NOT NULL, basis TEXT NOT NULL,
            text TEXT NOT NULL, citations TEXT NOT NULL, reviewed_records INTEGER NOT NULL,
            eligible_records INTEGER NOT NULL, analysis_method TEXT NOT NULL,
            source_summary_ids TEXT NOT NULL DEFAULT '[]');
        CREATE INDEX IF NOT EXISTS summaries_period ON summaries(granularity,date,hour,created_at DESC,id);
        """)
        columns={row[1] for row in con.execute("PRAGMA table_info(summaries)")}
        for name,definition in (("coverage","TEXT NOT NULL DEFAULT '{}'"),
                                ("prompt_version","TEXT NOT NULL DEFAULT 'manual-v1'"),
                                ("highlights","TEXT NOT NULL DEFAULT '[]'")):
            if name not in columns:
                try:
                    con.execute(f"ALTER TABLE summaries ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e): raise
        return con

    def canonical(self, con, p):
        from canonical_summary_evidence import rows_for_period, source_generation
        sig=source_generation(self.history_db)
        key=(con.execute("SELECT signature FROM generation").fetchone()[0],sig,p["granularity"],p["date"],p["hour"])
        with self.cache_lock:
            hit=self.canonical_cache.get(key)
            if hit is not None:
                self.canonical_cache.move_to_end(key)
                return hit
        sql,args=where(p)
        data=rows_for_period(con,self.history_db,p,sql,args)
        if source_generation(self.history_db)!=sig:
            # The history writer may commit unrelated data; a scoped rebuild is safe.
            data=rows_for_period(con,self.history_db,p,sql,args)
            # Do not cache against a stale global generation. The scoped basis
            # remains the actual selected records and is checked per continuation.
            return data
        with self.cache_lock:
            self.canonical_cache[key]=data
            if len(self.canonical_cache)>4:
                self.canonical_cache.popitem(last=False)
        return data

    def fingerprint(self, con, p):
        if self.history_db is not None:
            basis,rows,_=self.canonical(con,p)
            return basis,len(rows)
        generation = con.execute("SELECT signature FROM generation").fetchone()[0]
        key = (generation, p["granularity"], p["date"], p["hour"])
        with self.cache_lock:
            cached = self.cache.get(key)
            if cached is not None:
                self.cache.move_to_end(key)
                return cached
        sql, args = where(p)
        fingerprints = con.execute("SELECT 1 FROM source.sqlite_master WHERE name='record_fingerprints'").fetchone()
        # Legacy fixtures/archives fall back to the record body. Production uses small
        # body hashes (audio descriptor writes do not alter the transcript hash).
        fp_join = " LEFT JOIN source.record_fingerprints f ON f.id=m.id" if fingerprints else ""
        fp_field = "f.body_sha256,CASE WHEN f.body_sha256 IS NULL THEN r.body END" if fingerprints else "NULL,r.body"
        h = sha256(b"voicedesk-period-transcripts-v1")
        eligible = 0
        for row in con.execute(f"""SELECT m.id,m.start,{fp_field}
                  FROM meta_records m JOIN source.records r ON r.id=m.id {fp_join}
                  WHERE {sql} ORDER BY m.day,m.start,m.id""", args):
            body_hash = row[2] or digest(row[3])
            h.update(json.dumps([row[0], row[1], body_hash], separators=(",", ":"), ensure_ascii=False).encode())
            h.update(b"\n")
            eligible += 1
        result = (h.hexdigest(), eligible)
        with self.cache_lock:
            self.cache[key] = result
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
        return result

    def evidence(self, granularity, day, hour=None, limit=50, max_chars=24000, cursor=None):
        p = period(granularity, day, hour)
        if not 1 <= limit <= 100 or not 1000 <= max_chars <= 50000:
            raise InsightsError("limit 1–100; max_chars 1000–50000")
        if self.history_db is not None:
            return self.canonical_evidence(p,limit,max_chars,cursor)
        with indexed_reader(self.archive, attach_source=True) as con:
            basis, count = self.fingerprint(con, p)
            sql, args = where(p)
            pos, offset = None, 0
            if cursor:
                c = unpack(cursor)
                if not isinstance(c, list) or len(c) != 4 or c[:2] != [p, basis]:
                    raise InsightsError("Source period changed or mismatched cursor. Restart evidence collection.", 409)
                pos, offset = c[2:]
                if (not isinstance(pos, list) or len(pos) != 3 or not all(isinstance(v,str) for v in pos)
                        or type(offset) is not int or offset < 0):
                    raise InsightsError("Invalid evidence cursor")
                sql += " AND (m.day,m.start,m.id) " + (">=" if offset else ">") + " (?,?,?)"
                args.extend(pos)
            # Return only scoped transcript text, not private auxiliary location/health metadata.
            rows = con.execute(f"""SELECT m.day,m.start,m.id,json_extract(r.body,'$.text') FROM meta_records m
                 JOIN source.records r ON r.id=m.id WHERE {sql}
                 ORDER BY m.day,m.start,m.id LIMIT ?""", (*args, limit+1)).fetchall()
            evidence = []
            remaining = max_chars
            last_pos, last_offset = pos, offset
            more = False
            for row in rows:
                if len(evidence) == limit or remaining == 0:
                    more = True
                    break
                key = list(row[:3])
                raw = row[3] or ""
                begin = offset if key == pos else 0
                if begin > len(raw):
                    raise InsightsError("Invalid text offset")
                chunk = raw[begin:begin+remaining]
                stop = begin + len(chunk)
                evidence.append(dict(id=row[2], start=row[1], text=chunk, char_start=begin,
                                     char_end=stop, total_chars=len(raw), complete=stop==len(raw)))
                remaining -= len(chunk)
                last_pos, last_offset = key, (stop if stop < len(raw) else 0)
                if last_offset:
                    more = True
                    break
            next_cursor = pack([p,basis,last_pos,last_offset]) if more else None
        return dict(period=p, basis=basis, eligible_records=count, records=evidence,
                    next_cursor=next_cursor, has_more=more, input_chars=max_chars-remaining)

    def canonical_evidence(self,p,limit,max_chars,cursor):
        with indexed_reader(self.archive,attach_source=True) as con:
            basis,rows,coverage=self.canonical(con,p)
        idx,offset=0,0
        if cursor:
            c=unpack(cursor)
            if not isinstance(c,list) or len(c)!=4 or c[:2]!=[p,basis]:
                raise InsightsError("Source period changed or mismatched cursor. Restart evidence collection.",409)
            idx,offset=c[2:]
            if type(idx) is not int or type(offset) is not int or not 0<=idx<len(rows) or offset<0:
                raise InsightsError("Invalid evidence cursor")
        remaining=max_chars
        evidence=[]
        while idx<len(rows) and len(evidence)<limit and remaining:
            row=rows[idx]
            raw=row["text"]
            if offset>len(raw):
                raise InsightsError("Invalid text offset")
            chunk=raw[offset:offset+remaining]
            stop=offset+len(chunk)
            evidence.append(dict(row,text=chunk,char_start=offset,char_end=stop,total_chars=len(raw),complete=stop==len(raw)))
            remaining-=len(chunk)
            if stop<len(raw):
                offset=stop
                break
            idx+=1
            offset=0
        more=idx<len(rows)
        return dict(period=p,basis=basis,eligible_records=len(rows),records=evidence,coverage=coverage,
                    next_cursor=pack([p,basis,idx,offset]) if more else None,has_more=more,input_chars=max_chars-remaining)

    def periods(self, from_date, to_date, granularity="day", limit=100, cursor=None):
        try:
            first, end = parse_day(from_date), parse_day(to_date)
            if granularity not in GRANULARITIES or not 1 <= limit <= 200 or not 0 < (end-first).days <= 366:
                raise ValueError()
        except (TypeError, ValueError):
            raise InsightsError("Date interval is exclusive at end; 1–366 days, limit 1–200") from None
        # Bounded aggregate over metadata only. Include zero-hour-less dates in day,
        # week and month buckets; hour uses only known source timestamps.
        groups = {}
        with indexed_reader(self.archive) as con:
            for day, hour, n in con.execute(
                    "SELECT day,hour,n FROM meta_hour_counts WHERE day>=? AND day<? AND kind='transcript'",
                    (from_date,to_date)):
                if granularity == "hour" and hour is None:
                    continue
                p = period(granularity, day, hour if granularity == "hour" else None)
                key = (p["date"], p["hour"] if p["hour"] is not None else -1)
                groups.setdefault(key, dict(period=p, eligible_records=0))["eligible_records"] += n
        if self.history_db is not None:
            from canonical_summary_evidence import candidate_periods
            for key,n in candidate_periods(self.history_db,from_date,to_date,granularity,period).items():
                group=groups.setdefault(key,dict(period=period(granularity,key[0],key[1] if key[1]!=-1 else None),
                                                 eligible_records=0))
                group["phone_record_count"]=group["eligible_records"]
                group["local_audio_candidates"]=n
                group["eligible_records"]=None
        keys = sorted(groups)
        if cursor:
            c = unpack(cursor)
            if not isinstance(c,list) or len(c)!=4 or c[:3]!=[granularity,from_date,to_date] or not isinstance(c[3],list) or len(c[3])!=2:
                raise InsightsError("Invalid periods cursor")
            keys = [k for k in keys if k > tuple(c[3])]
        selected = keys[:limit]
        # Boundary buckets may intersect a user-provided range; explicitly report partial count.
        return dict(periods=[groups[k] for k in selected], count_scope="phone metadata count over requested range; local_audio_candidates are metadata only, fetch evidence for exact canonical count",
                    next_cursor=pack([granularity,from_date,to_date,list(selected[-1])]) if len(keys)>limit else None)

    def save(self, granularity, day, hour, basis, text, source_ids, worker, reviewed_records,
             analysis_method="direct", confirmed=False, source_summary_ids=None, allow_provisional=False,
             prompt_version="manual-v1", highlights=None):
        p = period(granularity, day, hour)
        source_summary_ids = source_summary_ids or []
        highlights = highlights or []
        if not isinstance(prompt_version,str) or not prompt_version.strip() or len(prompt_version)>120:
            raise InsightsError("Invalid prompt version")
        if not isinstance(highlights,list) or len(highlights)>100:
            raise InsightsError("Invalid highlights")
        if not confirmed:
            raise InsightsError("Explicit approval to save derived summary is required", 403)
        if (not isinstance(text,str) or not text.strip() or len(text)>50000 or not isinstance(worker,str)
                or not worker.strip() or len(worker)>300 or not isinstance(source_ids,list)
                or not 1<=len(source_ids)<=500 or any(not isinstance(i,str) or len(i)>300 for i in source_ids)
                or len(set(source_ids)) != len(source_ids)
                or analysis_method not in ("direct", "sampled", "hierarchical")
                or not isinstance(source_summary_ids,list) or len(source_summary_ids)>200
                or any(not isinstance(i,str) or len(i)!=64 for i in source_summary_ids)
                or len(set(source_summary_ids))!=len(source_summary_ids)
                or (analysis_method=="hierarchical") != bool(source_summary_ids)):
            raise InsightsError("Invalid summary fields")
        coverage={}
        with indexed_reader(self.archive, attach_source=True) as con:
            if self.history_db is not None:
                current,rows,coverage=self.canonical(con,p)
                count=len(rows)
                if coverage["provisional"] and not allow_provisional:
                    raise InsightsError("Local audio is still processing; wait or explicitly allow a provisional summary",409)
            else:
                current,count=self.fingerprint(con,p)
            if current != basis:
                raise InsightsError("Source period changed; fetch new evidence before saving",409)
            if type(reviewed_records) is not int or not len(source_ids)<=reviewed_records<=count:
                raise InsightsError("Invalid reviewed count; must be between cited and eligible records")
            if self.history_db is not None:
                ids=set(source_ids)
                citations=[{k:v for k,v in r.items() if k not in ("text","person_context")} for r in rows if r["id"] in ids]
            else:
                sql,args = where(p)
                marks = ",".join("?" for _ in source_ids)
                citations = [dict(id=r[0],start=r[1]) for r in con.execute(
                    f"SELECT m.id,m.start FROM meta_records m WHERE {sql} AND m.id IN ({marks}) ORDER BY m.day,m.start,m.id",
                    (*args,*source_ids))]
            if len(citations)!=len(source_ids):
                raise InsightsError("Evidence citation must be an original transcript in the period")
            if source_summary_ids:
                if not self.db_path.exists():
                    raise InsightsError("Unknown child summary version")
                with closing(self.db()) as derived:
                    marks = ",".join("?" for _ in source_summary_ids)
                    children = derived.execute(f"SELECT * FROM summaries WHERE id IN ({marks})",source_summary_ids).fetchall()
                if len(children)!=len(source_summary_ids):
                    raise InsightsError("Unknown child summary version")
                for child in children:
                    cp = period(child["granularity"],child["date"],None if child["hour"]==-1 else child["hour"])
                    if (GRANULARITIES.index(cp["granularity"])>=GRANULARITIES.index(granularity)
                            or cp["date"]<p["date"] or cp["end_date"]>p["end_date"]):
                        raise InsightsError("Child summary must have a smaller contained period")
                    if child["basis"]!=self.fingerprint(con,cp)[0]:
                        raise InsightsError("Child summary is stale; regenerate before roll-up",409)
        citation_index={r["id"]:r for r in citations}
        validated_highlights=[]
        for item in highlights:
            if (not isinstance(item,dict) or not isinstance(item.get("text"),str)
                    or not item["text"].strip() or len(item["text"])>2000
                    or not isinstance(item.get("source_ids"),list) or not 1<=len(item["source_ids"])<=30
                    or any(not isinstance(i,str) or i not in citation_index for i in item["source_ids"])
                    or len(set(item["source_ids"]))!=len(item["source_ids"])):
                raise InsightsError("Every highlight needs text and original citations from this summary")
            validated_highlights.append(dict(text=item["text"],source_ids=item["source_ids"],
                                             citations=[citation_index[i] for i in item["source_ids"]]))
        sid = digest([p,basis,text,citations,worker,reviewed_records,analysis_method,sorted(source_summary_ids),prompt_version,validated_highlights])
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.db()) as con, con:
            con.execute("INSERT OR IGNORE INTO summaries(id,granularity,date,hour,created_at,worker,basis,text,citations,reviewed_records,eligible_records,analysis_method,source_summary_ids,coverage,prompt_version,highlights) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (sid,granularity,p["date"],hour if hour is not None else -1,now,worker,basis,text,
                         json.dumps(citations,ensure_ascii=False),reviewed_records,count,analysis_method,json.dumps(sorted(source_summary_ids)),json.dumps(coverage,ensure_ascii=False),prompt_version,json.dumps(validated_highlights,ensure_ascii=False)))
            row = con.execute("SELECT * FROM summaries WHERE id=?",(sid,)).fetchone()
        return self.public(row,current)

    @staticmethod
    def public(row, current, live_coverage=None):
        r = dict(row)
        r["hour"] = None if r["hour"] == -1 else r["hour"]
        r["citations"] = json.loads(r["citations"])
        r["source_summary_ids"] = json.loads(r["source_summary_ids"])
        r["coverage"] = json.loads(r["coverage"])
        if live_coverage and r["basis"]==current:
            r["coverage"]=dict(live_coverage)
        r["highlights"] = json.loads(r["highlights"])
        r["freshness"] = "current" if r["basis"]==current else "stale"
        r["origin"] = "worker_generated"
        r["coverage_note"] = "Provisional: local audio not fully processed. " if r["coverage"].get("provisional") else ""
        r["coverage_note"] += "Worker-declared reviewed_records, not independently verified"
        return r

    def _has_version(self, sql, args):
        # Fast metadata-only existence probe. A view never creates a store or
        # migrates an empty legacy file, nor opens the archive/canonical source.
        if not self.db_path.is_file():return False
        with closing(sqlite3.connect(self.db_path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='summaries'").fetchone():return False
            return bool(con.execute(f"SELECT 1 FROM summaries WHERE {sql} LIMIT 1",args).fetchone())

    def preview(self, day):
        date = period("day", day, None)["date"]
        saved = {}
        if self.db_path.exists():
            with closing(sqlite3.connect(self.db_path.resolve().as_uri()+"?mode=ro", uri=True)) as con:
                rows = con.execute("""SELECT hour, text FROM summaries
                    WHERE date=? AND granularity IN ('day','hour')
                    ORDER BY created_at DESC,id DESC""", (date,))
                for hour, text in rows:
                    saved.setdefault(str(hour), text if hour == -1 else text[:500])
        return dict(day=date, daily=saved.pop("-1", ""), hours=saved)

    def get(self, granularity, day, hour=None, limit=10, before=None, quick=False):
        p = period(granularity,day,hour)
        if not 1<=limit<=50:
            raise InsightsError("limit 1–50")
        args = [granularity,p["date"],hour if hour is not None else -1]
        sql = "granularity=? AND date=? AND hour=?"
        if before:
            c = unpack(before)
            if not isinstance(c,list) or len(c)!=2 or not all(isinstance(i,str) for i in c):
                raise InsightsError("Invalid version cursor")
            sql += " AND (created_at,id)<(?,?)"
            args+=c
        if quick and not self._has_version(sql,args):
            # UI-only shortcut. Unknown coverage is not zero evidence, silence,
            # nor a claim that local transcription is complete. Default clients
            # and every request with saved versions still get the exact basis.
            return dict(period=p,basis=None,eligible_records=None,coverage=None,
                        coverage_uncomputed=True,versions=[],next_cursor=None)
        coverage={}
        with indexed_reader(self.archive,attach_source=True) as con:
            if self.history_db is not None:
                current,rows,coverage=self.canonical(con,p)
                count=len(rows)
            else:
                current,count = self.fingerprint(con,p)
        # A read with no summary history must not create a DB file.
        if not self.db_path.exists():
            return dict(period=p,basis=current,eligible_records=count,coverage=coverage,versions=[],next_cursor=None)
        with closing(self.db()) as con:
            rows = con.execute(f"SELECT * FROM summaries WHERE {sql} ORDER BY created_at DESC,id DESC LIMIT ?",
                               (*args,limit+1)).fetchall()
        data = [self.public(row,current,coverage) for row in rows[:limit]]
        return dict(period=p,basis=current,eligible_records=count,coverage=coverage,versions=data,
                    next_cursor=pack([data[-1]["created_at"],data[-1]["id"]]) if len(rows)>limit else None)
