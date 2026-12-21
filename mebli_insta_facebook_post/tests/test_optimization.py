import os
import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(tempfile.mkdtemp(prefix="mebli-post-tests-"))

# Мінімальні стабі зовнішніх SDK: тести не ходять у мережу і не публікують.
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

from PIL import Image  # noqa: E402

import config_meta_post as config  # noqa: E402
import media_processor_meta_post as media  # noqa: E402
import publish_meta_post as publisher  # noqa: E402
import service_manager_meta_post as service  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = text
        self.headers = headers or {}
        self.content = b"{}"

    def json(self):
        return self._json

    def close(self):
        pass


class GeminiError(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


def fake_gemini_client(models, side_effect):
    client = MagicMock()
    client.models.list.return_value = [
        pytypes.SimpleNamespace(name=f"models/{m}", supported_actions=["generateContent"])
        for m in models
    ]
    client.models.generate_content.side_effect = side_effect
    return client


class MediaTests(unittest.TestCase):
    def test_photo_is_jpeg_side_and_size_limited(self):
        os.makedirs("temp_mebli", exist_ok=True)
        src = Path("temp_mebli/big.png")
        Image.new("RGB", (3000, 1000), (200, 30, 30)).save(src)
        out = media.optimize_media_geometry(str(src), "big.png", "image/jpeg")
        with Image.open(out) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertLessEqual(max(img.size), 1440)
            self.assertGreaterEqual(img.width / img.height, 0.79)
            self.assertLessEqual(img.width / img.height, 1.92)
        self.assertLessEqual(os.path.getsize(out), 8 * 1024 * 1024)

    def test_video_normalization_command_and_loud_failure(self):
        src = Path("temp_mebli/clip.mov")
        src.write_bytes(b"fake")
        probe = {"format": {"duration": "10"}, "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160},
            {"codec_type": "audio", "codec_name": "mp3"},
        ]}
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"x" * 1024)
            return pytypes.SimpleNamespace(returncode=0, stderr="")

        with patch.object(media, "_probe_video", return_value=probe), \
                patch.object(media.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                patch.object(media.subprocess, "run", side_effect=fake_run):
            out = media.normalize_video(str(src), "clip.mov")
        self.assertTrue(out.endswith(".mp4"))
        joined = " ".join(calls[0])
        self.assertIn("libx264", joined)
        self.assertIn("aac", joined)
        self.assertIn("min(1080,iw)", joined)
        self.assertIn("min(1920,ih)", joined)

        with patch.object(media, "_probe_video", return_value=probe), \
                patch.object(media.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                patch.object(media.subprocess, "run",
                             return_value=pytypes.SimpleNamespace(returncode=1, stderr="bad")):
            with self.assertRaises(RuntimeError):
                media.normalize_video(str(src), "clip.mov")


class HostingTests(unittest.TestCase):
    def setUp(self):
        os.makedirs("temp_mebli", exist_ok=True)
        self.photo = Path("temp_mebli/a.jpg")
        Image.new("RGB", (100, 100)).save(self.photo)

    def test_verify_public_url_checks_type_and_size(self):
        size = self.photo.stat().st_size
        good = FakeResponse(headers={"Content-Type": "image/jpeg", "Content-Length": str(size)})
        bad = FakeResponse(headers={"Content-Type": "text/html", "Content-Length": str(size)})
        with patch.object(service.requests, "head", return_value=good):
            self.assertTrue(service.verify_public_url("https://x/a.jpg", size, "image/jpeg", attempts=1))
        with patch.object(service.requests, "head", return_value=bad), \
                patch.object(service.requests, "get", return_value=bad):
            self.assertFalse(service.verify_public_url("https://x/a.jpg", size, "image/jpeg", attempts=1))

    def test_github_batch_one_commit_and_cleanup(self):
        calls = []

        def fake_api(method, repo, path, headers, **kwargs):
            calls.append((method, path, kwargs.get("json")))
            if path == "git/blobs":
                return {"sha": "blob1"}
            if path.startswith("git/ref/heads/"):
                return {"object": {"sha": "base"}}
            if path == "git/commits/base":
                return {"tree": {"sha": "basetree"}}
            if path == "git/trees":
                return {"sha": "newtree"}
            if path == "git/commits":
                return {"sha": "newcommit"}
            return {}

        with patch.dict(os.environ, {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r",
                                     "GITHUB_RUN_ID": "42"}), \
                patch.object(service, "_github_api", side_effect=fake_api):
            items = service.upload_github_staging_batch([str(self.photo), str(self.photo)])
            self.assertEqual(len(items), 2)
            self.assertTrue(all(x["provider"] == "github" for x in items))
            service.cleanup_github_staging_batch([x["cleanup_ref"] for x in items])
        tree_calls = [c for c in calls if c[1] == "git/trees"]
        self.assertEqual(len(tree_calls), 2)  # upload + cleanup, по одному коміту
        self.assertTrue(all(e["sha"] is None for e in tree_calls[1][2]["tree"]))

    def test_reserve_order_and_no_drive_fallback(self):
        order = []

        def make(name, ok=False):
            def uploader(*args):
                order.append(name)
                if ok:
                    return {"url": f"https://{name}/a.jpg", "provider": name,
                            "cleanup_ref": None}
                raise RuntimeError(name)
            return uploader

        with patch.object(service, "upload_github_staging_batch", side_effect=RuntimeError("gh")), \
                patch.object(service, "_upload_cloudinary", side_effect=make("cloudinary")), \
                patch.object(service, "_upload_litterbox", side_effect=make("litterbox")), \
                patch.object(service, "_upload_imagekit", side_effect=make("imagekit")), \
                patch.object(service, "_upload_imgbb", side_effect=make("imgbb", ok=True)), \
                patch.object(service, "verify_public_url", return_value=True):
            items = service.upload_media_for_instagram([str(self.photo)])
        self.assertEqual(order, ["cloudinary", "litterbox", "imagekit", "imgbb"])
        self.assertEqual(items[0]["provider"], "imgbb")

        with patch.object(service, "upload_github_staging_batch", side_effect=RuntimeError("gh")), \
                patch.object(service, "_upload_cloudinary", return_value=None), \
                patch.object(service, "_upload_litterbox", side_effect=RuntimeError("l")), \
                patch.object(service, "_upload_imagekit", return_value=None), \
                patch.object(service, "_upload_imgbb", return_value=None):
            with self.assertRaises(RuntimeError):
                service.upload_media_for_instagram([str(self.photo)])


class GeminiTests(unittest.TestCase):
    def setUp(self):
        os.makedirs("temp_mebli", exist_ok=True)
        self.photo = Path("temp_mebli/g.jpg")
        Image.new("RGB", (100, 100)).save(self.photo)
        config.GEMINI_API_KEY = "test-key"

    def run_caption(self, side_effect):
        client = fake_gemini_client(config.GEMINI_MODELS, side_effect)
        with patch.object(service.genai, "Client", return_value=client), \
                patch.object(service.time, "sleep", return_value=None):
            text = service.generate_multimodal_caption(
                [str(self.photo)], "furniture park", "01.01.2026", 0)
        return text, client

    def test_light_models_first_and_429_moves_next(self):
        calls = []

        def side_effect(model, contents, config):
            calls.append(model)
            if len(calls) == 1:
                raise GeminiError(429)
            return pytypes.SimpleNamespace(text="Гарна шафа і рівні зазори, як вам результат?")

        text, _ = self.run_caption(side_effect)
        self.assertEqual(calls[:2], config.GEMINI_MODELS[:2])
        self.assertIn("шафа", text)
        self.assertEqual(service.LAST_CAPTION_MODEL, config.GEMINI_MODELS[1])

    def test_403_stops_and_400_simplifies_once(self):
        calls = []

        def forbidden(model, contents, config):
            calls.append(model)
            raise GeminiError(403)

        text, _ = self.run_caption(forbidden)
        self.assertEqual(len(calls), 1)
        self.assertTrue(text)

        calls.clear()
        contents_len = []

        def bad_request(model, contents, config):
            calls.append(model)
            contents_len.append(len(contents))
            raise GeminiError(400)

        text, _ = self.run_caption(bad_request)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertTrue(text)

    def test_5xx_retries_same_then_next_and_validation(self):
        calls = []

        def side_effect(model, contents, config):
            calls.append(model)
            if len(calls) <= 2:
                raise GeminiError(503)
            if len(calls) == 3:
                return pytypes.SimpleNamespace(text="#хештег не можна")
            return pytypes.SimpleNamespace(text="Меблі стали на місце, тепер тут затишно.")

        text, _ = self.run_caption(side_effect)
        self.assertEqual(calls[0], calls[1])
        self.assertNotEqual(calls[1], calls[2])
        self.assertIn("затишно", text)


class FacebookTests(unittest.TestCase):
    def setUp(self):
        os.makedirs("temp_mebli", exist_ok=True)
        self.photo = Path("temp_mebli/f.jpg")
        Image.new("RGB", (100, 100)).save(self.photo)
        self.video = Path("temp_mebli/f.mp4")
        self.video.write_bytes(b"x" * 10)
        config.FB_PAGE_ID = "page"
        config.META_ACCESS_TOKEN = "token"

    def test_photo_binary_unpublished_then_feed(self):
        calls = []

        def fake_post(url, data=None, files=None, timeout=None):
            calls.append((url, data, bool(files)))
            if url.endswith("/photos"):
                return FakeResponse(json_data={"id": "photo1"})
            return FakeResponse(json_data={"id": "post1"})

        with patch.object(publisher.requests, "post", side_effect=fake_post):
            res = publisher.publish_to_facebook(
                [{"local_path": str(self.photo), "is_video": False}], "caption")
        self.assertEqual(res["id"], "post1")
        self.assertTrue(calls[0][2])  # binary source
        self.assertEqual(calls[0][1]["published"], "false")
        self.assertIn("attached_media[0]", calls[1][1])
        self.assertIn("v26.0", calls[0][0])

    def test_video_resumable_start_transfer_finish(self):
        phases = []

        def fake_post(url, data=None, files=None, timeout=None):
            phases.append(data["upload_phase"])
            if data["upload_phase"] == "start":
                return FakeResponse(json_data={
                    "video_id": "vid1", "upload_session_id": "sess",
                    "start_offset": 0, "end_offset": 5})
            if data["upload_phase"] == "transfer":
                nxt = data["start_offset"] + 5
                return FakeResponse(json_data={
                    "start_offset": nxt, "end_offset": min(10, nxt + 5)})
            return FakeResponse(json_data={"success": True})

        with patch.object(publisher.requests, "post", side_effect=fake_post):
            res = publisher.publish_to_facebook(
                [{"local_path": str(self.video), "is_video": True}], "caption")
        self.assertEqual(phases, ["start", "transfer", "transfer", "finish"])
        self.assertEqual(res["id"], "vid1")

    def test_mixed_group_fails_loudly(self):
        with self.assertRaises(SystemExit):
            publisher.publish_to_facebook([
                {"local_path": str(self.photo), "is_video": False},
                {"local_path": str(self.video), "is_video": True},
            ], "caption")


class WorkflowTests(unittest.TestCase):
    def test_workflow_contract(self):
        text = (ROOT.parent / ".github/workflows/mebli_poster.yml").read_text()
        self.assertIn("concurrency:", text)
        self.assertIn("GITHUB_STAGING_BRANCH", text)
        self.assertIn("actions/checkout@v7", text)
        self.assertIn("actions/setup-python@v7", text)
        self.assertIn("requirements.txt", text)
        cleanup = (ROOT.parent / ".github/workflows/cleanup_staging_branch.yml").read_text()
        self.assertIn("RESET", cleanup)
        self.assertIn("tmp-story-assets", cleanup)


if __name__ == "__main__":
    unittest.main()
