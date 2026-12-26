"""Тести модернізації friday_furniture_humor. Мережі немає, нічого не публікується."""
import json
import os
import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(tempfile.mkdtemp(prefix="friday-humor-tests-"))

# Мінімальні стабі зовнішніх SDK.
google = pytypes.ModuleType("google")
genai = pytypes.ModuleType("google.genai")
genai_types = pytypes.ModuleType("google.genai.types")


class _Cfg:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


genai_types.GenerateContentConfig = _Cfg
genai_types.AutomaticFunctionCallingConfig = _Cfg
genai_types.HttpOptions = _Cfg
genai_types.HttpRetryOptions = _Cfg
genai_types.Part = pytypes.SimpleNamespace(
    from_bytes=lambda data, mime_type: ("part", mime_type, len(data)))
genai.Client = MagicMock()
genai.types = genai_types
google.genai = genai
sys.modules.update({
    "google": google,
    "google.genai": genai,
    "google.genai.types": genai_types,
    "google.oauth2": pytypes.ModuleType("google.oauth2"),
    "google.oauth2.service_account": pytypes.ModuleType("google.oauth2.service_account"),
    "googleapiclient": pytypes.ModuleType("googleapiclient"),
    "googleapiclient.discovery": pytypes.ModuleType("googleapiclient.discovery"),
    "googleapiclient.http": pytypes.ModuleType("googleapiclient.http"),
    "pillow_heif": pytypes.ModuleType("pillow_heif"),
})
sys.modules["google.oauth2.service_account"].Credentials = MagicMock()
sys.modules["googleapiclient.discovery"].build = MagicMock()
sys.modules["googleapiclient.http"].MediaIoBaseDownload = MagicMock()
sys.modules["pillow_heif"].register_heif_opener = lambda: None

import config  # noqa: E402
import gemini_models  # noqa: E402
import hosting  # noqa: E402
import media_cache  # noqa: E402
import media_processor  # noqa: E402
import meta_publisher  # noqa: E402


def _model(name, actions=("generateContent",)):
    return pytypes.SimpleNamespace(name=f"models/{name}",
                                   supported_actions=list(actions))


class GeminiDiscoveryTest(unittest.TestCase):
    def test_lightest_first_and_exclusions(self):
        client = MagicMock()
        client.models.list.return_value = [
            _model("gemini-3.8-flash"),
            _model("gemini-3.1-flash-lite"),
            _model("gemini-2.5-flash-lite"),
            _model("gemini-3.6-flash"),
            _model("gemini-embedding-001"),
            _model("gemini-3.1-flash-image"),
            _model("gemini-3.1-flash-lite-preview"),
            _model("gemma-3-27b"),
            _model("gemini-3.5-flash", actions=("countTokens",)),
        ]
        models = gemini_models.discover_gemini_models(client)
        self.assertEqual(models, [
            "gemini-2.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.6-flash",
            "gemini-3.8-flash",
        ])

    def test_fallback_when_discovery_fails(self):
        client = MagicMock()
        client.models.list.side_effect = RuntimeError("boom")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": tmp}):
                models = gemini_models._gemini_models_to_try(client)
        self.assertEqual(models, config.GEMINI_FALLBACK_MODELS)


