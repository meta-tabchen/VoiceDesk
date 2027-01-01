"""Local, read-only timeline views over the committed Workflow Link projection.

These are Windows desktop endpoints, not the Mac companion upload protocol.
They never contact a phone, modify the archive, or access credential storage.
"""
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
from datetime import date as Date, datetime, timedelta
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query

DEFAULT_ARCHIVE_DB = Path(__file__).resolve().parents[1] / "data" / "auday" / "default" / "library.sqlite"
ARCHIVE_DB = DEFAULT_ARCHIVE_DB
RETAINED_ARCHIVE_DB = DEFAULT_ARCHIVE_DB.with_name("retained-library.sqlite")
META_DB = DEFAULT_ARCHIVE_DB.parents[2] / "parity-metadata-v2.sqlite"
META_VERSION = 2
_META_LOCK = threading.Lock()
KINDS = ("transcript", "highlight", "summary", "reflection", "memory")
Kind = Literal["transcript", "highlight", "summary", "reflection", "memory"]
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
MONTH_PATTERN = re.compile(r"\d{4}-\d{2}\Z")
TIME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}[T ](\d{2}):\d{2}")
TEXT_PREVIEW_LIMIT = 1000
router = APIRouter(prefix="/api/parity")


def parse_day(value):
    if not isinstance(value, str) or not DATE_PATTERN.fullmatch(value):
        raise ValueError("expected YYYY-MM-DD")
    return Date.fromisoformat(value)


def parse_month(value):
    if not isinstance(value, str) or not MONTH_PATTERN.fullmatch(value):
        raise ValueError("expected YYYY-MM")
    start = parse_day(value + "-01")
    end = Date(start.year + (start.month == 12), (start.month % 12) + 1, 1)
    return start, end


def saved_day(value):
    """Source calendar date, never workstation timezone or inferred event date."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return parse_day(value[:10]).isoformat()
    except ValueError:
        return None


def saved_hour(value):
    """Untimed dates and malformed timestamps do not become midnight events."""
    if not isinstance(value, str) or not TIME_PATTERN.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).hour
    except ValueError:
        return None


def physical_signature(path):
    path=Path(path).resolve()
    if not path.is_file():raise HTTPException(503,"尚未保存同步档案")
    db=path.stat();wal=path.with_name(path.name+"-wal")
    try:
        w=wal.stat();wal_sig=(w.st_size,w.st_mtime_ns)
    except FileNotFoundError:wal_sig=None
    return db.st_size,db.st_mtime_ns,wal_sig


def source_signature(path):
    """Record generation follows the vendor's atomic snapshot, not audio descriptor writes."""
    path=Path(path).resolve();sig=physical_signature(path)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        try:
            meta={k:json.loads(v) for k,v in c.execute("SELECT key,value FROM metadata WHERE key IN ('snapshot','recordCount','assetCount')")}
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):raise
            meta={}
        except (ValueError,TypeError):meta={}
    if isinstance(meta.get("snapshot"),str) and re.fullmatch(r"[a-f0-9]{64}",meta["snapshot"]) and all(type(meta.get(k)) is int and meta[k]>=0 for k in ("recordCount","assetCount")):
        return json.dumps([META_VERSION,"snapshot",meta["snapshot"],meta["recordCount"],meta["assetCount"]])
    # Standalone/legacy archives have no authoritative snapshot identity.
    return json.dumps([META_VERSION,"physical",sig])


def is_retained_archive(path):
    return Path(path).name == "retained-library.sqlite"


def cache_file(path):
    path = Path(path).resolve()
    if is_retained_archive(path):return path
    if path == DEFAULT_ARCHIVE_DB.resolve():
        return META_DB
    return path.with_name(path.name + ".parity-meta.sqlite")


def cache_signature(path):
    if not path.is_file():
        return None
    try:
        c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = c.execute("SELECT signature FROM generation").fetchone()
            return row[0] if row else None
        finally:
            c.close()
    except sqlite3.Error:
        return None


def select_archive_db(source=DEFAULT_ARCHIVE_DB):
    """Only pure-read routes switch; vendor sync and history workers retain their own DB."""
    source=Path(source).resolve();retained=source.with_name("retained-library.sqlite")
    if os.environ.get("VOICEDESK_OSS_RETAINED_READS", "1") == "0" or not retained.is_file():return source
    try:
        if cache_signature(retained)==source_signature(retained):
            with closing(sqlite3.connect(retained.as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
                current=c.execute("SELECT source_snapshot FROM retention_generation WHERE id=1").fetchone()
                ready=c.execute("SELECT value FROM metadata WHERE key='retentionReady'").fetchone()
                if current and ready and json.loads(ready[0]) is True:return retained
                if current:
                    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=5)) as original:
                        snapshot=original.execute("SELECT value FROM metadata WHERE key='snapshot'").fetchone()
                        if snapshot and json.loads(snapshot[0])==current[0]:return retained
    except (sqlite3.Error, ValueError, HTTPException, OSError):
        pass
    return source


ARCHIVE_DB=select_archive_db()


