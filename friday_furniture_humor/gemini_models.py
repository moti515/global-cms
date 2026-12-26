"""Gemini: динамічне опитування моделей, каскад і пам'ять про впалі моделі.

Адаптовано з mebli_insta_facebook_post/service_manager_meta_post.py
(перевірена логіка меблевих постів):

 - Кожен запуск опитує models.list() акаунта: нові назви підхоплюються без
   правки коду. Лишаються лише gemini-* моделі з generateContent класів
   lite/flash/pro; спеціалізовані image/audio/live/embedding тощо
   відсікаються. Порядок — від найлегших (flash-lite) до вищих.
 - Hardcoded список у config — лише fallback, якщо опитування впало або не
   дало жодної придатної моделі.
 - Помилки класифікуються: 429/404 → наступна модель; 400 → один спрощений
   повтор і fallback; 401/403 → стоп каскаду (проблема ключа, не моделі);
   408/5xx/невідома → один повтор тієї ж моделі.
 - Впалі моделі запам'ятовуються між запусками у gemini-model-health.json
   в Actions cache: 404 пропускається 30 днів, 429 — 6 год, 408/5xx — 1 год.
   Cap спроб застосовується після фільтра cooldown, щоб мертві моделі не
   витісняли живі. Якщо в cooldown усі — пробуємо найлегші попри cooldown.
   Успіх знімає запис. Битий/відсутній файл стану запуск не валить.
 - Бюджет: таймаут запиту 25 c, загальний бюджет генерації 90 c.
"""

import json
import os
import random
import re
import time
import uuid

from google import genai
from google.genai import types

import config

# Яка модель дала останній підпис (для рядка RESULT у лозі).
LAST_CAPTION_MODEL = None
LAST_CAPTION_PROVIDER = None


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



def generate_caption_text(prompt: str, image_bytes: bytes, validate) -> str | None:
    """Генерує підпис каскадом моделей; None — якщо жодна не дала валідного.

    validate(text) -> bool вирішує, чи відповідь придатна (формат підпису
    знає ai_generator). Публікація через Gemini не падає: викликач у крайньому
    разі ставить резервний підпис.
    """
    global LAST_CAPTION_MODEL, LAST_CAPTION_PROVIDER
    LAST_CAPTION_MODEL = None
    LAST_CAPTION_PROVIDER = None
    gemini_key = os.environ.get("GEMINI_API_KEY") or config.GEMINI_API_KEY
    if not gemini_key:
        LAST_CAPTION_PROVIDER = 'fallback-no-key'
        return None

    def contents(simplified=False):
        return [prompt, types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")]

    deadline = time.monotonic() + config.GEMINI_TOTAL_BUDGET_SECONDS
    try:
        client = genai.Client(api_key=gemini_key)
        models_to_try = _gemini_models_to_try(client)
        if not models_to_try:
            print("⚠️ Немає жодної придатної моделі Gemini.")
            LAST_CAPTION_PROVIDER = 'fallback-no-model'
            return None

        gen_config = _gemini_config()
        invalid_answers = 0
        for model_id in models_to_try[:config.GEMINI_MAX_MODEL_ATTEMPTS]:
            attempt = 0
            simplified_400 = False
            while attempt < 2:
                if time.monotonic() >= deadline:
                    print("⚠️ Бюджет часу генерації Gemini вичерпано.")
                    LAST_CAPTION_PROVIDER = 'fallback-timeout'
                    return None
                attempt += 1
                started = time.monotonic()
                try:
                    print(f"🚀 Gemini: модель {model_id}, спроба {attempt}...")
                    response = client.models.generate_content(
                        model=model_id, contents=contents(simplified_400),
                        config=gen_config)
                    elapsed = time.monotonic() - started
                    text = (getattr(response, 'text', '') or '').strip()
                    if validate(text):
                        LAST_CAPTION_MODEL = model_id
                        LAST_CAPTION_PROVIDER = 'gemini'
                        _clear_gemini_model_health(model_id)
                        print(f"✅ Gemini: підпис дала модель {model_id} за {elapsed:.1f} c.")
                        return text
                    invalid_answers += 1
                    print(f"⚠️ Gemini: модель {model_id} дала порожню/невалідну "
                          f"відповідь за {elapsed:.1f} c.")
                    if invalid_answers >= 2:
                        LAST_CAPTION_PROVIDER = 'fallback-invalid'
                        return None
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
                        return None
                    if status == 400:
                        if not simplified_400 and attempt == 1:
                            simplified_400 = True
                            print("↩️ Gemini: повторюємо один раз зі спрощеним входом.")
                            continue
                        LAST_CAPTION_PROVIDER = 'fallback-bad-request'
                        return None
                    if status in (429, 404):
                        break
                    if status in (408, 500, 502, 503, 504) or status is None:
                        if attempt == 1:
                            time.sleep(2 + random.random() * 3)
                            continue
                        break
                    break

        print("⚠️ Жодна модель Gemini не дала валідного підпису.")
        LAST_CAPTION_PROVIDER = 'fallback-all-models'
        return None
    except Exception as e:
        print(f"⚠️ Критична помилка Gemini: {_gemini_error_reason(e)}")
        LAST_CAPTION_PROVIDER = 'fallback-error'
        return None
