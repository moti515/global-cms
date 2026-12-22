"""
================================================================================
⚙️ МОДУЛЬ КОНФІГУРАЦІЇ ТА ЛОКАЛІЗАЦІЇ (ENV, DB, Translation Config)
================================================================================

ОПИС РОБОТИ МОДУЛЯ:
 1. Системні змінні оточення (ENV): Безпечно отримує секретні ключі API Meta, 
    Gemini AI, ImageKit, ImgBB та Google Service Account з GitHub Secrets.
 2. Таблиці та формати: Зберігає ID Google Таблиці, назви вкладок та валідні розширення.
 3. Мультимовність (LANG_CONFIG): Містить локалізовані фрази для UK, EN, DE мов.
 4. База брендів (COMPANIES_DB): Містить сопоставлення виробників меблів з їхніми 
    соціальними акаунтами, посиланнями та тегами для автопідстановки у дописи.

================================================================================
"""

import os

# ⚙️ СИСТЕМНІ ЗМІННІ (GitHub Actions / ENV)
IG_USER_ID = os.environ.get("IG_USER_ID")
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
IMAGEKIT_PRIVATE_KEY = os.environ.get("IMAGEKIT_PRIVATE_KEY")
IMGBB_API_KEY = os.environ.get("IMGBB_API_KEY")
GDRIVE_SERVICE_ACCOUNT_KEY = os.environ.get("GDRIVE_SERVICE_ACCOUNT_KEY")

# Meta Graph API: Instagram-сторіс уже працюють на v26.0; пости уніфіковано з ними.
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v26.0")

# GitHub-staging для Instagram (та сама технічна гілка, що й у сторіс).
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")
GITHUB_RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
GITHUB_STAGING_BRANCH = os.environ.get("GITHUB_STAGING_BRANCH", "tmp-story-assets")

# Опційний безкоштовний резерв Cloudinary. Без цих ENV код його просто пропускає;
# новий акаунт автоматично не реєструється.
CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET")

# Processed-media cache між запусками GitHub Actions. Workflow відновлює й
# зберігає цей каталог через actions/cache; у ньому лише готове медіа для
# публікації та кадр відео, без секретів. Версію піднімати при зміні правил
# обробки, щоб старі результати не використовувалися повторно.
MEDIA_PROCESSOR_VERSION = "mebli-media-v2"
PROCESSED_MEDIA_CACHE_DIR = os.environ.get(
    "PROCESSED_MEDIA_CACHE_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 ".cache", "mebli-processed-media"),
)
PROCESSED_MEDIA_CACHE_MAX_BYTES = int(os.environ.get(
    "PROCESSED_MEDIA_CACHE_MAX_BYTES", str(1024 * 1024 * 1024)))
PROCESSED_MEDIA_CACHE_MAX_ENTRIES = int(os.environ.get(
    "PROCESSED_MEDIA_CACHE_MAX_ENTRIES", "200"))
PROCESSED_MEDIA_CACHE_MAX_AGE_DAYS = int(os.environ.get(
    "PROCESSED_MEDIA_CACHE_MAX_AGE_DAYS", "30"))

# Gemini: основний список моделей щоразу будується динамічно з models.list()
# акаунта, щоб нові назви підхоплювалися без правки коду. Цей явний список —
# лише fallback, якщо опитування впало або не дало жодної придатної моделі.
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

# 📊 КОНФІГУРАЦІЯ ТАБЛИЦЬ
SPREADSHEET_ID = '1dPObaOYc2C_NuDfgaFXMM9KByjGAVrIiOsiOuY6c6v0'
TAB_NAME = "Меблі"
SCOPES = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/spreadsheets']

# 📁 ФОРМАТИ ФАЙЛІВ
VALID_MEDIA_EXTENSIONS = ('.gif', '.heic', '.heif', '.jpeg', '.jpg', '.mp4', '.png', '.webp', '.mov', '.avi')