def warm_metadata_cache(path=DEFAULT_ARCHIVE_DB):
    """Build an auxiliary index once per source generation; no transcript text copied."""
    path = Path(path).resolve()
    cache = cache_file(path)
    signature = source_signature(path)
    if cache_signature(cache) == signature:
        return cache
    if is_retained_archive(path):
        # Never execute the old destructive cache rebuild against the canonical union.
        raise HTTPException(503,"历史保留索引正在发布，请稍后重试")
    with _META_LOCK:
        signature = source_signature(path)
        if cache_signature(cache) == signature:
            return cache
        c = sqlite3.connect(cache, uri=True, timeout=60)
        try:
            c.create_function("saved_day", 1, saved_day, deterministic=True)
            c.create_function("saved_hour", 1, saved_hour, deterministic=True)
            # Cross-process writers queue on the side DB, not the archive.
            # A waiter rechecks generation after acquiring the writer lock.
            c.execute("BEGIN IMMEDIATE")
            c.execute("CREATE TABLE IF NOT EXISTS generation(signature TEXT NOT NULL, asset_count INTEGER NOT NULL)")
            c.execute("""CREATE TABLE IF NOT EXISTS meta_records(
                         id TEXT PRIMARY KEY,kind TEXT,start TEXT,day TEXT,
                         hour INTEGER,status TEXT,asset_id TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS meta_day_kind ON meta_records(day,kind)")
            c.execute("CREATE INDEX IF NOT EXISTS meta_day_start ON meta_records(day,start DESC,id)")
            c.execute("CREATE INDEX IF NOT EXISTS meta_start ON meta_records(start DESC,id)")
            c.execute("CREATE INDEX IF NOT EXISTS meta_kind_start ON meta_records(kind,start DESC,id)")
            c.execute("CREATE INDEX IF NOT EXISTS meta_day_hour_kind_start ON meta_records(day,hour,kind,start DESC,id)")
            c.execute("CREATE TABLE IF NOT EXISTS meta_hour_counts(day TEXT,hour INTEGER,kind TEXT,n INTEGER NOT NULL)")
            c.execute("CREATE INDEX IF NOT EXISTS meta_count_day ON meta_hour_counts(day,hour,kind)")
            c.execute("CREATE INDEX IF NOT EXISTS meta_count_kind ON meta_hour_counts(kind,day DESC,hour DESC)")
            signature = source_signature(path)
            row = c.execute("SELECT signature FROM generation").fetchone()
            if row and row[0] == signature:
                c.rollback()
                return cache
            # Source is attached after obtaining the side DB lock; it remains read-only.
            c.execute("ATTACH DATABASE ? AS source", (path.as_uri() + "?mode=ro",))
            # Only metadata is copied; bodies, source text and credentials stay in
            # the official file. The transaction publishes an all-or-nothing index.
            c.execute("DELETE FROM generation")
            c.execute("DELETE FROM meta_records")
            c.execute("""
                INSERT INTO meta_records(id,kind,start,day,hour,status,asset_id)
                SELECT id,kind,date,saved_day(date),saved_hour(date),
                       CASE WHEN json_type(body,'$.status')='text' THEN json_extract(body,'$.status')
                            WHEN json_type(body,'$.state')='text' THEN json_extract(body,'$.state') END,
                       CASE WHEN json_type(body,'$.audioAssetID')='text'
                            THEN json_extract(body,'$.audioAssetID') END
                FROM source.records
            """)
            c.execute("DELETE FROM meta_hour_counts")
            c.execute("INSERT INTO meta_hour_counts SELECT day,hour,kind,COUNT(*) FROM meta_records GROUP BY day,hour,kind")
            assets = c.execute("SELECT COUNT(*) FROM source.assets").fetchone()[0]
            if source_signature(path) != signature:
                raise HTTPException(503, "同步档案更新中，请稍后重试")
            c.execute("INSERT INTO generation VALUES (?,?)", (signature, assets))
            c.commit()
        except sqlite3.Error as exc:
            raise HTTPException(503, "无法建立时间轴索引，请稍后重试") from exc
        finally:
            c.close()
    return cache


@contextmanager
def indexed_reader(path, *, attach_source=False):
    path = Path(path).resolve()
    cache = warm_metadata_cache(path)
    signature = source_signature(path)
    if cache_signature(cache) != signature:
        raise HTTPException(503, "同步档案更新中，请稍后重试")
    c = sqlite3.connect(cache.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        c.row_factory = sqlite3.Row
        if attach_source:
            c.execute("ATTACH DATABASE ? AS source", (path.as_uri() + "?mode=ro",))
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        yield c
        if source_signature(path) != signature:
            raise HTTPException(503, "同步档案更新中，请稍后重试")
    except sqlite3.Error as exc:
        raise HTTPException(503, "时间轴索引暂不可读，请稍后重试") from exc
    finally:
        c.close()


def count_fields():
    return {"count": 0, "kinds": {}}


def add_count(target, kind, count):
    target["count"] += count
    label = kind if kind in KINDS else "other"
    target["kinds"][label] = target["kinds"].get(label, 0) + count


def date_kind_counts(c):
    return c.execute("""SELECT day,kind,SUM(n) n FROM meta_hour_counts
                        GROUP BY day,kind ORDER BY day,kind""").fetchall()


def month_calendar(path, month):
    start, end = parse_month(month)
    with indexed_reader(path) as c:
        rows = date_kind_counts(c)
    days, unknown = {}, 0
    for row in rows:
        day = saved_day(row["day"])
        if day is None:
            unknown += row["n"]
        elif start.isoformat() <= day < end.isoformat():
            bucket = days.setdefault(day, {"date": day, **count_fields()})
            add_count(bucket, row["kind"], row["n"])
    return {"month": month, "days": list(days.values()), "undated_count": unknown,
            "freshness": "last_synced_snapshot"}


def day_overview(path, day):
    day = parse_day(day).isoformat()
    with indexed_reader(path) as c:
        rows = c.execute(
            """SELECT hour,kind,n FROM meta_hour_counts
               WHERE day=? ORDER BY hour,kind""",
            (day,)
        ).fetchall()
    summary = {"date": day, **count_fields(), "hours": [], "undated_hour_count": 0,
               "freshness": "last_synced_snapshot"}
    buckets = {}
    for row in rows:
        add_count(summary, row["kind"], row["n"])
        if row["hour"] is None:
            summary["undated_hour_count"] += row["n"]
        else:
            bucket = buckets.setdefault(row["hour"], {"hour": row["hour"], **count_fields()})
            add_count(bucket, row["kind"], row["n"])
    summary["hours"] = list(buckets.values())
    return summary


def filter_records(day=None, hour=None, kind=None, q="", status=None):
    rules, args = [], []
    if day == "undated":
        rules.append("m.day IS NULL")
    elif day is not None:
        rules.append("m.day=?")
        args.append(parse_day(day).isoformat())
    if hour is not None:
        rules.append("m.hour=?")
        args.append(hour)
    if kind:
        rules.append("m.kind=?")
        args.append(kind)
    for token in q.split():
        rules.append("r.text LIKE ? ESCAPE '\\'")
        args.append("%" + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if status:
        rules.append("m.status=?")
        args.append(status)
    return (" WHERE " + " AND ".join(rules) if rules else ""), args


def project_record(body, *, full=False):
    record = json.loads(body)
    keys = ("id", "kind", "title", "text", "start", "timeZone", "status",
            "state", "sourceIDs", "audioAssetID", "audioAssetIDs", "revision", "end")
    result = {key: record[key] for key in keys if key in record}
    if "status" not in result and "state" in result:
        result["status"] = result["state"]
    value = result.get("text")
    if not full and isinstance(value, str) and len(value) > TEXT_PREVIEW_LIMIT:
        result["text"] = value[:TEXT_PREVIEW_LIMIT]
        result["textTruncated"] = True
    return result


def guard_record_audio(c,record, *, historical_revision=False):
    """Do not hand old asset IDs to the vendor play/download path as current IDs."""
    refs=c.execute("SELECT l.asset_id,l.revision,s.revision,s.active FROM record_asset_links l LEFT JOIN asset_state s ON s.id=l.asset_id WHERE l.record_id=?",(record["id"],)).fetchall()
    all_ids=set(record.get("audioAssetIDs") or [])
    if record.get("audioAssetID"):all_ids.add(record["audioAssetID"])
    bound={r[0]:r[1] for r in refs if r[1] is not None and r[1]==r[2]}
    safe={r[0] for r in refs if r[0] in bound and r[3] and not record.get("retained_only") and not historical_revision}
    if all_ids:
        record["source_audio_asset_ids"]=sorted(all_ids)
        if record.get("audioAssetID") not in safe:record.pop("audioAssetID",None)
        if "audioAssetIDs" in record:record["audioAssetIDs"]=[aid for aid in record["audioAssetIDs"] if aid in safe]
    record["bound_audio_revisions"]={} if historical_revision else bound
    if all_ids and (historical_revision or not bound):record["audio_status"]="none"
    return record


def records_page(path, day=None, hour=None, kind=None, q="", status=None, limit=50, offset=0):
    where, args = filter_records(day, hour, kind, q, status)
    keyword = bool(q.split())
    with indexed_reader(path, attach_source=True) as c:
        table = "meta_records m"
        if keyword:
            # Date/kind filters narrow metadata first. An unrestricted keyword
            # search scans the source sequentially instead of 80k random body
            # lookups (confirmed default join plan used the metadata order).
            if any((day is not None, hour is not None, kind, status)):
                table += " CROSS JOIN source.records r ON r.id=m.id"
            else:
                table = "source.records r CROSS JOIN meta_records m ON m.id=r.id"
            # One literal match pass yields both IDs and total without copied text.
            rows = c.execute(
                "SELECT m.id,COUNT(*) OVER() total FROM " + table + where +
                " ORDER BY m.start DESC,m.id LIMIT ? OFFSET ?", [*args, limit, offset]
            ).fetchall()
            total = rows[0]["total"] if rows else (
                c.execute("SELECT COUNT(*) FROM " + table + where, args).fetchone()[0]
                if offset else 0)
        else:
            total = c.execute("SELECT COUNT(*) FROM " + table + where, args).fetchone()[0]
            rows = c.execute("SELECT m.id FROM " + table + where +
                             " ORDER BY m.start DESC,m.id LIMIT ? OFFSET ?",
                             [*args, limit, offset]).fetchall()
        ids = [row["id"] for row in rows]
        bodies = {}
        if ids:
            placeholders = ",".join("?" for _ in ids)
            bodies = {row["id"]: row["body"] for row in c.execute(
                "SELECT id,body FROM source.records WHERE id IN (" + placeholders + ")", ids)}
        if len(bodies) != len(ids):
            raise HTTPException(503, "同步档案更新中，请稍后重试")
        records = [project_record(bodies[id]) for id in ids]
        if is_retained_archive(path) and ids:
            state={row[0]:(row[1],row[2]) for row in c.execute("SELECT id,active,digest FROM record_state WHERE id IN ("+placeholders+")",ids)}
            for r in records:
                active,digest=state[r["id"]];r["retained_only"]=not bool(active);r["record_revision"]=digest
                guard_record_audio(c,r)
    return {"records": records, "total": total, "limit": limit,
            "nextOffset": offset + limit if offset + limit < total else None,
            "freshness": "last_synced_snapshot"}


def span_overlaps_day(span, day):
    """Preserve original spans, including separate intervals with wall-clock gaps."""
    if not isinstance(span, dict):
        return False
    try:
        start = datetime.fromisoformat(span["recordedStart"].replace("Z", "+00:00"))
        if start.tzinfo is None:
            return False
        duration = float(span["fileEnd"]) - float(span["fileStart"])
        if not 0 < duration < (366 * 86400):
            return False
        stop = start + timedelta(seconds=duration)
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=start.tzinfo)
        return start < midnight + timedelta(days=1) and stop > midnight
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return False


def day_audio(path, day):
    day_value = parse_day(day)
    assets = []
    with indexed_reader(path, attach_source=True) as c:
        refs = {
            row[0] for row in c.execute(
                "SELECT DISTINCT asset_id FROM meta_records WHERE day=? AND asset_id IS NOT NULL",
                (day,)
            )
        }
        if is_retained_archive(path):
            refs={r[0] for r in c.execute("""SELECT DISTINCT l.asset_id FROM meta_records m CROSS JOIN record_asset_links l ON l.record_id=m.id CROSS JOIN asset_state a ON a.id=l.asset_id AND a.revision=l.revision WHERE m.day=?""",(day,))}
        # Asset catalogue is separate from the records; metadata is not a download receipt.
        for row in c.execute("SELECT id,body FROM source.assets ORDER BY id"):
            asset = json.loads(row["body"])
            timeline = asset.get("timeline")
            timeline = timeline if isinstance(timeline, list) else []
            spans = [span for span in timeline if span_overlaps_day(span, day_value)]
            direct_start = saved_day(asset.get("start")) == day
            if row["id"] not in refs and not spans and not direct_start:
                continue
            keys = ("id", "duration", "start", "timeZone", "mime", "size",
                    "contentRevision", "preparation")
            output = {key: asset[key] for key in keys if key in asset}
            output["id"] = row["id"]
            output["timeline"] = [
                {key: span[key] for key in ("recordedStart","fileStart","fileEnd") if key in span}
                for span in timeline if isinstance(span, dict)
            ]
            output["daySpans"] = [
                {key: span[key] for key in ("recordedStart","fileStart","fileEnd") if key in span}
                for span in spans
            ]
            output["linkedFromRecords"] = row["id"] in refs
            assets.append(output)
    return {"date": day, "assets": assets, "freshness": "last_synced_snapshot"}


def coverage(path):
    with indexed_reader(path) as c:
        rows = date_kind_counts(c)
        asset_count = c.execute("SELECT asset_count FROM generation").fetchone()[0]
    counts, dates = count_fields(), set()
    for row in rows:
        add_count(counts, row["kind"], row["n"])
        day = saved_day(row["day"])
        if day:
            dates.add(day)
    return {**counts, "earliestDate": min(dates, default=None), "latestDate": max(dates, default=None),
            "assetCount": asset_count, "freshness": "last_synced_snapshot"}


def validated(action, *args, **kwargs):
    try:
        return action(ARCHIVE_DB, *args, **kwargs)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "无效日期、月份或档案数据") from exc


@router.get("/coverage")
def get_coverage():
    return validated(coverage)


@router.get("/calendar")
def get_calendar(month: str):
    return validated(month_calendar, month)


@lru_cache(maxsize=12)
def _day_processing_assets(path,signature,day):
    # Immutable current catalogue + exact record links cached by archive revision.
    return day_audio(Path(path),day)['assets']


def day_audio_processing(path,day,local_assets):
    """Descriptor counts are exact asset ID + content revision. A committed
    source with empty text is complete. Current audio receipt absence is an
    independent axis. Span seconds are wall-clock unions, clipped to each
    span's local calendar date (not a sum of overlapping recordings)."""
    day_value=parse_day(day);assets=_day_processing_assets(str(Path(path).resolve()),physical_signature(path),day)
    history=history_path_for(path);sources={};history_state='not_created'
    if history.is_file():
        try:
            with closing(sqlite3.connect(history.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as c:
                cols={r[1] for r in c.execute('pragma table_info(sources)')};chunk_cols={r[1] for r in c.execute('pragma table_info(chunks)')}
                if not {'asset','revision','sha','state'}<=cols or 'sha' not in chunk_cols:history_state='legacy_or_incomplete_schema'
                else:
                    history_state='ready';ids=sorted({a['id'] for a in assets})
                    for offset in range(0,len(ids),500):
                        q=ids[offset:offset+500];marks=','.join('?' for _ in q)
                        for aid,rev,sha,state,done in c.execute('select asset,revision,sha,state,exists(select 1 from chunks c where c.sha=s.sha) from sources s where asset in ('+marks+')',q):
                            sources.setdefault((aid,str(rev)),[]).append((sha,state,bool(done)))
        except sqlite3.OperationalError:
            # Don't misclassify unreadable progress as pending or complete.
            history_state='unavailable';sources={}
    counts=dict(catalog_assets=len(assets),completed_assets=0,processing_assets=0,pending_assets=0,failed_assets=0,unmapped_assets=0,missing_audio_assets=0,unmapped_missing_audio_assets=0,unmapped_with_audio_assets=0,unlocated_assets=0);catalog=[];complete=[];cached=[]
    for a in assets:
        aid=a['id'];have=aid in local_assets;sha=local_assets.get(aid);rows=sources.get((aid,str(a.get('contentRevision'))),[]) if a.get('contentRevision') is not None else []
        if have:rows=[r for r in rows if r[0]==sha]
        match=rows[0] if len(rows)==1 else None
        if not have:counts['missing_audio_assets']+=1
        if not match or (match[1]=='complete' and not match[2]):
            disposition='unmapped';counts['unmapped_with_audio_assets' if have else 'unmapped_missing_audio_assets']+=1
        elif match[1]=='complete':disposition='completed'
        elif match[1]=='processing':disposition='processing'
        elif match[1]=='failed':disposition='failed'
        else:disposition='pending'
        counts[disposition+'_assets']+=1
        spans=[]
        for span in a.get('daySpans',[]):
            if not span_overlaps_day(span,day_value):continue
            start=datetime.fromisoformat(span['recordedStart'].replace('Z','+00:00'));stop=start+timedelta(seconds=float(span['fileEnd'])-float(span['fileStart']));midnight=datetime.combine(day_value,datetime.min.time(),tzinfo=start.tzinfo);lo=max(start,midnight);hi=min(stop,midnight+timedelta(days=1))
            if hi>lo:spans.append((lo.timestamp(),hi.timestamp()))
        if not spans:counts['unlocated_assets']+=1
        catalog.extend(spans)
        if disposition=='completed':complete.extend(spans)
        if have:cached.extend(spans)
    return {**counts,'catalog_duration_seconds':union_duration(catalog),'completed_duration_seconds':union_duration(complete),'cached_duration_seconds':union_duration(cached),'coverage_basis':'exact_day_spans_clipped_wallclock_union','history_state':history_state}


@router.get("/day")
def get_day(date: str):
    result=validated(day_overview, date)
    local=cached_asset_hashes(date)
    result['audio_hours']=get_audio_hours(ARCHIVE_DB,date,None,local)
    result['audio_processing']=day_audio_processing(ARCHIVE_DB,date,local)
    return result


@router.get("/records")
def get_records(date: str | None = None, hour: int | None = Query(None, ge=0, le=23),
                kind: Kind | None = None, q: str = Query("", max_length=200),
                status: str | None = Query(None, max_length=80),
                offset: int = Query(0, ge=0, le=1000000), limit: int = Query(50, ge=1, le=100)):
    return validated(records_page, day=date, hour=hour, kind=kind, q=q, status=status,
                     offset=offset, limit=limit)


def read_record(path, record_id, digest=None):
    """Direct local read; no vendor CLI, including old-only records and exact revisions."""
    with indexed_reader(path,attach_source=True) as c:
        retained=is_retained_archive(path)
        if digest is not None:
            if not retained or not re.fullmatch(r"[0-9a-f]{64}",digest):raise HTTPException(404,"记录版本不存在")
            row=c.execute("SELECT body FROM record_revisions WHERE id=? AND digest=?",(record_id,digest)).fetchone()
        else:
            row=c.execute("SELECT body FROM source.records WHERE id=?",(record_id,)).fetchone()
        if not row:raise HTTPException(404,"记录不存在")
        record=project_record(row[0],full=True)
        if retained:
            state=c.execute("SELECT active,digest FROM record_state WHERE id=?",(record_id,)).fetchone()
            record["retained_only"]=not bool(state[0]);record["record_revision"]=digest or state[1]
            record["latest_revision"]=state[1]
            # Revision-specific text is exact; don't launch original asset by bare ID.
            guard_record_audio(c,record,historical_revision=record["record_revision"]!=state[1])
        return {"record":record}


@router.get("/read")
def get_record(id:str=Query(...,min_length=1,max_length=512), revision:str|None=Query(None,max_length=64)):
    return read_record(ARCHIVE_DB,id,revision)


@router.get("/day-audio")
def get_day_audio(date: str):
    return validated(day_audio, date)


@lru_cache(maxsize=3)
def _asset_catalogue(archive_db, signature):
    with closing(sqlite3.connect(Path(archive_db).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        return {row[0]:json.loads(row[1]) for row in c.execute("SELECT id,body FROM assets")}


def asset_catalogue(archive_db):
    path=Path(archive_db).resolve()
    return _asset_catalogue(str(path),physical_signature(path))


@lru_cache(maxsize=8192)
def _receipt(path, mtime_ns, size):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# lru_cache allows concurrent misses to run the same build. Keep the full
# archive scan (sync, playback) independent from interactive date lookups.
_AUDIO_SCAN_LOCK = threading.Lock()
_DAY_SCAN_LOCK = threading.Lock()


def _day_receipt_stems(path, signature, day, assets):
    # Include explicit record links, exact spans and estimated spans that cross
    # midnight. Both hour-reader and the day view can reuse this same selection.
    selected = {a["id"] for a in _day_processing_assets(path, signature, day)}
    stems = set()
    for aid, asset in assets.items():
        if aid not in selected and not any(
            start.date().isoformat() <= day <= stop.date().isoformat()
            for start, stop, _ in catalogue_spans(asset, estimate=True)
        ):
            continue
        digest = asset.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            return None  # Legacy or unprepared catalogue: retain the full scan.
        stems.add(digest)
        stems.add(digest + "-" + sha256(aid.encode("utf-8")).hexdigest())
    return stems


def cached_audio_files(archive_db, day=None):
    """A file must match the current descriptor's revision and verified vendor receipt."""
    archive_db=Path(archive_db).resolve();root=archive_db.parent/"audio"
    if not root.is_dir():return {}
    if not is_retained_archive(archive_db) or not day or saved_day(day) != day:
        day = None
    with (_DAY_SCAN_LOCK if day else _AUDIO_SCAN_LOCK):
        return _cached_audio_files(str(archive_db),physical_signature(archive_db),root.stat().st_mtime_ns,day)


@lru_cache(maxsize=8)
def _cached_audio_files(archive_db, signature, dir_mtime, day=None):
    root=Path(archive_db).parent/"audio";files={};assets=_asset_catalogue(archive_db,signature)
    stems = _day_receipt_stems(archive_db, signature, day, assets) if day else None
    with os.scandir(root) as directory:entries=list(directory)
    media={}
    for x in entries:
        ext=Path(x.name).suffix.lower()
        if ext in {".caf",".wav",".mp3",".m4a",".mp4",".aac",".flac",".ogg"} and not x.is_symlink():
            media.setdefault(Path(x.name).stem,[]).append(x)
    for receipt in (x for x in entries if x.name.endswith(".asset.json") and not x.is_symlink()):
        # Only skip canonical vendor names for other dates. Unknown filenames
        # still use the legacy checks. A filename alone never certifies audio.
        stem = receipt.name.removesuffix(".asset.json")
        if stems is not None and stem not in stems and re.fullmatch(r"[a-f0-9]{64}(?:-[a-f0-9]{64})?", stem):
            continue
        try:
            st=receipt.stat();saved=_receipt(receipt.path,st.st_mtime_ns,st.st_size);aid=saved["id"];a=assets.get(aid)
            if not a or a.get("contentRevision")!=saved["contentRevision"]:continue
            sha=saved.get("sha256")
            if not isinstance(sha,str) or not re.fullmatch(r"[a-f0-9]{64}",sha) or (a.get("sha256") and a["sha256"]!=sha):continue
            candidates=[x for x in media.get(stem,[]) if x.is_file(follow_symlinks=False) and x.stat().st_size==saved.get("size")]
            if len(candidates)==1:files[aid]=(sha,Path(candidates[0].path),saved.get("duration"),saved["contentRevision"])
        except (OSError, KeyError, ValueError, TypeError):continue
    return files


def cached_asset_hashes(day=None):
    return {aid:entry[0] for aid,entry in cached_audio_files(ARCHIVE_DB,day).items()}


@router.get("/archive-audio/{sha}")
def archive_audio(sha: str):
    from fastapi.responses import FileResponse
    from audio_playback import browser_audio
    if not re.fullmatch(r"[a-f0-9]{64}",sha):raise HTTPException(404,"原音不存在")
    for actual,p,_,_ in cached_audio_files(ARCHIVE_DB).values():
        if actual==sha:
            path,mime=browser_audio(p,sha)
            return FileResponse(path,media_type=mime)
    raise HTTPException(404,"原音尚未缓存")


def catalogue_spans(asset, *, estimate=False):
    spans=[]
    for span in asset.get("timeline") or []:
        try:
            start=datetime.fromisoformat(span["recordedStart"].replace("Z","+00:00"));fs=float(span["fileStart"]);fe=float(span["fileEnd"])
            if start.tzinfo is None or not 0<=fs<fe or not fe-fs<366*86400:continue
            spans.append((start,start+timedelta(seconds=fe-fs),fs))
        except (KeyError,TypeError,ValueError,AttributeError,OverflowError):continue
    if not spans and estimate:
        try:
            start=datetime.fromisoformat(asset["start"].replace("Z","+00:00"));duration=float(asset["duration"])
            if start.tzinfo is not None and 0<duration<366*86400:spans.append((start,start+timedelta(seconds=duration),0.0))
        except (KeyError,TypeError,ValueError,AttributeError,OverflowError):pass
    return spans


@lru_cache(maxsize=2)
def _catalogue_hour_index(path,signature,local_items):
    """Immutable metadata only. Reuse across date changes and history refreshes."""
    local=dict(local_items);index={}
    for aid,asset in _asset_catalogue(path,signature).items():
        exact=catalogue_spans(asset)
        spans=exact or catalogue_spans(asset,estimate=True)
        for start,stop,fs in spans:
            h=start.replace(minute=0,second=0,microsecond=0)
            while h<stop:
                lo,hi=max(start,h),min(stop,h+timedelta(hours=1))
                key=(h.date().isoformat(),h.hour)
                if hi>lo:
                    row=index.setdefault(key,dict(spans=[],pending=False,unlocated=False))
                    if aid in local and exact:
                        row["spans"].append((local[aid],(lo-h).total_seconds(),(hi-h).total_seconds(),fs+(lo-start).total_seconds(),fs+(hi-start).total_seconds()))
                    elif aid in local:row["unlocated"]=True
                    else:row["pending"]=True
                h+=timedelta(hours=1)
    return index


def catalogue_index(path,local_assets):
    p=Path(path).resolve()
    return _catalogue_hour_index(str(p),physical_signature(p),tuple(sorted(local_assets.items())))


def catalogue_hours(path,local_assets):
    index=catalogue_index(path,local_assets)
    return ({k for k,v in index.items() if v["spans"]},{k for k,v in index.items() if v["pending"]},{k for k,v in index.items() if v["unlocated"]})


def cached_hours(path,assets):return catalogue_hours(path,assets)[0]


def history_path_for(path):
    return DEFAULT_ARCHIVE_DB.parents[2]/"history.sqlite" if Path(path).resolve() in (DEFAULT_ARCHIVE_DB.resolve(),RETAINED_ARCHIVE_DB.resolve()) else Path(path).with_name("history.sqlite")


def union_duration(spans):
    end=total=0.
    for a,b in sorted(spans):
        total+=max(0.,b-max(a,end));end=max(end,b)
    return total


def get_audio_hours(path,day,hour,local_assets):
    index=catalogue_index(path,local_assets)
    keys=([ (day,h) for h in ([hour] if hour is not None else range(24))] if day is not None else
          [k for k in index if hour is None or k[1]==hour])
    keys=[k for k in keys if k in index]
    # A completed byte-identical source with committed chunks is processed, not
    # necessarily speech: silent periods may have zero transcript rows.
    completed=set()
    if day is not None:
        shas=sorted({s[0] for k in keys for s in index[k]["spans"]})
        history=history_path_for(path)
        if shas and history.is_file():
            try:
                with closing(sqlite3.connect(history.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as c:
                    for offset in range(0,len(shas),500):
                        values=shas[offset:offset+500];params=",".join("?" for _ in values)
                        completed.update(r[0] for r in c.execute("SELECT DISTINCT sha FROM sources s WHERE state='complete' AND sha IN ("+params+") AND EXISTS (SELECT 1 FROM chunks c WHERE c.sha=s.sha)",values))
            except sqlite3.OperationalError:pass
    out=[]
    for key in keys:
        row=index[key];spans=row["spans"]
        out.append(dict(date=key[0],hour=key[1],has_audio=bool(spans),has_pending_audio=row["pending"],
                        audio_status="available" if spans else "pending" if row["pending"] else "unlocated",
                        duration=union_duration((s[1],s[2]) for s in spans),
                        local_processed=bool(spans) and not row["pending"] and not row["unlocated"] and all(s[0] in completed for s in spans)))
    return out


@router.get("/transcript-hours")
def transcript_hours(date: str | None = None, hour: int | None = Query(None, ge=0, le=23),
                     limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0),
                     audio: Literal["all","with","without","pending"]="all"):
    where,args=filter_records(date,hour,"transcript")
    audio_rows=get_audio_hours(ARCHIVE_DB,date,hour,cached_asset_hashes(date)) if date!="undated" else []
    with indexed_reader(ARCHIVE_DB) as c:
        base=" FROM meta_hour_counts m"+where+" AND m.day IS NOT NULL AND m.hour IS NOT NULL"
        rows=[dict(r) for r in c.execute("SELECT m.day AS date,m.hour,m.n AS count"+base,args)]
    by={(r["date"],r["hour"]):dict(r,has_audio=False,has_pending_audio=False,audio_status="none",duration=0.,local_processed=False) for r in rows}
    for a in audio_rows:
        key=(a["date"],a["hour"]);by.setdefault(key,dict(date=key[0],hour=key[1],count=0)).update(a)
    rows=sorted(by.values(),key=lambda r:(r["date"],r["hour"]),reverse=True)
    rows=[r for r in rows if audio=="all" or (audio=="with" and r["has_audio"]) or (audio=="pending" and r["has_pending_audio"]) or (audio=="without" and r["audio_status"]=="none")]
    total=len(rows)
    return {"hours":rows[offset:offset+limit],"total":total,"nextOffset":offset+limit if offset+limit<total else None}


def hour_reader(path, day, hour, local_assets, receipt_versions=None):
    parse_day(day)
    where, args = filter_records(day, hour)
    retained=is_retained_archive(path);record_state={};bindings={};active_assets=set()
    with indexed_reader(path, attach_source=True) as c:
        records = [json.loads(r[0]) for r in c.execute(
            "SELECT r.body FROM meta_records m CROSS JOIN source.records r ON r.id=m.id" + where +
            " AND m.kind IN ('transcript','highlight','summary') ORDER BY m.start,m.id", args)]
        assets = asset_catalogue(path)
        if retained:
            record_state={r[0]:(bool(r[1]),r[2]) for r in c.execute("SELECT s.id,s.active,s.digest FROM meta_records m CROSS JOIN record_state s ON s.id=m.id"+where,args)}
            for rid,aid,rev in c.execute("SELECT l.record_id,l.asset_id,l.revision FROM meta_records m CROSS JOIN record_asset_links l ON l.record_id=m.id"+where,args):
                bindings.setdefault(rid,{})[aid]=rev
            active_assets={r[0] for r in c.execute("SELECT id FROM asset_state WHERE active=1")}
            # Don't reuse a receipt hash from a prior descriptor generation.
            local_assets={aid:sha for aid,sha in local_assets.items() if (receipt_versions or {}).get(aid) is not None and (receipt_versions or {}).get(aid)==assets.get(aid,{}).get("contentRevision")}
    spans=[];possible=[]
    for aid,asset in assets.items():
        exact=catalogue_spans(asset)
        for start,end,fs in exact or catalogue_spans(asset,estimate=True):
            hstart=datetime.fromisoformat(day+f"T{hour:02d}:00:00").replace(tzinfo=start.tzinfo)
            lo,hi=max(start,hstart),min(end,hstart+timedelta(hours=1))
            if hi<=lo:continue
            row={"asset":aid,"session":asset.get("sessionID"),"start":start,"end":end,"fs":fs,
                 "hour_start":(lo-hstart).total_seconds(),"hour_end":(hi-hstart).total_seconds(),
                 "file_start":fs+(lo-start).total_seconds(),"file_end":fs+(hi-start).total_seconds()}
            # A catalogue estimate may indicate pending coverage but NEVER maps playback.
            if aid in local_assets and exact:spans.append({**row,"sha":local_assets[aid]})
            else:possible.append(row)
    out=[]
    for r in records:
        payload=r.get("payload") or {};speaker=payload.get("speaker") or {}
        row={k:r.get(k) for k in ("id","kind","start","end","text","title")}
        row["speaker"]=speaker.get("name") if isinstance(speaker,dict) else None
        row["speaker_key"]=(speaker.get("sourceSpeakerScopeID"),speaker.get("sourceSpeakerID")) if isinstance(speaker,dict) and speaker.get("sourceSpeakerID") and speaker.get("sourceSpeakerScopeID") else None
        links=set(r.get("audioAssetIDs") or [])
        if r.get("audioAssetID"):links.add(r["audioAssetID"])
        allow_inference=not links
        if retained:
            active,revision=record_state[r["id"]];row["retained_only"]=not active;row["record_revision"]=revision
            refs=bindings.get(r["id"],{})
            allow_inference=active and not links
            links={aid for aid in links if refs.get(aid) is not None and refs[aid]==assets.get(aid,{}).get("contentRevision")}
        known=links.intersection(assets);row["audio_status"]="pending" if known-local_assets.keys() else "unlocated" if known else "none"
        try:
            t=datetime.fromisoformat(r["start"].replace("Z","+00:00"))
            if t.tzinfo is None:raise ValueError("missing timezone")
            end=datetime.fromisoformat(r["end"].replace("Z","+00:00")) if r.get("end") else t
            hs=t.replace(minute=0,second=0,microsecond=0);row["offset"]=(t-hs).total_seconds();row["end_offset"]=max(row["offset"],(end-hs).total_seconds())
            def related(s):return s["start"]<=t<s["end"] and (s["asset"] in links or (allow_inference and (not retained or s["asset"] in active_assets) and s["session"] and s["session"]==payload.get("sessionID")))
            candidates=[s for s in spans if related(s)];uncertain=[s for s in possible if related(s)]
            if len(candidates)==1 and not uncertain:
                sp=candidates[0];row["play"]={"sha":sp["sha"],"start":sp["fs"]+(t-sp["start"]).total_seconds()};row["audio_status"]="available"
            elif any(s["asset"] not in local_assets for s in uncertain):row["audio_status"]="pending"
            elif candidates or uncertain:row["audio_status"]="unlocated"
        except (TypeError,ValueError,KeyError,AttributeError):pass
        out.append(row)
    clips=[{k:s[k] for k in ("sha","hour_start","hour_end","file_start","file_end")} for s in spans]
    return {"date":day,"hour":hour,"records":out,"clips":clips,"has_pending_audio":any(s["asset"] not in local_assets for s in possible) or any(r["audio_status"]=="pending" for r in out)}


def local_hour_transcript(data, history_db):
    """Read committed local ASR only for verified byte-identical cached hour clips."""
    from canonical_summary_evidence import ScopedIdentity
    from analytics_engine import preferred_model, seconds
    from voice_workflow import latest_corrections, present_segment, valid_span
    import person_context as pc
    cards=pc.read(history_db)
    clips = data["clips"]
    original = data["records"]
    local, covered, placed = [], {}, {}
    if clips and Path(history_db).is_file():
        with closing(sqlite3.connect(Path(history_db).resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as c:
            c.row_factory = sqlite3.Row
            c.execute("BEGIN")
            identity = ScopedIdentity(c, Path(history_db), {x["sha"] for x in clips})
            preferred = preferred_model(history_db)
            for sha in sorted({x["sha"] for x in clips}):
                spans = [x for x in clips if x["sha"] == sha]
                meta = list(c.execute("SELECT model,idx,start,duration FROM chunks WHERE sha=? ORDER BY model,idx", (sha,)))
                by_model = {}
                for r in meta:
                    by_model.setdefault(r["model"], []).append(r)
                if not by_model:
                    continue
                model = preferred if preferred in by_model else min(by_model,key=lambda m:(-seconds((r["start"],r["start"]+r["duration"]) for r in by_model[m]),m))
                decisions = latest_corrections(history_db, sha)
                for r in by_model[model]:
                    ca,cb=r["start"],r["start"]+r["duration"]
                    if not any(ca<x["file_end"] and cb>x["file_start"] for x in spans):
                        continue
                    result=json.loads(c.execute("SELECT result FROM chunks WHERE sha=? AND model=? AND idx=?",(sha,model,r["idx"])).fetchone()[0])
                    segments=result.get("segments",[])
                    state,names=identity.resolve(segments,decisions)
                    added=0
                    for i,segment in enumerate(segments):
                        v=present_segment(segment,sha,model,r["idx"],i,decisions,names,state,identity.overlay)
                        ab=valid_span(v.get("start"),v.get("end"),ca,cb)
                        if not ab or not str(v.get("text") or "").strip():
                            continue
                        a,b=ab
                        offsets={(x["hour_start"]+a-x["file_start"],x["hour_start"]+min(b,x["file_end"])-x["file_start"]) for x in spans if x["file_start"]<=a<x["file_end"]}
                        if len(offsets)!=1:
                            continue
                        lo,hi=next(iter(offsets))
                        # The same local cluster can recur only within its own chunk;
                        # a canonical global group has a stable key within this recording.
                        key=None
                        if v.get("display_global_id"):
                            key=["local",sha,v["display_global_id"]]
                        elif v.get("speaker") and not v.get("corrected") and v.get("identity_source")!="non_speech":
                            key=["local",sha,model,r["idx"],str(v["speaker"])]
                        card=cards.get(v.get("display_global_id"),{})
                        local.append(dict(profile_label=card.get("nickname"),profile_media=bool(card.get("media")),profile_guess=card.get("suggested"),id=f"local:{sha}:{model}:{r['idx']}:{i}",kind="transcript",
                            origin="local_asr",text=v["text"],speaker=v.get("display_name"),speaker_key=key,
                            raw_speaker_key=["raw",sha,model,r["idx"],str(segment.get("speaker"))] if segment.get("speaker") and str(segment.get("speaker")).lower() not in ("unknown","未知") else None,
                            global_id=v.get("display_global_id"),original_global_id=v.get("original_global_id"),identity_source=v.get("identity_source"),identity_overlay_run=v.get("identity_overlay_run"),offset=lo,end_offset=hi,audio_status="available",
                            speaker_number=v.get("speaker_number"),identity_lane=v.get("identity_lane"),identity_prediction_model=v.get("identity_prediction_model"),corrected=v.get("corrected",False),
                            play={"sha":sha,"start":a},segment_ref=v["segment_ref"]))
                        placed.setdefault(sha,[]).append((a,b))
                        added+=1
                    # Preserve the phone text if this chunk has no usable ASR text or
                    # the model itself flagged a timing/coverage problem.
                    if added and not result.get("asr_review_required") and not result.get("tail_speech_review_seconds",0):
                        covered.setdefault(sha,[]).append((ca,cb))
    rows=list(local)
    fallback=0
    for r in original:
        if r["kind"]!="transcript":
            rows.append(r)
            continue
        play=r.get("play") or {}
        start=play.get("start")
        duration=(r.get("end_offset") or 0)-(r.get("offset") or 0)
        if start is not None:
            # A review-marked chunk is not trusted wholesale. Exact placed ASR
            # intervals can still replace a phone turn only if the same verified
            # asset covers its entire interval; preserve all uncovered portions.
            stop=start+max(0,duration)
            spans=sorted([*covered.get(play.get("sha"),[]),*placed.get(play.get("sha"),[])])
            end=start
            for a,b in spans:
                if a<=end<b:end=b
                elif a>end:break
                if end>=stop and end>start:break
            if end>=stop and end>start:continue
        rows.append(dict(r,origin="auday_fallback"))
        fallback+=1
    rows.sort(key=lambda r:(r.get("offset") if r.get("offset") is not None else float("inf"),r["id"]))
    from gap_reader import gap_readings
    extras=gap_readings(history_db,clips)
    if extras:
        rows.extend(extras)
        rows.sort(key=lambda r:(r.get("offset") if r.get("offset") is not None else float("inf"),r["id"]))
    return {**data,"records":rows,"original_records":original,"gap_readings":extras,
            "transcript_sources":{"local":len(local),"supplement":len(extras),"fallback":fallback,"policy":"verified_audio_local_first"}}


@router.get("/hour-reader")
def get_hour_reader(date: str, hour: int = Query(..., ge=0, le=23)):
    if is_retained_archive(ARCHIVE_DB):
        files=cached_audio_files(ARCHIVE_DB,date)
        data=validated(hour_reader,date,hour,{aid:v[0] for aid,v in files.items()},{aid:v[3] for aid,v in files.items()})
    else:
        data=validated(hour_reader,date,hour,cached_asset_hashes())
    try:
        history_db=DEFAULT_ARCHIVE_DB.parents[2]/"history.sqlite" if Path(ARCHIVE_DB).resolve() in (DEFAULT_ARCHIVE_DB.resolve(),RETAINED_ARCHIVE_DB.resolve()) else Path(ARCHIVE_DB).with_name("history.sqlite")
        return local_hour_transcript(data, history_db)
    except sqlite3.OperationalError:
        return {**data,"original_records":data["records"],"transcript_sources":{"local":0,"fallback":sum(r["kind"]=="transcript" for r in data["records"]),"policy":"local_unavailable"}}


# A bounded, real amplitude overview: never decode an entire long file in the browser.

@lru_cache(maxsize=64)
def audio_peaks(filename, mtime_ns, duration):
    import av
    import numpy as np
    peaks = np.zeros(360, dtype=np.float32)
    with av.open(filename) as container:
        cursor = 0.0
        for frame in container.decode(audio=0):
            rate = frame.sample_rate
            x = frame.to_ndarray()
            if np.issubdtype(x.dtype, np.integer):
                x = x.astype(np.float32) / max(abs(np.iinfo(x.dtype).min), np.iinfo(x.dtype).max)
            else:
                x = x.astype(np.float32, copy=False)
            end = cursor + frame.samples / rate
            first = max(0,min(359,int(cursor/duration*360)))
            last = max(first,min(359,int(end/duration*360)))
            peak = float(np.max(np.abs(x))) if x.size else 0.0
            if np.isfinite(peak): peaks[first:last+1] = np.maximum(peaks[first:last+1], min(1.0,peak))
            cursor = end
    return {"peaks":peaks.round(4).tolist(),"duration":cursor}

def cached_peaks_for(sha, p, duration):
    from audio_playback import PLAYBACK
    from os import replace
    import tempfile
    PLAYBACK.mkdir(parents=True,exist_ok=True)
    target=PLAYBACK/(sha+".peaks360-v1.json")
    if target.is_file():
        try:
            data=json.loads(target.read_text(encoding="utf-8"))
            if len(data.get("peaks",[]))==360 and data.get("duration",0)>0:return data
        except (OSError,ValueError,TypeError):pass
    result=audio_peaks(str(p),p.stat().st_mtime_ns,float(duration))
    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=PLAYBACK,suffix=".part",delete=False) as out:
        json.dump(result,out,separators=(",",":"));name=out.name
    try:replace(name,target)
    finally:Path(name).unlink(missing_ok=True)
    return result


@router.get("/waveform/{sha}")
def waveform(sha: str):
    from history_worker import DB, ARCHIVE
    if not re.fullmatch(r"[a-f0-9]{64}",sha):raise HTTPException(404,"原音频不存在")
    if Path(DB).is_file():
        with sqlite3.connect(f"{Path(DB).resolve().as_uri()}?mode=ro", uri=True) as c:
            for filename,duration in c.execute("SELECT path,duration FROM sources WHERE sha=?",(sha,)):
                p=Path(filename).resolve()
                if p.is_relative_to(Path(ARCHIVE).resolve()) and p.is_file() and duration and duration>0:
                    return cached_peaks_for(sha,p,duration)
    for actual,p,duration,_ in cached_audio_files(ARCHIVE_DB).values():
        if actual==sha and duration and duration>0:return cached_peaks_for(sha,p,duration)
    raise HTTPException(404,"原音频未缓存")
