"""Incremental readable Markdown mirror of the canonical retained archive.
A distinct destination; never alters official per-record mirror or raw audio.
Only explicitly dirty dates are exported; no deletion. Canonical raw JSON remains
in SQLite revisions; Markdown is an easy-to-read text view with record citations.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from retention_archive import saved_day


def day_file(root,day):
    if day and saved_day(day)!=day:raise ValueError('invalid date key')
    return root/day[:4]/day[5:7]/f'{day}.md' if day else root/'undated.md'


def export_retained_markdown(db,root,*,limit=32):
    db,root=Path(db).resolve(),Path(root).resolve()
    if root==db.parent/'library' or (db.parent/'library').resolve() in root.parents:
        raise ValueError('use a separate retained Markdown destination')
    if not 1<=limit<=366:raise ValueError('invalid export batch size')
    with closing(sqlite3.connect(db,timeout=30)) as c:
        keys=c.execute('SELECT day,serial FROM retention_dirty_days ORDER BY day LIMIT ?',(limit,)).fetchall()
        written=[]
        for day,_ in keys:
            # Hold the SQLite read snapshot for a single day only. If a sync races,
            # conditional acknowledgement leaves its newer generation dirty.
            c.execute('BEGIN')
            marker=c.execute('SELECT serial FROM retention_dirty_days WHERE day=?',(day,)).fetchone()
            if not marker:
                c.rollback();continue
            serial=marker[0];path=day_file(root,day);path.parent.mkdir(parents=True,exist_ok=True)
            fd,temp=tempfile.mkstemp(prefix='.voicedesk-retained-',suffix='.tmp',dir=path.parent,text=True)
            try:
                with os.fdopen(fd,'w',encoding='utf-8',newline='\n') as out:
                    out.write(f'# {day or "未标日期"}\n\n')
                    out.write('本地保留档案的可读镜像。原始正文与历史版本仍完整保存在 SQLite。\n\n')
                    rows=c.execute('''SELECT r.id,r.kind,r.date,r.text FROM meta_records m CROSS JOIN records r ON r.id=m.id
                                      WHERE m.day IS ? ORDER BY m.start,m.id''',(day or None,))
                    count=0
                    for rid,kind,dt,text in rows:
                        count+=1
                        out.write(f'## {kind} · {dt or "无时间"}\n\n')
                        out.write('来源记录 ID: '+json.dumps(rid,ensure_ascii=False)+'\n\n')
                        for line in (text or '').splitlines():out.write('> '+line+'\n')
                        out.write('\n')
                    if not count:out.write('本日期没有记录。\n')
                    out.flush();os.fsync(out.fileno())
                c.rollback()
                # Concurrent exporters could overwrite a newer mirror with old content.
                # Obtain the writer lock, recheck marker, then publish and acknowledge.
                c.execute('BEGIN IMMEDIATE')
                current=c.execute('SELECT serial FROM retention_dirty_days WHERE day=?',(day,)).fetchone()
                if current and current[0]==serial:
                    os.replace(temp,path);c.execute('DELETE FROM retention_dirty_days WHERE day=? AND serial=?',(day,serial));c.commit();written.append(day)
                else:c.rollback()
            finally:
                if c.in_transaction:c.rollback()
                Path(temp).unlink(missing_ok=True)
        left=c.execute('SELECT COUNT(*) FROM retention_dirty_days').fetchone()[0]
    return {'written':len(written),'remaining':left}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,required=True);p.add_argument('--root',type=Path,required=True);p.add_argument('--limit',type=int,default=32);args=p.parse_args()
    print(json.dumps(export_retained_markdown(args.db,args.root,limit=args.limit)))

if __name__=='__main__':main()
