"""Публікація у Instagram і Facebook через Meta Graph API.

Модернізовано за зразком mebli_insta_facebook_post/publish_meta_post.py:
 - Graph API v26.0 (було v19.0), усі запити з timeout;
 - Instagram: створення контейнера з повторами при мережевих збоях,
   очікування FINISHED, при статусі ERROR контейнер створюється заново
   (до 3 спроб) замість одразу валити запуск — саме ERROR обробки відео
   давав більшість падінь Publish Social Content у грудні 2026;
 - media_publish повторюється, поки Meta ще обробляє контейнер
   (error_subcode 2207027/2207006, code 9007);
 - Facebook (лише пости): медіа йде напряму з локального файла — фото
   бінарно, відео resumable upload, без стороннього хостингу. Раніше
   Facebook забирав файл за тим самим тимчасовим URL, який одразу після
   публікації видалявся з ImageKit, і помилка Facebook лише писалася в лог,
   а лічильник все одно зростав;
 - результат повертається словником {ig_id, fb_id, errors}: головний скрипт
   вирішує про лічильник і гучний вихід, якщо одна з платформ впала.
"""

import os
import time

import requests

import config

IG_CONTAINER_ATTEMPTS = 3


def graph_url(path: str, video: bool = False) -> str:
    host = "graph-video.facebook.com" if video else "graph.facebook.com"
    return f"https://{host}/{config.GRAPH_API_VERSION}/{path}"


def wait_for_instagram_media(container_id, access_token, max_retries=30, delay=10):
    """Чекає готовності контейнера. Повертає 'FINISHED' | 'ERROR' | 'TIMEOUT'."""
    url = graph_url(container_id)
    params = {"fields": "status_code,status", "access_token": access_token}
    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(url, params=params, timeout=15).json()
            status = (response.get("status_code") or "").upper()
            if status == "FINISHED":
                print("✅ Медіа успішно оброблено Instagram і готове до публікації!")
                return "FINISHED"
            if status == "ERROR":
                print(f"❌ Помилка обробки медіа на стороні Instagram: "
                      f"{response.get('status') or response}")
                return "ERROR"
            print(f"⏳ Instagram обробляє медіа (Статус: {status or 'IN_PROGRESS'}). "
                  f"Чекаємо {delay} сек... ({attempt}/{max_retries})")
        except Exception as e:
            print(f"⚠️ Помилка запиту статусу: {e}")
        if attempt < max_retries:
            time.sleep(delay)
    print("❌ Таймаут очікування обробки медіа в Instagram.")
    return "TIMEOUT"


def _create_ig_container(payload: dict, label: str) -> str | None:
    for attempt in range(3):
        try:
            res = requests.post(graph_url(f"{config.IG_USER_ID}/media"),
                                data=payload, timeout=60).json()
        except requests.exceptions.RequestException as e:
            print(f"⚠️ Мережева помилка контейнера {label}, спроба {attempt + 1}/3: {e}")
            res = {}
        if "id" in res:
            return res["id"]
        print(f"⚠️ Спроба {attempt + 1}/3 створення контейнера {label} невдала: {res}")
        if attempt < 2:
            time.sleep(5)
    return None


