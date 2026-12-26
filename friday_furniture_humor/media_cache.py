"""Cross-run cache готового медіа гумору/«П'ятниці» для GitHub Actions.

Адаптовано з mebli_insta_facebook_post/media_cache_meta_post.py. Різниця:
entry зберігає список готових частин (пост — один файл, сторіс-відео —
кілька частин по 50 c) і режим (post/story) входить у fingerprint, бо
обробка для поста і сторіс різна.

Cache містить лише оброблене медіа, призначене для публікації, і кадр відео.
Секрети, токени, назви файлів та Drive ID у manifest не записуються: ключ і
fingerprint є SHA-256 від Drive ID + md5Checksum + size + modifiedTime +
режиму + версії процесора. Якщо metadata неповна, cross-run reuse не
використовується (безпечний bypass: файл просто обробляється заново).

Обмеження: 1 ГБ / 200 записів / 30 днів (config), prune видаляє лише власні
64-hex каталоги; gemini-model-health.json поруч не чіпається.
"""

import hashlib
import json
import os
import re
import shutil
import time
import uuid

import config


_ENTRY_RE = re.compile(r"^[0-9a-f]{64}$")
_TMP_RE = re.compile(r"^\.tmp-[0-9a-f]{64}-[0-9a-f]{12}$")


def cache_root() -> str:
    """Детермінований каталог cache; workflow передає абсолютний шлях через ENV."""
    configured = os.environ.get("PROCESSED_MEDIA_CACHE_DIR") or config.PROCESSED_MEDIA_CACHE_DIR
    return os.path.abspath(os.path.expanduser(str(configured)))


def is_cache_path(path: str) -> bool:
    if not path:
        return False
    try:
        root = os.path.realpath(cache_root())
        candidate = os.path.realpath(os.path.abspath(path))
        return candidate == root or candidate.startswith(root + os.sep)
    except Exception:
        return False


def file_hashes(path: str) -> tuple[str, str]:
    """Повертає (md5, sha256), читаючи файл один раз."""
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            md5.update(chunk)
            sha256.update(chunk)
    return md5.hexdigest(), sha256.hexdigest()


def _sha256_file(path: str) -> str:
    return file_hashes(path)[1]


def source_fingerprint(file_id: str, metadata: dict | None, mode: str) -> dict | None:
    """Fingerprint лише за повної Drive metadata; інакше безпечний bypass."""
    if not file_id or not isinstance(metadata, dict):
        return None
    md5 = str(metadata.get("md5Checksum") or "").strip().lower()
    modified = str(metadata.get("modifiedTime") or "").strip()
    try:
        size = int(metadata.get("size"))
    except (TypeError, ValueError):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", md5) or size < 0 or not modified:
        return None
    return {
        "processor_version": config.MEDIA_PROCESSOR_VERSION,
        "mode": mode,
        "drive_file_id": str(file_id),
        "md5_checksum": md5,
        "size": size,
        "modified_time": modified,
    }


