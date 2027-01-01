"""Own one authorized vLLM history run and its resident local service."""
from __future__ import annotations
import argparse, json, os, subprocess, sys, threading, time, uuid
from pathlib import Path
from task_control import ROOT, NATIVE_MODEL, PAUSE_OWNER, FP8_PROFILE, BF16_PROFILE, _atomic_json, _iso

DATA = ROOT / 'data'
LEASE = DATA / 'history-vllm-lease.json'
HEARTBEAT = DATA / 'history-vllm-heartbeat.json'
PAUSE = DATA / 'history-pause.flag'
PROFILE = BF16_PROFILE
ALIAS = 'moss-voicedesk-history-fp8-tensor'
BASE = 'http://127.0.0.1:56889'
SERVICE_PROFILES = {FP8_PROFILE: (ALIAS, 'vllm0271-v1-flashinfer-fp8-tensor-audit-s1-ctx12288-mem040',12288),
    BF16_PROFILE: ('moss-voicedesk-history-bf16','vllm0271-v1-flashinfer-bf16-audit-s8-ctx12288-mem060',32768)}
WSL_SCRIPT = '/opt/voicedesk-vllm/production-service/vllm_history_service.py'
WSL_PY = '/opt/voicedesk-vllm/venv/bin/python'


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def owns(obj, token, pid):
    return obj.get('lease_token') == token and obj.get('worker_pid') == pid


def ready(obj, token, pid, execution_profile=BF16_PROFILE):
    alias, profile, capacity = SERVICE_PROFILES[execution_profile]
    return (owns(obj, token, pid) and obj.get('state') == 'ready' and obj.get('audit_verified') is True
            and obj.get('alias') == alias and obj.get('port') == 56889 and obj.get('base_url') == BASE
            and obj.get('profile') == profile
            and obj.get('execution_profile', FP8_PROFILE) == execution_profile
            and (execution_profile == FP8_PROFILE or (obj.get('max_num_seqs') == 8 and obj.get('client_concurrency') == 4))
            and isinstance(obj.get('actual_kv_tokens'), int) and obj['actual_kv_tokens'] >= capacity)

def service_cmd(action, token, pid, execution_profile=BF16_PROFILE):
    if action=="start" and execution_profile!=BF16_PROFILE:raise ValueError("Retired history execution profile")
    return ['wsl.exe','-d',os.getenv('VOICEDESK_OSS_ACCEL_WSL','VoiceDesk-OSS-Accel'),'-u','root','--','env',
            'CUDA_HOME=/usr/local/cuda-12.9',
            'PATH=/usr/local/cuda-12.9/bin:/opt/voicedesk-vllm/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/lib/wsl/lib',
            'PYTHONPATH=/opt/voicedesk-vllm/production-service',
            WSL_PY, WSL_SCRIPT, '--action', action, '--lease-token', token, '--worker-pid', str(pid), '--execution-profile', execution_profile]


def pause_on_failure():
    # Preserve any pause inserted by the user/another owner.
    try:
        with PAUSE.open('x', encoding='utf-8') as f:
            json.dump({'owner': PAUSE_OWNER, 'token': uuid.uuid4().hex,
                       'requested_at': _iso(time.time()), 'reason': 'vllm_history_supervisor_failed'}, f)
    except FileExistsError:
        pass


