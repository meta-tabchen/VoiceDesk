"""Auday's MIT Windows client, invoked through its supported CLI."""
import local_settings as machine
from pathlib import Path
import json, os, subprocess, threading
from datetime import datetime
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

ROOT=Path(__file__).resolve().parents[1]
HOME=ROOT/"data"/"auday"
HOME.mkdir(parents=True,exist_ok=True)
CLI=machine.CLI
PY=machine.SYNC_PY
FAST_SYNC=ROOT/"voicedesk"/"auday_sync_fast.py"
router=APIRouter(prefix="/api/auday")
env=dict(os.environ,USERPROFILE=str(ROOT/"data"/"sync-user"),LOCALAPPDATA=str(ROOT/"data"/"sync-user"/"Local"),AUDAY_RUNTIME_ROOT=str(ROOT/"models"/"auday-runtime"),AUDAY_HOME=str(HOME),PYTHONUTF8="1",PYTHONIOENCODING="utf-8",
         UV_CACHE_DIR=str(ROOT/"data"/"cache"),TEMP=str(ROOT/"tmp"),TMP=str(ROOT/"tmp"))
(ROOT/"tmp").mkdir(exist_ok=True)
flags=getattr(subprocess,"CREATE_NO_WINDOW",0)

def run_cli(*args, timeout=180, script=CLI, low_priority=False):
    command=[str(PY),str(script),"--home",str(HOME),*args]
    if not PY.is_file() or not script.is_file():
        raise HTTPException(503,"官方同步客户端尚未准备")
    try:
        p=subprocess.run(command,env=env,encoding="utf-8",errors="replace",
                         stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,creationflags=flags|(getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0) if low_priority else 0))
    except subprocess.TimeoutExpired:
        raise HTTPException(504,"同步客户端本轮超时；不会自动重试")
    try:
        obj=json.loads(p.stdout)
    except ValueError:
        raise HTTPException(502,"官方客户端未返回有效 JSON")
    if p.returncode!=0:
        raise HTTPException(409,obj)
    return obj

@router.get("/status")
def status():
    info=run_cli("status",timeout=20)
    return {"paired":(HOME/"default"/"connection.json").is_file(),"status":info}

@router.get("/discover")
def discover():
    return run_cli("discover",timeout=30)

class Pair(BaseModel):
    service:str|None=None
    host:str|None=None
    port:int|None=None

@router.post("/pair")
def pair(v:Pair):
    if v.service:
        return run_cli("pair-window","--service",v.service)
    if v.host and v.port and 1<=v.port<=65535:
        return run_cli("pair-window","--host",v.host,"--port",str(v.port))
    raise HTTPException(400,"请选择发现的设备，或输入 iPhone 所显示的主机和端口。")

_sync_lock=threading.Lock()
_sync_state={"state":"idle"}
SUMMARY=ROOT/"data"/"sync-summary.json"
if SUMMARY.exists():
    summary=json.loads(SUMMARY.read_text(encoding="utf-8-sig"))
    if summary.get("complete") is True and summary.get("audioMode")=="all":
        _sync_state={"state":"completed","result":{"complete":True,"audioMode":"all",
                     "completedAt":summary.get("completedAt"),"officialComplete":summary.get("officialComplete",True),"verified":summary.get("verified"),"recordCount":summary.get("recordCount"),
                     "assetCount":summary.get("assetCount"),"audio":{k:summary.get(k) for k in
                     ("requested","downloaded","cached","remaining","bytesDownloaded")}}}

def persist_complete_sync(result):
    if result.get("complete") is not True or result.get("audioMode")!="all":return
    audio=result.get("audio") or {}
    if audio.get("remaining") not in (0,None):return
    prior={"complete":True,"audioMode":"all","recordCount":result.get("recordCount"),"assetCount":result.get("assetCount"),"completedAt":result.get("completedAt") or datetime.now().astimezone().isoformat()}
    prior.update({k:audio.get(k) for k in ("requested","downloaded","cached","remaining","bytesDownloaded")})
    temporary=SUMMARY.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(prior,ensure_ascii=False,indent=2),encoding="utf-8")
    os.replace(temporary,SUMMARY)


_retention_guard=threading.Lock()


def refresh_retention():
    from retention_archive import side_path,apply_snapshot,mark_ready,generation
    source=HOME/"default"/"library.sqlite";target=side_path(source)
    if not target.exists() or generation(target) is None:return
    with _retention_guard:
        apply_snapshot(source,target,refresh_assets=True)
        mark_ready(source,target)


