"""Localized tail-ASR repair candidate (no model, HTTP, GPU, or production changes).

A reliable prefix is immutable. Only independently detected trailing speech can
justify bounded new inference windows. Every attempt is retained and uncertain
text stays reviewable. Model-local labels are never treated as global identity.
"""
from dataclasses import dataclass
from copy import deepcopy
import math
import unicodedata

RATE=16000


@dataclass(frozen=True)
class RepairWindow:
    start_sample:int
    stop_sample:int
    targets:tuple


@dataclass(frozen=True)
class RepairPlan:
    status:str
    anchor:float|None
    missing:tuple
    windows:tuple
    rate:int=RATE
    pre_anchor_missing:tuple=()

    @property
    def missing_seconds(self):
        return sum(b-a for a,b in self.missing)

    @property
    def retry_seconds(self):
        return sum(w.stop_sample-w.start_sample for w in self.windows)/self.rate


def interval(row,duration):
    try:
        a,b=float(row["start"]),float(row["end"])
    except (ValueError,TypeError,KeyError):
        return None
    return (a,b) if math.isfinite(a) and math.isfinite(b) and 0<=a<b<=duration+1e-6 else None


def merge(intervals):
    out=[]
    for a,b in sorted(intervals):
        if b<=a:continue
        if out and a<=out[-1][1]+1e-6:out[-1]=(out[-1][0],max(out[-1][1],b))
        else:out.append((a,b))
    return out


def length(intervals):
    return sum(b-a for a,b in merge(intervals))


def intersect(interval,spans):
    a,b=interval
    return [(max(a,x),min(b,y)) for x,y in spans if min(b,y)>max(a,x)]


def subtract(targets,coverage):
    remain=list(merge(targets))
    for x,y in merge(coverage):
        remain=[(a,b) for p,q in remain for a,b in ((p,min(q,x)),(max(p,y),q)) if b>a+1e-6]
    return remain


def valid_timed(segments,duration):
    return [(ab,s) for s in segments if isinstance(s,dict) and str(s.get("text","")).strip()
            and (ab:=interval(s,duration)) is not None]


def plan_local_tail(initial,independent,total_samples,rate=RATE,min_missing=6.,
                    before_context=6.,after_context=2.,max_window_seconds=75.,
                    max_windows=2,max_retry_fraction=.45,max_retry_seconds=100.):
    duration=total_samples/rate
    initial_valid=valid_timed(initial.get("segments",[]),duration)
    if not initial_valid:
        if initial.get("no_speech_detected") and not initial.get("asr_review_required") and not any(interval(row,duration) for row in independent if isinstance(row,dict)):
            return RepairPlan("no_local_tail_needed",None,(),(),rate)
        return RepairPlan("unlocalized_no_anchor",None,(),(),rate)
    anchor=max(ab[1] for ab,_ in initial_valid)
    detected=merge(ab for row in independent if isinstance(row,dict) and (ab:=interval(row,duration)) is not None)
    missing=tuple(intersect((anchor,duration),detected))
    pre_anchor=tuple(subtract(intersect((0.,anchor),detected),[ab for ab,_ in initial_valid]))
    # Tail evidence is independent, and unplaced raw timing is not a trustworthy locator.
    if length(missing)<min_missing:
        status="unlocalized_timing_problem" if initial.get("generation_truncated") or initial.get("unplaced_segments") else "no_local_tail_needed"
        return RepairPlan(status,anchor,missing,(),rate,pre_anchor)
    groups=[]
    for a,b in missing:
        # Exact sample offsets; never concatenate separated audio artificially.
        x=max(0,math.floor((a-before_context)*rate))
        y=min(total_samples,math.ceil((b+after_context)*rate))
        if groups and x<=groups[-1][1]:
            groups[-1][1]=max(groups[-1][1],y);groups[-1][2].append((a,b))
        else:groups.append([x,y,[(a,b)]])
    windows=tuple(RepairWindow(a,b,tuple(targets)) for a,b,targets in groups)
    retry=sum(w.stop_sample-w.start_sample for w in windows)/rate
    if len(windows)>max_windows or any((w.stop_sample-w.start_sample)/rate>max_window_seconds for w in windows) or retry>min(max_retry_seconds,max_retry_fraction*duration):
        return RepairPlan("unlocalized_exceeds_budget",anchor,missing,(),rate,pre_anchor)
    return RepairPlan("localized",anchor,missing,windows,rate,pre_anchor)


