import contextlib
import hashlib
import io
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
import media_cache_meta_post as media_cache  # noqa: E402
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
    def __init__(self, code, message=None):
        super().__init__(message or f"HTTP {code}")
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


class MediaCacheTests(unittest.TestCase):
    def setUp(self):
        os.makedirs("temp_mebli", exist_ok=True)
        self.cache_dir = tempfile.mkdtemp(prefix="mebli-cache-")
        self.env = patch.dict(os.environ, {"PROCESSED_MEDIA_CACHE_DIR": self.cache_dir})
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def metadata(content, modified="2026-12-21T00:00:00Z"):
        return {
            "md5Checksum": hashlib.md5(content).hexdigest(),
            "size": str(len(content)),
            "modifiedTime": modified,
        }

    @staticmethod
    def item(file_id, name):
        return {"row_idx": 2, "data": [file_id, name, "Various"], "counter": 0}

    def test_compliant_photo_fast_path_no_reencode(self):
        src = Path("temp_mebli/compliant.jpg")
        Image.new("RGB", (1000, 800), (10, 80, 40)).save(src, "JPEG", quality=90)
        before = src.read_bytes()
        out = media.optimize_media_geometry(str(src), "compliant.jpg", "image/jpeg")
        self.assertEqual(out, str(src))
        self.assertEqual(src.read_bytes(), before)

        progressive = Path("temp_mebli/progressive.jpg")
        Image.new("RGB", (1000, 800)).save(progressive, "JPEG", progressive=True)
        self.assertFalse(media.is_compliant_photo(str(progressive), "progressive.jpg"))

    def test_same_drive_id_processed_once_but_items_preserved(self):
        content = b"video-content"
        calls = {"metadata": 0, "download": 0, "process": 0, "frame": 0}

        def metadata(drive, file_id):
            calls["metadata"] += 1
            return self.metadata(content)

        def download(drive, file_id, path):
            calls["download"] += 1
            Path(path).write_bytes(content)

        def process(path, name, mime):
            calls["process"] += 1
            out = Path("temp_mebli/optimized-once.mp4")
            out.write_bytes(b"optimized")
            return str(out)

        def frame(path, out):
            calls["frame"] += 1
            Path(out).write_bytes(b"frame")
            return out

        local_files, stats = [], publisher.new_media_stats()
        with patch.object(service, "get_drive_file_metadata", side_effect=metadata), \
                patch.object(service, "download_file_from_drive", side_effect=download), \
                patch.object(media, "optimize_media_geometry", side_effect=process), \
                patch.object(media, "extract_video_frame", side_effect=frame):
            items, ai = publisher.prepare_media_items(
                [self.item("same-id", "a.mp4"), self.item("same-id", "a.mp4")],
                object(), local_files, stats)
        self.assertEqual(len(items), 2)
        self.assertEqual(calls, {"metadata": 1, "download": 1, "process": 1, "frame": 1})
        self.assertEqual(stats["dedup_drive_id"], 1)
        self.assertEqual(len(ai), 1)

    def test_different_ids_same_content_hash_processed_once(self):
        content = b"same-photo"
        calls = {"download": 0, "process": 0}

        def download(drive, file_id, path):
            calls["download"] += 1
            Path(path).write_bytes(content)

        def process(path, name, mime):
            calls["process"] += 1
            out = Path("temp_mebli/optimized-photo.jpg")
            Image.new("RGB", (100, 100)).save(out)
            return str(out)

        local_files, stats = [], publisher.new_media_stats()
        with patch.object(service, "get_drive_file_metadata", return_value=None), \
                patch.object(service, "download_file_from_drive", side_effect=download), \
                patch.object(media, "optimize_media_geometry", side_effect=process):
            items, ai = publisher.prepare_media_items(
                [self.item("id-1", "a.jpg"), self.item("id-2", "b.jpg")],
                object(), local_files, stats)
        self.assertEqual(len(items), 2)
        self.assertEqual(calls, {"download": 2, "process": 1})
        self.assertEqual(stats["dedup_content"], 1)
        self.assertEqual(stats["cache_bypassed"], 2)
        self.assertEqual(len(ai), 1)

    def test_cross_run_cache_hit_miss_and_stale_metadata(self):
        content = b"cached-video"
        meta = self.metadata(content)
        calls = {"download": 0, "process": 0, "frame": 0}

        def download(drive, file_id, path):
            calls["download"] += 1
            Path(path).write_bytes(content)

        def process(path, name, mime):
            calls["process"] += 1
            out = Path(f"temp_mebli/cached-{calls['process']}.mp4")
            out.write_bytes(b"optimized")
            return str(out)

        def frame(path, out):
            calls["frame"] += 1
            Path(out).write_bytes(b"frame")
            return out

        with patch.object(service, "get_drive_file_metadata", return_value=meta), \
                patch.object(service, "download_file_from_drive", side_effect=download), \
                patch.object(media, "optimize_media_geometry", side_effect=process), \
                patch.object(media, "extract_video_frame", side_effect=frame):
            local1, stats1 = [], publisher.new_media_stats()
            items1, ai1 = publisher.prepare_media_items(
                [self.item("video-id", "v.mp4")], object(), local1, stats1)
            publisher.clean_up_local_files(local1 + [items1[0]["local_path"], ai1[0]])
            self.assertTrue(os.path.exists(items1[0]["local_path"]))
            self.assertTrue(os.path.exists(ai1[0]))

            local2, stats2 = [], publisher.new_media_stats()
            items2, ai2 = publisher.prepare_media_items(
                [self.item("video-id", "v.mp4")], object(), local2, stats2)
            self.assertEqual(calls, {"download": 1, "process": 1, "frame": 1})
            self.assertEqual(stats2["cache_hits"], 1)
            self.assertEqual(items2[0]["local_path"], items1[0]["local_path"])
            self.assertEqual(ai2, ai1)

            stale = self.metadata(content, modified="2026-12-22T00:00:00Z")
            with patch.object(service, "get_drive_file_metadata", return_value=stale):
                local3, stats3 = [], publisher.new_media_stats()
                publisher.prepare_media_items(
                    [self.item("video-id", "v.mp4")], object(), local3, stats3)
            self.assertEqual(stats3["cache_misses"], 1)
            self.assertEqual(calls["download"], 2)
            self.assertEqual(calls["process"], 2)

    def test_metadata_mismatch_is_not_cached_and_prune_keeps_foreign_files(self):
        content = b"actual"
        wrong_meta = self.metadata(b"other")
        fingerprint = media_cache.source_fingerprint("id-x", wrong_meta)

        def download(drive, file_id, path):
            Path(path).write_bytes(content)

        def process(path, name, mime):
            out = Path("temp_mebli/mismatch.jpg")
            Image.new("RGB", (100, 100)).save(out)
            return str(out)

        with patch.object(service, "get_drive_file_metadata", return_value=wrong_meta), \
                patch.object(service, "download_file_from_drive", side_effect=download), \
                patch.object(media, "optimize_media_geometry", side_effect=process):
            publisher.prepare_media_items(
                [self.item("id-x", "x.jpg")], object(), [], publisher.new_media_stats())
        self.assertIsNone(media_cache.lookup(fingerprint, False))

        foreign = Path(self.cache_dir, "foreign.txt")
        foreign.write_text("keep")
        with patch.object(config, "PROCESSED_MEDIA_CACHE_MAX_ENTRIES", 1):
            for idx in range(3):
                data = f"content-{idx}".encode()
                fp = media_cache.source_fingerprint(f"id-{idx}", self.metadata(data))
                src = Path(f"temp_mebli/prune-{idx}.jpg")
                Image.new("RGB", (10 + idx, 10)).save(src)
                media_cache.store(fp, str(src), None, False)
        entries = [p for p in Path(self.cache_dir).iterdir()
                   if p.is_dir() and len(p.name) == 64]
        self.assertLessEqual(len(entries), 1)
        self.assertEqual(foreign.read_text(), "keep")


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

    def test_verify_public_url_octet_stream_requires_exact_size(self):
        size = 8_400_000
        exact = FakeResponse(headers={
            "Content-Type": "application/octet-stream", "Content-Length": str(size)})
        exact_range = FakeResponse(status_code=206, headers={
            "Content-Type": "application/octet-stream", "Content-Length": "1024",
            "Content-Range": f"bytes 0-1023/{size}"})
        wrong_size = FakeResponse(headers={
            "Content-Type": "application/octet-stream", "Content-Length": str(size + 1)})
        unknown_size = FakeResponse(headers={
            "Content-Type": "application/octet-stream"})
        html = FakeResponse(headers={
            "Content-Type": "text/html", "Content-Length": str(size)})
        with patch.object(service.requests, "head", return_value=exact):
            self.assertTrue(service.verify_public_url(
                "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.mp4",
                size, "video/mp4", attempts=1))
        with patch.object(service.requests, "head", return_value=exact_range):
            self.assertTrue(service.verify_public_url(
                "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.mp4",
                size, "video/mp4", attempts=1))
        for response in (wrong_size, unknown_size, html):
            with patch.object(service.requests, "head", return_value=response), \
                    patch.object(service.requests, "get", return_value=response):
                self.assertFalse(service.verify_public_url(
                    "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.mp4",
                    size, "video/mp4", attempts=1))

    def test_verify_public_url_backoff_success_after_404_and_wait_cap(self):
        size = self.photo.stat().st_size
        not_found = FakeResponse(status_code=404, text="404: Not Found",
                                 headers={"Content-Type": "text/plain", "Content-Length": "14"})
        good = FakeResponse(headers={"Content-Type": "image/jpeg", "Content-Length": str(size)})
        sleeps = []
        with patch.object(service.requests, "head", side_effect=[not_found, not_found, good]), \
                patch.object(service.time, "sleep", side_effect=sleeps.append):
            self.assertTrue(service.verify_public_url(
                "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.jpg",
                size, "image/jpeg", attempts=8, initial_delay=2, max_delay=20,
                max_wait_seconds=90))
        self.assertEqual(sleeps, [2, 4])

        sleeps.clear()
        with patch.object(service.requests, "head", return_value=not_found), \
                patch.object(service.time, "sleep", side_effect=sleeps.append):
            self.assertFalse(service.verify_public_url(
                "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.jpg",
                size, "image/jpeg", attempts=8, initial_delay=2, max_delay=20,
                max_wait_seconds=90))
        self.assertLessEqual(sum(sleeps), 90)
        self.assertEqual(sleeps, [2, 4, 8, 16, 20, 20, 20])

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
            # URL саме за SHA staging-коміту, не за назвою гілки tmp-story-assets:
            # гілковий raw URL у тесті #2158 ще віддавав 404.
            for item in items:
                self.assertTrue(item["url"].startswith(
                    "https://raw.githubusercontent.com/o/r/newcommit/.staging_posts/"))
                self.assertNotIn("tmp-story-assets", item["url"])
                self.assertEqual(item["staging_commit"], "newcommit")
                self.assertTrue(item["cleanup_ref"].startswith("github:.staging_posts/"))
            service.cleanup_github_staging_batch([x["cleanup_ref"] for x in items])
        tree_calls = [c for c in calls if c[1] == "git/trees"]
        self.assertEqual(len(tree_calls), 2)  # upload + cleanup, по одному коміту
        self.assertTrue(all(e["sha"] is None for e in tree_calls[1][2]["tree"]))

    def test_github_verify_is_patient_reserves_stay_short(self):
        size = self.photo.stat().st_size
        staged = [{"url": "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.jpg",
                   "provider": "github", "cleanup_ref": "github:.staging_posts/a.jpg",
                   "local_path": str(self.photo), "is_video": False,
                   "mime_type": "image/jpeg", "size": size}]
        with patch.object(service, "upload_github_staging_batch", return_value=staged), \
                patch.object(service, "verify_public_url", return_value=True) as verify:
            items = service.upload_media_for_instagram([str(self.photo)])
        self.assertEqual(items[0]["provider"], "github")
        self.assertEqual(verify.call_args.kwargs, {
            "attempts": 8, "initial_delay": 2, "max_delay": 20, "max_wait_seconds": 90})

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
            with self.assertRaises(RuntimeError) as ctx:
                service.upload_media_for_instagram([str(self.photo)])
        self.assertIn("github: gh", str(ctx.exception))
        self.assertIn("litterbox: l", str(ctx.exception))


