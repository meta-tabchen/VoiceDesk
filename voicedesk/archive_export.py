"""Explicit local-only export of selected synced records and derived material.

No cloud, phone requests, restore operations or credential storage access.
Original audio is copied byte-for-byte only after selection and confirmation.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import sqlite3
import tempfile
import uuid
import zipfile
from contextlib import contextmanager, ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "data" / "auday" / "default"
HISTORY_DB = ROOT / "data" / "history.sqlite"
EXPORT_ROOT = ROOT / "data" / "exports"
KINDS = Literal["transcript", "highlight", "summary", "reflection", "memory"]
FORMAT = Literal["markdown", "json", "csv"]
HEX = re.compile(r"[0-9a-f]{64}\Z")
AUDIO_EXT = {".caf", ".wav", ".m4a", ".mp3", ".aac", ".flac", ".ogg", ".opus", ".mp4", ".webm"}
CHUNK = 1024 * 1024


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("日期应使用 YYYY-MM-DD")
    return date.fromisoformat(value)


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    startDate: str | None = None
    endDate: str | None = None
    kinds: list[KINDS] = Field(default_factory=list, max_length=5)
    recordIds: list[str] = Field(default_factory=list, max_length=10000)
    assetIds: list[str] = Field(default_factory=list, max_length=10000)
    recordingShas: list[str] = Field(default_factory=list, max_length=10000)
    allRecords: bool = False
    formats: list[FORMAT] = Field(default_factory=lambda: ["markdown", "json", "csv"], min_length=1, max_length=3)
    includeDerived: bool = False
    includeAudio: bool = False
    confirmExport: StrictBool = False
    confirmAudio: StrictBool = False

    @model_validator(mode="after")
    def explicit_selection(self):
        if self.confirmExport is not True:
            raise ValueError("请明确确认创建本机明文 ZIP")
        if self.includeAudio and self.confirmAudio is not True:
            raise ValueError("导出完整原始录音需要单独确认")
        if bool(self.startDate) != bool(self.endDate):
            raise ValueError("日期范围需要开始和结束日期")
        if self.startDate:
            start, end = parse_date(self.startDate), parse_date(self.endDate)
            if start > end or end == date.max:
                raise ValueError("无效日期范围")
        filtered = bool(self.startDate or self.endDate or self.kinds or self.recordIds
                        or self.assetIds or self.recordingShas)
        if self.allRecords == filtered:
            raise ValueError("请选择筛选条件，或明确全部档案；两者不能混用")
        for field in ("recordIds", "assetIds"):
            ids = getattr(self, field)
            if any(not isinstance(x, str) or not x or len(x) > 2048 or "\x00" in x for x in ids):
                raise ValueError("无效记录标识")
            setattr(self, field, list(dict.fromkeys(ids)))
        if any(not HEX.fullmatch(x) for x in self.recordingShas):
            raise ValueError("无效录音标识")
        self.recordingShas = list(dict.fromkeys(self.recordingShas))
        self.kinds = list(dict.fromkeys(self.kinds))
        self.formats = list(dict.fromkeys(self.formats))
        return self


class ExportError(Exception):
    """Only a short, user-safe diagnostic code; no confidential values or paths."""
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(message)


def fail(code, message):
    raise ExportError(code, message)


def confined_file(path, root):
    root = Path(root).resolve()
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        fail("source_missing", "所选本地原件尚不可用")
    if not resolved.is_file() or not resolved.is_relative_to(root):
        fail("path_outside_archive", "路径不在已同步档案范围内")
    return resolved


@contextmanager
def readonly_db(path, root):
    source = confined_file(path, root)
    c = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        yield c
    finally:
        c.close()


def signature(path):
    s = path.stat()
    wal = path.with_name(path.name + "-wal")
    try:
        w = wal.stat()
        return s.st_size, s.st_mtime_ns, w.st_size, w.st_mtime_ns
    except FileNotFoundError:
        return s.st_size, s.st_mtime_ns, 0, 0


def date_range(req):
    if req.startDate:
        return parse_date(req.startDate), parse_date(req.endDate) + timedelta(days=1)
    return None


def date_intersects(asset, bounds):
    if not bounds:
        return True
    first, last = bounds
    spans = asset.get("timeline") or []
    for span in spans:
        try:
            start = datetime.fromisoformat(span["recordedStart"].replace("Z", "+00:00"))
            duration = float(span["fileEnd"]) - float(span["fileStart"])
            if start.tzinfo is None or not math.isfinite(duration) or duration <= 0:
                continue
            stop = start + timedelta(seconds=duration)
            left = datetime.combine(first, datetime.min.time(), tzinfo=start.tzinfo)
            right = datetime.combine(last, datetime.min.time(), tzinfo=start.tzinfo)
            if start < right and stop > left:
                return True
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            continue
    try:
        start = parse_date(asset["start"][:10])
        return first <= start < last
    except (KeyError, TypeError, ValueError):
        return False


def query_in(column, ids, args, rules):
    if ids:
        rules.append(column + " IN (" + ",".join("?" for _ in ids) + ")")
        args.extend(ids)


def selected_record_rows(c, req, selected_assets):
    rules, args = [], []
    bounds = date_range(req)
    if bounds:
        rules.extend(["date>=?", "date<?"])
        args.extend(d.isoformat() for d in bounds)
    query_in("kind", req.kinds, args, rules)
    query_in("id", req.recordIds, args, rules)
    query_in("json_extract(body,'$.audioAssetID')", sorted(selected_assets), args, rules)
    where = (" WHERE " + " AND ".join(rules)) if rules else ""
    return c.execute("SELECT id,kind,date,body FROM records" + where + " ORDER BY date,id", args)


def load_catalogue(c):
    result = {}
    for row in c.execute("SELECT id,body FROM assets ORDER BY id"):
        value = json.loads(row["body"])
        if not isinstance(value,dict) or value.get("id") != row["id"]:
            fail("catalogue_integrity","原始录音目录不完整，无法可靠导出")
        result[row["id"]] = value
    return result


def selected_sha_assets(history_db, history_root, hashes):
    if not hashes:
        return []
    if not Path(history_db).is_file():
        fail("derived_missing", "本机尚无所选重转录资料")
    args, rules = [], []
    query_in("sha", hashes, args, rules)
    with readonly_db(history_db, history_root) as c:
        rows = c.execute("SELECT asset,revision,sha FROM sources WHERE "+rules[0],args).fetchall()
    found = {r["sha"] for r in rows}
    if set(hashes) != found:
        fail("recording_not_found", "部分所选重转录录音不存在")
    return [dict(r) for r in rows]


def csv_safe(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    # A CSV opened in Excel is not allowed to execute source speech as formulas.
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def text_field(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",",":")) if value is not None else ""


def markdown_record(f, value):
    # Source text is data; no HTML rendering or execution is performed here.
    f.write("\n## " + text_field(value.get("title") or value.get("kind") or "记录").replace("\r"," ").replace("\n"," ") + "\n\n")
    keys = ("id","kind","start","timeZone","status","state","revision","sourceIDs","audioAssetID")
    for key in keys:
        if key in value:
            f.write("- " + key + ": " + text_field(value[key]).replace("\r"," ").replace("\n"," ")+"\n")
    f.write("\n" + text_field(value.get("text")) + "\n")


class RecordWriter:
    """Write selected formats in a single bounded source pass."""
    columns = ("id","kind","start","timeZone","status","state","title","text","revision","sourceIDs","audioAssetID")

    def __init__(self, directory, stem, formats, title):
        self.directory, self.stem, self.formats, self.title = directory, stem, formats, title
        self.stack = ExitStack()
        self.files = {}
        self.count = 0

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        for fmt in self.formats:
            ext = "md" if fmt=="markdown" else fmt
            f = self.stack.enter_context((self.directory / (self.stem+"."+ext)).open(
                "w",encoding="utf-8-sig" if fmt=="csv" else "utf-8",newline=""))
            self.files[fmt] = f
        if "json" in self.files:
            self.files["json"].write("[\n")
        if "markdown" in self.files:
            self.files["markdown"].write("# "+self.title+"\n")
        if "csv" in self.files:
            self.csv = csv.writer(self.files["csv"])
            self.csv.writerow(self.columns)
        return self

    def write(self, value):
        if "json" in self.files:
            if self.count:
                self.files["json"].write(",\n")
            json.dump(value,self.files["json"],ensure_ascii=False,separators=(",",":"))
        if "markdown" in self.files:
            markdown_record(self.files["markdown"],value)
        if "csv" in self.files:
            self.csv.writerow([csv_safe(value.get(key)) for key in self.columns])
        self.count += 1

    def __exit__(self, exc_type, exc, tb):
        if "json" in self.files and exc_type is None:
            self.files["json"].write("\n]\n")
        self.stack.close()


def catalog_projection(asset):
    # No server/device/credential paths, only relevant source metadata.
    return {key: asset[key] for key in (
        "id","contentRevision","preparation","start","timeZone","mime","size","sha256",
        "duration","timeline","estimatedBytes") if key in asset}


def write_json(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("w",encoding="utf-8") as f:
        json.dump(value,f,ensure_ascii=False,indent=2)


def select_assets_for_export(req, explicit, linked, catalogue):
    bounds = date_range(req)
    unknown = explicit - catalogue.keys()
    if unknown:
        fail("asset_not_found", "部分所选原始录音不在当前同步目录")
    if explicit:
        eligible = {aid for aid in explicit if aid in linked or date_intersects(catalogue[aid], bounds)}
        if eligible != explicit:
            fail("selection_conflict","所选录音与日期范围不匹配或缺少日期证据")
        return eligible
    if req.allRecords:
        return set(catalogue)
    result = linked & catalogue.keys()
    if bounds and not req.recordIds and not req.kinds:
        result |= {aid for aid,a in catalogue.items() if date_intersects(a,bounds)}
    return set(result)


def chunk_projection(row, names, identity, decisions):
    from voice_workflow import present_segment
    raw = json.loads(row["result"])
    segments = []
    for idx,seg in enumerate(raw.get("segments", [])):
        if not isinstance(seg, dict):
            continue
        presented = present_segment(seg,row["sha"],row["model"],row["idx"],idx,decisions,names,identity)
        allowed = {k:presented[k] for k in ("start","end","speaker","global_id","text",
            "original_global_id","assigned_global_id","confirmed_name","identity_revision",
            "corrected","correction_stale","segment_ref") if k in presented}
        if isinstance(seg.get("words"),list):
            allowed["words"] = [{k:w[k] for k in ("start","end","text","word") if k in w}
                                for w in seg["words"] if isinstance(w,dict)]
        segments.append(allowed)
    return {
        "sourceSha256":row["sha"],"model":row["model"],"chunkIndex":row["idx"],
        "sourceOffset":row["start"],"duration":row["duration"],"segments":segments,
        **{k:raw[k] for k in ("repair","tail_speech_review_seconds") if k in raw}
    }


def selected_corrections(history_db, history_root, shas):
    from voice_workflow import correction_path
    path=correction_path(history_db)
    if not path.exists():
        return {}
    args,rules=[],[]
    query_in("sha",shas,args,rules)
    with readonly_db(path,history_root) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone():
            return {}
        rows=c.execute("""SELECT e.* FROM decisions e JOIN (
                      SELECT MAX(id) AS id FROM decisions WHERE """+rules[0]+"""
                      GROUP BY sha,model,chunk_idx,segment_idx
                      ) latest ON latest.id=e.id""",args)
        return {(r["sha"],r["model"],r["chunk_idx"],r["segment_idx"]):dict(r) for r in rows}


def export_derived(directory, history_db, history_root, selected, catalogue, formats):
    counts = {"sources":0,"chunks":0,"segments":0,"missingSources":len(selected),"incompleteSources":0}
    if not selected or not Path(history_db).is_file():
        write_json(directory / "sources.json", [])
        return counts
    args, rules = [], []
    query_in("asset", sorted(selected), args, rules)
    with readonly_db(history_db, history_root) as c:
        sources = [dict(row) for row in c.execute(
            "SELECT asset,revision,sha,timeline,duration,state FROM sources WHERE "+rules[0]+" ORDER BY asset,revision",args
        ) if row["revision"] == catalogue[row["asset"]].get("contentRevision")]
        for source in sources:
            source["timeline"] = json.loads(source["timeline"]) if source.get("timeline") else []
        write_json(directory / "sources.json", sources)
        counts["sources"] = len(sources)
        counts["incompleteSources"] = sum(s["state"] != "complete" for s in sources)
        counts["missingSources"] = len(selected - {s["asset"] for s in sources})
        shas = sorted({s["sha"] for s in sources})
        if not shas:
            return counts
        from identity_workflow import read_identity, raw_profiles
        from voice_workflow import correction_path
        sidecar=correction_path(history_db)
        if sidecar.exists():
            confined_file(sidecar,history_root)
        identity=read_identity(history_db,raw_profiles(c))
        names=identity.names
        decisions=selected_corrections(history_db,history_root,shas)
        args, rules = [], []
        query_in("sha", shas, args, rules)
        with ExitStack() as stack:
            streams = {}
            if "json" in formats:
                streams["json"] = stack.enter_context((directory/"chunks.json").open("w",encoding="utf-8"))
                streams["json"].write("[\n")
            if "markdown" in formats:
                streams["markdown"] = stack.enter_context((directory/"transcriptions.md").open("w",encoding="utf-8"))
                streams["markdown"].write("# 派生重转录（不是手机原件）\n")
            if "csv" in formats:
                streams["csv"] = csv.writer(stack.enter_context((directory/"segments.csv").open("w",encoding="utf-8-sig",newline="")))
                streams["csv"].writerow(["sourceSha256","model","chunkIndex","start","end","speaker","original_global_id","assigned_global_id","global_id","confirmed_name","corrected","correction_stale","text"])
            for row in c.execute("SELECT sha,model,idx,start,duration,result FROM chunks WHERE "+rules[0]+" ORDER BY sha,model,idx", args):
                chunk = chunk_projection(row,names,identity,decisions)
                if "json" in streams:
                    if counts["chunks"]:
                        streams["json"].write(",\n")
                    json.dump(chunk,streams["json"],ensure_ascii=False,separators=(",",":"))
                if "markdown" in streams:
                    streams["markdown"].write("\n## "+chunk["sourceSha256"]+" · "+text_field(chunk["model"])+" · "+str(chunk["chunkIndex"])+"\n\n")
                for seg in chunk["segments"]:
                    counts["segments"] += 1
                    if "csv" in streams:
                        streams["csv"].writerow([csv_safe(chunk[k]) for k in ("sourceSha256","model","chunkIndex")] +
                            [csv_safe(seg.get(k)) for k in ("start","end","speaker","original_global_id","assigned_global_id","global_id","confirmed_name","corrected","correction_stale","text")])
                    if "markdown" in streams:
                        address = text_field(seg.get("confirmed_name") or seg.get("speaker"))
                        streams["markdown"].write("["+text_field(seg.get("start"))+"–"+text_field(seg.get("end"))+"] "+address+": "+text_field(seg.get("text"))+"\n\n")
                counts["chunks"] += 1
            if "json" in streams:
                streams["json"].write("\n]\n")
    return counts


def safe_audio_index(profile, catalogue):
    root = Path(profile).resolve() / "audio"
    resolved_root = root.resolve()
    if not root.is_dir() or not resolved_root.is_relative_to(Path(profile).resolve()):
        fail("audio_missing","本地已同步音频目录不可用")
    entries = list(root.iterdir())
    files = {}
    sidecars = []
    for p in entries:
        if p.name.endswith(".asset.json"):
            sidecars.append(p)
        elif p.is_file():
            files.setdefault(p.name.rsplit(".",1)[0],[]).append(p)
    index = {}
    for side in sidecars:
        # A sidecar redirected outside the archive is an invalid archive entry,
        # never read it to find a requested ID.
        if side.resolve().parent != resolved_root or not side.is_file():
            continue
        try:
            meta = json.loads(side.read_text(encoding="utf-8-sig"))
        except (OSError,ValueError,UnicodeError):
            continue
        if not isinstance(meta,dict):
            continue
        aid = meta.get("id")
        asset = catalogue.get(aid) if isinstance(aid,str) else None
        if asset is None or meta.get("contentRevision") != asset.get("contentRevision"):
            continue
        prefix = side.name.removesuffix(".asset.json")
        candidates = files.get(prefix,[])
        if aid in index:
            fail("audio_ambiguous","录音缓存存在重复目录记录")
        if len(candidates) != 1:
            fail("audio_missing","部分所选录音没有唯一原始文件")
        candidate = candidates[0]
        if candidate.resolve().parent != resolved_root:
            fail("path_outside_archive","原始录音路径不在已同步目录")
        p = confined_file(candidate,resolved_root)
        digest = meta.get("sha256")
        size = meta.get("size")
        if not isinstance(digest,str) or not HEX.fullmatch(digest) or type(size) is not int or size < 0:
            fail("audio_integrity","录音缓存校验信息无效")
        if p.stat().st_size != size or (
            asset.get("sha256") and asset["sha256"] != digest
        ) or (asset.get("size") is not None and asset.get("size") != size):
            fail("audio_integrity","原始录音与目录的校验信息不一致")
        index[aid] = p,digest,size
    return index


def add_member(z, path, member, *, expected=None, expected_size=None):
    h = hashlib.sha256()
    size = 0
    # Stored members for audio avoid expensive needless recompression; text is
    # compressed on the normal ZipFile default.
    info = zipfile.ZipInfo(member)
    info.compress_type = zipfile.ZIP_STORED if member.startswith("original-audio/") else zipfile.ZIP_DEFLATED
    with Path(path).open("rb") as source, z.open(info,"w",force_zip64=True) as dest:
        for block in iter(lambda:source.read(CHUNK),b""):
            h.update(block)
            size += len(block)
            dest.write(block)
    digest = h.hexdigest()
    if (expected is not None and digest != expected) or (expected_size is not None and size != expected_size):
        fail("audio_integrity","原始录音 SHA-256 校验失败")
    return {"path":member,"sha256":digest,"bytes":size}


def file_hash(path):
    h = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as f:
        for block in iter(lambda:f.read(CHUNK),b""):
            size += len(block)
            h.update(block)
    return h.hexdigest(),size


def make_export(req: ExportRequest, destination, *, profile=PROFILE, history_db=HISTORY_DB):
    """Create one selected archive in a caller-owned output directory."""
    if not req.confirmExport or (req.includeAudio and not req.confirmAudio):
        fail("confirmation_required","需要明确确认导出")
    profile, history_db = Path(profile).resolve(), Path(history_db)
    destination = Path(destination)
    # The route supplies a generated destination confined to the planned export
    # root. This function accepts an isolated destination for synthetic tests.
    destination.parent.mkdir(parents=True,exist_ok=True)
    history_root = profile.parents[1]
    archive = confined_file(profile/"library.sqlite",profile)
    archive_sig = signature(archive)
    request = req.model_dump(mode="json",exclude={"confirmExport","confirmAudio"})
    created = utc_now()
    sha_assets = selected_sha_assets(history_db,history_root,req.recordingShas)
    explicit = set(req.assetIds) | {r["asset"] for r in sha_assets}
    counts = {"records":0,"assets":0,"audioAssets":0,"audioFiles":0,"derivedSources":0,"derivedChunks":0,
              "derivedSegments":0,"derivedMissingSources":0,"derivedIncompleteSources":0}
    with tempfile.TemporaryDirectory(prefix="work-",dir=destination.parent) as scratch:
        stage = Path(scratch)
        linked = set()
        matched_records = set()
        with readonly_db(archive,profile) as c:
            catalogue = load_catalogue(c)
            if explicit - catalogue.keys():
                fail("asset_not_found","部分所选原始录音不在当前同步目录")
            if any(row["revision"] != catalogue[row["asset"]].get("contentRevision")
                   for row in sha_assets):
                fail("recording_revision_changed","所选重转录对应旧版原始录音，需重新选择")
            with RecordWriter(stage/"original","records",req.formats,"手机原始档案（官方只读同步）") as writer:
                for row in selected_record_rows(c,req,explicit):
                    value = json.loads(row["body"])
                    if value.get("id") != row["id"]:
                        fail("record_integrity","原始记录标识与目录不一致")
                    writer.write(value)
                    if req.recordIds:
                        matched_records.add(row["id"])
                    if isinstance(value.get("audioAssetID"),str):
                        linked.add(value["audioAssetID"])
                counts["records"] = writer.count
            if req.recordIds and set(req.recordIds) != matched_records:
                fail("selection_conflict","部分所选记录不存在或与筛选条件不匹配")
        if signature(archive) != archive_sig:
            fail("archive_changed","同步档案在导出期间更新，请重新导出")
        if req.includeAudio and linked - catalogue.keys():
            fail("audio_missing","部分所选文字引用的录音已不在当前同步目录；可关闭音频后导出文字")
        assets = select_assets_for_export(req,explicit,linked,catalogue)
        counts["assets"] = len(assets)
        if not counts["records"] and not assets:
            fail("empty_selection","筛选条件没有匹配的本地档案")
        write_json(stage/"original"/"asset-catalogue.json",
                   [catalog_projection(catalogue[aid]) for aid in sorted(assets)])
        if req.includeDerived:
            derived = export_derived(stage/"derived",history_db,history_root,assets,catalogue,req.formats)
            counts.update(derivedSources=derived["sources"],derivedChunks=derived["chunks"],
                          derivedSegments=derived["segments"],derivedMissingSources=derived["missingSources"],
                          derivedIncompleteSources=derived["incompleteSources"])
        selected_catalogue = {aid:catalogue[aid] for aid in assets}
        audio = safe_audio_index(profile,selected_catalogue) if req.includeAudio and assets else {}
        if req.includeAudio and set(audio) != assets:
            fail("audio_missing","部分所选原始录音未下载或无法验证；可关闭音频后导出文字")
        fd, tempname = tempfile.mkstemp(prefix="package-",suffix=".part",dir=destination.parent)
        import os
        os.close(fd)
        temp = Path(tempname)
        files, audio_map = [], []
        try:
            with zipfile.ZipFile(temp,"w",compression=zipfile.ZIP_DEFLATED,allowZip64=True) as z:
                # Only files in our own temp workspace are included.
                for file in sorted(stage.rglob("*")):
                    if file.is_file() and file.resolve().is_relative_to(stage.resolve()):
                        files.append(add_member(z,file,file.relative_to(stage).as_posix()))
                copied = {}
                for aid,(path,digest,size) in sorted(audio.items()):
                    if digest not in copied:
                        suffix = path.suffix.lower() if path.suffix.lower() in AUDIO_EXT else ".bin"
                        member = "original-audio/"+digest+suffix
                        files.append(add_member(z,path,member,expected=digest,expected_size=size))
                        copied[digest] = member
                    else:
                        # Verify duplicate asset bytes too; identical SHA is the dedup key.
                        actual, actual_size = file_hash(path)
                        if actual != digest or actual_size != size:
                            fail("audio_integrity","重复录音原始字节校验失败")
                    audio_map.append({"assetId":aid,"contentRevision":catalogue[aid].get("contentRevision"),
                                      "sha256":digest,"bytes":size,"member":copied[digest]})
                counts["audioAssets"] = len(audio_map)
                counts["audioFiles"] = len(copied)
                manifest = {"schemaVersion":1,"package":"voicedesk-local-selected-archive",
                            "createdAt":created,"selection":request,"counts":counts,
                            "sourceSnapshot":{"size":archive_sig[0],"mtimeNs":archive_sig[1],
                                              "freshness":"last_synced_snapshot"},
                            "audioMapping":audio_map,
                            "files":files,
                            "notices":["此 ZIP 是明文本地导出，不是加密或可直接恢复的 Auday/iPhone 备份。",
                                       "original/ 是所选手机原文和目录；derived/ 为独立本机重转录，可能仍在处理。",
                                       "录音按完整原文件导出，可能跨越筛选日期；未生成或未同步的数据不会伪造。",
                                       "files 中 SHA-256 逐个校验成员，manifest 自身由 ZIP 整包 SHA-256 覆盖。"]}
                z.writestr("manifest.json",json.dumps(manifest,ensure_ascii=False,indent=2))
            digest,size = file_hash(temp)
            if destination.exists():
                fail("export_exists","导出文件已存在，不会覆盖")
            temp.replace(destination)
        finally:
            if temp.exists():
                temp.unlink()
    return {"filename":destination.name,"bytes":size,"sha256":digest,"counts":counts}


def verify_export(path, expected_sha, expected_size):
    digest,size = file_hash(path)
    if digest != expected_sha or size != expected_size:
        return {"valid":False,"sha256":digest,"bytes":size,"files":0}
    count = 0
    try:
        with zipfile.ZipFile(path,"r") as z:
            members = z.namelist()
            if len(members)!=len(set(members)):
                raise ValueError("duplicate members")
            manifest = json.loads(z.read("manifest.json"))
            if manifest.get("package")!="voicedesk-local-selected-archive" or manifest.get("schemaVersion")!=1:
                raise ValueError("wrong manifest")
            files = manifest["files"]
            expected_names = {f["path"] for f in files}
            if len(files)!=len(expected_names) or expected_names | {"manifest.json"} != set(members):
                raise ValueError("manifest member mismatch")
            for entry in files:
                name = entry["path"]
                member = PurePosixPath(name)
                if member.is_absolute() or "\\" in name or ":" in name or ".." in member.parts:
                    raise ValueError("unsafe member")
                h = hashlib.sha256()
                actual_size = 0
                with z.open(name) as f:
                    for block in iter(lambda:f.read(CHUNK),b""):
                        h.update(block);actual_size+=len(block)
                if actual_size != entry["bytes"] or h.hexdigest() != entry["sha256"]:
                    raise ValueError("member checksum mismatch")
                count += 1
    except (KeyError,ValueError,TypeError,zipfile.BadZipFile,OSError):
        return {"valid":False,"sha256":digest,"bytes":size,"files":count}
    return {"valid":True,"sha256":digest,"bytes":size,"files":count}
