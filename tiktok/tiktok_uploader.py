"""Publish a local video to TikTok through Zernio.

Drop-in replacement for the old direct TikTok Content Posting API uploader:
main_tiktok.py keeps calling ``upload_to_tiktok(video_path, description)``
and treats a truthy return as "published, source may be moved to trash".

Environment:
    ZERNIO_API_KEY        required, GitHub Actions secret (never in the repo)
    ZERNIO_ACCOUNT_ID     optional; if unset, the single connected TikTok
                          account is discovered via GET /v1/accounts
    ZERNIO_TIKTOK_USERNAME optional; pick this TikTok account when several
                          are connected
    ZERNIO_DRY_RUN        "1"/"true": upload media, ask Zernio to validate
                          (dryRun) and publish nothing. Returns False on
                          purpose so main_tiktok.py does not trash the source.

Docs (checked 2026-12-13):
    https://docs.zernio.com/platforms/tiktok/posts
    https://docs.zernio.com/guides/media-uploads
    https://docs.zernio.com/posts/create-post
"""

import hashlib
import os
import time
import uuid

import requests

API_BASE = os.environ.get("ZERNIO_API_BASE", "https://zernio.com/api/v1").rstrip("/")
MAX_VIDEO_BYTES = int(287.6 * 1024 * 1024)  # Zernio TikTok video limit
PUBLIC = "PUBLIC_TO_EVERYONE"
RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
RETRY_DELAYS = (10, 30)  # секунди між повторами публікації при 5xx/429


def _request_with_retries(method, url, **kwargs):
    """HTTP із повторами при тимчасових помилках (503 від Zernio 23.12
    фарбував весь запуск у червоний). Повертає останню відповідь або
    піднімає останній виняток мережі."""
    last_exc = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            response = requests.request(method, url, **kwargs)
        except requests.RequestException as e:
            last_exc = e
            response = None
        if response is not None and response.status_code not in RETRY_STATUSES:
            return response
        if attempt < len(RETRY_DELAYS):
            status = response.status_code if response is not None else 'мережа'
            print(f"⚠️ Zernio: {method} {url.rsplit('/', 1)[-1]} → {status}, "
                  f"повтор {attempt + 1}/{len(RETRY_DELAYS)} за {RETRY_DELAYS[attempt]} c...")
            time.sleep(RETRY_DELAYS[attempt])
    if response is None:
        raise last_exc
    return response


def _headers(api_key, extra=None):
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def _fail(message, response=None):
    if response is not None:
        print(f"❌ Zernio: {message} (HTTP {response.status_code}): {response.text[:500]}")
    else:
        print(f"❌ Zernio: {message}")
    return False


def find_tiktok_account_id(api_key):
    """Return the connected TikTok accountId, or None (with a printed reason)."""
    configured = os.environ.get("ZERNIO_ACCOUNT_ID", "").strip()
    if configured:
        return configured

    response = _request_with_retries(
        "GET", f"{API_BASE}/accounts",
        headers=_headers(api_key),
        params={"platform": "tiktok"},
        timeout=30,
    )
    if response.status_code != 200:
        _fail("не вдалося отримати список акаунтів", response)
        return None

    accounts = [
        a for a in response.json().get("accounts", [])
        if str(a.get("platform", "")).lower() == "tiktok"
    ]
    wanted = os.environ.get("ZERNIO_TIKTOK_USERNAME", "").strip().lstrip("@").lower()
    if wanted:
        accounts = [
            a for a in accounts
            if str(a.get("username", "")).lstrip("@").lower() == wanted
        ]
    if len(accounts) != 1:
        names = ", ".join(str(a.get("username")) for a in accounts) or "жодного"
        print(
            f"❌ Zernio: очікувався рівно 1 підключений TikTok-акаунт, "
            f"знайдено {len(accounts)} ({names}). "
            "Задайте ZERNIO_ACCOUNT_ID або ZERNIO_TIKTOK_USERNAME."
        )
        return None
    account = accounts[0]
    print(f"✅ Zernio: TikTok-акаунт @{account.get('username')}")
    return account.get("_id") or account.get("id")


def check_creator_can_post_publicly(api_key, account_id):
    """Verify PUBLIC_TO_EVERYONE is allowed before uploading anything."""
    response = _request_with_retries(
        "GET", f"{API_BASE}/accounts/{account_id}/tiktok/creator-info",
        headers=_headers(api_key),
        params={"mediaType": "video"},
        timeout=30,
    )
    if response.status_code != 200:
        return _fail("creator-info недоступний", response)

    info = response.json()
    creator = info.get("creator", {})
    levels = [item.get("value") for item in info.get("privacyLevels", [])]
    if creator.get("canPostMore") is False:
        return _fail("TikTok каже canPostMore=false (ліміт публікацій на сьогодні)")
    if PUBLIC not in levels:
        return _fail(
            f"PUBLIC_TO_EVERYONE недоступний, дозволено: {levels}. "
            "Переведіть TikTok-акаунт у публічний режим."
        )
    print(f"✅ Zernio: публічна публікація дозволена для @{creator.get('nickname')}")
    return True


