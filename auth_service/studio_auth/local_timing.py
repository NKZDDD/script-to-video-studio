"""Allowlisted numeric timing evidence; no arbitrary strings or paths."""
from pydantic import Field, field_validator
from .admin import Body

STAGES = {'materials', 'references', 'outputs_scan', 'outputs_validate', 'history',
          'capabilities', 'configuration', 'assemble_response', 'lock_wait', 'json_encode', 'response_write'}
COUNTS = {'tasks', 'files_read', 'cache_hits', 'directories_scanned',
          'outputs_checked', 'outputs_reused', 'snapshot_hit'}


class Timing(Body):
    stages_ms: dict[str, int] = Field(default_factory=dict, max_length=11)
    counts: dict[str, int] = Field(default_factory=dict, max_length=7)

    @field_validator('stages_ms', 'counts', mode='before')
    @classmethod
    def numeric_only(cls, value, info):
        allowed = STAGES if info.field_name == 'stages_ms' else COUNTS
        if not isinstance(value, dict) or any(k not in allowed or type(v) is not int or not 0 <= v <= 604800000
                                              for k, v in value.items()):
            raise ValueError('invalid local timing evidence')
        return value
