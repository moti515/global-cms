"""
================================================================================
☁️ СЕРВІСНИЙ МОДУЛЬ (Google Drive, Google Sheets, Cloud Storage, Gemini AI)
================================================================================

ОПИС РОБОТИ МОДУЛЯ:
 1. Google API: Авторизується через Service Account для скачування файлів з Drive 
    та швидкого оновлення лічильників публікацій у Sheets.
 2. Каскадний хостинг медіа: Послідовно відправляє файли на Litterbox (з павзою 3s), 
    а при його відмові — у резервний бізнес-акаунт ImageKit чи ImgBB API.
 3. Генерація підписів Gemini AI: Використовує новий офіційний SDK google-genai 
    (`client.models.generate_content`) із динамічним опитуванням моделей, 
    вимкненням AFC та оптимізованим передаванням зображень.

================================================================================
"""

import os
import re
import json
import requests
import time
import base64
import uuid
import hashlib
import random
from PIL import Image as PILImage
from google import genai
from google.genai import types
from datetime import datetime
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
import config_meta_post as config


def get_services():
    """Авторизація та ініціалізація Google Drive та Google Sheets API."""
    key_dict = json.loads(config.GDRIVE_SERVICE_ACCOUNT_KEY)
    creds = service_account.Credentials.from_service_account_info(key_dict, scopes=config.SCOPES)
    return build('drive', 'v3', credentials=creds), build('sheets', 'v4', credentials=creds)


def download_file_from_drive(drive_service, file_id, local_path):
    """Скачує бінарний файл з Google Drive за його унікальним ID."""
    request = drive_service.files().get_media(fileId=file_id)
    with open(local_path, 'wb') as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return local_path


def get_drive_file_metadata(drive_service, file_id):
    """Metadata для processed-media cache без скачування оригіналу."""
    return drive_service.files().get(
        fileId=file_id,
        fields="id,name,mimeType,size,md5Checksum,modifiedTime",
    ).execute()


def read_current_language(sheets_service, lang_cell_range: str) -> str:
    """Зчитує мовний код (UK, EN, DE) з вказаної комірки налаштувань."""
    try:
        lang_res = sheets_service.spreadsheets().values().get(
            spreadsheetId=config.SPREADSHEET_ID, range=lang_cell_range
        ).execute()
        lang_values = lang_res.get('values', [])
        if lang_values and lang_values[0]:
            return lang_values[0][0].strip().upper()
    except Exception as e:
        print(f"⚠️ Не вдалося прочитати мову з комірки {lang_cell_range}: {e}")
    return "UK"


def update_sheets_registry_and_lang(sheets_service, items: list, current_tab: str, col_letter: str, lang_cell: str, next_lang: str):
    """Оновлює лічильники опублікованих файлів у таблиці та записує наступну мову."""
    errors = []
    for item in items:
        new_val = item["counter"] + 1
        range_to_update = f"'{current_tab}'!{col_letter}{item['row_idx']}"
        try:
            sheets_service.spreadsheets().values().update(
                spreadsheetId=config.SPREADSHEET_ID, range=range_to_update,
                valueInputOption='RAW', body={'values': [[new_val]]}
            ).execute()
            print(f"✍️ Лічильник рядка {item['row_idx']} збільшено до {new_val}.")
        except Exception as e:
            errors.append(f"рядок {item['row_idx']}: {e}")
            print(f"⚠️ Помилка лічильника в Таблиці: {e}")

    try:
        sheets_service.spreadsheets().values().update(
            spreadsheetId=config.SPREADSHEET_ID, range=lang_cell,
            valueInputOption='RAW', body={'values': [[next_lang]]}
        ).execute()
        print(f"🔄 Мову на наступний раз змінено на: {next_lang}")
    except Exception as e:
        errors.append(f"мова: {e}")
        print(f"⚠️ Не вдалося оновити комірку мови: {e}")
    if errors:
        # Пост уже опубліковано; мовчати не можна, інакше наступний запуск дасть дубль.
        raise RuntimeError("Не вдалося оновити реєстр після публікації: " + "; ".join(errors))


# Останній результат генерації для підсумкового рядка запуску (без секретів).
LAST_CAPTION_MODEL = None
LAST_CAPTION_PROVIDER = None


def _media_kind(local_file_path: str):
    filename = os.path.basename(local_file_path)
    is_video = filename.lower().endswith(('.mp4', '.mov', '.avi'))
    return filename, is_video, ("video/mp4" if is_video else "image/jpeg")


