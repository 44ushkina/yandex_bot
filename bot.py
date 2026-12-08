import os
import sys

# Память на бесплатном Render ограничена. Эта настройка заметно уменьшает «раздувание» памяти
# при многопоточной работе (yt-dlp, ffmpeg). Она должна быть задана до запуска Python,
# поэтому один раз перезапускаем процесс с ней.
if __name__ == "__main__" and sys.platform.startswith("linux") and "MALLOC_ARENA_MAX" not in os.environ:
    os.environ["MALLOC_ARENA_MAX"] = "2"
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception:
        pass

import gc
import threading
import json
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
import urllib.parse
import re
import io
import time
import shutil
import random
import zipfile
import tarfile
import platform
import subprocess
import urllib.request
import html
import asyncio
import difflib
import logging

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    Message,
    CallbackQuery,
    FSInputFile,
    BufferedInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
)
from yandex_music import Client
import yt_dlp

logging.basicConfig(level=logging.INFO)


# ---------- память (на бесплатном Render всего 512 МБ) ----------
def mem_numbers():
    """(память всего контейнера в МБ, память самого бота в МБ); None, если узнать не удалось."""
    total = own = None
    # реально занятая память процессов (anon). Кэш файлов в счёт не берём: система освобождает его сама,
    # а раньше он создавал ложное впечатление, что памяти почти нет.
    for path, key in (("/sys/fs/cgroup/memory.stat", "anon"), ("/sys/fs/cgroup/memory/memory.stat", "total_rss")):
        try:
            with open(path) as f:
                for line in f:
                    parts = line.split()
                    if len(parts) == 2 and parts[0] == key:
                        total = int(parts[1]) / 1048576
                        break
            if total is not None:
                break
        except Exception:
            pass
    if total is None:
        for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
            try:
                with open(path) as f:
                    total = int(f.read().strip()) / 1048576
                break
            except Exception:
                pass
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    own = int(line.split()[1]) / 1024
                    break
    except Exception:
        pass
    return total, own


def mem_report():
    """Строка с расходом памяти: весь контейнер и сам бот (для логов и /diag)."""
    total, own = mem_numbers()
    parts = []
    if total is not None:
        parts.append(f"всего {total:.0f} МБ из 512")
    if own is not None:
        parts.append(f"сам бот {own:.0f} МБ")
    return ", ".join(parts) or "нет данных"


def trim_memory():
    """Освобождает память, которую Python уже не использует, но не вернул системе."""
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Не найден BOT_TOKEN в переменных окружения Render.")
# Токен Яндекса нужен только для чтения публичных плейлистов
YANDEX_TOKEN = os.environ.get("YANDEX_TOKEN", "")

