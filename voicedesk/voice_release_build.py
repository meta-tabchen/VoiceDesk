"""Stage an immutable local VoiceDesk identity release. This never updates a recording."""
from contextlib import closing
from pathlib import Path
import argparse
import datetime
import hashlib
import json
import math
import os
import sqlite3
import time
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / 'data' / 'speaker'
STORE = PRIVATE / 'releases'
RESEARCH = PRIVATE / 'research'
CODE = os.getenv('VOICEDESK_OSS_RECIPE','local')
MODEL = 'w2vbert2_mhfa_ovsb'
LIMIT = .7599056363105774
RUN = 'w2v-mhfa-r1'


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def checksum(path):
    with path.open('rb') as fp:
        return hashlib.file_digest(fp, 'sha256').hexdigest()


def locked(path):
    d = json.loads(path.read_text('utf8'))
    if digest(d['data']) != d['digest']:
        raise ValueError('Invalid receipt ' + path.name)
    return d['data']


def ro(path):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=24)
    db.execute('pragma query_only=on')
    return db


def export_file(path, record):
    tmp = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    with tmp.open('x', encoding='utf8') as w:
        json.dump(record, w, ensure_ascii=False, indent=2)
        w.flush()
        os.fsync(w.fileno())
    os.replace(tmp, path)


def gallery(db):
    keys = list(db.execute("""SELECT id,speaker_id,source_sha,audio_sha,encoder FROM enrollment_templates t
     WHERE (SELECT operation FROM enrollment_events WHERE template_id=t.id ORDER BY id DESC LIMIT 1)='approve' ORDER BY id"""))
    return keys, db.execute('select coalesce(max(id),0) from enrollment_events').fetchone()[0]


