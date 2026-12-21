"""
================================================================================
🏛️ АРХІТЕКТУРА СИСТЕМИ ПУБЛІКАЦІЇ КОНТЕНТУ META (Facebook & Instagram)
================================================================================

Даний проєкт призначений для автоматизованого публікування меблевого контенту 
з Google Drive / Google Sheets у мережі Facebook та Instagram через Meta Graph API.

📦 СТРУКТУРА ТА ВЗАЄМОДІЯ МОДУЛІВ:

 1. publish_meta_post.py (ГОЛОВНИЙ ОРКЕСТРАТОР)
    - Зчитує параметри запуску (режим fb_post / ig_post, назву вкладки).
    - Формує чергу публікацій з огляду на найменші лічильники запусків.
    - Керує циклом обробки медіа, викликами ШІ-генератора та публікацією у Meta Graph API.
    - Забезпечує ретраї (повторні спроби) при тимчасових збоях мережі та очищення файлів.

 2. service_manager_meta_post.py (ЗОВНІШНІ СЕРВІСИ ТА ШІ)
    - Взаємодіє з Google Drive (скачування) та Google Sheets (читання/запис лічильників і мов).
    - Для Instagram кладе тимчасові файли в GitHub-staging, резерви — безкоштовні хостинги.
    - Генерує креативні підписи через новий офіційний SDK google-genai (Gemini AI).

 3. media_processor_meta_post.py (ОБРОБКА МЕДІА ТА ФОРМАТУВАННЯ)
    - Нормалізує зображення (конвертація HEIC/PNG/WEBP у JPEG, RGB-режим).
    - Калібрує геометрію: додає естетичні ЧОРНІ поля (0, 0, 0) для недопустимих пропорцій.
    - Витягує кадр з відео через FFmpeg для візуального аналізу ШІ.
    - Генерує базований на брендах заголовок поста.

 4. config_meta_post.py (КОНФІГУРАЦІЯ ТА ЛОКАЛІЗАЦІЯ)
    - Централізоване сховище ключів оточення (ENV), ID таблиць та форматів.
    - Словники локалізації (UK, EN, DE) та база брендів/виробників (COMPANIES_DB).

================================================================================
"""

import os
import sys
import json
import time
import re
import requests

# Імпорт модулів проєкту
import config_meta_post as config
import media_cache_meta_post as media_cache
import media_processor_meta_post as media_processor
import service_manager_meta_post as service_manager


def sanitize_filename(filename: str) -> str:
    """Замінює кирилицю, пробіли та спецсимволи на дефіси для безпеки FFmpeg/PIL та Meta API."""
    name, ext = os.path.splitext(filename)
    sanitized_name = re.sub(r'[^a-zA-Z0-9_\-]', '-', name)
    sanitized_name = re.sub(r'-+', '-', sanitized_name).strip('-')
    if not sanitized_name:
        sanitized_name = f"media_{int(time.time())}"
    return f"{sanitized_name}{ext.lower()}"


def graph_url(path: str, video: bool = False) -> str:
    host = "graph-video.facebook.com" if video else "graph.facebook.com"
    return f"https://{host}/{config.GRAPH_API_VERSION}/{path}"


def wait_for_meta_container(container_id: str, access_token: str) -> bool:
    """Очікує завершення обробки контейнера Instagram у Meta."""
    check_url = graph_url(container_id)
    params = {"fields": "status_code,status", "access_token": access_token}
    for _ in range(30):
        try:
            r = requests.get(check_url, params=params, timeout=15).json()
            if "error" in r:
                print(f"❌ Помилка перевірки контейнера Meta: {r['error']}")
                return False
            status = r.get("status_code", "").upper()
            if status == "FINISHED":
                print("✅ Контейнер успішно скомпіровано Meta.")
                return True
            if status == "ERROR":
                print(f"❌ Помилка обробки контейнера Meta: {r.get('status')}")
                return False
            print(f"⏳ Очікування готовності контейнера... Статус: {status or 'IN_PROGRESS'}")
        except Exception as e:
            print(f"⚠️ Помилка перевірки статусу: {e}")
        time.sleep(10)
    return False


def clean_up_local_files(files: list):
    """Видаляє тимчасові локальні файли без повторів; cache ніколи не стирає."""
    for f in set(files):
        if f and media_cache.is_cache_path(f):
            continue
        if f and os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                pass


