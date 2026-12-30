# -*- coding: utf-8 -*-
import unittest

from core.providers import REGISTRY, resolve_id
from core.providers.ake import AkeProvider, _duration, _audio_limit
from core.providers.base import VideoTask


class AkeTests(unittest.TestCase):
    def test_registered_and_aliased(self):
        self.assertIn("ake", REGISTRY)
        for alias in ("snumom", "阿珂", "ako"):
            self.assertEqual(resolve_id(alias), "ake")

    def test_capabilities_match_unified_document(self):
        cap = AkeProvider().capabilities()["video"]
        self.assertIn("wan3.0-video", cap["models"])
        self.assertIn("grok-imagine-video-1.5", cap["models"])
        self.assertTrue(cap["refs_unlimited"])
        self.assertTrue(cap["reference_video_urls_supported"])
        self.assertEqual(AkeProvider.ref_mode, "url")

    def test_omni_refresh_and_binding_only_show_authorized_video_models(self):
        from unittest.mock import patch
        from core import model_catalog
        model = "gemini-omni-1.2-flash"
        future = "gemini-omni-future"
        with patch("core.providers.ake.requests.Session") as session:
            get = session.return_value.__enter__.return_value.get
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"data": [
                {"id": model, "supported_endpoint_types": ["openai-video"]},
                {"id": future, "supported_endpoint_types": ["openai-video"], "account": "ignored"},
                {"id": "gemini-flash", "supported_endpoint_types": ["openai"]},
                {"id": "gemini-art", "supported_endpoint_types": ["openai", "image-generation"]},
                {"id": "gemini-mixed", "supported_endpoint_types": ["openai-video", "image-generation"]},
                {"id": "gemini-photo", "type": "image", "supported_endpoint_types": ["openai-video"]},
            ]}
            live = model_catalog.fetch_direct("ake", {"api_key": "test"})
            self.assertTrue(live["ok"])
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.args[0], "https://snumom.com/v1/models")
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertNotIn("account", str(live["rows"]))
        cap = AkeProvider().capabilities()
        refreshed = model_catalog.apply_catalog(cap, dict(live, strict=True), "test")
        self.assertEqual(set(refreshed["video"]["models"]), {model, future})
        self.assertEqual(set(refreshed["image"]["models"]), {"gemini-art", "gemini-photo"})
        for bound in ([model], ["wan3.0-video"]):
            result = model_catalog.fetch_bound("ake", {}, bound)
            self.assertEqual(model_catalog.apply_catalog(cap, result, "test")["video"]["models"], bound)

    def test_omni_video_settings_and_creation(self):
        from unittest.mock import Mock
        from core import model_catalog
        p = AkeProvider()
        model = "gemini-omni-1.2-flash"
        options = model_catalog.effective_video_options(p.capabilities()["video"], model)
        self.assertEqual(options["durations"], list(range(3, 16)))
        self.assertEqual(options["ratios"], ["16:9", "9:16"])
        self.assertEqual(list(filter(None, options["resolutions"])), ["720P"])
        self.assertEqual(options["max_video_refs"], 0)
        self.assertEqual(options["max_audio_refs"], 0)
        self.assertTrue(options["refs_unlimited"])
        p.session.request = Mock(return_value={"id": "job", "url": "https://cdn.test/result.mp4"})
        p.session.save_item = Mock()
        refs = [f"https://cdn.test/ref{i}.png" for i in range(5)]
        p.generate_video(VideoTask("test", refs=refs, model=model, duration=8, resolution="720P",
                                   ratio="9:16"), "out.mp4", log=lambda _: None)
        self.assertEqual(p.session.request.call_args.args, ("POST", "/v1/videos"))
        self.assertEqual(p.session.request.call_args.kwargs["json_body"],
                         dict(model=model, prompt="test", seconds="8", resolution="720p",
                              ratio="9:16", image_urls=refs))

    def test_happywan_reference_limits_match_the_submitted_urls(self):
        from unittest.mock import Mock
        p = AkeProvider()
        p.session.request = Mock(return_value={"metadata": {"url": "https://cdn.example/out.mp4"}})
        p.session.save_item = Mock()
        refs = [f"https://cdn.example/{i}.png" for i in range(51)]
        videos = [f"https://cdn.example/{i}.mp4" for i in range(11)]
        audios = [f"https://cdn.example/{i}.mp3" for i in range(10)]
        for count in (6, 51):
            p.generate_video(VideoTask(prompt="test", model="happywan-1", duration=15, refs=refs[:count],
                                       extra={"video_refs": videos, "audio_refs": audios}), "out.mp4")
            body = p.session.request.call_args.kwargs["json_body"]
            self.assertEqual(body["image_urls"], refs[:count])
            self.assertEqual(body["video_urls"], videos)
            self.assertEqual(body["audio_urls"], audios)

    def test_model_limits(self):
        self.assertEqual(_duration("wan3.0-video", 40), 40)
        self.assertEqual(_duration("grok-imagine-video-1.5", 2), 2)
        self.assertEqual(_duration("wan-3.0", 60), 60)
        self.assertEqual(_audio_limit("wan3.0-video"), 5)
        self.assertEqual(_audio_limit("wan3.0-image"), 5)
        self.assertEqual(_audio_limit("grok-imagine-video-1.5"), 0)

    def test_wan_video_sends_original_prompt_with_extension_disabled(self):
        from unittest.mock import Mock
        p = AkeProvider(api_key="test-key")
        p.session.request = Mock(return_value={"metadata": {"url": "https://cdn.example/out.mp4"}})
        p.session.save_item = Mock()
        for model in ("wan3.0-video", "wan-3.0-video"):
            for extra in ({}, {"prompt_extend": True}):
                with self.subTest(model=model, extra=extra):
                    p.generate_video(VideoTask(prompt="保留镜头原文", model=model, extra=extra), "out.mp4")
                    body = p.session.request.call_args.kwargs["json_body"]
                    self.assertIs(body["prompt_extend"], False)
                    self.assertEqual(body["prompt"], "保留镜头原文")
                    self.assertEqual(body["model"], model)

    def test_hyphenated_wan_catalog_and_request_keep_ten_images(self):
        from core.model_catalog import apply_catalog
        # /v1/models 只返回 ID，新旧拼写必须一致，不能落入未知模型的 4 图分支。
        for model in ("wan-3.0-video", "wan-3.0-video-prime", "wan3.0-video-nsfw"):
            with self.subTest(model=model):
                p = AkeProvider(api_key="test-key")
                captured = {}
                def fake(method, path, **kwargs):
                    self.assertEqual((method, path), ("POST", "/v1/videos"))
                    captured.update(kwargs["json_body"])
                    return {"id": "job-1", "metadata": {"url": "https://cdn.example/out.mp4"}}
                p.session.request = fake
                p.session.save_item = lambda *_: None
                refs = [f"https://cdn.example/{i}.png" for i in range(10)]
                videos = [f"https://cdn.example/{i}.mp4" for i in range(5)]
                audios = [f"https://cdn.example/{i}.mp3" for i in range(5)]
                p.generate_video(VideoTask(prompt="test", model=model, refs=refs,
                    duration=60, extra={"video_refs": videos, "audio_refs": audios,
                                        "prompt_extend": False}), "out.mp4", log=lambda *_: None)
                self.assertEqual(captured["model"], model)
                self.assertEqual(captured["seconds"], "60")
                self.assertEqual([r["url"] for r in captured["reference_images"]], refs)
                self.assertEqual([r["url"] for r in captured["reference_videos"]], videos)
                self.assertEqual([r["url"] for r in captured["reference_audios"]], audios)
                self.assertIs(captured["prompt_extend"], False)
                cap = apply_catalog(p.capabilities(), {"rows": [{"id": model}]}, "test")["video"]
                effective = dict(cap, **cap.get("model_options", {}).get(model, {}))
                self.assertIn(model, cap["models"])
                self.assertTrue(effective["refs_unlimited"])

    def test_ref_counts_delegated_for_new_and_existing_models_after_catalog_refresh(self):
        from unittest.mock import Mock
        from core import video_inputs
        from core.model_catalog import apply_catalog
        for model in ("future-version", "wan-3.0-video", "grok-imagine-video-1.5", "wan3.0-image"):
            with self.subTest(model=model):
                p = AkeProvider()
                catalog = {"rows": [{"id": model, "type": "video", "max_images": 4,
                                     "capability_schema": {"max_reference_videos": 0}}]}
                cap = apply_catalog(p.capabilities(), catalog, "test")["video"]
                effective = dict(cap, **cap.get("model_options", {}).get(model, {}))
                self.assertIn(model, cap["models"])
                self.assertTrue(effective["refs_unlimited"])
                self.assertIsNone(effective.get("max_refs"))
                videos = [f"https://cdn.example/{i}.mp4" for i in range(12)]
                video_inputs.validate({"video_refs": videos}, effective)
                refs = [f"https://cdn.example/{i}.png" for i in range(51)]
                p.session.request = Mock(return_value={"metadata": {"url": "https://cdn.example/out.mp4"}})
                p.session.save_item = Mock()
                p.generate_video(VideoTask(prompt="test", model=model, refs=refs,
                                           extra={"video_refs": videos}), "out.mp4")
                body = p.session.request.call_args.kwargs["json_body"]
                if model == "future-version":
                    self.assertEqual(body["image_urls"], refs)
                    self.assertEqual(body["video_urls"], videos)
                else:
                    self.assertEqual([r["url"] for r in body["reference_images"]], refs)
                    self.assertEqual([r["url"] for r in body["reference_videos"]], videos)
                self.assertEqual(body["model"], model)

    def test_h3_sends_all_references_without_local_count_limit(self):
        from core.model_catalog import apply_catalog
        for model in ("minimax_h3", "minimax_h3-fast", "H3", "h3-pro"):
            with self.subTest(model=model):
                p = AkeProvider(api_key="test-key")
                captured = {}
                def fake(method, path, **kwargs):
                    captured.update(kwargs["json_body"])
                    return {"id": "job-1", "metadata": {"url": "https://cdn.example/out.mp4"}}
                p.session.request = fake
                p.session.save_item = lambda *_: None
                refs = [f"https://cdn.example/{i}.png" for i in range(16)]
                p.generate_video(VideoTask(prompt="test", model=model, refs=refs), "out.mp4")
                self.assertEqual([r["url"] for r in captured["reference_images"]], refs)
                cap = apply_catalog(p.capabilities(), {"rows": [{"id": model, "max_images": 4}]}, "test")
                effective = dict(cap["video"], **cap["video"].get("model_options", {}).get(model, {}))
                self.assertTrue(effective["refs_unlimited"])
                self.assertIsNone(effective.get("max_refs"))

    def test_new_video_catalog_ids_route_with_full_reference_lists(self):
        from core.model_catalog import model_kind
        from core.providers.ake import VIDEO_FORMATS
        from unittest.mock import Mock
        p = AkeProvider()
        p.session.request = Mock(return_value={"id": "test", "metadata": {"url": "https://cdn.test/render.mp4"}})
        p.session.save_item = Mock()
        refs = [f"https://cdn.test/ref-{i}.png" for i in range(9)]
        videos = ["https://cdn.test/ref.mp4"]
        for model in VIDEO_FORMATS:
            with self.subTest(model=model):
                self.assertEqual(model_kind({"id": model}, p.capabilities()), ["video"])
                p.generate_video(VideoTask("test", refs, model=model, resolution="720P",
                                           extra={"video_refs": videos}), "out.mp4", log=lambda _: None)
                args, kw = p.session.request.call_args
                self.assertEqual(args, ("POST", "/v1/videos"))
                body = kw["json_body"]
                self.assertEqual(body["model"], model)
                if model == "wan3.0-video-nsfw":
                    self.assertEqual([r["url"] for r in body["reference_images"]], refs)
                else:
                    self.assertEqual(body["image_urls"], refs)
                    self.assertEqual(body["video_urls"], videos)
                    self.assertEqual(body["resolution"], "720p")
                    self.assertEqual(body.get("ratio") or body.get("aspect_ratio"), "9:16")

    def test_new_model_without_audio_rules_passes_audio_and_known_zero_forwards_audio(self):
        from core.model_catalog import apply_catalog
        from core import audio_refs
        from core.apiutil import ApiError
        from unittest.mock import Mock
        model = "future-video-model"
        p = AkeProvider()
        cap = apply_catalog(p.capabilities(), {"models": [model]}, "key")["video"]
        task = {"reference_audios": [{"file_ref": "https://cdn.test/input.mp3"}]}
        audio_refs.validate(None, task, cap, {})
        p.session.request = Mock(return_value={"id": "v", "url": "https://cdn.test/out.mp4"})
        p.session.save_item = Mock()
        urls = ["https://cdn.test/input.mp3"]
        p.generate_video(VideoTask("test", model=model, extra={"audio_refs": urls}), "out.mp4")
        self.assertEqual(p.session.request.call_args.kwargs["json_body"]["audio_urls"], urls)
        p.generate_video(VideoTask("test", model="kling-4.0-flash", extra={"audio_refs": urls}), "out.mp4")
        self.assertEqual(p.session.request.call_args.kwargs["json_body"]["audio_urls"], urls)

    def test_native_video_waits_for_output_when_creation_echoes_reference(self):
        from unittest.mock import Mock
        p = AkeProvider()
        ref = "https://cdn.test/input.mp4"
        p.session.request = Mock(side_effect=[{"id": "v1", "status": "queued", "video_urls": [ref]},
            {"status": "completed", "metadata": {"url": "https://cdn.test/result.mp4"}}])
        p.session.save_item = Mock()
        p.generate_video(VideoTask("test", model="happywan-prime", extra={"video_refs": [ref]}), "out.mp4")
        self.assertEqual(p.session.request.call_args.args, ("GET", "/v1/videos/v1"))
        p.session.save_item.assert_called_once_with("https://cdn.test/result.mp4", "out.mp4")

    def test_request_uses_object_reference_arrays(self):
        p = AkeProvider(api_key="k")
        captured = {}

        def fake(method, path, **kwargs):
            captured.update(kwargs["json_body"])
            return {"id": "job-1", "metadata": {"url": "https://cdn.example/out.mp4"}}

        p.session.request = fake
        p.session.save_item = lambda *_: None
        p.generate_video(VideoTask(
            prompt="图1的人物参考视频1", refs=["https://cdn.example/char.jpg"],
            duration=15, ratio="9:16", resolution="720P", model="wan3.0-video",
            extra={"video_refs": ["https://cdn.example/motion.mp4"],
                   "audio_refs": ["https://cdn.example/voice.mp3"],
                   "video_durations": [5], "image_roles": ["reference_image"]}),
            "out.mp4")
        self.assertEqual(captured["seconds"], "15")
        self.assertEqual(captured["size"], "720P")
        self.assertEqual(captured["aspect_ratio"], "9:16")
        self.assertEqual(captured["reference_images"], [{
            "url": "https://cdn.example/char.jpg", "role": "reference_image"}])
        self.assertEqual(captured["reference_videos"], [{
            "url": "https://cdn.example/motion.mp4", "duration": 5}])
        self.assertEqual(captured["reference_audios"], [{
            "url": "https://cdn.example/voice.mp3"}])

    def test_missing_public_reference_fails_instead_of_dropping(self):
        p = AkeProvider(api_key="k")
        with self.assertRaisesRegex(Exception, "只收公网 URL"):
            p.generate_video(VideoTask(prompt="x", refs=["data:image/png;base64,abc"],
                                       model="wan3.0-video"), "out.mp4")


if __name__ == "__main__":
    unittest.main()
