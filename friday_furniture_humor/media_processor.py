"""Обробка медіа гумору/«П'ятниці» під вимоги Meta.

Модернізовано за зразком mebli_insta_facebook_post/media_processor_meta_post.py:
 - фото завжди нормалізується у baseline RGB JPEG ≤1440 px / ≤8 MB з
   EXIF-поворотом; PNG/WEBP/HEIC більше не їдуть в Instagram як є з чужим
   mime (раніше це давало помилки обробки на стороні Instagram);
 - пропорції поста поза [0.8; 1.91] доповнюються білими полями (як раніше);
 - відео поста нормалізується у MP4/H.264/AAC ≤1080×1920, цільово ≤90 MB;
   уже придатне відео не перекодовується;
 - GIF → MP4 з тихим аудіотреком (Reels без аудіо Instagram відхиляє частіше);
 - сторіс: фото 1080×1920, відео ріжеться на частини по 50 c 1080×1920;
 - помилки обробки гучні (RuntimeError), а не тихий пропуск: запуск має
   впасти видимо, як у меблевих постах.
"""

import json
import math
import os
import shutil
import subprocess
import uuid

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from config import TEMP_MEDIA_DIR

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
    optimized_path = output_path or os.path.join(TEMP_MEDIA_DIR, f"post_ready_{base_name}.mp4")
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
            optimized_path = output_path or os.path.join(TEMP_MEDIA_DIR, new_filename)
            os.makedirs(os.path.dirname(os.path.abspath(optimized_path)), exist_ok=True)
            if ratio < 0.8 or ratio > 1.91:
                print(f"📐 Оптимізація геометрії ({ratio:.2f}) для: {filename}")
                new_w = int(math.ceil(h * 0.8)) if ratio < 0.8 else w
                new_h = h if ratio < 0.8 else int(math.ceil(w / 1.91))
                canvas = Image.new('RGB', (new_w, new_h), (255, 255, 255))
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
        # Спочатку кадр на 1-й секунді; короткі меми/GIF можуть бути
        # коротшими за секунду — тоді беремо перший кадр.
        for seek in ('00:00:01', '00:00:00'):
            cmd = ['ffmpeg', '-y', '-ss', seek, '-i', video_path,
                   '-vframes', '1', '-q:v', '3', output_frame_path]
            result = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE,
                                    text=True, timeout=120)
            if result.returncode == 0 and os.path.exists(output_frame_path) \
                    and os.path.getsize(output_frame_path) > 0:
                return output_frame_path
        print(f"⚠️ FFmpeg не витягнув кадр: {result.stderr.strip()[:300]}")
    except Exception as e:
        print(f"⚠️ Помилка витягування кадру: {e}")
    return None



def get_safe_filename(orig_name: str, prefix: str = "", target_ext: str = None) -> str:
    """Безпечне латинське ім'я файлу (ASCII) для Meta/Instagram API."""
    if target_ext:
        ext = target_ext.lower() if target_ext.startswith('.') else f".{target_ext.lower()}"
    else:
        ext = os.path.splitext(orig_name)[1].lower()
        if not ext or ext not in ['.jpg', '.jpeg', '.png', '.webp', '.gif', '.mp4', '.mov', '.avi']:
            ext = '.jpg'
    unique_id = uuid.uuid4().hex[:10]
    if prefix:
        return f"{prefix}_{unique_id}{ext}"
    return f"{unique_id}{ext}"


def _gif_to_mp4(local_path, orig_name):
    """GIF → MP4/H.264 з тихим AAC-треком; помилка гучна."""
    if not shutil.which('ffmpeg'):
        raise RuntimeError('ffmpeg не знайдено; неможливо конвертувати GIF')
    mp4_path = os.path.join(
        TEMP_MEDIA_DIR, get_safe_filename(orig_name, prefix="gif_conv", target_ext=".mp4"))
    cmd = [
        'ffmpeg', '-y', '-i', local_path,
        '-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=44100',
        '-map', '0:v:0', '-map', '1:a:0', '-shortest',
        '-movflags', '+faststart', '-pix_fmt', 'yuv420p',
        '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=30',
        '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
        '-c:a', 'aac', '-b:a', '128k', '-ar', '44100', '-ac', '2',
        mp4_path,
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=20 * 60)
    if result.returncode != 0 or not os.path.exists(mp4_path):
        raise RuntimeError(
            f"Не вдалося конвертувати GIF {orig_name}: {result.stderr.strip()[-300:]}")
    return mp4_path