class ResultStatusTests(unittest.TestCase):
    """RESULT не має лишатися started/pending при падінні до/під час Meta."""

    def run_main(self, upload_side_effect=None, publish_side_effect=None):
        sheets = MagicMock()
        sheets.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["drive-id", "clip.mp4", "Various", "0", "", "0", "2026", "", ""]]}
        config.IG_USER_ID = "ig-user"
        stdout = io.StringIO()
        with patch.object(publisher.sys, "argv", ["publish_meta_post.py", "ig_post", "Меблі"]), \
                patch.object(service, "get_services", return_value=(object(), sheets)), \
                patch.object(service, "read_current_language", return_value="UK"), \
                patch.object(publisher, "prepare_media_items", return_value=(
                    [{"local_path": "temp_mebli/clip.mp4", "is_video": True,
                      "mime_type": "video/mp4", "source_name": "clip.mp4"}], [])), \
                patch.object(media, "get_manufacturer_header", return_value="Заголовок. "), \
                patch.object(service, "generate_multimodal_caption", return_value="Опис."), \
                patch.object(service, "upload_media_for_instagram",
                             side_effect=upload_side_effect), \
                patch.object(publisher, "publish_to_instagram",
                             side_effect=publish_side_effect), \
                patch.object(service, "cleanup_uploaded_media"), \
                contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit):
                publisher.main()
        result_line = [line for line in stdout.getvalue().splitlines()
                       if line.startswith("RESULT ")][-1]
        return json.loads(result_line[len("RESULT "):])

    def test_hosting_error_result_status_and_provider(self):
        result = self.run_main(upload_side_effect=RuntimeError("всі хостинги впали"))
        self.assertEqual(result["status"], "hosting-error")
        self.assertEqual(result["provider"], "none")
        self.assertIsNone(result["post_id"])

    def test_meta_sys_exit_result_status_keeps_provider(self):
        staged = [{"url": "https://raw.githubusercontent.com/o/r/sha/.staging_posts/a.mp4",
                   "provider": "github", "cleanup_ref": "github:.staging_posts/a.mp4",
                   "local_path": "temp_mebli/clip.mp4", "is_video": True,
                   "mime_type": "video/mp4", "size": 10}]
        result = self.run_main(upload_side_effect=lambda paths: staged,
                               publish_side_effect=SystemExit(1))
        self.assertEqual(result["status"], "meta-error")
        self.assertEqual(result["provider"], "github")


