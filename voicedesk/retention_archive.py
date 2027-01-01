"""Local retention union over authorized committed Auday snapshots.

Explicit, read-only source; side database beside the active profile only. Never
modifies source, raw audio, receipts or processing plan. Reconciliation touches
fingerprint keys rather than unchanged record bodies; a missing fingerprint
requires an explicit legacy import. Revisions and bindings preserve provenance.
"""
import argparse
from contextlib import closing
from datetime import datetime, date
import hashlib
import json
from pathlib import Path
import re
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, kind TEXT, text TEXT, date TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS retained_records_date ON records(date,id);
CREATE INDEX IF NOT EXISTS retained_records_kind_date ON records(kind,date,id);
CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY, body TEXT);
CREATE TABLE IF NOT EXISTS meta_records(id TEXT PRIMARY KEY,kind TEXT,start TEXT,day TEXT,hour INTEGER,status TEXT,asset_id TEXT);
CREATE INDEX IF NOT EXISTS meta_day_kind ON meta_records(day,kind);
CREATE INDEX IF NOT EXISTS meta_day_start ON meta_records(day,start DESC,id);
CREATE INDEX IF NOT EXISTS meta_start ON meta_records(start DESC,id);
CREATE INDEX IF NOT EXISTS meta_kind_start ON meta_records(kind,start DESC,id);
CREATE INDEX IF NOT EXISTS meta_day_hour_kind_start ON meta_records(day,hour,kind,start DESC,id);
CREATE TABLE IF NOT EXISTS meta_hour_counts(day TEXT,hour INTEGER,kind TEXT,n INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS meta_count_day ON meta_hour_counts(day,hour,kind);
CREATE INDEX IF NOT EXISTS meta_count_kind ON meta_hour_counts(kind,day DESC,hour DESC);
CREATE TABLE IF NOT EXISTS generation(signature TEXT NOT NULL,asset_count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS record_state(id TEXT PRIMARY KEY,digest TEXT NOT NULL,active INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS record_state_active ON record_state(active,id);
CREATE TABLE IF NOT EXISTS record_revisions(id TEXT NOT NULL,digest TEXT NOT NULL,kind TEXT,text TEXT,date TEXT,body TEXT,
 first_snapshot TEXT NOT NULL,PRIMARY KEY(id,digest)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS asset_state(id TEXT PRIMARY KEY,digest TEXT NOT NULL,revision TEXT,active INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS asset_state_active ON asset_state(active,id);
CREATE TABLE IF NOT EXISTS asset_revisions(id TEXT NOT NULL,digest TEXT NOT NULL,revision TEXT,body TEXT NOT NULL,
 first_snapshot TEXT NOT NULL,PRIMARY KEY(id,digest)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS record_asset_links(record_id TEXT NOT NULL,asset_id TEXT NOT NULL,revision TEXT,
 PRIMARY KEY(record_id,asset_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS record_asset_target ON record_asset_links(asset_id,revision,record_id);
CREATE TABLE IF NOT EXISTS record_revision_asset_links(record_id TEXT NOT NULL,digest TEXT NOT NULL,asset_id TEXT NOT NULL,
 revision TEXT,PRIMARY KEY(record_id,digest,asset_id,revision));
CREATE TABLE IF NOT EXISTS retention_dirty_days(day TEXT PRIMARY KEY,serial INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS retention_generation(id INTEGER PRIMARY KEY CHECK(id=1),source_snapshot TEXT NOT NULL,
 serial INTEGER NOT NULL,records INTEGER NOT NULL,assets INTEGER NOT NULL,active_records INTEGER NOT NULL,active_assets INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS retention_commits(serial INTEGER PRIMARY KEY,snapshot TEXT NOT NULL,changed_records INTEGER NOT NULL,
 retained_records INTEGER NOT NULL,restored_records INTEGER NOT NULL,changed_assets INTEGER NOT NULL);
"""


def digest(body):
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def side_path(source):
    return Path(source).resolve().with_name('retained-library.sqlite')


def generation(db):
    if not Path(db).is_file():
        return None
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retention_generation'").fetchone():
            return None
        row=c.execute('SELECT * FROM retention_generation WHERE id=1').fetchone()
        return dict(row) if row else None


def source_meta(c):
    return {key:json.loads(value) for key,value in c.execute("SELECT key,value FROM source.metadata WHERE key IN ('snapshot','sourceDeviceID','recordCount','assetCount')")}


def links(body):
    record=json.loads(body)
    ids=record.get('audioAssetIDs') or []
    ids=[x for x in ids if isinstance(x,str) and x] if isinstance(ids,list) else []
    if isinstance(record.get('audioAssetID'),str) and record['audioAssetID']:
        ids.append(record['audioAssetID'])
    return set(ids)


def saved_day(value):
    if not isinstance(value,str) or len(value)<10:return None
    try:return date.fromisoformat(value[:10]).isoformat()
    except ValueError:return None


def saved_hour(value):
    if not isinstance(value,str) or not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}",value):return None
    try:return datetime.fromisoformat(value.replace('Z','+00:00')).hour
    except ValueError:return None


def update_projection(c,initial,serial):
    """Delete/reinsert metadata only for changed IDs, refresh impacted hour buckets."""
    c.execute('CREATE TEMP TABLE affected_buckets(day TEXT,hour INTEGER,kind TEXT)')
    if not initial:
        c.execute('INSERT INTO affected_buckets SELECT DISTINCT m.day,m.hour,m.kind FROM changed_ids x CROSS JOIN meta_records m ON m.id=x.id')
        c.execute('DELETE FROM meta_records WHERE id IN (SELECT id FROM changed_ids)')
    c.execute("""INSERT INTO meta_records(id,kind,start,day,hour,status,asset_id)
               SELECT r.id,r.kind,r.date,saved_day(r.date),saved_hour(r.date),
               CASE WHEN json_type(r.body,'$.status')='text' THEN json_extract(r.body,'$.status')
                    WHEN json_type(r.body,'$.state')='text' THEN json_extract(r.body,'$.state') END,
               CASE WHEN json_type(r.body,'$.audioAssetID')='text' THEN json_extract(r.body,'$.audioAssetID') END
               FROM changed_ids x CROSS JOIN records r ON r.id=x.id""")
    c.execute('INSERT INTO affected_buckets SELECT DISTINCT m.day,m.hour,m.kind FROM changed_ids x CROSS JOIN meta_records m ON m.id=x.id')
    c.execute("INSERT OR REPLACE INTO retention_dirty_days SELECT DISTINCT coalesce(day,''),? FROM affected_buckets",(serial,))
    if initial:
        c.execute('INSERT INTO meta_hour_counts SELECT day,hour,kind,count(*) FROM meta_records GROUP BY day,hour,kind')
    else:
        for day,hour,kind in c.execute('SELECT DISTINCT day,hour,kind FROM affected_buckets'):
            args=(day,hour,kind)
            c.execute('DELETE FROM meta_hour_counts WHERE day IS ? AND hour IS ? AND kind IS ?',args)
            n=c.execute('SELECT COUNT(*) FROM meta_records WHERE day IS ? AND hour IS ? AND kind IS ?',args).fetchone()[0]
            if n:c.execute('INSERT INTO meta_hour_counts VALUES(?,?,?,?)',(*args,n))


def apply_snapshot(source, target, *, allow_legacy=False, refresh_assets=False):
    source,target=Path(source).resolve(),Path(target).resolve()
    if source==target or not source.is_file():
        raise ValueError('invalid distinct source/archive paths')
    if target.exists() and target.samefile(source):
        raise ValueError('archive must not alias source')
    if target.is_file():
        with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as check:
            tables={r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if tables and 'retention_generation' not in tables:raise ValueError('refusing existing non-retention database')
    target.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(target,timeout=60,uri=True)) as c:
        c.execute('PRAGMA journal_mode=WAL');c.execute('PRAGMA synchronous=FULL')
        c.executescript(SCHEMA)
        c.create_function('hash_body',1,digest,deterministic=True)
        c.create_function('saved_day',1,saved_day,deterministic=True)
        c.create_function('saved_hour',1,saved_hour,deterministic=True)
        c.execute('ATTACH DATABASE ? AS source',(source.as_uri()+'?mode=ro',))
        c.execute('BEGIN IMMEDIATE')
        try:
            meta=source_meta(c)
            snapshot=meta.get('snapshot');device=meta.get('sourceDeviceID')
            if not isinstance(snapshot,str) or not re.fullmatch(r'[0-9a-f]{64}',snapshot):
                raise ValueError('source lacks committed snapshot identity')
            previous=c.execute('SELECT source_snapshot,serial,records,assets FROM retention_generation WHERE id=1').fetchone()
            stored_device=c.execute("SELECT value FROM metadata WHERE key='sourceDeviceID'").fetchone()
            if stored_device and device!=json.loads(stored_device[0]):
                raise ValueError('source device mismatch')
            same_snapshot=bool(previous and previous[0]==snapshot)
            if same_snapshot and not refresh_assets:
                c.rollback();return {'state':'unchanged','snapshot':snapshot,'serial':previous[1],'records':previous[2],'assets':previous[3]}
            serial=1 if previous is None else previous[1]+1
            # A consistent read transaction pins the committed source while local changes publish atomically.
            active_count=meta['recordCount'] if same_snapshot else c.execute('SELECT COUNT(*) FROM source.records').fetchone()[0]
            asset_count=c.execute('SELECT COUNT(*) FROM source.assets').fetchone()[0]
            if active_count!=meta.get('recordCount') or asset_count!=meta.get('assetCount'):
                raise ValueError('source counts differ from committed snapshot')
            hasfp=c.execute("SELECT 1 FROM source.sqlite_master WHERE type='table' AND name='record_fingerprints'").fetchone()
            missing=0 if same_snapshot else active_count if not hasfp else c.execute('SELECT COUNT(*) FROM source.records r LEFT JOIN source.record_fingerprints f ON f.id=r.id WHERE f.body_sha256 IS NULL').fetchone()[0]
            if missing and not allow_legacy:
                raise ValueError('source lacks indexed record fingerprints; explicit legacy import required')
            # The normal path joins narrow ID/fingerprint tables, not every text/JSON value.
            if same_snapshot:
                c.execute('CREATE TEMP VIEW incoming_keys AS SELECT id,digest FROM record_state WHERE active=1')
            elif missing:
                c.execute('CREATE TEMP TABLE incoming_keys(id TEXT PRIMARY KEY,digest TEXT NOT NULL) WITHOUT ROWID')
                if hasfp:
                    c.execute('INSERT INTO incoming_keys SELECT r.id,f.body_sha256 FROM source.records r CROSS JOIN source.record_fingerprints f ON f.id=r.id WHERE f.body_sha256 IS NOT NULL')
                c.execute('INSERT INTO incoming_keys SELECT r.id,hash_body(r.body) FROM source.records r WHERE NOT EXISTS(SELECT 1 FROM incoming_keys k WHERE k.id=r.id)')
            else:
                # A view avoids copying 5.7M key/digest rows to temporary storage per sync.
                c.execute('CREATE TEMP VIEW incoming_keys AS SELECT f.id,f.body_sha256 AS digest FROM source.record_fingerprints f WHERE EXISTS(SELECT 1 FROM source.records r WHERE r.id=f.id)')
            c.execute('CREATE TEMP TABLE changed_ids(id TEXT PRIMARY KEY,digest TEXT NOT NULL) WITHOUT ROWID')
            if not same_snapshot:c.execute('INSERT INTO changed_ids SELECT k.id,k.digest FROM incoming_keys k LEFT JOIN record_state s ON s.id=k.id WHERE s.id IS NULL OR s.digest<>k.digest')
            changed=c.execute('SELECT COUNT(*) FROM changed_ids').fetchone()[0]
            # Keep older exact bodies/asset descriptors in append-only revision tables.
            c.execute('CREATE TEMP TABLE changed_assets(id TEXT PRIMARY KEY,digest TEXT NOT NULL,revision TEXT) WITHOUT ROWID')
            c.execute("""INSERT INTO changed_assets SELECT a.id,hash_body(a.body),json_extract(a.body,'$.contentRevision')
                       FROM source.assets a LEFT JOIN asset_state s ON s.id=a.id WHERE s.id IS NULL OR s.digest<>hash_body(a.body)""")
            changed_a=c.execute('SELECT count(*) FROM changed_assets').fetchone()[0]
            c.execute('CREATE TEMP TABLE absent_assets(id TEXT PRIMARY KEY) WITHOUT ROWID')
            c.execute('INSERT INTO absent_assets SELECT s.id FROM asset_state s WHERE active=1 AND NOT EXISTS(SELECT 1 FROM source.assets a WHERE a.id=s.id)')
            c.execute('CREATE TEMP TABLE restored_assets(id TEXT PRIMARY KEY) WITHOUT ROWID')
            c.execute('INSERT INTO restored_assets SELECT s.id FROM asset_state s WHERE active=0 AND EXISTS(SELECT 1 FROM source.assets a WHERE a.id=s.id)')
            if same_snapshot and not changed_a and not c.execute('SELECT 1 FROM absent_assets UNION ALL SELECT 1 FROM restored_assets LIMIT 1').fetchone():
                c.rollback();return {'state':'unchanged','snapshot':snapshot,'serial':previous[1],'records':previous[2],'assets':previous[3]}
            c.execute('INSERT OR IGNORE INTO asset_revisions SELECT a.id,x.digest,x.revision,a.body,? FROM changed_assets x CROSS JOIN source.assets a ON a.id=x.id',(snapshot,))
            c.execute('INSERT OR REPLACE INTO assets SELECT a.id,a.body FROM changed_assets x CROSS JOIN source.assets a ON a.id=x.id')
            c.execute('INSERT OR REPLACE INTO asset_state SELECT id,digest,revision,1 FROM changed_assets')
            c.execute('UPDATE asset_state SET active=0 WHERE active=1 AND NOT EXISTS(SELECT 1 FROM source.assets a WHERE a.id=asset_state.id)')
            c.execute('UPDATE asset_state SET active=1 WHERE active=0 AND EXISTS(SELECT 1 FROM source.assets a WHERE a.id=asset_state.id)')
            c.execute('INSERT OR IGNORE INTO record_revisions SELECT r.id,x.digest,r.kind,r.text,r.date,r.body,? FROM changed_ids x CROSS JOIN source.records r ON r.id=x.id WHERE x.digest=hash_body(r.body)',(snapshot,))
            # Reject a tampered/inconsistent changed body rather than publishing a false revision.
            bad=c.execute('SELECT COUNT(*) FROM changed_ids x CROSS JOIN source.records r ON r.id=x.id WHERE x.digest<>hash_body(r.body)').fetchone()[0]
            if bad:raise ValueError('changed body fingerprint mismatch')
            c.execute('INSERT OR REPLACE INTO records SELECT r.id,r.kind,r.text,r.date,r.body FROM changed_ids x CROSS JOIN source.records r ON r.id=x.id')
            update_projection(c,previous is None,serial)
            c.execute('INSERT OR REPLACE INTO record_state SELECT id,digest,1 FROM changed_ids')
            retained=0 if same_snapshot else c.execute('UPDATE record_state SET active=0 WHERE active=1 AND NOT EXISTS(SELECT 1 FROM incoming_keys k WHERE k.id=record_state.id)').rowcount
            c.execute('CREATE TEMP TABLE restored_ids(id TEXT PRIMARY KEY) WITHOUT ROWID')
            if not same_snapshot:c.execute('INSERT INTO restored_ids SELECT id FROM record_state WHERE active=0 AND EXISTS(SELECT 1 FROM incoming_keys k WHERE k.id=record_state.id)')
            restored=c.execute('UPDATE record_state SET active=1 WHERE id IN (SELECT id FROM restored_ids)').rowcount
            # Changed asset revision can affect an unchanged *active* record. Retained records
            # never bind to newer audio by ID alone. Missing descriptor remains explicitly NULL.
            c.execute('CREATE TEMP TABLE relink_ids(id TEXT PRIMARY KEY) WITHOUT ROWID')
            c.execute('INSERT INTO relink_ids SELECT id FROM changed_ids')
            c.execute('INSERT OR IGNORE INTO relink_ids SELECT id FROM restored_ids')
            c.execute('INSERT OR IGNORE INTO relink_ids SELECT l.record_id FROM changed_assets a CROSS JOIN record_asset_links l ON a.id=l.asset_id CROSS JOIN record_state s ON s.id=l.record_id WHERE s.active=1')
            # An active record may regain an old unchanged descriptor after absence.
            c.execute('UPDATE record_asset_links SET revision=NULL WHERE asset_id IN (SELECT id FROM absent_assets) AND record_id IN (SELECT id FROM record_state WHERE active=1)')
            c.execute('INSERT OR IGNORE INTO relink_ids SELECT l.record_id FROM restored_assets a CROSS JOIN record_asset_links l ON a.id=l.asset_id CROSS JOIN record_state s ON s.id=l.record_id WHERE s.active=1')
            for rid,body,rev in c.execute('SELECT r.id,r.body,s.digest FROM relink_ids x CROSS JOIN records r ON r.id=x.id CROSS JOIN record_state s ON s.id=r.id'):
                c.execute('DELETE FROM record_asset_links WHERE record_id=?',(rid,))
                for aid in links(body):
                    result=c.execute('SELECT revision FROM asset_state WHERE id=? AND active=1',(aid,)).fetchone()
                    arev=result[0] if result else None
                    c.execute('INSERT INTO record_asset_links VALUES(?,?,?)',(rid,aid,arev))
                    if arev is not None:c.execute('INSERT OR IGNORE INTO record_revision_asset_links VALUES(?,?,?,?)',(rid,rev,aid,arev))
            total=previous[2] if same_snapshot else c.execute('SELECT COUNT(*) FROM record_state').fetchone()[0]
            assets=c.execute('SELECT COUNT(*) FROM asset_state').fetchone()[0]
            union_signature=digest(f'{snapshot}:{serial}')
            c.executemany('INSERT OR REPLACE INTO metadata VALUES(?,?)',[(k,json.dumps(v)) for k,v in {'snapshot':union_signature,'sourceSnapshot':snapshot,'sourceDeviceID':device,'recordCount':total,'assetCount':assets,'activeRecordCount':active_count,'activeAssetCount':asset_count}.items()])
            c.execute('DELETE FROM generation')
            c.execute('INSERT INTO generation VALUES(?,?)',(json.dumps([2,'snapshot',union_signature,total,assets]),assets))
            c.execute('INSERT OR REPLACE INTO retention_generation VALUES(1,?,?,?,?,?,?)',(snapshot,serial,total,assets,active_count,asset_count))
            c.execute('INSERT INTO retention_commits VALUES(?,?,?,?,?,?)',(serial,snapshot,changed,retained,restored,changed_a))
            c.commit()
            return {'state':'published','snapshot':snapshot,'serial':serial,'records':total,'active_records':active_count,'retained_records':total-active_count,'assets':assets,'changed_records':changed,'changed_assets':changed_a,'newly_absent':retained}
        except BaseException:
            c.rollback();raise


def asset_bindings(c, record_id):
    """Reader must require this revision to equal receipt/descriptor revision before playback.
    Empty mapping for retained text also forbids session/time inference on that text.
    """
    return {row[0]:row[1] for row in c.execute('SELECT asset_id,revision FROM record_asset_links WHERE record_id=?',(record_id,))}


def snapshot_key(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as c:
        row=c.execute("SELECT value FROM metadata WHERE key='snapshot'").fetchone()
        return json.loads(row[0]) if row else None


def mark_ready(current,target):
    """A partially imported old backup cannot activate as the permanent reader."""
    expected=snapshot_key(current)
    with closing(sqlite3.connect(target,timeout=60)) as c, c:
        row=c.execute('SELECT source_snapshot FROM retention_generation WHERE id=1').fetchone()
        if not row or row[0]!=expected:raise ValueError('current snapshot has not been fully published')
        c.execute("INSERT OR REPLACE INTO metadata VALUES('retentionReady','true')")


def bootstrap_sequence(backups,current,target,*,allow_legacy=False,refresh_assets=False):
    """Resume a interrupted ordered bootstrap without republishing an older generation."""
    backups=list(backups)
    target=Path(target).resolve()
    for source in backups+[current]:
        source=Path(source).resolve()
        if source==target or (target.exists() and source.exists() and target.samefile(source)):
            raise ValueError('archive target aliases a source')
    prior=generation(target)
    if prior and backups:
        with closing(sqlite3.connect(Path(target).resolve().as_uri()+'?mode=ro',uri=True)) as c:
            known={r[0] for r in c.execute('SELECT snapshot FROM retention_commits')}
        pending=[p for p in backups if snapshot_key(p) not in known]
        if pending and prior['source_snapshot'] not in [snapshot_key(p) for p in backups]:
            raise ValueError('cannot insert an unseeded old snapshot after current publication')
        backups=pending
    for source in backups:
        yield apply_snapshot(source,target,allow_legacy=allow_legacy)
    result=apply_snapshot(current,target,allow_legacy=allow_legacy,refresh_assets=refresh_assets)
    mark_ready(current,target)
    yield result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--current',type=Path,required=True);p.add_argument('--target',type=Path)
    p.add_argument('--bootstrap',type=Path,action='append',default=[]);p.add_argument('--allow-legacy',action='store_true');p.add_argument('--refresh-assets',action='store_true')
    args=p.parse_args();target=args.target or side_path(args.current)
    for result in bootstrap_sequence(args.bootstrap,args.current,target,allow_legacy=args.allow_legacy,refresh_assets=args.refresh_assets):
        print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