def _facebook_upload_photo(local_path: str) -> str | None:
    """Бінарно завантажує неопубліковане фото напряму у Facebook."""
    for attempt in range(3):
        try:
            with open(local_path, 'rb') as f:
                res = requests.post(
                    graph_url(f"{config.FB_PAGE_ID}/photos"),
                    data={"published": "false", "access_token": config.META_ACCESS_TOKEN},
                    files={"source": (os.path.basename(local_path), f, "image/jpeg")},
                    timeout=120,
                ).json()
            if "id" in res:
                return res["id"]
            print(f"⚠️ Спроба {attempt + 1}/3 завантаження фото Facebook невдала: {res}")
        except requests.exceptions.RequestException as e:
            print(f"⚠️ Мережева помилка фото Facebook, спроба {attempt + 1}/3: {e}")
        if attempt < 2:
            time.sleep(5)
    return None


def _facebook_upload_video_resumable(local_path: str, full_caption: str) -> dict:
    """Публікує одне відео у Facebook прямим resumable upload, без хостингу."""
    endpoint = graph_url(f"{config.FB_PAGE_ID}/videos", video=True)
    file_size = os.path.getsize(local_path)
    start = requests.post(endpoint, data={
        "upload_phase": "start", "file_size": file_size,
        "access_token": config.META_ACCESS_TOKEN,
    }, timeout=60).json()
    if "upload_session_id" not in start or "video_id" not in start:
        return {"error": {"message": f"Не вдалося почати resumable upload Facebook: {start}"}}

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
                return {"error": {"message": "Порожній chunk під час resumable upload Facebook"}}
            transfer = requests.post(endpoint, data={
                "upload_phase": "transfer", "upload_session_id": session_id,
                "start_offset": start_offset, "access_token": config.META_ACCESS_TOKEN,
            }, files={"video_file_chunk": (os.path.basename(local_path), chunk, "video/mp4")},
                timeout=180).json()
            if "error" in transfer:
                return transfer
            new_start = int(transfer.get("start_offset", end_offset))
            new_end = int(transfer.get("end_offset", min(file_size, new_start + 4 * 1024 * 1024)))
            if new_start <= start_offset and new_start < file_size:
                return {"error": {"message": f"Facebook resumable upload не просунувся: {transfer}"}}
            start_offset, end_offset = new_start, new_end

    finish = requests.post(endpoint, data={
        "upload_phase": "finish", "upload_session_id": session_id,
        "description": full_caption, "access_token": config.META_ACCESS_TOKEN,
    }, timeout=120).json()
    if finish.get("success") or "id" in finish or "post_id" in finish:
        return {"id": finish.get("id", video_id), "post_id": finish.get("post_id", video_id),
                "success": True}
    return finish


def publish_to_facebook(media_items: list, full_caption: str) -> dict:
    """Facebook без стороннього хостингу: фото бінарно, одне відео resumable.

    Змішана група фото+відео або кілька відео не публікуються частково:
    головний потік відхиляє таку групу гучно ще до публікації.
    """
    videos = [x for x in media_items if x["is_video"]]
    photos = [x for x in media_items if not x["is_video"]]
    if videos and photos:
        print("❌ Facebook не підтримує один feed-пост зі змішаними фото й відео в цій системі.")
        sys.exit(1)
    if len(videos) > 1:
        print("❌ Facebook: у групі більше одного відео; часткова публікація заборонена.")
        sys.exit(1)
    if videos:
        print("🎬 Пряма resumable публікація відео у Facebook...")
        return _facebook_upload_video_resumable(videos[0]["local_path"], full_caption)

    print(f"🖼️ Пряме бінарне завантаження фото у Facebook ({len(photos)} шт.)...")
    attached_media = []
    for item in photos:
        photo_id = _facebook_upload_photo(item["local_path"])
        if not photo_id:
            print(f"❌ Не вдалося завантажити фото Facebook: {item['local_path']}")
            sys.exit(1)
        attached_media.append(photo_id)

    payload = {"message": full_caption, "access_token": config.META_ACCESS_TOKEN}
    for idx, photo_id in enumerate(attached_media):
        payload[f"attached_media[{idx}]"] = json.dumps({"media_fbid": photo_id})
    return requests.post(graph_url(f"{config.FB_PAGE_ID}/feed"), data=payload, timeout=60).json()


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


