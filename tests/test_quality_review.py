"""Manual review flags, exact batch rerolls, and rollback without provider calls."""
from pathlib import Path

import pytest

from core import agent_projects as A, assemble
from core.store import Project
from server import agent_api, app
from test_output_actions import project
from test_agent_workspace import pj, CAPS, plan_for, publish, image, resolve, wait_job


@pytest.mark.parametrize("kind", [k for k in A.LEGACY_KINDS if k != "video"])
def test_review_persists_without_changing_completion_or_material(project, kind):
    before = project.tasks()
    content = A.inside(project.root, f"02_固定资产/{kind}.png").read_bytes()
    A.set_quality_review(project, kind, True)
    row = next(t for t in A.view(Project(project.root))["tasks"] if t["key"] == kind)
    assert row["rejected"] and row["done"]
    assert project.tasks() == before
    assert A.inside(project.root, row["output"]).read_bytes() == content
    moved = assemble.reroll(project, kind)
    row = next(t for t in A.view(project)["tasks"] if t["key"] == kind)
    assert row["rejected"] and not row["done"]
    # A successful replacement is not an automatic human acceptance.
    A.inside(project.root, row["output"]).write_bytes(content)
    assert next(t for t in A.view(project)["tasks"] if t["key"] == kind)["rejected"]
    A.set_quality_review(project, kind, False)
    assert not next(t for t in A.view(project)["tasks"] if t["key"] == kind)["rejected"]
    assert A.inside(project.root, moved["backup"]).read_bytes() == content


def test_review_rejects_unfinished_unknown_and_non_boolean_flags(project):
    A.inside(project.root, "02_固定资产/asset.png").unlink()
    for key, value in [("asset", True), ("missing", True), ("board", "false"), ("board", 1)]:
        with pytest.raises(ValueError):
            A.set_quality_review(project, key, value)
    # Removing a previous review is allowed after a failed reroll/deleted output.
    assert A.set_quality_review(project, "asset", False)["rejected"] is False


def test_review_endpoint_is_local_and_refuses_running_tasks(project, monkeypatch):
    def forbidden(*args):
        raise AssertionError("review must not fetch capabilities or scan the project")
    monkeypatch.setattr(app, "caps_of", forbidden)
    monkeypatch.setattr(A, "view", forbidden)
    body = {"root": project.root, "key": "asset", "rejected": True}
    result = agent_api.post(app, "/api/agent/quality-review", body)
    assert result == {"ok": True, "key": "asset", "rejected": True}
    monkeypatch.setattr(agent_api.R, "busy", lambda *a: {"asset": object()})
    with pytest.raises(ValueError, match="正在生成"):
        agent_api.post(app, "/api/agent/quality-review", body)


def test_batch_backs_up_all_before_start_and_keeps_other_outputs(project, monkeypatch):
    originals = {t["key"]: A.inside(project.root, t["output"]).read_bytes()
                 for t in A.task_rows(project.tasks(), legacy=True)}
    A.set_quality_review(project, "asset", True)
    calls = []
    def start(*args, **kwargs):
        keys = args[5]
        calls.append(keys)
        for key in keys:
            assert not A.inside(project.root, f"02_固定资产/{key}.png").exists()
        return {"ok": True, "job_id": "batch"}
    monkeypatch.setattr(agent_api.R, "start", start)
    result = agent_api.post(app, "/api/agent/reroll",
                            {"root": project.root, "keys": ["asset", "board", "asset"]})
    assert calls == [["asset", "board"]]
    assert result["job_id"] == "batch"
    assert [r["key"] for r in result["items"]] == ["asset", "board"]
    for row in result["items"]:
        assert A.inside(project.root, row["backup"]).read_bytes() == originals[row["key"]]
    for key in originals.keys() - {"asset", "board"}:
        assert A.inside(project.root, f"02_固定资产/{key}.png").read_bytes() == originals[key]
    assert A.view(project)["tasks"][0]["rejected"]


@pytest.mark.parametrize("failure", ["blocked", "exception", "no_job"])
def test_batch_start_failure_restores_every_output_selection_and_review(project, monkeypatch, failure):
    keys = ["asset", "board"]
    A.select(project, {"asset": False, "board": True})
    A.set_quality_review(project, "board", True)
    originals = {key: A.inside(project.root, f"02_固定资产/{key}.png").read_bytes() for key in keys}
    def start(*args, **kwargs):
        if failure == "exception":
            raise RuntimeError("test start failed")
        return {"ok": failure == "no_job", "blocked": [{"reason": "test blocked"}]}
    monkeypatch.setattr(agent_api.R, "start", start)
    with pytest.raises((ValueError, RuntimeError)):
        agent_api.post(app, "/api/agent/reroll", {"root": project.root, "keys": keys})
    rows = {t["key"]: t for t in A.view(project)["tasks"]}
    assert rows["board"]["rejected"] and rows["board"]["selected"]
    assert not rows["asset"]["selected"]
    for key in keys:
        assert A.inside(project.root, rows[key]["output"]).read_bytes() == originals[key]