class GeminiHealthTest(unittest.TestCase):
    def test_cooldown_record_skip_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": tmp}):
                gemini_models._record_gemini_model_error("gemini-2.5-flash-lite", 404)
                available, cooling = gemini_models._filter_gemini_cooldown(
                    ["gemini-2.5-flash-lite", "gemini-3.1-flash-lite"])
                self.assertEqual(available, ["gemini-3.1-flash-lite"])
                self.assertEqual([m for m, _ in cooling], ["gemini-2.5-flash-lite"])
                gemini_models._clear_gemini_model_health("gemini-2.5-flash-lite")
                available, cooling = gemini_models._filter_gemini_cooldown(
                    ["gemini-2.5-flash-lite"])
                self.assertEqual(available, ["gemini-2.5-flash-lite"])
                self.assertEqual(cooling, [])

    def test_corrupt_health_file_does_not_break(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": tmp}):
                Path(tmp, config.GEMINI_MODEL_HEALTH_FILENAME).write_text("{broken")
                self.assertEqual(gemini_models._load_gemini_health(), {})

    def test_all_in_cooldown_tries_lightest_anyway(self):
        client = MagicMock()
        client.models.list.return_value = [_model("gemini-3.1-flash-lite")]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": tmp}):
                gemini_models._record_gemini_model_error("gemini-3.1-flash-lite", 429)
                models = gemini_models._gemini_models_to_try(client)
        self.assertEqual(models, ["gemini-3.1-flash-lite"])


class GeminiCascadeTest(unittest.TestCase):
    def _run(self, side_effects):
        client = MagicMock()
        client.models.list.return_value = [
            _model("gemini-3.1-flash-lite"), _model("gemini-3.6-flash")]
        client.models.generate_content.side_effect = side_effects
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": tmp,
                                         "GEMINI_API_KEY": "test"}):
                with patch.object(gemini_models.genai, "Client", return_value=client):
                    return gemini_models.generate_caption_text(
                        "prompt", b"img", lambda t: len(t) > 5)

    def test_404_moves_to_next_model(self):
        ok = pytypes.SimpleNamespace(text="готовий підпис")
        text = self._run([RuntimeError("404 NOT_FOUND no longer available"), ok])
        self.assertEqual(text, "готовий підпис")
        self.assertEqual(gemini_models.LAST_CAPTION_MODEL, "gemini-3.6-flash")

    def test_401_stops_cascade(self):
        text = self._run([RuntimeError("401 UNAUTHENTICATED bad key")])
        self.assertIsNone(text)
        self.assertEqual(gemini_models.LAST_CAPTION_PROVIDER, "fallback-auth")


class HostingTest(unittest.TestCase):
    def test_github_staging_url_by_commit_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "media.mp4")
            Path(path).write_bytes(b"x" * 100)
            calls = []

            def fake_api(method, repo, api_path, headers, **kwargs):
                calls.append((method, api_path))
                if api_path == "git/blobs":
                    return {"sha": "blob1"}
                if api_path.startswith("git/ref/"):
                    return {"object": {"sha": "base1"}}
                if api_path.startswith("git/commits/base"):
                    return {"tree": {"sha": "tree0"}}
                if api_path == "git/trees":
                    return {"sha": "tree1"}
                if api_path == "git/commits":
                    return {"sha": "commitsha123"}
                return {}

            env = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "moti515/global-cms",
                   "GITHUB_RUN_ID": "42"}
            with patch.dict(os.environ, env):
                with patch.object(hosting, "_github_api", side_effect=fake_api):
                    items = hosting.upload_github_staging_batch([path])
            self.assertIn("/commitsha123/.staging_social/", items[0]["url"])
            self.assertEqual(items[0]["provider"], "github")

    def test_cascade_falls_back_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "media.jpg")
            Path(path).write_bytes(b"x" * 10)
            litter = {"url": "https://litter.example/media.jpg",
                      "provider": "litterbox", "cleanup_ref": None}
            with patch.object(hosting, "upload_github_staging_batch",
                              side_effect=RuntimeError("no token")):
                with patch.object(hosting, "_upload_cloudinary", return_value=None):
                    with patch.object(hosting, "_upload_litterbox", return_value=litter):
                        with patch.object(hosting, "verify_public_url", return_value=True):
                            items = hosting.upload_media_for_instagram([path])
            self.assertEqual(items[0]["provider"], "litterbox")

    def test_cascade_all_fail_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "media.jpg")
            Path(path).write_bytes(b"x" * 10)
            with patch.object(hosting, "upload_github_staging_batch",
                              side_effect=RuntimeError("no token")):
                with patch.object(hosting, "_upload_cloudinary", return_value=None):
                    with patch.object(hosting, "_upload_litterbox",
                                      side_effect=RuntimeError("down")):
                        with patch.object(hosting, "_upload_imagekit", return_value=None):
                            with patch.object(hosting, "_upload_imgbb", return_value=None):
                                with self.assertRaises(RuntimeError):
                                    hosting.upload_media_for_instagram([path])


