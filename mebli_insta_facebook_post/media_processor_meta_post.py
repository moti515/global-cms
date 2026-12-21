"""
================================================================================
🎨 МОДУЛЬ ОБРОБКИ МЕДІА ТА ФОРМАТУВАННЯ (Geom, Padding, FFmpeg, Headers)
================================================================================

ОПИС РОБОТИ МОДУЛЯ:
 1. Оптимізація та нормалізація зображень: Відкриває зображення будь-якого формату 
    (HEIC, PNG, WEBP, JPEG), автоповертає пікселі за EXIF Orientation,
    примусово конвертує у чистий Baseline RGB JPEG.
 2. Калібрування пропорцій: Якщо співвідношення сторін виходить за межі [0.8; 1.91], 
    додає підкладку ЧОРНОГО кольору (0, 0, 0) для відповідності стандартам Meta API.
 3. Аналіз відео: Використовує системну утиліту FFmpeg (із захисною перевіркою shutil.which) 
    для витягування першого кадру, який передається в ШІ Gemini.
 4. Шаблонізатор заголовків: Формує естетичний блок із інформацією про бренд, 
    рік, локацію та соціальні посилання відповідно до вибраної мови (UK/EN/DE).

================================================================================
"""

import os
import json
import shutil
import subprocess
import math
from datetime import datetime
from PIL import Image, ImageOps  # 👈 Додано ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_SIDE = 1440
MAX_VIDEO_BYTES = 90 * 1024 * 1024
VIDEO_EXTENSIONS = ('.mp4', '.mov', '.avi')


def _save_jpeg_under_limit(img, optimized_path: str) -> str:
    """Зберігає baseline JPEG ≤8 MB, поступово знижуючи якість/розмір."""
    work = img.copy()
    for quality in (92, 88, 84, 80, 75, 70):
        work.save(optimized_path, 'JPEG', quality=quality, progressive=False, optimize=True)
        if os.path.getsize(optimized_path) <= MAX_IMAGE_BYTES:
            return optimized_path
    while max(work.size) > 640:
        work.thumbnail((int(work.width * 0.85), int(work.height * 0.85)), Image.LANCZOS)
        work.save(optimized_path, 'JPEG', quality=75, progressive=False, optimize=True)
        if os.path.getsize(optimized_path) <= MAX_IMAGE_BYTES:
            return optimized_path
    raise RuntimeError(f"Не вдалося стиснути фото до {MAX_IMAGE_BYTES} байтів: {optimized_path}")


def _probe_video(local_path: str) -> dict:
    if not shutil.which('ffprobe'):
        raise RuntimeError('ffprobe не знайдено; неможливо безпечно нормалізувати відео')
    cmd = [
        'ffprobe', '-v', 'error', '-show_entries',
        'format=duration:stream=codec_type,codec_name,width,height,r_frame_rate',
        '-of', 'json', local_path,
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe не прочитав відео {local_path}: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout or '{}')


def _video_is_compliant(local_path: str, probe: dict) -> bool:
    if not local_path.lower().endswith('.mp4') or os.path.getsize(local_path) > MAX_VIDEO_BYTES:
        return False
    streams = probe.get('streams') or []
    video = next((x for x in streams if x.get('codec_type') == 'video'), None)
    audio = next((x for x in streams if x.get('codec_type') == 'audio'), None)
    if not video or video.get('codec_name') != 'h264':
        return False
    if int(video.get('width') or 0) > 1080 or int(video.get('height') or 0) > 1920:
        return False
    if audio and audio.get('codec_name') != 'aac':
        return False
    return True


def is_compliant_photo(local_path: str, filename: str) -> bool:
    """True, якщо фото вже baseline RGB JPEG у межах Meta і не потребує обробки."""
    if not filename.lower().endswith(('.jpg', '.jpeg')):
        return False
    try:
        if os.path.getsize(local_path) > MAX_IMAGE_BYTES:
            return False
        with Image.open(local_path) as img:
            if img.format != 'JPEG' or img.mode != 'RGB':
                return False
            if getattr(img, 'is_animated', False):
                return False
            if max(img.size) > MAX_IMAGE_SIDE:
                return False
            ratio = img.width / img.height if img.height else 0
            if ratio < 0.8 or ratio > 1.91:
                return False
            if img.info.get('progressive') or img.info.get('progression'):
                return False
            try:
                orientation = img.getexif().get(274)
            except Exception:
                orientation = None
            return orientation in (None, 1)
    except Exception:
        return False