def publish_instagram(media_url, media_type, is_story=False, caption=""):
    """Публікує одне медіа в Instagram. Повертає (ig_id, error)."""
    print(f"📤 Відправка контенту в Instagram (ID: {config.IG_USER_ID})...")
    payload = {
        "access_token": config.META_ACCESS_TOKEN,
        "media_type": "STORIES" if is_story else ("REELS" if media_type == "video" else "IMAGE"),
    }
    if media_type == "video":
        payload["video_url"] = media_url
        if not is_story:
            payload["share_to_feed"] = "true"
    else:
        payload["image_url"] = media_url
    if not is_story and caption:
        payload["caption"] = caption

    max_retries = 30 if media_type == "video" else 10
    check_delay = 10 if media_type == "video" else 3

    last_error = "Instagram: контейнер не створено"
    for container_attempt in range(1, IG_CONTAINER_ATTEMPTS + 1):
        creation_id = _create_ig_container(payload, "Instagram")
        if not creation_id:
            last_error = "Instagram: не вдалося створити контейнер"
            break
        status = wait_for_instagram_media(
            creation_id, config.META_ACCESS_TOKEN,
            max_retries=max_retries, delay=check_delay)
        if status == "ERROR":
            last_error = "Instagram: помилка обробки медіа (ERROR)"
            if container_attempt < IG_CONTAINER_ATTEMPTS:
                print(f"↩️ Instagram ERROR: створюємо контейнер заново "
                      f"(спроба {container_attempt + 1}/{IG_CONTAINER_ATTEMPTS})...")
                time.sleep(10)
                continue
            break
        if status != "FINISHED":
            last_error = "Instagram: таймаут обробки медіа"
            break

        for attempt in range(6):
            try:
                pub_res = requests.post(
                    graph_url(f"{config.IG_USER_ID}/media_publish"),
                    data={"creation_id": creation_id,
                          "access_token": config.META_ACCESS_TOKEN},
                    timeout=60).json()
            except requests.exceptions.RequestException as e:
                print(f"⚠️ Мережева помилка media_publish, спроба {attempt + 1}/6: {e}")
                time.sleep(10)
                continue
            if "id" in pub_res:
                print(f"✅ [Instagram] Опубліковано! ID: {pub_res['id']}")
                return pub_res["id"], None
            err = pub_res.get("error") or {}
            if err.get("error_subcode") in (2207027, 2207006) or err.get("code") == 9007:
                print(f"⏳ Meta ще обробляє контейнер, спроба {attempt + 1}/6...")
                time.sleep(10)
                continue
            last_error = f"Instagram: помилка публікації: {pub_res}"
            break
        else:
            last_error = "Instagram: вичерпано спроби media_publish"
        break

    print(f"❌ {last_error}")
    return None, last_error


def _facebook_upload_photo(local_path: str, caption: str):
    """Бінарно публікує фото напряму у Facebook. Повертає (fb_id, error)."""
    last_error = "Facebook: фото не завантажено"
    for attempt in range(3):
        try:
            with open(local_path, 'rb') as f:
                res = requests.post(
                    graph_url(f"{config.FB_PAGE_ID}/photos"),
                    data={"caption": caption,
                          "access_token": config.META_ACCESS_TOKEN},
                    files={"source": (os.path.basename(local_path), f, "image/jpeg")},
                    timeout=120,
                ).json()
            fb_id = res.get("post_id") or res.get("id")
            if fb_id:
                return fb_id, None
            last_error = f"Facebook: помилка публікації фото: {res}"
            print(f"⚠️ Спроба {attempt + 1}/3 завантаження фото Facebook невдала: {res}")
        except requests.exceptions.RequestException as e:
            last_error = f"Facebook: мережева помилка фото: {e}"
            print(f"⚠️ Мережева помилка фото Facebook, спроба {attempt + 1}/3: {e}")
        if attempt < 2:
            time.sleep(5)
    return None, last_error