def _upload_media(api_key, video_path):
    size = os.path.getsize(video_path)
    if size > MAX_VIDEO_BYTES:
        _fail(f"відео {size / 1024 / 1024:.1f} МБ більше ліміту Zernio 287.6 МБ")
        return None

    presign = _request_with_retries(
        "POST", f"{API_BASE}/media/presign",
        headers=_headers(api_key),
        json={
            "filename": os.path.basename(video_path),
            "contentType": "video/mp4",
            "size": size,
        },
        timeout=30,
    )
    if presign.status_code not in (200, 201):
        _fail("не вдалося отримати presigned URL", presign)
        return None
    data = presign.json()
    upload_url, public_url = data.get("uploadUrl"), data.get("publicUrl")
    if not upload_url or not public_url:
        _fail(f"presign відповів без uploadUrl/publicUrl: {str(data)[:300]}")
        return None

    with open(video_path, "rb") as fh:
        put = requests.put(
            upload_url,
            data=fh,
            headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
            timeout=600,
        )
    if put.status_code not in (200, 201, 204):
        _fail("завантаження відео у сховище Zernio не вдалося", put)
        return None
    print("✅ Zernio: відео завантажено у сховище")
    return public_url


def _idempotency_key(video_path, description, account_id):
    """Stable per logical post: a rerun of the same file+text replays, not duplicates."""
    digest = hashlib.sha256()
    with open(video_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    seed = f"{account_id}|{description}|{digest.hexdigest()}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def _wait_for_publish(api_key, post_id, timeout_sec=300):
    """Poll until the TikTok leg is published/failed. Returns True/False/None(unknown)."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        response = requests.get(
            f"{API_BASE}/posts/{post_id}", headers=_headers(api_key), timeout=30
        )
        if response.status_code == 200:
            post = response.json().get("post", response.json())
            for entry in post.get("platforms", []):
                if str(entry.get("platform", "")).lower() != "tiktok":
                    continue
                status = str(entry.get("status", "")).lower()
                if status == "published":
                    url = entry.get("platformPostUrl")
                    print(f"🚀 Zernio: опубліковано публічно{': ' + url if url else ''}")
                    print(f"RESULT tiktok published url={url or '-'}")
                    return True
                if status in ("failed", "error"):
                    return _fail(f"TikTok відхилив пост: {entry.get('errorMessage')}")
            if str(post.get("status", "")).lower() in ("failed", "partial"):
                return _fail(f"пост завершився зі статусом {post.get('status')}")
        time.sleep(10)
    print("⚠️ Zernio: статус публікації не підтверджено за 5 хв; "
          "джерело НЕ переносимо в кошик, перевірте пост у Zernio вручну.")
    return None


def upload_to_tiktok(video_path, description):
    api_key = os.environ.get("ZERNIO_API_KEY", "").strip()
    if not api_key:
        return _fail("ZERNIO_API_KEY відсутній у Secrets")
    if not os.path.exists(video_path):
        return _fail(f"файл відео не знайдено: {video_path}")

    account_id = find_tiktok_account_id(api_key)
    if not account_id:
        return False
    if not check_creator_can_post_publicly(api_key, account_id):
        return False

    public_url = _upload_media(api_key, video_path)
    if not public_url:
        return False

    dry_run = os.environ.get("ZERNIO_DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    body = {
        "content": description or "#travel",
        "mediaItems": [{"type": "video", "url": public_url}],
        "platforms": [{"platform": "tiktok", "accountId": account_id}],
        "tiktokSettings": {
            "privacy_level": PUBLIC,
            "allow_comment": True,
            "allow_duet": True,
            "allow_stitch": True,
            "video_cover_timestamp_ms": 1000,
            "content_preview_confirmed": True,
            "express_consent_given": True,
        },
        "publishNow": True,
    }
    if dry_run:
        body["dryRun"] = True

    # Той самий Idempotency-Key на повторах: дубль не створиться.
    response = _request_with_retries(
        "POST", f"{API_BASE}/posts",
        headers=_headers(
            api_key,
            {"Idempotency-Key": _idempotency_key(video_path, description, account_id)},
        ),
        json=body,
        timeout=120,
    )

    if dry_run:
        if response.status_code == 200 and response.json().get("canPublish"):
            print("✅ Zernio DRY-RUN: canPublish=true, нічого не опубліковано. "
                  "Завершуємо успішно, джерело не йде в кошик.")
            raise SystemExit(0)
        else:
            _fail("DRY-RUN не пройшов", response)
        return False

    if response.status_code == 409:
        # Same content already went to this account within 24h: treat as
        # already-published so the source is not reprocessed forever.
        print(f"⚠️ Zernio: дубль за останні 24 год (409), вважаємо вже опублікованим: "
              f"{response.text[:300]}")
        return True
    if response.status_code not in (200, 201, 207):
        return _fail("створення поста не вдалося", response)

    post = response.json().get("post", {})
    post_id = post.get("_id") or post.get("id")
    for entry in post.get("platforms", []):
        if str(entry.get("platform", "")).lower() == "tiktok":
            status = str(entry.get("status", "")).lower()
            if status == "published":
                url = entry.get("platformPostUrl")
                print(f"🚀 Zernio: опубліковано публічно{': ' + url if url else ''}")
                print(f"RESULT tiktok published url={url or '-'}")
                return True
            if status in ("failed", "error"):
                return _fail(f"TikTok відхилив пост: {entry.get('errorMessage')}")
    if post_id:
        result = _wait_for_publish(api_key, post_id)
        return result is True
    return _fail(f"відповідь без post id: {response.text[:300]}")
