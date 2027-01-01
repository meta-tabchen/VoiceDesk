"""Build the immutable, verified incremental history catalogue after an Auday sync.

Only raw files already received via Auday are eligible.  Previous complete source
versions and SHA-keyed transcripts are retained.  No phone or transcript content
is read here; no worker is stopped and explicit pauses are never removed.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from pathlib import Path

from task_control import (TaskController, TaskConflict, TaskUnavailable, BF16_PROFILE,
                          NATIVE_MODEL, _atomic_json, _json, project_lock)

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_AUDIO_EXTENSIONS = {".caf", ".m4a", ".mp3", ".wav", ".aac", ".mp4", ".flac", ".ogg"}
_controllers = {}
_controller_lock = threading.Lock()


def controller_for(root):
    path = Path(root).resolve()
    with _controller_lock:
        if path not in _controllers:
            _controllers[path] = TaskController(path)
        return _controllers[path]


def _ro(path):
    return contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True,timeout=5))


def key_of(row):
    return row.get("id"), row.get("contentRevision")


def valid_descriptor(row):
    return (isinstance(row.get("id"),str) and bool(row["id"]) and
            isinstance(row.get("contentRevision"),str) and bool(row["contentRevision"]) and
            isinstance(row.get("sha256"),str) and _SHA.fullmatch(row["sha256"]) is not None and
            type(row.get("size")) is int and row["size"] > 0)


def read_current(profile):
    with _ro(profile/"library.sqlite") as c:
        c.execute("BEGIN")
        meta = {k:json.loads(v) for k,v in c.execute("SELECT key,value FROM metadata")}
        rows = [json.loads(x[0]) for x in c.execute("SELECT body FROM assets ORDER BY id")]
        count = c.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    if meta.get("access") != "text-and-audio-read-only" or not meta.get("snapshot"):
        raise ValueError("audio snapshot not ready")
    if meta.get("assetCount") != len(rows) or meta.get("recordCount") != count:
        raise ValueError("catalogue still changing")
    if len(set(key_of(r) for r in rows)) != len(rows):
        raise ValueError("duplicate source key")
    if not rows or not all(valid_descriptor(r) for r in rows):
        return meta, rows, None
    fingerprint = hashlib.sha256(json.dumps([meta["sourceDeviceID"],meta["snapshot"],
        sorted((r["id"],r["contentRevision"],r["sha256"],r["size"]) for r in rows)],
        ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    return meta, rows, fingerprint


def _receipts(audio_root):
    """Index local sidecars once. Stale revisions may remain without invalidating current ones."""
    paths = list(audio_root.iterdir())
    media = {}
    for p in paths:
        if p.suffix.lower() in _AUDIO_EXTENSIONS and p.is_file() and p.resolve().is_relative_to(audio_root.resolve()):
            media.setdefault(p.stem,[]).append(p)
    receipts={}
    for side in paths:
        if not side.name.endswith(".asset.json") or not side.is_file() or not side.resolve().is_relative_to(audio_root.resolve()):
            continue
        try:
            row = json.loads(side.read_text(encoding="utf-8-sig"))
            candidates=media.get(side.name.removesuffix(".asset.json"),[])
            if valid_descriptor(row) and len(candidates)==1 and candidates[0].stat().st_size==row["size"]:
                receipts.setdefault(key_of(row),[]).append((row, side, candidates[0]))
        except (OSError,ValueError,TypeError):
            continue
    return receipts


def _file_signature(side,path):
    a,b=side.stat(),path.stat()
    return [a.st_size,a.st_mtime_ns,b.st_size,b.st_mtime_ns]


def _digest(path):
    with path.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()


def _duration(row):
    try:
        value = float(row.get("duration") or 0)
        if math.isfinite(value) and value>0:return value
    except (TypeError,ValueError):pass
    try:
        end=max(float(x["fileEnd"]) for x in row.get("timeline",[]))
        if math.isfinite(end) and end>0:return end
    except (ValueError,TypeError,KeyError):pass
    raise ValueError("missing duration for verified recording")


def _verified_entry(expected, receipts, audio_root, previous=None):
    matches = [(m,s,p) for m,s,p in receipts.get(key_of(expected),[])
               if m["sha256"]==expected["sha256"] and (expected.get("size") is None or m["size"]==expected["size"])]
    if len(matches)!=1:
        return None
    row, side, path=matches[0]
    signature=_file_signature(side,path)
    prior=previous or {}
    same=(prior.get("sha256")==row["sha256"] and prior.get("size")==row["size"] and
          prior.get("receipt")==side.name and prior.get("file")==path.name and prior.get("verified_signature")==signature)
    if not same and _digest(path)!=row["sha256"]:
        return None
    # Do not bless content replaced while hashing.
    if _file_signature(side,path)!=signature:
        return None
    return {"id":row["id"],"contentRevision":row["contentRevision"],"sha256":row["sha256"],
            "size":row["size"],"duration":_duration(expected if expected.get("duration") else row),
            "receipt":side.name,"file":path.name,"verified_signature":signature}


def build_plan(root, previous, meta, rows, fingerprint):
    """Return plan and integrity marker; no writes, user content or names."""
    data=root/"data"; audio=data/"auday"/"default"/"audio"
    receipts=_receipts(audio)
    old={key_of(r):r for r in previous.get("verified_assets",[])}
    current={key_of(r):r for r in rows}
    with _ro(data/"history.sqlite") as c:
        history=list(c.execute("SELECT asset,revision,sha,state,duration FROM sources"))
        completed_sha={sha:float(duration) for _,_,sha,state,duration in history if state=='complete' and duration is not None}
    expected=dict(old)
    for aid,rev,sha,state,duration in history:
        k=(aid,rev)
        if k not in expected:
            expected[k]={"id":aid,"contentRevision":rev,"sha256":sha,"duration":duration}
        elif expected[k]["sha256"]!=sha:
            raise ValueError("history source identity conflict")
    for k,r in current.items():
        if k in expected and expected[k]["sha256"]!=r["sha256"]:
            raise ValueError("current source identity conflict")
        expected[k]=r
    completed_keys={(aid,rev) for aid,rev,sha,state,duration in history if state=='complete' and duration is not None}
    all_entries={}; retain_missing=set(); verified_bytes=0; current_verified=0
    # New snapshot is independently verified; previous exact receipts can be reused
    # by exact stat/signature, while the worker still rehashes each source before use.
    for k,r in expected.items():
        entry=_verified_entry(r,receipts,audio,old.get(k))
        if entry is None:
            if k not in current and k in completed_keys:
                retain_missing.add(k);continue
            raise ValueError("verified source file missing or mismatched")
        all_entries[k]=entry
        if k in current:
            current_verified+=1; verified_bytes+=entry["size"]
    if current_verified!=len(rows):raise ValueError("current catalogue incomplete")
    seconds={}
    for r in all_entries.values():
        sha=r["sha256"];seconds[sha]=max(seconds.get(sha,0),r["duration"])
    for sha,duration in completed_sha.items():
        if math.isfinite(duration) and duration>0:seconds[sha]=duration
    entries=sorted(all_entries.values(),key=lambda r:(r["id"],r["contentRevision"]))
    plan=dict(previous, execution_profile=BF16_PROFILE, assetCount=len(expected),
              estimatedSeconds=sum(seconds.values()), verified_assets=entries, catalog_fingerprint=fingerprint,
              catalog_unique_sha=len(seconds), current_asset_count=len(rows), retained_asset_count=len(expected)-len(rows),
              retained_complete_without_audio=len(retain_missing), current_verified_bytes=verified_bytes)
    marker={"verified_all":True,"missing":0,"verified":len(rows),"assetCount":len(rows),
            "recordCount":meta["recordCount"],"verified_bytes":verified_bytes,
            "retained_verified":len(entries)-len(rows),"catalog_fingerprint":fingerprint,"at":time.time()}
    return plan,marker


def prepare_and_resume(root, controller=None):
    """Refresh a frozen all-verified plan and auto-launch the existing BF16 worker.

    Safe to poll: same catalogue fingerprint skips full receipt/hash verification;
    explicit pauses, GPU holds, active workers and failures are never overridden.
    Result contains aggregate counters only. Caller should retry waiting states.
    """
    root=Path(root).resolve();data=root/"data";controller=controller or controller_for(root)
    try:
        with controller._mutex, project_lock(controller.lock_path):
            status=controller.status()
            if status["state"] not in {"complete","stopped","attention_required","paused"}:
                return {"state":"waiting_idle","task_state":status["state"]}
            if controller._benchmark_blocked():return {"state":"waiting_idle","task_state":"blocked"}
            previous=controller._plan()
            if not previous or previous["model"]!=NATIVE_MODEL or previous["chunk_seconds"]!=270:
                return {"state":"blocked","reason":"no verified canonical BF16 history plan"}
            meta, rows, fingerprint=read_current(data/"auday"/"default")
            if fingerprint is None:
                return {"state":"waiting_audio","current_assets":len(rows),"prepared":sum(valid_descriptor(x) for x in rows)}
            matching=(previous.get("catalog_fingerprint")==fingerprint and controller._archive_verified())
            if matching:
                plan=previous
            else:
                plan,marker=build_plan(root,previous,meta,rows,fingerprint)
                # Stable snapshot check after the potentially long hash pass.
                _,_,after=read_current(data/"auday"/"default")
                if after!=fingerprint:return {"state":"waiting_audio","reason":"snapshot changed during verification"}
                _atomic_json(data/"history-plan.json",plan)
                _atomic_json(data/"audio-verified.json",marker)
            result={"current_assets":len(rows),"catalog_assets":plan["assetCount"],
                    "unique_audio":plan.get("catalog_unique_sha"),"estimated_seconds":plan["estimatedSeconds"],
                    "retained_assets":plan.get("retained_asset_count"),"verified_bytes":plan.get("current_verified_bytes"),
                    "plan_refreshed":not matching}
        launch=controller.auto_resume()
        return {**result,**launch}
    except TaskConflict:
        return {"state":"waiting_idle"}
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error,TaskUnavailable):
        return {"state":"blocked","reason":"verified history catalogue or launch unavailable"}
