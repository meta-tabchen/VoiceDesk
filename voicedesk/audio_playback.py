"""Browser-compatible playback derived from a verified local audio original."""
from pathlib import Path
import hashlib, os, tempfile, threading, wave
import av
ROOT=Path(__file__).resolve().parents[1]
PLAYBACK=ROOT/"data"/"playback"
_lock=threading.Lock()

def remux_aac(source, target):
    """Lossless container repack; avoids decoding minutes of AAC into a giant WAV."""
    with av.open(str(source)) as src:
        stream=src.streams.audio[0]
        if stream.codec_context.name != "aac":
            return False
        fd,name=tempfile.mkstemp(suffix=".m4a",dir=target.parent);os.close(fd)
        try:
            with av.open(name,"w",format="mp4",options={"movflags":"faststart"}) as dst:
                out=dst.add_stream_from_template(stream)
                for packet in src.demux(stream):
                    if packet.dts is None:continue
                    packet.stream=out;dst.mux(packet)
            with av.open(name) as check:
                actual=check.streams.audio[0]
                if stream.duration and actual.duration and abs(float(stream.duration*stream.time_base-actual.duration*actual.time_base)) > .1:
                    return False
            os.replace(name,target)
            return True
        finally:
            Path(name).unlink(missing_ok=True)

def browser_audio(source,sha=None):
    source=Path(source).resolve()
    if source.suffix.lower() in (".wav",".mp3",".m4a",".mp4",".aac",".flac",".ogg"):
        return source,None
    if not sha or len(sha)!=64 or not all(c in "0123456789abcdef" for c in sha):
        with source.open("rb") as f:sha=hashlib.file_digest(f,"sha256").hexdigest()
    PLAYBACK.mkdir(parents=True,exist_ok=True)
    target=PLAYBACK/f"{sha}.wav"
    # Published files are atomically replaced only after conversion. Warm range
    # requests need not queue behind an unrelated cold audio conversion.
    if source.suffix.lower()==".caf":
        compressed=PLAYBACK/f"{sha}.m4a"
        if compressed.is_file():return compressed,"audio/mp4"
    if target.is_file():return target,"audio/wav"
    with _lock:
        if source.suffix.lower()==".caf":
            compressed=PLAYBACK/f"{sha}.m4a"
            if compressed.is_file():return compressed,"audio/mp4"
            try:
                if remux_aac(source,compressed):return compressed,"audio/mp4"
            except (ValueError, av.error.FFmpegError):
                pass  # Non-remuxable containers use the existing lossless PCM fallback.
        if target.is_file():return target,"audio/wav"
        fd,name=tempfile.mkstemp(suffix=".part",dir=PLAYBACK);os.close(fd)
        try:
            with av.open(str(source)) as container:
                resampler=None
                with wave.open(name,"wb") as out:
                    for frame in container.decode(audio=0):
                        if resampler is None:
                            resampler=av.AudioResampler(format="s16",layout=frame.layout.name,rate=frame.sample_rate)
                            out.setnchannels(len(frame.layout.channels));out.setsampwidth(2);out.setframerate(frame.sample_rate)
                        for x in resampler.resample(frame):out.writeframes(x.to_ndarray().tobytes())
                    if resampler is None:raise ValueError("No decoded audio")
                    for x in resampler.resample(None):out.writeframes(x.to_ndarray().tobytes())
            os.replace(name,target)
        finally:
            Path(name).unlink(missing_ok=True)
    return target,"audio/wav"
