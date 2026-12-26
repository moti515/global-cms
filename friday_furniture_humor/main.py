"""Головний оркестратор публікації «Меблевий гумор» / «П'ятниця».

Потік одного запуску:
 1. Вибір файла з реєстру Google Sheets: найменший лічильник режиму
    (post — колонка D, story — колонка E); для «П'ятниці» серед мінімуму
    пріоритет календарній категорії дня (свята/сезони/день тижня).
 2. Processed-media cache: якщо готове медіа цього файла+режиму вже є в
    Actions cache — без завантаження з Drive і без повторної обробки.
    Інакше: завантаження з Drive (повтори), нормалізація, запис у cache.
 3. Пост: тримовний підпис Gemini (кадр відео або саме фото) — до
    завантаження медіа на хостинг.
 4. Instagram: тимчасовий URL каскадом hosting.py (GitHub-staging →
    Cloudinary → Litterbox → ImageKit → ImgBB), усі частини одним батчем.
    Facebook-пост: напряму з локального файла, без хостингу.
 5. Cleanup тимчасових URL у finally; локальні файли прибираються, cache
    ніколи не стирається.
 6. Лічильник у реєстрі зростає лише якщо хоч щось реально опублікувалося
    (інакше повторний запуск продублював би успішну частину). Якщо якась
    частина/платформа впала — запуск завершується sys.exit(1) гучно, з
    рядком RESULT у лозі, щоб помилка була одразу видна в email Actions.

Непідтримуваний формат/документ: запис на службовий аркуш і sys.exit(1).
Раніше скрипт тихо завершувався з кодом 0 і лічильник не рухався, тож той
самий файл обирався знову і знову, а запуски виглядали успішними.
"""

import os
import sys
import time

import gemini_models
import media_cache
from ai_generator import get_active_rules_ordered, generate_multimodal_caption, fallback_caption
from config import (
    SPREADSHEET_ID, VALID_MEDIA_EXTENSIONS, DOCUMENT_EXTENSIONS, TEMP_MEDIA_DIR
)
from google_services import (
    get_services, log_unsupported_to_service, get_valid_rows_from_sheet,
    update_sheet_counter, download_file_from_drive, get_drive_file_metadata
)
from hosting import upload_media_for_instagram, cleanup_uploaded_media
from media_processor import convert_and_format_media, extract_frame_from_video
from meta_publisher import publish_to_meta_platforms


def download_file_with_retry(drive, file_id, local_path, max_retries=3, initial_delay=3):
    """Завантаження файлу з Google Drive із повторними спробами."""
    for attempt in range(1, max_retries + 1):
        try:
            download_file_from_drive(drive, file_id, local_path)
            return True
        except Exception as e:
            print(f"⚠️ Спроба {attempt}/{max_retries} завантажити файл з Google Drive не вдалася: {e}")
            if attempt < max_retries:
                delay = initial_delay * (2 ** (attempt - 1))
                print(f"⏳ Чекаємо {delay} сек. перед повторною спробою...")
                time.sleep(delay)
            else:
                print("❌ Вичерпано всі спроби завантаження з Google Drive.")
                raise


