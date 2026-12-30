"""Newly catalogued IDs use the adapter's actual media transport."""
import pytest

from core import audio_refs, model_catalog, video_inputs
from core.providers import REGISTRY
from core.providers.base import VideoTask


MODEL = "future-video-model"
IMAGES = [f"https://example.test/{i}.png" for i in range(41)]
VIDEOS = [f"https://example.test/{i}.mp4" for i in range(13)]
AUDIOS = [f"https://example.test/{i}.mp3" for i in range(11)]


@pytest.mark.parametrize("pid", [pid for pid, cls in REGISTRY.items() if "video" in cls.supports and pid not in ("xmd", "hvtald")])
def test_refreshed_id_with_no_spec_matches_direct_production(pid):
    cap = REGISTRY[pid]().capabilities()
    block = cap["video"]
    media = block["reference_media_types"]
    current = model_catalog.apply_catalog(cap, {"models": [MODEL]}, "account")["video"]
    for source in (current, block):
        options = model_catalog.effective_video_options(source, MODEL)
        assert options.get("refs_unlimited")
        if "video" in media:
            video_inputs.validate({"video_refs": VIDEOS}, options)
        else:
            with pytest.raises(ValueError):
                video_inputs.validate({"video_refs": VIDEOS}, options)
        if "audio" in media:
            audio_refs.validate(None, {"audio_refs": AUDIOS}, options, {})
        else:
            with pytest.raises(ValueError):
                audio_refs.validate(None, {"audio_refs": AUDIOS}, options, {})


@pytest.mark.parametrize("pid", ["gate", "cangyuan_video", "paisio", "aicopy"])
def test_multimodal_create_body_retains_every_reference(pid):
    provider = REGISTRY[pid]()
    task = VideoTask("prompt", refs=IMAGES, model=MODEL,
                     extra={"video_refs": VIDEOS, "audio_refs": AUDIOS})
    if pid == "gate":
        body = provider.build_video_body(task, MODEL)
        actual = [[r["value"] for r in body["inputs"] if r["name"] == key]
                  for key in ("image_url", "video_url", "audio_url")]
    elif pid == "paisio":
        body = provider._video_body(task, MODEL)
        actual = [[body["image_url"], *body["extra_images"]], body["extra_videos"], body["extra_audios"]]
    elif pid == "aicopy":
        _, body, _ = provider.build_video_body(task)
        actual = [[row["url"] for row in body["extra"][field]]
                  for field in ("reference_images", "reference_videos", "reference_audios")]
    else:
        body = provider.build_video_body(task)
        actual = [body[field] for field in ("reference_image_urls", "reference_videos", "reference_audios")]
    assert body["model"] == MODEL
    assert actual == [IMAGES, VIDEOS, AUDIOS]


@pytest.mark.parametrize(("pid", "catalog_row", "fields"), [
    ("yueqi", {"supported_endpoint_types": ["openai-video"]}, ("images", "video_urls", "audio_urls")),
    ("zhongheng", {"type": "video"}, ("images", "reference_videos", "reference_audios")),
])
def test_authorized_video_without_limits_reaches_creation(pid, catalog_row, fields, monkeypatch):
    provider = REGISTRY[pid]()
    created = {}
    class Submitted(Exception):
        pass

    def request(method, path, **kwargs):
        if method == "GET":
            assert path.startswith("/v1/models")
            return {"data": [{"id": MODEL, **catalog_row}]}
        assert method == "POST" and path == "/v1/videos"
        created.update(kwargs["json_body"])
        raise Submitted()

    monkeypatch.setattr(provider.session, "request", request)
    if pid == "zhongheng":
        monkeypatch.setattr(provider, "_upload", lambda ref: ref)
    task = VideoTask("prompt", refs=IMAGES, model=MODEL, ratio="16:9", duration=5,
                     extra={"video_refs": VIDEOS, "audio_refs": AUDIOS})
    with pytest.raises(Submitted):
        provider.generate_video(task, "unused.mp4", log=lambda *_: None)
    assert created["model"] == MODEL
    assert [created[field] for field in fields] == [IMAGES, VIDEOS, AUDIOS]


@pytest.mark.parametrize("pid", [pid for pid, cls in REGISTRY.items() if "video" in cls.supports])
def test_all_existing_models_use_transport_fields_even_after_catalog_refresh(pid):
    cap = REGISTRY[pid]().capabilities()
    block = cap["video"]
    models = block["models"] or ["37"]
    rows = [{"id": model, "type": "video", "capability_schema": {
        "max_reference_images": 4, "max_reference_videos": 0,
        "max_reference_audios": 0, "max_reference_assets": 4}} for model in models]
    refreshed = model_catalog.apply_catalog(cap, {"rows": rows}, "account")
    from copy import deepcopy
    original = deepcopy(refreshed)
    presented = model_catalog.apply_video_reference_policy(refreshed)["video"]
    assert refreshed == original
    for model in models:
        options = model_catalog.effective_video_options(block, model)
        preview = {**presented, **presented.get("model_options", {}).get(model, {})}
        media = block.get("model_options", {}).get(model, {}).get("reference_media_types", block["reference_media_types"])
        slots = options.get("reference_frame_slots")
        for effective in (options, preview):
            assert effective["max_refs"] == (slots if "image" in media else 0)
            assert effective["refs_unlimited"] == ("image" in media and slots is None)
            assert effective["max_video_refs"] == (None if "video" in media else 0)
            assert effective["max_audio_refs"] == (None if "audio" in media else 0)
            assert effective["max_asset_refs"] is None
