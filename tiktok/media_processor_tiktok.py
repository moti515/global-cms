import os
import sys
import time
import random
import io
import re
import subprocess
import textwrap
from datetime import datetime
import requests
from PIL import Image, ImageOps, ImageDraw, ImageFont

Image.MAX_IMAGE_PIXELS = None

# Імпорт інструментів для скачування з Google Диску
from googleapiclient.http import MediaIoBaseDownload
from auth_tiktok import get_gdrive_service
import config_tiktok
from config_tiktok import (FINAL_FPS, MUSIC_FALLBACK_PATH, VIDEO_CRF,
                           VIDEO_PRESET, VIDEO_MAXRATE, VIDEO_BUFSIZE,
                           AUDIO_BITRATE)
import gemini_models

def get_video_duration(input_path):
    """Отримує тривалість відео за допомогою ffprobe."""
    cmd = [
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1', input_path
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0

def has_audio_stream(input_path):
    """Перевіряє, чи має відео аудіодорожку."""
    cmd = [
        'ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries', 
        'stream=codec_type', '-of', 'default=noprint_wrappers=1:nokey=1', input_path
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return bool(res.stdout.strip())

def extract_frame_from_video(video_path, output_image_path):
    """Витягує один кадр із середини відео для аналізу ШІ."""
    duration = get_video_duration(video_path)
    ss_time = max(0.5, duration / 2)
    cmd = [
        'ffmpeg', '-y', '-ss', str(ss_time), '-i', video_path,
        '-vframes', '1', '-q:v', '2', output_image_path
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return os.path.exists(output_image_path)

def sanitize_video(input_path):
    """Перезбирає відео за допомогою FFmpeg для виправлення індексів."""
    temp_path = input_path.replace(".mp4", "_sanitized.mp4")
    print(f"🔧 [FFmpeg] Лікування файлу: {os.path.basename(input_path)}...")   

    cmd = [
        'ffmpeg', '-y',
        '-i', input_path,
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', str(VIDEO_CRF),
        '-preset', VIDEO_PRESET, '-c:a', 'aac', '-b:a', AUDIO_BITRATE,
        temp_path
    ]    

    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        if os.path.exists(temp_path):
            os.replace(temp_path, input_path)
            print(f"✅ Файл успішно відновлено.")
            return True
    except Exception as e:
        print(f"⚠️ Не вдалося вилікувати відео через FFmpeg: {e}")
        if os.path.exists(temp_path): os.remove(temp_path)
    return False

def gif_to_mp4(gif_path, mp4_path):
    """Конвертує GIF-файл у формат MP4."""
    if not os.path.exists(gif_path):
        print(f"❌ Помилка: GIF файл не знайдено: {gif_path}")
        return False
        
    cmd = [
        'ffmpeg', '-y',
        '-i', gif_path,
        '-movflags', 'faststart',
        '-pix_fmt', 'yuv420p', '-crf', str(VIDEO_CRF), '-preset', VIDEO_PRESET,
        '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2',
        mp4_path
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except subprocess.CalledProcessError as e:
        print(f"❌ Помилка FFmpeg під час конвертації GIF {gif_path}: {e}")
        return False

# 🧠 ШІ ГЕНЕРАЦІЯ ОПИСУ С ЗБЕРЕЖЕННЯМ КОНТЕКСТУ СТОРІТЕЛІНГУ
def _gemini_frame_bytes(image_path, max_side=768):
    """Стиснута копія кадру лише для Gemini; публікація йде з оригіналу."""
    try:
        with Image.open(image_path) as img:
            img = ImageOps.exif_transpose(img).convert('RGB')
            img.thumbnail((max_side, max_side))
            buffer = io.BytesIO()
            img.save(buffer, format='JPEG', quality=82, optimize=True)
            return buffer.getvalue()
    except Exception as e:
        print(f"⚠️ Gemini: не вдалося підготувати кадр {image_path}: {e}")
        return None


def _valid_tiktok_caption(text):
    """Підпис для титру: короткий, український, один рядок, без лапок/хештегів."""
    if not text or not (5 <= len(text) <= 110):
        return False
    if '\n' in text or '#' in text or text.lstrip().startswith(('"', "'", '«')):
        return False
    if not re.search(r'[А-Яа-яІіЇїЄєҐґ]', text):
        return False
    return not text.lower().startswith(('ось ', 'caption:', 'підпис:'))


def generate_ai_metadata(file_path, date_str, location_geo, previous_captions=None):
    """Аналізує візуальний контент через Gemini з урахуванням описів попередніх медіа.

    Моделі — gemini_models: динамічне опитування від легких до вищих,
    класифікація помилок, cooldown впалих моделей між запусками, лог
    кожної спроби. Fallback-опис ставиться гучно, з причиною в лозі.
    """
    year = date_str.split('.')[-1] if date_str and '.' in date_str else "2026"
    location = location_geo if (location_geo and location_geo != "Невідоме місце") else ""

    if not os.environ.get("GEMINI_API_KEY"):
        print("⚠️ GEMINI_API_KEY не знайдено. Fallback-опис: «Естетика моменту».")
        return "Естетика моменту", year, location

    temp_frame = None
    is_video = file_path.lower().endswith(('.mp4', '.mov', '.avi', '.mkv', '.3gp', '.gif'))
    if is_video:
        temp_frame = file_path + "_ai_target.jpg"
        if not extract_frame_from_video(file_path, temp_frame):
            temp_frame = None
    target_image_path = temp_frame if is_video else file_path

    story_context = ""
    if previous_captions:
        recent_captions = "\n".join([f"- «{cap}»" for cap in previous_captions[-3:]])
        story_context = (
            "\nОПИСИ ПОПЕРЕДНІХ МЕДІА З ЦІЄЇ СЕРІЇ/ДНЯ:\n"
            f"{recent_captions}\n\n"
            "ВИМОГИ ДО ПОСЛІДОВНОСТІ (СНОПШОТ-СТОРІТЕЛІНГ):\n"
            "• Опис має бути ПРОДОВЖЕННЯМ або новим акцентом спільної історії.\n"
            "• КРИТИЧНО: НЕ повторюй ключові слова, однакові прикметники, заклики чи структуру речень з попередніх описів.\n"
            "• Змінюй фокус: якщо минулий опис був про емоції — цей зроби про деталь, атмосферу або динаміку кадра.\n"
        )

    prompt = (
        "Ти — експерт із вірусного travel-контенту TikTok та майстер сторітелінгу.\n"
        "Проаналізуй це зображення/кадр та згенеруй один короткий, влучний та естетичний підпис.\n\n"
        f"Атмосферний контекст (НЕ згадуй ці дані прямо): Локація — {location}, Рік — {year}.\n"
        f"{story_context}\n"
        "ПРАВИЛА:\n"
        "1. Напиши текст виключно УКРАЇНСЬКОЮ мовою, максимум 12 слів і 90 символів — це титр на відео.\n"
        "2. Жодної банальщини («неймовірна краса», «чудовий день» тощо). Тільки живий, сучасний та інтригуючий вайб.\n"
        "3. ЗАБОРОНА: Не згадуй назву локації чи рік у тексті прямо.\n"
        "4. Формат відповідає TikTok: видай ЛИШЕ готовий текст підпису одним рядком, без лапок, хештегів та пояснень."
    )

    trending_text = None
    image_bytes = _gemini_frame_bytes(target_image_path) if target_image_path else None
    if image_bytes:
        trending_text = gemini_models.generate_caption_text(
            prompt, image_bytes, _valid_tiktok_caption)
    if not trending_text:
        provider = getattr(gemini_models, 'LAST_CAPTION_PROVIDER', None)
        print(f"⚠️ Gemini не дав опису ({provider or 'немає кадру'}). "
              "Fallback-опис: «Краса в простих деталях».")
        trending_text = "Краса в простих деталях"

    if temp_frame and os.path.exists(temp_frame):
        os.remove(temp_frame)
    return trending_text, year, location


# 🎨 ГЕНЕРАЦІЯ АДАПТИВНИХ PNG-ОВЕРЛЕЇВ З АВТОПЕРЕНЕСЕННЯМ РЯДКІВ
def _wrap_overlay_text(text, font, max_width, measure):
    """Перенос рядків, який ніколи не виходить за ширину.

    Довге слово, що не влазить цілком, розбивається по символах — раніше
    воно центрувалося з від'ємною координатою і на відео лишалася тільки
    середина слова («дві букви»).
    """
    lines, current = [], ""
    for word in str(text).split():
        while measure.textlength(word, font=font) > max_width:
            room = max_width - (measure.textlength(current + " ", font=font) if current else 0)
            cut = 1
            while cut < len(word) and measure.textlength(word[:cut + 1], font=font) <= room:
                cut += 1
            piece, word = word[:cut], word[cut:]
            lines.append((current + " " + piece).strip())
            current = ""
        candidate = (current + " " + word).strip()
        if measure.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _fit_overlay_lines(text, font_path, base_size, max_width, max_lines, measure):
    """Підбирає найбільший шрифт, за якого текст влазить у max_lines рядків."""
    size = base_size
    while size >= 24:
        try:
            font = ImageFont.truetype(font_path, size)
        except IOError:
            font = ImageFont.load_default()
            return font, _wrap_overlay_text(text, font, max_width, measure)[:max_lines]
        lines = _wrap_overlay_text(text, font, max_width, measure)
        if len(lines) <= max_lines:
            return font, lines
        size -= 4
    font = ImageFont.truetype(font_path, 24)
    return font, _wrap_overlay_text(text, font, max_width, measure)[:max_lines]


def generate_tiktok_overlays(text_info, base_name, target_w=1080, target_h=1920):
    """
    Створює два окремі прозорі PNG-шари (для заголовка та метаданих).
    Текст гарантовано влазить у ширину: довгі слова розбиваються, шрифт
    автоматично зменшується, кількість рядків обмежена.
    """
    trending_text, year, location = text_info

    title_overlay = Image.new('RGBA', (target_w, target_h), (0, 0, 0, 0))
    meta_overlay = Image.new('RGBA', (target_w, target_h), (0, 0, 0, 0))
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

    try:
        from pilmoji import Pilmoji
        has_pilmoji = True
    except ImportError:
        has_pilmoji = False

    def draw_text_dynamic(canvas, position, content, font, fill_color, stroke_color=(0, 0, 0, 255), stroke_width=4):
        if has_pilmoji:
            with Pilmoji(canvas) as pilmoji:
                pilmoji.text(position, content, font=font, fill=fill_color, stroke_width=stroke_width, stroke_fill=stroke_color)
        else:
            d = ImageDraw.Draw(canvas)
            d.text(position, content, font=font, fill=fill_color, stroke_width=stroke_width, stroke_fill=stroke_color)

    draw_measure = ImageDraw.Draw(title_overlay)

    # 1. Головний текст зверху по центру, макс. ширина 920px, до 4 рядків
    if trending_text:
        font_main, title_lines = _fit_overlay_lines(
            trending_text, font_path, 46, target_w - 160, 4, draw_measure)
        line_height = int(font_main.size * 1.3) if hasattr(font_main, 'size') else 60
        start_y = 250
        for i, line in enumerate(title_lines):
            bbox = draw_measure.textbbox((0, 0), line, font=font_main)
            text_w = bbox[2] - bbox[0]
            current_x = max(40, (target_w - text_w) // 2 - bbox[0])
            draw_text_dynamic(title_overlay, (current_x, start_y + i * line_height),
                              line, font_main, (255, 255, 255))

    # 2. Метадані знизу зліва, безпечні поля 70px, до 3 рядків
    meta_parts = []
    if location and location != "Невідоме місце":
        meta_parts.append(location)
    if year:
        meta_parts.append(str(year))
    meta_text = " | ".join(meta_parts)
    if meta_text:
        font_meta, meta_lines = _fit_overlay_lines(
            meta_text, font_path, 36, target_w - 140, 3, draw_measure)
        meta_line_height = int(font_meta.size * 1.33) if hasattr(font_meta, 'size') else 48
        for i, line in enumerate(meta_lines):
            draw_text_dynamic(meta_overlay, (70, 1600 + i * meta_line_height),
                              line, font_meta, (255, 240, 100))

    title_path = f"temp_title_{base_name}.png"
    meta_path = f"temp_meta_{base_name}.png"
    title_overlay.save(title_path, 'PNG')
    meta_overlay.save(meta_path, 'PNG')
    return title_path, meta_path


def process_video_item(input_path, output_path, text_info, target_w=1080, target_h=1920, ss=None, t=None, loops=0):
    """ОДИН ПРОХІД ОБРОБКИ ВІДЕО ЧЕРЕЗ PNG-ОВЕРЛЕЇ З ПРИМУСОВОЮ СТАНДАРТИЗАЦІЄЮ"""
    base_name = os.path.basename(input_path).rsplit('.', 1)[0]
    
    # Генеруємо шари тексту
    title_png, meta_png = generate_tiktok_overlays(text_info, base_name, target_w, target_h)
    
    cmd = ['ffmpeg', '-y']
    if loops > 0:
        cmd.extend(['-stream_loop', str(loops)])
        
    cmd.extend([
        '-i', input_path,
        '-i', title_png,
        '-i', meta_png
    ])
    
    has_audio = has_audio_stream(input_path)
    if not has_audio:
        cmd.extend(['-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=44100'])
        
    if ss is not None:
        cmd.extend(['-ss', str(ss)])
    if t is not None:
        cmd.extend(['-t', str(t)])
        
    vf_base = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black"
    filter_complex = f"[0:v]{vf_base}[bg]; [bg][1:v]overlay=0:0:enable='lt(t,6)'[tmp]; [tmp][2:v]overlay=0:0[outv]"
    
    cmd.extend([
        '-filter_complex', filter_complex,
        '-map', '[outv]'
    ])
    
    # Стандартизація відеопотоку (Додано -video_track_timescale 90000)
    cmd.extend([
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        '-crf', str(VIDEO_CRF), '-preset', VIDEO_PRESET,
        '-r', str(FINAL_FPS),
        '-maxrate', VIDEO_MAXRATE, '-bufsize', VIDEO_BUFSIZE,
        '-video_track_timescale', '90000'
    ])
    
    # Стандартизація аудіопотоку (Примусово заганяємо в 44100Hz та Stereo для сумісності з фото)
    if has_audio:
        cmd.extend(['-map', '0:a', '-c:a', 'aac', '-b:a', AUDIO_BITRATE, '-ar', '44100', '-ac', '2'])
    else:
        cmd.extend(['-map', '3:a', '-c:a', 'aac', '-b:a', AUDIO_BITRATE, '-ar', '44100', '-ac', '2', '-shortest'])
        
    cmd.append(output_path)
    
    print(f"🎬 Обробка відео з ШІ-титрами (Адаптивний PNG): {os.path.basename(input_path)}")
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    
    for f in [title_png, meta_png]:
        if os.path.exists(f):
            try: os.remove(f)
            except: pass
            
    return res.returncode == 0


def process_image_item(input_path, output_path, text_info, duration=4.0, target_w=1080, target_h=1920):
    """ОДИН ПРОХІД ОБРОБКИ ФОТО ЧЕРЕЗ PNG-ОВЕРЛЕЇ З ПАРАМЕТРАМИ, ЩО ЗБІГАЮТЬСЯ З ВІДЕО"""
    temp_jpg = output_path + "_pure_canvas.jpg"
    base_name = os.path.basename(input_path).rsplit('.', 1)[0]
    
    try:
        with Image.open(input_path) as img:
            img = ImageOps.exif_transpose(img)
            
            img_w, img_h = img.size
            scale = min(target_w / img_w, target_h / img_h)
            new_w = int(img_w * scale)
            new_h = int(img_h * scale)
            
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            
            canvas = Image.new('RGB', (target_w, target_h), (15, 15, 15))
            offset = ((target_w - img.width) // 2, (target_h - img.height) // 2)
            canvas.paste(img, offset)
            canvas.save(temp_jpg, 'JPEG', quality=95)
            
        title_png, meta_png = generate_tiktok_overlays(text_info, base_name, target_w, target_h)
            
        vf_base = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black"
        filter_complex = f"[0:v]{vf_base}[bg]; [bg][1:v]overlay=0:0:enable='lt(t,6)'[tmp]; [tmp][2:v]overlay=0:0[outv]"
            
        # Усі параметри відео та аудіо тепер ОДИН В ОДИН як у відео (bitrate, maxrate, bufsize, timescale, ar, ac)
        cmd = [
            'ffmpeg', '-y', '-loop', '1', '-i', temp_jpg,
            '-i', title_png,
            '-i', meta_png,
            '-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=44100',
            '-filter_complex', filter_complex,
            '-map', '[outv]', '-map', '3:a',
            '-c:v', 'libx264', '-t', str(duration),
            '-pix_fmt', 'yuv420p', '-crf', str(VIDEO_CRF),
            '-preset', VIDEO_PRESET, '-r', str(FINAL_FPS),
            '-maxrate', VIDEO_MAXRATE, '-bufsize', VIDEO_BUFSIZE,
            '-video_track_timescale', '90000',
            '-c:a', 'aac', '-b:a', AUDIO_BITRATE, '-ar', '44100', '-ac', '2',
            '-shortest',
            output_path
        ]
        
        print(f"📸 Обробка фото з ШІ-титрами (Адаптивний PNG): {os.path.basename(input_path)}")
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        
        for f in [temp_jpg, title_png, meta_png]:
            if os.path.exists(f): 
                try: os.remove(f)
                except: pass
                
        return res.returncode == 0
    except Exception as e:
        print(f"⚠️ Помилка обробки photo {input_path}: {e}")
        if os.path.exists(temp_jpg): os.remove(temp_jpg)
        return False

def fast_concat_videos(video_paths, final_output_path):
    """Миттєво склеює вже оптимізовані відео."""
    list_path = "concat_list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for p in video_paths:
            f.write(f"file '{os.path.abspath(p)}'\n")
            
    cmd = [
        'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', list_path,
        '-c', 'copy',
        final_output_path
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.path.exists(list_path): os.remove(list_path)

def fetch_random_music_from_drive(drive_service=None, music_folder_id=None, temp_dir="downloaded"):
    """
    Вибирає випадковий аудіофайл із папки Google Диску та завантажує його локально.
    Якщо Google Диск порожній або виникла помилка, використовує локальний MUSIC_FALLBACK_PATH.
    """
    # 1. Автоматичне визначення drive_service
    if not drive_service:
        try:
            drive_service = get_gdrive_service()
        except Exception as e:
            print(f"⚠️ [Drive Audio] Не вдалося отримати сервіс Google Диску: {e}")

    # 2. Отримання ID папки з музикою з конфігу (FOLDER_MUSIC_ID або MUSIC_FOLDER_ID)
    folder_id = music_folder_id or getattr(config_tiktok, 'FOLDER_MUSIC_ID', None) or getattr(config_tiktok, 'MUSIC_FOLDER_ID', None)

    if drive_service and folder_id:
        query = f"'{folder_id}' in parents and trashed = false and (mimeType contains 'audio/' or name contains '.mp3' or name contains '.wav' or name contains '.m4a')"
        try:
            results = drive_service.files().list(
                q=query,
                fields="files(id, name)",
                pageSize=100
            ).execute()
            files = results.get('files', [])

            if files:
                selected_file = random.choice(files)
                file_id = selected_file['id']
                file_name = selected_file['name']
                os.makedirs(temp_dir, exist_ok=True)
                local_music_path = os.path.join(temp_dir, f"bg_music_{file_id}.mp3")

                print(f"🎵 [Drive Audio] Завантажуємо фоновий трек з Google Диску: {file_name}...")

                request = drive_service.files().get_media(fileId=file_id)
                with open(local_music_path, 'wb') as fh:
                    downloader = MediaIoBaseDownload(fh, request)
                    done = False
                    while not done:
                        _, done = downloader.next_chunk()

                if os.path.exists(local_music_path) and os.path.getsize(local_music_path) > 0:
                    return local_music_path
            else:
                print("ℹ️ [Drive Audio] Папка з музикою на Google Диску порожня.")
        except Exception as e:
            print(f"⚠️ [Drive Audio] Помилка завантаження фонової музики з Диску: {e}")

    # 3. Фолбек на локальну папку з музикою (якщо є в конфігу)
    if MUSIC_FALLBACK_PATH and os.path.exists(MUSIC_FALLBACK_PATH):
        if os.path.isdir(MUSIC_FALLBACK_PATH):
            tracks = [os.path.join(MUSIC_FALLBACK_PATH, f) for f in os.listdir(MUSIC_FALLBACK_PATH)
                      if f.lower().endswith(('.mp3', '.wav', '.m4a', '.aac'))]
            if tracks:
                selected = random.choice(tracks)
                print(f"🎵 [Local Audio] Використовуємо локальний фоновий трек: {os.path.basename(selected)}")
                return selected
        elif os.path.isfile(MUSIC_FALLBACK_PATH):
            print(f"🎵 [Local Audio] Використовуємо локальний фоновий трек: {os.path.basename(MUSIC_FALLBACK_PATH)}")
            return MUSIC_FALLBACK_PATH

    print("ℹ️ [Audio] Фонова музика не знайдена ні на Google Диску, ні в локальній папці.")
    return None


def add_background_music(input_path, output_path, drive_service=None, music_folder_id=None, music_volume=0.20):
    """
    Накладає фоновий трек (скачаний з Google Диску або з локального фолбеку) на відео.
    Автоматично вираховує тривалість відео, робить зациклення (-stream_loop -1), 
    плавний fade-out в кінці та мікшує з оригінальним звуком.
    """
    # 1. Скачуємо або отримуємо трек
    local_music_path = fetch_random_music_from_drive(drive_service, music_folder_id)
    if not local_music_path or not os.path.exists(local_music_path):
        print("⏩ Публікуємо відео з оригінальним звуком (без фонової музики).")
        return False

    is_temp_downloaded = "bg_music_" in os.path.basename(local_music_path)

    try:
        # 2. Розраховуємо тривалість відео та точку початку fade-out (за 1.5 сек до кінця)
        duration = get_video_duration(input_path)
        if duration <= 0:
            duration = 10.0  # Резервне значення

        fade_out_start = max(0.0, duration - 1.5)

        # 3. Перевіряємо наявність оригінального аудіопотоку
        has_orig_audio = has_audio_stream(input_path)

        cmd = ['ffmpeg', '-y', '-i', input_path, '-stream_loop', '-1', '-i', local_music_path]

        if has_orig_audio:
            filter_complex = (
                f'[1:a]atrim=0:{duration:.2f},afade=t=out:st={fade_out_start:.2f}:d=1.5,volume={music_volume}[bg_audio];'
                f'[0:a][bg_audio]amix=inputs=2:duration=first:dropout_transition=2[aout]'
            )
            cmd.extend([
                '-filter_complex', filter_complex,
                '-map', '0:v', '-map', '[aout]',
                '-c:v', 'copy', '-c:a', 'aac', '-b:a', AUDIO_BITRATE,
                '-shortest', output_path
            ])
        else:
            filter_complex = (
                f'[1:a]atrim=0:{duration:.2f},afade=t=out:st={fade_out_start:.2f}:d=1.5,volume={music_volume}[aout]'
            )
            cmd.extend([
                '-filter_complex', filter_complex,
                '-map', '0:v', '-map', '[aout]',
                '-c:v', 'copy', '-c:a', 'aac', '-b:a', AUDIO_BITRATE,
                '-shortest', output_path
            ])

        print(f"🎬 🎵 Накладення фонової музики (тривалість: {duration:.1f}s, fade-out з {fade_out_start:.1f}s)...")
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        success = (res.returncode == 0) and os.path.exists(output_path) and os.path.getsize(output_path) > 0

        if success:
            print("✅ Фонова музика успішно інтегрована в ролик!")
        else:
            print("⚠️ Не вдалося накласти музику через FFmpeg.")

        return success

    except Exception as e:
        print(f"⚠️ Помилка обробки фонової музики: {e}")
        return False
    finally:
        # Автоматичне прибирання: видаляємо тимчасово скачаний MP3-файл з диска
        if is_temp_downloaded and os.path.exists(local_music_path):
            try:
                os.remove(local_music_path)
            except Exception:
                pass
