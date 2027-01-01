"""CPU-only opt-in templates. Caller supplies non-overlapping spans of named people.
Only embeddings and source coordinates are persisted, never paths or audio.
Thresholds are conservative heuristics; similarities are not probabilities.
"""
from collections import Counter, defaultdict
from contextlib import closing
from io import BytesIO
import math
from pathlib import Path
import sqlite3
import threading
import numpy as np

RATE = 16000
N = 4 * RATE
LOCK = threading.RLock()
SCHEMA = """CREATE TABLE IF NOT EXISTS refs(
 sid TEXT, sha TEXT, start INTEGER, end INTEGER, day TEXT, clip INTEGER,
 quality REAL, vector BLOB, active INTEGER DEFAULT 0, PRIMARY KEY(sid,sha,start,end))"""


def _db(history):
    return Path(history).parent / "auto-voice.sqlite"


def _pair(v):
    x = np.asarray(v, dtype=np.float32)
    if x.shape != (2,192) or not np.isfinite(x).all():
        raise ValueError("invalid_embedding")
    norm = np.linalg.norm(x, axis=1, keepdims=True)
    if np.any(norm < 1e-8) or not np.isfinite(norm).all():
        raise ValueError("invalid_embedding")
    return x / norm


def _score(a, b):
    return np.clip((a * b).sum(axis=-1), -1, 1)


def _agree(scores):
    return scores[0] >= .40 and scores[1] >= .44 and scores.mean() >= .52


