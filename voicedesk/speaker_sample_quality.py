"""Pure advisory quality ranking for explicitly reviewed local voice samples.

Neither creates identities nor embeds/matches voices. Caller supplies measured
quality metadata for specific clips; incomplete evidence remains review-only.
"""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class ClipQuality:
    clip_id: str
    source_group: str  # physical recording/session key, not merely file revision
    start_s: float
    end_s: float
    membership: str  # human_confirmed, weak, unknown
    speech_s: float | None = None
    longest_speech_s: float | None = None
    overlap_s: float | None = None
    mixed_speakers: bool | None = None
    clipping_ratio: float | None = None
    snr_db: float | None = None
    normal_speech: bool | None = None
    # Optional review evidence from the caller, never inferred here.
    independent_consistency: str = "unknown"  # supported, outlier, unknown
    environment: str | None = None


@dataclass(frozen=True)
class QualityPolicy:
    revision: str = "initial-v1-uncalibrated"
    min_speech_s: float = 3.2
    min_speech_ratio: float = .80
    min_contiguous_s: float = 3.0
    max_overlap_s: float = 0.0
    max_clipping_ratio: float = .005
    min_snr_db: float = 15.
    max_total_speech_s: float = 30.
    max_clips: int = 6


def assess(c: ClipQuality, p: QualityPolicy = QualityPolicy()):
    """Reasons distinguish adverse observations from unavailable measurements."""
    duration = c.end_s - c.start_s
    if not isfinite(duration) or c.start_s < 0 or duration <= 0:
        raise ValueError("invalid clip span")
    unknown, failures = [], []
    fields = ("speech_s", "longest_speech_s", "overlap_s", "mixed_speakers",
              "clipping_ratio", "snr_db", "normal_speech")
    for field in fields:
        if getattr(c, field) is None:
            unknown.append(field)
    for field in ("speech_s", "longest_speech_s", "overlap_s", "clipping_ratio", "snr_db"):
        value = getattr(c,field)
        if value is None:
            continue
        if not isfinite(value):
            raise ValueError(f"invalid {field}")
        if field in ("speech_s","longest_speech_s","overlap_s") and not 0 <= value <= duration + 1e-6:
            raise ValueError(f"invalid {field}")
        if field == "clipping_ratio" and not 0 <= value <= 1:
            raise ValueError("invalid clipping_ratio")
    if c.speech_s is not None and c.longest_speech_s is not None and c.longest_speech_s > c.speech_s + 1e-6:
        raise ValueError("longest speech exceeds total speech")
    if c.speech_s is not None:
        if c.speech_s < p.min_speech_s: failures.append("speech_too_short")
        if c.speech_s / duration < p.min_speech_ratio: failures.append("too_much_nonspeech")
    if c.longest_speech_s is not None and c.longest_speech_s < p.min_contiguous_s:
        failures.append("fragmented_speech")
    if c.overlap_s is not None and c.overlap_s > p.max_overlap_s:
        failures.append("overlap")
    if c.mixed_speakers is True: failures.append("mixed_speakers")
    if c.clipping_ratio is not None and c.clipping_ratio > p.max_clipping_ratio:
        failures.append("clipped")
    if c.snr_db is not None and c.snr_db < p.min_snr_db:
        failures.append("low_snr")
    if c.normal_speech is False: failures.append("non_normal_speech")
    if c.independent_consistency == "outlier": failures.append("reviewed_outlier")
    if c.membership == "weak": unknown.append("human_membership_confirmation")
    elif c.membership != "human_confirmed": unknown.append("membership")
    if c.independent_consistency not in ("supported","outlier"):
        unknown.append("independent_consistency")
    if not c.source_group: unknown.append("source_group")
    status = "ineligible" if failures else "review" if unknown else "eligible"
    # Unitless lexicographic ranking, no learned probability. No ranking reward
    # for extending a clip indefinitely; four seconds is the current encoder unit.
    rank = None if unknown or failures else (
        min(c.speech_s, 4.0),
        c.speech_s / duration,
        min(c.snr_db, 30.0),
        -c.clipping_ratio,
    )
    return {"clip_id":c.clip_id,"status":status,"unknown":unknown,
            "failures":failures,"rank":rank,"policy_revision":p.revision}


