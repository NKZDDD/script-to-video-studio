"""Allowlisted timing and failure codes; no arbitrary strings or paths."""
from typing import Literal
from pydantic import Field, field_validator, model_serializer
from .admin import Body

STAGES = {'materials', 'references', 'outputs_scan', 'outputs_validate', 'history',
          'capabilities', 'configuration', 'assemble_response', 'lock_wait', 'json_encode', 'response_write', 'consistency',
          'session_wait', 'session_check', 'adapter_load', 'update_wait', 'submitted_scan'}
COUNTS = {'tasks', 'files_read', 'cache_hits', 'directories_scanned',
          'outputs_checked', 'outputs_reused', 'snapshot_hit', 'refresh_retries'}


class LocalFailure(Body):
    stage: str = 'unknown'
    reason: Literal['input_changed', 'output_changed', 'publication_changed', 'file_missing',
                    'access_denied', 'invalid_json', 'invalid_text', 'io_timeout', 'io_error',
                    'validation_error', 'unexpected_error']
    exception: Literal['ConcurrentChange', 'FileNotFoundError', 'PermissionError', 'JSONDecodeError',
                       'UnicodeError', 'TimeoutError', 'OSError', 'ValueError', 'Exception']
    errno: int | None = Field(default=None, ge=0, le=65535, strict=True)
    winerror: int | None = Field(default=None, ge=0, le=65535, strict=True)

    @field_validator('stage')
    @classmethod
    def allowed_stage(cls, value):
        if value not in STAGES | {'unknown'}:
            raise ValueError('invalid local failure stage')
        return value


class Timing(Body):
    stages_ms: dict[str, int] = Field(default_factory=dict, max_length=len(STAGES))
    counts: dict[str, int] = Field(default_factory=dict, max_length=8)
    failure: LocalFailure | None = None

    @model_serializer(mode='wrap')
    def omit_absent_failure(self, handler):
        data = handler(self)
        if self.failure is None:
            data.pop('failure', None)
        else:
            data['failure'] = {k: v for k, v in data['failure'].items() if v is not None}
        return data

    @field_validator('stages_ms', 'counts', mode='before')
    @classmethod
    def numeric_only(cls, value, info):
        allowed = STAGES if info.field_name == 'stages_ms' else COUNTS
        if not isinstance(value, dict) or any(k not in allowed or type(v) is not int or not 0 <= v <= 604800000
                                              for k, v in value.items()):
            raise ValueError('invalid local timing evidence')
        return value
