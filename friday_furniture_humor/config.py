import os

# ⚙️ META API CONSTRAINTS & CREDENTIALS
IG_USER_ID = os.environ.get("IG_USER_ID")
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN")

# Meta Graph API: уніфіковано з меблевими постами/сторіс (v26.0 замість v19.0).
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v26.0")

# 📊 GOOGLE SPREADSHEET CONFIG
SPREADSHEET_ID = '1dPObaOYc2C_NuDfgaFXMM9KByjGAVrIiOsiOuY6c6v0'
SCOPES = [
    'https://www.googleapis.com/auth/drive',
    'https://www.googleapis.com/auth/spreadsheets'
]

# 🤖 GEMINI API & MODELS
# Основний список моделей щоразу будується динамічно з models.list() акаунта
# (див. gemini_models.discover_gemini_models): нові назви підхоплюються без
# правки коду, порядок — від найлегших (flash-lite) до вищих. Цей явний
# список — лише fallback, якщо опитування впало або не дало придатних моделей.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
]
GEMINI_FALLBACK_MODELS = GEMINI_MODELS
GEMINI_MAX_MODEL_ATTEMPTS = 6
GEMINI_REQUEST_TIMEOUT_MS = 25_000
GEMINI_TOTAL_BUDGET_SECONDS = 90
# Пам'ять про проблемні моделі між запусками: маленький JSON у тому самому
# Actions cache, що й processed-media (prune медіа-кешу чужі файли не чіпає).
# models.list() може повертати модель, яка вже недоступна акаунту (404
# "no longer available"), тому таку модель не смикаємо на кожному запуску.
GEMINI_MODEL_HEALTH_FILENAME = "gemini-model-health.json"
GEMINI_COOLDOWN_NOT_FOUND_SECONDS = 30 * 24 * 3600   # 404: модель мертва
GEMINI_COOLDOWN_QUOTA_SECONDS = 6 * 3600             # 429: ліміт/квота
GEMINI_COOLDOWN_TRANSIENT_SECONDS = 3600             # 408/5xx: тимчасовий збій

# 🗂️ FILE EXTENSIONS
VALID_MEDIA_EXTENSIONS = ('.gif', '.heic', '.heif', '.jpeg', '.jpg', '.mp4', '.png', '.webp')
DOCUMENT_EXTENSIONS = ('.pdf', '.doc', '.docx', '.djvu', '.txt', '.rtf', '.fb2', '.epub')

# ☁️ EXTERNAL HOSTING KEYS
IMAGEKIT_PRIVATE_KEY = os.environ.get("IMAGEKIT_PRIVATE_KEY")
IMGBB_API_KEY = os.environ.get("IMGBB_API_KEY")

# GitHub-staging для Instagram (та сама технічна гілка, що й у меблевих
# постах/сторіс). Workflow передає GITHUB_TOKEN/GITHUB_REPOSITORY.
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")
GITHUB_RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
GITHUB_STAGING_BRANCH = os.environ.get("GITHUB_STAGING_BRANCH", "tmp-story-assets")

# Опційний безкоштовний резерв Cloudinary. Без цих ENV код його просто
# пропускає; новий акаунт автоматично не реєструється.
CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET")

# 📁 LOCAL DIRECTORY FOR TEMP STORAGE
TEMP_MEDIA_DIR = 'temp_media'

# Processed-media cache між запусками GitHub Actions. Workflow відновлює й
# зберігає цей каталог через actions/cache; у ньому лише готове до публікації
# медіа (частини сторіс/пост) і кадр відео, без секретів. Версію піднімати
# при зміні правил обробки, щоб старі результати не використовувалися повторно.
MEDIA_PROCESSOR_VERSION = "friday-humor-media-v1"
PROCESSED_MEDIA_CACHE_DIR = os.environ.get(
    "PROCESSED_MEDIA_CACHE_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 ".cache", "friday-humor-processed-media"),
)
PROCESSED_MEDIA_CACHE_MAX_BYTES = int(os.environ.get(
    "PROCESSED_MEDIA_CACHE_MAX_BYTES", str(1024 * 1024 * 1024)))
PROCESSED_MEDIA_CACHE_MAX_ENTRIES = int(os.environ.get(
    "PROCESSED_MEDIA_CACHE_MAX_ENTRIES", "200"))
PROCESSED_MEDIA_CACHE_MAX_AGE_DAYS = int(os.environ.get(
    "PROCESSED_MEDIA_CACHE_MAX_AGE_DAYS", "30"))
