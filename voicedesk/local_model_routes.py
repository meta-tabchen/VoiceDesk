"""Optional on-demand CPU-only local LLM. No private input is sent on start."""
import local_settings as machine
from pathlib import Path
import json,os,subprocess,threading,ipaddress
import httpx,psutil
from fastapi import APIRouter,Depends,HTTPException
from pydantic import BaseModel
from insights_routes import local_only

ROOT=Path(__file__).resolve().parents[1]
MODEL_NAME="voicedesk-qwen35-4b"
FILE="Qwen3.5-4B-Q4_K_M.gguf"
SHA="217002fa8008ef4fc6d548353a3aebef055a96e6ff8e0e2c0953ef8254a89c14"
SIZE=3032091584
PORT=18768
BASE=f"http://127.0.0.1:{PORT}/v1"

class LocalModel:
    def __init__(self,root=ROOT,port=PORT):
        self.root=Path(root)
        self.store=machine.MODELS/"local-llm"
        self.model=self.store/FILE
        self.marker=self.store/"verified.json"
        self.exe=machine.MODELS/"auday-runtime/runtime/llama-b10865-windows-x86_64/llama-server.exe"
        self.pid=self.root/"data"/"server.pid"
        self.port=port
        self.base=f"http://127.0.0.1:{port}/v1"
        self.lock=threading.Lock()

    def verified(self):
        if not (self.model.is_file() and self.marker.is_file()):return False
        try:
            marker=json.loads(self.marker.read_text(encoding="utf-8-sig"))
            return marker.get("sha256")==SHA and marker.get("bytes")==SIZE and self.model.stat().st_size==SIZE
        except (OSError,ValueError):return False

    def process(self):
        if not self.pid.is_file():return None
        try:
            p=psutil.Process(int(self.pid.read_text().strip()))
            if Path(p.exe()).resolve()!=self.exe.resolve():return None
            args=p.cmdline()
            if str(self.model.resolve()) not in args:return None
            if "--port" not in args or args[args.index("--port")+1]!=str(self.port):return None
            if "--host" not in args or args[args.index("--host")+1]!="127.0.0.1":return None
            return p if p.is_running() else None
        except (OSError,ValueError,psutil.Error,IndexError):return None

    def downloading(self):
        marker=self.root/"local-llm-download.pid"
        if not marker.is_file():return False
        try:
            p=psutil.Process(int(marker.read_text().strip()))
            return p.is_running() and any(Path(a).name=="stage-local-llm.py" for a in p.cmdline())
        except (OSError,ValueError,psutil.Error):return False

    def occupied(self):
        return any(c.status=="LISTEN" and c.laddr and c.laddr.port==self.port
                   for c in psutil.net_connections(kind="tcp"))

    def ready_http(self):
        try:
            with httpx.Client(trust_env=False,follow_redirects=False,timeout=2) as client:
                r=client.get(self.base+"/models")
                return r.status_code==200 and any(x.get("id")==MODEL_NAME for x in r.json().get("data",[]))
        except (httpx.HTTPError,ValueError):return False

    def status(self):
        verified=self.verified()
        partial=self.store/(FILE+".partial")
        downloaded=self.model.stat().st_size if self.model.is_file() else partial.stat().st_size if partial.is_file() else 0
        p=self.process()
        if p:state="running" if self.ready_http() else "starting"
        elif self.occupied():state="unavailable"
        elif verified and self.exe.is_file():state="ready"
        else:state="downloading" if self.downloading() and downloaded<SIZE else "unavailable"
        return {"ready":verified and self.exe.is_file(),"state":state,
                "downloaded_bytes":min(downloaded,SIZE),"total_bytes":SIZE,
                "model":MODEL_NAME,"base_url":self.base,"backend":"cpu",
                "local_only":True,"model_verified":verified}

    def start(self,confirmed):
        if not confirmed:raise HTTPException(400,"请确认启动本机CPU模型")
        with self.lock:
            if self.process():return self.status()
            if not self.verified() or not self.exe.is_file():raise HTTPException(409,"本机模型权重尚未完成校验")
            if self.occupied():raise HTTPException(409,"本机端口已占用，不会终止其他服务")
            cmd=[str(self.exe),"-m",str(self.model.resolve()),"-t","3","-tb","3","-c","8192","-ngl","0",
                 "-np","1","--host","127.0.0.1","--port",str(self.port),"-a",MODEL_NAME,
                 "--jinja","--chat-template-kwargs",'{"enable_thinking":false}',"--reasoning-budget","0",
                 "--no-webui","--log-disable"]
            p=subprocess.Popen(cmd,cwd=self.root,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)|getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0))
            self.pid.write_text(str(p.pid),encoding="utf-8")
            return {"ready":True,"state":"starting","downloaded_bytes":SIZE,"total_bytes":SIZE,
                    "model":MODEL_NAME,"base_url":self.base,"backend":"cpu","local_only":True,"model_verified":True}

    def stop(self,confirmed):
        if not confirmed:raise HTTPException(400,"请确认停止本机CPU模型")
        with self.lock:
            p=self.process()
            if p:
                try:p.terminate();p.wait(timeout=10)
                except psutil.TimeoutExpired:raise HTTPException(409,"本机模型仍在停止，请稍后刷新") from None
                except psutil.NoSuchProcess:pass
            # Unknown PID/other services never terminated, and stale PID is harmless.
            return self.status()

class Confirm(BaseModel):
    confirmed:bool=False

def create_router(engine,guard=local_only):
    router=APIRouter(prefix="/api/local-model",dependencies=[Depends(guard)])
    @router.get("/status")
    def model_status():return engine.status()
    @router.post("/start")
    def model_start(body:Confirm):return engine.start(body.confirmed)
    @router.post("/stop")
    def model_stop(body:Confirm):return engine.stop(body.confirmed)
    return router

router=create_router(LocalModel())