def publish_to_instagram(uploaded_media: list, full_caption: str) -> dict:
    """Публікує карусель, Reels або одне фото в Instagram."""
    if len(uploaded_media) > 1:
        print(f"🗂️ Створення каруселі Instagram з {len(uploaded_media)} елементів...")
        container_ids = []
        for item in uploaded_media:
            payload = {
                "video_url" if item["is_video"] else "image_url": item["url"],
                "is_carousel_item": "true",
                "access_token": config.META_ACCESS_TOKEN,
            }
            if item["is_video"]:
                payload["media_type"] = "VIDEO"
            item_id = _create_ig_container(payload, "елемента каруселі")
            if not item_id or not wait_for_meta_container(item_id, config.META_ACCESS_TOKEN):
                print(f"❌ Контейнер каруселі не готовий: {item['url']}")
                sys.exit(1)
            container_ids.append(item_id)
        creation_id = _create_ig_container({
            "media_type": "CAROUSEL", "children": ",".join(container_ids),
            "caption": full_caption, "access_token": config.META_ACCESS_TOKEN,
        }, "каруселі")
    else:
        item = uploaded_media[0]
        payload = {
            "video_url" if item["is_video"] else "image_url": item["url"],
            "caption": full_caption, "access_token": config.META_ACCESS_TOKEN,
        }
        if item["is_video"]:
            payload["media_type"] = "REELS"
            payload["share_to_feed"] = "true"
        creation_id = _create_ig_container(payload, "одиничного поста")

    if not creation_id or not wait_for_meta_container(creation_id, config.META_ACCESS_TOKEN):
        print("❌ Контейнер Instagram не готовий до публікації.")
        sys.exit(1)

    print("🚀 Фінальна публікація контейнера в Instagram...")
    for attempt in range(6):
        pub_res = requests.post(graph_url(f"{config.IG_USER_ID}/media_publish"), data={
            "creation_id": creation_id, "access_token": config.META_ACCESS_TOKEN,
        }, timeout=60).json()
        if "error" in pub_res:
            err = pub_res["error"]
            if err.get("error_subcode") in (2207027, 2207006) or err.get("code") == 9007:
                print(f"⏳ Meta ще обробляє контейнер, спроба {attempt + 1}/6...")
                time.sleep(10)
                continue
        return pub_res
    return {"error": {"message": "Вичерпано спроби media_publish Instagram"}}


def new_media_stats() -> dict:
    return {
        "cache_hits": 0, "cache_misses": 0, "cache_bypassed": 0,
        "dedup_drive_id": 0, "dedup_content": 0,
        "downloads": 0, "processed": 0, "compliant_fast_path": 0,
        "frames_extracted": 0, "saved_processing": 0,
    }


