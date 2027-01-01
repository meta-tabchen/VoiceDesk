"""Read-only progress and cooperative, project-scoped history task control."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None

ROOT = Path(__file__).resolve().parents[1]
NATIVE_MODEL = "itazap/MOSS-Transcribe-Diarize-HF"
NATIVE_PROFILE = "native-moss"
FP8_PROFILE = "moss-vllm-fp8-tensor-c1-bf16-kv"
BF16_PROFILE = "moss-vllm-bf16-c4-bf16-kv"
VLLM_PROFILES = (FP8_PROFILE, BF16_PROFILE)
HISTORY_VLLM_RESERVATIONS = ("history-vllm-heartbeat.json", "history-vllm-lease.json")


def bf16_gpu_ready():
    """Cheap Windows-side gate; WSL rechecks three safe samples before allocation."""
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=memory.free,memory.used,utilization.gpu",
                                 "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                check=True, timeout=5, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        free, used, util = (int(v.strip()) for v in result.stdout.strip().split(","))
        return free >= 9500 and util <= 2 and used < 11264
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def history_vllm_reserved(data):
    """Fail closed on either marker, including stale/malformed content."""
    return any((data / name).exists() for name in HISTORY_VLLM_RESERVATIONS)
PAUSE_OWNER = "voicedesk-task-control-v1"
KNOWN_LOG = "history-run-final-native.log"
CONTROL_LOG_PATTERN = re.compile(r"history-run-control-[0-9a-f]{32}\.log\Z")


class TaskConflict(Exception):
    pass


class TaskUnavailable(Exception):
    pass


def _json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _iso(timestamp):
    return dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).isoformat() if timestamp is not None else None


def _same_path(a, b):
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except (OSError, ValueError, TypeError):
        return False


def _arg(args, name):
    if name in args:
        i = args.index(name)
        return args[i + 1] if i + 1 < len(args) else None
    prefix = name + "="
    return next((arg[len(prefix):] for arg in args if arg.startswith(prefix)), None)


def _has_arg(args, name):
    return name in args or any(arg.startswith(name + "=") for arg in args)


def discover_workers(root, selected_model, hint_pid=None):
    """Identify production scripts from this project; collapse venv launcher/child."""
    if psutil is None:
        return {"verified": False, "pid": None, "process_count": 0, "logical_workers": 0,
                "identity": None, "uncertain": True}
    wanted = {"history_worker.py": NATIVE_PROFILE, "history_fp8_supervisor.py": FP8_PROFILE}
    db = root / "data" / "history.sqlite"
    matched = {}
    uncertain = False
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            pid = proc.info["pid"]
            name = (proc.info.get("name") or "").lower()
            if not name.startswith("python") and pid != hint_pid:
                continue
            try:
                args = proc.cmdline()
                positions = [i for i, a in enumerate(args) if Path(a.strip('"')).name.lower() in wanted]
                if not positions:
                    continue
                script_i = positions[0]
                script = Path(args[script_i].strip('"'))
                if not script.is_absolute():
                    try:
                        script = Path(proc.cwd()) / script
                    except (psutil.AccessDenied, OSError):
                        uncertain = True
                        continue
                script_name = script.name.lower()
                if not _same_path(script, root / "voicedesk" / script_name):
                    continue
                role = wanted[script_name]
                opts = args[script_i + 1:]
                if script_name == "history_fp8_supervisor.py":
                    role = _arg(opts, "--execution-profile") or FP8_PROFILE
                    if role not in VLLM_PROFILES:
                        uncertain = True
                        continue
                if _has_arg(opts, "--status") or _has_arg(opts, "--fixture"):
                    continue
                db_arg = _arg(opts, "--db")
                if db_arg:
                    explicit = Path(db_arg)
                    if not explicit.is_absolute():
                        explicit = Path(proc.cwd()) / explicit
                    if not _same_path(explicit, db):
                        continue
                model = _arg(opts, "--model")
                if not model or (selected_model and model != selected_model):
                    uncertain = True
                    continue
                matched[pid] = (proc.ppid(), proc.create_time(), role)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except (psutil.AccessDenied, OSError, ValueError):
                if pid == hint_pid:
                    uncertain = True
    except (psutil.Error, OSError):
        uncertain = True
    roots = [pid for pid, (ppid, _, _) in matched.items() if ppid not in matched]
    primary = roots[0] if len(roots) == 1 else None
    active_profile = matched[primary][2] if primary is not None else None
    if primary is not None and len(matched) > 1:
        primary = hint_pid if hint_pid in matched and matched[hint_pid][2] == active_profile else primary
    uncertain = uncertain or len(roots) > 1 or bool(matched and not roots)
    return {
        "verified": bool(primary is not None and not uncertain),
        "pid": primary if not uncertain else None, "process_count": len(matched),
        "logical_workers": len(roots),
        "identity": (primary, matched[primary][1]) if primary is not None and not uncertain else None,
        "uncertain": uncertain, "execution_profile": active_profile if not uncertain else None,
    }


@contextlib.contextmanager
def project_lock(path):
    """Nonblocking cross-process advisory lock; never delete the lock sentinel."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as file:
        file.seek(0, os.SEEK_END)
        if file.tell() == 0:
            file.write(b"0")
            file.flush()
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TaskConflict("其他任务控制操作正在处理，请稍后重试。") from exc
        try:
            yield
        finally:
            file.seek(0)
            if os.name == "nt":
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _atomic_json(path, data):
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def _read_progress(root, plan):
    """SQLite mode=ro, aggregates only; never return record IDs or transcript text."""
    result = {
        "catalog_assets": plan.get("assetCount") if plan else None,
        "catalog_seconds": plan.get("estimatedSeconds") if plan else None,
        "processed_seconds": None, "completed_sources": None,
        "chunks": None, "failures": None, "review_chunks": None,
    }
    db = root / "data" / "history.sqlite"
    if not db.is_file():
        if plan:
            result.update(processed_seconds=0.0, completed_sources=0, chunks=0, failures=0, review_chunks=0)
        return result, bool(plan)
    if not plan:
        return result, False
    try:
        with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            row = conn.execute(
                """SELECT COALESCE(SUM(duration),0), COUNT(*),
                COALESCE(SUM(CASE WHEN json_extract(result,'$.tail_speech_review_seconds')>=6
                    OR json_extract(result,'$.asr_review_required')=1 THEN 1 ELSE 0 END),0)
                FROM chunks WHERE model=?""", (plan["model"],)
            ).fetchone()
            complete = conn.execute("SELECT COUNT(*) FROM sources WHERE state='complete'").fetchone()[0]
            failures = conn.execute("SELECT COUNT(*) FROM failures WHERE model=?", (plan["model"],)).fetchone()[0]
            result.update(processed_seconds=float(row[0]), chunks=row[1], review_chunks=row[2],
                          completed_sources=complete, failures=failures)
    except (OSError, sqlite3.Error, ValueError):
        return result, False
    return result, True