# Увеличенный таймаут: на слабом бесплатном сервере отправка файла может идти долго
bot = Bot(
    token=BOT_TOKEN,
    session=AiohttpSession(timeout=300),
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# ---------- YouTube: куки (необязательно) и защита от блокировки ----------
# Если на Render добавлен Secret File с именем cookies.txt, бот будет использовать его
# для YouTube. Без него YouTube с адресов хостингов обычно блокирует запросы.
COOKIE_FILE = None
for _src in ("/etc/secrets/cookies.txt", "cookies.txt"):
    if os.path.exists(_src):
        try:
            COOKIE_FILE = os.path.join(DOWNLOAD_DIR, "yt_cookies.txt")
            shutil.copy(_src, COOKIE_FILE)  # копия, потому что yt-dlp может её перезаписывать
            logging.info("Найден файл cookies, YouTube будет использовать его")
        except Exception as _e:
            COOKIE_FILE = None
            logging.warning(f"Не удалось подготовить cookies: {_e}")
        break

HEAVY_SKIPPED = False      # YouTube-способ с JavaScript пропущен из-за нехватки памяти: нужен перезапуск
YT_BLOCK_MINUTES = 120     # на сколько пропускать YouTube после отказа
YT_BLOCKED_UNTIL = 0.0


def yt_is_blocked():
    return time.time() < YT_BLOCKED_UNTIL


YT_403_COUNT = 0           # сколько ошибок 403 подряд (без единой удачи между ними)
YT_403_LIMIT = 3           # после стольких подряд считаем, что YouTube нас не пускает


def yt_success():
    """Вызывается, когда YouTube ответил нормально: сбрасывает счётчик ошибок."""
    global YT_403_COUNT
    YT_403_COUNT = 0


def note_yt_error(message, youtube_context=False):
    """
    Если YouTube блокирует сервер, на время отключаем его, чтобы не тратить время на
    заведомо неудачные запросы. «Подтвердите, что вы не бот» блокирует сразу. Одиночная ошибка 403
    может касаться только одного видео, поэтому нужны несколько подряд.
    youtube_context=True: сообщение относится именно к запросу к YouTube.
    """
    global YT_BLOCKED_UNTIL, YT_403_COUNT
    text = str(message)
    blocked = "Sign in to confirm" in text or "not a bot" in text
    if youtube_context and "403" in text and "Forbidden" in text:
        YT_403_COUNT += 1
        logging.warning(f"YouTube 403 ({YT_403_COUNT} подряд): {text[:160]}")
        if YT_403_COUNT >= YT_403_LIMIT:
            blocked = True
    if blocked:
        minutes = 30 if WARP_PROXY else YT_BLOCK_MINUTES
        if not yt_is_blocked():
            logging.warning(
                f"YouTube блокирует сервер, отключаю его на {minutes} мин. Причина: {text[:200]}"
            )
        YT_BLOCKED_UNTIL = time.time() + minutes * 60
        YT_403_COUNT = 0
        return True
    return False


# ---------- защита от блокировки SoundCloud ----------
# Если SoundCloud начинает отвечать 403 (слишком частые запросы или блокировка адреса),
# сначала переключаем его на WARP, а если и так не выходит, делаем короткую паузу.
SC_403_COUNT = 0
SC_PAUSE_UNTIL = 0.0
SC_VIA_WARP_UNTIL = 0.0


def sc_paused():
    return time.time() < SC_PAUSE_UNTIL


def sc_via_warp():
    return bool(WARP_PROXY) and time.time() < SC_VIA_WARP_UNTIL


def sc_success():
    global SC_403_COUNT
    SC_403_COUNT = 0


def note_sc_error(message):
    """Считает ошибки 403 от SoundCloud и при необходимости меняет способ подключения."""
    global SC_403_COUNT, SC_PAUSE_UNTIL, SC_VIA_WARP_UNTIL
    text = str(message)
    if "soundcloud" not in text.lower() or "403" not in text:
        return False
    SC_403_COUNT += 1
    if SC_403_COUNT >= 6:
        SC_403_COUNT = 0
        now = time.time()
        if WARP_PROXY and now >= SC_VIA_WARP_UNTIL:
            SC_VIA_WARP_UNTIL = now + 30 * 60
            logging.warning("SoundCloud отвечает 403: переключаю его на WARP на 30 минут")
        else:
            SC_PAUSE_UNTIL = now + 3 * 60
            SC_VIA_WARP_UNTIL = 0.0
            logging.warning("SoundCloud отвечает 403 и через WARP: пауза 3 минуты")
    return True


class YtLogger:
    """Тихий логгер для yt-dlp: не засоряет логи, но замечает блокировку YouTube."""

    def __init__(self, youtube=False):
        self.youtube = youtube

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        note_sc_error(msg)
        if not note_yt_error(msg, self.youtube):
            logging.warning(f"yt-dlp: {str(msg)[:200]}")


# ---------- JavaScript-движок для YouTube ----------
# Без него YouTube отдаёт yt-dlp только картинки, и на каждом видео возникает ошибка
# "Requested format is not available". Движок Deno скачивается один раз при запуске бота.
JS_OPTS = {}


def ensure_js_runtime():
    """Скачивает (если нужно) Deno и подключает его к yt-dlp. Ошибки не должны ронять бота."""
    global JS_OPTS
    # ограничиваем память, которую может занять JavaScript-движок (иначе Render перезапускает бота)
    # 96 МБ оказалось мало: движок падал на YouTube. Перед каждым скачиванием лимит подбирается по свободной памяти.
    os.environ["DENO_V8_FLAGS"] = "--max-old-space-size=160"
    try:
        bin_dir = os.path.abspath("bin")
        deno_path = shutil.which("deno") or os.path.join(bin_dir, "deno")
        if not os.path.exists(deno_path):
            os.makedirs(bin_dir, exist_ok=True)
            arch = "aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"
            url = (
                "https://github.com/denoland/deno/releases/latest/download/"
                f"deno-{arch}-unknown-linux-gnu.zip"
            )
            zip_path = os.path.join(bin_dir, "deno.zip")
            logging.info("Скачиваю JavaScript-движок Deno для YouTube...")
            urllib.request.urlretrieve(url, zip_path)
            with zipfile.ZipFile(zip_path) as z:
                z.extractall(bin_dir)
            os.remove(zip_path)
            deno_path = os.path.join(bin_dir, "deno")
            os.chmod(deno_path, 0o755)

        version = subprocess.run(
            [deno_path, "--version"], capture_output=True, text=True, timeout=30
        ).stdout.strip().split("\n")[0]
        logging.info(f"JavaScript-движок готов: {version}")

        # настройки формируем тем же разбором, что и у командной строки yt-dlp:
        # так структура всегда подходит к установленной версии
        parsed = yt_dlp.parse_options(["--js-runtimes", f"deno:{deno_path}"])
        ydl_opts = parsed[-1]
        JS_OPTS = {k: ydl_opts[k] for k in ("js_runtimes",) if k in ydl_opts}
        logging.info(f"Настройки JS для yt-dlp: {JS_OPTS}")
    except (Exception, SystemExit) as e:
        JS_OPTS = {}
        logging.warning(f"Не удалось подключить JavaScript-движок: {e}")


# ---------- обход блокировки YouTube через бесплатный Cloudflare WARP ----------
# YouTube блокирует адреса хостингов (в том числе Render). Бот при запуске сам скачивает
# программы wgcf и wireproxy, получает бесплатный WARP-аккаунт Cloudflare и пускает через него
# ТОЛЬКО запросы к YouTube. Telegram и Яндекс работают как раньше.
# Если есть свой прокси, его можно указать в переменной окружения YT_PROXY (например socks5h://...).
WARP_PORT = 40000
WARP_PROXY = None            # адрес прокси, когда он готов к работе
WARP_STATUS = "не запускался"
_warp_proc = None
USER_PROXY = os.environ.get("YT_PROXY", "").strip() or None


def _warp_arch():
    return "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"


def _wgcf_url(arch):
    """Ссылка на свежую версию wgcf (узнаём номер версии через редирект GitHub)."""
    version = None
    try:
        req = urllib.request.Request(
            "https://github.com/ViRb3/wgcf/releases/latest", headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            tag = resp.geturl().rstrip("/").split("/")[-1]  # например v2.2.29
            if re.fullmatch(r"v\d+\.\d+\.\d+", tag):
                version = tag[1:]
    except Exception as e:
        logging.warning(f"Не удалось узнать версию wgcf: {e}")
    version = version or "2.2.29"
    return f"https://github.com/ViRb3/wgcf/releases/download/v{version}/wgcf_{version}_linux_{arch}"


def warp_selftest(proxy):
    """Проверяет, отвечает ли YouTube через прокси. Возвращает число найденных результатов."""
    opts = {
        "quiet": True,
        "skip_download": True,
        "extract_flat": True,
        "ignore_no_formats_error": True,
        "socket_timeout": 30,
        "logger": CaptureLogger(),
        "proxy": proxy,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info("ytsearch2:Bruno Mars Talking to the Moon", download=False)
    return len([e for e in ((info or {}).get("entries") or []) if e])


def ensure_warp():
    """Запускает WARP-прокси для YouTube. Любые ошибки только отключают прокси, бот продолжает работать."""
    global WARP_PROXY, WARP_STATUS, YT_BLOCKED_UNTIL, _warp_proc
    if USER_PROXY:
        WARP_PROXY = USER_PROXY
        WARP_STATUS = "используется свой прокси (YT_PROXY)"
        logging.info(WARP_STATUS)
        return
    try:
        bin_dir = os.path.abspath("bin")
        work_dir = os.path.join(bin_dir, "warp")
        os.makedirs(work_dir, exist_ok=True)
        arch = _warp_arch()

        wireproxy = os.path.join(bin_dir, "wireproxy")
        if not os.path.exists(wireproxy):
            logging.info("Скачиваю wireproxy для WARP...")
            tgz = os.path.join(bin_dir, "wireproxy.tar.gz")
            urllib.request.urlretrieve(
                f"https://github.com/pufferffish/wireproxy/releases/latest/download/wireproxy_linux_{arch}.tar.gz",
                tgz,
            )
            with tarfile.open(tgz) as t:
                member = next(m for m in t.getmembers() if os.path.basename(m.name) == "wireproxy")
                member.name = "wireproxy"
                t.extract(member, bin_dir)
            os.remove(tgz)
            os.chmod(wireproxy, 0o755)

        wgcf = os.path.join(bin_dir, "wgcf")
        if not os.path.exists(wgcf):
            logging.info("Скачиваю wgcf для WARP...")
            urllib.request.urlretrieve(_wgcf_url(arch), wgcf)
            os.chmod(wgcf, 0o755)

        profile = os.path.join(work_dir, "wgcf-profile.conf")
        if not os.path.exists(profile):
            last_err = ""
            for attempt in range(3):
                r = subprocess.run(
                    [wgcf, "register", "--accept-tos"], cwd=work_dir,
                    capture_output=True, text=True, timeout=90,
                )
                last_err = (r.stdout + r.stderr)[-300:]
                if os.path.exists(os.path.join(work_dir, "wgcf-account.toml")):
                    break
                time.sleep(5 * (attempt + 1))
            r = subprocess.run(
                [wgcf, "generate"], cwd=work_dir, capture_output=True, text=True, timeout=60
            )
            last_err = (r.stdout + r.stderr)[-300:] or last_err
            if not os.path.exists(profile):
                raise RuntimeError(f"не удалось получить профиль WARP: {last_err}")

        with open(profile, encoding="utf-8") as f:
            conf = f.read()
        conf_path = os.path.join(work_dir, "wireproxy.conf")
        with open(conf_path, "w", encoding="utf-8") as f:
            f.write(conf + f"\n[Socks5]\nBindAddress = 127.0.0.1:{WARP_PORT}\n")

        warp_env = dict(os.environ, GOMEMLIMIT="48MiB", GOGC="50")
        _warp_proc = subprocess.Popen(
            [wireproxy, "-c", conf_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=warp_env,
        )
        time.sleep(4)
        if _warp_proc.poll() is not None:
            raise RuntimeError("wireproxy сразу завершился")

        proxy = f"socks5h://127.0.0.1:{WARP_PORT}"
        found = warp_selftest(proxy)
        if found > 0:
            WARP_PROXY = proxy
            YT_BLOCKED_UNTIL = 0.0  # раз YouTube отвечает через WARP, снимаем блокировку
            WARP_STATUS = f"работает (тестовый поиск на YouTube: {found} рез.)"
        else:
            WARP_STATUS = "запущен, но YouTube через него не отвечает"
            _warp_proc.terminate()
        logging.info(f"WARP: {WARP_STATUS}")
    except (Exception, SystemExit) as e:
        WARP_STATUS = f"не удалось запустить: {str(e)[:200]}"
        logging.warning(f"WARP: {WARP_STATUS}")


WARP_ROTATIONS = []        # когда меняли «личность» WARP (время), чтобы не делать это слишком часто
WARP_ROTATE_LOCK = threading.Lock()


def rotate_warp():
    """
    YouTube иногда помечает адрес WARP как «бот» (Sign in to confirm you're not a bot). Тогда бот
    регистрирует новый бесплатный WARP-аккаунт, чтобы получить другой адрес. Не чаще раза в 10 минут
    и не больше 4 раз в час. Возвращает True, если новый WARP запущен и YouTube через него отвечает.
    """
    global WARP_PROXY, WARP_STATUS, _warp_proc
    if USER_PROXY or not WARP_PROXY:
        return False
    with WARP_ROTATE_LOCK:
        now = time.time()
        WARP_ROTATIONS[:] = [t for t in WARP_ROTATIONS if now - t < 3600]
        if len(WARP_ROTATIONS) >= 4 or (WARP_ROTATIONS and now - WARP_ROTATIONS[-1] < 600):
            return False
        WARP_ROTATIONS.append(now)
        work_dir = os.path.join(os.path.abspath("bin"), "warp")
        old_dir = work_dir + "_old"
        logging.warning("YouTube пометил адрес WARP как бота: пробую получить новый адрес WARP")
        try:
            if _warp_proc is not None:
                _warp_proc.terminate()
                try:
                    _warp_proc.wait(timeout=10)
                except Exception:
                    pass
            shutil.rmtree(old_dir, ignore_errors=True)
            if os.path.isdir(work_dir):
                os.rename(work_dir, old_dir)
            WARP_PROXY = None
            ensure_warp()
            if WARP_PROXY:
                shutil.rmtree(old_dir, ignore_errors=True)
                global YT_BLOCKED_UNTIL
                YT_BLOCKED_UNTIL = 0.0
                return True
            # новый адрес не заработал: возвращаем прежний
            shutil.rmtree(work_dir, ignore_errors=True)
            if os.path.isdir(old_dir):
                os.rename(old_dir, work_dir)
            ensure_warp()
            return False
        except Exception as e:
            logging.warning(f"Не удалось сменить адрес WARP: {e}")
            try:
                if not os.path.isdir(work_dir) and os.path.isdir(old_dir):
                    os.rename(old_dir, work_dir)
                if not WARP_PROXY:
                    ensure_warp()
            except Exception:
                pass
            return False


def use_warp(opts, is_youtube):
    """Добавляет прокси в настройки yt-dlp, но только для запросов к YouTube."""
    global WARP_PROXY, WARP_STATUS
    if WARP_PROXY and _warp_proc is not None and _warp_proc.poll() is not None:
        WARP_PROXY = None
        WARP_STATUS = "процесс WARP остановился"
        logging.warning("WARP: процесс остановился, YouTube снова идёт напрямую")
    if is_youtube and not WARP_PROXY and not USER_PROXY and not WARP_DONE.is_set():
        # сразу после запуска бота WARP ещё готовится: без него YouTube отвечает отказом (429/«вы бот»),
        # поэтому подождём его (не дольше полутора минут)
        for _ in range(90):
            if WARP_DONE.is_set():
                break
            time.sleep(1)
    if is_youtube and WARP_PROXY:
        opts["proxy"] = WARP_PROXY
    return opts


def with_retry(fn, *args, tries=4, delay=3):
    """Повторяет вызов при временных сбоях (например, 429 «слишком много запросов» от Яндекса)."""
    for attempt in range(tries):
        try:
            return fn(*args)
        except Exception as e:
            if attempt == tries - 1:
                raise
            logging.warning(f"Сбой {getattr(fn, '__name__', fn)} (попытка {attempt + 1}/{tries}): {e}")
            time.sleep(delay * (attempt + 1))


# ---------- настройки (можно менять) ----------

# Идеальная разница длительности (в секундах) между Яндексом и найденным файлом.
MAX_DURATION_DIFF = 7

# Запасной вариант: файлы с разницей до этого значения берутся, если идеальных нет,
# и подписываются предупреждением.
RELAXED_DURATION_DIFF = 40

# Сколько секунд максимум искать один трек. Если за это время подходящая версия не найдена,
# бот переходит к следующему треку. Меньше число: быстрее, но реже находит редкие треки.
TRACK_TIME_LIMIT = 120

# Сколько похожих вариантов присылать сразу в режиме «максимум», если точного совпадения нет
MAX_VARIANTS = 3

# Качество MP3 в кбит/с (192 это хорошее качество). Используется только когда звук приходится перекодировать.
AUDIO_BITRATE = "192"

# True: звук не перекодируется, а берётся как есть (m4a или mp3). На бесплатном сервере процессор очень
# слабый, и перекодирование каждого трека в mp3 отнимало десятки секунд. Без перекодирования быстрее,
# файл меньше, а качество не хуже оригинала. False: всё всегда превращается в mp3 (как раньше).
KEEP_ORIGINAL_AUDIO = True
PLAYABLE_EXTS = (".mp3", ".m4a")

# Размер одной части при переносе частями
PART_SIZE = 100

# True: в плейлисте «Мне нравится» №1 = самый первый (старый) лайк
LIKES_OLDEST_FIRST = True

# Если в итоге список проблемных треков длиннее этого числа, он отправляется файлом
MAX_INLINE_LIST = 10


# ---------- нормализация текста для сравнения названий ----------
TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "i", "ь": "", "э": "e", "ю": "u", "я": "a",
}

SKELETON_REPLACEMENTS = [
    ("kh", "h"), ("ts", "c"), ("zh", "z"), ("sh", "s"), ("ch", "c"),
    ("ya", "a"), ("yu", "u"), ("ye", "e"), ("yo", "e"),
    ("y", "i"), ("j", "i"), ("w", "v"), ("x", "ks"), ("q", "k"),
]


def skeleton(word):
    """Приводит слово к упрощённому латинскому виду, чтобы сравнивать русский и английский."""
    word = "".join(TRANSLIT.get(ch, ch) for ch in word)
    for a, b in SKELETON_REPLACEMENTS:
        word = word.replace(a, b)
    word = re.sub(r"(.)\1+", r"\1", word)
    return word


def norm_words(text):
    """Множество упрощённых слов из текста."""
    if not text:
        return set()
    text = text.lower().replace("_", " ")
    text = re.sub(r"[^\w\s]", " ", text)
    # разделяем буквы и цифры: "100iz10" -> "100 iz 10"
    text = re.sub(r"(?<=\d)(?=[^\W\d_])|(?<=[^\W\d_])(?=\d)", " ", text)
    return {skeleton(w) for w in text.split()}


def fuzzy_hits(query_words, found_words):
    """Сколько слов запроса есть среди найденных (с учётом небольших отличий в написании)."""
    hits = 0
    for qw in query_words:
        if qw in found_words:
            hits += 1
            continue
        if len(qw) >= 4:
            for fw in found_words:
                if difflib.SequenceMatcher(None, qw, fw).ratio() >= 0.8:
                    hits += 1
                    break
    return hits


def fuzzy_overlap(query_words, found_words):
    """Доля слов запроса, которые есть среди найденных."""
    if not query_words:
        return 0.0
    return fuzzy_hits(query_words, found_words) / len(query_words)


# Служебные слова, которые не говорят об исполнителе
STOP_WORDS = {skeleton(w) for w in ("the", "and", "feat", "ft", "vs", "with")}


# Слова, которые обычно означают "не оригинал"
BAD_WORDS = norm_words(
    "remix cover slowed reverb sped speed speedup spedup nightcore karaoke "
    "instrumental mashup boosted edit bootleg flip rework acoustic live extended tiktok "
    "ремикс кавер минус караоке "
    "ускоренный ускоренная ускорено ускорен замедленный замедленная"
)


# ---------- веб-сервер, чтобы Render видел открытый порт ----------
async def handle_ping(request):
    return web.Response(text="Bot is running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logging.info(f"Web server on port {port}")


# ---------- Яндекс Музыка (синхронные функции, вызываются через to_thread) ----------
YCLIENT = None  # общий клиент Яндекса, нужен позже для загрузки данных отдельных треков


def _yandex_get_playlist_inprocess(token, login=None, kind=None, uuid=None):
    """
    Запасной вариант: чтение плейлиста в самом процессе бота (обычно плейлист читает отдельный процесс).
    Возвращает (название плейлиста, список треков).
    Два формата ссылок:
      старый: music.yandex.ru/users/ЛОГИН/playlists/НОМЕР  -> login + kind
      новый:  music.yandex.ru/playlists/lk.xxxxxxxx-...     -> uuid
    """
    global YCLIENT
    client = Client(token).init() if token else Client().init()
    YCLIENT = client

    if uuid:
        playlist = None
        # пробуем идентификатор целиком (с "lk.") и без префикса
        for candidate in dict.fromkeys([uuid, uuid.split(".", 1)[-1]]):
            try:
                playlist = client.playlist(candidate)
            except Exception as e:
                logging.warning(f"Плейлист {candidate} не открылся: {e}")
                playlist = None
            if playlist:
                break
        if not playlist:
            raise ValueError("Плейлист по этой ссылке не найден")
    else:
        playlist = client.users_playlists(int(kind), login)
        if isinstance(playlist, list):
            playlist = playlist[0]

    title = getattr(playlist, "title", None) or "Плейлист"
    declared = getattr(playlist, "track_count", None)  # сколько треков заявляет сам Яндекс

    # Яндекс по-разному отдаёт список в разных запросах (часть треков может теряться),
    # поэтому собираем несколько вариантов и берём самый полный
    candidates = {"playlist.tracks": list(playlist.tracks or [])}
    try:
        candidates["fetch_tracks"] = list(playlist.fetch_tracks() or [])
    except Exception as e:
        logging.info(f"fetch_tracks недоступен: {e}")
    try:
        owner_uid = getattr(getattr(playlist, "owner", None), "uid", None)
        kind_value = getattr(playlist, "kind", None)
        if owner_uid and kind_value is not None:
            other = client.users_playlists(kind_value, owner_uid)
            if isinstance(other, list):
                other = other[0] if other else None
            if other is not None:
                candidates["users_playlists"] = list(other.tracks or [])
    except Exception as e:
        logging.info(f"users_playlists недоступен: {e}")

    sizes = {name: len(items) for name, items in candidates.items()}
    logging.info(f"Плейлист '{title}': заявлено Яндексом={declared}, получено={sizes}")
    best = max(candidates.values(), key=len)

    # храним только короткие идентификаторы «id:альбом», а не тяжёлые объекты Яндекса:
    # так плейлист на 2000+ треков почти не занимает память сервера
    tracks = []
    for item in best:
        inner = getattr(item, "track", None) or item
        base = getattr(item, "id", None) or getattr(inner, "id", None)
        if base is None:
            continue
        alb = getattr(item, "album_id", None)
        if not alb:
            albums = getattr(inner, "albums", None)
            if albums:
                alb = getattr(albums[0], "id", None)
        if alb:
            tid = f"{base}:{alb}"
        else:
            tid = getattr(item, "track_id", None) or str(base)
        tracks.append(str(tid))
    playlist_kind = getattr(playlist, "kind", None)
    del candidates, best, playlist
    trim_memory()

    # «Мне нравится» (kind=3): Яндекс отдаёт от новых к старым, разворачиваем
    if playlist_kind == 3 and LIKES_OLDEST_FIRST:
        tracks.reverse()
    return title, tracks, declared


# Плейлист на 2000+ треков занимает много памяти, пока читается. Чтобы эта память не оставалась в боте
# насовсем (на бесплатном Render всего 512 МБ), чтение выполняет отдельный короткий процесс.
# Он возвращает только список коротких идентификаторов треков и сразу завершается.
YM_WORKER = r"""
import sys, json, gc
from yandex_music import Client

def log(*a):
    print(*a, file=sys.stderr)

args = json.loads(sys.argv[1])
token = args.get("token") or ""
login, kind, uuid = args.get("login"), args.get("kind"), args.get("uuid")
client = Client(token).init() if token else Client().init()

playlist = None
if uuid:
    for cand in dict.fromkeys([uuid, uuid.split(".", 1)[-1]]):
        try:
            playlist = client.playlist(cand)
        except Exception as e:
            log("Плейлист", cand, "не открылся:", e)
            playlist = None
        if playlist:
            break
    if not playlist:
        raise SystemExit("Плейлист по этой ссылке не найден")
else:
    playlist = client.users_playlists(int(kind), login)
    if isinstance(playlist, list):
        playlist = playlist[0]

title = getattr(playlist, "title", None) or "Плейлист"
declared = getattr(playlist, "track_count", None)
playlist_kind = getattr(playlist, "kind", None)

def ids_of(items):
    out = []
    for item in items:
        inner = getattr(item, "track", None) or item
        base = getattr(item, "id", None) or getattr(inner, "id", None)
        if base is None:
            continue
        alb = getattr(item, "album_id", None)
        if not alb:
            albums = getattr(inner, "albums", None)
            if albums:
                alb = getattr(albums[0], "id", None)
        if alb:
            out.append(str(base) + ":" + str(alb))
        else:
            out.append(str(getattr(item, "track_id", None) or base))
    return out

# Яндекс по-разному отдаёт список в разных запросах (часть треков может теряться):
# берём самый полный вариант, остальные запрашиваем только если первого не хватило
best = ids_of(list(playlist.tracks or []))
sizes = {"playlist.tracks": len(best)}
if not declared or len(best) < declared:
    try:
        ids2 = ids_of(list(playlist.fetch_tracks() or []))
        sizes["fetch_tracks"] = len(ids2)
        if len(ids2) > len(best):
            best = ids2
        del ids2
        gc.collect()
    except Exception as e:
        log("fetch_tracks недоступен:", e)
    try:
        owner_uid = getattr(getattr(playlist, "owner", None), "uid", None)
        if owner_uid and playlist_kind is not None:
            other = client.users_playlists(playlist_kind, owner_uid)
            if isinstance(other, list):
                other = other[0] if other else None
            if other is not None:
                ids3 = ids_of(list(other.tracks or []))
                sizes["users_playlists"] = len(ids3)
                if len(ids3) > len(best):
                    best = ids3
                del ids3
    except Exception as e:
        log("users_playlists недоступен:", e)
log("Плейлист '%s': заявлено Яндексом=%s, получено=%s" % (title, declared, sizes))
print(json.dumps({"title": title, "declared": declared, "tracks": best, "kind": playlist_kind}, ensure_ascii=False))
"""


def yandex_get_playlist(token, login=None, kind=None, uuid=None):
    """
    Возвращает (название плейлиста, список идентификаторов треков, сколько треков заявил Яндекс).
    Чтение идёт в отдельном процессе, чтобы после него в памяти бота ничего лишнего не оставалось.
    """
    args = {"token": token or "", "login": login, "kind": kind, "uuid": uuid}
    try:
        proc = subprocess.run(
            [sys.executable, "-c", YM_WORKER, json.dumps(args, ensure_ascii=False)],
            capture_output=True, text=True, timeout=300,
        )
        for line in (proc.stderr or "").strip().splitlines()[-6:]:
            logging.info(f"плейлист: {line[:200]}")
        failure = None
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()
            failure = tail[-1] if tail else "не удалось прочитать плейлист"
        else:
            data = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception as e:
        logging.warning(f"Отдельный процесс чтения плейлиста не сработал ({e}), читаю в самом боте")
        return _yandex_get_playlist_inprocess(token, login, kind, uuid)
    if failure:
        raise ValueError(failure)
    tracks = list(data.get("tracks") or [])
    if data.get("kind") == 3 and LIKES_OLDEST_FIRST:
        tracks.reverse()  # «Мне нравится»: Яндекс отдаёт от новых к старым
    logging.info(f"Плейлист открыт: {len(tracks)} треков. Память: {mem_report()}")
    return data.get("title") or "Плейлист", tracks, data.get("declared")


def get_yclient():
    """Общий клиент Яндекса (создаётся при первом обращении)."""
    global YCLIENT
    if YCLIENT is None:
        YCLIENT = Client(YANDEX_TOKEN).init() if YANDEX_TOKEN else Client().init()
    return YCLIENT


def yandex_search_tracks(text, limit=5):
    """Ищет треки в Яндекс Музыке по тексту. Возвращает список словарей id/title/artists/duration."""
    client = get_yclient()
    res = client.search(text, type_="track")
    items = list(getattr(getattr(res, "tracks", None), "results", None) or [])[:limit]
    out = []
    for t in items:
        title = t.title
        version = getattr(t, "version", None)
        if version and version.lower() not in title.lower():
            title = f"{title} ({version})"
        album_id = t.albums[0].id if getattr(t, "albums", None) else None
        out.append(
            {
                "id": f"{t.id}:{album_id}" if album_id else str(t.id),
                "title": title,
                "artists": ", ".join(a.name for a in t.artists),
                "duration": (t.duration_ms / 1000) if t.duration_ms else None,
            }
        )
    return out


def deezer_search(text, limit=5):
    """Ищет треки в каталоге Deezer (бесплатный открытый API): название, исполнитель, длительность, обложка."""
    url = f"https://api.deezer.com/search/track?limit={limit}&q={urllib.parse.quote(text)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out = []
    for t in data.get("data") or []:
        out.append(
            {
                "src": "dz",
                "id": str(t.get("id")),
                "title": t.get("title") or "",
                "artists": (t.get("artist") or {}).get("name", ""),
                "duration": t.get("duration") or None,
                "cover_url": (t.get("album") or {}).get("cover_medium")
                or (t.get("album") or {}).get("cover"),
            }
        )
    return out


def catalog_search(text):
    """Яндекс Музыка + Deezer. Каждый каталог может отказать, это не страшно. Возвращает до 6 вариантов."""
    merged, seen = [], set()
    sources = (("ym", lambda: yandex_search_tracks(text, 4)), ("dz", lambda: deezer_search(text, 4)))
    for name, fn in sources:
        try:
            items = fn()
        except Exception as e:
            logging.warning(f"Каталог {name} не ответил: {e}")
            continue
        for it in items:
            it["src"] = name
            key = squash(it["artists"] + it["title"])
            if key in seen:
                continue
            seen.add(key)
            merged.append(it)
    return merged[:6]


def prepare_cover(url, key):
    """Скачивает картинку и готовит из неё квадратную обложку для Telegram (до 240 px). Путь или None."""
    if not url:
        return None
    raw = os.path.join(DOWNLOAD_DIR, f"raw_{key}")
    out = os.path.join(DOWNLOAD_DIR, f"cover_{key}.jpg")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp, open(raw, "wb") as f:
            f.write(resp.read(4_000_000))
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-vf",
             "scale=240:240:force_original_aspect_ratio=increase,crop=240:240", "-q:v", "4", out],
            capture_output=True, timeout=30,
        )
        return out if os.path.exists(out) and os.path.getsize(out) > 0 else None
    except Exception as e:
        logging.info(f"Обложка не загрузилась: {e}")
        return None
    finally:
        if os.path.exists(raw):
            os.remove(raw)


def catalog_track_info(item):
    """(название, артисты, путь к обложке, длительность) для варианта из каталога."""
    if item.get("src") == "dz":
        cover = prepare_cover(item.get("cover_url"), f"dz{item['id']}")
        return item["title"], item["artists"], cover, item.get("duration")
    return yandex_track_info(item["id"])


def split_artist_title(title, uploader):
    """Из названия вида «Исполнитель - Название» достаёт (название, исполнитель)."""
    t = re.sub(
        r"\s*[\(\[]\s*(official|lyric|audio|video|music video|hd|hq|clip|клип)[^\)\]]*[\)\]]",
        "", title or "", flags=re.IGNORECASE,
    ).strip()
    parts = re.split(r"\s+[-–—]\s+", t, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[1].strip(), parts[0].strip()
    artist = re.sub(r"\s*-\s*Topic$", "", uploader or "", flags=re.IGNORECASE).strip()
    return t or (title or "Трек"), artist or "—"


def official_cover_url(title, duration):
    """Ищет официальную обложку в Deezer. Берёт её, только если трек совпал по названию, исполнителю и длительности."""
    text = re.sub(r"[\(\[].*?[\)\]]", " ", title or "").strip()
    if not text:
        return None
    qwords = norm_words(text)
    try:
        items = deezer_search(text, 5)
    except Exception:
        return None
    for it in items:
        fw = norm_words(it["artists"] + " " + it["title"])
        if fuzzy_overlap(fw, qwords) >= 0.8 and fuzzy_overlap(qwords, fw) >= 0.6:
            if duration and it.get("duration") and abs(it["duration"] - duration) > 20:
                continue
            return it.get("cover_url")
    return None


def raw_search(text):
    """
    Прямой поиск на SoundCloud и YouTube без каталогов. Возвращает до 7 вариантов.
    Подходит для треков, которых нет в Яндекс Музыке.
    """
    qwords = norm_words(text)
    entries = []
    base = {
        "quiet": True, "no_warnings": True, "skip_download": True, "ignoreerrors": True,
        "ignore_no_formats_error": True, "socket_timeout": 30,
    }
    try:
        opts = dict(base, logger=YtLogger(False))
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"scsearch8:{text}", download=False)
        for e in (info or {}).get("entries") or []:
            if e:
                entries.append(("SC", e))
    except Exception as e:
        logging.warning(f"Прямой поиск SoundCloud: {e}")
    if not yt_is_blocked():
        try:
            opts = dict(base, extract_flat=True, logger=YtLogger(True))
            use_warp(opts, True)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch6:{text}", download=False)
            for e in (info or {}).get("entries") or []:
                if e:
                    entries.append(("YT", e))
        except Exception as e:
            logging.warning(f"Прямой поиск YouTube: {e}")

    out, seen = [], set()
    for tag, e in entries:
        url = e.get("webpage_url") or e.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        dur = e.get("duration")
        if dur and (dur < 60 or dur > 900):
            continue  # отрывки и длинные миксы
        title = e.get("title") or ""
        uploader = e.get("uploader") or e.get("channel") or ""
        found = norm_words(title + " " + uploader)
        rel = fuzzy_overlap(qwords, found)
        if rel < 0.5:
            continue
        bad = bool((norm_words(title) & BAD_WORDS) - qwords)
        thumb = e.get("thumbnail")
        if not thumb and e.get("thumbnails"):
            thumb = e["thumbnails"][-1].get("url")
        out.append(
            {"src": tag, "url": url, "title": title, "uploader": uploader, "duration": dur,
             "thumb": thumb, "bad": bad, "rel": rel}
        )
    out.sort(key=lambda r: (r["bad"], -r["rel"]))
    return out[:7]


def yandex_track_info(track_id):
    """Возвращает (название, артисты, путь к обложке или None, длительность в секундах или None)."""
    found = get_yclient().tracks([track_id])
    if not found:
        raise RuntimeError("Яндекс не вернул данные трека")
    track = found[0]
    title = track.title
    # у Яндекса версия трека (Remix, Slowed, Live...) лежит в отдельном поле
    version = getattr(track, "version", None)
    if version and version.lower() not in title.lower():
        title = f"{title} ({version})"
    artists = ", ".join(a.name for a in track.artists)
    duration = None
    if track.duration_ms:
        duration = track.duration_ms / 1000
    cover_path = None
    try:
        cover_path = os.path.join(DOWNLOAD_DIR, f"cover_{track.id}.jpg")
        track.download_cover(cover_path, size="200x200")
    except Exception:
        cover_path = None
    return title, artists, cover_path, duration


# ---------- умный поиск аудио ----------
TRANSLIT_READ = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def translit_text(text):
    """Читаемая латиница для русского текста; None, если в тексте нет кириллицы."""
    low = (text or "").lower()
    if not re.search(r"[а-яё]", low):
        return None
    out = "".join(TRANSLIT_READ.get(ch, ch) for ch in low)
    return re.sub(r"\s+", " ", out).strip()



def squash(text):
    """Слитное написание без пробелов и знаков: 'Bruno Mars' и 'brunomars' становятся одинаковыми."""
    return skeleton(re.sub(r"[\W_]+", "", (text or "").lower()))


def score_entry(entry, artist_words, first_artist_words, title_core_words, title_full_words,
                artists_text="", first_artist_text=""):
    """Оценка того, насколько найденный результат похож на нужный трек."""
    found_title = entry.get("title") or ""
    uploader = entry.get("uploader") or entry.get("channel") or ""
    found_words = norm_words(found_title + " " + uploader)

    title_part = fuzzy_overlap(title_core_words, found_words)
    artist_part = fuzzy_overlap(artist_words, found_words)

    # исполнитель должен быть в названии файла или в имени канала, иначе это
    # скорее всего чужой кавер или другой трек с таким же названием.
    # Достаточно половины значимых слов или двух совпавших слов (длинные названия групп
    # часто сокращают).
    core_artist = {w for w in artist_words if w not in STOP_WORDS} or set(artist_words)
    core_first = {w for w in first_artist_words if w not in STOP_WORDS} or set(first_artist_words)
    artist_hits = fuzzy_hits(core_artist, found_words)
    first_hits = fuzzy_hits(core_first, found_words)
    artist_ok = bool(
        (core_artist and (artist_hits >= 2 or artist_hits / len(core_artist) >= 0.5))
        or (core_first and first_hits / len(core_first) >= 0.5)
    )

    # исполнитель, записанный слитно («brunomars», «dopeclvb» как имя канала): сравниваем
    # слитные написания, иначе официальные загрузки артистов отбрасывались
    squashed_found = squash(found_title + " " + uploader)
    squashed_uploader = squash(uploader)
    uploader_is_artist = False
    for name in (first_artist_text, artists_text):
        sq = squash(name)
        if len(sq) >= 4 and sq in squashed_found:
            artist_ok = True
        if len(sq) >= 4 and sq in squashed_uploader:
            uploader_is_artist = True

    score = title_part * 2 + artist_part
    if uploader_is_artist:
        score += 0.3  # официальная загрузка от самого исполнителя

    # автоматические каналы YouTube «Исполнитель - Topic» хранят оригинальные студийные версии
    if artist_ok and uploader.strip().lower().endswith("topic"):
        score += 0.4

    # слова-пометки (ремикс, кавер, ускорено...), которых нет в оригинальном названии
    found_title_words = norm_words(found_title)
    bad = (found_title_words & BAD_WORDS) - title_full_words

    # небольшой штраф за лишние слова в названии (предпочитаем самое "чистое" название)
    extra = found_title_words - artist_words - title_full_words
    score -= 0.1 * min(len(extra), 4)

    return score, title_part, bad, artist_ok


def is_mostly_latin(text):
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if c.isascii()) / len(letters) > 0.7


YT_CONTROL_AT = 0.0


def yt_control_check():
    """Когда поиск YouTube вернул 0 результатов: проверяет обычным запросом, работает ли поиск вообще (пишет в лог)."""
    global YT_CONTROL_AT
    if time.time() - YT_CONTROL_AT < 300:
        return
    YT_CONTROL_AT = time.time()
    msgs = []

    class _L:
        def debug(self, m): pass
        def info(self, m): pass
        def warning(self, m): pass
        def error(self, m): msgs.append(str(m)[:150])

    try:
        opts = {"quiet": True, "skip_download": True, "extract_flat": True, "socket_timeout": 20, "logger": _L()}
        use_warp(opts, True)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info("ytsearch2:Bruno Mars Talking to the Moon", download=False)
        n = len([e for e in ((info or {}).get("entries") or []) if e])
        if n:
            logging.info(f"Проверка YouTube: поиск работает ({n} рез.), значит этого трека там просто не нашлось")
        else:
            logging.warning(f"Проверка YouTube: поиск НЕ РАБОТАЕТ, 0 результатов. {'; '.join(msgs)[:300]}")
    except Exception as e:
        logging.warning(f"Проверка YouTube: ошибка {str(e)[:200]}")


def search_candidates(query, artist_words, first_artist_words, title_core_words, title_full_words, orig_duration,
                      artists_text="", first_artist_text=""):
    """
    Ищет по запросу. Возвращает два списка кандидатов и статистику:
    точные (оценка, разница_длительности, результат),
    запасные (оценка, разница_длительности, результат, причина, есть_пометка_ремикса)
    и словарь с числом найденных результатов и причин отбраковки (для подсказок пользователю).
    """
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "ignoreerrors": True,
        "skip_download": True,
        "logger": YtLogger(query.startswith("ytsearch")),
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    # для поиска нужны только название, канал и длительность, а не форматы видео
    opts["ignore_no_formats_error"] = True
    if query.startswith("ytsearch"):
        opts["extract_flat"] = True  # быстро и без проверки форматов каждого видео
        use_warp(opts, True)
    elif sc_via_warp():
        opts["proxy"] = WARP_PROXY
    strict, relaxed = [], []
    stats = {"found": 0, "rej_dur": 0, "rej_artist": 0, "rej_title": 0}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
        if not info:
            logging.info("   поиск ничего не вернул (источник мог отказать или результатов нет)")
            return strict, relaxed, stats
        entries = [e for e in (info.get("entries") or []) if e]
        stats["found"] = len(entries)
        logging.info(f"   [{query[:40]}] найдено результатов: {len(entries)}")
        if not entries and query.startswith("ytsearch"):
            yt_control_check()
        if entries and query.startswith("ytsearch"):
            yt_success()
        if entries and query.startswith("scsearch"):
            sc_success()
        for entry in entries:
            found_duration = entry.get("duration")
            if found_duration and found_duration > 600:
                continue  # слишком длинное: микс, альбом целиком

            diff = None
            if found_duration and orig_duration:
                diff = abs(found_duration - orig_duration)
                if diff > RELAXED_DURATION_DIFF:
                    stats["rej_dur"] += 1
                    logging.info(
                        f"   отброшен: '{entry.get('title')}' длительность отличается на {diff:.0f} с"
                    )
                    continue

            score, title_part, bad, artist_ok = score_entry(
                entry, artist_words, first_artist_words, title_core_words, title_full_words,
                artists_text, first_artist_text,
            )
            if diff is not None and diff <= 3:
                score += 0.5
            logging.info(
                f"   кандидат: '{entry.get('title')}' ({entry.get('uploader') or entry.get('channel')}) "
                f"оценка={score:.2f} название={title_part:.2f} исполнитель={'да' if artist_ok else 'нет'} "
                f"разница={diff}"
            )

            if title_part < 0.6:
                stats["rej_title"] += 1
                continue
            if not artist_ok:
                stats["rej_artist"] += 1
                logging.info("      отброшен: исполнитель не подтверждён")
                continue

            if bad:
                reason = "в названии есть пометка вроде remix/cover/ускорено"
                relaxed.append((score, diff or 0, entry, reason, True))
            elif orig_duration and diff is None:
                reason = "не удалось сверить длительность"
                relaxed.append((score, 0, entry, reason, False))
            elif diff is not None and diff > MAX_DURATION_DIFF:
                reason = f"длительность отличается от Яндекса на {diff:.0f} с"
                relaxed.append((score, diff, entry, reason, False))
            else:
                strict.append((score, diff or 0, entry))
    except Exception as e:
        logging.warning(f"Ошибка поиска '{query}': {e}")
    strict.sort(key=lambda x: x[0], reverse=True)
    return strict, relaxed, stats


YT_LIGHT_FAILS = 0          # сколько раз подряд лёгкие способы YouTube не сработали, а тяжёлый да
YT_LIGHT_SKIP_UNTIL = 0.0   # до этого времени лёгкие способы пробуются после тяжёлого, а не перед ним
MEM_KILL_MB = 468          # если занято больше, лишний JavaScript-движок принудительно останавливается


def _kill_js_children():
    """Останавливает дочерние процессы deno (если их нет, ничего не делает). Возвращает, сколько остановлено."""
    killed = 0
    me = os.getpid()
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat") as f:
                    stat = f.read()
                ppid = int(stat.rsplit(")", 1)[1].split()[1])
                if ppid != me:
                    continue
                with open(f"/proc/{name}/cmdline", "rb") as f:
                    cmd = f.read().split(b"\0")[0]
                if b"deno" in os.path.basename(cmd):
                    os.kill(int(name), 9)
                    killed += 1
            except Exception:
                continue
    except Exception:
        pass
    return killed


class MemoryGuard:
    """
    На время скачивания с JavaScript-движком следит за памятью. Если контейнер вот-вот упрётся в лимит
    Render (тогда он перезапускается целиком и теряет перенос), движок останавливается, а скачивание
    этого трека просто считается неудачным. Бот при этом остаётся жив.
    """
    def __init__(self):
        self.stop = threading.Event()
        self.tripped = False
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.wait(0.25):
            total, _own = mem_numbers()
            if total is not None and total > MEM_KILL_MB:
                if _kill_js_children():
                    self.tripped = True
                    logging.warning(f"Память {total:.0f} МБ: JavaScript-движок остановлен, чтобы бот не перезапустился")
                    return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.stop.set()
        return False


def to_mp3(path):
    """Перекодирует файл в mp3 (медленный запасной путь). Возвращает путь к mp3 или None."""
    out = os.path.splitext(path)[0] + ".mp3"
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-vn", "-codec:a", "libmp3lame",
             "-b:a", f"{AUDIO_BITRATE}k", out],
            capture_output=True, timeout=300,
        )
        if r.returncode == 0 and os.path.exists(out):
            return out
    except Exception as e:
        logging.warning(f"Перекодирование в mp3 не удалось: {e}")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return None


