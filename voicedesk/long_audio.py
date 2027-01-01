"""Bounded, speech-aware and non-destructive cuts for long local audio."""
import local_settings as machine
from pathlib import Path
import numpy as np
import threading
ROOT=Path(__file__).resolve().parents[1]
RATE=16000
MODEL=machine.MODELS/"vad"/"silero_vad.onnx"
_vad_local=threading.local()

def speech_spans(samples):
    import sherpa_onnx as so
    _vad=getattr(_vad_local,'detector',None)
    if _vad is None:
        c=so.VadModelConfig()
        c.silero_vad.model=str(MODEL)
        c.silero_vad.threshold=.5
        c.silero_vad.min_silence_duration=.25
        c.silero_vad.min_speech_duration=.1
        c.silero_vad.max_speech_duration=30
        c.sample_rate=RATE
        c.num_threads=1;c.provider="cpu"
        if not c.validate():raise ValueError("Invalid VAD configuration")
        _vad=so.VoiceActivityDetector(c,buffer_size_in_seconds=30)
        _vad_local.detector=_vad
    _vad.reset()
    # Legacy sherpa VAD API: pass real frames, then flush the final speech.
    for j in range(0,len(samples),512):
        chunk=samples[j:j+512]
        if len(chunk)<512:chunk=np.pad(chunk,(0,512-len(chunk)))
        _vad.accept_waveform(chunk)
    _vad.flush()
    spans=[]
    while not _vad.empty():
        item=_vad.front
        a=max(0,int(item.start));b=min(len(samples),int(item.start)+len(item.samples))
        if b>a:spans.append((a,b))
        _vad.pop()
    return sorted(spans)

def select_cut(buf,target):
    """Cut in the last 12s if VAD finds a real pause. Never delete/reorder samples."""
    target=int(target)
    if len(buf)<target:return len(buf)
    lookback=min(12*RATE,target//4);origin=target-lookback
    tail=np.asarray(buf[origin:target],np.float32)
    spans=speech_spans(tail)
    gaps=[];end=0
    for a,b in spans:
        if a>end:gaps.append((end,a))
        end=max(end,b)
    if end<len(tail):gaps.append((end,len(tail)))
    usable=[(a,b) for a,b in gaps if b-a>=int(.35*RATE)]
    if usable:
        a,b=max(usable,key=lambda p:p[1])
        # End-of-window silence can carry the exact target boundary.
        return origin+(b if b==len(tail) else (a+b)//2)
    # If speech is continuous, select the quietest 320 ms in the last 4s.
    span=min(4*RATE,len(tail))
    frame=320
    z=tail[-span:]
    usable_n=len(z)//frame*frame
    if usable_n<16*frame:return target
    energy=np.mean(z[:usable_n].reshape(-1,frame)**2,axis=1)
    avg=np.convolve(energy,np.ones(16)/16,mode="valid")
    k=int(np.argmin(avg))
    return target-span+(k+8)*frame
