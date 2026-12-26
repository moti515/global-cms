"""Offline tests: requests is faked, nothing is published."""
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tiktok"))
os.environ["ZERNIO_API_KEY"] = "test-key"

import tiktok_uploader as up  # noqa: E402


class Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text or str(self._payload)

    def json(self):
        return self._payload


CALLS = []


def fake_get(url, **kw):
    CALLS.append(("GET", url, kw))
    if url.endswith("/accounts"):
        return Resp(200, {"accounts": [
            {"_id": "acc1", "platform": "tiktok", "username": "vlasni"}]})
    if url.endswith("/creator-info"):
        return Resp(200, {
            "creator": {"nickname": "vlasni", "canPostMore": True},
            "privacyLevels": [{"value": "PUBLIC_TO_EVERYONE"}],
        })
    raise AssertionError(url)


def fake_post(url, **kw):
    CALLS.append(("POST", url, kw))
    if url.endswith("/media/presign"):
        return Resp(200, {"uploadUrl": "https://storage.example/up",
                          "publicUrl": "https://cdn.example/v.mp4"})
    if url.endswith("/posts"):
        if kw["json"].get("dryRun"):
            return Resp(200, {"canPublish": True})
        return Resp(201, {"post": {"_id": "p1", "status": "published", "platforms": [
            {"platform": "tiktok", "status": "published",
             "platformPostUrl": "https://www.tiktok.com/@vlasni/video/1"}]}})
    raise AssertionError(url)


def fake_put(url, **kw):
    CALLS.append(("PUT", url, kw))
    kw["data"].read()
    return Resp(200)


def fake_request(method, url, **kw):
    return fake_get(url, **kw) if method == "GET" else fake_post(url, **kw)

up.requests = types.SimpleNamespace(request=fake_request, put=fake_put,
                                    RequestException=Exception)
up.RETRY_DELAYS = (0, 0)

with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
    fh.write(b"\x00" * 2048)
    video = fh.name

# 1. Public publish: settings, idempotency, no SELF_ONLY anywhere
assert up.upload_to_tiktok(video, "тест #меблі") is True
post_call = [c for c in CALLS if c[1].endswith("/posts")][0]
body = post_call[2]["json"]
assert body["tiktokSettings"]["privacy_level"] == "PUBLIC_TO_EVERYONE"
assert body["tiktokSettings"]["allow_comment"] is True
assert body["publishNow"] is True
assert post_call[2]["headers"]["Idempotency-Key"]

# 2. Same file+text again -> same idempotency key (safe rerun)
CALLS.clear()
assert up.upload_to_tiktok(video, "тест #меблі") is True
again = [c for c in CALLS if c[1].endswith("/posts")][0]
assert again[2]["headers"]["Idempotency-Key"] == post_call[2]["headers"]["Idempotency-Key"]

# 3. Dry run publishes nothing and returns False (source stays put)
os.environ["ZERNIO_DRY_RUN"] = "1"
CALLS.clear()
try:
    up.upload_to_tiktok(video, "тест")
    raise AssertionError("dry-run must exit 0")
except SystemExit as e:
    assert e.code == 0
assert [c for c in CALLS if c[1].endswith("/posts")][0][2]["json"]["dryRun"] is True
del os.environ["ZERNIO_DRY_RUN"]

# 4. Private account (no PUBLIC level) -> refused before any upload
def fake_get_private(url, **kw):
    if url.endswith("/creator-info"):
        return Resp(200, {"creator": {"nickname": "v", "canPostMore": True},
                          "privacyLevels": [{"value": "SELF_ONLY"}]})
    return fake_get(url, **kw)

def fake_request_private(method, url, **kw):
    return fake_get_private(url, **kw) if method == "GET" else fake_post(url, **kw)
up.requests.request = fake_request_private
CALLS.clear()
assert up.upload_to_tiktok(video, "тест") is False
assert not [c for c in CALLS if c[0] in ("POST", "PUT")]

print("ALL TESTS PASSED")