class GeminiTests(unittest.TestCase):
    def setUp(self):
        os.makedirs("temp_mebli", exist_ok=True)
        self.photo = Path("temp_mebli/g.jpg")
        Image.new("RGB", (100, 100)).save(self.photo)
        config.GEMINI_API_KEY = "test-key"
        # Ізольований файл стану моделей на кожен тест.
        self.health_dir = tempfile.mkdtemp(prefix="mebli-gemini-health-")
        env = patch.dict(os.environ,
                         {"PROCESSED_MEDIA_CACHE_DIR": self.health_dir})
        env.start()
        self.addCleanup(env.stop)

    def write_health(self, state):
        path = Path(self.health_dir) / config.GEMINI_MODEL_HEALTH_FILENAME
        path.write_text(json.dumps(state), encoding="utf-8")
        return path

    def read_health(self):
        path = Path(self.health_dir) / config.GEMINI_MODEL_HEALTH_FILENAME
        return json.loads(path.read_text(encoding="utf-8"))

    def run_caption(self, side_effect):
        client = fake_gemini_client(config.GEMINI_MODELS, side_effect)
        with patch.object(service.genai, "Client", return_value=client), \
                patch.object(service.time, "sleep", return_value=None):
            text = service.generate_multimodal_caption(
                [str(self.photo)], "furniture park", "01.01.2026", 0)
        return text, client

    def test_dynamic_discovery_new_names_filters_preview_latest_pro_last(self):
        def model(name, actions=("generateContent",)):
            return pytypes.SimpleNamespace(
                name=f"models/{name}", supported_actions=list(actions))

        client = MagicMock()
        client.models.list.return_value = [
            model("gemini-3.7-pro"),
            model("gemini-3.8-flash"),
            model("gemini-3.8-flash-latest"),
            model("gemini-flash-latest"),
            model("gemini-3.9-flash-lite-preview-12-2026"),
            model("gemini-4.0-flash-lite"),
            model("gemini-3.6-flash-image"),
            model("gemini-embedding-001", ("embedContent",)),
            model("gemini-3.5-flash", ("embedContent",)),
            model("gemini-3.4-flash-live"),
            model("gemini-3.3-flash-computer-use"),
            model("gemini-3.2-flash-deep-research"),
            model("gemini-3.1-flash-tts"),
            model("gemma-3-27b-it"),
        ]
        self.assertEqual(service.discover_gemini_models(client), [
            "gemini-4.0-flash-lite",
            "gemini-3.9-flash-lite-preview-12-2026",
            "gemini-3.8-flash",
            "gemini-3.7-pro",
        ])

    def test_dynamic_discovery_fallback_on_error_and_empty(self):
        client = MagicMock()
        client.models.list.side_effect = RuntimeError("list failed")
        client.models.generate_content.return_value = pytypes.SimpleNamespace(
            text="Гарна шафа і рівні зазори, як вам результат?")
        with patch.object(service.genai, "Client", return_value=client):
            text = service.generate_multimodal_caption(
                [str(self.photo)], "furniture park", "01.01.2026", 0)
        self.assertIn("шафа", text)
        self.assertEqual(client.models.generate_content.call_args.kwargs["model"],
                         config.GEMINI_FALLBACK_MODELS[0])

        empty = MagicMock()
        empty.models.list.return_value = []
        self.assertEqual(service._gemini_models_to_try(empty),
                         config.GEMINI_FALLBACK_MODELS[:config.GEMINI_MAX_MODEL_ATTEMPTS])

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

    def test_404_recorded_and_next_selection_skips_model(self):
        calls = []

        def side_effect(model, contents, config):
            calls.append(model)
            if len(calls) == 1:
                raise GeminiError(
                    404, "404 NOT_FOUND. {'error': {'code': 404, 'message': "
                         "'This model is no longer available to new users.', "
                         "'status': 'NOT_FOUND'}}")
            return pytypes.SimpleNamespace(
                text="Гарна шафа і рівні зазори, як вам результат?")

        text, client = self.run_caption(side_effect)
        self.assertIn("шафа", text)
        state = self.read_health()
        dead = config.GEMINI_MODELS[0]
        self.assertEqual(state[dead]["status"], 404)
        self.assertGreater(state[dead]["cooldown_until"],
                           service.time.time() + 29 * 86400)
        # Наступний вибір мертву модель пропускає, порядок решти той самий.
        self.assertEqual(service._gemini_models_to_try(client),
                         config.GEMINI_MODELS[1:])

    def test_expired_cooldown_is_retried(self):
        now = service.time.time()
        self.write_health({config.GEMINI_MODELS[0]: {
            "status": 404, "last_error_at": int(now - 31 * 86400),
            "cooldown_until": int(now - 60)}})
        client = fake_gemini_client(config.GEMINI_MODELS, lambda **kw: None)
        self.assertEqual(service._gemini_models_to_try(client),
                         config.GEMINI_MODELS)

    def test_429_and_503_cooldown_durations(self):
        before = service.time.time()
        service._record_gemini_model_error("gemini-a-flash-lite", 429)
        service._record_gemini_model_error("gemini-b-flash-lite", 503)
        state = self.read_health()
        self.assertAlmostEqual(
            state["gemini-a-flash-lite"]["cooldown_until"] - before,
            config.GEMINI_COOLDOWN_QUOTA_SECONDS, delta=5)
        self.assertAlmostEqual(
            state["gemini-b-flash-lite"]["cooldown_until"] - before,
            config.GEMINI_COOLDOWN_TRANSIENT_SECONDS, delta=5)

    def test_success_clears_health_record(self):
        now = service.time.time()
        # Cooldown уже прострочений: модель пробують, успіх чистить запис.
        self.write_health({config.GEMINI_MODELS[0]: {
            "status": 503, "last_error_at": int(now - 7200),
            "cooldown_until": int(now - 60)}})
        text, _ = self.run_caption(
            lambda model, contents, config: pytypes.SimpleNamespace(
                text="Гарна шафа і рівні зазори, як вам результат?"))
        self.assertIn("шафа", text)
        self.assertNotIn(config.GEMINI_MODELS[0], self.read_health())

    def test_all_in_cooldown_still_tries_lightest(self):
        now = service.time.time()
        self.write_health({m: {"status": 404, "last_error_at": int(now),
                               "cooldown_until": int(now + 86400)}
                           for m in config.GEMINI_MODELS})
        client = fake_gemini_client(config.GEMINI_MODELS, lambda **kw: None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            models = service._gemini_models_to_try(client)
        self.assertEqual(models, config.GEMINI_MODELS)
        self.assertIn("усі придатні моделі в cooldown", out.getvalue())

    def test_broken_health_file_does_not_break_selection(self):
        path = Path(self.health_dir) / config.GEMINI_MODEL_HEALTH_FILENAME
        path.write_text("{це не json", encoding="utf-8")
        client = fake_gemini_client(config.GEMINI_MODELS, lambda **kw: None)
        self.assertEqual(service._gemini_models_to_try(client),
                         config.GEMINI_MODELS)

    def test_cap_applies_after_cooldown_filter(self):
        models = [f"gemini-3.{i}-flash-lite" for i in range(1, 10)]
        now = service.time.time()
        # Перші три мертві: cap має взяти наступні шість живих, а не три.
        self.write_health({m: {"status": 404, "last_error_at": int(now),
                               "cooldown_until": int(now + 86400)}
                           for m in models[:3]})
        client = fake_gemini_client(models, lambda **kw: None)
        self.assertEqual(service._gemini_models_to_try(client), models[3:9])

    def test_error_log_is_one_compact_line(self):
        def side_effect(model, contents, config):
            raise GeminiError(
                404, "404 NOT_FOUND. {'error': {'code': 404, 'message': "
                     "'This model is no longer available to new users. "
                     "Please update your code.', 'status': 'NOT_FOUND'}}")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_caption(side_effect)
        log = out.getvalue()
        self.assertIn("no longer available", log)
        self.assertNotIn("'error'", log)
        self.assertNotIn("{", log)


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
