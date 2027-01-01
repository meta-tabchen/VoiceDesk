"""Versioned B6 named-match decision; consumes verified per-window ranks only."""
from collections import Counter
POLICY_C="single_high_or_dual_gray_v1"
HIGH_THRESHOLD=.60
HIGH_MARGIN=.10
GRAY_THRESHOLD=.5355037634689137
GRAY_MARGIN=.08
SHARE=.75
MIN_VOTES=2

def lane(windows,route):
    weights=Counter();counts=Counter();strong=set();total=0.;details=[]
    for w in windows:
        total+=float(w["speech_seconds"])
        ranks=w.get("top2",[])
        if len(ranks)<2:continue
        a,o=ranks[0],ranks[1]["score"]
        gap=a["score"]-o
        sid=a["identity"]
        if a["score"]<GRAY_THRESHOLD or gap<GRAY_MARGIN:continue
        strong.add(sid)
        if route=="A":
            score=a.get("secondary")
            margin=score-o if score is not None else None
            passed=score is not None and score>=GRAY_THRESHOLD and margin>=GRAY_MARGIN
            tids=[x["template"] for x in a["source_support"][:2]]
        elif route=="B":
            score=a["score"];margin=gap
            passed=score>=HIGH_THRESHOLD and margin>=HIGH_MARGIN
            tids=[a["source_support"][0]["template"]]
        else:raise ValueError("Unknown B6 route")
        if passed:
            weights[sid]+=w["speech_seconds"];counts[sid]+=1
            details.append((sid,score,margin,tids))
    winner=max(weights,key=weights.get) if weights else None
    target=winner if winner and counts[winner]>=MIN_VOTES and weights[winner]/total>=SHARE and strong=={winner} else None
    supported=[x for x in details if x[0]==target]
    return dict(target=target,strong=sorted(strong),votes=dict(weights),vote_counts=dict(counts),net_seconds=total,
                score=min((x[1] for x in supported),default=None),gap=min((x[2] for x in supported),default=None),
                template_ids=sorted({t for x in supported for t in x[3]}))

def compose(raw,joined=None):
    """Each route independently chooses raw, then eligible joined. Never mix votes."""
    decisions={}
    for route in ("A","B"):
        r=lane(raw,route)
        j=lane(joined,route) if joined is not None else None
        if r["target"]:pick={**r,"lane":"raw"}
        elif len(raw)<2 and j and j["target"] and set(r["strong"])<={j["target"]}:pick={**j,"lane":"joined"}
        else:pick={**r,"target":None,"lane":None,"score":None,"gap":None,"template_ids":[]}
        decisions[route]=pick
    a,b=decisions["A"],decisions["B"]
    target=a["target"] or b["target"]
    chosen=a if a["target"] else b
    if a["target"] and b["target"] and a["target"]!=b["target"]:
        target=None;reason="conflicting_A_B"
    elif target:
        # Same strong veto as the existing strict route, even for high single votes.
        strong=set(lane(raw,"A")["strong"])
        if chosen["lane"]=="joined":strong.update(lane(joined,"A")["strong"])
        if strong-{target}:target=None;reason="strong_conflict"
        else:reason="both_A_B" if a["target"] and b["target"] else "A_gray_auxiliary" if a["target"] else "B_high_confidence"
    else:reason="neither"
    conflict=(len(lane(raw,"A")["strong"])>1 or (joined is not None and len(lane(joined,"A")["strong"])>1))
    return dict(target=target,policy_c_reason=reason,route_A=a,route_B=b,
                identity_lane=("joined_strict" if chosen["lane"]=="joined" else "raw_strict"),
                score=chosen["score"] if target else None,gap=chosen["gap"] if target else None,
                template_ids=chosen["template_ids"] if target else [],
                reason="accepted" if target else "conflict" if conflict or reason in ("conflicting_A_B","strong_conflict") else "abstain")