def _cleanup_local(paths):
    """Прибирає тимчасові локальні файли; cache ніколи не стирає."""
    for path in set(paths):
        if path and not media_cache.is_cache_path(path) and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def main():
    if len(sys.argv) < 3:
        print("❌ Помилка: Відсутні обов'язкові аргументи.")
        print("\n📋 ПРАВИЛЬНИЙ ФОРМАТ ЗАПУСКУ:")
        print("  python main.py [mode] \"[sheet_name]\"")
        print("\n💡 Доступні режими [mode]:")
        print("  post  - публікація згенерованого поста у стрічку")
        print("  story - оптимізація та публікація у Сторіс")
        try:
            _, sheets = get_services()
            spreadsheet = sheets.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()
            available_sheets = [
                f'"{sheet["properties"]["title"]}"'
                for sheet in spreadsheet.get('sheets', [])
                if "налаштування" not in sheet["properties"]["title"].lower()
            ]
            if available_sheets:
                print("\n📁 Можливі назви аркушів [sheet_name]:")
                print(f"  {', '.join(available_sheets)}")
        except Exception:
            pass
        sys.exit(1)

    mode = sys.argv[1].lower()
    tab_name = sys.argv[2]
    if mode not in ('post', 'story'):
        print(f"❌ Невідомий режим: {mode}. Доступні: post, story.")
        sys.exit(1)
    counter_col_idx = 3 if mode == 'post' else 4

    drive, sheets = get_services()
    valid_rows = get_valid_rows_from_sheet(sheets, tab_name, counter_col_idx)

    if not valid_rows:
        print(f"ℹ️ Немає валідних рядків для обробки на аркуші '{tab_name}'.")
        return

    min_count = min(r["data"][counter_col_idx] for r in valid_rows)
    min_pool = [r for r in valid_rows if r["data"][counter_col_idx] == min_count]

    selected_item = None
    if "мебл" in tab_name.lower():
        selected_item = min_pool[0]
        print("🪑 Режим Меблів: обрано перший файл із мінімальною кількістю публікацій.")
    else:
        active_categories = get_active_rules_ordered()
        for category in active_categories:
            match_files = [item for item in min_pool if item["data"][2] == category]
            if match_files:
                selected_item = match_files[0]
                print(f"📅 Режим Календаря: знайдено збіг за категорією '{category}'")
                break
        if not selected_item:
            selected_item = min_pool[0]

    file_id = selected_item["data"][0]
    orig_name = selected_item["data"][1]
    category_name = selected_item["data"][2]
    row_line = selected_item["row_idx"]
    print(f"🎯 Обрано: {orig_name} (категорія: {category_name}, рядок {row_line}, "
          f"лічильник {mode}: {selected_item['data'][counter_col_idx]})")

    lower_name = orig_name.lower()
    if lower_name.endswith(DOCUMENT_EXTENSIONS):
        print(f"📄 Знайдено документ/книгу ({orig_name}).")
        log_unsupported_to_service(
            sheets, category_name, orig_name,
            reason="Знайдено текстовий документ/книгу (PDF/DOC)")
        print("❌ Документ не публікується і блокує чергу: прибери його з папки "
              "або реєстру. Запуск завершується гучно.")
        sys.exit(1)

    if not lower_name.endswith(VALID_MEDIA_EXTENSIONS):
        print(f"❌ Невідомий формат файлу: {orig_name}.")
        log_unsupported_to_service(
            sheets, category_name, orig_name, reason="Непідтримуваний формат медіа")
        print("❌ Непідтримуваний формат блокує чергу: прибери файл з папки "
              "або реєстру. Запуск завершується гучно.")
        sys.exit(1)

    is_video = lower_name.endswith(('.mp4', '.gif'))
    mime_type = "video/mp4" if is_video else "image/jpeg"
    os.makedirs(TEMP_MEDIA_DIR, exist_ok=True)
    local_files = []

    # --- Готове медіа: cache або завантаження+обробка ---
    metadata = get_drive_file_metadata(drive, file_id)
    fingerprint = media_cache.source_fingerprint(file_id, metadata, mode)
    cached = media_cache.lookup(fingerprint, is_video)
    if cached:
        files_to_publish = cached["media_paths"]
        frame_path = cached["frame_path"]
        cache_status = "hit"
        print(f"♻️ Processed-media cache hit: {len(files_to_publish)} файл(ів) "
              "без завантаження з Drive і повторної обробки.")
    else:
        cache_status = "miss" if fingerprint else "bypass"
        local_path = os.path.join(TEMP_MEDIA_DIR, orig_name)
        local_files.append(local_path)
        try:
            download_file_with_retry(drive, file_id, local_path)
        except Exception as e:
            print(f"❌ Помилка завантаження файлу з Google Drive: {e}")
            _cleanup_local(local_files)
            sys.exit(1)
        try:
            files_to_publish, mime_type = convert_and_format_media(
                local_path, orig_name, mode)
        except Exception as e:
            print(f"❌ Помилка обробки медіа: {e}")
            _cleanup_local(local_files)
            sys.exit(1)
        local_files.extend(files_to_publish)

        frame_path = None
        if mode == 'post' and mime_type == "video/mp4":
            frame_path = extract_frame_from_video(files_to_publish[0])
            if frame_path:
                local_files.append(frame_path)

        stored = media_cache.store(fingerprint, files_to_publish, frame_path, is_video)
        if stored:
            # Далі публікуємо з cache-копій: локальні тимчасові можна прибрати.
            files_to_publish = stored["media_paths"]
            frame_path = stored["frame_path"]
            print("💾 Готове медіа збережено у processed-media cache.")

    # --- Підпис (лише пости), до завантаження на хостинг ---
    caption_text = ""
    if mode == 'post':
        analysis_image = frame_path if mime_type == "video/mp4" else files_to_publish[0]
        if analysis_image and os.path.exists(analysis_image):
            print("👁️ ШІ аналізує візуальний вміст файлу...")
            caption_text = generate_multimodal_caption(
                analysis_image, category_name, tab_name)
        else:
            print("⚠️ Немає кадру для аналізу Gemini, використовуємо резервний підпис.")
            gemini_models.LAST_CAPTION_PROVIDER = 'fallback-no-frame'
            caption_text = fallback_caption(tab_name)

    # --- Тимчасовий хостинг для Instagram: усі частини одним батчем ---
    uploaded = []
    results = []
    errors = []
    try:
        try:
            uploaded = upload_media_for_instagram(files_to_publish)
        except Exception as e:
            print(f"❌ Жоден хостинг не прийняв медіа: {e}")
            errors.append(f"hosting: {e}")
            uploaded = []

        for idx, current_file in enumerate(files_to_publish):
            part_info = (f" (Частина {idx + 1}/{len(files_to_publish)})"
                         if len(files_to_publish) > 1 else "")
            if idx >= len(uploaded):
                errors.append(f"частина {idx + 1}: немає тимчасового URL")
                continue
            print(f"🚀 Початок публікації файлу{part_info}: {current_file}")
            try:
                result = publish_to_meta_platforms(
                    uploaded[idx]["url"],
                    "video" if mime_type == "video/mp4" else "image",
                    is_story=(mode == 'story'),
                    caption=caption_text,
                    local_file_path=current_file,
                )
            except Exception as e:
                result = {"ig_id": None, "fb_id": None, "errors": [str(e)]}
                print(f"❌ Критична помилка під час публікації{part_info}: {e}")
            results.append(result)
            errors.extend(result["errors"])
            if len(files_to_publish) > 1 and idx < len(files_to_publish) - 1:
                print("⏳ Очікуємо 6 секунд перед надсиланням наступної частини...")
                time.sleep(6)
    finally:
        if uploaded:
            cleanup_uploaded_media(uploaded)
        _cleanup_local(local_files)

    published_any = any(r["ig_id"] or r["fb_id"] for r in results)
    providers = ",".join(sorted({u.get("provider", "?") for u in uploaded})) or "-"
    ig_ids = ",".join(str(r["ig_id"]) for r in results if r["ig_id"]) or "-"
    fb_ids = ",".join(str(r["fb_id"]) for r in results if r["fb_id"]) or "-"
    print(f"RESULT tab={tab_name} mode={mode} file={orig_name} cache={cache_status} "
          f"hosting={providers} gemini={gemini_models.LAST_CAPTION_MODEL or gemini_models.LAST_CAPTION_PROVIDER or '-'} "
          f"ig={ig_ids} fb={fb_ids} errors={len(errors)}")

    if published_any:
        # Лічильник рухаємо, щоб повторний запуск не продублював успішну
        # частину/платформу. Помилки нижче все одно валять запуск гучно.
        update_sheet_counter(
            sheets, tab_name, row_line, mode,
            selected_item["data"][counter_col_idx])
    else:
        print("❌ Жодна з частин не була опублікована. Лічильник залишено без змін.")

    if errors:
        for error in errors:
            print(f"❌ {error}")
        print("❌ Запуск завершується з помилкою, щоб збій було видно одразу.")
        sys.exit(1)

    print("🧹 Всі тимчасові файли видалено. Роботу завершено!")


if __name__ == '__main__':
    main()
