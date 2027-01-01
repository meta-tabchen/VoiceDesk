"""Rebuildable local candidate index, no transcript evidence stored or returned.
FTS5 over encoded Unicode unigrams/bigrams is a recall-preserving prefilter,
including two-character Chinese terms. The original text is always rechecked.
"""
from contextlib import closing
from functools import lru_cache
import argparse,json,sqlite3,time
from pathlib import Path

KINDS=("transcript","highlight","summary","reflection","memory")
VERSION=1

def signature(path):
    p=Path(path).resolve()
    def stat(x):
        try:s=x.stat();return [s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns]
        except FileNotFoundError:return None
    return [str(p),stat(p),stat(p.with_name(p.name+"-wal"))]

def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)

@lru_cache(maxsize=65536)
def unigram(ch):return "u%06x"%ord(ch)
@lru_cache(maxsize=131072)
def bigram(a,b):return "b%06x%06x"%(ord(a),ord(b))

def tokens(text):
    # Terms and original local text both use casefold; for retained SQLite LIKE
    # this can admit extra Unicode equivalences, but cannot exclude true ASCII
    # LIKE or literal Chinese matches. Original LIKE and text_score still run.
    s=str(text or "").casefold()
    return {unigram(c) for c in set(s)}|{bigram(a,b) for a,b in set(zip(s,s[1:]))}

def expression(terms):
    clauses=[]
    for term in terms:
        s=term.casefold()
        if not s:continue
        ts={unigram(s)} if len(s)==1 else {bigram(a,b) for a,b in zip(s,s[1:])}
        clauses.append("("+" AND ".join(sorted(ts))+")")
    return " OR ".join(clauses)

def source_generation(con,kind):
    row=con.execute("SELECT signature FROM generation WHERE kind=?",(kind,)).fetchone()
    return json.loads(row[0]) if row else None

def sidecar_path(history_db):return Path(history_db).with_name("assistant-search-index.sqlite")

def candidate_rowids(path,source,kind,terms):
    """Return None for absent/stale index (original complete search fallback)."""
    q=expression(terms)
    if not q or not Path(path).is_file():return None
    before=signature(source)
    try:
        with closing(readonly(path)) as c:
            if c.execute("PRAGMA user_version").fetchone()[0]!=VERSION:return None
            generation=source_generation(c,kind)
            table={"sync":"sync_grams","history":"history_grams"}[kind]
            rows={r[0] for r in c.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH ?",(q,))}
            if generation!=before:
                # Retained record digests and immutable history rowids reveal
                # the exact delta even while a refreshed sidecar is pending.
                # Include every changed row (not just matching old grams), then
                # let the original predicate decide. No false empty stale index.
                if not generation or generation[0]!=before[0] or generation[1][:2]!=before[1][:2]:return None
                doc={"sync":"sync_docs","history":"history_docs"}[kind]
                old={r[0]:tuple(r[1:]) for r in c.execute(f"SELECT * FROM {doc}")}
                with closing(readonly(source)) as src:now,stable=metadata(src,kind)
                if not stable:return None
                changed={k for k,v in now.items() if old.get(k)!=v};removed=set(old)-set(now)
                if kind=="history" and not changed and not removed:return None
                rows=(rows&set(now))|changed
        return sorted(rows) if signature(source)==before else None
    except (sqlite3.Error,ValueError,OSError):return None

def schema(c):
    c.executescript("""
        CREATE TABLE IF NOT EXISTS generation(kind TEXT PRIMARY KEY,signature TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sync_docs(rowid INTEGER PRIMARY KEY,key TEXT,digest TEXT);
        CREATE TABLE IF NOT EXISTS history_docs(rowid INTEGER PRIMARY KEY,sha TEXT,model TEXT,idx INTEGER,start REAL,duration REAL);
        CREATE VIRTUAL TABLE IF NOT EXISTS sync_grams USING fts5(tokens,content='',contentless_delete=1,detail=none);
        CREATE VIRTUAL TABLE IF NOT EXISTS history_grams USING fts5(tokens,content='',contentless_delete=1,detail=none);
    """)
    c.execute(f"PRAGMA user_version={VERSION}")

def tables(c):return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}