def prepare_media_items(selected_group_items: list, drive, local_files: list,
                        stats: dict) -> tuple[list, list]:
    """Готує медіа без повторної обробки в межах запуску й між запусками.

    Той самий Drive ID або той самий вміст обробляється/кадрується один раз,
    але кожен рядок групи лишається окремим елементом поста. Cross-run cache
    hit не скачує оригінал. Без повної Drive metadata cache не використовується.
    """
    os.makedirs('temp_mebli', exist_ok=True)
    try:
        os.makedirs(media_cache.cache_root(), exist_ok=True)
    except OSError as e:
        print(f"⚠️ Processed-media cache каталог недоступний: {e}")
    media_items, ai_analysis_images = [], []
    by_drive_id, by_metadata_content, by_content_hash = {}, {}, {}

    def append_prepared(template: dict, source_name: str):
        media_items.append({
            "local_path": template["local_path"],
            "is_video": template["is_video"],
            "mime_type": template["mime_type"],
            "source_name": source_name,
        })
        ai_path = template.get("frame_path") if template["is_video"] else template["local_path"]
        if ai_path and ai_path not in ai_analysis_images:
            ai_analysis_images.append(ai_path)

    def register(template: dict, file_id: str, metadata_key=None, content_hash=None):
        by_drive_id[file_id] = template
        if metadata_key:
            by_metadata_content[metadata_key] = template
        if content_hash:
            by_content_hash[content_hash] = template

    for index, item in enumerate(selected_group_items):
        f_id, f_name = item["data"][0], item["data"][1]
        is_video = f_name.lower().endswith(('.mp4', '.mov', '.avi'))
        mime_type = "video/mp4" if is_video else "image/jpeg"

        if f_id in by_drive_id:
            stats["dedup_drive_id"] += 1
            stats["saved_processing"] += 1
            print(f"♻️ Media dedup: той самий Drive ID уже підготовлено, повторно не обробляємо: {f_name}")
            append_prepared(by_drive_id[f_id], f_name)
            continue

        metadata = None
        try:
            metadata = service_manager.get_drive_file_metadata(drive, f_id)
        except Exception as e:
            print(f"⚠️ Drive metadata недоступна для {f_name}; processed-media cache пропущено: {e}")
        fingerprint = media_cache.source_fingerprint(f_id, metadata)
        metadata_key = None
        if fingerprint:
            metadata_key = (fingerprint["md5_checksum"], fingerprint["size"])
            if metadata_key in by_metadata_content:
                stats["dedup_content"] += 1
                stats["saved_processing"] += 1
                print(f"♻️ Media dedup: той самий вміст за Drive metadata, повторно не обробляємо: {f_name}")
                template = by_metadata_content[metadata_key]
                register(template, f_id, metadata_key)
                append_prepared(template, f_name)
                continue
            cached = media_cache.lookup(fingerprint, is_video)
            if cached:
                stats["cache_hits"] += 1
                stats["saved_processing"] += 1
                print(f"♻️ Media cache hit: без скачування й обробки: {f_name}")
                template = {
                    "local_path": cached["media_path"], "is_video": is_video,
                    "mime_type": mime_type, "frame_path": cached.get("frame_path"),
                }
                register(template, f_id, metadata_key)
                append_prepared(template, f_name)
                continue
            stats["cache_misses"] += 1
            print(f"🗄️ Media cache miss: готуємо й кладемо в cache: {f_name}")
        else:
            stats["cache_bypassed"] += 1
            print(f"🗄️ Media cache bypass: неповна Drive metadata, stale reuse заборонено: {f_name}")

        safe_local_name = sanitize_filename(f"{index}_{f_id[:8]}_{f_name}")
        local_path = os.path.join('temp_mebli', safe_local_name)
        print(f"📥 Завантаження з Drive: {f_name} -> {safe_local_name}...")
        try:
            service_manager.download_file_from_drive(drive, f_id, local_path)
        except Exception as e:
            raise RuntimeError(f"КРИТИЧНА ПОМИЛКА скачування '{f_name}': {e}") from e
        stats["downloads"] += 1

        downloaded_md5, content_hash = media_cache.file_hashes(local_path)
        if content_hash in by_content_hash:
            stats["dedup_content"] += 1
            stats["saved_processing"] += 1
            print(f"♻️ Media dedup: той самий вміст за hash, повторно не обробляємо: {f_name}")
            try:
                os.remove(local_path)
            except OSError:
                local_files.append(local_path)
            template = by_content_hash[content_hash]
            register(template, f_id, metadata_key, content_hash)
            append_prepared(template, f_name)
            continue

        local_files.append(local_path)
        try:
            optimized_path = media_processor.optimize_media_geometry(
                local_path, safe_local_name, mime_type)
        except Exception as e:
            raise RuntimeError(f"КРИТИЧНА ПОМИЛКА обробки медіа '{f_name}': {e}") from e
        if optimized_path == local_path:
            stats["compliant_fast_path"] += 1
            stats["saved_processing"] += 1
        else:
            stats["processed"] += 1
            local_files.append(optimized_path)

        frame_path = None
        if is_video:
            frame_candidate = os.path.join('temp_mebli', f"frame_{content_hash[:16]}.jpg")
            extracted = media_processor.extract_video_frame(optimized_path, frame_candidate)
            if extracted and os.path.exists(extracted):
                frame_path = extracted
                stats["frames_extracted"] += 1
                local_files.append(extracted)

        template = {
            "local_path": optimized_path, "is_video": is_video,
            "mime_type": mime_type, "frame_path": frame_path,
        }
        if fingerprint:
            if downloaded_md5 != fingerprint["md5_checksum"] or os.path.getsize(local_path) != fingerprint["size"]:
                print(f"⚠️ Drive metadata змінилася під час скачування {f_name}; у cache не кладемо.")
            else:
                cached = media_cache.store(fingerprint, optimized_path, frame_path, is_video)
                if cached:
                    template = {
                        "local_path": cached["media_path"], "is_video": is_video,
                        "mime_type": mime_type, "frame_path": cached.get("frame_path"),
                    }
                    print(f"🗄️ Media cache store: готове медіа збережено для наступних запусків: {f_name}")
        register(template, f_id, metadata_key, content_hash)
        append_prepared(template, f_name)

    print("MEDIA_CACHE " + json.dumps(stats, ensure_ascii=False, sort_keys=True))
    return media_items, ai_analysis_images