def warm_archive_metadata():
    """Prepare the read-only snapshot's small derived index after a successful sync."""
    try:
        refresh_retention()
        from parity_routes import warm_metadata_cache, ARCHIVE_DB
        warm_metadata_cache(ARCHIVE_DB)
    except Exception as exc:
        # Sync itself has succeeded; a failed derived cache can rebuild on first access.
        import logging
        logging.getLogger("uvicorn.error").warning("Snapshot metadata cache warmup failed (%s)",type(exc).__name__)


_mirror_guard=threading.Lock()
_mirror_state={"state":"idle","generation":0}


def refresh_mirror_async():
    # One background publisher. If a new snapshot arrives during export, refresh
    # that generation afterward. Network transfer never waits for the mirror.
    with _mirror_guard:
        _mirror_state["generation"]+=1
        if _mirror_state["state"]=="running":return
        _mirror_state["state"]="running"
    def work():
        while True:
            with _mirror_guard:g=_mirror_state["generation"]
            try:
                from parity_routes import select_archive_db,is_retained_archive
                archive=select_archive_db()
                if is_retained_archive(archive):
                    refresh_retention()
                    # Bound each batch, update changed days only. The old official mirror is never deleted.
                    command=[str(ROOT/".venv/Scripts/python.exe"),str(ROOT/"voicedesk"/"export_retained_markdown.py"),"--db",str(archive),"--root",str(ROOT/"data/retained-markdown"),"--limit","32"]
                    while True:
                        p=subprocess.run(command,env=env,encoding="utf-8",stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=3600,creationflags=flags|getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0))
                        if p.returncode:raise RuntimeError("retained Markdown export failed")
                        result=json.loads(p.stdout)
                        with _mirror_guard:_mirror_state.update(mode="retained_daily_incremental",remaining=result.get("remaining"))
                        if not result.get("remaining"):break
                        if not result.get("written"):break
                    state="completed" if result.get("remaining")==0 else "pending"
                else:
                    result=run_cli("--mode","export-only",script=FAST_SYNC,timeout=21600,low_priority=True)
                    state="completed" if result.get("ok") is True else "failed"
            except Exception:state="failed"
            with _mirror_guard:
                if g==_mirror_state["generation"]:
                    _mirror_state["state"]=state
                    break
    threading.Thread(target=work,daemon=True).start()


class SyncRequest(BaseModel):
    audio:str="on-demand"
    mode:str="incremental"

@router.post("/sync")
def sync(req:SyncRequest):
    if req.audio not in ("all","on-demand") or req.mode not in ("incremental","full","resume-audio") or (req.mode=="resume-audio" and req.audio!="all"):
        raise HTTPException(400,"无效同步选项")
    if not (HOME/"default"/"connection.json").is_file():
        raise HTTPException(409,"先完成 iPhone 配对")
    if not _sync_lock.acquire(blocking=False):
        raise HTTPException(409,"已有同步任务")
    _sync_state.clear(); _sync_state.update(state="running")
    def task():
        result=None
        try:
            result=run_cli("--mode",req.mode,"--audio",req.audio,script=FAST_SYNC,timeout=21600)
            _sync_state.update(state="completed" if result.get("complete") is True else "partial",result=result)
            if result.get("complete") is True:
                persist_complete_sync(result)
                threading.Thread(target=warm_archive_metadata,daemon=True).start()
                refresh_mirror_async()
        except Exception as e:
            _sync_state.update(state="failed",error=str(e))
        finally:
            _sync_lock.release()
        if result and result.get("complete") is True and result.get("audioMode")=="all" and AUTO.enabled():_post_verified()
    threading.Thread(target=task,daemon=True).start()
    return {"state":"running"}

@router.get("/sync")
def sync_status():
    return {**_sync_state,"libraryMirror":dict(_mirror_state)}

from auday_auto_sync import AutoSync, read_local_state


_processing_guard=threading.Lock()
_processing_state={"state":"idle"}


