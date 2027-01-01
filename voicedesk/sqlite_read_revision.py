"""Short, content-free SQLite commit-generation reads for Windows local caches."""
from pathlib import Path
import os
import sys


class UnstableRevision(Exception):
    pass


def header(path,n):
    """Read only format metadata, then close (Windows must permit file replacement)."""
    with path.open('rb') as f:
        st=os.fstat(f.fileno());data=f.read(n);end=os.fstat(f.fileno())
    sig=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)
    if sig!=(end.st_dev,end.st_ino,end.st_size,end.st_mtime_ns):raise UnstableRevision()
    return sig,data


def sqlite_revision(path):
    """SQLite rollback DB change counter; WAL commit header if currently active.

    For WAL, the two 48-byte WalIndexHdr copies must agree, and mxFrame must
    identify a committed frame whose salts/checksums match. Any unsupported,
    torn or missing metadata is deliberately an uncacheable read. Only headers
    are read; segment text/audio/biometric vectors never enter this check.
    """
    if not path:return ('absent',)
    path=Path(path).resolve()
    try:
        main,db_head=header(path,100)
    except FileNotFoundError:return ('absent',)
    if len(db_head)!=100 or db_head[:16]!=b'SQLite format 3\0':raise UnstableRevision()
    journal=path.with_name(path.name+'-journal')
    try:
        if journal.stat().st_size:raise UnstableRevision()
    except FileNotFoundError:pass
    wal=path.with_name(path.name+'-wal');shm=path.with_name(path.name+'-shm')
    try:wal_sig,wal_head=header(wal,32)
    except FileNotFoundError:return main,db_head[:100],None
    if wal_sig[2]==0:return main,db_head[:100],wal_sig
    if len(wal_head)!=32:raise UnstableRevision()
    page=int.from_bytes(wal_head[8:12],'big')
    if page<512 or page>65536 or page&(page-1):raise UnstableRevision()
    try:_,index=header(shm,96)
    except FileNotFoundError:raise UnstableRevision() from None
    if len(index)!=96 or index[:48]!=index[48:] or index[12]!=1 or int.from_bytes(index[:4],sys.byteorder)!=3007000:
        raise UnstableRevision()
    hdr=index[:48];mx=int.from_bytes(hdr[16:20],sys.byteorder)
    if mx:
        offset=32+(mx-1)*(24+page)
        if offset+24+page>wal_sig[2]:raise UnstableRevision()
        with wal.open('rb') as f:f.seek(offset);frame=f.read(24)
        if len(frame)!=24 or not int.from_bytes(frame[4:8],'big') or frame[8:16]!=wal_head[16:24]:raise UnstableRevision()
        for a,b in ((24,16),(28,20)):
            if int.from_bytes(hdr[a:a+4],sys.byteorder)!=int.from_bytes(frame[b:b+4],'big'):raise UnstableRevision()
    # Recheck actual shared commit header and on-disk WAL metadata; if reset or
    # another transaction happened during the read, don't cache this revision.
    if header(shm,96)[1]!=index or header(wal,32)!=(wal_sig,wal_head):raise UnstableRevision()
    return main,db_head[:100],wal_sig,wal_head,hdr


def file_revision(path):
    try:
        st=Path(path).stat();return st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns
    except FileNotFoundError:return None