def textkey(value):
    return "".join(ch for ch in unicodedata.normalize("NFKC",str(value)).casefold()
        if not unicodedata.category(ch).startswith(("P","Z")) and not ch.isspace())


def duplicate(row,other,duration):
    a=interval(row,duration); b=interval(other,duration)
    if a is None or b is None:return False
    overlap=max(0.,min(a[1],b[1])-max(a[0],b[0]))
    key=textkey(row.get("text",""))
    # Same text elsewhere in a recording is not a duplicate.
    return bool(key and key==textkey(other.get("text",""))
                and overlap>=.5*min(a[1]-a[0],b[1]-b[0]))


def translated_segment(row,offset,window_duration,window_index):
    ab=interval(row,window_duration)
    if not ab or not str(row.get("text","")).strip():return None
    out=deepcopy(row);out["start"],out["end"]=ab[0]+offset,ab[1]+offset
    label=row.get("speaker")
    # Existing identity builder separates "part.../" namespaces, never links local Sxx across calls.
    out["speaker"]=f"part-tail{window_index}/{label}" if label and label!="未知" else "未知"
    out.pop("global_id",None);out.pop("confirmed_name",None)
    words=out.get("words",[])
    if not isinstance(words,list):return None
    for word in words:
        wab=interval(word,window_duration)
        if not wab:return None
        word["start"],word["end"]=wab[0]+offset,wab[1]+offset
    return out


def local_independent(independent,window,rate):
    a,b=window.start_sample/rate,window.stop_sample/rate
    return [dict(row,start=max(float(row["start"]),a)-a,end=min(float(row["end"]),b)-a)
            for row in independent if isinstance(row,dict) and interval(row,float("inf"))
            and float(row["end"])>a and float(row["start"])<b]


