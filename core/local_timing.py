"""Allowlisted local performance/failure evidence; never includes paths or user text."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import time

STAGES = frozenset(('materials', 'references', 'outputs_scan', 'outputs_validate',
                    'history', 'capabilities', 'configuration', 'assemble_response',
                    'lock_wait', 'json_encode', 'response_write', 'consistency',
                    'session_wait', 'session_check', 'adapter_load', 'update_wait', 'submitted_scan'))
COUNTS = frozenset(('tasks', 'files_read', 'cache_hits', 'directories_scanned',
                    'outputs_checked', 'outputs_reused', 'snapshot_hit', 'refresh_retries'))
REASONS = frozenset(('input_changed', 'output_changed', 'publication_changed', 'file_missing',
                     'access_denied', 'invalid_json', 'invalid_text', 'io_timeout', 'io_error',
                     'validation_error', 'unexpected_error'))
EXCEPTIONS = frozenset(('ConcurrentChange', 'FileNotFoundError', 'PermissionError', 'JSONDecodeError',
                        'UnicodeError', 'TimeoutError', 'OSError', 'ValueError', 'Exception'))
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
    failure = value.get('failure')
    if isinstance(failure, dict):
        safe = {k: v for k, allowed in (('stage', STAGES | {'unknown'}), ('reason', REASONS),
                                        ('exception', EXCEPTIONS))
                if isinstance(v := failure.get(k), str) and v in allowed}
        for k in ('errno', 'winerror'):
            v = failure.get(k)
            if type(v) is int and 0 <= v <= 65535:
                safe[k] = v
        if safe:
            result['failure'] = safe
    return result


def record_failure(exc, stage='unknown'):
    value = _current.get()
    if value is None or 'failure' in value:
        return
    from .incremental_files import ConcurrentChange
    if isinstance(exc, ConcurrentChange):
        reason, name = exc.change_reason, 'ConcurrentChange'
    else:
        reason, name = 'unexpected_error', 'Exception'
        for cls, code in ((FileNotFoundError, 'file_missing'), (PermissionError, 'access_denied'),
                          (json.JSONDecodeError, 'invalid_json'), (UnicodeError, 'invalid_text'),
                          (TimeoutError, 'io_timeout'), (OSError, 'io_error'), (ValueError, 'validation_error')):
            if isinstance(exc, cls):
                reason, name = code, cls.__name__
                break
    value['failure'] = clean({'failure': dict(stage=stage, reason=reason, exception=name,
        errno=getattr(exc, 'errno', None), winerror=getattr(exc, 'winerror', None))})['failure']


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
    except Exception as exc:
        # Nested stages retain the innermost failing stage.
        record_failure(exc, name)
        raise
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
def timed_lock(lock, name='lock_wait'):
    with stage(name):
        lock.acquire()
    try:
        yield
    finally:
        lock.release()