def _tail_stage(log):
    """Whitelist aggregate event names; never expose a log line, path or model text."""
    if not log.is_file():
        return {"latest_event": None, "latest_event_at": None, "log_commit_at": None, "stage_samples": 0}
    try:
        with log.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - 128 * 1024)
            f.seek(start)
            raw = f.read()
        if raw.startswith(b"\xff\xfe") or b"\x00" in raw[:100]:
            lines = raw.decode("utf-16le", "replace").lstrip("\ufeff").splitlines()
        else:
            lines = raw.decode("utf-8", "replace").splitlines()
        if start and lines:
            lines = lines[1:]
        mtime = log.stat().st_mtime
    except OSError:
        return {"latest_event": None, "latest_event_at": None, "log_commit_at": None, "stage_samples": 0}
    known = {
        "HISTORY_BATCH_RUNNING", "HISTORY_PAUSED_AT_COMMITTED_CHUNK",
        "WAITING_FOR_HISTORY_UI", "WAITING_FOR_REQUESTED_BENCHMARK",
        "CHUNK_COMPLETE", "STAGE_SECONDS", "ASSET_COMPLETE",
        "ASSET_ALREADY_COMPLETE", "ASSET_FAILED", "HISTORY_SERVICE_STARTING", "HISTORY_SERVICE_READY", "HISTORY_SERVICE_FAILED",
    }
    events = []
    stages = 0
    for line in lines:
        parts = line.strip().split(maxsplit=1)
        if not parts or parts[0] not in known:
            continue
        events.append(parts[0])
        if parts[0] == "STAGE_SECONDS" and len(parts) == 2:
            try:
                d = json.loads(parts[1])
                if isinstance(d, dict) and float(d["audio"]) > 0:
                    stages += 1
            except (ValueError, TypeError, KeyError):
                pass
    latest = events[-1] if events else None
    end_event = lines[-1].strip().split(maxsplit=1)[0] if lines and lines[-1].strip() else None
    end_known = latest is not None and end_event == latest
    committed = end_known and latest in {"CHUNK_COMPLETE", "STAGE_SECONDS", "ASSET_COMPLETE"}
    return {"latest_event": latest, "latest_event_at": _iso(mtime) if end_known else None,
            "log_commit_at": _iso(mtime) if committed else None, "stage_samples": stages}