def metadata(src,kind):
    if kind=="history":
        return {r[0]:tuple(r[1:]) for r in src.execute("SELECT rowid,sha,model,idx,start,duration FROM chunks")},True
    retained="record_state" in tables(src)
    marks=",".join("?" for _ in KINDS)
    sql=(f"SELECT r.rowid,r.id,s.digest FROM records r LEFT JOIN record_state s ON s.id=r.id WHERE r.kind IN ({marks})"
         if retained else f"SELECT rowid,id,NULL FROM records WHERE kind IN ({marks})")
    out={r[0]:tuple(r[1:]) for r in src.execute(sql,KINDS)}
    return out,retained and all(v[1] is not None for v in out.values())

def groups(keys,size=128):
    keys=list(keys)
    for i in range(0,len(keys),size):yield keys[i:i+size]

def update(c,source,kind):
    before=signature(source);old_generation=source_generation(c,kind)
    if before==old_generation:return dict(kind=kind,unchanged=True)
    doc,fts={"sync":("sync_docs","sync_grams"),"history":("history_docs","history_grams")}[kind]
    with closing(readonly(source)) as src:
        now,stable=metadata(src,kind)
        old={r[0]:tuple(r[1:]) for r in c.execute(f"SELECT * FROM {doc}")}
        changed={k for k,v in now.items() if old.get(k)!=v}
        removed=set(old)-set(now)
        # Retained digest tracks in-place source updates. Legacy source has no
        # revisions, so any change triggers rebuild. History commits are immutable
        # INSERT/REPLACE rows; a structural-no-change update is conservatively rebuilt.
        same_file=bool(old_generation and old_generation[0]==before[0] and old_generation[1][:2]==before[1][:2])
        if not same_file or not stable or (kind=="history" and not changed and not removed):
            changed=set(now);removed=set(old)-set(now)
        for key in (changed&set(old))|removed:
            c.execute(f"DELETE FROM {fts} WHERE rowid=?",(key,));c.execute(f"DELETE FROM {doc} WHERE rowid=?",(key,))
        total=0;t=time.monotonic()
        for batch in groups(sorted(changed)):
            marks=",".join("?" for _ in batch)
            if kind=="sync":rows=src.execute(f"SELECT rowid,text FROM records WHERE rowid IN ({marks})",batch)
            else:rows=src.execute(f"SELECT rowid,result FROM chunks WHERE rowid IN ({marks})",batch)
            docs=[];ftsrows=[]
            for rid,raw in rows:
                if kind=="sync":grams=tokens(raw)
                else:
                    grams=set()
                    for seg in json.loads(raw).get("segments",[]):
                        grams.update(tokens(seg.get("text")))
                docs.append((rid,*now[rid]));ftsrows.append((rid," ".join(grams)))
            if len(docs)!=len(batch):raise RuntimeError("Source changed during index")
            c.executemany(f"INSERT INTO {doc} VALUES({','.join('?' for _ in range(len(docs[0])))})",docs)
            c.executemany(f"INSERT INTO {fts}(rowid,tokens) VALUES(?,?)",ftsrows)
            total+=len(docs)
            if total%2048==0:print(json.dumps(dict(kind=kind,indexed=total,target=len(changed),seconds=time.monotonic()-t)),flush=True)
        if signature(source)!=before:raise RuntimeError("Source changed during index")
        c.execute("INSERT OR REPLACE INTO generation VALUES(?,?)",(kind,json.dumps(before)))
        return dict(kind=kind,indexed=total,deleted=len(removed),documents=len(now),seconds=time.monotonic()-t)

def build(history,archive,out):
    history,archive,out=map(Path,(history,archive,out))
    if not history.is_file() or not archive.is_file():raise FileNotFoundError("Source DB")
    if out.resolve() in (history.resolve(),archive.resolve()):raise ValueError("Derived path must differ")
    out.parent.mkdir(parents=True,exist_ok=True)
    temp=out.with_name(out.name+".building")
    if temp.exists():raise FileExistsError("Existing incomplete candidate index")
    c=sqlite3.connect(temp)
    try:
        if out.is_file():
            with closing(readonly(out)) as old:old.backup(c)
        schema(c);c.commit()
        c.execute("BEGIN")
        results=[update(c,history,"history"),update(c,archive,"sync")]
        c.commit()
    finally:c.close()
    temp.replace(out)
    return results

def main():
    p=argparse.ArgumentParser();p.add_argument("--build",action="store_true")
    p.add_argument("--history-db",type=Path,required=True);p.add_argument("--archive-db",type=Path,required=True);p.add_argument("--output",type=Path,required=True);a=p.parse_args()
    if not a.build:return
    print(json.dumps(build(a.history_db,a.archive_db,a.output)),flush=True)
if __name__=="__main__":main()
