"""Local-only SGLang Omni MOSS adapter (opt-in after public benchmark).
Transforms official verbose_json [S01] segment text to VoiceDesk's
diarized_json contract. It does not assign named or persistent identities.
"""
from __future__ import annotations
import atexit
import io
import json
import os
import queue
from pathlib import Path
import subprocess
import threading
import math
import re
import wave
from typing import Any
import httpx

BASE_URL="http://127.0.0.1:18766"
MODEL_ID="OpenMOSS-Team/MOSS-Transcribe-Diarize"
TARGET_REV="10304d926740cf5a5cee05a268086e3265197910"
DRAFT_REV="2e3f00b0932112e4f92a4ef67a4cd60ee855056c"
DRAFT2_REV="201410d4b9c89e86d97af160658766206959ad40"
_SPEAKER=re.compile(r"^\s*\[S(\d+)\]\s*")
_UNKNOWN="未知"

def normalise(payload:dict[str,Any], duration:float)->dict[str,Any]:
    """Require timestamped segments. Missing speaker attribution stays unknown."""
    if not isinstance(payload.get("segments"),list):
        raise ValueError("SGLang MOSS response missing segments")
    segments=[]
    for row in payload["segments"]:
        start,end=float(row["start"]),float(row["end"])
        if not (math.isfinite(start) and math.isfinite(end) and -0.05<=start<=end<=duration+0.05):
            raise ValueError("SGLang MOSS segment timestamps outside audio")
        text=str(row["text"])
        prefix=_SPEAKER.match(text)
        speaker=_UNKNOWN
        if prefix:
            speaker=f"S{int(prefix.group(1)):02d}"
            text=text[prefix.end():]
        else:
            # Forward-compatible: a future serializer might expose a speaker field.
            value=row.get("speaker")
            if isinstance(value,str) and re.fullmatch(r"S\d+",value):
                speaker=f"S{int(value[1:]):02d}"
            elif isinstance(value,int) and value>=0:
                speaker=f"S{value:02d}"
        if not text.strip():
            continue
        segments.append({"start":max(0.,start),"end":min(duration,end),
                         "speaker":speaker,"text":text})
    raw=payload.get("text","")
    if raw and not segments and re.search(r"[\u4e00-\u9fffA-Za-z]",str(raw)):
        # Do not silently treat a parser/output mismatch as speechless input.
        if re.sub(r"\[S\d+\]|\[\d+(?:\.\d+)?\]", "", str(raw)).strip():
            raise ValueError("Nonempty transcript missing timestamped segments")
    out={"text":"".join(s["text"] for s in segments),"segments":segments}
    spec=payload.get("sglext",{}).get("spec_tokens_details")
    if isinstance(spec,dict):out["spec_tokens_details"]=spec
    return out

def _health(c:httpx.Client)->dict[str,Any]:
    """Read-only check of the exact local transcription server, no inference."""
    h=c.get(BASE_URL+"/health",timeout=3)
    if h.status_code!=200:return {"ready":False,"status":h.status_code}
    m=c.get(BASE_URL+"/v1/models",timeout=3)
    if m.status_code!=200:return {"ready":False,"status":m.status_code}
    ids=[x.get("id") for x in m.json().get("data",[]) if isinstance(x,dict)]
    return {"ready":MODEL_ID in ids,"status":200,"model":MODEL_ID if MODEL_ID in ids else None}


def probe_ready()->dict[str,Any]:
    transport="stdio" if os.environ.get("VOICEDESK_OSS_ACCEL_TRANSPORT")=="stdio" else "http"
    try:
        if transport=="stdio":out=_thread_relay().health()
        else:
            with httpx.Client(timeout=5,trust_env=False,follow_redirects=False) as c:out=_health(c)
        return {"transport":transport,**out}
    except Exception as e:return {"transport":transport,"ready":False,"error":type(e).__name__}


def duration_wav(wav:bytes)->float:
    with wave.open(io.BytesIO(wav),"rb") as f:
        return f.getnframes()/f.getframerate()