def recommend(clips, p: QualityPolicy = QualityPolicy()):
    """Prefer independent recordings/environments; only a bounded suggestion.
    Manual records are never added/removed by this routine, even if ineligible.
    """
    clips = list(clips)
    if len({c.clip_id for c in clips}) != len(clips):
        raise ValueError("duplicate clip_id")
    entries = {c.clip_id:assess(c,p) for c in clips}
    eligible = [c for c in clips if entries[c.clip_id]["status"] == "eligible"]
    selected, used_groups, used_environments = [], set(), set()
    speech_s = 0.
    while eligible and len(selected) < p.max_clips:
        feasible = [c for c in eligible if speech_s + c.speech_s <= p.max_total_speech_s
                    and not any(c.source_group == a.source_group and c.start_s < a.end_s and a.start_s < c.end_s for a in selected)]
        if not feasible: break
        # Stable tie-break and one-per-source preference before taking a second clip.
        feasible.sort(key=lambda c:c.clip_id)
        chosen = max(feasible,key=lambda c:(c.source_group not in used_groups,
                    bool(c.environment and c.environment not in used_environments),
                    entries[c.clip_id]["rank"]))
        eligible.remove(chosen)
        selected.append(chosen)
        speech_s += chosen.speech_s
        used_groups.add(chosen.source_group)
        if chosen.environment: used_environments.add(chosen.environment)
    return {"policy_revision":p.revision,
            "recommended":[c.clip_id for c in selected],
            "recommended_speech_s":speech_s,
            "independent_source_count":len(used_groups),
            "entries":list(entries.values()),
            "status":"suggestion_only"}



def measure_pcm(samples, rate, speech_spans=None, nonspeech_spans=None):
    """Measure bounded normalized PCM, without VAD/identity inference.

    Caller supplies independently established speech and nonspeech intervals
    (seconds). Energy-only diagnostics are not speech detection. SNR is a
    proxy under stationary-noise assumption; missing/short/zero-noise
    reference returns None. No window coverage is invented.
    """
    from math import log10, sqrt
    samples = list(samples)
    if rate <= 0 or not samples or any(not isfinite(x) or abs(x)>1 for x in samples):
        raise ValueError("expected finite normalized PCM in [-1,1]")
    duration = len(samples)/rate
    def span_samples(spans):
        result=[]
        for lo,hi in sorted(spans):
            if not 0<=lo<hi<=duration+1e-6:
                raise ValueError("span outside clip")
            a,b=round(lo*rate),min(len(samples),round(hi*rate))
            if a>=b: continue
            if result and a<=result[-1][1]:
                result[-1]=(result[-1][0],max(result[-1][1],b))
            else: result.append((a,b))
        return result
    voice=span_samples(speech_spans) if speech_spans is not None else None
    noise=span_samples(nonspeech_spans) if nonspeech_spans is not None else None
    if voice is not None and noise is not None and any(a<d and c<b for a,b in voice for c,d in noise):
        raise ValueError("speech and nonspeech spans overlap")
    def stats(spans):
        n=sum(b-a for a,b in spans)
        energy=sum(x*x for a,b in spans for x in samples[a:b])
        return n,energy/n if n else None
    rms=sqrt(sum(x*x for x in samples)/len(samples))
    v, vp=stats(voice) if voice is not None else (0,None)
    n,np=stats(noise) if noise is not None else (0,None)
    # Need both labels and at least 0.5 s worth of each; otherwise unknown.
    snr=10*log10((vp-np)/np) if v>=.5*rate and n>=.5*rate and vp is not None and np is not None and vp>np>0 else None
    return {"duration_s":duration,"rms_dbfs":20*log10(rms) if rms else None,
            "near_zero_sample_ratio":sum(abs(x)<=1e-4 for x in samples)/len(samples),
            "clipping_ratio":sum(abs(x)>=.999 for x in samples)/len(samples),
            "speech_s":v/rate if voice is not None else None,
            "longest_speech_s":max((b-a for a,b in voice),default=0)/rate if voice is not None else None,
            "snr_db":snr,"snr_method":"speech_minus_nonspeech_power_proxy" if snr is not None else "unknown",
            "labeled_nonspeech_s":n/rate if noise is not None else None}