def download_url(url, _rotated=False):
    """Скачивает конкретную ссылку и возвращает путь к файлу (m4a или mp3) или None."""
    is_youtube = "youtube.com" in url or "youtu.be" in url
    timing = {}
    if KEEP_ORIGINAL_AUDIO:
        audio_format = "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"
        pps = [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}]
    else:
        audio_format = "bestaudio/best"
        pps = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": AUDIO_BITRATE}]

    def _hook(d):
        if d.get("status") == "finished":
            timing["downloaded"] = time.time()

    base = {
        "format": audio_format,
        "postprocessors": pps,
        "progress_hooks": [_hook],
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "noplaylist": True,
    }
    if COOKIE_FILE:
        base["cookiefile"] = COOKIE_FILE
    base.update(JS_OPTS)
    use_warp(base, is_youtube)
    if "soundcloud.com" in url and sc_via_warp():
        base["proxy"] = WARP_PROXY
    if "bandcamp.com" in url:
        bc_proxy(base)

    # YouTube: если стандартный способ не сработал (часто 403), пробуем другие «клиенты» YouTube.
    # Ошибки в счётчик блокировки идут только если не вышло ни одним способом.
    # Сначала способы, которым не нужен тяжёлый JavaScript-движок (он на бесплатном сервере съедает
    # столько памяти, что Render перезапускает бота), и только потом стандартный.
    global HEAVY_SKIPPED, YT_LIGHT_FAILS, YT_LIGHT_SKIP_UNTIL
    attempts = [(None, "стандартный")]
    if is_youtube:
        attempts = [
            ({"youtube": {"player_client": ["android_vr"]}}, "android_vr"),
            ({"youtube": {"player_client": ["ios"]}}, "ios"),
            (None, "стандартный"),
            ({"youtube": {"player_client": ["android"]}}, "android"),
            ({"youtube": {"player_client": ["tv"]}}, "tv"),
        ]
        if time.time() < YT_LIGHT_SKIP_UNTIL:
            # лёгкие способы в последнее время не работают: не тратим на них время, сразу стандартный
            attempts = [attempts[2], attempts[0], attempts[1], attempts[3], attempts[4]]
    last_error = None
    light_failed_here = False
    t_start = time.time()
    for extractor_args, label in attempts:
        if is_youtube and extractor_args is None:
            trim_memory()
            total_mb, _own = mem_numbers()
            if total_mb is not None:
                heap = int(min(150, 505 - total_mb - 110))
                if heap < 128:
                    logging.info(f"Мало памяти ({total_mb:.0f} МБ), способ с JavaScript-движком пропущен")
                    HEAVY_SKIPPED = True
                    continue
                os.environ["DENO_V8_FLAGS"] = f"--max-old-space-size={heap}"
                HEAVY_SKIPPED = False
                logging.info(f"JavaScript-движок: лимит {heap} МБ, занято {total_mb:.0f} МБ")
        opts = dict(base)
        opts["logger"] = YtLogger(False)
        if extractor_args:
            opts["extractor_args"] = extractor_args
        guard = MemoryGuard() if (is_youtube and extractor_args is None) else None
        try:
            if guard:
                guard.__enter__()
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    continue
                stem = os.path.splitext(ydl.prepare_filename(info))[0]
                mp3 = None
                for ext in (".m4a", ".mp3", ".opus", ".ogg", ".aac", ".webm", ".wav", ".flac", ".mp4"):
                    if os.path.exists(stem + ext):
                        mp3 = stem + ext
                        break
                if mp3 and not mp3.lower().endswith(PLAYABLE_EXTS):
                    mp3 = to_mp3(mp3)  # редкий случай (например, opus): Telegram такое музыкой не покажет
                if mp3 and os.path.exists(mp3):
                    now = time.time()
                    got = timing.get("downloaded", now)
                    logging.info(
                        f"Скачивание: {got - t_start:.0f} с, обработка звука: {now - got:.0f} с "
                        f"({os.path.splitext(mp3)[1]}, {label})"
                    )
                    if is_youtube:
                        yt_success()
                        logging.info(f"YouTube скачан способом: {label}")
                        if label != "стандартный":
                            YT_LIGHT_FAILS = 0
                        elif light_failed_here:
                            YT_LIGHT_FAILS += 1
                            if YT_LIGHT_FAILS >= 2:
                                YT_LIGHT_SKIP_UNTIL = time.time() + 1200
                    return mp3
        except Exception as e:
            last_error = e
            note_sc_error(e)
            text = str(e)
            if guard and guard.tripped:
                HEAVY_SKIPPED = True
            if extractor_args is not None:
                light_failed_here = True
            # не тратим попытки на заведомо безнадёжное
            if not is_youtube or "Sign in to confirm" in text or "not a bot" in text:
                break
            logging.info(f"YouTube, способ «{label}» не сработал: {text[:120]}")
        finally:
            if guard:
                guard.__exit__()
    if last_error is not None:
        text_err = str(last_error)
        if is_youtube and not _rotated and ("Sign in to confirm" in text_err or "not a bot" in text_err):
            if rotate_warp():
                logging.info("Новый адрес WARP получен, пробую скачать ещё раз")
                return download_url(url, True)
        if not note_yt_error(last_error, is_youtube):
            logging.warning(f"Ошибка скачивания {url}: {last_error}")
    return None


def deep_search_track(artists, title, orig_duration):
    """
    «Глубокий» поиск ненайденного трека: так же, как работает поиск одного трека на сайтах.
    Проверки мягче (длительность до ±90 с, исполнитель не обязан быть в названии файла),
    лучшие варианты присылаются сразу по нескольку с пометкой ⚠️. Возвращает список (путь, пометка).
    """
    first_artist = artists.split(",")[0].strip()
    title_core = re.sub(r"[\(\[].*?[\)\]]", " ", title).strip() or title
    texts = [f"{first_artist} {title_core}"]
    latin = translit_text(texts[0])
    if latin:
        texts.append(latin)
    texts.append(f"{artists} {title_core}")
    cands = {}
    for t in texts:
        try:
            for r in raw_search(t):
                cands.setdefault(r["url"], r)
        except Exception as e:
            logging.warning(f"Глубокий поиск '{t}': {e}")
        if len(cands) >= 4:
            break
    items = list(cands.values())
    for r in items:
        r["diff"] = abs(r["duration"] - orig_duration) if (r["duration"] and orig_duration) else None
    items = [r for r in items if r["diff"] is None or r["diff"] <= 90]
    items.sort(key=lambda r: (r["bad"], r["diff"] if r["diff"] is not None else 45, -r["rel"]))
    found = []
    for r in items[:8]:
        if len(found) >= MAX_VARIANTS:
            break
        logging.info(f"Глубокий поиск, пробую: '{r['title']}' ({r['uploader']}) {r['src']}")
        path = download_url(r["url"])
        if path:
            note = f"глубокий поиск: {r['title']} ({r['uploader']}), {fmt_dur(r['duration'])}"
            if r["diff"] is not None:
                note += f", разница с Яндексом {r['diff']:.0f} с"
            if r["bad"]:
                note += ", в названии есть пометка remix/cover/ускорено"
            found.append((path, note))
    n = len(found)
    return [(p, f"вариант {i + 1} из {n}: {t}" if n > 1 else t) for i, (p, t) in enumerate(found)]


_STYLE_MAP = str.maketrans({
    "Σ": "E", "Ξ": "E", "Δ": "A", "Λ": "A", "∀": "A", "Ω": "O", "†": "t", "¥": "Y", "Ʊ": "U", "ᴜ": "u",
    "Η": "H", "Ρ": "P", "Τ": "T", "Ν": "N", "Μ": "M", "Κ": "K", "Β": "B", "Ε": "E", "Α": "A", "Ο": "O",
    "Ι": "I", "Χ": "X", "Ζ": "Z", "Υ": "Y", "Θ": "O", "ǂ": "t", "‡": "t", "☆": "", "★": "",
})


