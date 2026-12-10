import html
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone

import requests
from apify_client import ApifyClient

# Вся конфигурация (секреты, списки, лимиты, таймауты) — в config.py
from config import (
    ACTOR_ID,
    APIFY_TOKEN,
    ARTICLE_PREVIEW_LIMIT,
    BLOCK_PHRASES,
    CAPTION_LIMIT,
    CAPTION_SAFE,
    CARD_DESCRIPTION_LIMIT,
    DOWNLOAD_TIMEOUT,
    FIRST_RUN_WINDOW_MIN,
    MAX_ITEMS,
    MAX_ITEMS_PER_TARGET,
    MAX_LOOKBACK_MIN,
    MAX_RETRIES,
    MEDIA_MIN_SIZE_PHOTO,
    MEDIA_MIN_SIZE_VIDEO,
    OVERLAP_MIN,
    POLL_MAX_OPTIONS,
    POLL_OPTION_LIMIT,
    POLL_QUESTION_LIMIT,
    PROXY_URL,
    QUERY_TYPE,
    RESOLVE_TCO_TIMEOUT,
    RETRY_DELAY_SEC,
    SENT_IDS_FILE,
    SKIP_REPLIES,
    SKIP_RETWEETS,
    STATE_FILE,
    SYNDICATION_TIMEOUT,
    TCO_RE,
    TG_BOT_TOKEN,
    TG_CHAT_ID,
    TG_MAX_UPLOAD_BYTES,
    TG_MEDIA_GROUP_LIMIT,
    TG_MEDIA_TIMEOUT,
    TG_TEXT_TIMEOUT,
    TRANSLATE_SHOW_ORIGINAL,
    TRANSLATE_TIMEOUT,
    TRANSLATE_TO,
    TWITTER_HANDLES,
)

UTC = timezone.utc  # noqa: UP017


# Глобальная сессия для сохранения cookies и заголовков между запросами
SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "image/*,video/*,*/*",
        "Referer": "https://x.com/",
    }
)

# --- Управление прокси ---
if PROXY_URL:
    # Явный прокси из .env — используем его для всех запросов
    SESSION.proxies.update({"http": PROXY_URL, "https": PROXY_URL})
    print(f"🌐 Исходящий трафик через прокси: {PROXY_URL}")
else:
    # Ничего не задано — игнорируем системные прокси-настройки.
    # Это спасает VPS от случайного подхвата окружения и делает поведение детерминированным.
    SESSION.trust_env = False
    print("🌐 Работаем без прокси (системные прокси-настройки игнорируются)")


def request_with_retry(
    method, url, retries=MAX_RETRIES, delay=RETRY_DELAY_SEC, **kwargs
):
    """Обёртка с ретраями поверх сессии. Возвращает response или выбрасывает исключение."""
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            resp = SESSION.request(method, url, **kwargs)
            return resp
        except requests.exceptions.RequestException as e:
            last_exc = e
            kind = (
                "ProxyError — проверь прокси/VPN"
                if isinstance(e, requests.exceptions.ProxyError)
                else type(e).__name__
            )
            print(f"  ⚠ Попытка {attempt}/{retries} не удалась ({kind})")
            if attempt < retries:
                time.sleep(delay)
    raise last_exc


# Маппинг MIME-типов в расширения файлов
MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
}


def load_sent_ids():
    try:
        with open(SENT_IDS_FILE, "r", encoding="utf-8") as f:
            return set(f.read().splitlines())
    except FileNotFoundError:
        return set()


def save_sent_id(tweet_id):
    with open(SENT_IDS_FILE, "a", encoding="utf-8") as f:
        f.write(f"{tweet_id}\n")

    # Периодическая обрезка файла, чтобы он рос бесконечно (~1 МБ ≈ 100 тыс. ID)
    try:
        if os.path.getsize(SENT_IDS_FILE) > 1_000_000:
            with open(SENT_IDS_FILE, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            with open(SENT_IDS_FILE, "w", encoding="utf-8") as f:
                f.write("\n".join(lines[-20_000:]) + "\n")
    except OSError:
        pass


def load_last_run_ts():
    """Возвращает время последнего УСПЕШНОГО запуска (epoch) или None."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return float(json.load(f).get("last_success_ts"))
    except (FileNotFoundError, ValueError, KeyError, OSError):
        return None


def save_last_run_ts(ts=None):
    """Фиксирует успешный запуск. Вызывается ТОЛЬКО после успешной выборки из Apify."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_success_ts": ts if ts is not None else time.time()}, f)


def compute_since_time():
    """
    Вычисляет sinceTime для текущего запуска.

    Логика:
      - первый запуск (нет состояния): окно FIRST_RUN_WINDOW_MIN минут;
      - обычный запуск: от последнего успешного запуска минус OVERLAP_MIN перекрытия;
      - после долгого простоя: не дальше MAX_LOOKBACK_MIN минут назад,
        чтобы одним махом не залить в канал сотни старых постов
        (лимит maxItems всё равно срежет лишнее).
    """
    now = datetime.now(UTC)
    last_ts = load_last_run_ts()

    if last_ts is None:
        since = now - timedelta(minutes=FIRST_RUN_WINDOW_MIN)
    else:
        since = datetime.fromtimestamp(last_ts, tz=UTC) - timedelta(minutes=OVERLAP_MIN)
        floor = now - timedelta(minutes=MAX_LOOKBACK_MIN)
        since = max(since, floor)

    print(
        f"⏱ Окно выборки: с {since.strftime('%Y-%m-%dT%H:%M:%SZ')} (текущее UTC: {now.strftime('%H:%M:%S')})"
    )
    return since.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_extension_from_content_type(content_type):
    """Определяет расширение файла по заголовку Content-Type"""
    if not content_type:
        return None
    mime = content_type.split(";")[0].strip().lower()
    return MIME_TO_EXT.get(mime)


def pick_video_variants(variants):
    """
    Возвращает список URL видео-вариантов, отсортированный ПО УБЫВАНИЮ битрейта
    (только mp4, если есть; иначе любые с URL).
    Первый элемент — лучшее качество. Перебор идёт вниз, пока файл не влезет
    в лимит загрузки Telegram (TG_MAX_UPLOAD_BYTES).
    """
    if not variants:
        return []
    mp4s = [
        v
        for v in variants
        if isinstance(v, dict)
        and "video/mp4" in (v.get("content_type") or v.get("contentType") or "")
        and v.get("url")
    ]
    if mp4s:
        mp4s.sort(key=lambda v: v.get("bitrate") or 0, reverse=True)
        return [v["url"] for v in mp4s]
    # fallback: любые варианты с URL
    return [v["url"] for v in variants if isinstance(v, dict) and v.get("url")]


def pick_best_video_variant(variants):
    """Лучший (самый качественный) вариант видео — первый из pick_video_variants."""
    urls = pick_video_variants(variants)
    return urls[0] if urls else None