def evaluate_local_repairs(initial,plan,attempts,total_samples,min_improvement=3.,min_fraction=.6,min_evidence_overlap=.5):
    """Compare attempted responses to the unchanged original; store every raw attempt.

    Adopt only whole, valid new utterances with independent missing-speech support.
    A later timestamp cannot hide holes earlier in the local target. A conflict/
    truncated repair remains reviewable; the reliable prefix is never replaced.
    """
    out=deepcopy(initial)
    prefix_missing=length(plan.pre_anchor_missing)
    out["local_repair_pre_anchor_uncovered_seconds"]=round(prefix_missing,3)
    if plan.status!="localized":
        out.update(local_repair_status=plan.status,local_repair_retry_seconds=0.,
                   local_repair_fallback="full_split_or_review" if plan.status.startswith("unlocalized") else None)
        if plan.status.startswith("unlocalized") or prefix_missing>1.:
            out["asr_review_required"]=True
            out.setdefault("review_reason","localized_tail_unresolved")
        return out
    if len(attempts)!=len(plan.windows):
        raise ValueError("one attempt record required per planned window")
    duration=total_samples/plan.rate
    prefixes=valid_timed(initial.get("segments",[]),duration)
    prefix_segments=[s for _,s in prefixes]
    additions=[];audits=[];conflicts=0;failures=0
    for i,(window,attempt) in enumerate(zip(plan.windows,attempts)):
        offset=window.start_sample/plan.rate
        window_duration=(window.stop_sample-window.start_sample)/plan.rate
        raw=attempt.get("response")
        audit={"start_sample":window.start_sample,"stop_sample":window.stop_sample,
               "target_intervals":window.targets,"response":deepcopy(raw),
               "error":attempt.get("error"),"accepted_segments":0,"duplicate_context":0,
               "boundary_conflicts":0,"unsupported_segments":0}
        audits.append(audit)
        if not isinstance(raw,dict) or raw.get("generation_truncated") or raw.get("unplaced_segments") or raw.get("asr_review_required") or raw.get("no_speech_detected"):
            audit["status"]="failed_or_uncertain";failures+=1;continue
        rows=raw.get("segments",[])
        if not isinstance(rows,list) or not rows:
            audit["status"]="missing_segments";failures+=1;continue
        candidate=[]
        malformed=False
        for row in rows:
            translated=translated_segment(row,offset,window_duration,i) if isinstance(row,dict) else None
            if translated is None:
                malformed=True;continue
            ab=interval(translated,duration)
            if ab is None:
                malformed=True;continue
            # Same-time identical words from two distinct model-local speakers may be real overlap.
            same_request=[s for s in candidate if s.get("speaker")==translated.get("speaker")]
            if any(duplicate(translated,other,duration) for other in [*prefix_segments,*additions,*same_request]):
                audit["duplicate_context"]+=1;continue
            if ab[0]<plan.anchor-1e-6:
                # A context-only turn is not a correction. Crossing anchor text cannot be safely trimmed.
                if ab[1]>plan.anchor+1e-6:
                    audit["boundary_conflicts"]+=1;conflicts+=1
                continue
            evidence=length(intersect(ab,window.targets))
            if evidence<.15 or evidence/(ab[1]-ab[0])<min_evidence_overlap:
                audit["unsupported_segments"]+=1
                continue
            candidate.append(translated)
        if malformed:
            audit["status"]="invalid_candidate_timestamp";failures+=1;continue
        if audit["boundary_conflicts"]:
            # Do not adopt a window if it includes an unresolved sentence across the unchanged prefix.
            audit["status"]="boundary_conflict";failures+=1;continue
        additions.extend(candidate)
        audit["accepted_segments"]=len(candidate)
        audit["status"]="candidate_valid" if candidate else "no_supported_addition"
        if audit["unsupported_segments"]:conflicts+=audit["unsupported_segments"]
    covered=[ab for s in additions if (ab:=interval(s,duration)) is not None]
    remaining=subtract(plan.missing,covered)
    before=plan.missing_seconds;after=length(remaining)
    improvement=before-after
    quality=improvement>=min_improvement and improvement/max(before,1e-6)>=min_fraction
    out["initial_joint_result"]=deepcopy(initial)
    out.update(local_repair_retry_seconds=round(plan.retry_seconds,3),
               local_repair_attempts=audits,local_repair_initial_target_seconds=round(before,3),
               local_repair_uncovered_target_intervals=remaining if quality else list(plan.missing),
               local_repair_uncovered_target_seconds=round(after if quality else before,3))
    if not quality:
        out.update(local_repair_status="rejected_no_quality_improvement",repair="localized_tail_not_adopted",
                   local_repair_fallback="full_split_or_review",asr_review_required=True,
                   tail_speech_review_seconds=round(before,2))
        out.setdefault("review_reason","localized_tail_unresolved")
        return out
    # Keep original raw result verbatim for independent replay; only append new localized utterances.
    out["segments"]=sorted([*deepcopy(prefix_segments),*additions],
        key=lambda s:(float(s["start"]) if interval(s,duration) else float("inf")))
    out["text"]="".join(str(s.get("text","")) for s in out["segments"])
    out.update(local_repair_status="adopted_with_review" if after>.05 or prefix_missing>1. or failures or conflicts or len(prefix_segments)!=len(initial.get("segments",[]))
                   or initial.get("asr_review_required") or initial.get("generation_truncated") or initial.get("unplaced_segments")
                   else "adopted",
               repair="localized_tail",tail_speech_review_seconds=round(after,2))
    if out["local_repair_status"]=="adopted_with_review":
        out["asr_review_required"]=True
        out.setdefault("review_reason","localized_tail_unresolved")
        out["local_repair_fallback"]="review_or_bounded_full_split"
    else:
        out["asr_review_required"]=False
    return out


def run_local_tail(initial,independent,samples,infer,rate=RATE,**plan_kwargs):
    """Optional local-only orchestration. infer(samples_slice, local_independent) supplied by caller."""
    plan=plan_local_tail(initial,independent,len(samples),rate,**plan_kwargs)
    attempts=[]
    for window in plan.windows:
        try:
            value=infer(samples[window.start_sample:window.stop_sample],local_independent(independent,window,rate))
            attempts.append({"response":value})
        except Exception as exc:
            # Preserve failure type only; the caller explicitly chooses review or bounded original fallback.
            attempts.append({"error":type(exc).__name__})
    return evaluate_local_repairs(initial,plan,attempts,len(samples))
