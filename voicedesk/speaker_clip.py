
"""Fast local PCM excerpts for transcript and voiceprint evidence.

Decode only the requested interval (plus a small codec preroll), not the full
original. Source times are recording-relative; the returned WAV starts at 0.
"""
import io
import math
import wave

import av


MAX_CLIP_SECONDS=120


def pcm_excerpt(source,start,end):
    if not (math.isfinite(start) and math.isfinite(end) and 0<=start<end and end-start<=MAX_CLIP_SECONDS):
        raise ValueError("Invalid excerpt span")
    buffer=io.BytesIO()
    with av.open(str(source)) as container:
        stream=container.streams.audio[0]
        rate=stream.codec_context.sample_rate
        origin=float((stream.start_time or 0)*stream.time_base)
        first,last=round(start*rate),round(end*rate)
        if last<=first:raise ValueError("Empty sample range")
        if start>.5:
            container.seek(int((origin+start-.5)*av.time_base),backward=True,any_frame=False)
        pos=first
        resampler=None
        with wave.open(buffer,"wb") as output:
            for frame in container.decode(audio=0):
                if resampler is None:
                    channels=len(frame.layout.channels)
                    resampler=av.AudioResampler(format="s16",layout=frame.layout.name,rate=rate)
                    output.setnchannels(channels);output.setsampwidth(2);output.setframerate(rate)
                for converted in resampler.resample(frame):
                    if converted.pts is None:raise ValueError("Missing audio timestamp")
                    offset=round((float(converted.pts*converted.time_base)-origin)*rate)
                    lo=max(first,offset,pos);hi=min(last,offset+converted.samples)
                    if hi<=lo:continue
                    if lo>pos+1:raise ValueError("Missing audio inside excerpt")
                    # A single-sample rounding discrepancy is possible at codec boundaries.
                    raw=converted.to_ndarray().tobytes()
                    output.writeframesraw(raw[(lo-offset)*channels*2:(hi-offset)*channels*2])
                    pos=hi
                if pos>=last:break
            if pos==first:raise ValueError("Excerpt is outside available audio")
    return buffer.getvalue()