def stage(source=ROOT / 'data', target=STORE, base=RESEARCH, run=RUN):
    if not run.replace('-', '').isalnum() or not target.resolve().is_relative_to(PRIVATE.resolve()):
        raise ValueError('invalid private output')
    dest = target / (run + '.sqlite')
    if dest.exists():
        raise ValueError('immutable release exists')
    run_dir = base / 'results/retrospective' / CODE
    spec = locked(base / 'results/recommendations/accuracy.json')
    if (spec['id'] != CODE or spec['setting']['rule']['threshold'] != LIMIT
            or spec['setting']['recipe']['components'][0]['model'] != MODEL):
        raise ValueError('different operating point')
    proof = locked(run_dir / 'assessment.json')
    if checksum(run_dir / 'prediction.npz') != proof['output']:
        raise ValueError('prediction receipt mismatch')
    with np.load(run_dir / 'prediction.npz', allow_pickle=False) as z:
        ids, top, score, gap = (z[k] for k in ('ids', 'top', 'top_score', 'gap'))
    if (not np.array_equal(np.where(score >= LIMIT, top, -1), ids)
            or (ids < -1).any()):
        raise ValueError('unexpected decisions')
    frame = base / 'warehouse/sets/archive.jsonl'
    records = [json.loads(t) for t in frame.open(encoding='utf8')]
    h = hashlib.sha256(b'[')
    for i, record in enumerate(records):
        if i:
            h.update(b',')
        h.update(canonical(record).encode())
    h.update(b']')
    if (len(records) != len(ids) or not records
            or h.hexdigest() != json.loads(frame.with_suffix('.json').read_text('utf8'))['hash']):
        raise ValueError('archive order')
    print('prediction order and release verified', len(records), flush=True)
    with closing(ro(source / 'history-corrections.sqlite')) as c:
        raw = list(c.execute("select source_id,value from identity_events where operation='name' order by id"))
        live = {digest(['human_tag', k]): (k, name) for k, name in raw}
    with closing(ro(source / 'identity-enrollment.sqlite')) as c:
        enrolled, version = gallery(c)
    with closing(ro(base / 'snapshot/identity-enrollment.sqlite')) as c:
        if (enrolled, version) != gallery(c):
            raise ValueError('enrollment has changed')
    with closing(ro(base / 'reviews/decisions.sqlite')) as c:
        people = list(c.execute('select id,number,name,kind from persons order by number'))
        links = dict(c.execute("select a.uid,p.number from assignments a join persons p on p.id=a.person where a.version=?",
                               (os.environ['VOICEDESK_OSS_ARCHIVE_VERSION'],)))
    keys = sorted(k for k, _, _, kind in people if kind == 'registered')
    if not keys or (ids >= len(keys)).any() or len(links) != len(ids) or not enrolled:
        raise ValueError('roster')
    if {live[k][0] for k in keys} != {v[1] for v in enrolled}:
        raise ValueError('wrong registered roster')
    numbers = {live[k][0]: n for k, n, name, kind in people if kind != 'auto'}
    if any(live[k][1] != name for k, _, name, kind in people if kind != 'auto'):
        raise ValueError('manual identity has changed')
    people_by_number = {n: 'vdw-' + str(n) for k, n, _, kind in people if kind == 'auto'}
    for speaker, n in numbers.items():
        people_by_number[n] = speaker
    lookup = {(r['sha'], r['idx'], r['pos']): j for j, r in enumerate(records)}
    if len(lookup) != len(records):
        raise ValueError('duplicate query')
    print('enrollment and stable numbers verified', len(people), flush=True)
    stage_db = PRIVATE / 'stage' / (run + '-' + str(time.time_ns()) + '.sqlite')
    tags = {}
    next_number = max(people_by_number) + 1
    baseline = {}
    with closing(sqlite3.connect(stage_db)) as w, closing(ro(source / 'history.sqlite')) as src:
        w.executescript("""
        pragma journal_mode=DELETE;
        pragma temp_store=memory;
        pragma synchronous=FULL;
        create table speakers(sid text primary key,number integer not null unique);
        create table turns(sha text not null,model text not null,chunk_idx integer not null,
          segment_idx integer not null,revision text not null,original_id text,target_id text not null,
          score real not null,gap real,day text not null,hour integer not null,seconds real not null,
          gid text not null,uid text not null,primary key(sha,model,chunk_idx,segment_idx)) without rowid;
        create table chunks(sha text,model text,idx integer,hash text,primary key(sha,model,idx)) without rowid;
        create table metadata(data text);
        """)
        cur = src.execute("select sha,model,idx,result from chunks order by rowid")
        buf, check, total, skip = [], [], 0, 0
        for sha, model, idx, text in cur:
            check.append((sha, model, idx, hashlib.sha256(text.encode()).hexdigest()))
            for pos, seg in enumerate(json.loads(text).get('segments', [])):
                j = lookup.pop((sha, idx, pos), None)
                if j is None:
                    skip += 1
                    continue
                r = records[j]
                group = digest([sha, model, idx, str(seg.get('speaker') or '')])
                if r['gid'] != group or r['revision'] != digest(seg):
                    raise ValueError('changed source turn')
                previous = links[r['uid']]
                if ids[j] >= 0:
                    target_id = live[keys[ids[j]]][0]
                elif people_by_number[previous].startswith('vdw-'):
                    target_id = people_by_number[previous]
                else:
                    # An old automatic *name* is never reused as an anonymous cluster.
                    if group not in tags:
                        tags[group] = next_number
                        people_by_number[next_number] = 'vdw-' + str(next_number)
                        next_number += 1
                    target_id = people_by_number[tags[group]]
                if not math.isfinite(float(score[j])):
                    raise ValueError('bad score')
                hour = int(r['recorded'][11:13])
                buf.append((sha, model, idx, pos, r['revision'], seg.get('global_id'), target_id,
                            float(score[j]), float(gap[j]) if math.isfinite(float(gap[j])) else None,
                            r['recorded'][:10], hour, r['seconds'], group, r['uid']))
                total += 1
            if len(buf) >= 3000:
                w.executemany('insert into turns values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', buf)
                buf.clear()
        w.executemany('insert into turns values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', buf)
        if lookup or total != len(records):
            raise ValueError('history does not match snapshot')
        print('source rows checked', total, 'other segments', skip, 'all chunks', len(check), flush=True)
        w.executemany('insert into chunks values(?,?,?,?)', check)
        w.executemany('insert into speakers values(?,?)', [(sid, n) for n, sid in people_by_number.items()])
        w.executescript("""
        create index by_target on turns(target_id);
        create unique index by_uid on turns(uid);
        create index by_clock on turns(day,hour);
        create table activity as select target_id,day,hour,count(*) as count,
          sum(seconds) as seconds,count(distinct sha) as sources from turns group by target_id,day,hour;
        create table origins as select distinct target_id,sha from turns;
        create index target_original on origins(target_id);
        """)
        meta = dict(version=run, code=CODE, model=MODEL, threshold=LIMIT, order=h.hexdigest(),
                    created=datetime.datetime.now().astimezone().isoformat(), prediction=proof['output'],
                    enrollment_revision=version, gallery=digest(enrolled), total=total,
                    anonymous_groups=len(tags), events=skip, chunks=len(check), registered=len(keys),
                    recipe=digest(spec['setting']), seal=spec['seal'], assigned=int((ids >= 0).sum()))
        w.execute('insert into metadata values(?)', (canonical(meta),))
        w.commit()
        if w.execute('pragma quick_check').fetchall() != [('ok',)]:
            raise ValueError('release integrity')
        if w.execute('select count(*) from turns t join speakers s on t.target_id=s.sid').fetchone()[0] != len(records):
            raise ValueError('unattributed turns')
    stage_db.rename(dest)
    marker = dict(version=run, sha256=checksum(dest), size=dest.stat().st_size, meta=meta)
    export_file(dest.with_suffix('.json'), marker)
    print('staged', total, meta['assigned'], meta['anonymous_groups'], 'separate immutable release', flush=True)
    return marker


if __name__ == '__main__':
    stage()