def normalize_video(local_path: str, filename: str, max_bytes: int = MAX_VIDEO_BYTES,
                    output_path: str | None = None) -> str:
    """Нормалізує відео в MP4/H.264/AAC, ≤1080×1920 і цільово ≤90 MB.

    Помилка тут навмисно гучна: група не пропускається, запуск має впасти видимо.
    """
    if not shutil.which('ffmpeg'):
        raise RuntimeError('ffmpeg не знайдено; неможливо нормалізувати відео')
    probe = _probe_video(local_path)
    if _video_is_compliant(local_path, probe) and os.path.getsize(local_path) <= max_bytes:
        print(f"🎬 Відео вже відповідає MP4/H.264/AAC і ліміту розміру: {filename}")
        return local_path

    duration = float((probe.get('format') or {}).get('duration') or 0)
    base_name = filename.rsplit('.', 1)[0]
    optimized_path = output_path or os.path.join('temp_mebli', f"post_ready_{base_name}.mp4")
    os.makedirs(os.path.dirname(os.path.abspath(optimized_path)), exist_ok=True)
    vf = (
        "scale='min(1080,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=30,format=yuv420p"
    )

    # Перша спроба — якісна; наступні рахують bitrate від тривалості під 90 MB.
    attempts = [(23, None), (28, None)]
    if duration > 0:
        target_kbps = max(350, int((max_bytes * 8 * 0.92) / duration / 1000) - 128)
        attempts.append((30, target_kbps))

    last_error = ''
    for crf, video_kbps in attempts:
        cmd = ['ffmpeg', '-y', '-i', local_path, '-map', '0:v:0', '-map', '0:a?',
               '-vf', vf, '-c:v', 'libx264', '-preset', 'medium', '-crf', str(crf),
               '-pix_fmt', 'yuv420p']
        if video_kbps:
            cmd += ['-b:v', f'{video_kbps}k', '-maxrate', f'{video_kbps}k',
                    '-bufsize', f'{video_kbps * 2}k']
        cmd += ['-c:a', 'aac', '-b:a', '128k', '-ar', '44100', '-ac', '2',
                '-movflags', '+faststart', optimized_path]
        print(f"🎬 Нормалізуємо відео {filename} у MP4/H.264/AAC (CRF {crf})...")
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=20 * 60)
        if result.returncode != 0:
            last_error = result.stderr.strip()[-500:]
            continue
        if os.path.exists(optimized_path) and os.path.getsize(optimized_path) <= max_bytes:
            return optimized_path
        last_error = f"розмір після стиснення {os.path.getsize(optimized_path)} > {max_bytes}"
    raise RuntimeError(f"Не вдалося нормалізувати відео {filename} до MP4 ≤{max_bytes} байтів: {last_error}")


def optimize_media_geometry(local_path: str, filename: str, mime_type: str,
                            output_path: str | None = None) -> str:
    """Нормалізує медіа під Meta; помилка обробки валить запуск гучно.

    Уже придатне фото/відео повертається без перекодування тим самим шляхом.
    """
    if not os.path.exists(local_path):
        raise FileNotFoundError(f"Локальний файл медіа відсутній: {local_path}")
    if filename.lower().endswith(VIDEO_EXTENSIONS):
        return normalize_video(local_path, filename, output_path=output_path)
    if is_compliant_photo(local_path, filename):
        print(f"🖼️ Фото вже відповідає JPEG/RGB/≤1440/≤8 MB/пропорціям: {filename}")
        return local_path

    try:
        with Image.open(local_path) as source:
            if getattr(source, 'is_animated', False):
                source.seek(0)
            img = ImageOps.exif_transpose(source).convert('RGB')
            img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.LANCZOS)
            w, h = img.size
            ratio = w / h
            base_name = filename.rsplit('.', 1)[0]
            new_filename = f"post_ready_{base_name}.jpg" if not base_name.startswith('post_ready_') else f"{base_name}.jpg"
            optimized_path = output_path or os.path.join('temp_mebli', new_filename)
            os.makedirs(os.path.dirname(os.path.abspath(optimized_path)), exist_ok=True)
            if ratio < 0.8 or ratio > 1.91:
                print(f"📐 Оптимізація геометрії ({ratio:.2f}) для: {filename}")
                new_w = int(math.ceil(h * 0.8)) if ratio < 0.8 else w
                new_h = h if ratio < 0.8 else int(math.ceil(w / 1.91))
                canvas = Image.new('RGB', (new_w, new_h), (0, 0, 0))
                canvas.paste(img, ((new_w - w) // 2, (new_h - h) // 2))
                img = canvas
                img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.LANCZOS)
            else:
                print(f"🔄 Нормалізація {filename} у RGB JPEG ≤8 MB...")
            return _save_jpeg_under_limit(img, optimized_path)
    except Exception as e:
        raise RuntimeError(f"Помилка обробки фото {filename}: {e}") from e


def extract_video_frame(video_path: str, output_frame_path: str):
    """Витягує кадр з відео через FFmpeg для Gemini."""
    print(f"🎬 Витягуємо кадр з відео: {os.path.basename(video_path)}")
    if not shutil.which('ffmpeg'):
        print("⚠️ FFmpeg не знайдено. Кадр для Gemini не витягнуто.")
        return None
    try:
        cmd = ['ffmpeg', '-y', '-ss', '00:00:01', '-i', video_path,
               '-vframes', '1', '-q:v', '3', output_frame_path]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, timeout=120)
        if result.returncode == 0 and os.path.exists(output_frame_path):
            return output_frame_path
        print(f"⚠️ FFmpeg не витягнув кадр: {result.stderr.strip()[:300]}")
    except Exception as e:
        print(f"⚠️ Помилка витягування кадру: {e}")
    return None