def _extract_media_entry(m):
    """
    (candidates, type, thumb) для ОДНОГО элемента media из данных твита.
    candidates — список URL-кандидатов для скачивания (для видео — все варианты
    от лучшего качества к худшему, чтобы подобрать влезающее в лимит Telegram).
    thumb — превью-картинка (крайний запасной вариант). Для фото thumb = сам URL.
    Возвращает (None, None, None), если прямых URL нет.
    """
    if not isinstance(m, dict):
        # Если медиа задано строкой и это не t.co — используем его
        if isinstance(m, str) and "t.co" not in m:
            return [m], "photo", None
        return None, None, None

    media_type = m.get("type", "photo")

    # Для видео — только прямые mp4 из вариантов. НИКОГДА не отдаём превью
    # с типом "video": sendVideo отвергнет JPEG.
    if media_type in ("video", "animated_gif"):
        video_info = m.get("video_info") or {}
        variants = video_info.get("variants") or m.get("variants") or []
        candidates = pick_video_variants(variants)
        if not candidates:
            single = m.get("video_url") or m.get("video")
            candidates = [single] if single and "t.co" not in single else []
        thumb = m.get("media_url_https") or m.get("media_url")
        if candidates:
            return (
                candidates,
                "video",
                (thumb if thumb and "t.co" not in thumb else None),
            )
        return None, None, None

    # Прямые URL картинки (pbs.twimg.com) — t.co не годится
    photo_url = m.get("media_url_https") or m.get("media_url") or m.get("photo_url")
    if photo_url and "t.co" not in photo_url:
        return [photo_url], "photo", photo_url

    return None, None, None


def get_all_media(item):
    """
    Извлекает ПРЯМЫЕ URL ВСЕХ медиа твита из данных Apify (без t.co).
    Возвращает список (candidates, type, thumb), где candidates — список URL
    от лучшего качества к худшему (для видео) или одиночный URL (для фото).
    """
    media_list = item.get("media") or item.get("mediaDetails") or []
    if not media_list or not isinstance(media_list, list):
        return []

    result = []
    for m in media_list:
        candidates, m_type, thumb = _extract_media_entry(m)
        if candidates:
            result.append((candidates, m_type, thumb))
    return result


def get_thumbnail(item):
    """Превью-картинка твита — крайний запасной вариант, если и Apify, и
    syndication не дали ни mp4, ни фото. Отправим её как фото, а не текстом."""
    media_list = item.get("media") or item.get("mediaDetails") or []
    if media_list and isinstance(media_list[0], dict):
        url = media_list[0].get("media_url_https") or media_list[0].get("media_url")
        if url and "t.co" not in url:
            return url
    return None


def fetch_media_via_syndication(tweet_id):
    """
    Резервный способ: публичный syndication API X.
    Возвращает список (url, type) для ВСЕХ медиа твита (может быть пустым).
    """
    url = (
        f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=x&lang=ru"
    )
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ Syndication API вернул {resp.status_code}")
            return []

        data = resp.json()
        details = data.get("mediaDetails") or data.get("media") or []
        if not details or not isinstance(details, list):
            return []

        result = []
        for m in details:
            m_candidates, m_type, m_thumb = _extract_media_entry(m)
            if m_candidates:
                result.append((m_candidates, m_type, m_thumb))
        return result
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка syndication API: {e}")
        return []


def fetch_media_via_fxtwitter(tweet_id):
    """
    Четвёртый резерв: публичный API fxtwitter (api.fxtwitter.com).
    Стабильно отдаёт прямые ссылки на фото и видео, когда Apify вернул
    только t.co, а syndication не ответил / не дал медиа.
    Возвращает список (candidates, type, thumb).
    """
    url = f"https://api.fxtwitter.com/status/{tweet_id}"
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ fxtwitter API вернул {resp.status_code}")
            return []

        data = resp.json()
        tweet = data.get("tweet") or {}
        media = tweet.get("media") or {}

        result = []
        for m in media.get("photos") or []:
            u = m.get("url")
            if u and "t.co" not in u:
                result.append(([u], "photo", u))
        for m in media.get("videos") or []:
            u = m.get("url")
            if u and "t.co" not in u:
                thumb = m.get("thumbnail_url") or m.get("thumbnail")
                result.append(
                    ([u], "video", thumb if thumb and "t.co" not in thumb else None)
                )
        return result
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка fxtwitter API: {e}")
        return []


# ============================================================
# Опросы: в X твит может быть голосованием (карточка pollNchoice).
# Опрос — это НЕ медиа и не текст: без отдельных функций он теряется,
# и в канал уходит пустой вопрос без вариантов ответов.
# ============================================================


def parse_card_binding_values(values):
    """
    Разбирает binding_values карточки опроса (syndication API и данные Apify):
    choice1_label, choice2_label, ... — варианты голосования.
    Возвращает список строк или None, если опроса нет.
    """
    if not isinstance(values, dict):
        return None

    options = []
    for i in range(1, POLL_MAX_OPTIONS + 1):
        label = values.get(f"choice{i}_label")
        if not isinstance(label, dict):
            break
        text = label.get("string_value")
        if not text:
            break
        options.append(str(text))

    # Опрос — минимум два варианта
    return options if len(options) >= 2 else None


def extract_poll_from_item(item):
    """
    Опрос из данных Apify, если актор его передал. Поддерживаем две формы:
      1) item["poll"] с choices/options [{label, ...}] или списком строк;
      2) item["card"]["binding_values"] — как в syndication API.
    Возвращает список вариантов или None.
    """
    poll = item.get("poll")
    if isinstance(poll, dict):
        choices = poll.get("choices") or poll.get("options") or []
        options = []
        for c in choices:
            if isinstance(c, dict) and c.get("label"):
                options.append(str(c["label"]))
            elif isinstance(c, str) and c:
                options.append(c)
        if len(options) >= 2:
            return options

    card = item.get("card")
    if isinstance(card, dict):
        options = parse_card_binding_values(card.get("binding_values"))
        if options:
            return options

    return None


def fetch_poll_via_fxtwitter(tweet_id):
    """
    Опрос из публичного API fxtwitter (тот же эндпоинт, что в fetch_media_via_fxtwitter):
    tweet.poll.choices = [{label, count, percentage}, ...].
    Возвращает список вариантов или None.
    """
    url = f"https://api.fxtwitter.com/status/{tweet_id}"
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ fxtwitter (poll) вернул {resp.status_code}")
            return None

        tweet = resp.json().get("tweet") or {}
        choices = (tweet.get("poll") or {}).get("choices") or []
        options = [
            str(c["label"]) for c in choices if isinstance(c, dict) and c.get("label")
        ]
        return options if len(options) >= 2 else None
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка fxtwitter (poll): {e}")
        return None


