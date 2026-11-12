"""Read-only, per-project file snapshots for views and fresh assembly preflight.

Writers keep the store's existing transaction lock. Readers check file identities
before/after reading and keep the last complete view on a concurrent replacement.
Assembly uses a new force=True reader per request; no previous view cache is used
by production preflight or task execution.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import json
import os

from . import local_timing as timing

current = ContextVar('incremental_files', default=None)


def signature(path):
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino
    except FileNotFoundError:
        return None


class Reader:
    def __init__(self):
        self.cache = {}
        self.seen = {}
        self.force = False

    @contextmanager
    def cycle(self, force=False):
        self.seen = {}
        self.force = force
        token = current.set(self)
        try:
            yield self
        finally:
            current.reset(token)
            # Prune files no longer referenced by the active material/history.
            self.cache = {k: v for k, v in self.cache.items() if k in self.seen}

    def read(self, path, default=None, *, text=False):
        key = (os.path.abspath(path), text)
        if key in self.seen:
            timing.count('cache_hits')
            return copy.deepcopy(self.seen[key][1])
        stamp = signature(path)
        cached = self.cache.get(key)
        if stamp is None:
            if text:
                # read_text has no missing-file default. Preserve that contract
                # so a disconnected/deleted required document is not an empty one.
                raise FileNotFoundError(path)
            value = default
        elif not self.force and cached and cached[0] == stamp:
            value = cached[1]
            timing.count('cache_hits')
        else:
            with open(path, 'r', encoding='utf-8-sig') as f:
                value = f.read().strip() if text else json.load(f)
            timing.count('files_read')
            if signature(path) != stamp:
                raise OSError('project changed during read')
        self.seen[key] = self.cache[key] = (stamp, value)
        return copy.deepcopy(value)

    def forget(self):
        self.cache.clear()
        self.seen.clear()

    def invalidate(self, path):
        for text in (True, False):
            key = (os.path.abspath(path), text)
            self.cache.pop(key, None)
            self.seen.pop(key, None)
