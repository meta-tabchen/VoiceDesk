"""Short-lived SQLite commit stamps + exact-revision ledger result cache.
No persistent handles, file writes, private content, or TTL-stale reports.
"""
from collections import OrderedDict
from pathlib import Path
from threading import Lock
import os
import sqlite3

from analytics_engine import summary,report_range
from voice_workflow import correction_path


from sqlite_read_revision import sqlite_revision,file_revision,UnstableRevision


def ledger_revision(history,archive):
    try:
        plan=Path(history).with_name('history-plan.json')
        return sqlite_revision(history),sqlite_revision(archive),sqlite_revision(correction_path(history)),file_revision(plan)
    except (UnstableRevision,OSError):
        return None


class LedgerReports:
    def __init__(self,history,archive=None):
        self.history=Path(history);self.archive=Path(archive) if archive else None
        self.cache=OrderedDict();self.lock=Lock()

    def get(self,from_day=None,to_day=None,tz='+08:00'):
        start,end,_,label=report_range(from_day,to_day,tz)
        key=(start.isoformat(),end.isoformat(),label)
        with self.lock:
            before=ledger_revision(self.history,self.archive)
            cached=self.cache.get(key)
            if before is not None and cached and cached[0]==before:
                self.cache.move_to_end(key);return cached[1]
            value=summary(self.history,self.archive,*key)
            after=ledger_revision(self.history,self.archive)
            # A commit while computing invalidates the result for future requests.
            # Do not ever mark a prior-generation report as current.
            if before is not None and before==after:
                self.cache[key]=(before,value);self.cache.move_to_end(key)
                while len(self.cache)>4:self.cache.popitem(last=False)
            else:self.cache.pop(key,None)
            return value

    def warm_default(self):
        # Background only: startup/initial overview must not wait for this work.
        # Windows per-thread priority; do not change server process priority.
        if os.name=='nt':
            import ctypes
            kernel=ctypes.windll.kernel32;kernel.GetCurrentThread.restype=ctypes.c_void_p
            kernel.SetThreadPriority.argtypes=[ctypes.c_void_p,ctypes.c_int]
            kernel.SetThreadPriority(kernel.GetCurrentThread(),-1)
        if self.history.is_file():
            try:self.get()
            except (sqlite3.Error,OSError):pass  # real request retries; no stale result published
