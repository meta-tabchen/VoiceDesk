"""Separate anonymous allocation from explicitly reviewed known identity candidates.

A name/merge is a presentation decision, not a clean reference enrollment.
The worker never sources known suggestions from the old mutable cluster centers.
"""
from dataclasses import dataclass
from contextlib import contextmanager
import sqlite3
from pathlib import Path
from identity_workflow import IdentitySnapshot,raw_profiles,read_identity
from voice_workflow import correction_path
from known_gallery_experiment import Template,decide,conflict_review

def history_path(c):
    main=next((r[2] for r in c.execute("PRAGMA database_list") if r[1]=="main"),"")
    return Path(main) if main else None

def identity_signature(c):
    path=history_path(c)
    if path is None:return None
    side=correction_path(path)
    def stamp(p):
        try:s=p.stat();return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns
        except FileNotFoundError:return None
    return stamp(side),stamp(side.with_name(side.name+"-wal"))

@contextmanager
def hold_identity_view(history_db):
    """Keep an existing sidecar read snapshot through a new chunk commit.

    In the normal rollback-journal sidecar this serializes a concurrent name/
    merge commit against allocation. It never creates or writes the sidecar.
    The allocator additionally checks the identity generation before updating.
    """
    side=correction_path(history_db)
    if not side.is_file():
        yield
        return
    c=sqlite3.connect(side.resolve().as_uri()+"?mode=ro",uri=True,timeout=30)
    try:
        c.execute("BEGIN")
        c.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        yield
    finally:c.close()


def state_for(c):
    rows=raw_profiles(c);path=history_path(c)
    return read_identity(path,rows) if path else IdentitySnapshot(rows)

def named_raw_ids(c,state=None):
    """Protect all members of explicitly named canonical groups, not just roots."""
    if state is None:state=state_for(c)
    return {sid for sid in state.rows if (state.names.get(state.canonical(sid)) or "").strip()}

@dataclass(frozen=True)
class ReviewedEnrollment:
    identity:str
    source:str
    vector:object
    encoder:str
    # Independent explicit enrollment, not ordinary transcript correction,
    # cluster name or model-assigned historic evidence.
    human_confirmed:bool=False
    purity_reviewed:bool=False
    enrollment_confirmed:bool=False

def suggest_reviewed(query,state,enrollments=(),exclude_sources=()):
    """Advisory pure function only. Never assigns a raw/real identity or writes.
    No production enrollment provider exists until the owner enables review.
    """
    gallery=[]
    for e in enrollments:
        if not (e.human_confirmed and e.purity_reviewed and e.enrollment_confirmed):continue
        if e.encoder!="ReDimNet2plus+CAMPPlus-v1" or e.identity not in state.rows:continue
        root=state.canonical(e.identity)
        if not (state.names.get(root) or "").strip():continue
        if not e.source:continue
        gallery.append(Template(root,e.source,e.vector))
    if query is None or not gallery:
        return dict(identity=None,reason="no_reviewed_enrollment",ranks=[],gap=None)
    return decide(query,gallery,exclude_sources=exclude_sources)

def review_conflicts(proposals,incompatible_labels):
    """Incompatible local speaker labels do not greedily consume alternate names."""
    return conflict_review(proposals,incompatible_labels)
