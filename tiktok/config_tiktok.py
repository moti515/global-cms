import os
from PIL import Image

# Трюк для сумісності старого MoviePy з новим Pillow в Python 3.12+
if not hasattr(Image, 'ANTIALIAS'):
    if not hasattr(Image, 'Resampling'):
        Image.Resampling = Image
    Image.ANTIALIAS = Image.Resampling.LANCZOS

FOLDER_INPUT_ID = '19wPAbTuyGGqMI4twWXfU5gfs-vk2Ru_G'
FOLDER_TRASH_ID = '1L3veD90e7Fr1acwlK7PmhSs_JrofyT6N'

# Зчитуємо ID папки з музикою з GitHub Secrets
FOLDER_MUSIC_ID = os.environ.get('MUSIC_FOLDER_ID')
MUSIC_FOLDER_ID = FOLDER_MUSIC_ID

FINAL_FPS = 30        

# Локальна папка як фолбек (резервний варіант, якщо на Диску немає музики)
MUSIC_FALLBACK_PATH = 'music'

# Підтримувані формати медіа
VALID_EXTENSIONS = (
    '.3gp', '.avi', '.gif', '.heic', '.heif', '.jpeg', '.jpg', 
    '.mkv', '.mov', '.mp4', '.mpeg', '.mpg', '.tif', '.tiff', '.webp', '.png'
)

# 🤖 GEMINI: динамічне опитування моделей (gemini_models.py), hardcoded — лише fallback
GEMINI_FALLBACK_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-3.5-flash",
]
GEMINI_MAX_MODEL_ATTEMPTS = 6
GEMINI_REQUEST_TIMEOUT_MS = 25_000
GEMINI_TOTAL_BUDGET_SECONDS = 90
GEMINI_HEALTH_DIR = os.environ.get(
    "GEMINI_HEALTH_DIR", os.path.join(os.path.expanduser("~"), ".cache", "tiktok-gemini"))
GEMINI_MODEL_HEALTH_FILENAME = "gemini-model-health.json"
GEMINI_COOLDOWN_NOT_FOUND_SECONDS = 30 * 24 * 3600   # 404: модель мертва
GEMINI_COOLDOWN_QUOTA_SECONDS = 6 * 3600             # 429: ліміт/квота
GEMINI_COOLDOWN_TRANSIENT_SECONDS = 3600             # 408/5xx: тимчасовий збій

# 🎬 Якість публікації: кодування за якістю (CRF), а не низьким бітрейтом.
# Стискається лише кадр для Gemini; ролик для TikTok — максимально якісний.
VIDEO_CRF = 18
VIDEO_PRESET = "fast"
VIDEO_MAXRATE = "12000k"
VIDEO_BUFSIZE = "24000k"
AUDIO_BITRATE = "192k"
