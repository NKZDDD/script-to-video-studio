"""MirForge 目录实测快照与 Studio 参数、发送协议的回归检查；不创建付费任务。"""
import copy
import json
from pathlib import Path

import pytest

from core import model_catalog as MC
from core.providers.base import VideoTask
from core.providers.lensforge import LensForgeProvider, VIDEO_MODELS
from test_lensforge import OFFERS, _provider


CURRENT_OFFERS = json.loads((Path(__file__).parent / "fixtures" /
                            "lensforge-catalog-20261112.json").read_text(encoding="utf-8"))


def test_new_domain_and_native_probe_keep_explicit_override():
    calls = []
    p = _provider(calls)
    assert p.session.base_url == "https://mirforgeai.com"
    assert p.monitor["path"] == "/api/v1/client/catalog/offerings"
    assert p.monitor["result_path"] == "items"
    assert "渠道5-seedance2.0" in p.list_models()
    assert [(m, path) for m, path, _ in calls] == [("GET", p.monitor["path"])]
    for url in ("https://lensforge.tsxzz.com", "https://custom.example"):
        assert LensForgeProvider(base_url=url).session.base_url == url


def test_current_key_catalog_drives_models_and_all_parameters(monkeypatch):
    calls = []
    p = _provider(calls, CURRENT_OFFERS)
    monkeypatch.setattr(MC.providers, "build", lambda *a: p)
    result = MC.fetch("lensforge", {"api_key": "test-key"})
    assert result["ok"] and result["strict"]
    assert [(m, path) for m, path, _ in calls] == [("GET", "/api/v1/client/catalog/offerings")]
    cap = MC.apply_catalog(p.capabilities(), result, "test")
    assert set(cap["video"]["models"]) == set(VIDEO_MODELS)
    assert cap["image"]["models"] == []
    for offer in CURRENT_OFFERS:
        options = cap["video"]["model_options"][offer["videoDisplayName"]]
        assert options["durations"] == offer["videoDurations"]
        assert options["resolutions"] == offer["videoResolutions"]
        assert options["max_refs"] == offer["maxReferenceImages"]
        assert options["max_audio_refs"] == offer["maxReferenceAudios"]
        assert options["max_video_refs"] == 0
        assert options["max_prompt_chars"] == offer["promptMaxLength"]
        if "2.5" in offer["videoDisplayName"]:
            assert 12 not in options["durations"]


def test_bound_model_refreshes_limits_without_adding_unassigned_models(monkeypatch):
    offers = copy.deepcopy(CURRENT_OFFERS)
    offers[0].update(videoDurations=[15, 60], maxReferenceImages=20, maxReferenceAudios=0)
    p = _provider([], offers)
    model = offers[0]["videoDisplayName"]
    monkeypatch.setattr(MC.providers, "build", lambda *a: p)
    result = MC.fetch_bound("lensforge", {"api_key": "test-key"}, [model])
    cap = MC.apply_catalog(p.capabilities(), result, "test")
    assert cap["video"]["models"] == [model]
    options = cap["video"]["model_options"][model]
    assert options["durations"] == [15, 60]
    assert options["max_refs"] == 20
    assert options["max_audio_refs"] == 0


def test_multiple_keys_refresh_separate_catalogs_and_preserve_union(monkeypatch):
    p = LensForgeProvider()
    seen = []

    def request(method, path, **kw):
        seen.append(p.session.api_key)
        return {"items": CURRENT_OFFERS[:1] if p.session.api_key == "first" else CURRENT_OFFERS[2:3]}

    p.session.request = request
    monkeypatch.setattr(MC.providers, "build", lambda *a: p)
    result = MC.fetch("lensforge", {"api_key": "first", "video_api_key": "second"})
    assert result["ok"]
    assert seen == ["first", "second"]
    assert set(result["models"]) == {CURRENT_OFFERS[i]["videoDisplayName"] for i in (0, 2)}


@pytest.mark.parametrize("offer", CURRENT_OFFERS[2:])
def test_new_channels_send_original_seconds_and_all_materials(offer):
    calls = []
    p = _provider(calls, CURRENT_OFFERS)
    p.generate_video(VideoTask(prompt="test", model=offer["videoDisplayName"],
        duration=12, ratio="9:16", resolution=offer["videoResolutions"][0],
        refs=[f"https://cdn.example/{i}.png" for i in range(30)],
        extra={"audio_refs": ["https://cdn.example/ref.mp3"], "audio_durations": [3.5]}), "out.mp4")
    body = next(k["json_body"] for _, path, k in calls if path == "/api/v1/client/tasks")
    assert body["offeringId"] == offer["id"]
    assert body["duration"] == 12  # 档位只是提示，自定义秒数不夹取。
    assert len(body["materials"]) == 31
    assert body["materials"][-1]["durationSeconds"] == 3.5


@pytest.mark.parametrize("field,kwargs", [
    ("maxReferenceImages", {"refs": ["https://cdn.example/a.png"]}),
    ("maxReferenceVideos", {"extra": {"video_refs": ["https://cdn.example/v.mp4"]}}),
    ("maxReferenceAudios", {"extra": {"audio_refs": ["https://cdn.example/a.mp3"]}}),
])
def test_live_zero_is_advisory_for_array_fields(field, kwargs):
    offer = dict(OFFERS[2], **{field: 0})
    calls = []
    p = _provider(calls, [offer])
    extra = dict(kwargs.get("extra", {}), video_durations=[3], audio_durations=[3])
    p.generate_video(VideoTask("test", model=offer["videoDisplayName"], refs=kwargs.get("refs", []), extra=extra), "out.mp4")
    payload = next(kw["json_body"] for method, path, kw in calls if path.endswith("/tasks"))
    assert len(payload["materials"]) == 1