def _extract(path, start, end):
    from long_audio import speech_spans
    from speaker_clip import pcm_excerpt
    import soundfile as sf

    origin = start + max(0, (end - start - RATE * 16) // 2)
    wav = pcm_excerpt(path, origin / RATE, min(origin + RATE * 16, end) / RATE)
    x, rate = sf.read(BytesIO(wav), dtype="float32", always_2d=True)
    x = x.mean(axis=1)
    if rate != RATE:
        from scipy.signal import resample_poly
        d = math.gcd(rate, RATE)
        x = resample_poly(x, RATE // d, rate // d)
    if len(x) < N or not np.isfinite(x).all():
        raise ValueError("short_or_invalid")
    mask = np.zeros(len(x), dtype=bool)
    spans = speech_spans(x)
    for a, b in spans:
        mask[a:b] = True
    best = None
    for offset in [*range(0, len(x)-N, RATE//4), len(x)-N]:
        frame = x[offset:offset+N]
        speech = mask[offset:offset+N]
        coverage = float(speech.mean())
        if coverage < .80 or not any(min(b,offset+N)-max(a,offset) >= 3*RATE for a,b in spans):
            continue
        clipping = float((np.abs(frame) >= .999).mean())
        power = frame * frame
        level = float(power[speech].mean())
        if clipping > .005 or level < 10 ** -4.6:
            continue
        # Energy contrast rejects steady noise. Estimate SNR only with
        # at least half a second of VAD-negative background.
        low, high = np.percentile(power.reshape(-1,320).mean(axis=1), [10,90])
        contrast = 10 * math.log10((high+1e-12)/(low+1e-12))
        if contrast < 9 or (coverage <= .875 and level < 33 * float(power[~speech].mean())):
            continue
        quality = coverage + min(contrast,30)/150 - 10*clipping
        if best is None or quality > best[0]:
            best = quality, offset
    if best is None:
        raise ValueError("quality")
    from history_worker import embed
    import importlib.util,sys
    if importlib.util.find_spec("onnxruntime") is None:
        optional=Path(__file__).resolve().parents[1]/".voice-venv/Lib/site-packages"
        if optional.is_dir() and str(optional) not in sys.path:
            sys.path.append(str(optional))
    quality, offset = best
    return origin + offset, quality, _pair(embed(x[offset:offset+N]))


def _load(c):
    groups = defaultdict(list)
    for rid,sid,sha,clip,raw,active in c.execute(
            "SELECT rowid,sid,sha,clip,vector,active FROM refs ORDER BY active DESC,quality DESC,rowid"):
        groups[sid].append((rid, sha, clip, np.frombuffer(raw,dtype="<f4").reshape(2,192), active))
    return groups


def _consensus(rows):
    # Preserve established groups. Otherwise try each possible seed and
    # require pairwise agreement, with at most one vote from each recording.
    anchors = [r for r in rows if r[4]]
    groups = {}
    for seed in ([anchors] if anchors else [[r] for r in rows]):
        group = list(seed)
        for r in rows:
            if all(r[1] != p[1] and _agree(_score(r[3],p[3])) for p in group):
                group.append(r)
        ids = tuple(sorted(r[0] for r in group))
        groups[ids] = group
    if not groups:
        return []
    chosen = max(groups,key=len)
    if len(chosen) < 2 or any(len(g)==len(chosen) and set(chosen).isdisjoint(g) for g in groups):
        return []
    return [r[0] for r in groups[chosen][:6]]

def accept(history: Path, sid: str, candidates: list[dict]):
    """Save quality-passing samples. Two independent recordings activate a profile."""
    if not isinstance(sid,str) or not sid.strip():
        raise ValueError("sid required")
    rejected = Counter()
    conflicts = set()
    with LOCK, closing(sqlite3.connect(_db(history),timeout=15)) as c:
        c.execute(SCHEMA)
        seen = set(c.execute("SELECT sha,start,end FROM refs WHERE sid=?", (sid,)))
        existing = {row[0] for row in seen}
        full = c.execute("SELECT count(*) FROM refs WHERE active=1 AND sid=?", (sid,)).fetchone()[0] >= 6
        fresh = []
        for item in candidates:
            try:
                sha = (item["sha"] or "").strip().lower()
                start = round(float(item["start"])*RATE)
                end = round(float(item["end"])*RATE)
                path = Path(item["path"])
                if not sha or start < 0 or end-start < N or not path.is_absolute():
                    raise ValueError("invalid")
                key = (sha,start,end)
                if key in seen:
                    rejected["duplicate"] += 1
                    continue
                if full or sha in existing:
                    rejected["full" if full else "duplicate_source"] += 1
                    continue
                seen.add(key)
                clip,quality,vec = _extract(path,start,end)
                fresh.append((key,str(item.get("day") or "")[:10],clip,quality,vec))
            except (ValueError,KeyError,TypeError,OverflowError,OSError,IndexError) as exc:
                reason = str(exc)
                rejected[reason if reason in ("invalid","quality","short_or_invalid","invalid_embedding") else "decode"] += 1
        with c:
            c.execute("BEGIN IMMEDIATE")
            groups = _load(c)
            own = groups[sid]
            added = 0
            # Prefer diverse sources over repeated clips from a long recording.
            fresh.sort(key=lambda r: -r[3])
            sources = {r[1] for r in own}
            for (sha,start,end),day,clip,quality,vec in fresh:
                if sha in sources:
                    rejected["duplicate_source"] += 1
                    continue
                clash = {other for other,refs in groups.items() if other != sid and any(
                    (sha == s and abs(clip-t) < N) or _agree(_score(vec,v))
                    for _,s,t,v,_ in refs)}
                if clash:
                    conflicts.update(clash)
                    rejected["conflict"] += 1
                    continue
                if any(active and not _agree(_score(vec,v)) for _,_,_,v,active in own):
                    rejected["inconsistent"] += 1
                    continue
                if len(own) >= 24 or sum(r[4] for r in own) >= 6:
                    rejected["full"] += 1
                    continue
                cur = c.execute("INSERT OR IGNORE INTO refs(sid,sha,start,end,day,clip,quality,vector) VALUES(?,?,?,?,?,?,?,?)",
                                (sid,sha,start,end,day,clip,quality,vec.astype("<f4").tobytes()))
                if cur.rowcount:
                    own.append((cur.lastrowid,sha,clip,vec,0))
                    sources.add(sha)
                    added += 1
            own = _load(c)[sid]
            active = _consensus(own)
            c.executemany("UPDATE refs SET active=1 WHERE rowid=?", [(rid,) for rid in active])
            pending = len(own) - len(active)
            # A discarded outlier must not veto another person's later match.
            if active and pending:
                c.execute("DELETE FROM refs WHERE sid=? AND active=0", (sid,))
                rejected["not_selected"] += pending
                added = sum(not row[4] and row[0] in active and row[1] not in existing for row in own)
                pending = 0
    status = "ready" if active else "conflict" if conflicts else "pending" if pending else "empty"
    return dict(sid=sid,status=status,added=added,active=len(active),pending=pending,
                rejected=dict(rejected),conflicts=sorted(conflicts))


def make_matcher(history, allowed=None):
    """One SQLite snapshot per batch. Rebuild after accept, forget or name changes.

    Every active vote is from a different recording. Pending samples and
    identities outside the allowlist can veto but never authorize a match.
    """
    db = _db(history)
    if not db.is_file():
        return lambda vector, exclude_sha=None: None
    with closing(sqlite3.connect(db, timeout=15)) as c:
        groups = _load(c)
    if not groups:
        return lambda vector, exclude_sha=None: None
    identities = tuple(groups)
    allowed = None if allowed is None else frozenset(allowed)
    owner = np.repeat(np.arange(len(identities)), [len(rows) for rows in groups.values()])
    rows = [r for group in groups.values() for r in group]
    sources = np.array([r[1] for r in rows], dtype=object)
    matrix = np.stack([r[3] for r in rows])
    active = np.array([r[4] for r in rows], dtype=bool)

    def matcher(vector, exclude_sha=None):
        if vector is None:
            return None
        try:
            vec = _pair(vector)
        except (TypeError, ValueError):
            return None
        scores = _score(matrix, vec)
        mean = scores.mean(axis=1)
        independent = sources != str(exclude_sha or "").lower()
        eligible = independent & active
        valid = eligible & (scores[:,0] >= .40) & (scores[:,1] >= .44) & (mean >= .52)
        votes = np.bincount(owner, weights=valid)
        counts = np.bincount(owner, weights=eligible)
        totals = np.bincount(owner, weights=np.where(eligible, mean, 0.))
        rank = np.where((votes >= 2) & (votes*2 > counts), totals / np.maximum(counts,1), 0.)
        winner = int(rank.argmax())
        sid, score = identities[winner], float(rank[winner])
        if score < .54 or (allowed is not None and sid not in allowed):
            return None
        rival = mean[independent & (owner != winner)]
        gap = score - float(rival.max(initial=0.))
        if gap < .08:
            return None
        return dict(sid=sid, score=score, gap=gap, votes=int(votes[winner]))

    return matcher


def match(history, vector, *, exclude_sha=None, allowed=None):
    return make_matcher(history, allowed)(vector, exclude_sha=exclude_sha)


def summary(history):
    db = _db(history)
    if not db.exists():
        return {}
    with closing(sqlite3.connect(db,timeout=15)) as c:
        return {sid:dict(active=n,pending=count-n) for sid,n,count in
                c.execute("SELECT sid,sum(active),count(*) FROM refs GROUP BY sid")}


def forget(history,sid):
    db = _db(history)
    if not db.exists():
        return 0
    with LOCK, closing(sqlite3.connect(db,timeout=15)) as c, c:
        c.execute("PRAGMA secure_delete=ON")
        return c.execute("DELETE FROM refs WHERE sid=?", (sid,)).rowcount