@pytest.mark.parametrize("failure", ["missing", "unfinished", "busy", "move_error"])
def test_batch_partial_preparation_never_removes_good_outputs(project, monkeypatch, failure):
    current = A.inside(project.root, "02_固定资产/asset.png")
    original = current.read_bytes()
    keys = ["asset", "board"]
    if failure == "missing":
        keys.append("missing")
    elif failure == "unfinished":
        A.inside(project.root, "02_固定资产/board.png").unlink()
    elif failure == "busy":
        monkeypatch.setattr(agent_api.R, "busy", lambda *a: {"board": object()})
    else:
        replace = assemble.os.replace
        def fail_second(source, dest):
            if Path(source).name == "board.png":
                raise OSError("test backup failure")
            return replace(source, dest)
        monkeypatch.setattr(assemble.os, "replace", fail_second)
    def forbidden(*args, **kwargs):
        raise AssertionError("invalid batch must not start")
    monkeypatch.setattr(agent_api.R, "start", forbidden)
    with pytest.raises((ValueError, OSError)):
        agent_api.post(app, "/api/agent/reroll", {"root": project.root, "keys": keys})
    assert current.read_bytes() == original


@pytest.mark.parametrize("keys", [[], None, "asset", [1], [{}]])
def test_batch_rejects_invalid_key_lists(project, keys):
    with pytest.raises(ValueError):
        agent_api.post(app, "/api/agent/reroll", {"root": project.root, "keys": keys})


def test_real_batch_runtime_regenerates_parent_before_child_and_keeps_reviews(pj, monkeypatch):
    from core import agent_runtime as R
    from core.executor import JobManager
    publish(pj, plan_for(pj, count=3)); A.scan(pj)
    for i in range(3):
        image(pj.p("02_固定资产", f"asset{i}.png"))
    untouched = Path(pj.p("02_固定资产", "asset2.png")).read_bytes()
    for key in ["asset0", "asset1"]:
        A.set_quality_review(pj, key, True)
    calls = []
    def make_worker(project, pc, kind, llm_factory=None):
        def worker(task, log, cancel):
            assert not A.inside(project.root, task["output"]).exists()
            if task["key"] == "asset1":
                assert calls == ["asset0"]
                assert R.valid_output(project.p("02_固定资产", "asset0.png"))
            calls.append(task["key"])
            image(str(A.inside(project.root, task["output"])))
            return {"output": task["output"]}
        return worker
    monkeypatch.setattr(R.produce, "make_image_worker", make_worker)
    monkeypatch.setattr(app, "load_config", lambda: {"projects_dir": str(Path(pj.root).parent), "providers": {}})
    monkeypatch.setattr(app, "caps_of", lambda cfg=None: CAPS)
    monkeypatch.setattr(app, "resolve_provider_cfg", resolve)
    jobs = JobManager()
    monkeypatch.setattr(app, "JOBS", jobs)
    result = agent_api.post(app, "/api/agent/reroll", {"root": pj.root, "keys": ["asset1", "asset0"]})
    job = jobs.get(result["job_id"]); wait_job(job)
    assert job.status == "done" and calls == ["asset0", "asset1"]
    rows = {t["key"]: t for t in A.view(pj)["tasks"]}
    assert all(rows[key]["done"] and rows[key]["rejected"] and not rows[key]["selected"]
               for key in ["asset0", "asset1"])
    assert Path(pj.p("02_固定资产", "asset2.png")).read_bytes() == untouched


def test_video_review_and_mixed_batch_backup(project, monkeypatch):
    from test_assemble import FF, clip
    if not FF:
        pytest.skip("需要 ffmpeg")
    tasks = project.tasks()
    tasks["video_tasks"] = [{"key": "video", "output": "05_分段视频/video.mp4", "prompt_ref": "03_提示词/p.txt"}]
    project.save_tasks(tasks)
    video = clip(project.p("05_分段视频", "video.mp4"))
    original = video.read_bytes()
    A.set_quality_review(project, "video", True)
    monkeypatch.setattr(agent_api.R, "start", lambda *a, **kw: {"ok": True, "job_id": "mixed"})
    result = agent_api.post(app, "/api/agent/reroll", {"root": project.root, "keys": ["asset", "video"]})
    backup = next(r for r in result["items"] if r["key"] == "video")["backup"]
    assert backup.startswith("05_分段视频/_抽卡备份/")
    assert not video.exists() and A.inside(project.root, backup).read_bytes() == original
    assert next(t for t in A.view(project)["tasks"] if t["key"] == "video")["rejected"]
