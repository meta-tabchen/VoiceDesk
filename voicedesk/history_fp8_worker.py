"""Local historical continuation; audited BF16 C4 MOSS primary, legacy FP8 C1 supported.

Only new canonical chunks, immutable execution provenance, same semantic key.
Production entry point is explicit --run and a live supervisor lease.
"""
from pathlib import Path
from contextlib import contextmanager,closing
from concurrent.futures import ProcessPoolExecutor,ThreadPoolExecutor
import argparse,collections,ctypes,hashlib,io,json,math,multiprocessing as mp,os,re,sqlite3,time,uuid
import numpy as np
import soundfile as sf
import httpx
import history_worker as hw
import voice_terms
from moss_json_raw_policy import parse_raw,mark_completion
from localized_asr_repair import plan_local_tail,evaluate_local_repairs,local_independent,merge,length
from audit_ablation_policy import fallback_reasons

ROOT=Path(__file__).resolve().parents[1]
DATA=ROOT/"data"
LEASE=DATA/"history-vllm-lease.json"
LOCK=DATA/"history-fp8-worker.lock"
PAUSE=DATA/"history-pause.flag"
PLAN=DATA/"history-plan.json"
URL="http://127.0.0.1:56889"
ALIAS="moss-voicedesk-history-fp8-tensor"  # legacy compatibility
BF16_ALIAS="moss-voicedesk-history-bf16"
FP8_PROFILE="vllm0271-v1-flashinfer-fp8-tensor-audit-s1-ctx12288-mem040"
BF16_PROFILE="vllm0271-v1-flashinfer-bf16-audit-s8-ctx12288-mem060"
FP8_EXECUTION="moss-vllm-fp8-tensor-c1-bf16-kv"
BF16_EXECUTION="moss-vllm-bf16-c4-bf16-kv"
SEMANTIC="itazap/MOSS-Transcribe-Diarize-HF"
RATE=16000
CUT_SECONDS=270
THRESHOLD=.48
QUEUE_LIMIT=4
WORKERS=2
METRICS_WAIT_SECONDS=75
HEARTBEAT_WAIT_SECONDS=135
HEARTBEAT_FRESH_SECONDS=30
HEARTBEAT_MAX_AGE=120
LOCAL_VERIFY_SECONDS=60

class GuardStop(RuntimeError):pass
class Paused(GuardStop):pass
class ResumeConflict(RuntimeError):pass
class LocalInferenceError(RuntimeError):pass

def pid_alive(pid):
    if type(pid) is not int or pid<=0:return False
    if os.name=="nt":
        k=ctypes.WinDLL("kernel32",use_last_error=True)
        k.OpenProcess.restype=ctypes.c_void_p
        k.OpenProcess.argtypes=(ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong)
        handle=k.OpenProcess(0x1000,False,pid)
        if not handle:return False
        try:
            code=ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(ctypes.c_void_p(handle),ctypes.byref(code))) and code.value==259
        finally:k.CloseHandle(ctypes.c_void_p(handle))
    try:os.kill(pid,0);return True
    except OSError:return False

class LeaseGuard:
    def __init__(self,token,supervisor_pid,lease=LEASE,pause=PAUSE,alive=pid_alive,heartbeat=None):
        if not token or not re.fullmatch(r"[0-9a-fA-F]{32}",token):raise GuardStop("Invalid lease token")
        self.token=token;self.pid=supervisor_pid;self.lease=Path(lease);self.pause=Path(pause);self.alive=alive
        self.heartbeat=Path(heartbeat) if heartbeat is not None else (DATA/"history-vllm-heartbeat.json" if self.lease.resolve()==LEASE.resolve() else None)
        d=self.check();self.profile=d["profile"];self.alias=d["alias"]
        self.concurrency=4 if self.profile==BF16_PROFILE else 1
        self.execution_profile=BF16_EXECUTION if self.concurrency==4 else FP8_EXECUTION
    def check(self):
        start=time.monotonic()
        while True:
            d=self._check_identity()
            metrics=d.get("metrics_state","verified");heartbeat=d.get("heartbeat_state","verified")
            if self.heartbeat is not None and self._heartbeat_recovering() and heartbeat=="verified":heartbeat="recovering"
            if metrics==heartbeat=="verified":return d
            elapsed=time.monotonic()-start
            if metrics not in ("verified","recovering") or (metrics=="recovering" and elapsed>=METRICS_WAIT_SECONDS):raise GuardStop("Scheduler metrics unavailable")
            if heartbeat not in ("verified","recovering") or (heartbeat=="recovering" and elapsed>=HEARTBEAT_WAIT_SECONDS):raise GuardStop("Supervisor heartbeat unavailable")
            time.sleep(.5)
    def _heartbeat_recovering(self):
        # Check the Windows-owned heartbeat at each work/commit boundary too;
        # a delayed DrvFS lease update must never allow new work during staleness.
        try:
            d=json.loads(self.heartbeat.read_text(encoding="utf-8-sig"))
            age=time.time()-float(d["updated_unix"])
        except PermissionError:return True  # temporary atomic-replace sharing; wait, never dispatch
        except (OSError,ValueError,TypeError,KeyError):raise GuardStop("No readable supervisor heartbeat") from None
        if d.get("lease_token")!=self.token or d.get("worker_pid")!=self.pid or not -5<=age<=HEARTBEAT_MAX_AGE:
            raise GuardStop("Supervisor heartbeat unavailable")
        return age>HEARTBEAT_FRESH_SECONDS
    def _check_identity(self):
        if self.pause.exists():raise Paused("History pause requested")
        try:d=json.loads(self.lease.read_text(encoding="utf-8-sig"))
        except (OSError,ValueError):raise GuardStop("No readable history lease") from None
        if (d.get("state")!="ready" or d.get("lease_token")!=self.token or d.get("worker_pid")!=self.pid
            or d.get("base_url")!=URL or d.get("port")!=56889
            or d.get("audit_verified") is not True or type(d.get("actual_kv_tokens")) is not int or d["actual_kv_tokens"]<12288
            or not self.alive(self.pid)):
            raise GuardStop("Supervisor/service lease not active")
        profile=d.get("profile")
        if profile==BF16_PROFILE:
            if (d.get("alias")!=BF16_ALIAS or d.get("execution_profile")!=BF16_EXECUTION
                or d.get("max_num_seqs")!=8 or d.get("client_concurrency")!=4):
                raise GuardStop("BF16 execution lease mismatch")
        elif profile==FP8_PROFILE:
            if d.get("alias")!=ALIAS or d.get("execution_profile",FP8_EXECUTION)!=FP8_EXECUTION:
                raise GuardStop("Legacy execution lease mismatch")
        else:raise GuardStop("Unverified precision profile")
        if getattr(self,"profile",profile)!=profile:raise GuardStop("Service profile changed")
        return d