def _post_verified():
    if _sync_lock.locked() or not _processing_guard.acquire(blocking=False):return
    def work():
        try:
            from post_sync_history import prepare_and_resume
            result=prepare_and_resume(ROOT)
            _processing_state.clear();_processing_state.update(result or {"state":"complete"})
            from voice_release import current
            history=ROOT/"data/history.sqlite"
            if current(history):
                if result and result.get('state')=='complete':
                    from voice_incremental import refresh
                    _processing_state['speaker_release']=refresh(history)
                    from voice_refresh import schedule
                    schedule()
                return
            if result and result.get("state")=="complete":
                from voice_refresh import schedule
                schedule()
            from b6_source_worker import kick as kick_source_cpu,status as source_cpu_status
            if kick_source_cpu(ROOT/"data/history.sqlite"):
                _processing_state["identity_b6_queue"]=source_cpu_status(ROOT/"data/history.sqlite")
                if result and result.get("state")=="waiting_idle" and result.get("task_state")=="running":
                    from b6_prefetch import kick as kick_b6_prefetch
                    kick_b6_prefetch(ROOT/"data/history.sqlite")
                return
            if result and result.get("state")=="waiting_idle" and result.get("task_state")=="running":
                from b6_prefetch import kick as kick_b6_prefetch
                kick_b6_prefetch(ROOT/"data/history.sqlite")
            if result and result.get("state")=="complete":
                # Newly completed local evidence may create a new inactive named
                # proposal. Existing active overlay stays intact; no automatic enable.
                from identity_overlay_routes import prepare_if_changed
                try:
                    identity_state=prepare_if_changed(ROOT/"data/history.sqlite")
                    if identity_state is not None:_processing_state['identity_b6_queue']=identity_state
                except ValueError:pass  # stale/concurrent proposal retries on next safe tick

        except Exception as e:
            _processing_state.clear();_processing_state.update(state="pending",detail=type(e).__name__)
        finally:_processing_guard.release()
    threading.Thread(target=work,daemon=True,name="voicedesk-auto-history").start()


AUTO=AutoSync(ROOT,run_cli,lambda mode:sync(SyncRequest(audio="all",mode=mode)),_sync_lock.locked,
              lambda:read_local_state(ROOT),after_verified=_post_verified)


def start_auto_sync():AUTO.start()

class AutoSyncConfig(BaseModel):
    enabled:bool

@router.get("/auto-sync")
def auto_sync_status():
    processing=dict(_processing_state)
    try:
        from b6_source_worker import status as source_cpu_status,queue_path
        p=ROOT/'data/b6-runtime.json';r=json.loads(p.read_text('utf-8-sig')) if p.is_file() else {}
        if r.get('source_cpu_enabled') is True:processing['identity_b6_queue']=source_cpu_status(ROOT/'data/history.sqlite')
    except (OSError,ValueError):pass
    return {**AUTO.status(),"processing":processing}

@router.post("/auto-sync")
def configure_auto_sync(config:AutoSyncConfig):
    if config.enabled and not (CLI.is_file() and PY.is_file()):
        raise HTTPException(503,"请先在本机配置中检查同步脚本和 Python")
    result=AUTO.configure(config.enabled)
    if config.enabled:AUTO.start()
    return result


@router.get("/search")
def search(q:str="",kind:str|None=None,date:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=0,mode:str="keyword"):
    from parity_routes import ARCHIVE_DB,is_retained_archive,records_page
    if mode=="keyword" and is_retained_archive(ARCHIVE_DB):
        return records_page(ARCHIVE_DB,day=date,kind=kind,q=q,limit=limit,offset=offset)
    args=["search",q,"--limit",str(limit),"--offset",str(offset),"--mode",mode]
    if kind:args+=["--kind",kind]
    if date:args+=["--date",date]
    return run_cli(*args)

@router.get("/read")
def read(id:str):
    from parity_routes import ARCHIVE_DB,is_retained_archive,read_record
    if is_retained_archive(ARCHIVE_DB):return read_record(ARCHIVE_DB,id)
    return run_cli("read","--",id)

@router.get("/assets")
def assets(limit:int=Query(50,ge=1,le=100),offset:int=0):
    return run_cli("assets","--limit",str(limit),"--offset",str(offset))

@router.get("/index-status")
def index_status():
    return run_cli("index-status")

@router.get("/play")
def play(id:str):
    # Explicit user play action; upstream verifies scope, byte count and hashes.
    r=run_cli("audio",id,timeout=3600)
    target=Path(r["path"]).resolve()
    if not target.is_relative_to(HOME.resolve()) or not target.is_file():
        raise HTTPException(502,"官方客户端返回的文件不在本项目档案目录")
    from audio_playback import browser_audio
    mime=r.get("asset",{}).get("mime","application/octet-stream")
    path,converted_mime=browser_audio(target,r.get("asset",{}).get("sha256"))
    return FileResponse(path,media_type=converted_mime or mime)
