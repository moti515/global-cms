"""Тимчасове зберігання медіа для Instagram і каскад безкоштовних хостингів.

Адаптовано з mebli_insta_facebook_post/service_manager_meta_post.py
(перевірений каскад меблевих постів):

 1. GitHub-staging основний: усі файли одним комітом у технічну гілку
    tmp-story-assets, raw URL будується за SHA коміту (адреса за назвою
    гілки може ще не поширитися по raw CDN), URL перевіряється
    (200 + Content-Type + точний розмір) перед передачею в Instagram.
 2. Резерви пофайлово: Cloudinary (лише якщо налаштований) → Litterbox 24h
    → ImageKit → ImgBB (фото). Кожен URL так само перевіряється.
 3. Якщо всі шляхи впали — RuntimeError, головний скрипт гучно завершується
    sys.exit(1). Старого Drive download fallback немає: він віддавав
    неперевірене посилання, яке Instagram часто не міг забрати.

Cleanup тимчасових файлів — cleanup_uploaded_media() у finally головного
скрипта, лише після того, як Instagram підтвердив публікацію (або запуск
впав). Facebook медіа отримує напряму бінарно/resumable і хостингу не
потребує (див. meta_publisher).
"""

import base64
import hashlib
import os
import time
import uuid

import requests

import config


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
        unique = f"social_{run_id}_{stamp}_{idx}_{uuid.uuid4().hex[:10]}{ext}"
        repo_path = f".staging_social/{unique}"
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
        'message': f'chore(staging): temp social media run {run_id}',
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
            'message': 'chore(staging): cleanup temp social media',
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
    public_id = f"friday_humor/{int(time.time())}_{uuid.uuid4().hex[:10]}"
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
    remote_filename = 'media.mp4' if is_video else 'media.jpg'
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