# 🌍 ЦЕНТРАЛІЗОВАНА ЛОКАЛІЗАЦІЯ ІНТЕРФЕЙСУ ПОСТІВ
LANG_CONFIG = {
    0: {  # 🇺🇦 Українська
        "year": "Рік", 
        "brand": "Виробник", 
        "loc": "Локація", 
        "assembly": "Монтаж: Меблі, які ми допомагали створювати (професійний монтаж)", 
        "concept": "Концепт: Цікаві меблеві рішення, тренди та ідеї з усього світу", 
        "ergonomics": "Ергономіка та проектування: Корисні стандарти та розміри, яких варто дотримуватися при проектуванні меблів.",
        "link_in_bio": "🔗 Посилання на портфоліо — у шапці нашого профілю!",
        "fallback_caption": "Чудова робота нашої команди! Як вам результат? 👇😊",
        "fallback_captions": [
            "Чудова робота нашої команди! Як вам результат? 👇😊",
            "Ще один меблевий проєкт, де деталі вирішують усе. 👇",
            "Точність, матеріали й трохи магії майстерні. Як вам? ✨",
        ],
        "no_gemini_caption": "Якісні меблі для вашого затишку! 👇✨ #меблі #інтерєр"
    },
    1: {  # 🇬🇧 Англійська
        "year": "Year", 
        "brand": "Manufacturer", 
        "loc": "Location", 
        "assembly": "Assembly: Furniture we helped assemble (professional installation)", 
        "concept": "Concept: Interesting furniture solutions, trends, and ideas from around the world", 
        "ergonomics": "Ergonomics and Design: Useful standards and dimensions to follow when designing furniture.",
        "link_in_bio": "🔗 Portfolio link is in our bio!",
        "fallback_caption": "Great work by our team! How do you like the result? 👇😊",
        "fallback_captions": [
            "Great work by our team! How do you like the result? 👇😊",
            "Another furniture project where the details make the difference. 👇",
            "Precision, materials and a little workshop magic. What do you think? ✨",
        ],
        "no_gemini_caption": "Quality furniture for your comfort! 👇✨ #furniture #interiordesign"
    },
    2: {  # 🇩🇪 Німецька
        "year": "Jahr", 
        "brand": "Hersteller", 
        "loc": "Standort", 
        "assembly": "Montage: Möbel, bei deren Montage wir mitgewirkt haben (professioneller Aufbau)", 
        "concept": "Konzept: Interessante Möbellösungen, Trends und Ideen aus aller Welt", 
        "ergonomics": "Ergonomie und Konstruktion: Nützliche Standards und Maße, die bei der Möbelkonstruktion beachtet werden sollten.",
        "link_in_bio": "🔗 Link zum Portfolio finden Sie in unserer Bio!",
        "fallback_caption": "Tolle Arbeit unseres Teams! Wie gefällt Ihnen das Ergebnis? 👇😊",
        "fallback_captions": [
            "Tolle Arbeit unseres Teams! Wie gefällt Ihnen das Ergebnis? 👇😊",
            "Noch ein Möbelprojekt, bei dem die Details den Unterschied machen. 👇",
            "Präzision, Materialien und ein bisschen Werkstattmagie. Was meinen Sie? ✨",
        ],
        "no_gemini_caption": "Qualitätsmöbel für Ihr gemütliches Zuhause! 👇✨ #moebel #interieur"
    }
}

# 🏢 ГЛОБАЛЬНА БАЗА ДАНИХ КОМПАНІЙ ТА КАТЕГОРІЙ
COMPANIES_DB = {
    "goncharenko": {
        "names": {0: "Олександр Гончаренко", 1: "Oleksandr Goncharenko", 2: "Oleksandr Goncharenko"},
        "links": ["📸 Instagram: instagr.am/goncharenko8721"],
        "ig_handle": "@goncharenko8721"
    },
    "gurov": {
        "names": {0: "Андрій Гуров", 1: "Andrii Gurov", 2: "Andrii Gurov"},
        "links": ["🌐 Facebook: fb.com/andrej.gurov.755581"],
        "ig_handle": "@gurov_andrey0612"
    },
    "solovey": {
        "names": {0: "Студія меблів «Соловей»", 1: "Solovey Furniture Studio", 2: "Möbelstudio Solovey"},
        "links": ["📸 Instagram: instagr.am/meblisolovei"],
        "ig_handle": "@meblisolovei"
    },
    "furniture park": {
        "names": {0: "Меблевий парк", 1: "Furniture Park", 2: "Furniture Park"},
        "links": [
            "📸 Instagram: instagr.am/meblevyi_park",
            "📸 Instagram: instagr.am/meblovo_ukraine",
            "📢 Telegram: t.me/Meblevyi_park",
            "📸 Instagram: instagr.am/renovaelite"
        ],
        "ig_handle": ["@meblevyi_park", "@meblovo_ukraine", "@renovaelite"]
    }
}
