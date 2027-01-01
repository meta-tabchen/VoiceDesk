"""vLLM 0.27.1 MOSS JSON-raw candidate; official grammar + lossless review fallback."""
import re,math

# Match installed MOSS parser grammar, not an invented transcript format.
HEADER=re.compile(r"\[(?P<start>[0-9.]{1,32})\]\s*\[(?P<speaker>S[0-9]{1,15})\]")
END=re.compile(r"\[(?P<end>[0-9.]{1,32})\]\s*\Z")

def stamp(s):
    if not s or not s.isascii() or s.count(".")>1 or not s.replace(".","").isdigit():return None
    t=float(s)
    return t if math.isfinite(t) else None

def parse_raw(raw,duration,independent_s=None,vad_s=None):
    if not isinstance(raw,str):raise ValueError("Expected raw JSON text")
    headers=[(m,stamp(m["start"]),m["speaker"]) for m in HEADER.finditer(raw)]
    headers=[h for h in headers if h[1] is not None]
    placed=[];unplaced=[];strict=True;last=-1.;official_count=0
    def unresolved(fragment,reason,marker=None):
        if fragment.strip():
            unplaced.append(dict(text=fragment.strip(),raw_fragment=fragment,
                speaker=None,raw_speaker_marker=marker,reason=reason))
    if headers:
        unresolved(raw[:headers[0][0].start()],"prefix_without_timestamp")
    else:
        strict=False;unresolved(raw,"missing_official_header")
    for i,(head,a,speaker) in enumerate(headers):
        stop=headers[i+1][0].start() if i+1<len(headers) else len(raw)
        fragment=raw[head.start():stop]
        body=raw[head.end():stop];end=END.search(body)
        b=stamp(end["end"]) if end else None
        if b is None or b<a:
            strict=False;unresolved(fragment,"missing_or_inverted_end_timestamp",speaker);continue
        text=body[:end.start()].strip()
        if not text:continue
        official_count+=1
        if a<last or a>=min(b,duration) or b>duration+.05:
            unresolved(fragment,"nonmonotonic_or_outside_audio",speaker);continue
        placed.append(dict(start=a,end=min(b,duration),speaker=speaker,text=text));last=a
    strict_valid=bool(headers and strict and official_count)
    dual_empty=not raw.strip() and independent_s is not None and vad_s is not None and independent_s<.05 and vad_s<.05
    classification=("dual_detector_empty_candidate" if dual_empty else
        "official_valid" if strict_valid and not unplaced else
        "partial_unplaced" if placed else "unresolved_raw")
    result=dict(text="".join(s["text"] for s in placed),segments=placed,backend="vllm-json-raw",
        duration=duration,raw_transcript=raw,unplaced_segments=unplaced,official_parser_valid=strict_valid,
        raw_classification=classification,asr_review_required=classification!="official_valid")
    if dual_empty:
        result.update(no_speech_detected=True,review_reason="independent_dual_detector_empty_candidate")
    elif classification!="official_valid":
        result["review_reason"]="raw_generation_requires_audio_alignment"
    return result

def mark_completion(result,reason):
    # Do not infer a finish reason from the textual format or EOS-like strings.
    result["termination_reason"]=reason
    if reason=="length":
        result.update(generation_truncated=True,asr_review_required=True)
        result.setdefault("review_reason","completion_budget_exhausted")
    return result
