"""VoiceDesk audio-first sync: use the vendor protocol and SQLite transaction,
without blocking raw audio on export of tens of thousands of Markdown files.
The optional readable file mirror is explicitly deferred; the existing mirror is preserved.
"""
import local_settings as machine
import argparse
import json
import sys
import time
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

VENDOR = machine.CLI.parent
sys.path.insert(0, str(VENDOR))
from auday import Auday
import audio_stream
from sync_choices import _preview
from progress import report
import data_root


def sync_audio_first(app, mode="incremental", audio="all"):
    if mode not in ("incremental", "full") or audio not in ("all", "on-demand"):
        raise ValueError("invalid_sync_options")
    with app.operation_lock:
        started = time.perf_counter()
        status = app.prepared_status()
        capabilities = status.get("capabilities", {})
        selection = audio if status.get("access") == "text-and-audio-read-only" else "text"
        verified, assets, plan = {}, None, None
        if selection == "all":
            assets, plan = _preview(app, status, verified)
            if plan["diskSpaceSufficient"] is False:
                raise ValueError("insufficient_disk_space")
        preview_done = time.perf_counter()
        negotiated = all(capabilities.get(k) is True for k in ("snapshotLeases", "syncFeedback", "syncProgressV1", "syncTaskV1"))
        job = {} if negotiated else None
        with app.snapshot_access(status["snapshot"], capabilities, prepared_lease=status.get("lease"), text_sync=True, job=job):
            result = app._sync(status, mode, asset_rows=assets)
            text_done = time.perf_counter()
            if job is not None: job["result"] = "incomplete"
            summary = None
            if selection == "all":
                summary = app.audio_batch(verified=verified)
                if job is not None:
                    job["result"] = "allSaved" if summary["complete"] else "audioPartial" if summary["downloaded"] or summary["cached"] else "audioFailed"
            elif job is not None:
                job["result"] = "catalogueSaved" if selection == "on-demand" else "textComplete"
        result.update(textComplete=True, complete=summary is None or summary["complete"],
                      libraryStatus="deferred", library={"status":"deferred", "reason":"audio_first"},
                      audioMode=selection, audioDownloaded=bool(summary and summary["downloaded"]),
                      timings={"prepareSeconds":round(preview_done-started,3),
                               "transferAndCommitSeconds":round(text_done-preview_done,3),
                               "audioSeconds":round(time.perf_counter()-text_done,3), "librarySeconds":0})
        if summary is not None: result.update(audio=summary,audioPlan=plan)
        last = {k: result.get(k) for k in ("requestedMode", "effectiveMode", "fallbackReason", "downloadedRecords", "reusedRecords", "changedRecords", "deletedRecords", "libraryStatus", "timings", "syncedAt", "snapshot")}
        with app.db:
            app.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("lastSync", json.dumps(last)))
        result["lastSync"] = last
        report("Audio-first synchronization complete" if result["complete"] else "Audio transfer incomplete", force=True)
        return result


def install_transfer_telemetry(root):
    """Measure the actual stream without modifying vendor packet/lease handling."""
    summary={"verifiedFiles":0,"transferredBytes":0,"prepareSeconds":0.0,"transferSeconds":0.0,"verifySeconds":0.0}
    original=audio_stream.receive_file
    output=Path(root)/"transfer-metrics.json"
    def flush():
        data=dict(summary)
        data["payloadMBps"]=round(data["transferredBytes"]/max(data["transferSeconds"],1e-9)/1e6,3) if data["transferredBytes"] else None
        data["updatedAtEpoch"]=time.time()
        temp=output.with_suffix(".json.tmp")
        temp.write_text(json.dumps(data,indent=2),encoding="utf-8")
        os.replace(temp,output)
        return data
    def receive(*args,**kwargs):
        result=original(*args,**kwargs)
        timing=result.get("timings",{})
        summary["verifiedFiles"]+=1
        summary["transferredBytes"]+=result.get("transferredBytes",0)
        for k in ("prepareSeconds","transferSeconds","verifySeconds"):summary[k]+=timing.get(k,0)
        if summary["verifiedFiles"]%10==0 or summary["verifiedFiles"]==1:
            try:flush()
            except OSError:pass
        return result
    audio_stream.receive_file=receive
    return flush


def resume_audio(app):
    """Continue the already committed snapshot; no repeated text publication."""
    with app.operation_lock:
        metadata=app.metadata()
        if metadata.get("access")!="text-and-audio-read-only":raise ValueError("audio_access_denied")
        summary=app.audio_batch()
        return {"complete":summary["complete"],"textComplete":True,"audioMode":"all",
                "recordCount":metadata["recordCount"],"assetCount":metadata["assetCount"],
                "audio":summary,"libraryStatus":"deferred"}


def export_mirror(home):
    """Maintain optional readable files from an isolated local database snapshot.
    No phone connection and no profile-operation lock; raw sync remains available.
    """
    from managed_library import maintain_library
    source=Path(home).resolve()/"default"/"library.sqlite"
    scratch=Path(home).resolve().parent.parent/"tmp";scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="auday-md-",dir=scratch) as d:
        snapshot=Path(d)/"library.sqlite"
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst)
        return maintain_library(snapshot,source.parent/"library",progress=report)


def preserve_previous_snapshot(home):
    # Avoid losing old-only records if a new phone snapshot omits them.
    # The side store is initialized once from the approved prior/current snapshots.
    from retention_archive import side_path,apply_snapshot,mark_ready,generation,snapshot_key
    source=Path(home).resolve()/"default"/"library.sqlite"
    target=side_path(source)
    if not target.exists():return
    with closing(sqlite3.connect(target.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        ready=c.execute("SELECT value FROM metadata WHERE key='retentionReady'").fetchone()
    live=generation(target)
    if not live or ready!=("true",):raise ValueError("retention_initialization_in_progress")
    if live.get("source_snapshot")!=snapshot_key(source):
        apply_snapshot(source,target,refresh_assets=True)
        mark_ready(source,target)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--mode", choices=["incremental","full","resume-audio","export-only"], default="incremental")
    parser.add_argument("--audio", choices=["all","on-demand"], default="all")
    args = parser.parse_args()
    if args.mode=="export-only":
        print(json.dumps(export_mirror(args.home),ensure_ascii=False));return
    data_root.ensure_paired_here(args.home, "default")
    if args.mode!="resume-audio":preserve_previous_snapshot(args.home)
    app = Auday(args.home, "default")
    try:
        flush=install_transfer_telemetry(app.root)
        result = resume_audio(app) if args.mode=="resume-audio" else sync_audio_first(app, args.mode, args.audio)
        try:result["transferMetrics"]=flush()
        except OSError:pass
        print(json.dumps(result, ensure_ascii=False))
        # Partial transfers are an honest completed operation result; caller inspects complete.
    finally:
        app.close()

if __name__ == "__main__":
    try: main()
    except (ValueError, OSError) as error:
        print(json.dumps({"ok":False,"error":str(error)}));sys.exit(1)