def run(model, threshold, execution_profile=None):
    import httpx
    plan = read(DATA / 'history-plan.json')
    execution_profile = execution_profile or plan.get('execution_profile')
    if model != NATIVE_MODEL or plan.get('model') != model or execution_profile != BF16_PROFILE or plan.get('execution_profile') != execution_profile:
        raise ValueError('Unexpected history profile')
    alias, _, _ = SERVICE_PROFILES[execution_profile]
    if float(plan['threshold']) != threshold or plan['chunk_seconds'] != 270:
        raise ValueError('Unexpected history settings')
    if any(p.exists() for p in (PAUSE, LEASE, HEARTBEAT, DATA/'gpu-benchmark.flag', DATA/'history-benchmark-hold.flag')):
        raise RuntimeError('History or GPU hold present')
    token, pid = uuid.uuid4().hex, os.getpid()
    stop_event = threading.Event()
    failed = threading.Event()
    def payload():
        return {'lease_token': token, 'worker_pid': pid, 'updated_unix': time.time()}
    with HEARTBEAT.open('x', encoding='utf-8') as f:
        json.dump(payload(), f)
    def heartbeat():
        while not stop_event.wait(3):
            try:
                if not owns(read(HEARTBEAT), token, pid):
                    failed.set(); return
                for attempt in range(12):
                    try:
                        _atomic_json(HEARTBEAT, payload())
                        break
                    except PermissionError:
                        if attempt == 11 or not owns(read(HEARTBEAT), token, pid):
                            raise
                        time.sleep(.2)
            except (ValueError, OSError) as exc:
                print('HISTORY_SUPERVISOR_HEARTBEAT_FAILED', type(exc).__name__, flush=True)
                failed.set(); return
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    service = worker = None
    exit_code = 1
    try:
        print('HISTORY_SERVICE_STARTING', flush=True)
        # Local desktop native ASR must not already have a resident GPU model.
        with httpx.Client(trust_env=False, timeout=5) as c:
            app = c.get('http://127.0.0.1:18765/api/status'); app.raise_for_status()
            if app.json().get('moss_loaded') or app.json().get('accel_configured'):
                raise RuntimeError('Native GPU model still resident')
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        service = subprocess.Popen(service_cmd('start', token, pid, execution_profile), cwd=ROOT, stdin=subprocess.DEVNULL, creationflags=flags)
        deadline = time.monotonic() + 1200
        with httpx.Client(trust_env=False, timeout=5) as c:
            while time.monotonic() < deadline:
                if service.poll() == 75 and not LEASE.exists() and not PAUSE.exists() and not failed.is_set():
                    print('HISTORY_SERVICE_DEFERRED_GPU_BUSY', flush=True)
                    exit_code = 0
                    return 0
                if PAUSE.exists() or failed.is_set() or service.poll() is not None:
                    raise RuntimeError('Service startup stopped')
                try:
                    record = read(LEASE)
                    if ready(record, token, pid, execution_profile):
                        h = c.get(BASE + '/health'); m = c.get(BASE + '/v1/models'); m.raise_for_status()
                        if h.is_success and {x.get('id') for x in m.json()['data']} == {alias}:
                            break
                except (OSError, ValueError, KeyError, httpx.HTTPError):
                    pass
                time.sleep(2)
            else:
                raise RuntimeError('Service readiness timeout')
        if PAUSE.exists():
            raise RuntimeError('Paused before worker launch')
        print('HISTORY_SERVICE_READY', flush=True)
        worker = subprocess.Popen([sys.executable, str(ROOT/"voicedesk"/'history_fp8_worker.py'), '--run', '--db', str(DATA/'history.sqlite'), '--lease-token', token, '--worker-pid', str(pid)],
                                  cwd=ROOT, stdin=subprocess.DEVNULL, creationflags=flags)
        service_failed = False
        while worker.poll() is None:
            if failed.is_set() or service.poll() is not None:
                service_failed = True
                pause_on_failure()
                # Worker observes pause before scheduling; do not terminate a committing child.
            time.sleep(2)
        exit_code = 1 if service_failed else worker.returncode
        if exit_code:
            pause_on_failure()
        print('HISTORY_SERVICE_WORKER_EXIT', exit_code, flush=True)
    except Exception as exc:
        pause_on_failure()
        print('HISTORY_SERVICE_FAILED', type(exc).__name__, flush=True)
    finally:
        if service is not None and service.poll() is None:
            try:
                subprocess.run(service_cmd('stop', token, pid, execution_profile), cwd=ROOT, stdin=subprocess.DEVNULL,
                               timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), check=False)
                service.wait(timeout=90)
            except (OSError, subprocess.TimeoutExpired):
                # Owner watchdog shuts down when heartbeat stops; never kill an unverified WSL process.
                exit_code = 1
                pause_on_failure()
        stop_event.set(); thread.join(timeout=5)
        try:
            if owns(read(HEARTBEAT), token, pid): HEARTBEAT.unlink()
        except (OSError, ValueError):
            pass
        print('HISTORY_SERVICE_SUPERVISOR_EXIT', exit_code, flush=True)
    return exit_code

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--model', required=True)
    parser.add_argument('--threshold', required=True, type=float)
    parser.add_argument('--execution-profile', choices=tuple(SERVICE_PROFILES))
    args = parser.parse_args()
    raise SystemExit(run(args.model, args.threshold, args.execution_profile))