def _facebook_upload_video_resumable(local_path: str, caption: str):
    """Публікує відео у Facebook прямим resumable upload, без хостингу."""
    endpoint = graph_url(f"{config.FB_PAGE_ID}/videos", video=True)
    file_size = os.path.getsize(local_path)
    try:
        start = requests.post(endpoint, data={
            "upload_phase": "start", "file_size": file_size,
            "access_token": config.META_ACCESS_TOKEN,
        }, timeout=60).json()
    except requests.exceptions.RequestException as e:
        return None, f"Facebook: мережева помилка старту відео: {e}"
    if "upload_session_id" not in start or "video_id" not in start:
        return None, f"Facebook: не вдалося почати resumable upload: {start}"

    session_id = start["upload_session_id"]
    video_id = start["video_id"]
    start_offset = int(start.get("start_offset", 0))
    end_offset = int(start.get("end_offset", min(file_size, 4 * 1024 * 1024)))
    with open(local_path, 'rb') as f:
        while start_offset < file_size:
            if end_offset <= start_offset:
                end_offset = min(file_size, start_offset + 4 * 1024 * 1024)
            f.seek(start_offset)
            chunk = f.read(end_offset - start_offset)
            if not chunk:
                return None, "Facebook: порожній chunk під час resumable upload"
            try:
                transfer = requests.post(endpoint, data={
                    "upload_phase": "transfer", "upload_session_id": session_id,
                    "start_offset": start_offset,
                    "access_token": config.META_ACCESS_TOKEN,
                }, files={"video_file_chunk": (os.path.basename(local_path), chunk,
                                               "video/mp4")},
                    timeout=180).json()
            except requests.exceptions.RequestException as e:
                return None, f"Facebook: мережева помилка transfer відео: {e}"
            if "error" in transfer:
                return None, f"Facebook: помилка transfer відео: {transfer}"
            new_start = int(transfer.get("start_offset", end_offset))
            new_end = int(transfer.get("end_offset",
                                       min(file_size, new_start + 4 * 1024 * 1024)))
            if new_start <= start_offset and new_start < file_size:
                return None, f"Facebook: resumable upload не просунувся: {transfer}"
            start_offset, end_offset = new_start, new_end

    try:
        finish = requests.post(endpoint, data={
            "upload_phase": "finish", "upload_session_id": session_id,
            "description": caption, "access_token": config.META_ACCESS_TOKEN,
        }, timeout=120).json()
    except requests.exceptions.RequestException as e:
        return None, f"Facebook: мережева помилка finish відео: {e}"
    if finish.get("success") or "id" in finish or "post_id" in finish:
        return finish.get("post_id") or finish.get("id") or video_id, None
    return None, f"Facebook: помилка finish відео: {finish}"


def publish_facebook(local_file_path, media_type, caption=""):
    """Дублює пост на сторінку Facebook напряму з локального файла."""
    print("📤 Дублювання поста на Сторінку Facebook (пряме завантаження)...")
    if media_type == "video":
        fb_id, error = _facebook_upload_video_resumable(local_file_path, caption)
    else:
        fb_id, error = _facebook_upload_photo(local_file_path, caption)
    if fb_id:
        print(f"✅ [Facebook Page] Продубльовано! ID: {fb_id}")
    else:
        print(f"❌ [Facebook Page] {error}")
    return fb_id, error


def publish_to_meta_platforms(media_url, media_type, is_story=False, caption="",
                              local_file_path=None):
    """Instagram через тимчасовий URL; Facebook-пост напряму з локального файла.

    Повертає {"ig_id": ..., "fb_id": ..., "errors": [...]}. Сторіс у Facebook
    через API не публікуються (як і раніше).
    """
    if not config.IG_USER_ID or not config.FB_PAGE_ID or not config.META_ACCESS_TOKEN:
        raise ValueError("❌ Відсутні обов'язкові змінні оточення: "
                         "IG_USER_ID, FB_PAGE_ID або META_ACCESS_TOKEN!")

    result = {"ig_id": None, "fb_id": None, "errors": []}
    result["ig_id"], ig_error = publish_instagram(
        media_url, media_type, is_story=is_story, caption=caption)
    if ig_error:
        result["errors"].append(ig_error)

    if is_story:
        print("ℹ️ [Facebook] Публікація Сторіз через API пропускається.")
    elif local_file_path and os.path.exists(local_file_path):
        result["fb_id"], fb_error = publish_facebook(
            local_file_path, media_type, caption=caption)
        if fb_error:
            result["errors"].append(fb_error)
    else:
        result["errors"].append("Facebook: немає локального файла для прямого завантаження")
    return result
