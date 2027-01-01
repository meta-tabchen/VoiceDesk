"""Explainable risk gate; never uses independent reference labels/truth."""
def _union(intervals):
    out=[]
    for a,b in sorted(intervals):
        if b<=a: continue
        if out and a<=out[-1][1]:out[-1]=(out[-1][0],max(b,out[-1][1]))
        else:out.append((a,b))
    return out

def _seconds(intervals):return sum(b-a for a,b in intervals)

def _overlap(x,y):return sum(max(0,min(b,d)-max(a,c)) for a,b in x for c,d in y)

def audit_risk(raw,parsed,vad_samples,rate=16000):
    """Predeclared conservative signals, not a calibrated classifier."""
    vad=_union((a/rate,b/rate) for a,b in vad_samples)
    rows=parsed.get("segments",[])
    spans=_union((float(r["start"]),float(r["end"])) for r in rows)
    vs=_seconds(vad);covered=_overlap(vad,spans)
    tail=max((b for _,b in spans),default=0.)
    missing_tail=sum(max(0,b-max(a,tail)) for a,b in vad)
    reasons=[]
    if raw.get("termination_reason")!="stop":reasons.append("finish_not_verified_stop")
    if not rows or parsed.get("raw_classification")!="official_valid" or parsed.get("unplaced_segments"):
        reasons.append("empty_invalid_or_unplaced")
    if vs-covered>=3. and covered/max(vs,1e-9)<.90:reasons.append("vad_coverage_below_90pct")
    if missing_tail>=3.:reasons.append("vad_tail_at_least_3s")
    if any(float(r["end"])-float(r["start"])<=1.5 for r in rows):reasons.append("asr_short_turn")
    # Only overlapping distinct anonymous speaker assignments count.
    if any(r.get("speaker")!=s.get("speaker") and min(float(r["end"]),float(s["end"]))>max(float(r["start"]),float(s["start"]))+.1
           for i,r in enumerate(rows) for s in rows[i+1:]):reasons.append("asr_overlap")
    return dict(reasons=reasons,vad_seconds=vs,vad_covered_seconds=covered,vad_tail_seconds=missing_tail)

def audit_decision(mode,risk):
    if mode=="full":return "full_independent_audit"
    if (mode=="on-demand" and risk["reasons"]) or (mode=="on-demand-corroborated" and any(r!="asr_short_turn" for r in risk["reasons"])):return "risk_triggered_independent_audit"
    if mode in ("on-demand","on-demand-corroborated","fast-provisional","moss-fallback"):return "not_independently_audited"
    raise ValueError("Unknown audit mode")
def fallback_reasons(raw,result,vad_samples,rate=16000):
    """Only after bounded MOSS repair. Not an independent quality audit."""
    if raw.get("http_status")!=200:return ["framework_response_failed"]
    risk=audit_risk(raw,result,vad_samples,rate)
    if not result.get("segments") and risk["vad_seconds"]>=.05:
        return ["no_locatable_speech_despite_vad"]
    invalid=bool(result.get("generation_truncated") or result.get("unplaced_segments") or
                 result.get("raw_classification") in ("unresolved_raw","partial_unplaced"))
    # Severe unresolved structural generation plus substantial unlocated VAD.
    if invalid and ("vad_coverage_below_90pct" in risk["reasons"] or risk["vad_tail_seconds"]>=3.):
        return ["severe_structure_or_budget_unresolved_after_repair"]
    return []
