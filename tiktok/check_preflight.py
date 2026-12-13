import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from auth_tiktok import get_gdrive_service
from config_tiktok import FOLDER_INPUT_ID, FOLDER_TRASH_ID
from drive_manager_tiktok import count_total_files
from tiktok_uploader import check_creator_can_post_publicly, find_tiktok_account_id


def set_github_output(key, value):
    """Записує змінну у GITHUB_OUTPUT для використання у кроках GitHub Actions."""
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def check_cron_schedule(service, run_mode):
    """1. Перевіряє розклад публікацій у режимі cron."""
    if run_mode != "cron":
        return True

    print("🔍 [PRE-FLIGHT] Перевірка графіку публікації (режим CRON)...")
    try:
        total_files = count_total_files(service)
        berlin_hour = datetime.now(ZoneInfo("Europe/Berlin")).hour
        print(f"📊 На Диску знайдено файлів: {total_files} | Поточна година в DE: {berlin_hour}")

        allowed_hours = []
        if total_files <= 1000:
            allowed_hours = [11]
        elif total_files <= 2000:
            allowed_hours = [11, 17]
        elif total_files <= 3000:
            allowed_hours = [5, 11, 17]
        else:
            allowed_hours = [5, 11, 17, 23]

        if berlin_hour not in allowed_hours:
            print(f"☕ [ШТАТНИЙ ПРОПУСК] Для {total_files} файлів година {berlin_hour} не передбачена графіком.")
            return False

        print("✅ [PRE-FLIGHT] Умови графіку виконано!")
        return True
    except Exception as e:
        print(f"❌ PRE-FLIGHT ERROR: Помилка перевірки графіку: {e}")
        return False


def check_gdrive_has_files(service):
    """2. Перевіряє наявність файлів у папці Google Drive."""
    try:
        results = (
            service.files()
            .list(
                q=f"'{FOLDER_INPUT_ID}' in parents and trashed = false",
                fields="files(id, name)",
                pageSize=10,
            )
            .execute()
        )
        files = [f for f in results.get("files", []) if f["id"] != FOLDER_TRASH_ID]
        if not files:
            print("☕ [ШТАТНИЙ ПРОПУСК] Папка Google Диску порожня. Скасовуємо подальше виконання.")
            return False
        print(f"✅ PRE-FLIGHT: Знайдено файлів у Google Диску: {len(files)}")
        return True
    except Exception as e:
        print(f"❌ PRE-FLIGHT ERROR: Помилка доступу до Google Диску: {e}")
        return False


def check_zernio():
    """3. Перевіряє Zernio: ключ, підключений TikTok і публічний режим."""
    api_key = os.environ.get("ZERNIO_API_KEY", "").strip()
    if not api_key:
        print("❌ PRE-FLIGHT ERROR: ZERNIO_API_KEY відсутній у Secrets!")
        return False
    account_id = find_tiktok_account_id(api_key)
    if not account_id:
        return False
    return check_creator_can_post_publicly(api_key, account_id)


def main():
    run_mode = os.environ.get("RUN_MODE", "manual")
    print(f"🔍 [PRE-FLIGHT CHECK] Старт швидкої перевірки умов (режим: {run_mode.upper()})...")

    # Авторизація в GDrive
    try:
        service = get_gdrive_service()
    except Exception as e:
        print(f"❌ PRE-FLIGHT ERROR: Помилка доступу до GDrive: {e}")
        set_github_output("should_run", "false")
        sys.exit(1)

    # 1. Швидка перевірка графіку публікацій (якщо CRON)
    if not check_cron_schedule(service, run_mode):
        set_github_output("should_run", "false")
        sys.exit(0)  # Штатний пропуск (зелена галочка в GitHub)

    # 2. Перевірка файлів у Google Drive
    if not check_gdrive_has_files(service):
        set_github_output("should_run", "false")
        sys.exit(0)  # Штатний пропуск (зелена галочка в GitHub)

    # 3. Zernio: ключ + TikTok підключено + PUBLIC_TO_EVERYONE дозволено
    if not check_zernio():
        set_github_output("should_run", "false")
        sys.exit(1)  # Помилка налаштування Zernio/TikTok (червоний хрестик)

    # Все пройшло успішно -> дозволяємо запуск наступних важких кроків
    set_github_output("should_run", "true")
    print("🚀 PRE-FLIGHT CHECK успішно пройдено! Переходимо до обробки медіа...")


if __name__ == "__main__":
    main()