def fetch_poll_via_syndication(tweet_id):
    """
    Опрос из syndication API: варианты лежат в card.binding_values
    (choice1_label, choice2_label, ...) — это то же поле card, которое
    fetch_media_via_syndication сейчас читает и выбрасывает.
    Возвращает список вариантов или None.
    """
    url = (
        f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=x&lang=ru"
    )
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ Syndication (poll) вернул {resp.status_code}")
            return None

        card = resp.json().get("card") or {}
        options = parse_card_binding_values(card.get("binding_values"))
        return options if options else None
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка syndication (poll): {e}")
        return None


def resolve_poll(item, tweet_id):
    """
    Определяет, является ли твит опросом, и возвращает список вариантов.
    Вызывается ТОЛЬКО для твитов без медиа: в X опрос нельзя приложить
    к фото/видео, поэтому у твита с медиа опроса быть не может —
    лишние запросы к API не делаем.
    Стратегия: 1) данные Apify; 2) fxtwitter; 3) syndication card.
    Возвращает список строк-вариантов или None.
    """
    options = extract_poll_from_item(item)
    if options:
        return options

    options = fetch_poll_via_fxtwitter(tweet_id)
    if options:
        return options

    return fetch_poll_via_syndication(tweet_id)


# ============================================================
# Лонгриды (X Article): твит-статья часто не имеет собственного текста —
# только t.co ссылку, которую вырезает TCO_RE, поэтому в канал уходил пустой
# пост. Заголовок, превью и обложка лежат в поле article тех же ответов API.
# Лонгрид может идти и с текстом автора (комментарий), поэтому проверка
# выполняется на каждом твите без медиа, а не только при пустом тексте.
# ============================================================