class MediaCacheTest(unittest.TestCase):
    def _fingerprint(self, mode="story"):
        return media_cache.source_fingerprint("file1", {
            "md5Checksum": "a" * 32, "size": "123",
            "modifiedTime": "2026-12-26T00:00:00Z"}, mode)

    def test_parts_roundtrip_and_mode_separation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = os.path.join(tmp, "cache")
            parts = []
            for i in range(2):
                p = os.path.join(tmp, f"part{i}.mp4")
                Path(p).write_bytes(b"v" * (10 + i))
                parts.append(p)
            frame = os.path.join(tmp, "frame.jpg")
            Path(frame).write_bytes(b"f" * 5)
            with patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": cache_dir}):
                stored = media_cache.store(self._fingerprint(), parts, frame, True)
                self.assertEqual(len(stored["media_paths"]), 2)
                self.assertTrue(stored["frame_path"].endswith("frame.jpg"))
                hit = media_cache.lookup(self._fingerprint(), True)
                self.assertEqual(hit["media_paths"], stored["media_paths"])
                # Інший режим — інший fingerprint, hit немає.
                self.assertIsNone(media_cache.lookup(self._fingerprint("post"), True))
                # Gemini health поруч prune не чіпає.
                health = Path(cache_dir, config.GEMINI_MODEL_HEALTH_FILENAME)
                health.write_text("{}")
                media_cache.prune()
                self.assertTrue(health.exists())

    def test_incomplete_metadata_bypasses(self):
        self.assertIsNone(media_cache.source_fingerprint("f", {"size": "1"}, "post"))
        self.assertIsNone(media_cache.source_fingerprint("f", None, "post"))


class MetaPublisherTest(unittest.TestCase):
    def setUp(self):
        config.IG_USER_ID = "ig1"
        config.FB_PAGE_ID = "fb1"
        config.META_ACCESS_TOKEN = "token"

    def test_instagram_error_recreates_container(self):
        statuses = iter(["ERROR", "FINISHED"])
        with patch.object(meta_publisher, "_create_ig_container",
                          side_effect=["c1", "c2"]) as create:
            with patch.object(meta_publisher, "wait_for_instagram_media",
                              side_effect=lambda *a, **k: next(statuses)):
                with patch.object(meta_publisher.requests, "post") as post:
                    post.return_value.json.return_value = {"id": "ig_post_1"}
                    with patch.object(meta_publisher.time, "sleep"):
                        ig_id, error = meta_publisher.publish_instagram(
                            "https://example/media.mp4", "video")
        self.assertEqual(ig_id, "ig_post_1")
        self.assertIsNone(error)
        self.assertEqual(create.call_count, 2)

    def test_facebook_photo_direct_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "media.jpg")
            Path(path).write_bytes(b"x" * 10)
            with patch.object(meta_publisher.requests, "post") as post:
                post.return_value.json.return_value = {"post_id": "fb_post_1"}
                fb_id, error = meta_publisher.publish_facebook(path, "image", "cap")
            self.assertEqual(fb_id, "fb_post_1")
            self.assertIsNone(error)
            kwargs = post.call_args.kwargs
            self.assertIn("source", kwargs["files"])
            self.assertIn("/v26.0/fb1/photos", post.call_args.args[0])

    def test_story_skips_facebook(self):
        with patch.object(meta_publisher, "publish_instagram",
                          return_value=("ig1", None)):
            result = meta_publisher.publish_to_meta_platforms(
                "https://example/media.mp4", "video", is_story=True)
        self.assertEqual(result["ig_id"], "ig1")
        self.assertEqual(result["errors"], [])


class MediaProcessorTest(unittest.TestCase):
    def test_png_post_becomes_jpeg(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(media_processor, "TEMP_MEDIA_DIR", tmp):
                src = os.path.join(tmp, "meme.png")
                Image.new("RGBA", (2000, 500), (255, 0, 0, 128)).save(src)
                files, mime = media_processor.convert_and_format_media(
                    src, "meme.png", "post")
            self.assertEqual(mime, "image/jpeg")
            self.assertTrue(files[0].endswith(".jpg"))
            with Image.open(files[0]) as img:
                self.assertEqual(img.format, "JPEG")
                self.assertLessEqual(max(img.size), 1440)
                ratio = img.width / img.height
                self.assertTrue(0.8 <= ratio <= 1.91)


if __name__ == "__main__":
    unittest.main()