def _story_photo(local_path, orig_name):
    """Фото у сторіс: вписуємо у 1080×1920 на темному тлі (як раніше)."""
    story_path = os.path.join(
        TEMP_MEDIA_DIR, get_safe_filename(orig_name, prefix="story_padded", target_ext=".jpg"))
    try:
        with Image.open(local_path) as source:
            if getattr(source, 'is_animated', False):
                source.seek(0)
            img = ImageOps.exif_transpose(source).convert('RGB')
            orig_w, orig_h = img.size
            target_w, target_h = 1080, 1920
            canvas = Image.new('RGB', (target_w, target_h), (20, 20, 20))
            scale = min(target_w / orig_w, target_h / orig_h)
            new_w, new_h = int(orig_w * scale), int(orig_h * scale)
            resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            canvas.paste(resized, ((target_w - new_w) // 2, (target_h - new_h) // 2))
            return _save_jpeg_under_limit(canvas, story_path)
    except Exception as e:
        raise RuntimeError(f"Не вдалося відформатувати сторіс {orig_name}: {e}") from e


def _story_video_parts(local_path, orig_name):
    """Відео у сторіс: частини по 50 c, 1080×1920; помилка гучна."""
    if not shutil.which('ffmpeg'):
        raise RuntimeError('ffmpeg не знайдено; неможливо нарізати сторіс-відео')
    part_prefix = f"story_part_{uuid.uuid4().hex[:8]}"
    segment_pattern = os.path.join(TEMP_MEDIA_DIR, f"{part_prefix}_%03d.mp4")
    cmd = [
        'ffmpeg', '-y', '-i', local_path,
        '-f', 'segment', '-segment_time', '50', '-reset_timestamps', '1',
        '-vf', 'scale=1080:1920:force_original_aspect_ratio=decrease,'
               'pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,fps=30,format=yuv420p',
        '-c:v', 'libx264', '-profile:v', 'high', '-level', '4.2', '-crf', '23',
        '-preset', 'fast', '-g', '60', '-keyint_min', '60', '-sc_threshold', '0',
        '-c:a', 'aac', '-b:a', '128k', '-ar', '44100', '-ac', '2',
        '-movflags', '+faststart', '-pix_fmt', 'yuv420p',
        segment_pattern,
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=30 * 60)
    parts = sorted(
        os.path.join(TEMP_MEDIA_DIR, f)
        for f in os.listdir(TEMP_MEDIA_DIR)
        if f.startswith(part_prefix) and f.endswith('.mp4'))
    if result.returncode != 0 or not parts:
        for part in parts:
            try:
                os.remove(part)
            except OSError:
                pass
        raise RuntimeError(
            f"Не вдалося нарізати сторіс-відео {orig_name}: "
            f"{result.stderr.strip()[-300:]}")
    return parts


def convert_and_format_media(local_path, orig_name, mode):
    """Готує медіа до публікації. Повертає (files_to_publish, mime_type).

    post: один нормалізований файл (JPEG або MP4).
    story: фото 1080×1920 або список частин відео по 50 c.
    """
    os.makedirs(TEMP_MEDIA_DIR, exist_ok=True)
    lower_name = orig_name.lower()
    is_video_source = lower_name.endswith(('.mp4', '.gif'))

    if lower_name.endswith('.gif'):
        print("🎞️ GIF конвертуємо у MP4...")
        local_path = _gif_to_mp4(local_path, orig_name)
        is_video_source = True

    if mode == 'story':
        if is_video_source:
            print("📐 Режим Сторіс для ВІДЕО: нарізаємо на частини по 50 сек (1080x1920)...")
            return _story_video_parts(local_path, orig_name), "video/mp4"
        print("📐 Режим Сторіс: вписуємо зображення у формат 1080x1920...")
        return [_story_photo(local_path, orig_name)], "image/jpeg"

    # post
    if is_video_source:
        out = os.path.join(
            TEMP_MEDIA_DIR,
            get_safe_filename(orig_name, prefix="post_ready", target_ext=".mp4"))
        return [normalize_video(local_path, orig_name, output_path=out)], "video/mp4"
    out = os.path.join(
        TEMP_MEDIA_DIR,
        get_safe_filename(orig_name, prefix="post_ready", target_ext=".jpg"))
    return [optimize_media_geometry(local_path, orig_name, "image/jpeg",
                                    output_path=out)], "image/jpeg"


def extract_frame_from_video(video_path, output_path=None):
    """Витягує один кадр із відео для Gemini; None, якщо не вдалося."""
    output_path = output_path or os.path.join(TEMP_MEDIA_DIR, 'video_frame.jpg')
    return extract_video_frame(video_path, output_path)
