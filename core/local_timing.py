"""Numeric-only local performance evidence; never accepts paths or user text."""
from contextlib import contextmanager
from contextvars import ContextVar
import time

STAGES = frozenset(('materials', 'references', 'outputs_scan', 'outputs_validate',
                    'history', 'capabilities', 'configuration', 'assemble_response',
                    'lock_wait', 'json_encode', 'response_write'))
COUNTS = frozenset(('tasks', 'files_read', 'cache_hits', 'directories_scanned',
                    'outputs_checked', 'outputs_reused', 'snapshot_hit'))
_current = ContextVar('local_timing', default=None)
_stack = ContextVar('local_timing_stack', default=None)


def clean(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for field, allowed in (('stages_ms', STAGES), ('counts', COUNTS)):
        source = value.get(field, {})
        if isinstance(source, dict):
            result[field] = {k: min(604800000, max(0, round(v))) for k, v in source.items()
                             if k in allowed and type(v) in (int, float) and 0 <= v <= 604800000}
    return result


@contextmanager
def collect():
    value = {'stages_ms': {}, 'counts': {}}
    token = _current.set(value)
    stack_token = _stack.set([])
    try:
        yield value
    finally:
        _current.reset(token)
        _stack.reset(stack_token)


@contextmanager
def stage(name):
    start = time.perf_counter()
    stack = _stack.get()
    frame = [0.0]
    if stack is not None:
        stack.append(frame)
    try:
        yield
    finally:
        elapsed = (time.perf_counter() - start) * 1000
        if stack is not None:
            stack.pop()
            if stack:
                stack[-1][0] += elapsed
        value = _current.get()
        if value is not None and name in STAGES:
            times = value['stages_ms']
            times[name] = times.get(name, 0) + max(0, elapsed - frame[0])


def count(name, n=1):
    value = _current.get()
    if value is not None and name in COUNTS:
        value['counts'][name] = value['counts'].get(name, 0) + n


@contextmanager
def timed_lock(lock):
    with stage('lock_wait'):
        lock.acquire()
    try:
        yield
    finally:
        lock.release()