def fingerprint_hash(fingerprint: dict) -> str:
    canonical = json.dumps(fingerprint, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cache_key(fingerprint: dict) -> str:
    return fingerprint_hash(fingerprint)


def _entry_dir(key: str) -> str:
    return os.path.join(cache_root(), key)


def _file_record(path: str, filename: str) -> dict:
    return {
        "file": filename,
        "size": os.path.getsize(path),
        "sha256": _sha256_file(path),
    }


def _valid_record(entry: str, record: dict | None) -> str | None:
    if not isinstance(record, dict):
        return None
    filename = str(record.get("file") or "")
    if not re.fullmatch(r"(media|part_\d{3})\.(jpg|mp4)|frame\.jpg", filename):
        return None
    path = os.path.join(entry, filename)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        if os.path.getsize(path) != int(record.get("size")):
            return None
    except (TypeError, ValueError, OSError):
        return None
    if _sha256_file(path) != str(record.get("sha256") or ""):
        return None
    return path


def lookup(fingerprint: dict | None, is_video: bool) -> dict | None:
    """Повертає валідний cache entry або None при miss/пошкодженні/stale.

    Entry: {"key", "media_paths": [готові частини у порядку публікації],
    "frame_path": кадр відео для Gemini або None, "is_video": bool}.
    """
    if not fingerprint:
        return None
    key = cache_key(fingerprint)
    entry = _entry_dir(key)
    if os.path.islink(entry) or not os.path.isdir(entry):
        return None
    manifest_path = os.path.join(entry, "manifest.json")
    if os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
        return None
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception:
        return None
    if manifest.get("processor_version") != config.MEDIA_PROCESSOR_VERSION:
        return None
    if manifest.get("source_fingerprint_sha256") != fingerprint_hash(fingerprint):
        return None
    if bool(manifest.get("is_video")) != bool(is_video):
        return None

    records = manifest.get("media_parts")
    if not isinstance(records, list) or not records:
        return None
    expected_ext = ".mp4" if is_video else ".jpg"
    media_paths = []
    for record in records:
        path = _valid_record(entry, record)
        if not path or not path.endswith(expected_ext):
            return None
        media_paths.append(path)

    frame_path = None
    if is_video:
        if manifest.get("frame"):
            frame_path = _valid_record(entry, manifest.get("frame"))
            if not frame_path:
                return None
        elif manifest.get("frame_status") != "unavailable":
            return None

    # LRU: hit оновлює mtime, щоб prune прибирав справді старі записи.
    now = time.time()
    try:
        os.utime(manifest_path, (now, now))
        os.utime(entry, (now, now))
    except OSError:
        pass
    return {
        "key": key,
        "media_paths": media_paths,
        "frame_path": frame_path,
        "is_video": bool(is_video),
    }


def _entry_size(entry: str) -> int:
    total = 0
    for name in os.listdir(entry):
        path = os.path.join(entry, name)
        if os.path.isfile(path) and not os.path.islink(path):
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
    return total


def prune(keep_key: str | None = None) -> dict:
    """Обмежує власний cache за віком/кількістю/розміром.

    Видаляються лише каталоги з 64-hex іменем усередині cache_root та старі
    власні .tmp-* каталоги. Чужі файли й каталоги не чіпаються.
    """
    root = cache_root()
    result = {"removed_entries": 0, "removed_bytes": 0}
    if not os.path.isdir(root):
        return result
    now = time.time()
    max_age = max(0, int(config.PROCESSED_MEDIA_CACHE_MAX_AGE_DAYS)) * 86400
    max_entries = max(1, int(config.PROCESSED_MEDIA_CACHE_MAX_ENTRIES))
    max_bytes = max(1, int(config.PROCESSED_MEDIA_CACHE_MAX_BYTES))

    entries = []
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if _TMP_RE.fullmatch(name) and os.path.isdir(path) and not os.path.islink(path):
            try:
                if now - os.path.getmtime(path) > 86400:
                    shutil.rmtree(path)
            except OSError:
                pass
            continue
        if not _ENTRY_RE.fullmatch(name):
            continue
        if os.path.islink(path):
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        if not os.path.isdir(path):
            continue
        manifest = os.path.join(path, "manifest.json")
        try:
            mtime = os.path.getmtime(manifest if os.path.isfile(manifest) else path)
        except OSError:
            mtime = 0
        entries.append({"key": name, "path": path, "mtime": mtime,
                        "size": _entry_size(path)})

    entries.sort(key=lambda x: x["mtime"])
    total = sum(x["size"] for x in entries)

    def remove(item):
        nonlocal total
        if item["key"] == keep_key:
            return False
        try:
            shutil.rmtree(item["path"])
        except OSError:
            return False
        total -= item["size"]
        result["removed_entries"] += 1
        result["removed_bytes"] += item["size"]
        return True

    if max_age:
        for item in list(entries):
            if now - item["mtime"] > max_age and remove(item):
                entries.remove(item)
    while len(entries) > max_entries:
        victim = next((x for x in entries if x["key"] != keep_key), None)
        if not victim or not remove(victim):
            break
        entries.remove(victim)
    while total > max_bytes:
        victim = next((x for x in entries if x["key"] != keep_key), None)
        if not victim or not remove(victim):
            break
        entries.remove(victim)
    return result




def store(fingerprint: dict | None, media_paths: list,
          frame_path: str | None, is_video: bool) -> dict | None:
    """Атомарно кладе готові частини й кадр у cache; помилка cache не валить пост."""
    if not fingerprint or not media_paths:
        return None
    if not all(os.path.isfile(p) for p in media_paths):
        return None
    existing = lookup(fingerprint, is_video)
    if existing:
        return existing

    key = cache_key(fingerprint)
    root = cache_root()
    entry = _entry_dir(key)
    tmp = os.path.join(root, f".tmp-{key}-{uuid.uuid4().hex[:12]}")
    try:
        os.makedirs(root, exist_ok=True)
        os.makedirs(tmp)
        ext = "mp4" if is_video else "jpg"
        part_records = []
        for idx, path in enumerate(media_paths):
            name = f"media.{ext}" if len(media_paths) == 1 else f"part_{idx:03d}.{ext}"
            dest = os.path.join(tmp, name)
            shutil.copy2(path, dest)
            part_records.append(_file_record(dest, name))

        frame_record = None
        frame_status = "not-applicable"
        if is_video:
            if frame_path and os.path.isfile(frame_path):
                frame_dest = os.path.join(tmp, "frame.jpg")
                shutil.copy2(frame_path, frame_dest)
                frame_record = _file_record(frame_dest, "frame.jpg")
                frame_status = "cached"
            else:
                frame_status = "unavailable"

        manifest = {
            "processor_version": config.MEDIA_PROCESSOR_VERSION,
            "source_fingerprint_sha256": fingerprint_hash(fingerprint),
            "is_video": bool(is_video),
            "media_parts": part_records,
            "frame": frame_record,
            "frame_status": frame_status,
            "created_at": int(time.time()),
        }
        with open(os.path.join(tmp, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, sort_keys=True)

        if os.path.isdir(entry) and not os.path.islink(entry):
            # Невалідний/stale запис із тим самим ключем замінюємо цілком.
            shutil.rmtree(entry)
        elif os.path.lexists(entry):
            os.unlink(entry)
        os.replace(tmp, entry)
        pruned = prune(keep_key=key)
        if pruned["removed_entries"]:
            print(f"🧹 Media cache prune: -{pruned['removed_entries']} запис(ів), "
                  f"-{pruned['removed_bytes']} байт.")
        return lookup(fingerprint, is_video)
    except Exception as e:
        print(f"⚠️ Не вдалося записати processed-media cache: {e}")
        try:
            if os.path.isdir(tmp):
                shutil.rmtree(tmp)
        except OSError:
            pass
        return None