def _trim_preview(text, limit):
    """Схлопывает пробелы и обрезает текст до лимита по границе слова (с '...')."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "..."


def _article_from_dict(data):
    """
    Извлекает (title, preview, cover_url) из dict статьи. Форма одинакова
    у fxtwitter и syndication: {title, preview_text, cover_media}; поддержана
    и упрощённая {title, preview}. Возвращает None, если заголовка нет.
    """
    if not isinstance(data, dict):
        return None

    title = data.get("title")
    if not title:
        return None

    preview = data.get("preview_text") or data.get("preview") or ""

    cover = None
    cover_media = data.get("cover_media") or data.get("coverMedia") or {}
    if isinstance(cover_media, dict):
        info = cover_media.get("media_info") or cover_media.get("mediaInfo") or {}
        if isinstance(info, dict):
            cover = info.get("original_img_url") or info.get("originalImgUrl")
        cover = cover or cover_media.get("original_img_url") or cover_media.get("url")
    cover = cover or data.get("cover_url")
    if cover and "t.co" in cover:
        cover = None

    return {"title": str(title), "preview": preview, "cover": cover}


def extract_article_from_item(item):
    """X Article из данных Apify, если актор передал item["article"]."""
    return _article_from_dict(item.get("article"))


def fetch_article_via_fxtwitter(tweet_id):
    """
    Лонгрид из публичного API fxtwitter: tweet.article =
    {title, preview_text, cover_media}. Возвращает dict или None.
    """
    url = f"https://api.fxtwitter.com/status/{tweet_id}"
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ fxtwitter (article) вернул {resp.status_code}")
            return None

        tweet = resp.json().get("tweet") or {}
        return _article_from_dict(tweet.get("article"))
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка fxtwitter (article): {e}")
        return None


def fetch_article_via_syndication(tweet_id):
    """
    Лонгрид из syndication API: поле article той же формы
    {title, preview_text, cover_media}. Возвращает dict или None.
    """
    url = (
        f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=x&lang=ru"
    )
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ Syndication (article) вернул {resp.status_code}")
            return None

        return _article_from_dict(resp.json().get("article"))
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка syndication (article): {e}")
        return None


def resolve_article(item, tweet_id):
    """
    Определяет, является ли твит лонгридом (X Article), и возвращает данные
    статьи: {title, preview, cover}. Стратегия: 1) данные Apify;
    2) fxtwitter; 3) syndication. Вызывается для каждого твита без медиа
    и без опроса — лонгрид может сопровождаться собственным текстом автора,
    поэтому проверка не привязана к пустому тексту после чистки t.co.
    """
    article = extract_article_from_item(item)
    if article:
        return article

    article = fetch_article_via_fxtwitter(tweet_id)
    if article:
        return article

    return fetch_article_via_syndication(tweet_id)


# ============================================================
# Твиты-ссылки: твит со ссылкой на внешний сайт X рисует карточкой
# (summary / summary_large_image) с заголовком, описанием и картинкой
# статьи. Карта читалась только на предмет опроса, а TCO_RE вырезал
# единственную ссылку из текста — в канал уходил голый текст без
# заголовка статьи, картинки и рабочего адреса.
# ============================================================


def _card_from_binding_values(card):
    """
    Карточка ссылки из card.binding_values (форма syndication API и Apify):
    title/description/domain — string_value, картинка — *_original.image_value.
    Возвращает {title, description, domain, url, image} или None, если
    заголовка нет (у опроса тоже есть card, но без title — не перепутаем).
    url здесь — короткий card_url (t.co); в реальный адрес его разворачивает
    fetch_card_via_syndication.
    """
    if not isinstance(card, dict):
        return None
    values = card.get("binding_values")
    if not isinstance(values, dict):
        return None

    def _str(key):
        v = values.get(key)
        return v.get("string_value") if isinstance(v, dict) else None

    title = _str("title")
    if not title:
        return None

    image = None
    for key in (
        "photo_image_full_size_original",
        "summary_photo_image_original",
        "thumbnail_image_original",
    ):
        v = values.get(key)
        if isinstance(v, dict):
            image = (v.get("image_value") or {}).get("url")
            if image:
                break

    return {
        "title": str(title),
        "description": _str("description") or "",
        "domain": _str("domain") or _str("vanity_url") or "",
        "url": _str("card_url") or "",
        "image": image,
    }


def extract_card_from_item(item):
    """Карточка ссылки из данных Apify, если актор передал item["card"]."""
    return _card_from_binding_values(item.get("card"))


def fetch_card_via_fxtwitter(tweet_id):
    """
    Карточка из fxtwitter: tweet.card =
    {url, title, description, domain, image: {url}}. Возвращает dict или None.
    """
    url = f"https://api.fxtwitter.com/status/{tweet_id}"
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ fxtwitter (card) вернул {resp.status_code}")
            return None

        card = (resp.json().get("tweet") or {}).get("card")
        if not isinstance(card, dict) or not card.get("title") or not card.get("url"):
            return None

        image = card.get("image")
        image = image.get("url") if isinstance(image, dict) else None

        return {
            "title": str(card["title"]),
            "description": card.get("description") or "",
            "domain": card.get("domain") or "",
            "url": str(card["url"]),
            "image": image if image and "t.co" not in image else None,
        }
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка fxtwitter (card): {e}")
        return None


def fetch_card_via_syndication(tweet_id):
    """
    Карточка из syndication API: card.binding_values + entities.urls
    (expanded_url — реальный адрес статьи за t.co). Возвращает dict или None.
    """
    url = (
        f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=x&lang=ru"
    )
    try:
        resp = request_with_retry("GET", url, timeout=SYNDICATION_TIMEOUT)
        if resp.status_code != 200:
            print(f"  ⚠️ Syndication (card) вернул {resp.status_code}")
            return None

        data = resp.json()
        card = _card_from_binding_values(data.get("card"))
        if not card:
            return None

        # Разворачиваем короткий card_url в реальный адрес статьи:
        # 1) entities.urls -> expanded_url; 2) редирект t.co; 3) сам card_url
        real_url = card["url"]
        if real_url and "t.co" in real_url:
            expanded = None
            for u in (data.get("entities") or {}).get("urls") or []:
                if u.get("url") == real_url and u.get("expanded_url"):
                    expanded = u["expanded_url"]
                    break
            real_url = expanded or resolve_tco_url(real_url) or real_url

        if not real_url:
            return None
        card["url"] = real_url
        return card
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка syndication (card): {e}")
        return None


def resolve_card(item, tweet_id):
    """
    Определяет карточку внешней ссылки у твита и возвращает данные:
    {title, description, domain, url, image}. Стратегия: 1) данные Apify;
    2) fxtwitter; 3) syndication. Вызывается для твитов без медиа, опроса
    и лонгрида, у которых в тексте была ссылка: у твита без ссылки карточки
    не бывает, поэтому сетевые проверки на обычных текстах не тратятся.
    """
    card = extract_card_from_item(item)
    if card:
        return card

    card = fetch_card_via_fxtwitter(tweet_id)
    if card:
        return card

    return fetch_card_via_syndication(tweet_id)


def resolve_tco_url(short_url):
    """
    Преобразует короткую ссылку t.co в реальный URL.
    t.co часто не отвечает на HEAD и редиректит через HTML/JS,
    поэтому используем GET со stream=True.
    """
    try:
        resp = request_with_retry(
            "GET",
            short_url,
            stream=True,
            allow_redirects=True,
            timeout=RESOLVE_TCO_TIMEOUT,
        )
        real_url = str(resp.url)
        resp.close()  # не скачиваем тело ответа

        # Остались на t.co / попали на login / попали на страницу твита — не удалось
        if "t.co" in real_url or "login" in real_url:
            print(f"  ⚠️ Не удалось разрешить ссылку {short_url}")
            return None
        return real_url
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка разрешения ссылки: {e}")
        return None


def download_media(url, media_type_hint):
    """Скачивает медиафайл по прямому URL (pbs.twimg.com / video.twimg.com)."""
    real_url = url

    # 1. Разрешаем короткую ссылку, если всё-таки попался t.co
    if "t.co" in url:
        print("  🔗 Разрешаем t.co ссылку...")
        resolved = resolve_tco_url(url)
        if resolved:
            real_url = resolved
            print(f"  ✅ Реальный URL: {real_url[:80]}...")
        else:
            print("  ❌ Не удалось получить реальный URL, пропускаем медиа")
            return None

    # 2. Запрашиваем фото в максимальном качестве
    if (
        "pbs.twimg.com/media/" in real_url
        and "name=" not in real_url
        and "?" not in real_url
    ):
        real_url = real_url + "?name=large"

    try:
        print("  📥 Загрузка файла...")
        response = request_with_retry(
            "GET", real_url, timeout=DOWNLOAD_TIMEOUT, stream=True
        )
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "")

        # Проверяем размер ДО скачивания тела: если файл больше лимита загрузки
        # Telegram (50 МБ) — не качаем зря, sendVideo всё равно вернёт 413
        declared_size = int(response.headers.get("Content-Length") or 0)
        if declared_size > TG_MAX_UPLOAD_BYTES:
            print(
                f"  ⚠️ Файл больше лимита Telegram: {declared_size / 1024 / 1024:.1f} МБ"
                f" > {TG_MAX_UPLOAD_BYTES / 1024 / 1024:.0f} МБ — пропуск (для видео будет превью)"
            )
            response.close()
            return None

        response.content  # скачиваем тело (stream=True)  # noqa: B018
        size = len(response.content)

        print(f"     Content-Type: {content_type} | Size: {size} bytes")

        # Если Content-Length не был отдан — проверяем фактический размер
        if size > TG_MAX_UPLOAD_BYTES:
            print(
                f"  ⚠️ Файл больше лимита Telegram: {size / 1024 / 1024:.1f} МБ — пропуск (для видео будет превью)"
            )
            response.close()
            return None

        # Защита от получения HTML вместо медиа
        if "text/html" in content_type:
            print("  ❌ Получен HTML вместо медиа (возможно, требуется авторизация)")
            return None

        # Определение расширения
        ext = get_extension_from_content_type(content_type)
        if not ext:
            ext = ".mp4" if media_type_hint == "video" else ".jpg"

        # Проверка минимального размера
        min_size = (
            MEDIA_MIN_SIZE_PHOTO if media_type_hint == "photo" else MEDIA_MIN_SIZE_VIDEO
        )
        if size < min_size:
            print(f"  ❌ Файл слишком мал ({size} байт), возможно поврежден")
            return None

        # Сохранение во временный файл
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=ext)  # noqa: SIM115
        temp_file.write(response.content)
        temp_file.close()

        print(f"  ✅ Сохранено: {temp_file.name}")
        return temp_file.name

    except requests.exceptions.HTTPError as e:
        print(f"  ❌ HTTP ошибка: {e}")
        return None
    except requests.exceptions.Timeout:
        print("  ❌ Таймаут загрузки")
        return None
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка загрузки: {type(e).__name__}: {e}")
        return None


def send_telegram_message(text, media_path=None, media_type="photo"):
    """
    Отправляет пост в Telegram. Возвращает True при успехе, False при ошибке.
    При ошибке отправки медиа делает fallback на текст.
    """
    base_url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}"

    # Обрезка подписи до лимита Telegram
    caption = text[:CAPTION_SAFE] + "..." if len(text) > CAPTION_LIMIT else text

    if media_path and os.path.exists(media_path):
        file_size = os.path.getsize(media_path)
        print(f"  📤 Отправка медиа ({file_size} байт, тип={media_type})...")

        if media_type == "video":
            endpoint = f"{base_url}/sendVideo"
            file_key = "video"
        else:
            endpoint = f"{base_url}/sendPhoto"
            file_key = "photo"

        try:
            with open(media_path, "rb") as media_file:
                files = {file_key: media_file}
                data = {
                    "chat_id": TG_CHAT_ID,
                    "caption": caption,
                    "parse_mode": "HTML",
                }
                resp = request_with_retry(
                    "POST", endpoint, data=data, files=files, timeout=TG_MEDIA_TIMEOUT
                )

            if resp.ok:
                print("  ✅ Медиа успешно отправлено!")
                return True

            print(f"  ❌ Telegram API ошибка: {resp.status_code} — {resp.text[:300]}")
            # fallback: отправим текстом, чтобы пост не потерялся
            return send_telegram_message(text, None)
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ Ошибка отправки медиа: {type(e).__name__}: {e}")
            return send_telegram_message(text, None)
        finally:
            # Удаляем временный файл после попытки отправки
            try:
                os.unlink(media_path)
                print("  🗑️ Временный файл удалён")
            except OSError:
                pass
    else:
        # Отправка только текста
        payload = {
            "chat_id": TG_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
        try:
            resp = request_with_retry(
                "POST", f"{base_url}/sendMessage", data=payload, timeout=TG_TEXT_TIMEOUT
            )
            if not resp.ok:
                print(f"  ❌ Telegram API: {resp.status_code} — {resp.text[:300]}")
                return False
            print("  ✅ Текст отправлен")
            return True
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ Ошибка отправки: {type(e).__name__}: {e}")
            return False


def send_telegram_poll(question, options):
    """
    Отправляет НАСТОЯЩИЙ голосовальный пост в Telegram (метод sendPoll).
    Twitter-опрос анонимный и с одним выбором — так же и здесь:
    is_anonymous=True, type="regular".
    Вопрос и варианты — обычный текст (без parse_mode), html-экранировать не нужно.
    Возвращает True при успехе, False при ошибке.
    """
    # Лимиты Telegram: вопрос до 300 символов, вариант до 100, максимум 10 вариантов
    safe_question = question[:POLL_QUESTION_LIMIT]
    safe_options = [opt[:POLL_OPTION_LIMIT] for opt in options][:POLL_MAX_OPTIONS]

    payload = {
        "chat_id": TG_CHAT_ID,
        "question": safe_question,
        "options": safe_options,
        "is_anonymous": True,
        "type": "regular",
    }
    try:
        resp = request_with_retry(
            "POST",
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPoll",
            json=payload,
            timeout=TG_TEXT_TIMEOUT,
        )
        if not resp.ok:
            print(f"  ❌ Telegram sendPoll: {resp.status_code} — {resp.text[:300]}")
            return False
        print("  ✅ Опрос отправлен")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка отправки опроса: {type(e).__name__}: {e}")
        return False


def resolve_all_media(item, tweet_id):
    """
    Возвращает список (candidates, type, thumb) для ВСЕХ медиа твита.
    Стратегия:
      1) прямые URL из данных Apify (pbs.twimg.com / video.twimg.com);
      2) если их нет — syndication API по tweet_id;
      3) если и там пусто — fxtwitter API (надёжный публичный резерв);
      4) и только потом превью-картинка твита как фото.
    """
    media = get_all_media(item)
    if media:
        return media

    print("  🔁 Прямых URL нет, пробуем syndication API по tweet_id...")
    synd_media = fetch_media_via_syndication(tweet_id)
    if synd_media:
        print(f"  ✅ Найдено медиа через syndication: {len(synd_media)} шт.")
        return synd_media

    print("  🔁 Syndication пуст, пробуем fxtwitter API...")
    fx_media = fetch_media_via_fxtwitter(tweet_id)
    if fx_media:
        print(f"  ✅ Найдено медиа через fxtwitter: {len(fx_media)} шт.")
        return fx_media

    # Ничто не дало медиа — отправим хотя бы превью картинкой
    thumb = get_thumbnail(item)
    if thumb:
        print("  🖼️ Медиа не найдено — отправляем превью твита как фото")
        return [([thumb], "photo", thumb)]

    return []


def download_media_list(media_entries):
    """
    Скачивает список медиа (до TG_MEDIA_GROUP_LIMIT — лимит альбома Telegram).
    media_entries — список (candidates, type, thumb), где для видео candidates
    перебираются от лучшего качества к худшему, пока файл не влезет
    в лимит загрузки Telegram (TG_MAX_UPLOAD_BYTES).
    Если ни один вариант не влез — скачивается превью-картинка кадра.
    Возвращает список (path, type) успешно скачанных файлов.
    """
    downloaded = []
    for candidates, media_type, thumb in media_entries[:TG_MEDIA_GROUP_LIMIT]:
        path = None
        for candidate_url in candidates:
            path = download_media(candidate_url, media_type)
            if path:
                break
            # Вариант не прошёл (например, слишком большой) — пробуем качество ниже

        if path:
            downloaded.append((path, media_type or "photo"))
            continue

        # Ни один вариант не влез в лимит — отправляем превью-кадр как фото
        if thumb and thumb not in candidates:
            print(
                "  🖼️ Ни один вариант видео не влез в лимит — отправляем превью-кадр как фото"
            )
            thumb_path = download_media(thumb, "photo")
            if thumb_path:
                downloaded.append((thumb_path, "photo"))
    return downloaded


def send_media_group(caption, media_files):
    """
    Отправляет несколько медиа ОДНИМ альбомом (sendMediaGroup, до 10 файлов).
    media_files — список (path, type). Подпись вешается на первый файл.
    При ошибке альбома — fallback: отправка файлов по одному.
    Возвращает True, если что-то успешно отправлено.
    """
    base_url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}"
    n = len(media_files)
    print(f"  📤 Отправка альбома из {n} медиа...")

    # Собираем JSON-описание альбома: подпись — только на первом элементе
    media_json = []
    for i, (_, m_type) in enumerate(media_files):
        entry = {
            "type": "video" if m_type == "video" else "photo",
            "media": f"attach://file{i}",
        }
        if i == 0:
            entry["caption"] = caption[:CAPTION_SAFE]
            entry["parse_mode"] = "HTML"
        media_json.append(entry)

    # Файлы передаются как multipart: file0, file1, ...
    files = {}
    handles = []
    for i, (path, _) in enumerate(media_files):
        fh = open(path, "rb")  # noqa: SIM115
        handles.append(fh)
        files[f"file{i}"] = (os.path.basename(path), fh)

    try:
        resp = request_with_retry(
            "POST",
            f"{base_url}/sendMediaGroup",
            data={"chat_id": TG_CHAT_ID, "media": json.dumps(media_json)},
            files=files,
            timeout=TG_MEDIA_TIMEOUT,
        )
        if resp.ok:
            print("  ✅ Альбом успешно отправлен!")
            # Успех — подчищаем временные файлы
            for path, _ in media_files:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            return True
        print(
            f"  ❌ Telegram API ошибка (sendMediaGroup): {resp.status_code} — {resp.text[:300]}"
        )
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ Ошибка отправки альбома: {type(e).__name__}: {e}")
    finally:
        for fh in handles:
            fh.close()

    # Fallback: альбом не прошёл — отправляем по одному, чтобы пост не потерялся
    print("  🔁 Fallback: отправка медиа по одному...")
    ok_any = False
    for i, (path, m_type) in enumerate(media_files):
        cap = caption if i == 0 else "📎 Дополнительное медиа из того же поста"
        if send_telegram_message(cap, path, m_type):
            ok_any = True
    return ok_any


def run_parser():
    client = ApifyClient(APIFY_TOKEN)
    sent_ids = load_sent_ids()

    # Окно выборки считается от последнего УСПЕШНОГО запуска (см. compute_since_time)
    run_input = {
        "twitterHandles": TWITTER_HANDLES,
        "translateTo": TRANSLATE_TO,
        "maxItems": MAX_ITEMS,
        "queryType": QUERY_TYPE,
        "maxItemsPerTarget": MAX_ITEMS_PER_TARGET,
        "sinceTime": compute_since_time(),
    }

    print("🚀 Запускаем скрапер в Apify...")
    run = client.actor(ACTOR_ID).call(run_input=run_input)

    # Совместимость версий apify-client:
    #   новые (>=1.7) возвращают объект Run -> run.default_dataset_id
    #   старые возвращают dict        -> run["defaultDatasetId"]
    if isinstance(run, dict):
        dataset_id = run.get("defaultDatasetId") or run.get("default_dataset_id")
    else:
        dataset_id = run.default_dataset_id
    dataset_items = client.dataset(dataset_id).list_items().items
    print(f"📦 Получено {len(dataset_items)} элементов\n")

    # Выборка прошла успешно — фиксируем время этого запуска как опорное.
    # Если упадёт ниже (сеть/Telegram), твиты уже записаны в sent_ids и не задублируются,
    # а следующий запуск перекроет окно на OVERLAP_MIN минут назад.
    save_last_run_ts()

    # Счётчики запуска — попадут в итоговую строку лога
    stats = {
        "total": 0,  # всего элементов из выборки
        "duplicates": 0,  # пропущены как уже отправленные
        "new_tweets": 0,  # новых (не в sent_ids)
        "filtered": 0,  # отфильтрованы по стоп-фразам
        "replies": 0,  # пропущены как ответы (реплаи)
        "retweets": 0,  # пропущены как репосты (ретвиты)
        "sent_album": 0,  # отправлено альбомом (2+ медиа)
        "sent_single": 0,  # отправлено с одиночным медиа
        "sent_text": 0,  # отправлено только текстом
        "sent_poll": 0,  # твиты-опросы: нативный опрос + текст с вариантами
        "sent_article": 0,  # лонгриды (X Article): обложка/текст с заголовком и превью
        "sent_link": 0,  # твиты-ссылки: карточка внешней статьи (заголовок+описание)
        "failed": 0,  # НЕ отправлены (повтор при следующем запуске)
        "errors": 0,  # упали с исключением при обработке
    }

    for item in reversed(dataset_items):
        stats["total"] += 1
        try:
            process_tweet(item, sent_ids, stats)
        except Exception as e:  # noqa: BLE001
            # Один проблемный твит не должен останавливать весь запуск
            stats["errors"] += 1
            print(
                f"❌ Ошибка обработки твита {item.get('id')}: {type(e).__name__}: {e}\n"
            )
            continue

    # Итоговая сводка запуска — всегда печатается последней, легко ищется по "📊"
    print(
        "\n📊 Итог запуска:"
        f" получено {stats['total']}"
        f" | дублей пропущено {stats['duplicates']}"
        f" | новых {stats['new_tweets']}"
        f" | отфильтровано {stats['filtered']}"
        f" | реплаев пропущено {stats['replies']}"
        f" | ретвитов пропущено {stats['retweets']}"
        f" | отправлено {stats['sent_album'] + stats['sent_single'] + stats['sent_text'] + stats['sent_poll'] + stats['sent_article'] + stats['sent_link']}"
        f" (альбомов {stats['sent_album']}, с медиа {stats['sent_single']}, текстом {stats['sent_text']}, опросов {stats['sent_poll']}, лонгридов {stats['sent_article']}, ссылок {stats['sent_link']})"
        f" | ошибок отправки {stats['failed']}"
        f" | исключений {stats['errors']}"
    )


def _inc(stats, key):
    """Безопасное увеличение счётчика (если stats не передан — ничего не делает)."""
    if stats is not None:
        stats[key] += 1


def is_reply(item, text):
    """Определяет, является ли твит ответом (реплаем) другому пользователю.

    Проверяем в двух источниках:
    1. Поля, которые отдаёт скрапер (набор зависит от актора):
       isReply, inReplyToId, inReplyToStatusId, inReplyToUsername, inReplyToUserId.
    2. Резервный признак: реплай на X почти всегда начинается с @упоминания
       (как у @ClutchNumbers: "@hoopswithavery You don't understand...").
    """
    for field in (
        "isReply",
        "inReplyToId",
        "inReplyToStatusId",
        "inReplyToUsername",
        "inReplyToUserId",
    ):
        if item.get(field):
            return True
    first = (text or "").lstrip()
    return first.startswith("@")


def is_retweet(item, text):
    """Определяет, является ли твит репостом (ретвитом) чужого поста.

    Признаки:
    1. Поля от скрапера (набор зависит от актора): isRetweet, retweetedStatusId,
       retweeted_status_id, isNativeRetweet.
    2. Классический маркер: текст начинается с "RT @user:" — как у
       @HaterReport: "RT @currypistonn: LSU lost 5 games...".
    """
    for field in (
        "isRetweet",
        "retweetedStatusId",
        "retweeted_status_id",
        "isNativeRetweet",
    ):
        if item.get(field):
            return True
    first = (text or "").lstrip()
    return first.startswith("RT @")


# ============================================================
# Перевод постов на язык TRANSLATE_TO (по умолчанию "ru").
#
# Актору в run_input передаётся translateTo, но он его игнорирует: перевод
# у этого актора — отдельный mode="translation", который возвращает ТОЛЬКО
# строки-переводы (resultType: translation) без медиа, опросов, статей и
# карточек. Поэтому перевод выполняется самим парсером бесплатным
# эндпоинтом Google Translate (client=gtx — без ключа и регистрации).
# Любая ошибка переводчика не должна терять пост: публикуется оригинал.
# ============================================================

_TRANSLATE_CACHE = {}  # (target, исходный текст) -> перевод
_TRANSLATE_FAILS = 0  # подряд идущие сбои перевода (для предохранителя)


def translate_text(text, target=TRANSLATE_TO):
    """
    Переводит текст на target и возвращает переведённый текст. При пустом
    вводе, отключённом переводе или ЛЮБОЙ ошибке возвращает исходный текст.

    - язык определяется автоматически: текст уже на target — возвращается
      как есть (в канале не появится «перевод перевода»);
    - текст до 1500 символов идёт в GET, длиннее — в POST (лимит длины URL);
    - результаты кэшируются в памяти: варианты опросов и заголовки статей
      и карточек запрашиваются повторно, повторы не тратят лимиты;
    - после 5 сбоев подряд перевод отключается до конца запуска:
      недоступный эндпоинт не должен растягивать 10-минутный цикл на часы.
    """
    global _TRANSLATE_FAILS

    src = (text or "").strip()
    if not src or not target:
        return text or ""

    cache_key = (target, src)
    if cache_key in _TRANSLATE_CACHE:
        return _TRANSLATE_CACHE[cache_key]

    if _TRANSLATE_FAILS >= 5:
        return src

    translated, detected = "", ""
    try:
        params = {"client": "gtx", "sl": "auto", "tl": target, "dt": "t"}
        if len(src) <= 1500:
            resp = request_with_retry(
                "GET",
                "https://translate.googleapis.com/translate_a/single",
                params={**params, "q": src},
                timeout=TRANSLATE_TIMEOUT,
                retries=1,
            )
        else:
            resp = request_with_retry(
                "POST",
                "https://translate.googleapis.com/translate_a/single",
                data={**params, "q": src},
                timeout=TRANSLATE_TIMEOUT,
                retries=1,
            )
        resp.raise_for_status()
        data = resp.json()
        parts = data[0] or []
        translated = "".join(
            p[0] for p in parts if isinstance(p, list) and p and p[0]
        ).strip()
        detected = str(data[2] or "").lower() if len(data) > 2 else ""
    except Exception as e:  # noqa: BLE001
        _TRANSLATE_FAILS += 1
        if _TRANSLATE_FAILS >= 5:
            print("  ⚠️ Перевод отключён до конца запуска: 5 сбоев подряд")
        else:
            print(f"  ⚠️ Перевод не удался ({type(e).__name__}) — публикуем оригинал")
        result = src
    else:
        _TRANSLATE_FAILS = 0
        # Перевод пуст или текст уже на целевом языке — оставляем оригинал
        result = (
            src
            if (not translated or detected.startswith(target.lower()))
            else translated
        )

    _TRANSLATE_CACHE[cache_key] = result
    return result


def process_tweet(item, sent_ids, stats=None):
    author = (
        item.get("author", {}).get("name", "Unknown")
        if isinstance(item.get("author"), dict)
        else "Unknown"
    )
    text = item.get("text")
    tweet_id = str(item.get("id"))

    if not tweet_id:
        return
    if tweet_id in sent_ids:
        _inc(stats, "duplicates")
        return

    _inc(stats, "new_tweets")
    raw_text = text or ""

    # Фильтр репостов: чужие посты, перепощенные monitored-аккаунтом, не публикуются
    if SKIP_RETWEETS and is_retweet(item, raw_text):
        print(f"⏭ Твит {tweet_id} — ретвит чужого поста, пропущен")
        save_sent_id(tweet_id)  # чтобы не проверять его при каждом запуске
        _inc(stats, "retweets")
        return

    # Фильтр реплаев: ответы другим пользователям не публикуются
    if SKIP_REPLIES and is_reply(item, raw_text):
        print(f"⏭ Твит {tweet_id} — ответ (реплай), пропущен")
        save_sent_id(tweet_id)  # чтобы не проверять его при каждом запуске
        _inc(stats, "replies")
        return

    # Фильтр по стоп-фразам: твит пропускается, ID помечается как обработанный
    if any(phrase.lower() in raw_text.lower() for phrase in BLOCK_PHRASES):
        print(f"⏭ Твит {tweet_id} отфильтрован по стоп-фразе")
        save_sent_id(tweet_id)  # чтобы не проверять его при каждом запуске
        _inc(stats, "filtered")
        return

    tweet_url = item.get("url") or f"https://x.com/{author}/status/{tweet_id}"

    # Переводим текст твита на TRANSLATE_TO (translate_text): при сбое
    # вернётся оригинал. Фильтры выше обязаны работать по ОРИГИНАЛУ:
    # стоп-фразы в config английские, в переводе их уже не найти.
    display_text = translate_text(raw_text)

    # Вырезаем ссылки t.co и подчищаем лишние пробелы — и в публикуемом
    # тексте, и в оригинале для цитаты
    clean_text = re.sub(r" {2,}", " ", TCO_RE.sub("", display_text)).strip()
    original_clean = re.sub(r" {2,}", " ", TCO_RE.sub("", raw_text)).strip()
    safe_text = html.escape(clean_text)

    # Оригинал прячется под разворачиваемую цитату, когда показан перевод
    # (TRANSLATE_SHOW_ORIGINAL в config.py)
    if (
        TRANSLATE_SHOW_ORIGINAL
        and clean_text
        and original_clean
        and original_clean != clean_text
    ):
        original_quote = f"<blockquote expandable>Оригинал: {html.escape(original_clean)}</blockquote>"
    else:
        original_quote = ""

    body_text = safe_text
    if original_quote:
        candidate = f"{body_text}\n\n{original_quote}"
        # Пост с медиа уходит подписью (лимит Telegram 1024): если вместе
        # с цитатой он перестаёт влезать, Telegram отрежет подпись посреди
        # тега и разметка сломается — тогда показываем только перевод
        if len(candidate) <= CAPTION_SAFE:
            body_text = candidate

    formatted_post = (
        f"🐦 <b>Новый пост от @{html.escape(author)}</b>\n\n"
        f"{body_text}\n\n"
        f"🔗 <a href='{tweet_url}'>Открыть оригинал в X</a>"
    )

    print(f"\n=== Твит {tweet_id} ===")
    media_list = resolve_all_media(item, tweet_id)

    media_files = []
    if media_list:
        print(
            f"🖼️  Медиа: {len(media_list)} шт. ({', '.join(t for _, t, _ in media_list)})"
        )
        media_files = download_media_list(media_list)
        if not media_files:
            print("📝 Ни одно медиа не скачалось — отправим текстом")
    else:
        print("📝 Твит без доступного медиа")

    if len(media_files) >= 2:
        # Несколько медиа — одним альбомом
        sent_ok = send_media_group(formatted_post, media_files)
        sent_kind = "sent_album"
    elif media_files:
        # Одиночное медиа — как раньше
        media_path = media_files[0][0]
        media_type = media_files[0][1]
        sent_ok = send_telegram_message(formatted_post, media_path, media_type)
        sent_kind = "sent_single"
    else:
        # Без медиа. В X опрос нельзя приложить к фото/видео, поэтому твит без
        # медиа может оказаться опросом — тогда публикуем ДВА поста:
        #   1) настоящий голосовальный опрос Telegram (sendPoll);
        #   2) обычный пост с вариантами ответов — каждый на своей строке, без результатов.
        # Если это не опрос — проверяем лонгрид (X Article): у него тоже нет
        # mediaDetails, а заголовок/превью/обложка лежат в поле article.
        # Если и не лонгрид, но в тексте была ссылка — в X она рисуется карточкой
        # внешнего сайта: проверяем карточку, чтобы не потерять статью.
        poll_options = resolve_poll(item, tweet_id)

        if poll_options and clean_text:
            print(
                f"📊 Это опрос, {len(poll_options)} вариантов — публикуем двумя постами"
            )

            # Варианты опроса приходят из fxtwitter/syndication на языке
            # оригинала — переводим их тем же translate_text (кэш общий)
            poll_options = [translate_text(opt) for opt in poll_options]
            options_html = "\n".join(
                f"{n}. {html.escape(opt)}" for n, opt in enumerate(poll_options, 1)
            )
            poll_text_post = (
                f"🐦 <b>Новый пост от @{html.escape(author)}</b>\n\n"
                f"{body_text}\n\n"
                f"📊 <b>Варианты ответов:</b>\n{options_html}\n\n"
                f"🔗 <a href='{tweet_url}'>Открыть оригинал в X</a>"
            )

            if send_telegram_poll(clean_text, poll_options):
                # Опрос ушёл — вторым постом дублируем варианты текстом, без результатов
                sent_ok = send_telegram_message(poll_text_post)
                sent_kind = "sent_poll"
            else:
                # sendPoll не прошёл даже после ретраев — fallback на один обычный
                # пост с вариантами (как раньше публиковался текст твита), чтобы
                # опрос не потерялся совсем. Считаем как обычный текстовый пост.
                print(
                    "  ⚠️ sendPoll не удался — публикую одним текстовым постом с вариантами"
                )
                sent_ok = send_telegram_message(poll_text_post)
                sent_kind = "sent_text"
        else:
            # Не опрос. Проверяем лонгрид (X Article) на КАЖДОМ твите без медиа:
            # у лонгрида может быть и собственный текст автора (комментарий),
            # поэтому проверка не привязана к пустому тексту после чистки t.co.
            article = resolve_article(item, tweet_id)

            if article:
                print(
                    "📄 Это лонгрид (X Article) — публикуем с заголовком и превью под цитатой"
                )

                # Шапка: автор, затем текст твита (если он есть), затем заголовок статьи
                head = f"🐦 <b>Новый пост от @{html.escape(author)}</b>\n\n"
                if clean_text:
                    head += f"{body_text}\n\n"
                article_title = translate_text(article["title"])
                head += f"📄 <b>{html.escape(article_title)}</b>\n"

                # Превью статьи — под разворачиваемой цитатой Telegram
                # (<blockquote expandable>): текст скрыт и раскрывается по нажатию.
                # Заголовок и превью приходят из fxtwitter/syndication на языке
                # оригинала — переводим их тем же translate_text
                preview = _trim_preview(
                    translate_text(article["preview"]), ARTICLE_PREVIEW_LIMIT
                )
                quote = (
                    f"<blockquote expandable>{html.escape(preview)}</blockquote>"
                    if preview
                    else ""
                )
                suffix = f"\n\n🔗 <a href='{tweet_url}'>Открыть оригинал в X</a>"
                body = head + quote + suffix

                # Если не влезло в лимит подписи (1024) — ужимаем превью: обрезать
                # готовую HTML-строку нельзя (разрежет тег), поэтому укорачиваем
                # исходный текст с запасом на расширение html-сущностей
                while len(body) > CAPTION_SAFE and preview:
                    over = len(body) - CAPTION_SAFE
                    preview = _trim_preview(preview, max(len(preview) - over - 32, 0))
                    quote = (
                        f"<blockquote expandable>{html.escape(preview)}</blockquote>"
                        if preview
                        else ""
                    )
                    body = head + quote + suffix

                # Обложка картинкой — только если пост влезает в лимит подписи;
                # иначе текстом (лимит sendMessage — 4096), без риска для разметки
                media_path = None
                if article["cover"] and len(body) <= CAPTION_SAFE:
                    print("  🖼️ Скачиваем обложку статьи...")
                    media_path = download_media(article["cover"], "photo")

                sent_ok = send_telegram_message(
                    body, media_path, "photo" if media_path else None
                )
                sent_kind = "sent_article"
            elif re.search(r"https?://\S+", raw_text):
                # Не лонгрид, но в тексте была ссылка: в X она рисуется карточкой
                # внешнего сайта (summary/summary_large_image) — заголовок, описание
                # и картинка статьи, а TCO_RE вырезал сам адрес. Публикуем карточку:
                # текст автора, заголовок, описание под цитатой, прямая ссылка.
                card = resolve_card(item, tweet_id)

                if card:
                    print(
                        f"📰 Это твит-ссылка ({card['domain'] or 'карточка'}) — публикуем с заголовком и описанием под цитатой"
                    )

                    # Шапка: автор, затем текст твита (если он есть), затем заголовок статьи
                    head = f"🐦 <b>Новый пост от @{html.escape(author)}</b>\n\n"
                    if clean_text:
                        head += f"{body_text}\n\n"
                    card_title = translate_text(card["title"])
                    head += f"📰 <b>{html.escape(card_title)}</b>\n"

                    # Описание карточки — под разворачиваемой цитатой Telegram.
                    # Заголовок и описание приходят из API на языке оригинала —
                    # переводим их тем же translate_text
                    description = _trim_preview(
                        translate_text(card["description"]), CARD_DESCRIPTION_LIMIT
                    )
                    quote = (
                        f"<blockquote expandable>{html.escape(description)}</blockquote>"
                        if description
                        else ""
                    )
                    domain = card["domain"] or "открыть статью"
                    suffix = (
                        f"\n\n🔗 <a href='{card['url']}'>{html.escape(domain)}</a>"
                        f"\n🔗 <a href='{tweet_url}'>Открыть оригинал в X</a>"
                    )
                    body = head + quote + suffix

                    # Если не влезло в лимит подписи (1024) — ужимаем описание:
                    # готовую HTML-строку резать нельзя, укорачиваем исходный текст
                    while len(body) > CAPTION_SAFE and description:
                        over = len(body) - CAPTION_SAFE
                        description = _trim_preview(
                            description, max(len(description) - over - 32, 0)
                        )
                        quote = (
                            f"<blockquote expandable>{html.escape(description)}</blockquote>"
                            if description
                            else ""
                        )
                        body = head + quote + suffix

                    # Картинка карточки — только если пост влезает в лимит подписи
                    media_path = None
                    if card["image"] and len(body) <= CAPTION_SAFE:
                        print("  🖼️ Скачиваем картинку карточки...")
                        media_path = download_media(card["image"], "photo")

                    sent_ok = send_telegram_message(
                        body, media_path, "photo" if media_path else None
                    )
                    sent_kind = "sent_link"
                else:
                    # Ссылка была, но карточки нет (или API не отдали) — обычный текст
                    sent_ok = send_telegram_message(formatted_post)
                    sent_kind = "sent_text"
            else:
                # Обычный текстовый твит без медиа (ссылок в тексте не было)
                sent_ok = send_telegram_message(formatted_post)
                sent_kind = "sent_text"

    if sent_ok:
        # ID сохраняем ТОЛЬКО после успешной отправки.
        # Если упало (сеть/прокси/Telegram) — не сохраняем, и следующий запуск
        # (окно перекрывается на OVERLAP_MIN) повторит попытку.
        save_sent_id(tweet_id)
        _inc(stats, sent_kind)
        print(f"✅ Обработан твит {tweet_id}\n")
    else:
        _inc(stats, "failed")
        print(f"⏳ Твит {tweet_id} НЕ отправлен — повторим при следующем запуске\n")

    time.sleep(2)


if __name__ == "__main__":
    run_parser()