def plain_text(text):
    """Стилизованное название («WHΣN †HΣ RΔIN») в обычные буквы, чтобы найти трек, подписанный нормально."""
    if not text:
        return text
    out = text.translate(_STYLE_MAP)
    out = re.sub(r"\b8(?=[A-Za-z]{2})", "B", out)
    out = re.sub(r"(?<=[A-Za-z])8(?=[A-Za-z])", "B", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def download_track_public(artists, title, orig_duration=None, allow_relaxed=True, sources="all", max_try=8):
    """Обычный поиск; если не нашлось, а название стилизовано спецсимволами, повторяет с обычными буквами."""
    files, hint = _download_track_public_core(artists, title, orig_duration, allow_relaxed, sources, max_try)
    if files:
        return files, hint
    p_title, p_artists = plain_text(title), plain_text(artists)
    if (p_title, p_artists) != (title, artists) and p_title:
        logging.info(f"Повторный поиск обычными буквами: {p_artists} — {p_title}")
        files2, hint2 = _download_track_public_core(p_artists, p_title, orig_duration, allow_relaxed, sources, max_try)
        if files2:
            return files2, hint2
    return files, hint


def _download_track_public_core(artists, title, orig_duration=None, allow_relaxed=True, sources="all", max_try=8):
    """
    Главная функция: ищет лучший вариант трека и скачивает его.
    Возвращает (список из пар (путь к файлу, предупреждение или None), подсказка почему не найдено).
    В режиме «максимум» вместо одного сомнительного варианта возвращается до MAX_VARIANTS разных.
    allow_relaxed=False («точный» режим): сомнительные варианты не отправляются совсем.
    sources: "all" (SoundCloud и YouTube), "sc" (только SoundCloud) или "yt" (только YouTube): в альбомах
    сначала идут быстрые источники, а YouTube только для оставшихся.
    Все поисковые запросы выполняются одновременно, поэтому ненайденный трек не съедает минуты.
    """
    logging.info(f"Ищу: {artists} — {title} (длительность {orig_duration}, сомнительные: {allow_relaxed})")
    first_artist = artists.split(",")[0].strip()

    # название без скобок: "Трек (feat. Кто-то)" -> "Трек"
    title_core = re.sub(r"[\(\[].*?[\)\]]", " ", title).strip()
    if not title_core:
        title_core = title

    artist_words = norm_words(artists)
    first_artist_words = norm_words(first_artist)
    title_core_words = norm_words(title_core)
    title_full_words = norm_words(title)

    # варианты запроса без повторов
    query_texts = []
    variants = [
        f"{artists} - {title}",
        f"{first_artist} - {title_core}",
    ]
    # на SoundCloud русские исполнители часто подписаны латиницей
    latin_variant = translit_text(f"{first_artist} {title_core}")
    if latin_variant:
        variants.append(latin_variant)
    variants.append(f"{title_core} {first_artist}")
    # только название: исполнителя всё равно проверяет оценка результата
    if len(title_core) >= 5:
        variants.append(title_core)
    for text in variants:
        if text and text not in query_texts:
            query_texts.append(text)

    # для YouTube второй запрос выводит автоматические «Topic»-каналы с оригиналами
    yt_texts = query_texts[:1] + [f"{first_artist} {title_core} topic"]

    sc_queries = [f"scsearch8:{t}" for t in query_texts]
    yt_queries = [f"ytsearch4:{t}" for t in yt_texts]

    deadline = time.time() + TRACK_TIME_LIMIT
    strict_pool, relaxed_pool = {}, {}
    totals = {"found": 0, "rej_dur": 0, "rej_artist": 0, "rej_title": 0}

    def run_queries(qs):
        """Запросы одного источника идут по очереди (чтобы SoundCloud не отвечал 403 из-за частоты)."""
        out = []
        for q in qs:
            if time.time() > deadline:
                break
            if q.startswith("ytsearch") and yt_is_blocked():
                break
            if q.startswith("scsearch") and sc_paused():
                break
            res = search_candidates(
                q, artist_words, first_artist_words, title_core_words,
                title_full_words, orig_duration, artists, first_artist,
            )
            out.append(res)
            if q.startswith("scsearch"):
                if res[0]:
                    break  # хороший вариант уже есть, остальные формулировки не нужны
                time.sleep(0.5)
        return out

    # --- поиск: SoundCloud и YouTube одновременно, внутри источника по очереди ---
    pool_exec = ThreadPoolExecutor(max_workers=2)
    futures = []
    if sources in ("all", "sc"):
        futures.append(pool_exec.submit(run_queries, sc_queries))
    if sources in ("all", "yt") and not yt_is_blocked():
        futures.append(pool_exec.submit(run_queries, yt_queries))
    try:
        for fut in as_completed(futures, timeout=max(5, deadline - time.time())):
            try:
                batch = fut.result()
            except Exception as e:
                logging.warning(f"Сбой запроса: {e}")
                continue
            for strict, relaxed, stats in batch:
                for k in totals:
                    totals[k] += stats.get(k, 0)
                for cand in strict:
                    url = cand[2].get("webpage_url") or cand[2].get("url")
                    if url and url not in strict_pool:
                        strict_pool[url] = cand
                for cand in relaxed:
                    url = cand[2].get("webpage_url") or cand[2].get("url")
                    if url and url not in relaxed_pool:
                        relaxed_pool[url] = cand
    except FuturesTimeout:
        logging.info(f"Лимит времени на поиск ({TRACK_TIME_LIMIT} с) исчерпан")
    finally:
        pool_exec.shutdown(wait=False, cancel_futures=True)

    # --- скачивание лучших точных вариантов ---
    best = sorted(strict_pool.items(), key=lambda kv: kv[1][0], reverse=True)
    for url, (score, diff, entry) in best[:max_try]:
        logging.info(f"Выбран: '{entry.get('title')}' (оценка {score:.2f})")
        path = download_url(url)
        if path:
            return [(path, None)], None

    # --- запасные варианты (только в режиме «максимум»): присылаем сразу несколько ---
    if relaxed_pool and allow_relaxed:
        pool = sorted(relaxed_pool.values(), key=lambda c: (c[4], c[1], -c[0]))
        found = []
        for score, diff, entry, reason, is_bad in pool[:5]:
            if len(found) >= MAX_VARIANTS:
                break
            url = entry.get("webpage_url") or entry.get("url")
            logging.info(f"Запасной вариант: '{entry.get('title')}' ({reason})")
            path = download_url(url)
            if path:
                who = entry.get("uploader") or entry.get("channel") or "?"
                found.append((path, f"{reason}. Найдено: {entry.get('title')} ({who}), {fmt_dur(entry.get('duration'))}"))
        if found:
            total_found = len(found)
            files = [
                (path, f"вариант {i + 1} из {total_found}: {note}") if total_found > 1 else (path, note)
                for i, (path, note) in enumerate(found)
            ]
            return files, None

    # --- подсказка, почему не нашлось ---
    if strict_pool or (relaxed_pool and allow_relaxed):
        hint = "варианты нашлись, но скачать не удалось (защита или ошибка источника)"
    elif relaxed_pool:
        hint = "есть похожий вариант с другой длительностью или пометкой, режим «максимум» может его найти"
    elif totals["rej_artist"] and not totals["rej_dur"]:
        hint = "трек с таким названием есть, но исполнитель не совпал"
    elif totals["rej_dur"]:
        hint = "найдены версии с сильно другой длительностью"
    elif totals["found"] == 0:
        hint = "источники ничего не вернули"
        if yt_is_blocked():
            hint += " (источник временно недоступен)"
        if sc_paused():
            hint += " (источник временно недоступен)"
    else:
        hint = "подходящих вариантов не нашлось"
    return [], hint


# ---------- диагностика источников (команда /diag) ----------
class CaptureLogger:
    """Собирает сообщения yt-dlp, чтобы показать их в диагностике."""

    def __init__(self, youtube=False):
        self.msgs = []
        self.youtube = youtube

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        self.msgs.append(str(msg))

    def error(self, msg):
        self.msgs.append(str(msg))
        note_yt_error(msg, self.youtube)


def _short(text, limit=220):
    text = re.sub(r"\s+", " ", str(text)).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def run_diagnostics(query):
    """Проверяет YouTube и SoundCloud на одном запросе и возвращает отчёт текстом."""
    lines = []
    try:
        version = yt_dlp.version.__version__
    except Exception:
        version = "неизвестна"
    lines.append(f"yt-dlp: версия {version}")
    lines.append(f"JS-движок: {'подключён' if JS_OPTS else 'НЕ подключён'}")
    lines.append(f"Cookies: {'есть' if COOKIE_FILE else 'нет'}")
    lines.append(f"WARP-прокси для YouTube: {WARP_STATUS}")
    lines.append(f"Память: {mem_report()}")
    lines.append(f"Отправлено в Telegram с запуска: {BYTES_SENT / 1048576:.0f} МБ (лимит Render: 5 ГБ в месяц)")
    lines.append(f"YouTube помечен как заблокированный: {'да' if yt_is_blocked() else 'нет'}")
    lines.append(f"Запрос: {query}")
    lines.append("")

    # --- YouTube: поиск ---
    cap = CaptureLogger(youtube=True)
    opts = {
        "quiet": True,
        "skip_download": True,
        "extract_flat": True,
        "ignore_no_formats_error": True,
        "socket_timeout": 30,
        "logger": cap,
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    use_warp(opts, True)
    entries = []
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch4:{query}", download=False)
        entries = [e for e in ((info or {}).get("entries") or []) if e]
    except Exception as e:
        cap.msgs.append(str(e))
    lines.append(f"YouTube, поиск: результатов {len(entries)}")
    for e in entries[:3]:
        lines.append(
            f"  • {_short(e.get('title'), 60)} — {_short(e.get('channel') or e.get('uploader'), 40)} "
            f"({e.get('duration')} с)"
        )
    for m in cap.msgs[:2]:
        lines.append(f"  ! {_short(m)}")

    # --- YouTube: доступны ли форматы у первого видео (без скачивания) ---
    if entries:
        url = entries[0].get("url") or entries[0].get("webpage_url")
        cap2 = CaptureLogger(youtube=True)
        o2 = {
            "quiet": True,
            "skip_download": True,
            "format": "bestaudio/best",
            "noplaylist": True,
            "socket_timeout": 45,
            "logger": cap2,
        }
        if COOKIE_FILE:
            o2["cookiefile"] = COOKIE_FILE
        o2.update(JS_OPTS)
        use_warp(o2, True)
        try:
            with yt_dlp.YoutubeDL(o2) as ydl:
                inf = ydl.extract_info(url, download=False)
            fmts = (inf or {}).get("formats") or []
            audio = [f for f in fmts if f.get("acodec") not in (None, "none")]
            lines.append(f"YouTube, видео 1: форматов {len(fmts)}, из них с аудио {len(audio)}")
        except Exception as e:
            cap2.msgs.append(str(e))
            lines.append("YouTube, видео 1: форматы получить НЕ удалось")
        for m in cap2.msgs[:2]:
            lines.append(f"  ! {_short(m)}")
    lines.append("")

    # --- SoundCloud: поиск ---
    cap3 = CaptureLogger()
    o3 = {
        "quiet": True,
        "skip_download": True,
        "ignoreerrors": True,
        "ignore_no_formats_error": True,
        "socket_timeout": 30,
        "logger": cap3,
    }
    sc_entries = []
    try:
        with yt_dlp.YoutubeDL(o3) as ydl:
            info = ydl.extract_info(f"scsearch4:{query}", download=False)
        sc_entries = [e for e in ((info or {}).get("entries") or []) if e]
    except Exception as e:
        cap3.msgs.append(str(e))
    lines.append(f"SoundCloud, поиск: результатов {len(sc_entries)}")
    for e in sc_entries[:3]:
        lines.append(
            f"  • {_short(e.get('title'), 60)} — {_short(e.get('uploader'), 30)} ({e.get('duration')} с)"
        )
    drm = sum(1 for m in cap3.msgs if "DRM" in m)
    if drm:
        lines.append(f"  ! {drm} рез. закрыты защитой (DRM)")

    # --- Bandcamp: поиск и открытие страницы ---
    lines.append("")
    try:
        bc = bc_api_search(query)
        lines.append(f"Bandcamp, поиск: результатов {len(bc)} (способ: {BC_LAST_METHOD})")
        if not bc:
            for d in BC_DEBUG[:4]:
                lines.append(f"  ! {_short(d, 140)}")
        for r in bc[:3]:
            lines.append(f"  • [{r['type']}] {_short(r['name'], 40)} — {_short(r['band'], 30)}")
        first = next((r for r in bc if r["type"] in ("a", "t")), None)
        if first:
            with yt_dlp.YoutubeDL(bc_proxy({"quiet": True, "skip_download": True, "extract_flat": "in_playlist",
                                            "socket_timeout": 20, "logger": CaptureLogger()})) as ydl:
                inf = ydl.extract_info(first["url"], download=False)
            n = len((inf or {}).get("entries") or []) or 1
            lines.append(f"Bandcamp, страница открылась: треков {n}")
    except Exception as e:
        lines.append("Bandcamp: не ответил")
        for d in BC_DEBUG[:6]:
            lines.append(f"  ! {_short(d, 80)}")
    return "\n".join(lines)


# ---------- разбор диапазона ----------
def parse_selection(arg_text, total):
    """
    Возвращает (начало, конец), нумерация с 1, или None, если запись непонятна.
      "5"      -> первые 5 треков
      "1-100"  -> треки с 1-го по 100-й
    """
    arg_text = (arg_text or "").strip()
    if not arg_text:
        return None

    match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", arg_text)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
    elif arg_text.isdigit():
        start, end = 1, int(arg_text)
    else:
        return None

    end = min(end, total)
    if start < 1 or start > end:
        return None
    return start, end


# ---------- тексты интерфейса ----------
MENU_TEXT = (
    "👋 <b>Привет!</b>\n\n"
    "Я переношу плейлисты из Яндекс Музыки в Telegram: название, исполнитель, "
    "обложка и сам трек.\n\n"
    "<b>Как начать</b>\n"
    "Отправьте мне ссылку на плейлист, нажмите «Найти один трек» или «Найти альбом».\n\n"
    "Нужна помощь со ссылкой? Загляните в раздел «Помощь» ниже 👇"
)

INFO_TEXTS = {
    "how": (
        "📖 <b>Как это работает</b>\n\n"
        "1️⃣ Вы присылаете ссылку на открытый плейлист Яндекс Музыки.\n"
        "2️⃣ Бот читает список: названия, исполнителей, обложки.\n"
        "3️⃣ Для каждого трека бот ищет лучшую версию на открытых музыкальных площадках.\n"
        "4️⃣ Готовые треки с обложками приходят вам в этот чат.\n\n"
        "Качество звука: MP3, 192 кбит/с. Используйте бот только для личного архива."
    ),
    "time": (
        "⏱ <b>Время и работа в фоне</b>\n\n"
        "Перенос большого плейлиста занимает много времени: в среднем около минуты на трек. "
        "100 треков это примерно 1,5–2 часа.\n\n"
        "🌙 <b>Бот работает на сервере.</b> Нажмите «Перенести», затем можно закрыть Telegram "
        "или выключить телефон: треки будут приходить в чат сами, а когда вы вернётесь, всё уже будет на месте.\n\n"
        "📦 Для больших плейлистов удобнее переносить <b>частями по 100 треков</b>: "
        "после каждой части бот предложит следующую одной кнопкой.\n\n"
        "⏹ Остановить перенос можно в любой момент кнопкой или командой /stop.\n\n"
        "🔁 Если бот перезапустится (бесплатный сервер иногда это делает), отправьте ссылку "
        "заново и выберите «Свой диапазон», начав с номера следующего за последним присланным треком."
    ),
    "search": (
        "🔎 <b>О поиске</b>\n\n"
        "Бот не берёт первый попавшийся файл. Он сравнивает название, исполнителя и длительность, "
        "чтобы найти именно оригинал, а не ремикс, кавер или ускоренную версию.\n\n"
        "Поэтому поиск редких или малоизвестных треков может занимать несколько минут: "
        "бот пробует разные варианты запроса и разные площадки, чтобы выбрать лучшую версию.\n\n"
        "🎯 <b>Точный режим</b> (по умолчанию): бот присылает только трек, в котором совпали "
        "название, исполнитель и длительность. Если такого нет, трек попадёт в список «не найдено».\n\n"
        "🌐 <b>Режим «максимум»</b>: бот дополнительно присылает похожие варианты (другая длительность, "
        "возможный ремикс). Они подписаны ⚠️ и перечислены в итоговом сообщении. "
        "Переключатель находится в карточке плейлиста."
    ),
    "help": (
        "❓ <b>Помощь</b>\n\n"
        "<b>Где взять ссылку?</b>\n"
        "Откройте плейлист в Яндекс Музыке, нажмите «Поделиться» и скопируйте ссылку. "
        "Можно также скопировать адрес из адресной строки браузера. "
        "Всё, что идёт после знака «?», можно не убирать.\n\n"
        "<b>«Мне нравится»</b>\n"
        "Откройте плейлист и нажмите «Поделиться». В настройках приватности "
        "Яндекс Музыки плейлист должен быть открыт.\n\n"
        "<b>Бот пишет, что не может открыть плейлист</b>\n"
        "Скорее всего, плейлист закрыт для посторонних. Откройте доступ и отправьте ссылку снова.\n\n"
        "<b>Команды</b>\n"
        "/start — главное меню\n"
        "/find — найти один трек\n"
        "/stop — остановить перенос\n"
        "/help — эта справка"
    ),
}


# ---------- кнопки ----------
def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


SINGLE_PROMPT = (
    "🔍 <b>Поиск одного трека</b>\n\n"
    "Отправьте исполнителя и название одним сообщением, например:\n"
    "<code>Исполнитель - Название</code>\n\n"
    "Сначала я ищу трек в каталогах: оттуда берутся точное название, "
    "обложка и длительность, по которой бот проверяет версию файла.\n"
    "Если трека нет в каталогах, я поищу его напрямую в интернете. "
    "Обложку при этом постараюсь взять из официального каталога."
)


def fmt_dur(seconds):
    if not seconds:
        return "?:??"
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def menu_kb():
    return kb(
        [btn("🔍 Найти один трек", "single"), btn("💿 Найти альбом", "album")],
        [btn("📖 Как это работает", "info:how:menu"), btn("⏱ Время и фон", "info:time:menu")],
        [btn("🔎 О поиске", "info:search:menu"), btn("❓ Помощь", "info:help:menu")],
    )


def fmt_time(count):
    minutes = count
    if minutes < 60:
        return f"около {int(minutes)} мин"
    return f"около {minutes / 60:.1f} ч"


def card_text(session):
    if session.get("mode", "exact") == "exact":
        mode_line = (
            "🎯 <b>Режим: точный.</b> Бот присылает только проверенные совпадения "
            "(тот же исполнитель, почти та же длительность). Сомнительное пропускает."
        )
    else:
        mode_line = (
            "🌐 <b>Режим: максимум.</b> Найдётся больше, но часть треков может оказаться "
            "другой версией. Такие треки будут подписаны ⚠️."
        )
    declared = session.get("declared")
    count_note = ""
    if declared and declared != session["total"]:
        count_note = (
            f"ℹ️ Яндекс указывает {declared}, а список отдал {session['total']}: "
            "часть треков могла быть удалена или скрыта.\n"
        )
    return (
        f"📀 <b>{html.escape(session['title'])}</b>\n"
        f"🎵 Треков: <b>{session['total']}</b>\n"
        f"{count_note}"
        f"⏱ Весь плейлист: {fmt_time(session['total'])}\n\n"
        f"{mode_line}\n\n"
        "Как переносить?\n"
        "• <b>Частями</b> — удобнее для больших плейлистов\n"
        "• <b>Сразу всё</b> — бот работает на сервере, можно закрыть Telegram\n\n"
        "<i>Поиск лучшей версии каждого трека занимает время, это нормально 🙂</i>"
    )


def card_kb(session):
    total = session["total"]
    part_end = min(PART_SIZE, total)
    test_n = min(5, total)
    if session.get("mode", "exact") == "exact":
        mode_btn = btn("🎯 Режим: точный (сменить)", "mode")
    else:
        mode_btn = btn("🌐 Режим: максимум (сменить)", "mode")
    return kb(
        [btn(f"📦 Частями: 1–{part_end}", f"run:1-{part_end}")],
        [btn(f"▶️ Сразу всё ({total})", f"run:1-{total}")],
        [btn("✏️ Свой диапазон", "custom"), btn(f"🎲 Проверка: {test_n} случайных", "rand")],
        [mode_btn],
        [btn("⏱ Как долго?", "info:time:card"), btn("❌ Отмена", "cancel")],
    )


def back_kb(back):
    return kb([btn("⬅️ Назад", f"back:{back}")])


STOP_KB = kb([btn("⏹ Остановить", "stop")])


def progress_bar(done, total, width=10):
    if total <= 0:
        return "░" * width
    filled = int(width * done / total)
    return "▓" * filled + "░" * (width - filled)


# ---------- состояние ----------
sessions = {}      # user_id -> данные о плейлисте
active_jobs = {}   # user_id -> asyncio.Task
stop_events = {}   # user_id -> asyncio.Event
WORK_LOCK = asyncio.Lock()  # перенос идёт по одному плейлисту за раз
queue_ids = []     # кто ждёт очереди
single_wait = set()     # кто сейчас должен прислать запрос для поиска одного трека
single_results = {}     # user_id -> список найденных в Яндексе вариантов
single_busy = set()     # у кого уже идёт поиск одного трека
single_query = {}       # user_id -> последний текстовый запрос
single_raw = {}         # user_id -> результаты прямого поиска на сайтах

# старый формат: music.yandex.ru/users/ЛОГИН/playlists/НОМЕР
LINK_RE = re.compile(
    r"music\.yandex\.(?:ru|com|by|kz|uz)/users/([^/\s?#]+)/playlists/(\d+)", re.IGNORECASE
)
# новый формат: music.yandex.ru/playlists/lk.xxxxxxxx-xxxx-... (параметры после ? игнорируются)
NEW_LINK_RE = re.compile(
    r"music\.yandex\.(?:ru|com|by|kz|uz)/playlists/([\w.\-]+)", re.IGNORECASE
)


# ---------- выполнение переноса ----------
async def safe_edit(chat_id, message_id, text, reply_markup=None):
    try:
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, reply_markup=reply_markup
        )
    except Exception:
        pass


BYTES_SENT = 0  # сколько МБ отправлено в Telegram с запуска бота (Render считает исходящий трафик)


# Уже отправленные треки: повторная отправка по file_id не скачивает файл заново и не тратит трафик Render.
# Кэш хранится в памяти и очищается при перезапуске бота.
FILE_CACHE = {}
FILE_CACHE_MAX = 3000


async def send_cached(chat_id, key):
    """Отправляет трек из кэша. True, если получилось."""
    fid = FILE_CACHE.get(key)
    if not fid:
        return False
    try:
        await bot.send_audio(chat_id, audio=fid)
        return True
    except Exception as e:
        logging.info(f"Кэшированный файл не отправился ({key}): {e}")
        FILE_CACHE.pop(key, None)
        return False


def remember_file(key, msg):
    try:
        fid = msg.audio.file_id
    except Exception:
        return
    if len(FILE_CACHE) >= FILE_CACHE_MAX:
        FILE_CACHE.pop(next(iter(FILE_CACHE)))
    FILE_CACHE[key] = fid


async def send_audio_retry(chat_id, file_path, title, artists, cover, caption):
    """Отправляет трек, при сетевых сбоях повторяет попытку до 3 раз."""
    last_error = None
    try:
        dur = await asyncio.to_thread(probe_duration, file_path)
        dur = int(round(dur)) if dur else None
    except Exception:
        dur = None
    for attempt in range(4):
        try:
            msg = await bot.send_audio(
                chat_id,
                audio=FSInputFile(file_path),
                duration=dur,
                title=title,
                performer=artists,
                thumbnail=FSInputFile(cover) if cover and os.path.exists(cover) else None,
                caption=caption,
            )
            global BYTES_SENT
            try:
                BYTES_SENT += os.path.getsize(file_path)
            except Exception:
                pass
            return msg
        except TelegramRetryAfter as e:
            last_error = e
            await asyncio.sleep(e.retry_after + 1)
        except (TelegramNetworkError, TelegramServerError) as e:
            last_error = e
            logging.warning(f"Сбой отправки (попытка {attempt + 1}/4): {e}")
            await asyncio.sleep(5 * (attempt + 1))
    raise last_error


async def tg_call(fn, *args, **kwargs):
    """Вызов Telegram с повтором при временных сбоях (Bad Gateway, Gateway Timeout, обрыв сети)."""
    last_error = None
    for attempt in range(4):
        try:
            return await fn(*args, **kwargs)
        except TelegramRetryAfter as e:
            last_error = e
            await asyncio.sleep(e.retry_after + 1)
        except (TelegramNetworkError, TelegramServerError) as e:
            last_error = e
            logging.warning(f"Сбой Telegram (попытка {attempt + 1}/4): {e}")
            await asyncio.sleep(5 * (attempt + 1))
    raise last_error


# ---------- сохранение прогресса: перенос продолжится после перезапуска бота ----------
# Бесплатный сервер Render иногда перезапускает бота (нехватка памяти, обновление). Раньше при этом
# перенос обрывался, а кнопки переставали работать. Теперь бот помнит, где остановился:
#  1) в файле state.json (переживает перезапуск самим ботом);
#  2) в закреплённом служебном сообщении в чате STATE_CHAT_ID (переживает и перезапуск сервера Render).
STATE_FILE = "state.json"
STATE_CHAT_ID = os.environ.get("STATE_CHAT_ID", "").strip()
job_state = {}            # user_id -> описание активного переноса
state_msg_id = None
state_last_flush = 0.0
WARP_DONE = asyncio.Event()
RESTART_OWN_MB = 340      # если сам бот занимает больше, между треками он перезапускается
RESTART_TOTAL_MB = 485    # или если занят почти весь контейнер
MIN_RESTART_GAP = 600     # но не чаще раза в 10 минут


def _state_chat():
    try:
        return int(STATE_CHAT_ID)
    except Exception:
        return None


def _parse_state(raw):
    try:
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def persist_state(force=False):
    global state_msg_id, state_last_flush
    data = json.dumps({str(k): v for k, v in job_state.items()}, ensure_ascii=False, separators=(",", ":"))
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(data)
    except Exception as e:
        logging.info(f"Не удалось записать {STATE_FILE}: {e}")
    chat = _state_chat()
    if chat is None:
        return
    now = time.time()
    if not force and now - state_last_flush < 20:
        return
    state_last_flush = now
    text = (
        "💾 Служебное сообщение бота, не удаляйте. Оно нужно, чтобы перенос продолжился "
        "после перезапуска.\nBOTSTATE:" + data
    )[:4000]
    try:
        if state_msg_id:
            await bot.edit_message_text(text=text, chat_id=chat, message_id=state_msg_id, parse_mode=None)
        else:
            m = await bot.send_message(chat, text, parse_mode=None)
            state_msg_id = m.message_id
            try:
                await bot.pin_chat_message(chat, m.message_id, disable_notification=True)
            except Exception as e:
                logging.warning(f"Не удалось закрепить служебное сообщение: {e}")
    except Exception as e:
        msg = str(e)
        if "not modified" in msg:
            return
        logging.warning(f"Не удалось сохранить прогресс в Telegram: {msg[:150]}")
        if "not found" in msg.lower() or "MESSAGE_ID_INVALID" in msg:
            state_msg_id = None  # сообщение удалили: в следующий раз создадим новое


async def load_state():
    """Сохранённые переносы: сначала из файла, а если его нет (новый сервер), из закреплённого сообщения."""
    global state_msg_id
    raw = None
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            raw = f.read()
    except Exception:
        pass
    jobs = _parse_state(raw) if raw is not None else None
    chat = _state_chat()
    if chat is not None:
        try:
            info = await bot.get_chat(chat)
            pm = getattr(info, "pinned_message", None)
            text = getattr(pm, "text", None) or ""
            if pm is not None and "BOTSTATE:" in text:
                state_msg_id = pm.message_id
                if jobs is None:
                    jobs = _parse_state(text.split("BOTSTATE:", 1)[1])
        except Exception as e:
            logging.warning(f"Не удалось прочитать служебное сообщение: {str(e)[:150]}")
    return jobs or {}


async def resume_job(user_id, job):
    chat_id = job.get("chat_id")
    if job.get("type") == "album":
        indices = [int(i) for i in (job.get("indices") or [])]
        pending_ids = [int(i) for i in (job.get("pending") or [])]
        item = job.get("item") or {}
        if not chat_id or not (indices or pending_ids) or not item:
            return
        try:
            full = await asyncio.to_thread(with_retry, album_load, item, tries=3)
        except Exception as e:
            logging.warning(f"Не удалось заново открыть альбом для продолжения: {e}")
            await tg_call(
                bot.send_message, chat_id,
                "❌ Бот перезапускался, но не смог заново открыть альбом. Найдите его ещё раз: /album",
            )
            return
        album_sel[user_id] = full
        carry = {k: job.get(k) for k in ("ok", "failed", "flagged", "hints1", "count")}
        status_id = job.get("status_id") if job.get("silent") else None
        if not job.get("silent"):
            await tg_call(
                bot.send_message, chat_id,
                "♻️ Бот перезапускался (бесплатный сервер иногда так делает). Продолжаю альбом "
                f"«{html.escape(item.get('title', ''))}» с трека №{(indices or pending_ids)[0] + 1}.",
            )
        await start_album_job(chat_id, user_id, indices, deep=bool(job.get("deep")),
                              resumed=True, retried=job.get("retried"),
                              pending=[int(i) for i in (job.get("pending") or [])],
                              status_id=status_id, carry=carry)
        return
    link = job.get("link") or {}
    nxt = int(job.get("next") or 1)
    end = int(job.get("end") or 0)
    picks = job.get("picks")
    kind = job.get("kind")
    if not chat_id:
        return
    if (picks is not None and not picks) or (picks is None and nxt > end):
        return  # переносить уже нечего
    if not (link.get("uuid") or (link.get("login") and link.get("kind"))):
        return
    try:
        title, tracks, declared = await asyncio.to_thread(
            with_retry, yandex_get_playlist, YANDEX_TOKEN,
            link.get("login"), link.get("kind"), link.get("uuid"), tries=3,
        )
    except Exception as e:
        logging.warning(f"Не удалось заново открыть плейлист для продолжения: {e}")
        await tg_call(
            bot.send_message, chat_id,
            "❌ Бот перезапускался, но не смог заново открыть плейлист. Отправьте ссылку ещё раз "
            f"и выберите «Свой диапазон», начав с №{(picks[0] if picks else nxt)}.",
        )
        return
    sessions[user_id] = {
        "title": title, "tracks": tracks, "total": len(tracks), "declared": declared,
        "awaiting_range": False, "mode": job.get("mode", "exact"), "link": link,
    }
    first = picks[0] if picks else nxt
    await tg_call(
        bot.send_message, chat_id,
        f"♻️ Бот перезапускался (бесплатный сервер иногда так делает). Продолжаю перенос с №{first}. "
        "Итоговый отчёт будет только по оставшейся части.",
    )
    if picks:
        await start_job(chat_id, user_id, 1, 1, picks=list(picks), kind=kind)
    else:
        await start_job(chat_id, user_id, nxt, end, kind=kind)


async def resume_all():
    jobs = await load_state()
    if not jobs:
        return
    logging.info(f"Найдено прерванных переносов: {len(jobs)}")
    try:
        await asyncio.wait_for(WARP_DONE.wait(), timeout=120)  # ждём, пока подготовится WARP для YouTube
    except asyncio.TimeoutError:
        pass
    for uid_s, job in jobs.items():
        try:
            await resume_job(int(uid_s), job)
        except Exception:
            logging.exception("Не удалось возобновить перенос")


async def maybe_restart_for_memory():
    """Если памяти почти не осталось, бот сам перезапускается между треками и продолжает перенос."""
    total, own = mem_numbers()
    over = (own is not None and own > RESTART_OWN_MB) or (total is not None and total > RESTART_TOTAL_MB)
    if not over and not HEAVY_SKIPPED:
        return
    try:
        last = float(os.environ.get("BOT_RESTARTED_AT", "0") or 0)
    except ValueError:
        last = 0.0
    if time.time() - last < (90 if HEAVY_SKIPPED else MIN_RESTART_GAP):
        return
    logging.warning(f"Памяти мало ({mem_report()}): перезапускаю бота между треками, перенос продолжится сам")
    for j in job_state.values():
        j["silent"] = True      # свой перезапуск: после него лишних сообщений в чат не пишем
    await persist_state(force=True)
    os.environ["BOT_RESTARTED_AT"] = str(time.time())
    try:
        if _warp_proc is not None:
            _warp_proc.terminate()
    except Exception:
        pass
    os.execv(sys.executable, [sys.executable] + sys.argv)


async def run_job(chat_id, user_id, start, end, picks=None, kind=None):
    """picks: список номеров треков (случайная проверка или повтор); иначе берётся диапазон start–end.
    kind="retry": повторный поиск не найденных треков в режиме «максимум»."""
    session = sessions.get(user_id)
    if not session:
        await bot.send_message(chat_id, "Сессия устарела. Отправьте ссылку на плейлист заново.")
        return

    stop_event = stop_events[user_id]
    numbers = list(picks) if picks else list(range(start, end + 1))
    selected = [session["tracks"][n - 1] for n in numbers]
    allow_relaxed = session.get("mode", "exact") == "max" or kind == "retry"
    count = len(selected)
    total_all = session["total"]
    title_escaped = html.escape(session["title"])

    # запоминаем перенос, чтобы он продолжился после перезапуска бота
    job = {
        "chat_id": chat_id, "link": session.get("link"), "start": start, "end": end,
        "next": numbers[0] if numbers else start, "picks": list(numbers) if picks else None,
        "kind": kind, "mode": session.get("mode", "exact"),
    }
    job_state[user_id] = job
    await persist_state(force=True)

    async def mark_progress(offset, number):
        job["next"] = number + 1
        if picks:
            job["picks"] = numbers[offset + 1:]
        await persist_state()

    # --- очередь ---
    if WORK_LOCK.locked():
        queue_ids.append(user_id)
        status = await bot.send_message(
            chat_id,
            f"⏳ Сейчас идёт перенос для другого пользователя.\n"
            f"Вы в очереди, перед вами: <b>{len(queue_ids)}</b>.\n"
            "Начну сам, как только освобожусь. Telegram можно закрыть.",
            reply_markup=STOP_KB,
        )
    else:
        status = await bot.send_message(chat_id, "🚀 Запускаю перенос...", reply_markup=STOP_KB)

    ok, failed, flagged = 0, [], []
    relaxable = []   # номера всех ненайденных треков (для повтора в режиме «максимум»)
    last_done = numbers[0] - 1 if numbers else start - 1
    processed = 0
    stopped = False

    try:
        async with WORK_LOCK:
            if user_id in queue_ids:
                queue_ids.remove(user_id)

            for offset, short_track in enumerate(selected):
                if stop_event.is_set():
                    stopped = True
                    break

                number = numbers[offset]
                cover = None
                file_paths = []
                artists = title = ""
                try:
                    title, artists, cover, duration = await asyncio.to_thread(
                        with_retry, yandex_track_info, short_track
                    )

                    if kind == "retry":
                        where = f"🔎 Глубокий поиск: трек №{number} ({offset + 1} из {count})"
                    elif picks:
                        where = f"🎲 Случайная проверка: трек №{number} ({offset + 1} из {count})"
                    else:
                        where = f"Трек <b>{number}</b> из {end} (часть {start}–{end})"
                    await safe_edit(
                        chat_id,
                        status.message_id,
                        f"⏳ <b>Идёт перенос</b>\n"
                        f"📀 {title_escaped}\n\n"
                        f"{progress_bar(offset, count)} {int(100 * offset / count)}%\n"
                        f"{where}\n\n"
                        f"🎵 {html.escape(artists)} — {html.escape(title)}\n\n"
                        f"✅ Загружено: {ok}   🔍 Не найдено: {len(failed)}\n"
                        "<i>Поиск лучшей версии может занимать несколько минут. "
                        "Telegram можно закрыть.</i>",
                        reply_markup=STOP_KB,
                    )

                    ckey = f"ym:{short_track}"
                    if await send_cached(chat_id, ckey):
                        ok += 1
                        last_done = number
                        processed += 1
                        await mark_progress(offset, number)
                        await asyncio.sleep(1)
                        continue

                    async def search_work():
                        found, why = await asyncio.to_thread(
                            download_track_public, artists, title, duration, allow_relaxed
                        )
                        if not found and kind == "retry":
                            found = await asyncio.to_thread(deep_search_track, artists, title, duration)
                            why = None if found else "глубокий поиск тоже ничего не нашёл"
                        return found, why

                    # поиск идёт в фоне, поэтому кнопка «Остановить» срабатывает сразу,
                    # а не после окончания поиска текущего трека
                    work = asyncio.ensure_future(search_work())
                    stop_wait = asyncio.ensure_future(stop_event.wait())
                    await asyncio.wait({work, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
                    if not work.done():
                        def _discard(task):
                            try:
                                for fp_, _n in task.result()[0]:
                                    if fp_ and os.path.exists(fp_):
                                        os.remove(fp_)
                            except BaseException:
                                pass
                        work.add_done_callback(_discard)
                        stopped = True
                        break
                    stop_wait.cancel()
                    files, hint = work.result()
                    file_paths = [fp for fp, _ in files]
                    if files:
                        for fp, note in files:
                            sent_msg = await send_audio_retry(
                                chat_id, fp, title, artists, cover,
                                f"⚠️ {html.escape(note)}" if note else None,
                            )
                            if len(files) == 1 and not note:
                                remember_file(ckey, sent_msg)
                        ok += 1
                        first_note = next((n for _, n in files if n), None)
                        if first_note:
                            flagged.append(
                                f"№{number}: {artists} — {title} (прислано вариантов: {len(files)})"
                            )
                    else:
                        failed.append(f"№{number}: {artists} — {title} ({hint})" if hint else f"№{number}: {artists} — {title}")
                        relaxable.append(number)
                except Exception as e:
                    logging.exception("Ошибка на треке")
                    failed.append(f"№{number}: {artists or 'трек'} {title} (ошибка: {e})")
                    relaxable.append(number)
                finally:
                    for p in file_paths + [cover]:
                        if p and os.path.exists(p):
                            os.remove(p)

                last_done = number
                processed += 1
                trim_memory()
                logging.info(f"Память после трека №{number}: {mem_report()}")
                await mark_progress(offset, number)
                if offset + 1 < count and not stop_event.is_set():
                    await maybe_restart_for_memory()

                # пауза, чтобы Telegram не ограничил бота за частые отправки
                pause = 3 + (10 if (offset + 1) % 5 == 0 else 0)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=pause)
                except asyncio.TimeoutError:
                    pass
    except Exception:
        logging.exception("Сбой задачи переноса")
    finally:
        if user_id in queue_ids:
            queue_ids.remove(user_id)

    # перенос закончен (или остановлен вручную): продолжать после перезапуска больше нечего
    job_state.pop(user_id, None)
    await persist_state(force=True)

    # --- итог ---
    if stopped:
        await safe_edit(chat_id, status.message_id, f"⏹ Перенос остановлен на треке №{last_done}.")
        header = f"⏹ <b>Остановлено</b> на №{last_done}"
    elif kind == "retry":
        await safe_edit(chat_id, status.message_id, "✅ Глубокий поиск завершён.")
        header = "🔎 <b>Глубокий поиск готов</b>"
    elif picks:
        await safe_edit(chat_id, status.message_id, "✅ Случайная проверка обработана.")
        header = "🎲 <b>Случайная проверка готова</b>"
    else:
        await safe_edit(chat_id, status.message_id, f"✅ Часть {start}–{end} обработана.")
        header = f"✅ <b>Часть {start}–{end} готова</b>"

    lines = [header, f"🎵 Загружено: <b>{ok}</b> из {max(processed, 0)}"]
    if flagged:
        lines.append(f"⚠️ Возможно другая версия: {len(flagged)}")
    if failed:
        lines.append(f"🔍 Не найдено: {len(failed)}")
        if yt_is_blocked():
            lines.append(
                "ℹ️ Источники сейчас отвечают плохо, поэтому часть треков могла не найтись. "
                "Это не связано с вашим плейлистом."
            )

    problem_lines = []
    if flagged:
        problem_lines.append("⚠️ Возможно не та версия (проверьте на слух):")
        problem_lines.extend(flagged)
    if failed:
        if problem_lines:
            problem_lines.append("")
        problem_lines.append("🔍 Не найдено:")
        problem_lines.extend(failed)

    send_file = len(flagged) + len(failed) > MAX_INLINE_LIST
    if problem_lines and not send_file:
        lines.append("")
        lines.extend(html.escape(x) for x in problem_lines)
    if send_file:
        lines.append("\n📎 Подробный список в файле ниже.")

    rows = []
    if relaxable and not allow_relaxed:
        session["retry"] = list(relaxable)
        rows.append([btn(f"🔎 Глубокий поиск для всех {len(relaxable)}", "retry")])
    if kind == "retry":
        rows.append([btn("⬅️ К плейлисту", "back:card")])
    elif picks:
        rows.append([btn("🎲 Ещё случайные", "rand")])
    elif stopped and last_done < end:
        rows.append([btn(f"▶️ Продолжить с №{last_done + 1}", f"run:{last_done + 1}-{end}")])
    elif end < total_all:
        next_start = end + 1
        next_end = min(end + PART_SIZE, total_all)
        rows.append([btn(f"➡️ Следующая часть {next_start}–{next_end}", f"run:{next_start}-{next_end}")])
    else:
        lines.append("\n🎉 Плейлист закончился!")
    rows.append([btn("🏠 Меню", "back:menu")])

    await tg_call(
        bot.send_message, chat_id, "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )

    if send_file:
        data = "\n".join(problem_lines).encode("utf-8")
        await tg_call(
            bot.send_document,
            chat_id, BufferedInputFile(data, filename="report.txt"), caption="Список проблемных треков",
        )


async def start_job(chat_id, user_id, start, end, picks=None, kind=None):
    task = active_jobs.get(user_id)
    if task and not task.done():
        await bot.send_message(chat_id, "⏳ Перенос уже идёт. Остановить его можно командой /stop.")
        return
    stop_events[user_id] = asyncio.Event()
    active_jobs[user_id] = asyncio.create_task(run_job(chat_id, user_id, start, end, picks, kind))


# ---------- поиск одного трека ----------
def raw_list_view(user_id, note=""):
    results = single_raw.get(user_id) or []
    rows = []
    for i, r in enumerate(results):
        label = f"{'⚠️ ' if r['bad'] else ''}{r['title']} · {fmt_dur(r['duration'])}"
        rows.append([btn(label[:58], f"rw:{i}")])
    rows.append([btn("🔍 Другой запрос", "single"), btn("🏠 Меню", "back:menu")])
    text = (
        f"{note}🌐 <b>Результаты с сайтов</b>\n"
        "Здесь нет сверки с каталогом, поэтому выбирайте по названию и длительности. "
        "⚠️ означает пометку вроде remix, cover или «ускоренный»."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def show_raw(msg, user_id, query, note=""):
    """Прямой поиск на сайтах и показ результатов в сообщении msg."""
    try:
        await msg.edit_text("🔎 Ищу...")
    except Exception:
        pass
    try:
        results = await asyncio.to_thread(raw_search, query)
    except Exception as e:
        logging.warning(f"Прямой поиск не удался: {e}")
        results = []
    single_raw[user_id] = results
    if not results:
        try:
            await msg.edit_text(
                f"{note}😕 На сайтах ничего подходящего не нашлось. Проверьте написание "
                "или попробуйте другой запрос.",
                reply_markup=kb([btn("🔍 Искать снова", "single")], [btn("🏠 Меню", "back:menu")]),
            )
        except Exception:
            pass
        return
    text, markup = raw_list_view(user_id, note)
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception:
        pass


async def do_single_search(message, query):
    user_id = message.from_user.id
    clear_waits(user_id)
    query = (query or "").strip()
    if len(query) < 2:
        await message.answer("Напишите исполнителя и название, например: <code>Исполнитель - Название</code>")
        want_single(user_id)
        return
    single_query[user_id] = query
    wait = await message.answer("🔎 Ищу...")
    try:
        results = await asyncio.to_thread(catalog_search, query)
    except Exception as e:
        logging.warning(f"Поиск в каталогах не удался: {e}")
        results = []
    if not results:
        await show_raw(wait, user_id, query, "В каталогах трек не найден, поэтому ищу напрямую.\n\n")
        return
    single_results[user_id] = results
    rows = [
        [btn(f"{r['artists']} — {r['title']} · {fmt_dur(r['duration'])}"[:58], f"st:{i}")]
        for i, r in enumerate(results)
    ]
    rows.append([btn("🌐 Нет нужного: искать на сайтах", "raw")])
    rows.append([btn("🔍 Другой запрос", "single"), btn("🏠 Меню", "back:menu")])
    await wait.edit_text(
        "🎯 <b>Выберите нужный трек</b>\n"
        "В скобках длительность: по ней бот проверяет, что найдена та же версия. "
        "Если трека нет в списке, нажмите «искать на сайтах».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def single_job(chat_id, user_id, index, relaxed):
    results = single_results.get(user_id) or []
    if index < 0 or index >= len(results):
        await bot.send_message(
            chat_id, "Список устарел. Начните поиск заново.",
            reply_markup=kb([btn("🔍 Найти трек", "single")]),
        )
        return
    if user_id in single_busy:
        await bot.send_message(chat_id, "⏳ Предыдущий поиск ещё идёт, подождите немного.")
        return
    single_busy.add(user_id)
    item = results[index]
    label = html.escape(f"{item['artists']} — {item['title']}")
    cover = None
    file_paths = []
    status = None
    try:
        if WORK_LOCK.locked():
            status = await bot.send_message(
                chat_id, f"⏳ Сейчас идёт другой перенос. Вы в очереди, начну сам.\n🎵 {label}"
            )
        else:
            status = await bot.send_message(chat_id, f"🔎 Ищу лучшую версию...\n🎵 {label}")
        async with WORK_LOCK:
            await safe_edit(
                chat_id, status.message_id,
                f"🔎 <b>Ищу лучшую версию</b>\n🎵 {label}\n\n<i>Это может занять до пары минут.</i>",
            )
            title, artists, cover, duration = await asyncio.to_thread(
                with_retry, catalog_track_info, item
            )
            ckey = f"{item.get('src', 'ym')}:{item['id']}"
            if await send_cached(chat_id, ckey):
                await safe_edit(
                    chat_id, status.message_id, "✅ <b>Готово!</b>",
                    kb([btn("🔍 Найти ещё", "single"), btn("🏠 Меню", "back:menu")]),
                )
                return
            files, hint = await asyncio.to_thread(
                download_track_public, artists, title, duration, relaxed
            )
            if not files and relaxed:
                files = await asyncio.to_thread(deep_search_track, artists, title, duration)
            file_paths = [fp for fp, _ in files]
            if files:
                for fp, note in files:
                    sent_msg = await send_audio_retry(
                        chat_id, fp, title, artists, cover,
                        f"⚠️ {html.escape(note)}" if note else None,
                    )
                    if len(files) == 1 and not note:
                        remember_file(ckey, sent_msg)
                text = "✅ <b>Готово!</b>"
                if any(n for _, n in files):
                    text += f"\n⚠️ Прислано вариантов: {len(files)}. Выберите подходящий на слух."
                await safe_edit(
                    chat_id, status.message_id, text,
                    kb([btn("🔍 Найти ещё", "single"), btn("🏠 Меню", "back:menu")]),
                )
            else:
                rows = []
                text = (
                    f"🔍 <b>Точного совпадения не нашла</b>\n🎵 {label}\n\n"
                    f"Причина: {html.escape(hint or 'нет подходящих вариантов')}."
                )
                if not relaxed:
                    text += "\nМожно показать похожие варианты: они будут подписаны ⚠️."
                    rows.append([btn("🌐 Показать похожие", f"str:{index}")])
                if yt_is_blocked():
                    text += "\n\nℹ️ Источники сейчас отвечают плохо, поэтому поиск мог быть неполным."
                rows.append([btn("🔍 Найти другой", "single"), btn("🏠 Меню", "back:menu")])
                await safe_edit(
                    chat_id, status.message_id, text, InlineKeyboardMarkup(inline_keyboard=rows)
                )
    except Exception as e:
        logging.exception("Ошибка поиска одного трека")
        if status:
            await safe_edit(
                chat_id, status.message_id, f"❌ Ошибка: {html.escape(str(e))[:200]}",
                kb([btn("🔍 Найти ещё", "single"), btn("🏠 Меню", "back:menu")]),
            )
    finally:
        for p_ in file_paths + [cover]:
            if p_ and os.path.exists(p_):
                os.remove(p_)
        single_busy.discard(user_id)
        trim_memory()


async def raw_job(chat_id, user_id, index):
    results = single_raw.get(user_id) or []
    if index < 0 or index >= len(results):
        await bot.send_message(
            chat_id, "Список устарел. Начните поиск заново.",
            reply_markup=kb([btn("🔍 Найти трек", "single")]),
        )
        return
    if user_id in single_busy:
        await bot.send_message(chat_id, "⏳ Предыдущий поиск ещё идёт, подождите немного.")
        return
    single_busy.add(user_id)
    item = results[index]
    label = html.escape(item["title"])
    cover = file_path = None
    status = None
    try:
        if WORK_LOCK.locked():
            status = await bot.send_message(
                chat_id, f"⏳ Сейчас идёт другой перенос. Вы в очереди, начну сам.\n🎵 {label}"
            )
        else:
            status = await bot.send_message(chat_id, f"⬇️ Скачиваю...\n🎵 {label}")
        async with WORK_LOCK:
            await safe_edit(chat_id, status.message_id, f"⬇️ <b>Скачиваю</b>\n🎵 {label}")
            file_path = await asyncio.to_thread(download_url, item["url"])
            if not file_path:
                await safe_edit(
                    chat_id, status.message_id,
                    f"😕 Не получилось скачать этот вариант (возможно, он защищён или недоступен).\n🎵 {label}",
                    kb([btn("⬅️ К списку", "rawlist")], [btn("🏠 Меню", "back:menu")]),
                )
                return
            title, artist = split_artist_title(item["title"], item["uploader"])
            # официальная обложка из Deezer, если трек там нашёлся и совпал; иначе обложка источника
            cover_url = await asyncio.to_thread(official_cover_url, item["title"], item["duration"])
            official = bool(cover_url)
            cover_url = cover_url or item.get("thumb")
            cover = await asyncio.to_thread(prepare_cover, cover_url, f"raw{user_id}")
            await send_audio_retry(chat_id, file_path, title, artist, cover, None)
            note = "обложка из каталога" if official else "обложка из найденного файла"
            await safe_edit(
                chat_id, status.message_id, f"✅ <b>Готово!</b>\n<i>{note[0].upper() + note[1:]}.</i>",
                kb([btn("🔍 Найти ещё", "single"), btn("🏠 Меню", "back:menu")]),
            )
    except Exception as e:
        logging.exception("Ошибка прямого скачивания")
        if status:
            await safe_edit(
                chat_id, status.message_id, f"❌ Ошибка: {html.escape(str(e))[:200]}",
                kb([btn("⬅️ К списку", "rawlist"), btn("🏠 Меню", "back:menu")]),
            )
    finally:
        for p_ in (file_path, cover):
            if p_ and os.path.exists(p_):
                os.remove(p_)
        single_busy.discard(user_id)
        trim_memory()


# ---------- поиск и перенос альбома ----------
ALBUM_PROMPT = (
    "💿 <b>Поиск альбома</b>\n\n"
    "Отправьте исполнителя или исполнителя и название альбома, например:\n"
    "<code>Исполнитель</code>\n"
    "<code>Исполнитель - Название альбома</code>\n\n"
    "Список альбомов и треков, а также обложку я беру из каталогов (в высоком качестве). "
    "Затем каждый трек ищу так же, как при поиске одного трека, с проверкой длительности по каталогу."
)
ALBUM_MAX_TRACKS = 80      # больше треков в одном альбоме не берём
ALBUM_LIST_LIMIT = 12      # сколько альбомов показываем в списке
album_wait = set()         # кто сейчас должен прислать запрос для поиска альбома
album_results = {}         # user_id -> список найденных альбомов
album_sel = {}             # user_id -> выбранный альбом вместе с треками
album_busy = set()


def want_single(user_id):
    album_wait.discard(user_id)
    single_wait.add(user_id)


def clear_waits(user_id):
    single_wait.discard(user_id)
    album_wait.discard(user_id)


def _get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _year(date_text):
    m = re.match(r"(\d{4})", date_text or "")
    return m.group(1) if m else ""


def _album_item(src, aid, title, artist, artist_id, date, cover, count=None, kind=""):
    return {
        "src": src, "id": str(aid), "title": title or "", "artist": artist or "",
        "artist_id": str(artist_id) if artist_id else "", "year": _year(date),
        "date": date or "", "cover": cover, "count": count, "kind": kind,
    }


def deezer_album_search(text, limit=10):
    data = _get_json(f"https://api.deezer.com/search/album?limit={limit}&q={urllib.parse.quote(text)}")
    out = []
    for a in data.get("data") or []:
        out.append(_album_item(
            "dz", a.get("id"), a.get("title"), (a.get("artist") or {}).get("name"),
            (a.get("artist") or {}).get("id"), a.get("release_date"),
            a.get("cover_xl") or a.get("cover_big") or a.get("cover"),
            a.get("nb_tracks"), a.get("record_type") or "",
        ))
    return out


def itunes_album_search(text, limit=10):
    data = _get_json(
        "https://itunes.apple.com/search?media=music&entity=album&limit=%d&term=%s"
        % (limit, urllib.parse.quote(text))
    )
    out = []
    for a in data.get("results") or []:
        if a.get("wrapperType") != "collection":
            continue
        cover = (a.get("artworkUrl100") or "").replace("100x100bb", "1000x1000bb")
        out.append(_album_item(
            "it", a.get("collectionId"), a.get("collectionName"), a.get("artistName"),
            a.get("artistId"), a.get("releaseDate"), cover, a.get("trackCount"), "",
        ))
    return out


def album_search(text):
    """Альбомы из Deezer и iTunes без повторов. Любой каталог может отказать, это не страшно."""
    merged, seen = [], set()
    for name, fn in (("Deezer", deezer_album_search), ("iTunes", itunes_album_search)):
        try:
            items = fn(text)
        except Exception as e:
            logging.warning(f"Поиск альбомов, {name}: {e}")
            continue
        for it in items:
            key = squash(it["artist"] + it["title"])
            if not it["title"] or key in seen:
                continue
            seen.add(key)
            merged.append(it)
    return merged[:ALBUM_LIST_LIMIT]


def artist_albums(item):
    """Все альбомы исполнителя выбранного альбома, от новых к старым, без повторов."""
    out = []
    if item["src"] == "dz" and item["artist_id"]:
        data = _get_json(f"https://api.deezer.com/artist/{item['artist_id']}/albums?limit=100")
        for a in data.get("data") or []:
            if (a.get("record_type") or "") not in ("album", "ep"):
                continue
            out.append(_album_item(
                "dz", a.get("id"), a.get("title"), item["artist"], item["artist_id"],
                a.get("release_date"), a.get("cover_xl") or a.get("cover_big") or a.get("cover"),
                None, a.get("record_type") or "",
            ))
    elif item["src"] == "it" and item["artist_id"]:
        data = _get_json(
            f"https://itunes.apple.com/lookup?id={item['artist_id']}&entity=album&limit=100"
        )
        for a in data.get("results") or []:
            if a.get("wrapperType") != "collection":
                continue
            cover = (a.get("artworkUrl100") or "").replace("100x100bb", "1000x1000bb")
            out.append(_album_item(
                "it", a.get("collectionId"), a.get("collectionName"), a.get("artistName"),
                item["artist_id"], a.get("releaseDate"), cover, a.get("trackCount"), "",
            ))
    out.sort(key=lambda a: a["date"], reverse=True)
    seen, res = set(), []
    for a in out:
        key = squash(a["title"])
        if key in seen:
            continue
        seen.add(key)
        res.append(a)
    return res[:ALBUM_LIST_LIMIT * 2]


def album_load(item):
    """Дополняет альбом списком треков: [{'id','title','artists','duration'}]. Порядок как на альбоме."""
    tracks = []
    if item["src"] == "dz":
        info = _get_json(f"https://api.deezer.com/album/{item['id']}")
        data = _get_json(f"https://api.deezer.com/album/{item['id']}/tracks?limit=200")
        rows = sorted(
            data.get("data") or [],
            key=lambda t: (t.get("disk_number") or 1, t.get("track_position") or 0),
        )
        for t in rows:
            tracks.append({
                "id": str(t.get("id")), "title": t.get("title") or "",
                "artists": (t.get("artist") or {}).get("name") or item["artist"],
                "duration": t.get("duration") or None,
            })
        cover = info.get("cover_xl") or info.get("cover_big") or item.get("cover")
        date = info.get("release_date") or item["date"]
    else:
        data = _get_json(f"https://itunes.apple.com/lookup?id={item['id']}&entity=song&limit=200")
        rows = [r for r in (data.get("results") or []) if r.get("wrapperType") == "track"]
        rows.sort(key=lambda t: (t.get("discNumber") or 1, t.get("trackNumber") or 0))
        for t in rows:
            ms = t.get("trackTimeMillis")
            tracks.append({
                "id": str(t.get("trackId")), "title": t.get("trackName") or "",
                "artists": t.get("artistName") or item["artist"],
                "duration": (ms / 1000) if ms else None,
            })
        cover = item.get("cover")
        date = item["date"]
    full = dict(item)
    full["cover"] = cover
    full["year"] = _year(date) or item["year"]
    full["tracks"] = tracks
    return full


def album_label(a):
    year = f" ({a['year']})" if a["year"] else ""
    kind = " · EP" if a.get("kind") == "ep" else ""
    count = f" · {a['count']} тр." if a.get("count") else ""
    return f"{a['artist']} — {a['title']}{year}{kind}{count}"


def album_list_view(items, note=""):
    rows = [[btn(album_label(a)[:60], f"alsel:{i}")] for i, a in enumerate(items)]
    rows.append([btn("🔍 Другой запрос", "album"), btn("🏠 Меню", "back:menu")])
    text = (
        f"{note}💿 <b>Выберите альбом</b>\n"
        "Если нужного нет, попробуйте написать название иначе или добавьте исполнителя."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def do_album_search(message, query):
    user_id = message.from_user.id
    album_wait.discard(user_id)
    query = (query or "").strip()
    if len(query) < 2:
        await message.answer("Напишите исполнителя или «Исполнитель - Альбом».")
        album_wait.add(user_id)
        return
    wait = await message.answer("🔎 Ищу альбомы...")
    try:
        items = await asyncio.to_thread(album_search, query)
    except Exception as e:
        logging.warning(f"Поиск альбомов не удался: {e}")
        items = []
    if not items:
        await wait.edit_text(
            "😕 Альбомов не нашлось. Проверьте написание или попробуйте латиницей / по-русски.",
            reply_markup=kb([btn("🔍 Искать снова", "album")], [btn("🏠 Меню", "back:menu")]),
        )
        return
    album_results[user_id] = items
    text, markup = album_list_view(items)
    await wait.edit_text(text, reply_markup=markup)


def album_card(sel):
    tracks = sel["tracks"]
    total = sum(t["duration"] or 0 for t in tracks)
    year = f" ({sel['year']})" if sel["year"] else ""
    lines = [
        f"💿 <b>{html.escape(sel['title'])}</b>{year}",
        f"👤 {html.escape(sel['artist'])}",
        f"🎵 Треков: {len(tracks)} · {fmt_dur(total)}",
        "",
    ]
    for i, t in enumerate(tracks[:40], 1):
        lines.append(f"{i}. {html.escape(t['title'])} · {fmt_dur(t['duration'])}")
    if len(tracks) > 40:
        lines.append(f"… и ещё {len(tracks) - 40}")
    if len(tracks) > ALBUM_MAX_TRACKS:
        lines.append(f"\n⚠️ Будут перенесены только первые {ALBUM_MAX_TRACKS} треков.")
    lines.append("\n<i>Поиск каждого трека занимает около минуты. Telegram можно закрыть.</i>")
    return "\n".join(lines)


def album_card_kb(sel):
    rows = [[btn(f"⬇️ Скачать весь альбом ({min(len(sel['tracks']), ALBUM_MAX_TRACKS)})", "alrun")]]
    if sel.get("artist_id"):
        rows.append([btn("👤 Все альбомы исполнителя", "alart")])
    rows.append([btn("⬅️ К списку", "allist"), btn("🏠 Меню", "back:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Bandcamp: дополнительный источник для альбомов ----------
# Bandcamp часто хранит официальные версии треков независимых артистов. Подключён осторожно:
# любые сбои только отключают источник (на 15 минут после трёх ошибок подряд), а основной поиск
# по SoundCloud и YouTube работает как раньше. Используется в альбомах: сначала ищется весь альбом
# на Bandcamp, потом для не найденных треков пробуется поиск отдельного трека.
BC_FAILS = 0
BC_FAIL_UNTIL = 0.0
BC_DIFF = 12          # допустимая разница длительности с каталогом, секунд


def bc_available():
    return time.time() >= BC_FAIL_UNTIL


def bc_note(ok):
    global BC_FAILS, BC_FAIL_UNTIL
    if ok:
        BC_FAILS = 0
        return
    BC_FAILS += 1
    if BC_FAILS >= 3:
        BC_FAILS = 0
        BC_FAIL_UNTIL = time.time() + 900
        logging.warning("Bandcamp не отвечает, пропускаю его 15 минут")


BC_LAST_METHOD = ""
BC_DEBUG = []        # что ответил Bandcamp на последний поиск (для /diag)
BC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _bc_parse_api(data):
    results = ((data or {}).get("auto") or {}).get("results") or (data or {}).get("results") or []
    out = []
    for r in results:
        link = r.get("item_url_path") or r.get("item_url_root")
        if not link:
            continue
        out.append({
            "type": r.get("type"), "name": r.get("name") or "",
            "band": r.get("band_name") or "", "url": link,
        })
    return out


def _bc_parse_html(page):
    """Запасной разбор обычной страницы поиска Bandcamp."""
    out = []
    for block in re.findall(r'<li class="searchresult.*?</li>', page, re.S):
        kind = re.search(r'class="itemtype">\s*([A-Za-z]+)', block)
        href = re.search(r'<div class="itemurl">\s*<a href="([^"]+)"', block) or \
            re.search(r'<div class="heading">\s*<a href="([^"]+)"', block)
        name = re.search(r'<div class="heading">\s*<a[^>]*>\s*(.*?)\s*</a>', block, re.S)
        sub = re.search(r'<div class="subhead">(.*?)</div>', block, re.S)
        if not (kind and href and name):
            continue
        typ = {"ALBUM": "a", "TRACK": "t", "ARTIST": "b"}.get(kind.group(1).upper())
        if typ is None:
            continue
        subtext = html.unescape(re.sub(r"<[^>]+>", " ", sub.group(1) if sub else ""))
        subtext = re.sub(r"\s+", " ", subtext).strip()
        band = subtext.rsplit(" by ", 1)[-1] if " by " in subtext else subtext.replace("by ", "", 1)
        if typ == "b":
            band = html.unescape(re.sub(r"<[^>]+>", "", name.group(1))).strip()
        out.append({
            "type": typ, "name": html.unescape(re.sub(r"<[^>]+>", "", name.group(1))).strip(),
            "band": band.strip(), "url": html.unescape(href.group(1)).split("?")[0],
        })
    return out


def _bc_fetch(url, data=None, headers=None, proxy=None, timeout=10, limit=2_000_000, ydl=None):
    """Загрузка страницы Bandcamp: напрямую или через прокси (WARP). Возвращает байты."""
    headers = headers or {}
    if proxy:
        from yt_dlp.networking import Request as YRequest
        owned = ydl is None
        if owned:
            ydl = yt_dlp.YoutubeDL({"quiet": True, "proxy": proxy, "socket_timeout": timeout,
                                    "logger": YtLogger(False)})
        try:
            resp = ydl.urlopen(YRequest(url, data=data, headers=headers))
            return resp.read(limit)
        finally:
            if owned:
                ydl.close()
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(limit)


def bc_api_search(text):
    """
    Поиск на Bandcamp: список {'type': a/t/b, 'name', 'band', 'url'}. Три способа и два маршрута (напрямую
    и через WARP, если он есть) запускаются одновременно, берётся первый, давший результат
    (не дольше 12 секунд). Пустой список, если сайт ответил, но ничего не нашёл. Исключение, если не ответил ни
    один способ. Прямые запросы с адреса Render Bandcamp иногда закрывает проверкой «Client Challenge».
    """
    global BC_LAST_METHOD
    BC_DEBUG.clear()
    routes = [("прямо", None)]
    if WARP_PROXY and not USER_PROXY:
        routes.append(("WARP", WARP_PROXY))
    shared = {}
    if len(routes) > 1:
        shared["warp"] = yt_dlp.YoutubeDL({"quiet": True, "proxy": WARP_PROXY, "socket_timeout": 10,
                                           "logger": YtLogger(False)})

    def fetch(url, route, data=None, headers=None):
        raw = _bc_fetch(url, data=data, headers=headers, proxy=route[1], timeout=10,
                        ydl=shared.get("warp") if route[1] else None)
        body = raw.decode("utf-8", "replace")
        if "Client Challenge" in body[:3000] or "Just a moment" in body[:3000]:
            raise RuntimeError("Bandcamp показал проверку «Client Challenge»")
        return body

    def m_elastic(route):
        payload = json.dumps({"search_text": text, "search_filter": "", "full_page": False, "fan_id": None}).encode()
        body = fetch("https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic", route, payload,
                     {"User-Agent": BC_UA, "Content-Type": "application/json", "Accept": "application/json",
                      "Origin": "https://bandcamp.com", "Referer": "https://bandcamp.com/"})
        return _bc_parse_api(json.loads(body))

    def m_fuzzy(route):
        body = fetch("https://bandcamp.com/api/fuzzysearch/1/autocomplete?q=" + urllib.parse.quote(text), route,
                     None, {"User-Agent": BC_UA, "Accept": "application/json", "Referer": "https://bandcamp.com/"})
        return _bc_parse_api(json.loads(body))

    def m_html(route):
        body = fetch("https://bandcamp.com/search?q=" + urllib.parse.quote(text), route, None,
                     {"User-Agent": BC_UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"})
        return _bc_parse_html(body)

    ex = ThreadPoolExecutor(max_workers=6)
    futs = {}
    for route in routes:
        for name, fn in (("elastic", m_elastic), ("fuzzysearch", m_fuzzy), ("html", m_html)):
            futs[ex.submit(fn, route)] = f"{name}/{route[0]}"
    answered = False
    try:
        for fut in as_completed(futs, timeout=12):
            name = futs[fut]
            try:
                out = fut.result()
            except Exception as e:
                BC_DEBUG.append(f"{name}: {str(e)[:90]}")
                continue
            answered = True
            if out:
                BC_LAST_METHOD = name
                return out
            BC_DEBUG.append(f"{name}: ответ без результатов")
    except FuturesTimeout:
        BC_DEBUG.append("таймаут 12 с")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
        for y in shared.values():
            try:
                y.close()
            except Exception:
                pass
    if answered:
        BC_LAST_METHOD = "без результатов"
        return []
    raise RuntimeError("; ".join(BC_DEBUG) or "Bandcamp не ответил")


def bc_proxy(opts):
    """Для yt-dlp: Bandcamp ходит через WARP, если он есть (прямые запросы с Render он часто закрывает)."""
    if WARP_PROXY and not USER_PROXY:
        opts["proxy"] = WARP_PROXY
    return opts


def _bc_search_ex(text):
    """(ответил ли Bandcamp, результаты)."""
    if not bc_available():
        return False, []
    try:
        res = bc_api_search(text)
        bc_note(True)
        return True, res
    except Exception as e:
        bc_note(False)
        logging.info(f"Bandcamp, поиск «{text[:50]}»: {e}")
        return False, []


def _bc_search(text):
    return _bc_search_ex(text)[1]


def _core(text):
    core = re.sub(r"[\(\[].*?[\)\]]", " ", text or "").strip()
    return core or (text or "")


def _same_words(a, b, need=0.8):
    aw, bw = norm_words(_core(a)), norm_words(_core(b))
    if not aw or not bw:
        return False
    return fuzzy_overlap(aw, bw) >= need and fuzzy_overlap(bw, aw) >= need


def _band_ok(band, artists):
    """Название группы на Bandcamp должно входить в исполнителей трека."""
    bw = norm_words(band)
    return bool(bw) and fuzzy_overlap(bw, norm_words(artists)) >= 0.8


def probe_duration(path):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=20,
        )
        return float(r.stdout.strip())
    except Exception:
        return None


def bc_slug_candidates(artist):
    base = re.sub(r"[^a-z0-9]+", "", (artist or "").lower())
    hyph = re.sub(r"[^a-z0-9]+", "-", (artist or "").lower()).strip("-")
    out = []
    for c in (base, hyph):
        if c and c not in out:
            out.append(c)
    return out


def bandcamp_album_url_guess(artist, album_title):
    """Если поиск Bandcamp не работает: угадываем страницу артиста (имя.bandcamp.com) и ищем альбом в ней."""
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist",
            "socket_timeout": 10, "logger": YtLogger(False)}
    bc_proxy(opts)
    for slug in bc_slug_candidates(artist):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://{slug}.bandcamp.com/music", download=False)
        except Exception as e:
            logging.info(f"Bandcamp, страница {slug}.bandcamp.com: {str(e)[:100]}")
            continue
        for e in (info or {}).get("entries") or []:
            if e and e.get("url") and _same_words(e.get("title") or "", album_title):
                return e["url"]
    return None


def bc_download(url, orig_duration):
    """Скачивает страницу трека Bandcamp и проверяет длительность по каталогу. Путь или None."""
    path = download_url(url)
    if not path:
        return None
    dur = probe_duration(path)
    if orig_duration and dur and abs(dur - orig_duration) > BC_DIFF:
        logging.info(f"Bandcamp: длительность {dur:.0f} с вместо {orig_duration:.0f} с, пропускаю")
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    return path


def bandcamp_prepare(sel):
    """
    Подготовка Bandcamp для альбома. Возвращает {'map': {индекс трека: ссылка}, 'present': есть ли
    исполнитель на Bandcamp}. Если исполнителя там нет, дальше Bandcamp для этого альбома не трогаем,
    чтобы не терять время.
    """
    out = {"map": {}, "present": False}
    if not bc_available():
        return out
    artist, title = sel["artist"], sel["title"]
    ok, res = _bc_search_ex(f"{artist} {title}")
    if ok:
        out["present"] = any(_band_ok(r["band"], artist) for r in res)
    album_url = next(
        (r["url"] for r in res
         if r["type"] == "a" and _band_ok(r["band"], artist) and _same_words(r["name"], title)), None
    )
    if not album_url and (not ok or out["present"]):
        album_url = bandcamp_album_url_guess(artist, title)
        if album_url:
            out["present"] = True
            logging.info(f"Bandcamp: альбом найден по адресу артиста: {album_url}")
    logging.info(f"Bandcamp: поиск ответил={ok}, исполнитель найден={out['present']}, альбом={album_url or 'нет'}")
    if not album_url:
        return out
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist",
        "socket_timeout": 12, "logger": YtLogger(False),
    }
    bc_proxy(opts)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(album_url, download=False)
    except Exception as e:
        bc_note(False)
        logging.info(f"Bandcamp, альбом не открылся: {str(e)[:150]}")
        return out
    entries = [e for e in ((info or {}).get("entries") or []) if e and (e.get("url") or e.get("webpage_url"))]
    for idx, t in enumerate(sel["tracks"]):
        for e in entries:
            if _same_words(e.get("title") or "", t["title"]):
                out["map"][idx] = e.get("url") or e.get("webpage_url")
                break
    logging.info(f"Bandcamp: сопоставлено треков: {len(out['map'])} из {len(sel['tracks'])}")
    return out


def bandcamp_track_fallback(artists, title, orig_duration):
    """Запасной поиск отдельного трека на Bandcamp. Путь к mp3 или None."""
    first = artists.split(",")[0].strip()
    for r in _bc_search(f"{first} {_core(title)}"):
        if r["type"] == "t" and _band_ok(r["band"], artists) and _same_words(r["name"], title):
            path = bc_download(r["url"], orig_duration)
            if path:
                logging.info(f"Bandcamp: найден отдельный трек «{r['name']}»")
                return path
    return None


def merge_hint(h1, h2):
    """Из подсказок двух этапов выбирает более полезную."""
    for h in (h2, h1):
        if h and "скачать не удалось" in h:
            return h
    if h2 and "ничего не вернули" not in h2:
        return h2
    return h1 or h2


# ---------- запасные источники (последняя попытка для треков, которых нет на SoundCloud и YouTube) ----------
LAST_RESORT = True


def _title_variants(title):
    core = re.sub(r"[\(\[].*?[\)\]]", " ", title or "").strip() or (title or "")
    out = []
    for t in (core, plain_text(core)):
        if t and t not in out:
            out.append(t)
    return out


def mixcloud_find(artists, title, duration):
    """Mixcloud: открытый API поиска. Берём только близкое по длительности и по названию с исполнителем."""
    first = artists.split(",")[0].strip()
    a_words, f_words = norm_words(artists), norm_words(first)
    for t in _title_variants(title):
        t_words = norm_words(t)
        q = urllib.parse.quote(f"{first} {t}")
        try:
            data = _get_json(f"https://api.mixcloud.com/search/?q={q}&type=cloudcast&limit=8")
        except Exception as e:
            logging.info(f"Резервный источник 1: поиск не ответил ({str(e)[:80]})")
            return None
        cands = []
        for r in (data.get("data") or []):
            dur = r.get("audio_length")
            if not dur or dur > 600 or not duration or abs(dur - duration) > MAX_DURATION_DIFF:
                continue
            entry = {"title": r.get("name") or "", "uploader": (r.get("user") or {}).get("name") or ""}
            score, tp, bad, ok = score_entry(entry, a_words, f_words, t_words, norm_words(title), artists, first)
            if tp >= 0.6 and ok and not bad:
                cands.append((score, r.get("url")))
        cands.sort(reverse=True)
        for _score, url in cands[:2]:
            if url:
                logging.info(f"Резервный источник 1: пробую {url}")
                path = download_url(url)
                if path:
                    return path
    return None


def catalog_find(artists, title, duration):
    """Последний запасной вариант: версия из каталога (может отличаться, например быть цензурной)."""
    first = artists.split(",")[0].strip()
    f_words = norm_words(first)
    for t in _title_variants(title):
        t_words = norm_words(t)
        try:
            res = get_yclient().search(f"{first} {t}", type_="track")
            items = list(getattr(getattr(res, "tracks", None), "results", None) or [])[:5]
        except Exception as e:
            logging.info(f"Резервный источник 2: поиск не ответил ({str(e)[:80]})")
            return None
        for tr in items:
            names = " ".join(a.name for a in (tr.artists or []))
            if fuzzy_overlap(f_words, norm_words(names)) < 0.5:
                continue
            if fuzzy_overlap(t_words, norm_words(tr.title or "")) < 0.6:
                continue
            dur = (tr.duration_ms / 1000) if tr.duration_ms else None
            if dur and duration and abs(dur - duration) > 10:
                continue
            out = os.path.join(DOWNLOAD_DIR, f"rs_{tr.id}.mp3")
            try:
                tr.download(out, codec="mp3", bitrate_in_kbps=192)
            except Exception as e:
                logging.info(f"Резервный источник 2: скачать не удалось ({str(e)[:100]})")
                continue
            real = probe_duration(out) if os.path.exists(out) else None
            if not real or (duration and abs(real - duration) > 12):
                logging.info(f"Резервный источник 2: файл не подходит (длительность {real})")
                try:
                    os.remove(out)
                except Exception:
                    pass
                continue
            logging.info(f"Резервный источник 2: скачан '{tr.title}'")
            return out
    return None


def last_resort_find(artists, title, duration):
    """Возвращает ([(путь, пометка)], подсказка). Пометка нужна, потому что версия может отличаться."""
    if not LAST_RESORT:
        return [], None
    for fn, note in (
        (mixcloud_find, "найдено в запасном источнике, версия может отличаться"),
        (catalog_find, "найдено в запасном источнике, версия может отличаться (например, цензурная)"),
    ):
        try:
            path = fn(artists, title, duration)
        except Exception as e:
            logging.warning(f"Запасной источник {fn.__name__}: {str(e)[:150]}")
            path = None
        if path:
            return [(path, note)], None
    return [], None


def album_fast_find(artists, title, duration, bc_url, bc_present):
    """Этап 1 (быстрый, без YouTube): Bandcamp, затем SoundCloud. Возвращает (файлы, подсказка)."""
    if bc_url:
        path = bc_download(bc_url, None)  # альбом совпал по исполнителю и названию, длительность не сверяем
        if path:
            return [(path, None)], None
    files, hint = download_track_public(artists, title, duration, False, sources="sc", max_try=5)
    if files:
        return files, None
    if bc_present and bc_available():
        path = bandcamp_track_fallback(artists, title, duration)
        if path:
            return [(path, None)], None
    return [], hint


def album_yt_find(artists, title, duration, deep):
    """Этап 2: YouTube (в глубоком режиме все источники, мягкие проверки и поиск по сайтам), затем запасные источники."""
    if deep:
        files, hint = download_track_public(artists, title, duration, True, sources="all")
        if not files:
            files = deep_search_track(artists, title, duration)
            hint = None if files else "глубокий поиск тоже ничего не нашёл"
        if not files:
            files, _ = last_resort_find(artists, title, duration)
            if files:
                hint = None
        return files, hint
    files, hint = download_track_public(artists, title, duration, False, sources="yt", max_try=3)
    if not files:
        files2, _ = last_resort_find(artists, title, duration)
        if files2:
            return files2, None
    return files, hint


class _Msg:
    def __init__(self, message_id):
        self.message_id = message_id


async def album_job(chat_id, user_id, indices, deep=False, resumed=False, retried=None, pending=None,
                    status_id=None, carry=None):
    """
    Перенос альбома в два этапа, чтобы было быстро и не перегружало память:
    1) для всех треков быстрые источники: Bandcamp и SoundCloud (без YouTube и тяжёлого движка);
    2) YouTube только для треков, которых там не оказалось.
    deep=True (кнопка глубокого поиска): все выбранные треки идут сразу на этап 2 со всеми источниками.
    """
    sel = album_sel.get(user_id)
    if not sel:
        await bot.send_message(chat_id, "Список устарел. Начните поиск альбома заново.",
                               reply_markup=kb([btn("💿 Найти альбом", "album")]))
        return
    stop_event = stop_events[user_id]
    tracks = sel["tracks"]
    indices = list(indices)
    pending = list(pending or [])
    if deep:
        pending = pending + [i for i in indices if i not in pending]
        indices = []
    carry = carry or {}
    count = int(carry.get("count") or (len(indices) + len(pending)))
    title_escaped = html.escape(f"{sel['artist']} — {sel['title']}")
    item_min = {k: sel.get(k) for k in ("src", "id", "title", "artist", "artist_id", "year", "date", "cover", "count", "kind")}
    job = {"type": "album", "chat_id": chat_id, "item": item_min, "indices": list(indices),
           "pending": list(pending), "deep": deep, "retried": retried}
    job_state[user_id] = job
    await persist_state(force=True)

    if status_id:
        status = _Msg(status_id)          # после своего перезапуска продолжаем то же сообщение с прогрессом
    elif WORK_LOCK.locked():
        queue_ids.append(user_id)
        status = await bot.send_message(
            chat_id,
            f"⏳ Сейчас идёт перенос для другого пользователя.\nВы в очереди, перед вами: "
            f"<b>{len(queue_ids)}</b>.\nНачну сам, как только освобожусь. Telegram можно закрыть.",
            reply_markup=STOP_KB,
        )
    else:
        status = await bot.send_message(chat_id, "🚀 Запускаю перенос альбома...", reply_markup=STOP_KB)
    job["status_id"] = status.message_id

    state = {"ok": int(carry.get("ok") or 0)}
    failed = [(int(i), h) for i, h in (carry.get("failed") or [])]
    flagged = list(carry.get("flagged") or [])
    hints1 = {int(k): v for k, v in (carry.get("hints1") or {}).items()}

    def sync_job():
        job["ok"] = state["ok"]
        job["failed"] = [[i, h] for i, h in failed]
        job["flagged"] = list(flagged)
        job["hints1"] = {str(k): v for k, v in hints1.items()}
        job["count"] = count

    stopped = False
    album_cover = None

    async def run_one(idx, find_fn):
        """Один трек: кэш, поиск в фоне (кнопка «Стоп» срабатывает сразу), отправка.
        Возвращает ('ok'|'fail'|'error'|'stop', подсказка)."""
        t = tracks[idx]
        title, artists, duration = t["title"], t["artists"], t["duration"]
        file_paths = []
        try:
            done = state["ok"] + len(failed)
            await safe_edit(
                chat_id, status.message_id,
                f"⏳ <b>{'Глубокий поиск' if deep else 'Перенос альбома'}</b>\n💿 {title_escaped}\n\n"
                f"{progress_bar(done, count)} {int(100 * done / max(count, 1))}%\n"
                f"Трек <b>{idx + 1}</b> ({min(done + 1, count)} из {count})\n\n"
                f"🎵 {html.escape(artists)} — {html.escape(title)}\n\n"
                f"✅ Загружено: {state['ok']}   🔍 Не найдено: {len(failed)}",
                reply_markup=STOP_KB,
            )
            ckey = f"{sel['src']}:{t['id']}"
            if await send_cached(chat_id, ckey):
                state["ok"] += 1
                return "ok", None
            t_work = time.time()
            work = asyncio.ensure_future(asyncio.to_thread(find_fn, artists, title, duration, idx))
            stop_wait = asyncio.ensure_future(stop_event.wait())
            await asyncio.wait({work, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                def _discard(task):
                    try:
                        for fp_, _n in task.result()[0]:
                            if fp_ and os.path.exists(fp_):
                                os.remove(fp_)
                    except BaseException:
                        pass
                work.add_done_callback(_discard)
                return "stop", None
            stop_wait.cancel()
            files, hint = work.result()
            t_found = time.time()
            file_paths = [fp for fp, _ in files]
            if not files:
                logging.info(f"Время трека №{idx + 1}: поиск и скачивание {t_found - t_work:.0f} с, не найден")
                return "fail", hint
            for fp, note in files:
                sent_msg = await send_audio_retry(
                    chat_id, fp, title, artists, album_cover,
                    f"⚠️ {html.escape(note)}" if note else None,
                )
                if len(files) == 1 and not note:
                    remember_file(ckey, sent_msg)
            logging.info(
                f"Время трека №{idx + 1}: поиск и скачивание {t_found - t_work:.0f} с, "
                f"отправка {time.time() - t_found:.0f} с"
            )
            state["ok"] += 1
            if any(n for _, n in files):
                flagged.append(f"№{idx + 1}: {title} (прислано вариантов: {len(files)})")
            return "ok", None
        except Exception as e:
            logging.exception("Ошибка на треке альбома")
            return "error", f"ошибка: {e}"
        finally:
            for p in file_paths:
                if p and os.path.exists(p):
                    os.remove(p)
            trim_memory()
            logging.info(f"Память после трека альбома №{idx + 1}: {mem_report()}")

    async def pause_after_ok(n):
        pause = 2 + (6 if (n + 1) % 6 == 0 else 0)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=pause)
        except asyncio.TimeoutError:
            pass

    try:
        async with WORK_LOCK:
            if user_id in queue_ids:
                queue_ids.remove(user_id)

            # обложка альбома: одна на все треки (миниатюра) и красивое фото в начале
            album_cover = await asyncio.to_thread(
                prepare_cover, sel.get("cover"), re.sub(r"\W", "", f"al{sel['src']}{sel['id']}")[-40:]
            )
            if not deep and not resumed and sel.get("cover"):
                try:
                    await tg_call(
                        bot.send_photo, chat_id, photo=sel["cover"],
                        caption=f"💿 <b>{title_escaped}</b>"
                                + (f" ({sel['year']})" if sel["year"] else "")
                                + f"\n🎵 Треков: {len(tracks)}",
                    )
                except Exception as e:
                    logging.info(f"Обложка альбома не отправилась: {e}")

            # ---------- этап 1: Bandcamp и SoundCloud ----------
            bc = {"map": {}, "present": False}
            if indices and bc_available():
                try:
                    bc = await asyncio.wait_for(asyncio.to_thread(bandcamp_prepare, sel), timeout=45)
                except Exception as e:
                    logging.info(f"Bandcamp: подготовка не удалась: {e}")

            def find1(artists, title, duration, idx):
                return album_fast_find(artists, title, duration, bc["map"].get(idx), bc["present"])

            for offset, idx in enumerate(indices):
                if stop_event.is_set():
                    stopped = True
                    break
                result, hint = await run_one(idx, find1)
                if result == "stop":
                    stopped = True
                    break
                if result == "fail":
                    pending.append(idx)
                    hints1[idx] = hint
                elif result == "error":
                    failed.append((idx, hint))
                job["indices"] = indices[offset + 1:]
                job["pending"] = list(pending)
                sync_job()
                await persist_state()
                if result == "ok":
                    await pause_after_ok(offset)
                if (offset + 1 < len(indices) or pending) and not stop_event.is_set():
                    await maybe_restart_for_memory()

            # ---------- этап 2: YouTube для оставшихся ----------
            if not stopped and pending:
                if not deep and yt_is_blocked():
                    for idx in pending:
                        failed.append((idx, (hints1.get(idx) or "не найден") + " (источник временно недоступен)"))
                    pending = []
                    job["pending"] = []
                else:
                    queue2 = list(pending)

                    def find2(artists, title, duration, idx):
                        return album_yt_find(artists, title, duration, deep)

                    for pos, idx in enumerate(queue2):
                        if stop_event.is_set():
                            stopped = True
                            break
                        result, hint = await run_one(idx, find2)
                        if result == "stop":
                            stopped = True
                            break
                        if result == "fail":
                            if HEAVY_SKIPPED and retried != idx and not stop_event.is_set():
                                # не хватило памяти для скачивания: перезапускаемся и пробуем этот трек ещё раз
                                job["pending"] = queue2[pos:]
                                job["retried"] = idx
                                sync_job()
                                await maybe_restart_for_memory()
                            failed.append((idx, merge_hint(hints1.get(idx), hint)))
                        elif result == "error":
                            failed.append((idx, hint))
                        pending = [i for i in queue2[pos + 1:]]
                        job["pending"] = list(pending)
                        sync_job()
                        await persist_state()
                        if result == "ok":
                            await pause_after_ok(pos)
                        if pos + 1 < len(queue2) and not stop_event.is_set():
                            await maybe_restart_for_memory()
    except Exception:
        logging.exception("Сбой задачи переноса альбома")
    finally:
        if user_id in queue_ids:
            queue_ids.remove(user_id)
        if album_cover and os.path.exists(album_cover):
            os.remove(album_cover)

    job_state.pop(user_id, None)
    await persist_state(force=True)

    # --- итог ---
    ok = state["ok"]
    await safe_edit(chat_id, status.message_id, "⏹ Перенос остановлен." if stopped else "✅ Альбом обработан.")
    lines = [
        f"{'⏹ <b>Остановлено</b>' if stopped else '✅ <b>Альбом готов</b>'}: {title_escaped}",
        f"🎵 Загружено: <b>{ok}</b> из {count}",
    ]
    if flagged:
        lines.append(f"⚠️ Возможно другая версия: {len(flagged)}")
    if failed:
        lines.append(f"🔍 Не найдено: {len(failed)}")
        if yt_is_blocked():
            lines.append("ℹ️ Источники сейчас отвечают плохо, поэтому часть треков могла не найтись.")
        lines.append("")
        for idx, hint in failed[:20]:
            lines.append(html.escape(f"№{idx + 1}: {tracks[idx]['title']}" + (f" ({hint})" if hint else "")))
    if flagged:
        lines.append("")
        lines.append("⚠️ Проверьте на слух:")
        lines.extend(html.escape(x) for x in flagged[:15])

    rows = []
    if failed and not deep:
        sel["failed"] = [i for i, _ in failed]
        rows.append([btn(f"🔎 Глубокий поиск для недостающих ({len(failed)})", "alretry")])
    rows.append([btn("💿 Найти другой альбом", "album"), btn("🏠 Меню", "back:menu")])
    await tg_call(
        bot.send_message, chat_id, "\n".join(lines)[:4000],
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def start_album_job(chat_id, user_id, indices, deep=False, resumed=False, retried=None, pending=None,
                          status_id=None, carry=None):
    task = active_jobs.get(user_id)
    if task and not task.done():
        await bot.send_message(chat_id, "⏳ Перенос уже идёт. Остановить его можно командой /stop.")
        return
    stop_events[user_id] = asyncio.Event()
    active_jobs[user_id] = asyncio.create_task(
        album_job(chat_id, user_id, indices, deep, resumed, retried, pending, status_id, carry)
    )


# ---------- команды ----------
@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(MENU_TEXT, reply_markup=menu_kb())


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(INFO_TEXTS["help"], reply_markup=back_kb("menu"))


@dp.message(Command("stop"))
async def cmd_stop(message: Message):
    user_id = message.from_user.id
    task = active_jobs.get(user_id)
    if task and not task.done():
        stop_events[user_id].set()
        await message.answer("⏹ Останавливаю после текущего трека...")
    else:
        await message.answer("Сейчас нет активного переноса.")


@dp.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>")


@dp.message(Command("find"))
async def cmd_find(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        await do_single_search(message, parts[1])
    else:
        want_single(message.from_user.id)
        await message.answer(SINGLE_PROMPT, reply_markup=back_kb("menu"))


@dp.message(Command("album"))
async def cmd_album(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        clear_waits(message.from_user.id)
        await do_album_search(message, parts[1])
    else:
        clear_waits(message.from_user.id)
        album_wait.add(message.from_user.id)
        await message.answer(ALBUM_PROMPT, reply_markup=back_kb("menu"))


@dp.message(Command("diag"))
async def cmd_diag(message: Message):
    """Скрытая команда проверки источников: /diag или /diag Исполнитель - Название"""
    parts = (message.text or "").split(maxsplit=1)
    query = parts[1].strip() if len(parts) > 1 else "Bruno Mars - Talking to the Moon"
    wait = await message.answer("🔧 Проверяю источники, это может занять до минуты...")
    try:
        report = await asyncio.to_thread(run_diagnostics, query)
    except Exception as e:
        logging.exception("Сбой диагностики")
        report = f"Диагностика упала: {e}"
    try:
        await wait.edit_text(html.escape(report)[:3900])
    except Exception:
        await message.answer(html.escape(report)[:3900])


# ---------- кнопки (callback) ----------
@dp.callback_query()
async def on_callback(cb: CallbackQuery):
    data = cb.data or ""
    user_id = cb.from_user.id
    message = cb.message
    await cb.answer()

    async def show(text, markup):
        try:
            await message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    if data.startswith("info:"):
        _, key, back = data.split(":")
        await show(INFO_TEXTS.get(key, "—"), back_kb(back))

    elif data.startswith("back:"):
        clear_waits(user_id)
        back = data.split(":")[1]
        session = sessions.get(user_id)
        if back == "card" and session:
            await show(card_text(session), card_kb(session))
        else:
            await show(MENU_TEXT, menu_kb())

    elif data.startswith("run:"):
        session = sessions.get(user_id)
        if not session:
            await show("Сессия устарела. Отправьте ссылку на плейлист заново.", menu_kb())
            return
        start_s, end_s = data[4:].split("-")
        start, end = int(start_s), min(int(end_s), session["total"])
        if start < 1 or start > end:
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await start_job(message.chat.id, user_id, start, end)

    elif data == "rand":
        session = sessions.get(user_id)
        if not session:
            await show("Сессия устарела. Отправьте ссылку на плейлист заново.", menu_kb())
            return
        n = min(5, session["total"])
        picks = sorted(random.sample(range(1, session["total"] + 1), n))
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await start_job(message.chat.id, user_id, 1, 1, picks)

    elif data == "retry":
        session = sessions.get(user_id)
        numbers = (session or {}).get("retry")
        if not numbers:
            await show("Список для повтора устарел. Отправьте ссылку на плейлист заново.", menu_kb())
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await start_job(message.chat.id, user_id, 1, 1, list(numbers), "retry")

    elif data == "mode":
        session = sessions.get(user_id)
        if not session:
            await show("Сессия устарела. Отправьте ссылку на плейлист заново.", menu_kb())
            return
        session["mode"] = "max" if session.get("mode", "exact") == "exact" else "exact"
        await show(card_text(session), card_kb(session))

    elif data == "custom":
        session = sessions.get(user_id)
        if not session:
            await show("Сессия устарела. Отправьте ссылку на плейлист заново.", menu_kb())
            return
        session["awaiting_range"] = True
        clear_waits(user_id)
        await show(
            f"✏️ <b>Свой диапазон</b>\n\n"
            f"В плейлисте {session['total']} треков. Отправьте номера, например:\n"
            "<code>1-100</code> — с первого по сотый\n"
            "<code>101-200</code> — со 101-го по 200-й\n"
            "<code>10</code> — первые 10 треков",
            kb([btn("⬅️ Назад", "back:card")]),
        )

    elif data == "single":
        want_single(user_id)
        session = sessions.get(user_id)
        if session:
            session["awaiting_range"] = False
        await show(SINGLE_PROMPT, back_kb("menu"))

    elif data == "album":
        clear_waits(user_id)
        album_wait.add(user_id)
        session = sessions.get(user_id)
        if session:
            session["awaiting_range"] = False
        await show(ALBUM_PROMPT, back_kb("menu"))

    elif data == "allist":
        items = album_results.get(user_id)
        if items:
            text, markup = album_list_view(items)
            await show(text, markup)
        else:
            clear_waits(user_id)
            album_wait.add(user_id)
            await show(ALBUM_PROMPT, back_kb("menu"))

    elif data.startswith("alsel:"):
        items = album_results.get(user_id) or []
        try:
            item = items[int(data.split(":")[1])]
        except (ValueError, IndexError):
            await show("Список устарел. Начните поиск заново.", kb([btn("💿 Найти альбом", "album")]))
            return
        await show(f"🔎 Загружаю список треков...\n💿 {html.escape(item['title'])}", None)
        try:
            full = await asyncio.to_thread(with_retry, album_load, item)
        except Exception as e:
            logging.warning(f"Альбом не загрузился: {e}")
            full = None
        if not full or not full["tracks"]:
            await show(
                "😕 Не получилось получить список треков этого альбома. Попробуйте другой вариант.",
                kb([btn("⬅️ К списку", "allist"), btn("🏠 Меню", "back:menu")]),
            )
            return
        album_sel[user_id] = full
        await show(album_card(full)[:4000], album_card_kb(full))

    elif data == "alart":
        sel = album_sel.get(user_id)
        if not sel:
            await show(ALBUM_PROMPT, back_kb("menu"))
            return
        await show(f"🔎 Ищу альбомы исполнителя...\n👤 {html.escape(sel['artist'])}", None)
        try:
            items = await asyncio.to_thread(with_retry, artist_albums, sel)
        except Exception as e:
            logging.warning(f"Альбомы исполнителя не загрузились: {e}")
            items = []
        if not items:
            await show(
                "😕 Других альбомов исполнителя не нашлось.",
                kb([btn("⬅️ К списку", "allist"), btn("🏠 Меню", "back:menu")]),
            )
            return
        album_results[user_id] = items
        text, markup = album_list_view(items, f"👤 <b>{html.escape(sel['artist'])}</b>\n\n")
        await show(text, markup)

    elif data == "alrun":
        sel = album_sel.get(user_id)
        if not sel:
            await show(ALBUM_PROMPT, back_kb("menu"))
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await start_album_job(message.chat.id, user_id, list(range(min(len(sel["tracks"]), ALBUM_MAX_TRACKS))))

    elif data == "alretry":
        sel = album_sel.get(user_id)
        failed = (sel or {}).get("failed")
        if not failed:
            await show(ALBUM_PROMPT, back_kb("menu"))
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await start_album_job(message.chat.id, user_id, list(failed), deep=True)

    elif data == "raw":
        query = single_query.get(user_id)
        if not query:
            await show(SINGLE_PROMPT, back_kb("menu"))
            want_single(user_id)
            return
        await show_raw(message, user_id, query)

    elif data == "rawlist":
        if single_raw.get(user_id):
            text, markup = raw_list_view(user_id)
            await show(text, markup)
        else:
            await show(SINGLE_PROMPT, back_kb("menu"))
            want_single(user_id)

    elif data.startswith("rw:"):
        try:
            index = int(data.split(":")[1])
        except ValueError:
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        asyncio.create_task(raw_job(message.chat.id, user_id, index))

    elif data.startswith("st:") or data.startswith("str:"):
        relaxed = data.startswith("str:")
        try:
            index = int(data.split(":")[1])
        except ValueError:
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        asyncio.create_task(single_job(message.chat.id, user_id, index, relaxed))

    elif data == "stop":
        task = active_jobs.get(user_id)
        if task and not task.done():
            stop_events[user_id].set()
            await show("⏹ Останавливаю после текущего трека...", None)

    elif data == "cancel":
        sessions.pop(user_id, None)
        await show(MENU_TEXT, menu_kb())


# ---------- обработка ссылок и текста ----------
async def handle_link(message: Message, login=None, kind=None, uuid=None):
    user_id = message.from_user.id
    clear_waits(user_id)
    wait = await message.answer("🔎 Открываю плейлист...")
    try:
        title, tracks, declared = await asyncio.to_thread(
            with_retry, yandex_get_playlist, YANDEX_TOKEN, login, kind, uuid, tries=2
        )
    except Exception as e:
        logging.warning(f"Не удалось открыть плейлист {login}/{kind}/{uuid}: {e}")
        await wait.edit_text(
            "❌ <b>Не получилось открыть плейлист.</b>\n\n"
            "Проверьте, что плейлист открыт для всех, а ссылка скопирована полностью. "
            "Подробнее в «Помощь».",
            reply_markup=kb([btn("❓ Помощь", "info:help:menu")]),
        )
        return

    if not tracks:
        await wait.edit_text("В этом плейлисте нет треков или он закрыт.")
        return

    sessions[user_id] = {
        "title": title,
        "tracks": tracks,
        "total": len(tracks),
        "declared": declared,
        "awaiting_range": False,
        "mode": "exact",
        "link": {"login": login, "kind": kind, "uuid": uuid},
    }
    session = sessions[user_id]
    await wait.edit_text(card_text(session), reply_markup=card_kb(session))


@dp.message(F.text)
async def on_text(message: Message):
    user_id = message.from_user.id
    text = message.text.strip()

    match = LINK_RE.search(text)
    if match:
        await handle_link(message, login=match.group(1), kind=match.group(2))
        return

    new_match = NEW_LINK_RE.search(text)
    if new_match:
        await handle_link(message, uuid=new_match.group(1))
        return

    if "music.yandex" in text.lower():
        await message.answer(
            "🤔 Не вижу в ссылке плейлиста.\n\n"
            "Откройте плейлист в Яндекс Музыке, нажмите «Поделиться» и отправьте мне скопированную ссылку.",
            reply_markup=kb([btn("❓ Помощь", "info:help:menu")]),
        )
        return

    if user_id in album_wait:
        await do_album_search(message, text)
        return

    if user_id in single_wait:
        await do_single_search(message, text)
        return

    session = sessions.get(user_id)
    if session and session.get("awaiting_range"):
        selection = parse_selection(text, session["total"])
        if selection is None:
            await message.answer(
                f"Не поняла диапазон. В плейлисте {session['total']} треков.\n"
                "Пример: <code>1-100</code>"
            )
            return
        session["awaiting_range"] = False
        await start_job(message.chat.id, user_id, selection[0], selection[1])
        return

    await message.answer(
        "Отправьте ссылку на плейлист из Яндекс Музыки, найдите один трек или целый альбом 👇",
        reply_markup=kb([btn("🔍 Найти один трек", "single"), btn("💿 Найти альбом", "album")],
                        [btn("🏠 Меню", "back:menu")]),
    )


async def setup_bot_profile():
    """Меню команд и описание бота (то, что люди видят в Telegram)."""
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Главное меню"),
                BotCommand(command="help", description="Помощь и как получить ссылку"),
                BotCommand(command="find", description="Найти один трек"),
                BotCommand(command="album", description="Найти альбом и перенести его целиком"),
                BotCommand(command="stop", description="Остановить перенос"),
            ]
        )
        await bot.set_my_short_description(
            short_description="Перенос плейлистов из Яндекс Музыки в Telegram"
        )
        await bot.set_my_description(
            description=(
                "Переношу плейлисты из Яндекс Музыки в Telegram: название, исполнитель, обложка и трек. "
                "Отправьте ссылку на плейлист, и я пришлю музыку в этот чат."
            )
        )
    except Exception as e:
        logging.warning(f"Не удалось настроить профиль бота: {e}")


async def main():
    asyncio.create_task(start_web_server())
    await asyncio.to_thread(ensure_js_runtime)
    # WARP запускается в фоне, чтобы бот отвечал сразу
    async def warp_task():
        try:
            await asyncio.to_thread(ensure_warp)
        finally:
            WARP_DONE.set()

    asyncio.create_task(warp_task())
    await bot.delete_webhook(drop_pending_updates=True)
    await setup_bot_profile()
    # продолжаем переносы, прерванные перезапуском бота
    asyncio.create_task(resume_all())
    logging.info(f"Polling started. Память при запуске: {mem_report()}")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