def verify_public_url(url: str, expected_size: int, mime_type: str, attempts: int = 5,
                      initial_delay: float = 2, max_delay: float = 2,
                      max_wait_seconds: float | None = None) -> bool:
    """Перевіряє, що URL віддає саме байти медіа: 200 + Content-Type + розмір.

    За замовчуванням поведінка коротка (резервні хостинги): 5 спроб, пауза 2 c.
    Для GitHub-staging викликач передає backoff із загальним бюджетом очікування,
    бо raw CDN може ще не бачити щойно створений staging-коміт.
    """
    expected_prefix = "video/" if mime_type.startswith("video/") else "image/"
    waited = 0.0
    for attempt in range(1, attempts + 1):
        try:
            res = requests.head(url, allow_redirects=True, timeout=15)
            if res.status_code in (403, 405) or not res.headers.get('Content-Type'):
                res = requests.get(url, headers={'Range': 'bytes=0-0'}, stream=True, timeout=15)
                res.close()
            content_type = (res.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            length = res.headers.get('Content-Length')
            content_range = res.headers.get('Content-Range') or ''
            size_ok = True
            exact_size_known = False
            if content_range and '/' in content_range:
                total = content_range.rsplit('/', 1)[-1].strip()
                size_ok = total == str(expected_size)
                exact_size_known = size_ok
            elif length and res.status_code == 200:
                size_ok = int(length) == expected_size
                exact_size_known = size_ok
            # raw.githubusercontent.com віддає .mp4 як application/octet-stream.
            # Це справні байти, якщо повний розмір точно збігся; без точного
            # розміру octet-stream сліпо не приймаємо. HTML/text і далі відхиляємо.
            type_ok = content_type.startswith(expected_prefix) or (
                content_type == 'application/octet-stream' and exact_size_known)
            if res.status_code in (200, 206) and type_ok and size_ok:
                return True
            print(f"⚠️ URL ще не готовий ({attempt}/{attempts}): status={res.status_code}, "
                  f"type={content_type or '-'}, length={length or '-'}")
        except Exception as e:
            print(f"⚠️ Перевірка URL ({attempt}/{attempts}) не вдалася: {e}")
        if attempt < attempts:
            delay = min(initial_delay * (2 ** (attempt - 1)), max_delay)
            if max_wait_seconds is not None:
                delay = min(delay, max_wait_seconds - waited)
                if delay <= 0:
                    break
            print(f"⏳ Чекаємо {delay:g} c перед повторною перевіркою URL...")
            time.sleep(delay)
            waited += delay
    return False


def _github_headers():
    token = os.environ.get("GITHUB_TOKEN") or config.GITHUB_TOKEN
    repo = os.environ.get("GITHUB_REPOSITORY") or config.GITHUB_REPOSITORY
    branch = os.environ.get("GITHUB_STAGING_BRANCH") or config.GITHUB_STAGING_BRANCH
    if not token or not repo:
        raise RuntimeError("GitHub-staging недоступний: немає GITHUB_TOKEN/GITHUB_REPOSITORY")
    return token, repo, branch, {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_api(method, repo, path, headers, **kwargs):
    url = f"https://api.github.com/repos/{repo}/{path}"
    res = requests.request(method, url, headers=headers, timeout=60, **kwargs)
    if res.status_code not in (200, 201, 204):
        raise RuntimeError(f"GitHub API {method} {path}: {res.status_code} {res.text[:200]}")
    return res.json() if res.content else {}


def upload_github_staging_batch(local_paths: list) -> list:
    """Кладе всю групу Instagram одним комітом у технічну гілку.

    Повертає список dict(url, provider, cleanup_ref, local_path, is_video).
    Якщо будь-який крок до оновлення гілки впав, часткових файлів у гілці немає.
    """
    _, repo, branch, headers = _github_headers()
    run_id = os.environ.get("GITHUB_RUN_ID") or config.GITHUB_RUN_ID
    stamp = int(time.time())
    items = []
    tree_entries = []
    for idx, local_path in enumerate(local_paths):
        filename, is_video, mime_type = _media_kind(local_path)
        ext = '.mp4' if is_video else '.jpg'
        unique = f"post_{run_id}_{stamp}_{idx}_{uuid.uuid4().hex[:10]}{ext}"
        repo_path = f".staging_posts/{unique}"
        with open(local_path, 'rb') as f:
            content = f.read()
        blob = _github_api('POST', repo, 'git/blobs', headers, json={
            'content': base64.b64encode(content).decode('ascii'), 'encoding': 'base64'})
        tree_entries.append({'path': repo_path, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
        items.append({
            # URL добудуємо після коміту за його SHA: адреса за назвою гілки може
            # ще не поширитися по raw CDN або влучити в negative cache 404.
            'repo_path': repo_path,
            'provider': 'github', 'cleanup_ref': f"github:{repo_path}",
            'local_path': local_path, 'is_video': is_video, 'mime_type': mime_type,
            'size': len(content),
        })

    ref = _github_api('GET', repo, f'git/ref/heads/{branch}', headers)
    base_commit_sha = ref['object']['sha']
    base_commit = _github_api('GET', repo, f'git/commits/{base_commit_sha}', headers)
    tree = _github_api('POST', repo, 'git/trees', headers, json={
        'base_tree': base_commit['tree']['sha'], 'tree': tree_entries})
    commit = _github_api('POST', repo, 'git/commits', headers, json={
        'message': f'chore(staging): temp post media run {run_id}',
        'tree': tree['sha'], 'parents': [base_commit_sha]})
    _github_api('PATCH', repo, f'git/refs/heads/{branch}', headers,
                json={'sha': commit['sha'], 'force': False})
    for item in items:
        item['url'] = (f"https://raw.githubusercontent.com/{repo}/"
                       f"{commit['sha']}/{item.pop('repo_path')}")
        item['staging_commit'] = commit['sha']
    print(f"✅ GitHub-staging: {len(items)} файл(ів) одним комітом {commit['sha'][:7]} "
          f"у гілку {branch}; raw URL будуємо за SHA коміту.")
    return items


def cleanup_github_staging_batch(cleanup_refs: list):
    """Видаляє staging-файли групи одним комітом; помилки лише логуються."""
    paths = [str(r).split('github:', 1)[1] for r in cleanup_refs
             if r and str(r).startswith('github:')]
    if not paths:
        return
    try:
        _, repo, branch, headers = _github_headers()
        ref = _github_api('GET', repo, f'git/ref/heads/{branch}', headers)
        base_commit_sha = ref['object']['sha']
        base_commit = _github_api('GET', repo, f'git/commits/{base_commit_sha}', headers)
        tree = _github_api('POST', repo, 'git/trees', headers, json={
            'base_tree': base_commit['tree']['sha'],
            'tree': [{'path': path, 'mode': '100644', 'type': 'blob', 'sha': None}
                     for path in paths]})
        commit = _github_api('POST', repo, 'git/commits', headers, json={
            'message': 'chore(staging): cleanup temp post media',
            'tree': tree['sha'], 'parents': [base_commit_sha]})
        _github_api('PATCH', repo, f'git/refs/heads/{branch}', headers,
                    json={'sha': commit['sha'], 'force': False})
        print(f"🧹 GitHub-staging очищено: {len(paths)} файл(ів).")
    except Exception as e:
        print(f"⚠️ Не вдалося очистити GitHub-staging {paths}: {e}")


def _upload_cloudinary(local_path, filename, is_video, mime_type):
    cloud = os.environ.get("CLOUDINARY_CLOUD_NAME") or config.CLOUDINARY_CLOUD_NAME
    api_key = os.environ.get("CLOUDINARY_API_KEY") or config.CLOUDINARY_API_KEY
    api_secret = os.environ.get("CLOUDINARY_API_SECRET") or config.CLOUDINARY_API_SECRET
    if not (cloud and api_key and api_secret):
        return None
    resource_type = 'video' if is_video else 'image'
    public_id = f"mebli_posts/{int(time.time())}_{uuid.uuid4().hex[:10]}"
    timestamp = int(time.time())
    signature = hashlib.sha1(
        f"public_id={public_id}&timestamp={timestamp}{api_secret}".encode()).hexdigest()
    with open(local_path, 'rb') as f:
        res = requests.post(
            f"https://api.cloudinary.com/v1_1/{cloud}/{resource_type}/upload",
            data={'api_key': api_key, 'timestamp': timestamp, 'public_id': public_id,
                  'signature': signature},
            files={'file': (filename, f, mime_type)}, timeout=120)
    if res.status_code not in (200, 201):
        raise RuntimeError(f"Cloudinary {res.status_code}: {res.text[:200]}")
    data = res.json()
    return {'url': data['secure_url'], 'provider': 'cloudinary',
            'cleanup_ref': f"cloudinary:{resource_type}:{data['public_id']}"}


def _upload_litterbox(local_path, filename, is_video, mime_type):
    remote_filename = 'post.mp4' if is_video else 'post.jpg'
    with open(local_path, 'rb') as f:
        res = requests.post(
            'https://litterbox.catbox.moe/resources/internals/api.php',
            data={'reqtype': 'fileupload', 'time': '24h'},
            files={'fileToUpload': (remote_filename, f, mime_type)},
            headers={'User-Agent': 'Mozilla/5.0'}, timeout=60)
    url = res.text.strip()
    if res.status_code != 200 or not url.startswith('http'):
        raise RuntimeError(f"Litterbox {res.status_code}: {res.text[:150]}")
    return {'url': url, 'provider': 'litterbox', 'cleanup_ref': None}


def _upload_imagekit(local_path, filename, is_video, mime_type):
    if not config.IMAGEKIT_PRIVATE_KEY:
        return None
    with open(local_path, 'rb') as f:
        res = requests.post(
            'https://upload.imagekit.io/api/v1/files/upload',
            auth=(config.IMAGEKIT_PRIVATE_KEY, ''),
            files={'file': (filename, f, mime_type)},
            data={'fileName': filename, 'useUniqueFileName': 'true'}, timeout=60)
    if res.status_code not in (200, 201):
        raise RuntimeError(f"ImageKit {res.status_code}: {res.text[:200]}")
    data = res.json()
    return {'url': data.get('url'), 'provider': 'imagekit',
            'cleanup_ref': f"imagekit:{data.get('fileId')}"}


def _upload_imgbb(local_path, filename, is_video, mime_type):
    if is_video or not config.IMGBB_API_KEY:
        return None
    with open(local_path, 'rb') as f:
        res = requests.post(
            'https://api.imgbb.com/1/upload',
            data={'key': config.IMGBB_API_KEY, 'expiration': 86400},
            files={'image': (filename, f, mime_type)}, timeout=60)
    data = res.json()
    if not data.get('success'):
        raise RuntimeError(f"ImgBB відмовив: {str(data)[:200]}")
    return {'url': data['data']['url'], 'provider': 'imgbb', 'cleanup_ref': None}


def cleanup_uploaded_media(uploaded: list):
    """Очищає тимчасові файли всіх провайдерів; GitHub — одним комітом."""
    github_refs = [x.get('cleanup_ref') for x in uploaded if x.get('provider') == 'github']
    cleanup_github_staging_batch(github_refs)
    for item in uploaded:
        ref = item.get('cleanup_ref') or ''
        try:
            if item.get('provider') == 'imagekit' and ref.startswith('imagekit:'):
                file_id = ref.split(':', 1)[1]
                if file_id and config.IMAGEKIT_PRIVATE_KEY:
                    requests.delete(f"https://api.imagekit.io/v1/files/{file_id}",
                                    auth=(config.IMAGEKIT_PRIVATE_KEY, ''), timeout=15)
                    print(f"🗑️ Тимчасовий файл видалено з ImageKit: {file_id}")
            elif item.get('provider') == 'cloudinary' and ref.startswith('cloudinary:'):
                _, resource_type, public_id = ref.split(':', 2)
                cloud = os.environ.get("CLOUDINARY_CLOUD_NAME") or config.CLOUDINARY_CLOUD_NAME
                api_key = os.environ.get("CLOUDINARY_API_KEY") or config.CLOUDINARY_API_KEY
                api_secret = os.environ.get("CLOUDINARY_API_SECRET") or config.CLOUDINARY_API_SECRET
                timestamp = int(time.time())
                signature = hashlib.sha1(
                    f"public_id={public_id}&timestamp={timestamp}{api_secret}".encode()).hexdigest()
                requests.post(f"https://api.cloudinary.com/v1_1/{cloud}/{resource_type}/destroy",
                              data={'api_key': api_key, 'timestamp': timestamp,
                                    'public_id': public_id, 'signature': signature}, timeout=30)
                print(f"🗑️ Тимчасовий файл видалено з Cloudinary: {public_id}")
        except Exception as e:
            print(f"⚠️ Не вдалося очистити тимчасовий файл {ref}: {e}")


def upload_media_for_instagram(local_paths: list) -> list:
    """Instagram: GitHub-staging основний; далі безкоштовні резерви.

    Порядок резервів: Cloudinary (лише якщо налаштований) → Litterbox 24h →
    ImageKit → ImgBB (фото). Drive download fallback прибрано: якщо всі шляхи
    впали, функція кидає помилку, а головний скрипт гучно завершується sys.exit(1).
    """
    # 1) Основний шлях одним комітом.
    github_error = None
    try:
        uploaded = upload_github_staging_batch(local_paths)
        for item in uploaded:
            # Raw CDN може відставати від щойно створеного коміту: терплячий
            # backoff 2→4→8→16→20... із сумарним очікуванням до ~90 c.
            # Резерви нижче лишаються на короткій перевірці за замовчуванням.
            if not verify_public_url(item['url'], item['size'], item['mime_type'],
                                     attempts=8, initial_delay=2, max_delay=20,
                                     max_wait_seconds=90):
                cleanup_uploaded_media(uploaded)
                raise RuntimeError(f"GitHub raw URL не віддає файл: {item['url']}")
        return uploaded
    except Exception as e:
        github_error = str(e)
        print(f"⚠️ GitHub-staging недоступний, переходимо до безкоштовних резервів: {e}")

    # 2) Резерви пофайлово; частково завантажені файли чистимо при загальній помилці.
    uploaded = []
    try:
        for local_path in local_paths:
            filename, is_video, mime_type = _media_kind(local_path)
            size = os.path.getsize(local_path)
            providers = [
                ('cloudinary', _upload_cloudinary),
                ('litterbox', _upload_litterbox),
                ('imagekit', _upload_imagekit),
                ('imgbb', _upload_imgbb),
            ]
            chosen = None
            errors = []
            for name, uploader in providers:
                try:
                    candidate = uploader(local_path, filename, is_video, mime_type)
                    if not candidate:
                        continue
                    if verify_public_url(candidate['url'], size, mime_type):
                        chosen = candidate
                        print(f"✅ Резервний хостинг {name}: {candidate['url']}")
                        break
                    errors.append(f"{name}: URL не пройшов перевірку")
                    cleanup_uploaded_media([candidate])
                except Exception as e:
                    errors.append(f"{name}: {e}")
                    print(f"⚠️ Резерв {name} не спрацював для {filename}: {e}")
            if not chosen:
                all_errors = ([f"github: {github_error}"] if github_error else []) + errors
                raise RuntimeError(f"Жоден хостинг не прийняв {filename}: " + '; '.join(all_errors))
            chosen.update({'local_path': local_path, 'is_video': is_video,
                           'mime_type': mime_type, 'size': size})
            uploaded.append(chosen)
        return uploaded
    except Exception:
        cleanup_uploaded_media(uploaded)
        raise


def get_google_drive_direct_url(file_id, local_file_path=None):
    """Сумісність зі старим викликом: один файл через новий Instagram-каскад."""
    if not local_file_path or not os.path.exists(local_file_path):
        raise RuntimeError(f"Немає локального файла для хостингу, Drive ID: {file_id}")
    item = upload_media_for_instagram([local_file_path])[0]
    return item['url'], item.get('cleanup_ref')


def delete_from_imagekit(file_id: str):
    """Сумісність: видаляє ImageKit/GitHub тимчасовий файл за старим ref."""
    if not file_id:
        return
    if str(file_id).startswith('github:'):
        cleanup_github_staging_batch([file_id])
    elif str(file_id).startswith('imagekit:'):
        cleanup_uploaded_media([{'provider': 'imagekit', 'cleanup_ref': file_id}])
    else:
        cleanup_uploaded_media([{'provider': 'imagekit', 'cleanup_ref': f'imagekit:{file_id}'}])


def clean_generated_text(text: str, manufacturer: str, year: str) -> str:
    """Видаляє випадкові дублювання бренду та року в кінці згенерованого тексту."""
    if not text:
        return text
    
    text = text.strip(' "' + "''")
    
    # Видаляємо кінцеві фрагменти типу "Solovey Furniture Studio, 2020" або "Олександр Гончаренко, 2021 рік"
    patterns = [
        rf'[\s,\.\-–—]*{re.escape(manufacturer)}[\s,\.\-–—]*{year}\s*(?:рік|р\.?|year|jahr)?\.?$',
        rf'[\s,\.\-–—]*{year}\s*(?:рік|р\.?|year|jahr)?[\s,\.\-–—]*{re.escape(manufacturer)}\.?$',
        rf'[\s,\.\-–—]*{re.escape(manufacturer)}\.?$',
        rf'[\s,\.\-–—]*{year}\s*(?:рік|р\.?|year|jahr)?\.?$'
    ]
    
    for pattern in patterns:
        text = re.sub(pattern, '', text, flags=re.IGNORECASE).strip()
        
    return text
 
def _fallback_caption(pref, category, date_str):
    variants = pref.get('fallback_captions') or [pref['fallback_caption']]
    idx = int(hashlib.sha256(f"{category}|{date_str}".encode()).hexdigest()[:8], 16) % len(variants)
    return variants[idx]


def _gemini_error_status(err) -> int | None:
    for attr in ('code', 'status_code', 'status'):
        value = getattr(err, attr, None)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    response = getattr(err, 'response', None)
    value = getattr(response, 'status_code', None)
    if isinstance(value, int):
        return value
    match = re.search(r'\b(400|401|403|404|408|429|500|502|503|504)\b', str(err))
    return int(match.group(1)) if match else None


def _gemini_error_reason(err, status=None) -> str:
    """Коротка причина помилки одним рядком, без повного JSON у лозі."""
    text = ' '.join(str(err).split())
    match = re.search(r"""['"]message['"]\s*:\s*['"](.+?)['"](?:\s*[,}])""", text)
    if match:
        text = match.group(1)
    text = re.sub(r'^\d{3}\s+[A-Z_]+\.?\s*', '', text).strip()
    if status and text.startswith(str(status)):
        text = text[len(str(status)):].lstrip(' .:-')
    if len(text) > 160:
        text = text[:157].rstrip() + '...'
    return text or 'без деталей'


def _gemini_health_path() -> str:
    """Файл стану моделей у тій самій кешованій директорії, що й медіа.

    Media-cache prune видаляє лише власні 64-hex каталоги, тож цей файл
    поруч із ними не стирається.
    """
    root = os.environ.get("PROCESSED_MEDIA_CACHE_DIR") or config.PROCESSED_MEDIA_CACHE_DIR
    return os.path.join(os.path.abspath(os.path.expanduser(str(root))),
                        config.GEMINI_MODEL_HEALTH_FILENAME)


def _load_gemini_health() -> dict:
    """Читає стан cooldown; відсутній/битий файл — порожній стан, не помилка."""
    path = _gemini_health_path()
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"⚠️ Gemini: файл стану моделей не читається ({e}); "
              "працюємо без пам'яті про cooldown.")
        return {}
    if not isinstance(data, dict):
        print("⚠️ Gemini: файл стану моделей має несподіваний формат; "
              "працюємо без пам'яті про cooldown.")
        return {}
    state = {}
    for model, entry in data.items():
        if not isinstance(model, str) or not isinstance(entry, dict):
            continue
        try:
            until = float(entry.get('cooldown_until') or 0)
        except (TypeError, ValueError):
            continue
        state[model] = {
            'status': entry.get('status'),
            'last_error_at': entry.get('last_error_at'),
            'cooldown_until': until,
        }
    return state


def _save_gemini_health(state: dict) -> None:
    """Атомарний запис стану; помилка запису не валить публікацію."""
    path = _gemini_health_path()
    tmp_path = f"{path}.tmp-{uuid.uuid4().hex[:12]}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, 'w', encoding='utf-8') as fh:
            json.dump(state, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp_path, path)
    except Exception as e:
        print(f"⚠️ Gemini: не вдалося зберегти стан моделей: {e}")
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _gemini_cooldown_seconds(status) -> int:
    if status == 404:
        return config.GEMINI_COOLDOWN_NOT_FOUND_SECONDS
    if status == 429:
        return config.GEMINI_COOLDOWN_QUOTA_SECONDS
    if status in (408, 500, 502, 503, 504):
        return config.GEMINI_COOLDOWN_TRANSIENT_SECONDS
    return 0


def _record_gemini_model_error(model_id: str, status) -> None:
    """Запам'ятовує проблемну модель, щоб не смикати її щозапуску."""
    cooldown = _gemini_cooldown_seconds(status)
    if not cooldown:
        return
    now = time.time()
    state = {m: e for m, e in _load_gemini_health().items()
             if e['cooldown_until'] > now}
    state[model_id] = {
        'status': status,
        'last_error_at': int(now),
        'cooldown_until': int(now + cooldown),
    }
    _save_gemini_health(state)


def _clear_gemini_model_health(model_id: str) -> None:
    """Успішна модель більше не вважається проблемною."""
    now = time.time()
    state = _load_gemini_health()
    pruned = {m: e for m, e in state.items() if e['cooldown_until'] > now}
    if model_id in pruned:
        del pruned[model_id]
    if pruned != state:
        _save_gemini_health(pruned)


def _filter_gemini_cooldown(models: list) -> tuple:
    """Ділить моделі на (доступні зараз, у cooldown) зі збереженням порядку."""
    now = time.time()
    state = _load_gemini_health()
    available, cooling = [], []
    for model in models:
        entry = state.get(model)
        if entry and entry['cooldown_until'] > now:
            cooling.append((model, entry))
        else:
            available.append(model)
    return available, cooling


def _format_cooldown_left(seconds: float) -> str:
    if seconds >= 86400:
        return f"{seconds / 86400:.0f} дн."
    if seconds >= 3600:
        return f"{seconds / 3600:.0f} год."
    return f"{max(1, int(seconds // 60))} хв."


def _valid_caption(text: str, lang_idx: int) -> bool:
    if not text or not (10 <= len(text) <= 600):
        return False
    if '#' in text or text.lstrip().startswith(('"', "'", '«')):
        return False
    lowered = text.lower()
    if lowered.startswith(('ось ', 'here is', 'here\'s', 'hier ist', 'caption:', 'підпис:')):
        return False
    has_cyrillic = bool(re.search(r'[А-Яа-яІіЇїЄєҐґ]', text))
    if lang_idx == 0:
        return has_cyrillic
    return not has_cyrillic


def _caption_contents(prompt, image_paths, max_images=2, max_side=768):
    contents = [prompt]
    for img_path in list(image_paths)[:max_images]:
        if not os.path.exists(img_path):
            continue
        try:
            with PILImage.open(img_path) as img:
                img = img.convert('RGB')
                img.thumbnail((max_side, max_side))
                contents.append(img.copy())
        except Exception as img_err:
            print(f"⚠️ Не вдалося відкрити зображення {img_path}: {img_err}")
    return contents


def _gemini_config():
    kwargs = {
        'temperature': 0.7,
        'automatic_function_calling': types.AutomaticFunctionCallingConfig(disable=True),
    }
    try:
        retry_options = types.HttpRetryOptions(attempts=1)
        kwargs['http_options'] = types.HttpOptions(
            timeout=config.GEMINI_REQUEST_TIMEOUT_MS, retry_options=retry_options)
    except Exception:
        try:
            kwargs['http_options'] = types.HttpOptions(timeout=config.GEMINI_REQUEST_TIMEOUT_MS)
        except Exception:
            pass
    return types.GenerateContentConfig(**kwargs)


_GEMINI_EXCLUDED_MARKERS = (
    'embedding', 'embed', 'image', 'imagen', 'audio', 'tts', 'live',
    'robotics', 'computer-use', 'computer_use', 'deep-research',
    'deep_research', 'research', 'veo', 'lyria', 'native-audio',
    'dialog', 'aqa', 'learnlm', 'gemma', 'nano-banana',
)


def _model_actions(model) -> set:
    raw = (getattr(model, 'supported_actions', None)
           or getattr(model, 'supported_generation_methods', None)
           or getattr(model, 'supportedGenerationMethods', None)
           or [])
    actions = set()
    for action in raw:
        value = str(getattr(action, 'value', action)).strip()
        actions.add(value)
        actions.add(value.replace('_', '').replace('-', '').lower())
    return actions


def _gemini_model_rank(name: str):
    """Ключ сортування: lite < flash < pro, стабільні перед preview/latest."""
    lowered = name.lower()
    if 'flash-lite' in lowered or re.search(r'(?:^|-)lite(?:-|$)', lowered):
        model_class = 0
    elif 'flash' in lowered:
        model_class = 1
    elif re.search(r'(?:^|-)pro(?:-|$)', lowered):
        model_class = 2
    else:
        return None
    version_match = re.search(r'gemini-(\d+(?:\.\d+)?)', lowered)
    version = tuple(int(x) for x in version_match.group(1).split('.')) if version_match else (999,)
    version = version + (0,) * (3 - len(version))
    is_preview = any(marker in lowered for marker in ('preview', 'experimental', '-exp'))
    is_latest = lowered.endswith('-latest') or '-latest-' in lowered
    # Стабільна конкретна модель першою, latest-аліас після неї, preview останнім
    # у своєму класі. Всередині одного типу версія зростає від нижчої до вищої.
    stability = 2 if is_preview else (1 if is_latest else 0)
    return model_class, stability, version, lowered


def _gemini_canonical_name(name: str) -> str:
    """Канонічна назва для прибирання дублів latest/preview/ревізій."""
    canonical = name.lower()
    canonical = re.sub(r'-latest$', '', canonical)
    canonical = re.sub(r'-(?:preview|experimental|exp)(?:-.*)?$', '', canonical)
    canonical = re.sub(r'-\d{3}$', '', canonical)
    canonical = re.sub(r'-\d{2}-\d{2}$', '', canonical)
    return canonical


def discover_gemini_models(client) -> list:
    """Опитує Gemini API й повертає лише придатні моделі опису медіа.

    Придатна модель: gemini-*, підтримує generateContent, належить до
    lite/flash/pro і не є спеціалізованою image/audio/live/embedding тощо.
    Нові назви підхоплюються без правки коду.
    """
    candidates = {}
    for model in client.models.list():
        raw_name = str(getattr(model, 'name', '') or '').strip()
        name = raw_name[7:] if raw_name.startswith('models/') else raw_name
        lowered = name.lower()
        if not lowered.startswith('gemini-'):
            continue
        actions = _model_actions(model)
        if 'generateContent' not in actions and 'generatecontent' not in actions:
            continue
        if any(marker in lowered for marker in _GEMINI_EXCLUDED_MARKERS):
            continue
        rank = _gemini_model_rank(name)
        if rank is None:
            continue
        canonical = _gemini_canonical_name(name)
        previous = candidates.get(canonical)
        # Для однієї канонічної моделі лишаємо найстабільніший варіант:
        # конкретна стабільна > latest > preview; при рівності — коротшу назву.
        candidate_rank = (rank[0], rank[1], rank[2], len(name), lowered)
        if previous is None or candidate_rank < previous[0]:
            candidates[canonical] = (candidate_rank, name, rank)

    values = list(candidates.values())
    concrete_classes = {
        rank[0] for _, name, rank in values
        if re.search(r'gemini-\d', name.lower())
    }
    filtered = []
    for item in values:
        _, name, rank = item
        lowered = name.lower()
        # Generic latest-аліас дублює конкретну модель того ж класу.
        if ('latest' in lowered and not re.search(r'gemini-\d', lowered)
                and rank[0] in concrete_classes):
            continue
        filtered.append(item)
    ordered = sorted(filtered, key=lambda item: item[2])
    return [name for _, name, _ in ordered]


def _gemini_models_to_try(client) -> list:
    """Динамічний список; hardcoded лише fallback при збої/порожньому результаті.

    Моделі в cooldown (мертві 404, квота 429, тимчасові 5xx) пропускаються,
    а cap спроб застосовується вже після фільтра, щоб проблемні моделі не
    витісняли живі з обмеженого списку. Якщо в cooldown усі — пробуємо
    найлегші попри cooldown: спроба краща за гарантований fallback-опис.
    """
    try:
        discovered = discover_gemini_models(client)
    except Exception as list_err:
        print(f"⚠️ Не вдалося опитати моделі Gemini "
              f"({_gemini_error_reason(list_err)}), використовуємо fallback-список.")
        discovered = []
    if discovered:
        models, source = discovered, f"придатних моделей знайдено {len(discovered)}"
    else:
        models = list(config.GEMINI_FALLBACK_MODELS)
        source = "динамічний список порожній, fallback-список"
    available, cooling = _filter_gemini_cooldown(models)
    if cooling:
        now = time.time()
        skipped = ', '.join(
            f"{model} (статус {entry.get('status')}, ще "
            f"{_format_cooldown_left(entry['cooldown_until'] - now)})"
            for model, entry in cooling)
        print(f"⏸️ Gemini: пропускаємо моделі в cooldown: {skipped}")
    if not available and models:
        print("🚨 Gemini: усі придатні моделі в cooldown; "
              "пробуємо найлегші попри cooldown.")
        available = models
    capped = available[:config.GEMINI_MAX_MODEL_ATTEMPTS]
    print(f"🤖 Gemini: {source}; порядок спроб: {', '.join(capped)}")
    return capped


def generate_multimodal_caption(image_paths, category, date_str, lang_idx):
    """Генерує опис Gemini: легкі моделі першими, помилки класифікуються.

    429/404 → наступна модель; 400 → один спрощений повтор і fallback;
    401/403 → стоп каскаду; 5xx/таймаут → один повтор тієї ж моделі.
    Публікація через Gemini не падає: у крайньому разі повертається fallback.
    """
    global LAST_CAPTION_MODEL, LAST_CAPTION_PROVIDER
    LAST_CAPTION_MODEL = None
    LAST_CAPTION_PROVIDER = None
    pref = config.LANG_CONFIG.get(lang_idx, config.LANG_CONFIG[0])
    gemini_key = os.environ.get("GEMINI_API_KEY") or config.GEMINI_API_KEY
    if not gemini_key:
        LAST_CAPTION_PROVIDER = 'fallback-no-key'
        return pref["no_gemini_caption"]

    year = date_str.split(".")[2] if date_str and len(date_str.split(".")) == 3 else str(datetime.now().year)
    cat_lower = category.lower()
    real_manufacturer = category
    if "montage various" in cat_lower:
        real_manufacturer = "Професійний монтаж та збирання меблів" if lang_idx == 0 else "Professional furniture installation"
    elif "various" in cat_lower:
        real_manufacturer = "Сучасні меблеві тренди та концепти" if lang_idx == 0 else "Modern furniture trends and concepts"
    elif "instruktion" in cat_lower:
        real_manufacturer = "Конструкторські стандарти та ергономіка меблів" if lang_idx == 0 else "Furniture design standards and ergonomics"
    else:
        for key, info in config.COMPANIES_DB.items():
            if key in cat_lower:
                real_manufacturer = info["names"].get(lang_idx, info["names"][0])
                break

    lang_instructions = {
        0: "Напиши текст виключно УКРАЇНСЬКОЮ мовою. Дозволено додати 1-2 доречних емоїз.",
        1: "Write the text exclusively in ENGLISH. You may include 1-2 relevant emojis.",
        2: "Schreibe den Text ausschließlich auf DEUTSCH. Du darfst 1-2 passende Emojis hinzufügen."
    }
    prompt = (
        f"Ти — досвідчений копірайтер із тонким почуттям гумору та експертний меблевий конструктор.\n"
        f"Подивись на ці зображення (або кадр з відео) і придумай один короткий, влучний та чіпляючий пост для соцмереж.\n\n"
        f"🎯 ТОН ТА СТИЛІСТИКА:\n"
        f"- Будь живим та іронічним. Якщо на фото робочий процес, пил, креслення чи інструменти — "
        f"пожартуй про залаштунки, перфекціонізм, каву на тирсі чи складні технічні вузли.\n"
        f"- Якщо на фото готовий виріб — пиши про естетику, меблеву філософію, ергономіку або домашній затишок та ідеальні зазори.\n"
        f"- Уникай банальних штампів: 'найкраща якість', 'купуйте у нас', 'індивідуальний підхід'.\n\n"
        f"📋 КОНТЕКСТ ДЛЯ АНАЛІЗУ (ТІЛЬКИ ДЛЯ РОЗУМІННЯ ТЕМИ):\n"
        f"Виробник/Напрямок меблів: '{real_manufacturer}'. Рік зйомки: {year}.\n\n"
        f"⚠️ СУВОРІ ОБМЕЖЕННЯ:\n"
        f"1. {lang_instructions.get(lang_idx, lang_instructions[0])}\n"
        f"2. Поверни ЛИШЕ фінальний текст підпису. Без лапок, без вступних слів, без хештегів та пояснень копірайтера.\n"
        f"3. КАТЕГОРИЧНО ЗАБОРОНЕНО додавати в кінці поста назву бренду/виробника або рік (наприклад: НЕ пиши '{real_manufacturer}, {year}' чи подібні підписи). Вони вже присутні в шапці поста!\n"
        f"4. КРИТИЧНО: Не пиши жодних передмов чи післямов. Тільки готовий опис однією мовою."
    )

    deadline = time.monotonic() + config.GEMINI_TOTAL_BUDGET_SECONDS
    try:
        client = genai.Client(api_key=gemini_key)
        contents = _caption_contents(prompt, image_paths, max_images=2, max_side=768)

        # Щоразу опитуємо API: нові назви підхоплюються самі, hardcoded — fallback.
        models_to_try = _gemini_models_to_try(client)
        if not models_to_try:
            print("⚠️ Немає жодної придатної моделі Gemini.")
            LAST_CAPTION_PROVIDER = 'fallback-no-model'
            return _fallback_caption(pref, category, date_str)

        gen_config = _gemini_config()
        invalid_answers = 0
        for model_id in models_to_try[:config.GEMINI_MAX_MODEL_ATTEMPTS]:
            attempt = 0
            simplified_400 = False
            while attempt < 2:
                if time.monotonic() >= deadline:
                    print("⚠️ Бюджет часу генерації Gemini вичерпано.")
                    LAST_CAPTION_PROVIDER = 'fallback-timeout'
                    return _fallback_caption(pref, category, date_str)
                attempt += 1
                started = time.monotonic()
                try:
                    print(f"🚀 Gemini: модель {model_id}, спроба {attempt}...")
                    response = client.models.generate_content(
                        model=model_id, contents=contents, config=gen_config)
                    elapsed = time.monotonic() - started
                    text = clean_generated_text(
                        (getattr(response, 'text', '') or '').strip(), real_manufacturer, year)
                    if _valid_caption(text, lang_idx):
                        LAST_CAPTION_MODEL = model_id
                        LAST_CAPTION_PROVIDER = 'gemini'
                        _clear_gemini_model_health(model_id)
                        print(f"✅ Gemini: опис дала модель {model_id} за {elapsed:.1f} c.")
                        return text
                    invalid_answers += 1
                    print(f"⚠️ Gemini: модель {model_id} дала порожню/невалідну відповідь "
                          f"за {elapsed:.1f} c.")
                    if invalid_answers >= 2:
                        LAST_CAPTION_PROVIDER = 'fallback-invalid'
                        return _fallback_caption(pref, category, date_str)
                    break
                except Exception as model_err:
                    elapsed = time.monotonic() - started
                    status = _gemini_error_status(model_err)
                    print(f"⚠️ Gemini: {model_id}, статус {status or 'невідомий'}, "
                          f"{elapsed:.1f} c: {_gemini_error_reason(model_err, status)}")
                    _record_gemini_model_error(model_id, status)
                    if status in (401, 403):
                        print("🚨 Gemini: проблема ключа/доступу, каскад зупинено.")
                        LAST_CAPTION_PROVIDER = 'fallback-auth'
                        return _fallback_caption(pref, category, date_str)
                    if status == 400:
                        if not simplified_400 and attempt == 1:
                            simplified_400 = True
                            contents = _caption_contents(prompt, image_paths, max_images=1, max_side=512)
                            print("↩️ Gemini: повторюємо один раз зі спрощеним входом.")
                            continue
                        LAST_CAPTION_PROVIDER = 'fallback-bad-request'
                        return _fallback_caption(pref, category, date_str)
                    if status in (429, 404):
                        break
                    if status in (408, 500, 502, 503, 504) or status is None:
                        if attempt == 1:
                            time.sleep(2 + random.random() * 3)
                            continue
                        break
                    break

        print("⚠️ Жодна модель Gemini не дала валідного опису. Використовуємо fallback.")
        LAST_CAPTION_PROVIDER = 'fallback-all-models'
        return _fallback_caption(pref, category, date_str)
    except Exception as e:
        print(f"⚠️ Критична помилка Gemini: {_gemini_error_reason(e)}")
        LAST_CAPTION_PROVIDER = 'fallback-error'
        return _fallback_caption(pref, category, date_str)
