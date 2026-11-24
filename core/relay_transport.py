from . import cloud_config, cloud_usage
from .apiutil import TASK_FATAL, ApiError
from .studio_login import LoginRequired


def event_id():
    if not cloud_usage.reference():
        cloud_usage.begin()
    ref = cloud_usage.reference()
    if not ref:
        raise ApiError("转发缺少任务用量编号，请重新建立任务", kind=TASK_FATAL)
    return ref["event"]["event_id"]


def call(owner, action, body):
    with cloud_config._lock:
        manager = cloud_config._manager
        if not manager or owner != cloud_config._owner:
            raise LoginRequired()
    return manager._account_request("relay/" + action, body, owner)
