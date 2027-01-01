"""Experimental known gallery scoring. No database writes or production hook."""
from dataclasses import dataclass
import numpy as np

@dataclass(frozen=True)
class Template:
    identity: str
    source: str
    vector: np.ndarray
    confirmed: bool = True  # must mean explicit enrollment, not automated cluster membership

def vector(x):
    v=np.asarray(x,np.float32)
    if v.shape!=(2,192) or not np.isfinite(v).all():raise ValueError("Invalid two-encoder vector")
    n=np.linalg.norm(v,axis=1,keepdims=True)
    if np.any(n<=0):raise ValueError("Zero vector")
    return v/n

def rank_known(query, gallery, exclude_sources=(), policy="max"):
    q=vector(query); excluded=set(exclude_sources);groups={}
    for t in gallery:
        if not t.confirmed or t.source in excluded:continue
        per=np.sum(q*vector(t.vector),axis=1)
        if per[0]>=.36 and per[1]>=.40:
            groups.setdefault(t.identity,[]).append(float(per.mean()))
    if policy not in ("max","top2"):raise ValueError("Unknown policy")
    ranks=[]
    for person,scores in groups.items():
        scores.sort(reverse=True)
        # top2 is an experimental robustness alternative, not calibrated.
        score=scores[0] if policy=="max" else float(np.mean(scores[:2]))
        ranks.append((person,score))
    return sorted(ranks,key=lambda x:(-x[1],x[0]))

def decide(query,gallery,exclude_sources=(),policy="max",threshold=.48,margin=.08):
    ranks=rank_known(query,gallery,exclude_sources,policy)
    top=ranks[0] if ranks else (None,None)
    gap=top[1]-ranks[1][1] if len(ranks)>1 else None
    if not ranks or top[1]<threshold:return dict(identity=None,reason="absolute_reject",ranks=ranks,gap=gap)
    if gap is not None and gap<margin:return dict(identity=None,reason="known_ambiguity",ranks=ranks,gap=gap)
    return dict(identity=top[0],reason="suggest_only",ranks=ranks,gap=gap)

def conflict_review(proposals, conflicts):
    """Explicit incompatible local labels; never silently choose runner-up."""
    out={k:dict(v) for k,v in proposals.items()}
    bad=set()
    for a,b in conflicts:
        if a!=b and out[a]["identity"] is not None and out[a]["identity"]==out[b]["identity"]:
            bad.update((a,b))
    for k in bad:out[k].update(identity=None,reason="local_identity_conflict")
    return out