@contextmanager
def exclusive_worker(guard,path=LOCK):
    guard.check()
    p=Path(path)
    try:
        fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
    except FileExistsError:raise GuardStop("History worker lock already exists") from None
    value=json.dumps({"run_id":guard.token,"worker_pid":os.getpid()}).encode("utf-8")
    try:
        with os.fdopen(fd,"wb") as f:f.write(value);f.flush();os.fsync(f.fileno())
        yield
    finally:
        # Delete only the exact lock created by this process; never break a stale/other lock.
        try:
            if p.read_bytes()==value:p.unlink()
        except OSError:pass

@contextmanager
def transaction(db,guard):
    guard.check()
    c=sqlite3.connect(db,timeout=30,isolation_level=None);c.row_factory=sqlite3.Row
    try:
        c.execute("BEGIN IMMEDIATE")
        guard.check()
        yield c
        guard.check()
        c.commit()
    except BaseException:
        c.rollback();raise
    finally:c.close()

def init_provenance(db,guard):
    with transaction(db,guard) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS chunk_execution_provenance(
            sha TEXT NOT NULL,model TEXT NOT NULL,idx INTEGER NOT NULL,
            provenance TEXT NOT NULL, PRIMARY KEY(sha,model,idx))""")

def plan_check(path=PLAN):
    d=json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if d.get("model")!=SEMANTIC or int(d.get("chunk_seconds",0))!=CUT_SECONDS:
        raise GuardStop("History semantic model or canonical cuts changed")
    return d

def samples_equal(seconds,samples):
    return math.isfinite(float(seconds)) and abs(float(seconds)*RATE-samples)<.01

def committed_map(db,sha):
    with closing(sqlite3.connect(db,timeout=30)) as c:
        return {int(i):(float(a),float(d)) for i,a,d in c.execute(
            "SELECT idx,start,duration FROM chunks WHERE sha=? AND model=?",(sha,SEMANTIC))}

def canonical_pending(chunks,existing,guard,state):
    # Existing worker commits in source order. A hole indicates an ambiguous
    # preexisting plan; do not schedule new work before resolving it.
    if sorted(existing)!=list(range(len(existing))):
        raise ResumeConflict("Existing source chunks are not a contiguous prefix")
    seen=set();end=0;count=0
    for idx,(offset,x) in enumerate(chunks):
        guard.check()
        start_s=round(offset*RATE);n=len(x)
        if start_s!=end or not samples_equal(offset,start_s) or n<=0:
            raise ResumeConflict("Canonical chunk sequence not contiguous")
        end=start_s+n;count=idx+1
        if idx in existing:
            a,d=existing[idx]
            if not samples_equal(a,start_s) or not samples_equal(d,n):
                raise ResumeConflict("Existing chunk boundary differs from canonical slicing")
            seen.add(idx);continue
        yield (idx,offset,x)
    if seen!=set(existing):raise ResumeConflict("Existing chunk index missing in canonical source")
    state.update(duration_samples=end,chunk_count=count)

def ensure_source(db,guard,asset,revision,sha,path,timeline):
    with transaction(db,guard) as c:
        row=c.execute("SELECT sha,path FROM sources WHERE asset=? AND revision=?",(asset,revision)).fetchone()
        if row and (row["sha"]!=sha or Path(row["path"]).resolve()!=Path(path).resolve()):
            raise ResumeConflict("Existing source differs from verified local asset")
        if not row:
            c.execute("INSERT INTO sources VALUES(?,?,?,?,?,?,?)",(asset,revision,sha,str(path),json.dumps(timeline),None,"processing"))

def commit_new(db,guard,sha,idx,offset,x,result,independent,provenance,build_tracks=hw.build_tracks,attach=hw.attach_global):
    """Per-chunk speakers/evidence/tracks/result/provenance share one transaction."""
    from voice_identity_policy import hold_identity_view
    from contextlib import ExitStack
    with ExitStack() as identity_view,transaction(db,guard) as c:
        old=c.execute("SELECT start,duration FROM chunks WHERE sha=? AND model=? AND idx=?",(sha,SEMANTIC,idx)).fetchone()
        if old:
            if not samples_equal(old["start"],round(offset*RATE)) or not samples_equal(old["duration"],len(x)):
                raise ResumeConflict("Existing chunk mismatch at commit")
            # Exact previously committed work is never touched, including provenance.
            return False
        if c.execute("SELECT 1 FROM track_chunks WHERE sha=? AND idx=?",(sha,idx)).fetchone() or c.execute(
                "SELECT 1 FROM evidence WHERE sha=? AND idx=?",(sha,idx)).fetchone():
            raise ResumeConflict("Existing track/evidence without matching semantic chunk")
        if c.execute("SELECT 1 FROM chunk_execution_provenance WHERE sha=? AND model=? AND idx=?",(sha,SEMANTIC,idx)).fetchone():
            raise ResumeConflict("Existing provenance without matching chunk")
        before_assign=lambda:identity_view.enter_context(hold_identity_view(db))
        if guard.profile==BF16_PROFILE and build_tracks is hw.build_tracks:
            # Cache lives strictly inside this one chunk's write transaction.
            # No cache crosses commit/rollback or other connection changes.
            from voice_match_index import VoiceMatchIndex,assign_with_index
            index=VoiceMatchIndex(c)
            def assigner(conn,*args):
                if conn is not c:raise RuntimeError("Voice index transaction mismatch")
                return assign_with_index(index,*args)
            try:tracks=build_tracks(c,sha,idx,x,THRESHOLD,result.get("segments",[]),SEMANTIC,independent,assigner=assigner,before_assign=before_assign)
            finally:index.close()
        elif build_tracks is hw.build_tracks:
            tracks=build_tracks(c,sha,idx,x,THRESHOLD,result.get("segments",[]),SEMANTIC,independent,before_assign=before_assign)
        else:tracks=build_tracks(c,sha,idx,x,THRESHOLD,result.get("segments",[]),SEMANTIC,independent)
        result=dict(result,segments=attach([dict(s) for s in result.get("segments",[])],tracks,offset),
                    execution_provenance=provenance)
        c.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?)",(sha,SEMANTIC,idx,offset,len(x)/RATE,json.dumps(result,ensure_ascii=False)))
        c.execute("INSERT INTO chunk_execution_provenance VALUES(?,?,?,?)",(sha,SEMANTIC,idx,json.dumps(provenance,ensure_ascii=False)))
        return True

def _complete_sha_duration(c,sha):
    """An identical verified file already has all committed semantic chunks."""
    candidates=[r[0] for r in c.execute("SELECT DISTINCT duration FROM sources WHERE sha=? AND state='complete' AND duration IS NOT NULL",(sha,))]
    if not candidates:return None
    cursor=0;count=0
    for idx,start,duration in c.execute("SELECT idx,start,duration FROM chunks WHERE sha=? AND model=? ORDER BY idx",(sha,SEMANTIC)):
        n=round(duration*RATE)
        if idx!=count or not samples_equal(start,cursor) or not samples_equal(duration,n) or n<=0:
            return None
        cursor+=n;count+=1
    if not count or not any(samples_equal(d,cursor) for d in candidates):return None
    return cursor/RATE


def complete_sha_duration(db,sha):
    with closing(sqlite3.connect(db,timeout=30)) as c:return _complete_sha_duration(c,sha)


def reuse_complete_source(db,guard,asset,revision,sha):
    """Publish a new source alias for identical bytes with original provenance.

    Ordered writer guarantees a prior scheduled source's finish has committed
    before this marker. Existing complete rows, chunks, tracks and identities
    are deliberately not overwritten.
    """
    with transaction(db,guard) as c:
        duration=_complete_sha_duration(c,sha)
        if duration is None:raise ResumeConflict("Verified SHA has no complete semantic coverage")
        row=c.execute("SELECT sha,state,duration FROM sources WHERE asset=? AND revision=?",(asset,revision)).fetchone()
        if not row or row["sha"]!=sha:raise ResumeConflict("Source alias differs")
        if row["state"]=="complete":
            if row["duration"] is None or not samples_equal(row["duration"],round(duration*RATE)):
                raise ResumeConflict("Existing complete source duration differs")
        else:
            c.execute("UPDATE sources SET duration=?,state='complete' WHERE asset=? AND revision=?",(duration,asset,revision))
        c.execute("DELETE FROM failures WHERE asset=? AND revision=? AND model=?",(asset,revision,SEMANTIC))
    wake_source_identity(db,asset,revision,sha)
    return duration


def wake_source_identity(db,asset,revision,sha):
    # Notification only after the source-complete SQLite transaction commits.
    # The durable queue also discovers completed sources on periodic app ticks.
    p=Path(db).with_name('b6-runtime.json')
    if not p.is_file():return
    try:
        if json.loads(p.read_text('utf-8-sig')).get('source_cpu_enabled') is True:
            from b6_source_worker import kick,note_complete
            note_complete(db,sha,asset,revision,SEMANTIC)
            kick(db)
    except ImportError as exc:
        # The committed source is durable. The app's periodic reconciliation
        # can deliver this notification without restarting ASR.
        print("IDENTITY_WAKE_DEFERRED",json.dumps({"module":exc.name}),flush=True)
    except (OSError,ValueError):pass


def finish_source(db,guard,asset,revision,sha,state):
    with transaction(db,guard) as c:
        rows=list(c.execute("SELECT idx,start,duration FROM chunks WHERE sha=? AND model=? ORDER BY idx",(sha,SEMANTIC)))
        cursor=0
        if len(rows)!=state["chunk_count"]:raise ResumeConflict("Source chunk count incomplete")
        for expected,(idx,start,duration) in enumerate(rows):
            n=round(duration*RATE)
            if idx!=expected or not samples_equal(start,cursor) or not samples_equal(duration,n) or n<=0:
                raise ResumeConflict("Committed source timeline differs")
            cursor+=n
        if cursor!=state["duration_samples"]:raise ResumeConflict("Committed source duration differs")
        c.execute("UPDATE sources SET duration=?,state='complete' WHERE asset=? AND revision=?",(cursor/RATE,asset,revision))
        c.execute("DELETE FROM failures WHERE asset=? AND revision=? AND model=?",(asset,revision,SEMANTIC))
    wake_source_identity(db,asset,revision,sha)

def mark_failed(db,guard,asset,revision,model,error):
    with transaction(db,guard) as c:
        c.execute("INSERT OR REPLACE INTO failures VALUES(?,?,?,?,?)",(asset,revision,model,error,time.time()))
        c.execute("UPDATE sources SET state='failed' WHERE asset=? AND revision=? AND state!='complete'",(asset,revision))

def cpu_prepare(x,full=True):
    # Spawned process owns CPU-only models, no production DB, GPU or native ASR.
    from long_audio import speech_spans
    from qwen_engine import diarize
    t=time.perf_counter();vad=speech_spans(x);v=time.perf_counter()-t
    t=time.perf_counter();turns=diarize(x) if full else [];d=time.perf_counter()-t if full else 0.
    return {"independent_turns":turns,"vad_speech_spans_samples":[[int(a),int(b)] for a,b in vad],
            "vad_seconds":v,"diarize_seconds":d,"full_independent_audit":full}

def metric_snapshot(client):
    # Only numeric Prometheus cumulative generation counters; no request logs.
    try:r=client.get("/metrics",timeout=2)
    except httpx.HTTPError:return None
    if r.status_code!=200:return None
    tokens=None;reasons={}
    for line in r.text.splitlines():
        if line.startswith("vllm:generation_tokens_total{"):
            try:tokens=(tokens or 0)+int(float(line.rsplit(" ",1)[1]))
            except ValueError:return None
        elif line.startswith("vllm:request_success_total{"):
            m=re.search(r'finished_reason="([^"]+)"',line)
            if m:
                try:reasons[m[1]]=reasons.get(m[1],0)+int(float(line.rsplit(" ",1)[1]))
                except ValueError:return None
    return (tokens,reasons) if tokens is not None and reasons else None

def completion_delta(before,after):
    if not before or not after:return (None,None)
    a,rs=before;b,ts=after
    delta={k:ts.get(k,0)-rs.get(k,0) for k in rs.keys()|ts.keys()}
    if b<a or any(v<0 for v in delta.values()) or sum(delta.values())!=1:return (None,None)
    reason=next(k for k,v in delta.items() if v)
    return (b-a,reason)

def group_completion_delta(before,after,count):
    if not before or not after:return None
    a,rs=before;b,ts=after
    delta={k:ts.get(k,0)-rs.get(k,0) for k in rs.keys()|ts.keys()}
    if b<a or any(v<0 for v in delta.values()) or sum(delta.values())!=count:return None
    return dict(generated_tokens=b-a,finished_reasons={k:v for k,v in delta.items() if v},finished_requests=count)

class HistoryClient:
    def __init__(self,guard,client=None):
        self.guard=guard
        self.client=client or httpx.Client(base_url=URL,timeout=900,trust_env=False,follow_redirects=False)
    def verify(self):
        self.guard.check()
        deadline=time.monotonic()+LOCAL_VERIFY_SECONDS
        while True:
            self.guard.check()
            try:
                health=self.client.get("/health",timeout=5);health.raise_for_status()
                r=self.client.get("/v1/models",timeout=5);r.raise_for_status()
                if [z["id"] for z in r.json()["data"]]!=[self.guard.alias]:
                    raise GuardStop("Local unique model identity failed")
                return
            except (httpx.TimeoutException,httpx.NetworkError) as exc:
                if time.monotonic()>=deadline:raise GuardStop("Local service unavailable") from exc
                time.sleep(.5)
            except (httpx.HTTPError,ValueError,KeyError):raise GuardStop("Local service unavailable") from None
    def _request(self,x):
        self.guard.check()
        if len(x)==0:raise LocalInferenceError("Empty audio")
        b=io.BytesIO();sf.write(b,x,RATE,format="WAV",subtype="PCM_16")
        cap=min(32768,max(512,int(len(x)/RATE*16)))
        t=time.perf_counter()
        self.guard.check()
        try:r=self.client.post("/v1/audio/transcriptions",
                data={**voice_terms.params(),"model":self.guard.alias,"response_format":"json","temperature":"0","max_completion_tokens":str(cap)},
                files={"file":("history.wav",b.getvalue(),"audio/wav")})
        except httpx.HTTPError:raise GuardStop("Local inference connection failed") from None
        elapsed=time.perf_counter()-t
        self.guard.check()
        if r.status_code!=200:
            if r.status_code in (401,403,404,429,503):raise GuardStop("Dedicated inference service unavailable")
            if self.guard.concurrency==1:raise LocalInferenceError(f"Local ASR HTTP {r.status_code}")
            return dict(raw="",http_status=r.status_code,response_error="framework_http_failure",budget=cap,http_wall_s=elapsed)
        try:
            raw=r.json()["text"]
            if not isinstance(raw,str):raise ValueError()
        except (ValueError,KeyError,TypeError):
            if self.guard.concurrency==1:raise LocalInferenceError("Invalid JSON raw response") from None
            return dict(raw="",http_status=502,response_error="invalid_json_raw_response",budget=cap,http_wall_s=elapsed)
        return dict(raw=raw,http_status=200,budget=cap,http_wall_s=elapsed)
    def infer_group(self,arrays):
        """Exclusive service counters are group evidence, not per-request truth."""
        count=len(arrays)
        if not 0<count<=self.guard.concurrency:raise ValueError("Invalid history raw group")
        self.guard.check();prior=metric_snapshot(self.client)
        if count==1:rows=[self._request(arrays[0])]
        else:
            with ThreadPoolExecutor(max_workers=count,thread_name_prefix="history-raw") as pool:
                rows=list(pool.map(self._request,arrays))
        self.guard.check();delta=None
        if prior:
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                delta=group_completion_delta(prior,metric_snapshot(self.client),count)
                if delta is not None:break
                time.sleep(.15)
        group_id=uuid.uuid4().hex
        for row in rows:
            reason=None;tokens=None;source="unknown_group_counters"
            if delta is not None and row["http_status"]==200:
                finished=delta["finished_reasons"]
                if len(finished)==1:
                    reason=next(iter(finished));source="single_exclusive_counter" if count==1 else "unanimous_exclusive_group_counter"
                else:source="mixed_group_counters"
                if count==1:tokens=delta["generated_tokens"]
            row.update(termination_reason=reason,generated_tokens=tokens,finish_evidence_source=source,
                raw_group_id=group_id,raw_group_size=count,raw_group_counters=delta)
        return rows
    def infer(self,x):return self.infer_group([x])[0]
    def close(self):self.client.close()

def result_from_raw(raw,x,pre):
    speech=length((z["start"],z["end"]) for z in pre["independent_turns"]) if pre.get("full_independent_audit",True) else None
    vad=length((a/RATE,b/RATE) for a,b in pre["vad_speech_spans_samples"])
    out=mark_completion(parse_raw(raw["raw"],len(x)/RATE,speech,vad),raw["termination_reason"])
    if raw["termination_reason"] is None:
        out.update(asr_review_required=True)
        out.setdefault("review_reason","unknown_framework_termination")
    if raw.get("http_status",200)!=200:
        out.update(asr_review_required=True,raw_http_status=raw["http_status"],review_reason=raw.get("response_error","framework_http_failure"))
    out["framework_generation"]={k:raw.get(k) for k in ("termination_reason","generated_tokens","budget","http_wall_s","http_status","finish_evidence_source","raw_group_id","raw_group_size","raw_group_counters")}
    return out

def repair_result(client,x,pre,raw):
    initial=result_from_raw(raw,x,pre)
    plan=plan_local_tail(initial,pre["independent_turns"],len(x),min_missing=3.)
    attempts=[]
    for w in plan.windows:
        client.guard.check()
        local=local_independent(pre["independent_turns"],w,RATE)
        vad=[[max(a,w.start_sample)-w.start_sample,min(b,w.stop_sample)-w.start_sample]
              for a,b in pre["vad_speech_spans_samples"] if min(b,w.stop_sample)>max(a,w.start_sample)]
        z=x[w.start_sample:w.stop_sample]
        try:attempts.append({"response":result_from_raw(client.infer(z),z,{"independent_turns":local,"vad_speech_spans_samples":vad})})
        except LocalInferenceError as e:attempts.append({"error":type(e).__name__})
    return evaluate_local_repairs(initial,plan,attempts,len(x))

def cpu_fallback(x):
    from qwen_engine import diarize
    t=time.perf_counter();turns=diarize(x)
    return turns,time.perf_counter()-t

def repair_result_moss(client,x,pre,raw,cpu):
    initial=result_from_raw(raw,x,pre)
    guard_turns=[dict(start=a/RATE,end=b/RATE,speaker="VAD_ACTIVITY_ONLY") for a,b in pre["vad_speech_spans_samples"]]
    plan=plan_local_tail(initial,guard_turns,len(x),min_missing=3.)
    attempts=[]
    for w in plan.windows:
        client.guard.check()
        vad=[[max(a,w.start_sample)-w.start_sample,min(b,w.stop_sample)-w.start_sample]
              for a,b in pre["vad_speech_spans_samples"] if min(b,w.stop_sample)>max(a,w.start_sample)]
        z=x[w.start_sample:w.stop_sample]
        try:
            rr=client.infer(z)
            if rr.get("http_status",200)!=200:attempts.append({"error":rr.get("response_error","framework_http_failure")})
            else:attempts.append({"response":result_from_raw(rr,z,{"independent_turns":[],"vad_speech_spans_samples":vad,"full_independent_audit":False})})
        except LocalInferenceError as e:attempts.append({"error":type(e).__name__})
    result=evaluate_local_repairs(initial,plan,attempts,len(x))
    reasons=fallback_reasons(raw,result,pre["vad_speech_spans_samples"],RATE)
    result.update(independent_audit_status="moss_primary_no_fallback",missing_full_independent_audit=True,
                  provisional_voiceprint_only=True,fallback_reasons=reasons,raw_http_status=raw.get("http_status",200))
    if reasons:
        client.guard.check()
        turns,seconds=cpu.submit(cpu_fallback,x).result()
        pre["diarize_seconds"]=seconds;pre["independent_turns"]=turns
        result.update(independent_audit_status="fallback_independent_evidence",fallback_independent_turns=turns,
                      fallback_turns_timebase="chunk-relative",fallback_independent_evidence_only=True,
                      asr_review_required=True)
        result.setdefault("review_reason","fallback_independent_evidence_only")
        guard_turns=turns
    # No independent identity assertion: on normal MOSS only VAD constrains
    # crops; on fallback the independent intervals are separate evidence.
    pre["guard_turns"]=guard_turns
    return result

def provenance(guard,raw,pre,result=None):
    newer=guard.profile==BF16_PROFILE
    precision="bf16" if newer else "fp8-per-tensor-w8a8"
    return {"schema":"history-bf16-c4-v2" if newer else "history-fp8-v1","framework":"vllm","profile":guard.profile,
            "execution_profile":guard.execution_profile,"decode_precision":precision,"kv_precision":"bf16","repair_precision":precision,
            "strategy":"json_raw_moss_primary_vad_local_tail_fallback" if newer else "json_raw_full_audit_local_tail",
            "semantic_model":SEMANTIC,"chunk_seconds":CUT_SECONDS,"cpu_producers":WORKERS,"diar_threads":2,
            "run_id":guard.token,"recorded_at":time.time(),"raw_finish_reason":raw["termination_reason"],
            "raw_generated_tokens":raw["generated_tokens"],"raw_max_tokens":raw["budget"],
            "raw_group_id":raw.get("raw_group_id"),"raw_group_size":raw.get("raw_group_size",1),"finish_evidence_source":raw.get("finish_evidence_source"),
            "raw_group_counters":raw.get("raw_group_counters"),"raw_http_status":raw.get("http_status",200),
            "independent_audit_status":(result or {}).get("independent_audit_status","full_independent_audit" if not newer else "unknown"),
            "fallback_reasons":(result or {}).get("fallback_reasons",[]),
            "cpu_vad_seconds":pre["vad_seconds"],"cpu_diar_seconds":pre["diarize_seconds"]}

def pipeline(pending,cpu,client,commit,guard):
    """Bounded preflight queue, single GPU lane, ordered single writer."""
    items=iter(pending);queue=collections.deque();ready=collections.deque();stores=collections.deque()
    exhausted=False
    def fill():
        nonlocal exhausted
        while not exhausted and len(queue)+len(ready)<QUEUE_LIMIT:
            guard.check()
            item=next(items,None)
            if item is None:exhausted=True;break
            queue.append((item,cpu.submit(cpu_prepare,item[2])))
    with ThreadPoolExecutor(max_workers=1,thread_name_prefix="history-store") as store:
        def post(wait=False):
            while ready and (wait or ready[0][1].done()):
                guard.check()
                item,f,raw=ready.popleft();pre=f.result()
                result=repair_result(client,item[2],pre,raw)
                if len(stores)>=2:stores.popleft().result()
                stores.append(store.submit(commit,item,result,pre,provenance(guard,raw,pre)))
        try:
            fill()
            while queue:
                guard.check()
                item,f=queue.popleft();raw=client.infer(item[2])
                ready.append((item,f,raw))
                post()
                if len(ready)>=QUEUE_LIMIT:post(wait=True)
                fill()
            post(wait=True)
            while stores:stores.popleft().result()
        except BaseException:
            for _,f in queue:f.cancel()
            for _,f,_ in ready:f.cancel()
            for f in stores:f.cancel()
            raise

def pipeline_c4(events,cpu,client,commit,guard,local_queue_pending=None,service_local_queue=None):
    """Bounded across-source waves; one GPU group then serial local repair;
    one ordered writer, including source-finish markers. No prior chunk overwrite."""
    iterator=iter(events);stores=collections.deque();exhausted=False
    with ThreadPoolExecutor(max_workers=1,thread_name_prefix="history-store") as writer:
        while not exhausted:
            guard.check();wave=[];chunks=[];futures=[]
            # Markers occupy bounded slots but never consume GPU requests.
            while len(chunks)<QUEUE_LIMIT and len(wave)<2*QUEUE_LIMIT:
                guard.check()
                item=next(iterator,None)
                if item is None:exhausted=True;break
                wave.append(item)
                if item["kind"]=="chunk":
                    chunks.append(item);futures.append(cpu.submit(cpu_prepare,item["x"],False))
            if not wave:break
            try:
                raws=client.infer_group([z["x"] for z in chunks]) if chunks else []
                if len(raws)!=len(chunks):raise LocalInferenceError("Raw wave lost windows")
                index=0
                for item in wave:
                    guard.check()
                    if item["kind"]=="chunk":
                        pre=futures[index].result();raw=raws[index];index+=1
                        result=repair_result_moss(client,item["x"],pre,raw,cpu)
                        prov=provenance(guard,raw,pre,result)
                    else:result=pre=prov=None
                    if len(stores)>=2:stores.popleft().result()
                    stores.append(writer.submit(commit,item,result,pre,prov))
                    if stores[0].done():stores.popleft().result()
            except BaseException:
                for f in futures:f.cancel()
                for f in stores:f.cancel()
                raise
            if local_queue_pending is not None and local_queue_pending():
                # Pause the history wave lane only at an ordered durable
                # boundary; no local job overlaps raw/repair or a history write.
                while stores:stores.popleft().result()
                service_local_queue()
        while stores:stores.popleft().result()

def process_local_imports(cpu,client,guard):
    """Consume dedicated local queue under same verified lease.
    Uploads remain separate anonymous work; no history candidates/false Auday IDs."""
    import local_import_queue as q
    stats={"local_completed":0,"local_failed":0}
    while True:
        guard.check()
        job=q.claim_next(ROOT,guard.token,guard.pid)
        if job is None:return stats
        segments=[];unplaced=[];chunk_prov=[];fallback_count=0;repair_count=0;review_chunks=0;review=False;duration=0.
        def events():
            for idx,(offset,x) in enumerate(hw.audio_chunks(job["wav_path"],CUT_SECONDS)):
                guard.check()
                yield dict(kind="chunk",idx=idx,offset=offset,x=x)
        def store(item,result,pre,prov):
            nonlocal fallback_count,repair_count,review_chunks,review,duration
            guard.check()
            offset=item["offset"];idx=item["idx"];duration=offset+len(item["x"])/RATE
            for z in result.get("segments",[]):
                row=dict(z,start=float(z["start"])+offset,end=float(z["end"])+offset)
                if row.get("speaker"):row["speaker"]=f"chunk{idx}/{row['speaker']}"
                row["global_id"]=None;segments.append(row)
            for z in result.get("unplaced_segments",[]):
                unplaced.append(dict(z,chunk_idx=idx,chunk_offset_s=offset,timebase="chunk-relative"))
            fallback_count+=bool(result.get("fallback_reasons"));review|=bool(result.get("asr_review_required"));review_chunks+=bool(result.get("asr_review_required"));repair_count+=len(result.get("local_repair_attempts",[]))
            chunk_prov.append(dict(prov,chunk_idx=idx,chunk_offset_s=offset,chunk_duration_s=len(item["x"])/RATE,
                raw_transcript=result.get("raw_transcript"),local_repair_attempts=result.get("local_repair_attempts",[]),
                fallback_independent_turns=result.get("fallback_independent_turns",[])))
            q.report_progress(ROOT,job,guard.token,guard.pid,duration,idx+1)
        try:
            pipeline_c4(events(),cpu,client,store,guard)
            guard.check()
            if abs(duration-float(job["duration"]))>1.:raise ResumeConflict("Local upload decoded duration differs")
            prov={"schema":"local-upload-bf16-c4-v1","execution_profile":guard.execution_profile,"profile":guard.profile,
                  "backend":"vllm-json-raw","global_identity_pending":True,"chunks":len(chunk_prov),"fallback_count":fallback_count,
                  "chunk_provenance":chunk_prov,"repair_count":repair_count,"review_chunks":review_chunks,"no_speech_detected":False}
            q.complete(ROOT,job,guard.token,guard.pid,segments,prov,review_required=review or bool(unplaced),unplaced_segments=unplaced)
            stats["local_completed"]+=1
            print("LOCAL_IMPORT_COMPLETE",json.dumps({"completed":stats["local_completed"],"review_required":review or bool(unplaced)}),flush=True)
        except GuardStop:
            # Preserve live claim for retry; stale owner may be reclaimed by
            # next supervisor if release is no longer valid.
            try:q.release(ROOT,job,guard.token,guard.pid)
            except Exception:pass
            raise
        except Exception as exc:
            guard.check();q.fail(ROOT,job,guard.token,guard.pid,type(exc).__name__)
            stats["local_failed"]+=1
            print("LOCAL_IMPORT_FAILED",json.dumps({"failed":stats["local_failed"],"error_type":type(exc).__name__}),flush=True)
            # Do not infinitely retry a failed upload in the same lease.
            return stats

def run_history_c4(db,guard,client):
    """Enumerate verified sources; allow small recordings to share one C4 wave."""
    stats={"new_chunks":0,"assets_completed":0,"assets_failed":0,"assets_reused":0}
    def events():
        scheduled=set()  # finish markers precede reuse markers in the ordered writer
        for asset in hw.assets():
            guard.check()
            aid=asset["id"];rev=str(asset.get("contentRevision") or asset.get("sha256") or "unknown")
            try:
                p,sha,timeline=hw.local_asset(asset)
                ensure_source(db,guard,aid,rev,sha,p,timeline)
                if sha in scheduled or complete_sha_duration(db,sha) is not None:
                    yield dict(kind="reuse",asset=aid,revision=rev,sha=sha)
                    continue
                existing=committed_map(db,sha);state={}
                for idx,offset,x in canonical_pending(hw.audio_chunks(p,CUT_SECONDS),existing,guard,state):
                    yield dict(kind="chunk",asset=aid,revision=rev,sha=sha,idx=idx,offset=offset,x=x)
                yield dict(kind="finish",asset=aid,revision=rev,sha=sha,state=state)
                scheduled.add(sha)
            except GuardStop:raise
            except Exception as exc:
                # Ordered failure marker retains earlier committed chunks and
                # marks the version incomplete; boundary conflict is fatal.
                yield dict(kind="failed",asset=aid,revision=rev,error_type=type(exc).__name__,fatal=isinstance(exc,ResumeConflict))
                if isinstance(exc,ResumeConflict):return
    def commit(item,result,pre,prov):
        guard.check()
        if item["kind"]=="chunk":
            if commit_new(db,guard,item["sha"],item["idx"],item["offset"],item["x"],result,pre["guard_turns"],prov):
                stats["new_chunks"]+=1
                print("CHUNK_COMPLETE",json.dumps({"new_committed_chunks":stats["new_chunks"],"review_required":bool(result.get("asr_review_required")),
                     "fallback_used":bool(result.get("fallback_reasons")),"raw_group_size":prov["raw_group_size"]}),flush=True)
        elif item["kind"]=="finish":
            finish_source(db,guard,item["asset"],item["revision"],item["sha"],item["state"])
            stats["assets_completed"]+=1;print(json.dumps(stats),flush=True)
        elif item["kind"]=="reuse":
            reuse_complete_source(db,guard,item["asset"],item["revision"],item["sha"])
            stats["assets_completed"]+=1;stats["assets_reused"]+=1
            print(json.dumps(stats),flush=True)
        elif item["kind"]=="failed":
            mark_failed(db,guard,item["asset"],item["revision"],SEMANTIC,item["error_type"])
            stats["assets_failed"]+=1
            print(json.dumps({"asset_failure_type":item["error_type"],**stats}),flush=True)
            if item["fatal"]:raise ResumeConflict("Source boundary/evidence conflict")
    with ProcessPoolExecutor(max_workers=WORKERS,mp_context=mp.get_context("spawn")) as pool:
        import local_import_queue as local_queue
        def pending_upload():return local_queue.queue_counts(ROOT).get("remaining",0)>0
        local_stats={"local_completed":0,"local_failed":0}
        def drain_uploads():
            counts=process_local_imports(pool,client,guard)
            for key,value in counts.items():local_stats[key]+=value
        if pending_upload():drain_uploads()
        pipeline_c4(events(),pool,client,commit,guard,
            local_queue_pending=pending_upload,service_local_queue=drain_uploads)
        if pending_upload():drain_uploads()
        stats.update(local_stats)
    print(json.dumps({"status":"incomplete" if stats["assets_failed"] or stats["local_failed"] else "complete",**stats}),flush=True)
    return 2 if stats["assets_failed"] or stats["local_failed"] else 0

def run_history(db,guard):
    guard.check()
    if guard.execution_profile!=BF16_EXECUTION or guard.concurrency!=4:
        raise GuardStop("Retired history execution profile")
    plan_check();client=HistoryClient(guard)
    try:
        client.verify();hw.init(db);init_provenance(db,guard)
        return run_history_c4(db,guard,client)
    finally:client.close()


def read_status(db):
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro",uri=True)) as c:
        prov=c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='chunk_execution_provenance'").fetchone()[0]
        count=c.execute("SELECT COUNT(*) FROM chunk_execution_provenance WHERE model=?",(SEMANTIC,)).fetchone()[0] if prov else 0
        return {"chunks":c.execute("SELECT COUNT(*) FROM chunks WHERE model=?",(SEMANTIC,)).fetchone()[0],
          "new_fp8_provenance":count,  # retained compatibility count, all audited framework executions
          "framework_execution_provenance":count,
          "completed_sources":c.execute("SELECT COUNT(*) FROM sources WHERE state='complete'").fetchone()[0],
          "paused":PAUSE.exists()}

def main():
    p=argparse.ArgumentParser();mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run",action="store_true");mode.add_argument("--status",action="store_true")
    p.add_argument("--db",type=Path,default=hw.DB);p.add_argument("--lease-token");p.add_argument("--worker-pid",type=int)
    a=p.parse_args()
    if a.status:print(json.dumps(read_status(a.db)));return
    if a.db.resolve()!=hw.DB.resolve():raise GuardStop("Actual worker requires canonical history DB")
    guard=LeaseGuard(a.lease_token,a.worker_pid)
    if guard.execution_profile!=BF16_EXECUTION:raise GuardStop("Retired history execution profile")
    with exclusive_worker(guard):return run_history(a.db,guard)

if __name__=="__main__":
    try:raise SystemExit(main())
    except Paused:
        print("HISTORY_PAUSED_AT_COMMITTED_CHUNK",flush=True)
        raise SystemExit(0)
    except Exception as exc:
        print(json.dumps({"status":"stopped","error_type":type(exc).__name__,
                          **({"missing_module":exc.name} if isinstance(exc,ImportError) else {})}),flush=True)
        raise SystemExit(1)
