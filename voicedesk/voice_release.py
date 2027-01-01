"""Versioned local speaker decisions. No raw ASR, templates or human events are mutated."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import RLock
import json
import re
import sqlite3
from voice_release_build import STORE, CODE, MODEL, LIMIT, checksum, digest, export_file, gallery, ro

MARK = 'voice-release.json'
TITLE = 'W2V-BERT 2.0 · MHFA'
LOCK = RLock()
SUMMARY_LOCK = RLock()


def is_speech(text):
    """Same lexical eligibility as the frozen archive."""
    value = str(text or '').strip()
    return bool(value and not re.fullmatch(r'[.。…？！?~，\s，、]+|\[.{0,80}\]|【.{0,80}】', value))


def sig(p):
    try:
        s = p.stat()
        return s.st_size, s.st_mtime_ns, s.st_ino
    except FileNotFoundError:
        return None


def dbsig(p):
    wal = sig(p.with_name(p.name + '-wal'))
    return sig(p), wal if wal and wal[0] else None


@lru_cache(8)
def _pointer(path, signature):
    if not signature:
        return None
    m = json.loads(path.read_text('utf8'))
    if m.get('enabled', True) is False:
        return None
    v = m['version']
    if not v.replace('-', '').isalnum():
        raise ValueError('Invalid speaker release id')
    return STORE / (v + '.sqlite'), m


def current(path):
    marker = Path(path).with_name(MARK)
    pointer = _pointer(marker, sig(marker))
    if pointer is None:
        return None
    file, m = pointer
    with LOCK:
        return _load(file, sig(file), marker, sig(marker), m['sha256'])


@lru_cache(5)
def _load(file, signature, marker, observed, sha):
    _, m = _pointer(marker, observed)
    if not signature or signature[0] != m['size'] or checksum(file) != sha:
        raise ValueError('Invalid speaker release file')
    with closing(ro(file)) as db:
        meta = json.loads(db.execute('select data from metadata').fetchone()[0])
        if (meta != m['meta'] or meta['code'] != CODE or meta['model'] != MODEL
                or meta['threshold'] != LIMIT or meta['version'] != m['version']):
            raise ValueError('Speaker decision recipe mismatch')
        return Release(file, marker.parent, meta, db)


class Release:
    def __init__(self, file, folder, meta, db):
        self.file, self.folder, self.meta = file, folder, meta
        self.history = folder / 'history.sqlite'
        self.corrections = folder / 'history-corrections.sqlite'
        self.enrollment = folder / 'identity-enrollment.sqlite'
        self.numbers = dict(db.execute('select sid,number from speakers'))
        self.activity = list(db.execute('select target_id,day,hour,count,seconds from activity'))
        self.origins = defaultdict(set)
        for k, sha in db.execute('select target_id,sha from origins'):
            self.origins[k].add(sha)
        self.virtual = {sid: dict(id=sid, name=None, seconds=0., samples=0, speaker_number=n)
                        for sid, n in self.numbers.items() if sid.startswith('vdw-')}

    @lru_cache(8)
    def _gallery(self, signature):
        try:
            with closing(ro(self.enrollment)) as db:
                rows, rev = gallery(db)
            return rev == self.meta['enrollment_revision'] and digest(rows) == self.meta['gallery']
        except (sqlite3.Error, OSError):
            return False

    def gallery_ok(self):
        return self._gallery(dbsig(self.enrollment))

    def read(self, state, shas, target):
        selected = None
        field = 'sha'
        if target is not None:
            selected = state.members(target) or [target]
            field = 'target_id'
        elif shas is not None:
            selected = sorted(set(shas))
        result = {}
        cols = 'select sha,model,chunk_idx,segment_idx,revision,original_id,target_id,score from turns'
        with closing(ro(self.file)) as db:
            for lo in range(0, 1 if selected is None else len(selected), 400):
                batch = selected[lo:lo + 400] if selected is not None else []
                condition = (' where ' + field + ' in (' + ','.join('?' for _ in batch) + ')') if batch else ''
                for row in db.execute(cols + condition, batch):
                    result[row[:4]] = dict(sha=row[0], revision=row[4], original_id=row[5],
                                           target_id=row[6], score=row[7])
        return result

    def resolve(self, view, ref, original, locked):
        if locked:
            return None
        key = tuple(ref[k] for k in ('sha','model','chunk_idx','segment_idx'))
        row = view.rows.get(key)
        hit = dict(identity=None, name=None, source='w2v_pending', score=None,
                   identity_lane='w2v_mhfa', run_id=view.run, model=MODEL, model_version=CODE)
        if not row or row['revision'] != ref['revision'] or row['original_id'] != original:
            return hit
        target = row['target_id']
        if not target.startswith('vdw-') and not view.voice_ready:
            return hit
        sid = view.state.canonical(target)
        name = view.state.names.get(sid)
        hit.update(identity=sid, name=name, source='approved_reference_overlay' if name else 'w2v_anonymous',
                   score=row['score'] if not target.startswith('vdw-') else None)
        return hit

    def summary(self):
        if (self.folder / 'auto-matches.sqlite').is_file() and current(self.history) is self:
            return live_summary(self.history, self)
        with LOCK:
            return self._summary(dbsig(self.corrections), self.gallery_ok(), dbsig(self.history))

    @lru_cache(6)
    def _summary(self, correction_revision, ready, history_revision):
        from voice_workflow import latest_corrections
        from identity_workflow import read_identity
        with closing(ro(self.history)) as history:
            people = dict(history.execute('select id,name from speakers'))
        people.update((k,None) for k in self.virtual)
        state = read_identity(self.history, [dict(id=k, name=name, seconds=0., samples=0) for k,name in people.items()])
        # A correction always wins, but only for the exact reviewed revision.
        rows = [(k, day, hour, n, secs, False) for k, day, hour, n, secs in self.activity]
        origins = {k: set(v) for k,v in self.origins.items()}
        touched = Counter()
        with closing(ro(self.file)) as db:
            for key, event in latest_corrections(self.history).items():
                if event['operation'] == 'reset':
                    continue
                old = db.execute('select target_id,day,hour,seconds,revision from turns where sha=? and model=? and chunk_idx=? and segment_idx=?', key).fetchone()
                if not old or old[4] != event['fingerprint']:
                    continue
                k, day, hour, secs, _ = old
                new = event['speaker_id'] if event['operation']=='assign' else None
                rows.extend(((k, day, hour, -1, -secs, False), (new, day, hour, 1, secs, True)))
                touched[k,key[0]] -= 1
                if new:
                    touched[new,key[0]] += 1
            for (k,sha), delta in touched.items():
                if delta > 0:
                    origins.setdefault(k,set()).add(sha)
                elif delta < 0 and not db.execute('select 1 from turns where target_id=? and sha=? limit 1 offset ?', (k,sha,-delta)).fetchone():
                    origins[k].discard(sha)
        def blank():
            return dict(total=0,named=0,confirmed=0,anonymous=0,pending=0)
        total, days = blank(), {}
        daily = defaultdict(Counter)
        turns = Counter()
        for k, day, hour, n, seconds, fixed in rows:
            sid = state.canonical(k)
            if not fixed and not ready and not k.startswith('vdw-'):
                sid = None
            name = state.names.get(sid)
            bucket = 'named' if name else ('anonymous' if sid or fixed else 'pending')
            entry = days.setdefault(day,dict(day=day,hours={},**blank()))
            slot = entry['hours'].setdefault(str(hour),blank())
            for item in (total,entry,slot):
                item['total'] += n
                item[bucket] += n
                if fixed and name:
                    item['confirmed'] += n
            if sid:
                daily[sid][day] += seconds
                turns[sid] += n
        daily = {k:{d:round(s,3) for d,s in v.items() if s>0.0005} for k,v in daily.items()}
        latest = max(days,default=None)
        status = dict(active=True, gallery_valid=ready, version=self.meta['version'], model=TITLE, recipe=CODE,
                      days=[days[d] for d in sorted(days,reverse=True)], latest_speech_day=latest,
                      latest_speech_hour=max(map(int,days[latest]['hours'])) if latest else None,
                      events=self.meta['events'], **total)
        return status, daily, turns, origins

    def decorate(self, state):
        _, daily, turns, origins = self.summary()
        state.daily = daily
        state.voice_origins = origins
        state.voice_turns = turns
        state.speaker_numbers = self.numbers
        return state


def live_summary(path, release):
    path = Path(path)
    # Loading long archives must not block unrelated current() calls.
    with SUMMARY_LOCK:
        return _live_summary(path, release, dbsig(path),
                             sig(path.with_name('history-plan.json')),
                             dbsig(path.with_name('history-corrections.sqlite')),
                             dbsig(path.with_name('identity-enrollment.sqlite')),
                             dbsig(path.with_name('auto-matches.sqlite')))


@lru_cache(2)
def _speech_rows(path, history_revision, plan_revision):
    """Read only the selected ASR version. Cache timing and hashes, never transcript text."""
    from identity_workflow import DAY_ZONE, source_timeline_map
    from voice_workflow import segment_fingerprint, valid_span
    plan = path.with_name('history-plan.json')
    preferred = json.loads(plan.read_text('utf-8-sig')).get('model') if plan_revision else None
    timelines = defaultdict(list)
    models, rows = {}, defaultdict(list)
    with closing(ro(path)) as db:
        db.execute("BEGIN")
        for sha, raw in db.execute("select sha,timeline from sources where state='complete'"):
            try:
                spans = json.loads(raw or '[]')
            except (ValueError, TypeError):
                continue
            if isinstance(spans, list):
                timelines[sha].append(spans)
        for sha, model in db.execute("select sha,model from chunks group by sha,model order by sum(duration) desc,model"):
            if sha not in models or model == preferred:
                models[sha] = model
        mapping_by_sha = {sha:source_timeline_map(entries) for sha,entries in timelines.items()}
        query = "select sha,model,idx,start,duration,result from chunks"
        for sha, model, idx, start, duration, result in db.execute(query):
            mapping = mapping_by_sha.get(sha)
            if not mapping or models.get(sha)!=model:
                continue
            for i, segment in enumerate(json.loads(result).get('segments', [])):
                if not is_speech(segment.get('text')):
                    continue
                span = valid_span(segment.get('start'), segment.get('end'), start, start + duration)
                if not span:
                    continue
                point = round(span[0] * 1_000_000)
                wall = next((point + origin for lo,hi,origin in mapping if lo <= point < hi), None)
                if wall is None:
                    continue
                stamp = datetime.fromtimestamp(wall / 1_000_000, DAY_ZONE)
                rows[sha].append((model, idx, i, segment_fingerprint(segment), segment.get('global_id'),
                                  stamp.date().isoformat(), stamp.hour, span[1]-span[0]))
    return rows


@lru_cache(3)
def _live_summary(path, release, history_revision, plan_revision, corrections, enrollment, matches):
    """Use the same revision checks and effective identity as the recording reader."""
    from identity_overlay import OverlayView, overlay_path
    from identity_workflow import read_identity
    from voice_workflow import latest_corrections
    with closing(ro(path)) as db:
        people = [dict(id=k, name=v, seconds=0., samples=0) for k,v in db.execute('select id,name from speakers')]
    if release:
        people.extend(release.virtual.values())
    state = read_identity(path, people)
    decisions = latest_corrections(path)
    rows = _speech_rows(path, history_revision, plan_revision)
    def blank():
        return dict(total=0, named=0, confirmed=0, anonymous=0, pending=0)
    total, days = blank(), {}
    daily, origins, turns = defaultdict(Counter), defaultdict(set), Counter()
    sources = list(rows)
    for first in range(0, len(sources), 250):
        batch = sources[first:first+250]
        view = OverlayView(overlay_path(path), state, batch)
        for sha in batch:
            for model, idx, i, revision, original, day, hour, seconds in rows[sha]:
                event = decisions.get((sha, model, idx, i))
                fixed = event and event['operation'] != 'reset' and event['fingerprint'] == revision
                if fixed:
                    sid = state.canonical(event['speaker_id']) if event['operation']=='assign' else None
                else:
                    hit = view.resolve(dict(sha=sha, model=model, chunk_idx=idx, segment_idx=i,
                                            revision=revision), original)
                    sid = hit['identity'] if hit else state.canonical(original)
                name = state.names.get(sid)
                bucket = 'named' if name else 'pending' if release and not sid and not fixed else 'anonymous'
                if day not in days:
                    days[day] = dict(day=day, hours={}, **blank())
                entry = days[day]
                slot = entry['hours'].setdefault(str(hour), blank())
                for item in (total, entry, slot):
                    item['total'] += 1
                    item[bucket] += 1
                    if fixed and name:
                        item['confirmed'] += 1
                if sid:
                    daily[sid][day] += seconds
                    turns[sid] += 1
                    origins[sid].add(sha)
    daily = {k:{d:round(s,3) for d,s in v.items()} for k,v in daily.items()}
    latest = max(days, default=None)
    result = dict(active=True, includes_live_history=True, gallery_valid=release.gallery_ok() if release else True,
                  version=release.meta['version'] if release else 'auto-voice',
                  model=TITLE if release else 'auto-voice', recipe=CODE if release else 'auto-voice',
                  days=[days[d] for d in sorted(days, reverse=True)], latest_speech_day=latest,
                  latest_speech_hour=max(map(int,days[latest]['hours'])) if latest else None,
                  events=release.meta['events'] if release else 0, **total)
    return result, daily, turns, origins


@lru_cache(4)
def _outstanding(release, signature):
    from voice_incremental import changed
    try:
        return len(changed(release))
    except (ValueError,sqlite3.Error):
        return None


def status(path):
    release = current(path)
    if release:
        from voice_incremental import STATE
        phase='complete'
        if STATE.exists():
            try:
                details=json.loads(STATE.read_text('utf8'))
                phase=details.get('state','complete')
            except (ValueError,OSError):
                phase='pending'
        count=_outstanding(release, dbsig(release.history))
        if count==0:
            phase='complete'
        elif phase=='complete':
            phase='pending'
        return dict(release.summary()[0],processing=phase,outstanding_sources=count)
    if Path(path).is_file() and Path(path).with_name('auto-matches.sqlite').is_file():
        return dict(live_summary(path, None)[0], processing='complete', outstanding_sources=0)
    return dict(active=False,days=[],latest_speech_day=None,latest_speech_hour=None)


def activate(folder, run):
    """Validate all input revisions once more before a single atomic pointer switch."""
    if not run.replace('-', '').isalnum():
        raise ValueError('invalid release')
    file = STORE / (run + '.sqlite')
    m = json.loads(file.with_suffix('.json').read_text('utf8'))
    if m['version'] != run or checksum(file) != m['sha256']:
        raise ValueError('release digest')
    with closing(ro(file)) as db, closing(ro(folder/'history.sqlite')) as raw:
        release = Release(file, folder, json.loads(db.execute('select data from metadata').fetchone()[0]), db)
        if release.meta != m['meta'] or release.meta['code'] != CODE or not release.gallery_ok():
            raise ValueError('speaker references changed')
        import hashlib
        expected = {(a,b,c):v for a,b,c,v in db.execute('select * from chunks')}
        for a,b,c,t in raw.execute('select sha,model,idx,result from chunks'):
            if expected.pop((a,b,c),None) != hashlib.sha256(t.encode()).hexdigest():
                raise ValueError('source changed')
        if expected or release.summary()[0]['total'] != release.meta['total']:
            raise ValueError('incomplete release')
    export_file(folder / MARK, m)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('release', help='staged version, or off to return to the previous overlay')
    arg = parser.parse_args()
    folder = Path(__file__).resolve().parents[1] / 'data'
    if arg.release == 'off':
        export_file(folder / MARK, dict(enabled=False))
    else:
        activate(folder,arg.release)
    print('Speaker release', arg.release)
