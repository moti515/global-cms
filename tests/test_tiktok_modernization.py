"""Офлайн-тести модернізації TikTok: титри, Gemini-валідація, повтори Zernio."""
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tiktok"))
os.environ.setdefault("GEMINI_HEALTH_DIR", tempfile.mkdtemp())

# Заглушки важких залежностей media_processor
for name in ("googleapiclient", "googleapiclient.http", "google.oauth2",
             "google.oauth2.service_account", "googleapiclient.discovery",
             "google", "google.genai", "google.genai.types"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["googleapiclient.http"].MediaIoBaseDownload = object
sys.modules["google.oauth2.service_account"].Credentials = object
sys.modules["googleapiclient.discovery"].build = lambda *a, **k: None
sys.modules["google.genai"].Client = object
sys.modules["google.genai"].types = sys.modules["google.genai.types"]

import media_processor_tiktok as mp  # noqa: E402
import tiktok_uploader as up  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

# 1. Довге слово не виходить за ширину й не обрізається до середини
measure = ImageDraw.Draw(Image.new("RGBA", (1080, 1920)))
font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
if os.path.exists(font_path):
    font = ImageFont.truetype(font_path, 46)
    lines = mp._wrap_overlay_text("Супердовгесловоякеневлазитьнаекраніщеодне", font, 920, measure)
    assert all(measure.textlength(l, font=font) <= 920 for l in lines), lines
    assert "".join(lines).replace(" ", "") == "Супердовгесловоякеневлазитьнаекраніщеодне"
    font2, lines2 = mp._fit_overlay_lines(
        "Дуже довга фраза яка точно не влазить в один рядок і має зменшити шрифт",
        font_path, 46, 920, 4, measure)
    assert len(lines2) <= 4
    assert all(measure.textlength(l, font=font2) <= 920 for l in lines2)

# 2. Валідація підпису Gemini
assert mp._valid_tiktok_caption("Тиша, яка лікує краще за слова")
assert not mp._valid_tiktok_caption("x" * 200)
assert not mp._valid_tiktok_caption("«Лапи в лапках»")
assert not mp._valid_tiktok_caption("Only english here")
assert not mp._valid_tiktok_caption("Підпис: щось")

# 3. Zernio: 503 на публікації повторюється тим самим ключем і проходить
class Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.text = str(self._payload)
    def json(self):
        return self._payload

CALLS = []
STATE = {"posts": 0}

def fake_request(method, url, **kw):
    CALLS.append((method, url, kw))
    if url.endswith("/accounts"):
        return Resp(200, {"accounts": [{"_id": "a1", "platform": "tiktok", "username": "moti515.m"}]})
    if url.endswith("/creator-info"):
        return Resp(200, {"creator": {"nickname": "M", "canPostMore": True},
                          "privacyLevels": [{"value": "PUBLIC_TO_EVERYONE"}]})
    if url.endswith("/media/presign"):
        return Resp(200, {"uploadUrl": "https://up.example/x", "publicUrl": "https://cdn.example/v.mp4"})
    if url.endswith("/posts"):
        STATE["posts"] += 1
        if STATE["posts"] == 1:
            return Resp(503, {"error": "unavailable"})
        return Resp(201, {"post": {"_id": "p1", "platforms": [
            {"platform": "tiktok", "status": "published",
             "platformPostUrl": "https://www.tiktok.com/@moti515.m/video/1"}]}})
    raise AssertionError(url)

up.requests = types.SimpleNamespace(
    request=fake_request,
    put=lambda url, **kw: (kw["data"].read(), Resp(200))[1],
    RequestException=Exception,
)
up.RETRY_DELAYS = (0, 0)
os.environ["ZERNIO_API_KEY"] = "test-key"
with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
    fh.write(b"\x00" * 2048)
    video = fh.name
assert up.upload_to_tiktok(video, "тест") is True
post_calls = [c for c in CALLS if c[1].endswith("/posts")]
assert len(post_calls) == 2
keys = {c[2]["headers"]["Idempotency-Key"] for c in post_calls}
assert len(keys) == 1, keys

print("ALL TESTS PASSED")