def transcribe_wav(wav:bytes, *, client:httpx.Client|None=None)->dict[str,Any]:
    """Input PCM WAV bytes. Never use environment proxies or an external endpoint."""
    duration=duration_wav(wav)
    if duration<=0:return {"text":"","segments":[]}
    if client is None and os.environ.get("VOICEDESK_OSS_ACCEL_TRANSPORT")=="stdio":
        return _thread_relay().request(wav)
    def send(c):
        r=c.post(BASE_URL+"/v1/audio/transcriptions",
            data={"model":MODEL_ID,"response_format":"verbose_json","temperature":"0",
                  "max_new_tokens":str(min(32768,max(512,int(duration*16)))),
                  "return_spec_tokens_details":"true"},
            files={"file":("local.wav",wav,"audio/wav")})
        r.raise_for_status()
        return normalise(r.json(),duration)
    if client is not None:return send(client)
    with httpx.Client(timeout=900,trust_env=False,follow_redirects=False) as c:
        return send(c)


# Optional fallback if Windows localhost forwarding is unavailable. Linux stays
# bound to 127.0.0.1 and no audio is written to disk or routed via a network proxy.
class StdioRelay:
    def __init__(self,probe:bool=False):
        from accel_stdio_linux import read_frame,write_frame
        self._read,self._write=read_frame,write_frame
        self._request_lock=threading.Lock()
        root=Path(__file__).resolve().parents[1]
        p=Path(__file__).with_name("accel_stdio_linux.py").resolve()
        script="/mnt/"+p.drive[0].lower()+p.as_posix()[2:]
        python="/usr/bin/python3" if probe else "/opt/voicedesk/venv/bin/python"
        args=["wsl.exe","-d",os.getenv("VOICEDESK_OSS_ACCEL_WSL","VoiceDesk-OSS-Accel"),"--exec",python,script]
        if probe:args.append("--probe")
        self._log=(root/"tmp"/"accel-stdio-error.log").open("ab")
        self._process=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            stderr=self._log,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        try:
            if self._read_json(timeout=90)!={"ready":True}:
                raise RuntimeError("WSL relay handshake failed")
        except Exception:
            self.close();raise
        atexit.register(self.close)

    def _read_json(self,timeout):
        result=queue.Queue(maxsize=1)
        def read():
            try:
                payload=self._read(self._process.stdout)
                if payload is None:raise EOFError("WSL relay ended")
                result.put((True,json.loads(payload)))
            except Exception as exc:result.put((False,exc))
        threading.Thread(target=read,daemon=True).start()
        try:ok,obj=result.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise TimeoutError("WSL relay response timed out")
        if not ok:raise obj
        return obj

    def request(self,wav:bytes):
        with self._request_lock:
            self._write(self._process.stdin,wav)
            obj=self._read_json(timeout=930)
            if "relay_error" in obj:
                raise RuntimeError("WSL relay inference error: "+obj["relay_error"])
            return obj

    def health(self):
        return self.request(b"")

    def close(self):
        if self._process.poll() is None:
            try:self._process.stdin.close();self._process.wait(timeout=5)
            except (OSError,subprocess.TimeoutExpired):
                self._process.terminate();self._process.wait(timeout=5)
        self._log.close()

    def __enter__(self):return self
    def __exit__(self,*exc):self.close()

_TLS=threading.local()
_SHARED_RELAY=None
_SHARED_LOCK=threading.Lock()
def _thread_relay():
    # The production single-route server uses one persistent pipe regardless of
    # FastAPI worker-thread identity. Independent pipes are opt-in for c=2 tests.
    global _SHARED_RELAY
    if os.environ.get("VOICEDESK_OSS_ACCEL_STDIO_PARALLEL")=="1":
        r=getattr(_TLS,"relay",None)
        if r is None or r._process.poll() is not None:
            r=StdioRelay();_TLS.relay=r
        return r
    with _SHARED_LOCK:
        if _SHARED_RELAY is None or _SHARED_RELAY._process.poll() is not None:
            _SHARED_RELAY=StdioRelay()
        return _SHARED_RELAY