class TaskController:
    def __init__(self, root=ROOT, *, process_probe=None, launch=None, clock=None, python_path=None, gpu_ready=None):
        self.root = Path(root).resolve()
        self.data = self.root / "data"
        self.pause_path = self.data / "history-pause.flag"
        self.lock_path = self.data / ".history-control.lock"
        self.pid_path = self.root / "history-prefetch.pid"
        self.launch_path = self.data / "history-control-launch.json"
        self.python = Path(python_path) if python_path else self.root / ".venv" / "Scripts" / "python.exe"
        self.probe = process_probe or discover_workers
        self.launch = launch or self._spawn
        self.gpu_ready = gpu_ready or bf16_gpu_ready
        self.clock = clock or time.time
        self._mutex = threading.RLock()
        self._samples = deque()
        self._sample_identity = None
        self._last_observed_progress = None
        self._last_progress_value = None
        self._pending_until = 0.0
        self._confirmed_pid = None
        self._child = None

    def _plan(self):
        try:
            plan = _json(self.data / "history-plan.json")
            if plan["model"] != NATIVE_MODEL:
                return None
            plan["execution_profile"] = plan.get("execution_profile", NATIVE_PROFILE)
            if plan["execution_profile"] not in (NATIVE_PROFILE, *VLLM_PROFILES):
                return None
            plan["threshold"] = float(plan["threshold"])
            plan["chunk_seconds"] = int(plan["chunk_seconds"])
            plan["assetCount"] = int(plan["assetCount"])
            plan["estimatedSeconds"] = float(plan["estimatedSeconds"])
            if not 0 <= plan["threshold"] <= 1 or not 45 <= plan["chunk_seconds"] <= 300:
                return None
            if plan["assetCount"] < 1 or not math.isfinite(plan["estimatedSeconds"]) or plan["estimatedSeconds"] <= 0:
                return None
            return plan
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            return None

    def _archive_verified(self):
        try:
            data = _json(self.data / "audio-verified.json")
            plan = self._plan()
            fingerprint = plan.get("catalog_fingerprint") if plan else None
            return (data.get("verified_all") is True and data.get("missing") == 0 and
                    (not fingerprint or data.get("catalog_fingerprint") == fingerprint))
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def _hint(self):
        try:
            pid = int(self.pid_path.read_text(encoding="utf-8-sig").strip())
            return pid if pid > 0 else None
        except (OSError, ValueError):
            return None

    def _pause_marker(self):
        try:
            raw = self.pause_path.read_bytes()
        except FileNotFoundError:
            return {"requested": False, "owned": False}, None
        except OSError:
            return {"requested": True, "owned": False}, None
        try:
            obj = json.loads(raw.decode("utf-8"))
            token = obj["token"]
            owned = (obj.get("owner") == PAUSE_OWNER and isinstance(token, str)
                     and uuid.UUID(token).hex == token)
        except (ValueError, TypeError, KeyError, AttributeError):
            owned = False
        return {"requested": True, "owned": owned}, raw

    def _benchmark_blocked(self):
        return any((self.data / f).exists() for f in ("gpu-benchmark.flag", "history-benchmark-hold.flag"))

    def _pending(self, now):
        if now < self._pending_until:
            return True
        try:
            meta = _json(self.launch_path)
            started = dt.datetime.fromisoformat(meta["started_at"]).timestamp()
            return (0 <= now - started < 30 and meta["pid"] == self._hint() and
                    meta["pid"] != self._confirmed_pid)
        except (OSError, ValueError, TypeError, KeyError):
            return False

    def _log(self, worker):
        try:
            meta = _json(self.launch_path)
            name = meta["log"]
            managed = self.root / name
            if CONTROL_LOG_PATTERN.fullmatch(name) and managed.is_file():
                if worker.get("pid") == meta.get("pid") or not worker.get("verified"):
                    return managed
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return self.root / KNOWN_LOG

    def _rate(self, worker, state, progress, now):
        result = {"audio_seconds_per_wall_second": None, "source": None, "window_seconds": None,
                  "observed_audio_seconds": None, "stage_samples": 0}
        n = progress.get("processed_seconds")
        chunks = progress.get("chunks")
        if n is not None and self._last_progress_value is not None and n > self._last_progress_value:
            self._last_observed_progress = _iso(now)
        self._last_progress_value = n
        identity = worker.get("identity")
        if state != "running" or identity is None or n is None or chunks is None:
            self._samples.clear()
            self._sample_identity = None
            return result
        if identity != self._sample_identity:
            self._samples.clear()
            self._sample_identity = identity
        if self._samples and (now < self._samples[-1][0] or n < self._samples[-1][1]):
            self._samples.clear()
        # A real wall-time window across at least two commits, not a sum of overlapping stage durations.
        if not self._samples or now - self._samples[-1][0] >= 15:
            self._samples.append((now, n, chunks))
        while self._samples and now - self._samples[0][0] > 1800:
            self._samples.popleft()
        if self._samples:
            t0, n0, c0 = self._samples[0]
            elapsed, delta = now - t0, n - n0
            if elapsed >= 120 and delta > 0 and chunks - c0 >= 2:
                result.update(audio_seconds_per_wall_second=round(delta / elapsed, 4),
                              source="committed_audio_delta", window_seconds=round(elapsed, 1),
                              observed_audio_seconds=round(delta, 1))
        return result

    def status(self):
        with self._mutex:
            now = self.clock()
            if self._child is not None and self._child.poll() is not None:
                self._child = None
            plan = self._plan()
            try:
                worker = self.probe(self.root, plan["model"] if plan else None, self._hint())
            except (OSError, RuntimeError):
                worker = {"verified": False, "pid": None, "process_count": 0, "logical_workers": 0,
                          "uncertain": True, "identity": None}
            marker, _ = self._pause_marker()
            bench = self._benchmark_blocked()
            progress, db_ok = _read_progress(self.root, plan)
            archive = self._archive_verified()
            try:
                from local_import_queue import queue_counts
                queue = queue_counts(self.root)
            except ImportError:
                # Older installation has no upload queue.
                queue = dict(queued=0,processing=0,failed=0,completed=0,review_required=0,remaining=0)
            except (OSError, sqlite3.Error, ValueError):
                queue = dict(queued=None,processing=None,failed=None,completed=None,review_required=None,remaining=None)
            queue_pending = bool(queue["remaining"])
            stage = _tail_stage(self._log(worker))
            running = bool(worker.get("verified"))
            configured_profile = plan["execution_profile"] if plan else None
            active_profile = worker.get("execution_profile") if running else None
            if running and active_profile is None:
                active_profile = configured_profile or NATIVE_PROFILE
            reserved = history_vllm_reserved(self.data)
            bf16_ready = self.python.is_file() and (self.root / "voicedesk"/"history_fp8_supervisor.py").is_file() and (self.root / "voicedesk"/"history_fp8_worker.py").is_file() and (self.root / "voicedesk"/"vllm_history_service.py").is_file()
            marker["checkpoint_confirmed"] = bool(marker["owned"] and not running and
                stage["latest_event"] == "HISTORY_PAUSED_AT_COMMITTED_CHUNK")
            if running:
                self._pending_until = 0
                self._confirmed_pid = worker.get("pid")
            reason = None
            if worker.get("uncertain"):
                state, reason = "unknown", "无法唯一核验本项目的任务进程，未执行任何自动启动。"
            elif bench:
                state, reason = "blocked", "加速测试或维护标记存在，暂不接受任务控制。"
            elif reserved and active_profile not in VLLM_PROFILES and not self._pending(now):
                state, reason = "blocked", "历史 vLLM 保留标记尚未安全释放，请保留原标记并检查服务状态。"
            elif marker["requested"] and not marker["owned"]:
                state, reason = "blocked", "检测到外部暂停标记，仅由原维护者解除。"
            elif not running and self._pending(now):
                state, reason = "unknown", "任务正在启动并核验中，请稍候刷新。"
            elif marker["requested"]:
                state = "pause_requested" if running else "paused"
            elif running:
                state = "running"
            elif not plan or not db_ok:
                state, reason = "unknown", "历史计划或进度库尚未就绪。"
            elif queue["remaining"] is None:
                state, reason = "unknown", "Local import queue could not be read."
            elif queue_pending and configured_profile not in (BF16_PROFILE,):
                state, reason = "attention_required", "Queued local uploads require the BF16 history profile."
            elif progress["completed_sources"] >= progress["catalog_assets"] and progress["failures"] == 0 and not queue_pending:
                state = "complete"
            elif progress["failures"] > 0:
                state = "attention_required"
            else:
                state = "stopped"
            launch_ready = bool(plan and db_ok and archive and bf16_ready and not reserved
                                and configured_profile == BF16_PROFILE)
            safe_idle = state in {"paused", "stopped", "attention_required"}
            actions = {
                "pause": state == "running",
                "resume": safe_idle and launch_ready,
                "retry": safe_idle and launch_ready and bool(progress["failures"]),
            }
            if safe_idle and configured_profile in (NATIVE_PROFILE,FP8_PROFILE):
                reason = "旧全量独立分人方案已停用，请选择 BF16 C4；既有结果保留。"
            if safe_idle and not launch_ready:
                reason = reason or "本地模型计划、档案校验或运行环境尚未就绪。"
            rate = self._rate(worker, state, progress, now)
            rate["stage_samples"] = stage["stage_samples"]
            val = rate["audio_seconds_per_wall_second"]
            eta = None
            if val and progress["catalog_seconds"] and progress["processed_seconds"] is not None:
                remaining = max(0.0, float(progress["catalog_seconds"]) - progress["processed_seconds"])
                if remaining > 0:
                    eta = round(remaining / val)
            return {
                "state": state, "reason": reason,
                "backend": {BF16_PROFILE:"vllm-bf16", FP8_PROFILE:"vllm-fp8"}.get(active_profile or configured_profile,"native"),
                "acceleration": {"available": bool(bf16_ready),
                    "reason": None if bf16_ready else "历史 BF16 C4 监督程序未准备。",
                    "recommended_profile": BF16_PROFILE},
                "history_execution_profile": {
                    "configured": configured_profile, "active": active_profile,
                    "profiles": [
                        {"id": BF16_PROFILE, "label": "vLLM · BF16 · C4 · BF16 KV",
                         "state": "operational" if bf16_ready else "benchmark_verified",
                         "selectable": bool(bf16_ready), "recommended": True,
                         "benchmark": {"audio_seconds_per_wall_second": 73.13,
                            "scope": "固定 8 个长窗 ASR 原始推理中位数；包含预算终止和复核，不是完整链路或 ETA。"},
                         "reason": None if bf16_ready else "历史 BF16 监督器或工作进程未准备好"}
                    ]
                },
                "history_vllm_reserved": reserved,
                "worker": {**{k: worker.get(k) for k in ("verified", "pid", "process_count", "logical_workers")},
                           "execution_profile": active_profile},
                "pause": marker, "benchmark_blocked": bench,
                "archive_verified": archive, "progress": progress, "local_import_queue": queue,
                "phase": stage["latest_event"] if running else None,
                "latest_event_at": stage["latest_event_at"],
                "latest_progress_at": self._last_observed_progress or stage["log_commit_at"],
                "latest_progress_basis": "observed_commit_delta" if self._last_observed_progress else
                                         ("log_mtime_commit" if stage["log_commit_at"] else None),
                "rate": rate, "eta_seconds": eta, "eta_basis": "catalog_seconds_estimate" if eta is not None else None,
                "actions": actions,
            }


    def _write_pause(self):
        if self._benchmark_blocked():
            raise TaskConflict("检测到基准测试标记，未修改暂停状态。")
        raw = {"owner": PAUSE_OWNER, "token": uuid.uuid4().hex, "requested_at": _iso(self.clock())}
        try:
            with self.pause_path.open("x", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False)
        except FileExistsError as exc:
            raise TaskConflict("暂停标记已存在，未覆盖；请刷新状态。") from exc

    def _remove_owned_pause(self, raw):
        now, current = self._pause_marker()
        if not now["owned"] or current != raw:
            raise TaskConflict("暂停标记已变化，未移除；请刷新状态。")
        # Rename first: restore this marker if startup fails. Never delete an externally replaced flag.
        saved = self.data / ("history-control-pause-" + uuid.uuid4().hex + ".saved")
        try:
            self.pause_path.rename(saved)
        except OSError as exc:
            raise TaskConflict("暂停标记已变化，未移除；请刷新状态。") from exc
        if saved.read_bytes() != raw:
            if not self.pause_path.exists():
                saved.rename(self.pause_path)
            raise TaskConflict("暂停标记由外部修改，未删除；请由原维护者处理。")
        return saved

    def _spawn(self, plan):
        if plan.get("execution_profile") != BF16_PROFILE:
            raise TaskConflict("Only BF16 C4 history processing is supported.")
        if self._benchmark_blocked():
            raise TaskConflict("检测到基准测试标记，未启动任务。")
        if history_vllm_reserved(self.data):
            raise TaskConflict("历史 vLLM 保留标记存在，未启动。")
        if self.pause_path.exists():
            raise TaskConflict("存在暂停标记，未启动任务。")
        name = "history-run-control-" + uuid.uuid4().hex + ".log"
        log = self.root / name
        error = log.with_name(log.stem + "-error.log")
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
                   AUDAY_HOME=str(self.data / "auday"),
                   AUDAY_RUNTIME_ROOT=str(self.root / "models" / "auday-runtime"),
                   HF_HOME=str(self.root / "data" / "hf"), HF_HUB_OFFLINE="1",
                   TRANSFORMERS_OFFLINE="1", TEMP=str(self.root / "tmp"), TMP=str(self.root / "tmp"),
                   UV_CACHE_DIR=str(self.root / "data" / "cache"))
        (self.root / "tmp").mkdir(exist_ok=True)
        profile = BF16_PROFILE
        cmd = [str(self.python), str(self.root / "voicedesk"/"history_fp8_supervisor.py"),
               "--model", plan["model"], "--threshold", str(plan["threshold"]),
               "--execution-profile", profile]
        try:
            with log.open("xb") as stdout, error.open("xb") as stderr:
                proc = subprocess.Popen(cmd, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                        stdout=stdout, stderr=stderr,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise TaskUnavailable("无法启动本项目历史任务；请检查本地运行环境。") from exc
        # Once Popen succeeds the task must never be treated as absent on metadata-write failure.
        self._child = proc
        self._pending_until = self.clock() + 30
        try:
            _atomic_json(self.launch_path, {"pid": proc.pid, "log": name, "started_at": _iso(self.clock()), "execution_profile": profile})
            pid_temp = self.pid_path.with_name(self.pid_path.name + "." + uuid.uuid4().hex + ".tmp")
            try:
                with pid_temp.open("x", encoding="ascii") as f:
                    f.write(str(proc.pid) + "\n")
                os.replace(pid_temp, self.pid_path)
            finally:
                if pid_temp.exists():
                    pid_temp.unlink()
        except OSError:
            # A process exists regardless of whether its optional hint was saved.
            pass
        return proc.pid

    def set_profile(self, profile, confirm):
        """Change only the future execution profile; never start or replay history."""
        if confirm is not True or profile != BF16_PROFILE:
            raise TaskConflict("Please confirm an available vLLM history profile.")
        with self._mutex, project_lock(self.lock_path):
            plan = self._plan()
            if not plan or plan["chunk_seconds"] != 270:
                raise TaskConflict("Existing 270-second history plan is required.")
            current = self.status()
            if current["state"] not in {"paused", "stopped", "attention_required", "complete"}:
                raise TaskConflict("Wait for history to stop and release its GPU lease.")
            if self._benchmark_blocked() or history_vllm_reserved(self.data):
                raise TaskConflict("GPU is reserved; profile unchanged.")
            probe = self.probe(self.root, plan["model"], self._hint())
            if probe.get("verified") or probe.get("uncertain") or probe.get("logical_workers"):
                raise TaskConflict("History process is active or cannot be verified.")
            available = any(p["id"] == profile and p["selectable"] for p in current["history_execution_profile"]["profiles"])
            if not available:
                raise TaskUnavailable("Selected profile is not installed.")
            # Preserve all catalogue metadata and any pause marker; no DB writes.
            path = self.data / "history-plan.json"
            original = _json(path)
            original["execution_profile"] = profile
            _atomic_json(path, original)
            return self.status()


    def auto_resume(self):
        """Start an unfinished auto-sync plan without clearing user or failure pauses."""
        with self._mutex, project_lock(self.lock_path):
            state=self.status()
            task=state["state"]
            if task=="complete":return {"state":"complete","started":False,"task_state":task}
            if task=="running":return {"state":"processing","started":False,"task_state":task}
            if task=="paused" or state["pause"]["requested"]:
                return {"state":"paused","started":False,"task_state":task}
            # Persistent failures need review, rather than unbounded relaunches.
            if task=="attention_required":
                return {"state":"attention_required","started":False,"task_state":task}
            if task!="stopped" or not state["actions"].get("resume"):
                return {"state":"waiting_idle","started":False,"task_state":task}
            plan=self._plan()
            if not plan or plan.get("execution_profile")!=BF16_PROFILE:
                return {"state":"blocked","started":False,"task_state":task}
            probe=self.probe(self.root,plan["model"],self._hint())
            if probe.get("verified") or probe.get("uncertain") or probe.get("process_count"):
                return {"state":"waiting_idle","started":False,"task_state":task}
            if self._benchmark_blocked() or history_vllm_reserved(self.data) or self.pause_path.exists():
                return {"state":"waiting_idle","started":False,"task_state":task}
            if not self.gpu_ready():
                return {"state":"waiting_gpu","started":False,"task_state":task}
            self.launch(plan)
            self._pending_until=self.clock()+30
            return {"state":"processing","started":True,"task_state":self.status()["state"]}

    def mutate(self, action, confirm):
        if action not in {"pause", "resume", "retry"} or confirm is not True:
            raise TaskConflict("请明确确认该项任务操作。")
        with self._mutex, project_lock(self.lock_path):
            state = self.status()
            if action == "pause" and state["state"] in {"pause_requested", "paused"}:
                return state
            if action == "resume" and state["state"] == "running":
                return state
            if not state["actions"].get(action):
                raise TaskConflict(state["reason"] or "当前任务状态不支持该操作，请刷新后重试。")
            if action == "pause":
                self._write_pause()
                return self.status()
            plan = self._plan()
            if not plan or plan.get("execution_profile") != BF16_PROFILE:
                raise TaskConflict("Only BF16 C4 history processing is supported.")
            marker, raw = self._pause_marker()
            if marker["requested"] and not marker["owned"]:
                raise TaskConflict("外部暂停标记未解除，不能恢复任务。")
            if self._benchmark_blocked():
                raise TaskConflict("检测到基准测试标记，未启动任务。")
            if history_vllm_reserved(self.data):
                raise TaskConflict("历史 vLLM 保留标记存在，未启动。")
            # Check live process identity again under the shared control lock.
            probe = self.probe(self.root, plan["model"] if plan else None, self._hint())
            if not plan or probe.get("uncertain") or probe.get("verified") or probe.get("process_count"):
                raise TaskConflict("无法确认任务已停止，未重复启动。")
            saved = self._remove_owned_pause(raw) if marker["owned"] else None
            try:
                self.launch(plan)
                self._pending_until = self.clock() + 30
            except Exception:
                # Restore cooperative pause only if no worker has appeared and no external marker exists.
                if saved and saved.exists() and not self.pause_path.exists():
                    check = self.probe(self.root, plan["model"], self._hint())
                    if not check.get("verified") and not check.get("uncertain") and not check.get("process_count"):
                        saved.rename(self.pause_path)
                raise
            else:
                if saved and saved.exists() and saved.read_bytes() == raw:
                    saved.unlink()
            return self.status()