def get_manufacturer_header(category: str, date_str: str, lang_idx: int, mode: str, target_loc: str = None) -> str:
    """Генерує заголовок поста відповідно до бренду, мови та локації."""
    year = date_str.split(".")[2] if date_str and len(date_str.split(".")) == 3 else str(datetime.now().year)
    cat_lower = category.lower()
    
    import config_meta_post as config
    pref = config.LANG_CONFIG.get(lang_idx, config.LANG_CONFIG[0])
    header_lines = []

    resolved_loc = ""
    if target_loc:
        try:
            loc_json = json.loads(target_loc)
            resolved_loc = loc_json.get(str(lang_idx), loc_json.get("0", "")) if isinstance(loc_json, dict) else str(target_loc)
        except (json.JSONDecodeError, TypeError):
            resolved_loc = str(target_loc)

    invalid_markers = [
        "невідоме місце", "невідоме місто", "невідомо", "невідомий",
        "unknown", "unknown city", "unknown location",
        "unbekannt", "unbekannte stadt", "unbekannter ort",
        "-", "--", "none", "null", "n/a"
    ]
    has_valid_loc = resolved_loc and not any(marker in resolved_loc.lower() for marker in invalid_markers)

    if "montage various" in cat_lower:
        header_lines.append(f"📅 {pref['year']}: {year}")
        if has_valid_loc: header_lines.append(f"📍 {pref['loc']}: {resolved_loc}")
        header_lines.append(f"🛠️ {pref['assembly']}")
        return "\n".join(header_lines) + "\n\n"

    if "various" in cat_lower:
        header_lines.append(f"📅 {pref['year']}: {year}")
        if has_valid_loc: header_lines.append(f"📍 {pref['loc']}: {resolved_loc}")
        header_lines.append(f"💡 {pref['concept']}")
        return "\n".join(header_lines) + "\n\n"

    if "instruktion" in cat_lower:
        header_lines.append(f"📐 {pref['ergonomics']}")
        if has_valid_loc: header_lines.append(f"📍 {pref['loc']}: {resolved_loc}")
        return "\n".join(header_lines) + "\n\n"

    for key, info in config.COMPANIES_DB.items():
        if key in cat_lower:
            correct_name = info["names"].get(lang_idx, info["names"][0])
            header_lines.append(f"📅 {pref['year']}: {year}")
            if has_valid_loc: header_lines.append(f"📍 {pref['loc']}: {resolved_loc}")
            header_lines.append(f"🛠️ {pref['brand']}: {correct_name}")

            if "ig_" in mode:
                if info.get("ig_handle"):
                    handles = info['ig_handle'] if isinstance(info['ig_handle'], list) else [info['ig_handle']]
                    for handle in handles:
                        header_lines.append(f"📸 Instagram: {handle}")
                header_lines.append(pref["link_in_bio"])
            else:
                if info.get("links"):
                    header_lines.extend(info["links"])

            return "\n".join(header_lines) + "\n\n"

    header_lines.append(f"📅 {pref['year']}: {year}")
    if has_valid_loc: header_lines.append(f"📍 {pref['loc']}: {resolved_loc}")
    return "\n".join(header_lines) + "\n\n"
