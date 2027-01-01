"""Local desktop export jobs; never expose these through the LAN ASR gateway."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from archive_export import (ExportRequest, ExportError, PROFILE, HISTORY_DB, EXPORT_ROOT,
                            make_export, utc_now, verify_export)

router = APIRouter(prefix="/api/export")
ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")


class ExportStore:
    def __init__(self, *, output=EXPORT_ROOT, profile=PROFILE, history_db=HISTORY_DB):
        self.output = Path(output)
        self.profile = Path(profile)
        self.history_db = Path(history_db)
        self.lock = threading.RLock()
        self.active = set()
        self.executor = ThreadPoolExecutor(max_workers=1,thread_name_prefix="local-export")

    def path(self, id, ending):
        if not isinstance(id,str) or not ID_PATTERN.fullmatch(id):
            raise HTTPException(404,"导出任务不存在")
        candidate = self.output / (id + ending)
        resolved_root = self.output.resolve()
        if (resolved_root.parent != self.output.parent.resolve()
            or (self.output.absolute() == EXPORT_ROOT.absolute()
                and not resolved_root.is_relative_to(EXPORT_ROOT.parents[1].resolve()))
            or candidate.resolve().parent != resolved_root):
            raise HTTPException(404,"导出文件不在本机目录")
        return candidate

    def write(self, job):
        self.output.mkdir(parents=True,exist_ok=True)
        target = self.path(job["id"],".job.json")
        temp = self.path(job["id"],"." + uuid.uuid4().hex + ".tmp")
        try:
            with temp.open("x",encoding="utf-8") as f:
                json.dump(job,f,ensure_ascii=False,separators=(",",":"))
                f.flush()
                os.fsync(f.fileno())
            temp.replace(target)
        finally:
            if temp.exists():
                temp.unlink()

    def get(self, id):
        target = self.path(id,".job.json")
        with self.lock:
            try:
                job = json.loads(target.read_text(encoding="utf-8"))
            except (FileNotFoundError,ValueError,OSError):
                raise HTTPException(404,"导出任务不存在")
            if job.get("id")!=id:
                raise HTTPException(404,"导出任务不存在")
            if job.get("status") in ("queued","running") and id not in self.active:
                job = {**job,"status":"failed","error":{"code":"interrupted","message":"上次导出未完成，请重新创建任务"}}
        return job

    def list(self):
        if not self.output.is_dir():
            return []
        jobs = []
        with self.lock:
            for target in self.output.glob("*.job.json"):
                id = target.name.removesuffix(".job.json")
                if not ID_PATTERN.fullmatch(id):
                    continue
                try:
                    jobs.append(self.get(id))
                except HTTPException:
                    continue
        return sorted(jobs,key=lambda j:j.get("createdAt",""),reverse=True)

    def submit(self, body):
        id = uuid.uuid4().hex
        job = {"id":id,"status":"queued","createdAt":utc_now()}
        # Status metadata contains no text or recording IDs; the private selection
        # is saved only inside the explicitly requested local ZIP manifest.
        with self.lock:
            self.active.add(id)
            try:
                self.write(job)
                self.executor.submit(self.worker,dict(job),body)
            except BaseException:
                self.active.discard(id)
                raise
        return job

    def worker(self,job,body):
        id = job["id"]
        try:
            with self.lock:
                job.update(status="running",startedAt=utc_now())
                self.write(job)
            result = make_export(body,self.path(id,".zip"),profile=self.profile,history_db=self.history_db)
            job.update(status="complete",finishedAt=utc_now(),**result)
        except ExportError as exc:
            job.update(status="failed",finishedAt=utc_now(),error={"code":exc.code,"message":exc.message})
        except (OSError,ValueError,TypeError,KeyError):
            job.update(status="failed",finishedAt=utc_now(),error={
                "code":"archive_unavailable","message":"本地档案无法完整导出，请检查同步状态与磁盘空间"})
        except Exception:
            # Avoid logging source record contents, SQL parameters or file paths.
            logging.getLogger(__name__).warning("Local export failed")
            job.update(status="failed",finishedAt=utc_now(),error={
                "code":"export_failed","message":"导出未完成，请重试"})
        finally:
            with self.lock:
                try:
                    self.write(job)
                except OSError:
                    logging.getLogger(__name__).warning("Unable to publish local export job state")
                finally:
                    self.active.discard(id)

    def artifact(self,id,check_size=True):
        job = self.get(id)
        if job["status"]!="complete":
            raise HTTPException(409,"导出文件尚不可用")
        path = self.path(id,".zip")
        if not path.is_file():
            raise HTTPException(404,"导出文件已不存在")
        if check_size and path.stat().st_size!=job["bytes"]:
            raise HTTPException(409,"导出文件大小已改变，请校验或重新导出")
        return job,path


STORE = ExportStore()


def local_origin(request: Request):
    """Same-origin desktop access; block browser cross-origin export attempts."""
    if request.client is not None and request.client.host not in ("127.0.0.1","::1","localhost"):
        raise HTTPException(403,"导出仅可在本机工作台使用")
    host = request.headers.get("host","")
    try:
        hostname = urlsplit("//"+host).hostname
    except ValueError:
        hostname = None
    if hostname not in ("localhost","127.0.0.1","::1"):
        raise HTTPException(403,"导出仅可在本机工作台使用")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http","https") or parsed.hostname not in ("localhost","127.0.0.1","::1"):
            raise HTTPException(403,"跨站请求不能操作本机导出")
        if parsed.netloc.lower() != host.lower():
            raise HTTPException(403,"跨站请求不能操作本机导出")


@router.post("/jobs",status_code=202)
def create_export(body: ExportRequest, request: Request):
    local_origin(request)
    return STORE.submit(body)


@router.get("/jobs")
def list_exports(request: Request):
    local_origin(request)
    return {"jobs":STORE.list()}


@router.get("/jobs/{id}")
def get_export(id: str, request: Request):
    local_origin(request)
    return STORE.get(id)


@router.get("/jobs/{id}/download")
def download_export(id: str, request: Request):
    local_origin(request)
    job,path = STORE.artifact(id)
    return FileResponse(path,filename=id+".zip",media_type="application/zip",
                        headers={"X-Content-SHA256":job["sha256"],"Cache-Control":"no-store"})


@router.post("/jobs/{id}/verify")
def verify_job(id: str, request: Request):
    local_origin(request)
    job,path = STORE.artifact(id,check_size=False)
    return verify_export(path,job["sha256"],job["bytes"])