def main():
    if len(sys.argv) < 3:
        print("💡 Необхідно передати параметри. Запуск: python main.py <mode> <tab_name>")
        sys.exit(1)

    mode = sys.argv[1].lower()
    forced_tab = sys.argv[2]
    current_tab = forced_tab if forced_tab else config.TAB_NAME

    print(f"📊 [Режим: {mode.upper()}] Зчитування реєстру '{current_tab}'...")
    drive, sheets = service_manager.get_services()

    res = sheets.spreadsheets().values().get(
        spreadsheetId=config.SPREADSHEET_ID, range=f"'{current_tab}'!A2:I"
    ).execute()
    rows = res.get('values', [])
    if not rows:
        print("ℹ️️ Реєстр порожній.")
        return

    col_idx, col_letter = (3, "D") if mode == "ig_post" else ((5, "F") if mode == "fb_post" else (None, None))
    if col_idx is None:
        print(f"❌ Невідомий режим публікації: {mode}")
        sys.exit(1)

    valid_rows = []
    for i, r in enumerate(rows):
        if len(r) >= 3 and r[2].lower() != "temporary":
            try:
                val = r[col_idx] if len(r) > col_idx and r[col_idx] else "0"
                valid_rows.append({"row_idx": i + 2, "data": r, "counter": int(val)})
            except ValueError:
                continue

    if not valid_rows:
        print("ℹ️ Немає валідних рядків для обробки.")
        return

    # Групування за проектом / типом
    min_counter = min(item["counter"] for item in valid_rows)
    min_pool = [item for item in valid_rows if item["counter"] == min_counter]

    groups = {}
    for item in min_pool:
        data = item["data"]
        group_loc_json = data[8] if len(data) > 8 else (data[7] if len(data) > 7 else "")
        group_key = (data[2], data[6] if len(data) > 6 else "", group_loc_json)
        groups.setdefault(group_key, []).append(item)

    first_key = list(groups.keys())[0]
    selected_group_items = groups[first_key][:4]
    category_name, target_date, target_loc = first_key
    print(f"📂 Обрано групу: {category_name} (Файлів у пулі: {len(selected_group_items)})")

    # Управління мовою
    target_lang_cell = "'⚙️ Налаштування Папок'!F2" if mode == "fb_post" else "'⚙️ Налаштування Папок'!G2"
    lang_value = service_manager.read_current_language(sheets, target_lang_cell)
    
    lang_idx, lang_flag, next_lang_value = (
        (1, "🇬🇧", "DE") if lang_value == "EN" else (
        (2, "🇩🇪", "UK") if lang_value == "DE" else 
        (0, "🇺🇦", "EN"))
    )
    print(f"🌐 Поточна мова: {lang_value} (Індекс: {lang_idx}, Прапор: {lang_flag}). Наступна: {next_lang_value}")

    media_stats = new_media_stats()
    result_summary = {
        "mode": mode, "group": category_name, "date": target_date,
        "lang": lang_value, "files": len(selected_group_items),
        # Поки медіа нікуди не завантажено, чесний provider — none, не pending.
        "provider": "facebook-direct" if mode == "fb_post" else "none",
        "gemini_model": None, "post_id": None, "status": "started",
        "media_cache": media_stats,
    }

    def fail_before_publish(status: str, message: str):
        """Гучне падіння до публікації з чесним RESULT, а не status=started."""
        result_summary["status"] = status
        result_summary["provider"] = "none"
        print(message)
        print("RESULT " + json.dumps(result_summary, ensure_ascii=False, sort_keys=True))
        sys.exit(1)

    # Валідація розширень
    for item in selected_group_items:
        f_name = item["data"][1]
        if not f_name.lower().endswith(config.VALID_MEDIA_EXTENSIONS):
            fail_before_publish(
                "validation-error",
                f"❌ КРИТИЧНА ПОМИЛКА: Файл '{f_name}' має непідтримуваний формат!")

    # Facebook не вміє один feed-пост зі змішаними фото+відео через attached_media.
    # Така група має впасти гучно до будь-якої публікації, а не втратити файли мовчки.
    group_is_video = [item["data"][1].lower().endswith(('.mp4', '.mov', '.avi'))
                      for item in selected_group_items]
    if mode == "fb_post" and any(group_is_video) and not all(group_is_video):
        fail_before_publish(
            "validation-error",
            "❌ КРИТИЧНА ПОМИЛКА: змішана група фото+відео для Facebook. "
            "Групу не пропускаємо; потрібен ручний розбір реєстру/групи.")
    if mode == "fb_post" and sum(group_is_video) > 1:
        fail_before_publish(
            "validation-error",
            "❌ КРИТИЧНА ПОМИЛКА: у Facebook-групі більше одного відео. "
            "Групу не пропускаємо; потрібен ручний розбір реєстру/групи.")
    if mode == "fb_post" and not config.FB_PAGE_ID:
        fail_before_publish("config-error", "❌ Відсутній FB_PAGE_ID!")
    if mode == "ig_post" and not config.IG_USER_ID:
        fail_before_publish("config-error", "❌ Відсутній IG_USER_ID!")

    os.makedirs('temp_mebli', exist_ok=True)
    local_files, media_items, uploaded_media, ai_analysis_images = [], [], [], []
    try:
        try:
            media_items, ai_analysis_images = prepare_media_items(
                selected_group_items, drive, local_files, media_stats)
        except Exception as e:
            result_summary["status"] = "media-preparation-error"
            result_summary["provider"] = "none"
            print(f"❌ {e}")
            sys.exit(1)

        # Опис генеруємо до тимчасового хостингу, щоб TTL URL не згорав.
        try:
            header_text = media_processor.get_manufacturer_header(
                category_name, target_date, lang_idx, mode, target_loc)
            ai_text = service_manager.generate_multimodal_caption(
                ai_analysis_images, category_name, target_date, lang_idx)
        except Exception as e:
            result_summary["status"] = "caption-error"
            result_summary["provider"] = "none"
            print(f"❌ КРИТИЧНА ПОМИЛКА генерації опису: {e}")
            sys.exit(1)
        result_summary["gemini_model"] = (
            service_manager.LAST_CAPTION_MODEL or service_manager.LAST_CAPTION_PROVIDER)
        full_caption = f"{lang_flag} {header_text}{ai_text}"

        if mode == "fb_post":
            res = publish_to_facebook(media_items, full_caption)
        else:
            try:
                uploaded_media = service_manager.upload_media_for_instagram(
                    [x["local_path"] for x in media_items])
            except Exception as e:
                # До Meta не дійшли: RESULT має прямо казати hosting-error/none,
                # а не лишатися started/pending, як у тесті #2158.
                result_summary["status"] = "hosting-error"
                result_summary["provider"] = "none"
                print(f"❌ КРИТИЧНА ПОМИЛКА тимчасового хостингу Instagram: {e}")
                sys.exit(1)
            result_summary["provider"] = ",".join(
                sorted({x.get("provider", "unknown") for x in uploaded_media}))
            res = publish_to_instagram(uploaded_media, full_caption)

        if res and ("id" in res or "post_id" in res):
            post_id = res.get('post_id', res.get('id'))
            result_summary["post_id"] = post_id
            print(f"✅ Успішно опубліковано! ID: {post_id}")
            try:
                service_manager.update_sheets_registry_and_lang(
                    sheets, selected_group_items, current_tab, col_letter,
                    target_lang_cell, next_lang_value)
            except Exception as e:
                # Без нової колонки post_id у реєстрі повна ідемпотентність неможлива.
                # Падіння тут навмисне гучне: пост уже є, лічильники треба звірити вручну.
                result_summary["status"] = "published-registry-update-failed"
                print(f"❌ КРИТИЧНА ПОМИЛКА реєстру після публікації post_id={post_id}: {e}")
                sys.exit(1)
            result_summary["status"] = "published"
        else:
            result_summary["status"] = "meta-error"
            print(f"❌ КРИТИЧНА ПОМИЛКА Meta API: {res}")
            sys.exit(1)
    except SystemExit:
        # publish_to_facebook/publish_to_instagram теж падають sys.exit(1)
        # (фото не завантажилося, контейнер не готовий). Якщо статус ще не
        # виставлений конкретним етапом, це помилка Meta, а не started.
        if result_summary["status"] == "started":
            result_summary["status"] = "meta-error"
        raise
    except Exception as e:
        if result_summary["status"] == "started":
            result_summary["status"] = "meta-error"
        print(f"❌ КРИТИЧНА ПОМИЛКА публікації: {e}")
        sys.exit(1)
    finally:
        if uploaded_media:
            service_manager.cleanup_uploaded_media(uploaded_media)
        clean_up_local_files(local_files)
        print("RESULT " + json.dumps(result_summary, ensure_ascii=False, sort_keys=True))

    print("🎯 Скрипт успішно завершив роботу.")

if __name__ == "__main__":
    main()
