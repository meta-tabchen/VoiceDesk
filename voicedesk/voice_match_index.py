"""Experimental anonymous voice matching index; no production DB access on import.

Exact float32 reduction and ranking, no thresholds changed. The index is
explicitly scoped to one caller-owned transaction, never a global cache.
"""
import json,time,uuid
import numpy as np
from voice_identity_policy import identity_signature,named_raw_ids

RECOGNITION="ReDimNet2plus+CAMPPlus-v1"
DEFAULT_THRESHOLD=.48
DEFAULT_MARGIN=.08
SHAPE=(2,192)

class VoiceMatchIndex:
    def __init__(self,connection):
        self.c=connection;self.invalidate()
    def invalidate(self):
        self.ids=[];self.samples=[];self.vectors=[];self.errors=[]
        self.matrix=None;self.generation=None
    def _generation(self):
        return (self.c.total_changes,self.c.in_transaction,self.c.execute("PRAGMA data_version").fetchone()[0],identity_signature(self.c))
    def refresh(self):
        self.invalidate()
        identity_before=identity_signature(self.c)
        protected=named_raw_ids(self.c)
        for row in self.c.execute("SELECT * FROM speakers WHERE encoder=?",(RECOGNITION,)):
            if row["id"] in protected:continue
            self.ids.append(row["id"]);self.samples.append(row["samples"])
            try:v=np.asarray(json.loads(row["vector"]),np.float32);err=None
            except (TypeError,ValueError,OverflowError) as exc:v=None;err=exc.with_traceback(None)
            self.vectors.append(v);self.errors.append(err)
        if all(v is not None and v.shape==SHAPE for v in self.vectors):
            self.matrix=np.stack(self.vectors) if self.vectors else np.empty((0,*SHAPE),np.float32)
        self.generation=(*self._generation()[:-1],identity_before)
    def ensure(self):
        if self.generation!=self._generation():self.refresh()
    def choose(self,v,used,threshold=DEFAULT_THRESHOLD):
        self.ensure()
        if v is None:return None
        valid=[i for i,id in enumerate(self.ids) if id not in used]
        if not valid:return None
        # An original skipped/occupied malformed candidate does not fail the match.
        # Fall back on unusual rows/queries to preserve original error semantics.
        if self.matrix is None or not isinstance(v,np.ndarray) or v.shape!=SHAPE or v.dtype!=np.float32:
            ranks=[]
            for i in valid:
                err=self.errors[i]
                if err:raise err.with_traceback(None)
                per=np.sum(v*self.vectors[i],axis=1);score=float(per.mean())
                if per[0]>=.36 and per[1]>=.40:ranks.append((score,i))
            ranks.sort(key=lambda x:x[0],reverse=True)
            if ranks and ranks[0][0]>=threshold and (len(ranks)==1 or ranks[0][0]-ranks[1][0]>=DEFAULT_MARGIN):return ranks[0][1]
            return None
        # Preserve NumPy's per-row float32 product/sum; NOT matmul or float64.
        per=np.sum(v[None,:,:]*self.matrix[valid],axis=-1)
        scores=np.mean(per,axis=1)
        eligible=[j for j in range(len(valid)) if per[j,0]>=.36 and per[j,1]>=.40]
        # Stable order identical to production's Python sort.
        eligible.sort(key=lambda i:float(scores[i]),reverse=True)
        if not eligible:return None
        top=eligible[0];score=float(scores[top])
        if score>=threshold and (len(eligible)==1 or score-float(scores[eligible[1]])>=DEFAULT_MARGIN):
            return valid[top]
        return None
    def replace(self,i,v,samples):
        self.vectors[i]=v;self.samples[i]=samples
        if self.matrix is not None:self.matrix[i]=v
    def append(self,cid,v):
        self.ids.append(cid);self.samples.append(1);self.vectors.append(v);self.errors.append(None)
        if self.matrix is not None and v.shape==SHAPE:self.matrix=np.concatenate((self.matrix,v[None,:,:]),axis=0)
        else:self.matrix=None
    def accept_own_write(self):
        # Our writes only create/update unnamed raw clusters. A concurrent
        # correction revision must still force the next lookup to refresh.
        self.generation=(*self._generation()[:-1],self.generation[-1])
    def close(self):self.invalidate()

def norm(v):
    v=np.asarray(v,dtype=np.float32);n=np.linalg.norm(v)
    return v/n if n else None

def normalize_pair(v):return np.stack([norm(v[0]),norm(v[1])])

def assign_with_index(index,sha,idx,lab,v,seconds,used,threshold=DEFAULT_THRESHOLD):
    """Original write/early-return semantics. Invalidate on failure.
    Caller MUST invalidate after any rollback, savepoint rollback, or boundary;
    this candidate is not safe as a cross-transaction singleton.
    """
    c=index.c
    prior=c.execute("SELECT speaker_id FROM evidence WHERE sha=? AND idx=? AND label=?",(sha,idx,lab)).fetchone()
    if prior:return prior[0]
    if v is None:return None
    try:
        chosen=index.choose(v,used,threshold)
        # If a confirmation changed while scoring, do not update any old
        # center from that stale choice; a fresh anonymous ID is safe.
        if index.generation[-1]!=identity_signature(c):chosen=None
        if chosen is not None:
            cid=index.ids[chosen];old_samples=index.samples[chosen]
            center=normalize_pair(index.vectors[chosen]*min(old_samples,20)+v)
            c.execute("UPDATE speakers SET vector=?,seconds=seconds+?,samples=samples+1 WHERE id=?",(json.dumps(center.tolist()),seconds,cid))
            index.replace(chosen,center,old_samples+1)
        else:
            cid="P-"+uuid.uuid4().hex[:12]
            c.execute("INSERT INTO speakers VALUES(?,?,?,?,?,?,?)",(cid,None,json.dumps(v.tolist()),seconds,1,RECOGNITION,time.time()))
            index.append(cid,np.asarray(v,np.float32).copy())
        c.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?)",(sha,idx,lab,cid,seconds,json.dumps(v.tolist())))
        used.add(cid)
        index.accept_own_write()
        return cid
    except BaseException:
        index.invalidate();raise
