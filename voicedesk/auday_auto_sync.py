"""Local-only watcher for the already paired iPhone's Workflow Link service."""
from pathlib import Path
from datetime import datetime
import json
import sqlite3
import threading
import time


class AutoSync:
    def __init__(self, root, run_cli, start_sync, busy, local_state, after_verified=lambda:None, interval=15):
        self.root=Path(root);self.config=self.root/"data"/"auday-auto-sync.json"
        self.connection=self.root/"data"/"auday"/"default"/"connection.json"
        self.run_cli=run_cli;self.start_sync=start_sync;self.busy=busy;self.local_state=local_state;self.after_verified=after_verified
        self.interval=interval;self.guard=threading.Lock();self.stop=threading.Event();self.thread=None
        self.state={"state":"idle","checkedAt":None};self.present=False;self.reconnected=False;self.last_key=None;self.attempts=0;self.next_try=0;self.last_processing=-60
    def enabled(self):
        try:return json.loads(self.config.read_text(encoding="utf-8-sig")).get("enabled") is True
        except FileNotFoundError:return False
    def configure(self, enabled):
        self.config.parent.mkdir(parents=True,exist_ok=True)
        with self.guard:
            p=self.config.with_suffix(".json.tmp");p.write_text(json.dumps({"enabled":bool(enabled)}),encoding="utf-8");p.replace(self.config)
            self.attempts=0;self.next_try=0
        return self.status()
    def status(self):
        with self.guard:return {"enabled":self.enabled(),**self.state}
    def publish(self,state,detail):
        with self.guard:self.state={"state":state,"detail":detail,"checkedAt":datetime.now().astimezone().isoformat()}
    def tick(self, now=None):
        now=time.monotonic() if now is None else now
        if not self.enabled():
            self.present=False;self.reconnected=False;self.last_key=None;self.attempts=0;self.next_try=0
            self.publish("paused","自动同步已暂停；正在运行的任务不受影响");return
        if self.busy():self.publish("syncing","正在同步；不会另起重复任务");return
        if not self.connection.exists():self.publish("unpaired","请先配对 iPhone");return
        saved=json.loads(self.connection.read_text(encoding="utf-8-sig"));service=saved.get("service")
        if not isinstance(service,str) or not service:
            self.publish("unpaired_service","请先通过已配对的局域网设备启用自动发现");return
        found=self.run_cli("discover",timeout=15).get("services",[])
        names={x if isinstance(x,str) else x.get("service") for x in found if isinstance(x,(str,dict))}
        if service not in names:
            self.present=False;self.reconnected=False;self.last_key=None;self.attempts=0;self.next_try=0
            self.publish("waiting","等待已配对 iPhone 开启接入")
            # The phone can be closed once raw audio is saved; local processing still proceeds.
            if now-self.last_processing>=60:
                self.last_processing=now;local=self.local_state()
                if local.get("snapshot") and local.get("assetCount",0)>0 and local.get("verified")==local.get("assetCount"):self.after_verified()
            return
        self.present=True
        if now<self.next_try:self.publish("waiting_retry","等待下一次安全重试");return
        try:phone=self.run_cli("status","--live",timeout=25).get("phone",{})
        except Exception:
            if self.reconnected:
                self.next_try=now+60;self.publish("waiting_retry","已配对设备暂时不可达");return
            self.reconnected=True
            try:
                self.run_cli("reconnect","--service",service,timeout=30)
                phone=self.run_cli("status","--live",timeout=25).get("phone",{})
            except Exception:
                self.next_try=now+60;self.publish("waiting_retry","设备还未完成认证连接");return
        if not isinstance(phone,dict) or phone.get("access")!="text-and-audio-read-only":self.publish("scope_wait","仅在 iPhone 授权文字与音频后自动同步原音");return
        remote=phone.get("snapshot");local=self.local_state();key=remote or "preparing"
        same=bool(remote and remote==local.get("snapshot"))
        verified=same and local.get("verified")==local.get("assetCount")
        stale=phone.get("snapshotCurrent") is False
        if verified and not stale:
            self.publish("up_to_date","当前手机快照已完整同步");self.attempts=0;self.next_try=0
            if now-self.last_processing>=60:
                self.last_processing=now;self.after_verified()
            return
        if key!=self.last_key:self.attempts=0;self.last_key=key
        if self.attempts>=3:self.publish("retry_exhausted","本次接入已尝试三次，重新开启接入后可续传");return
        # A retained phone snapshot can have the same ID while newer recordings
        # are waiting for prepareSnapshot. Only resume missing files; otherwise
        # request a fresh snapshot when the phone explicitly reports staleness.
        mode="resume-audio" if same and not verified else "incremental"
        self.attempts+=1;self.next_try=now+60
        self.start_sync(mode);self.publish("syncing","发现已配对 iPhone，自动同步全部授权原音")
    def run(self):
        if self.stop.wait(20):return
        while not self.stop.is_set():
            try:self.tick()
            except Exception:self.publish("waiting_retry","暂时无法检查，稍后自动重试")
            self.stop.wait(self.interval)
    def start(self):
        if self.thread and self.thread.is_alive():return
        self.thread=threading.Thread(target=self.run,name="voicedesk-auday-auto-sync",daemon=True);self.thread.start()


def read_local_state(root):
    from parity_routes import cached_audio_files
    db=Path(root)/"data"/"auday"/"default"/"library.sqlite"
    if not db.is_file():return {"snapshot":None,"assetCount":0,"verified":0}
    with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as c:
        m={k:json.loads(v) for k,v in c.execute("SELECT key,value FROM metadata WHERE key IN ('snapshot','assetCount')")}
    return {"snapshot":m.get("snapshot"),"assetCount":m.get("assetCount"),"verified":len(cached_audio_files(db))}
