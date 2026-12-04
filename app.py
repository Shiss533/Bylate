# -*- coding: utf-8 -*-
"""
app.py
Главный файл Flask-приложения "Электронный китайский словарь".

Функционал:
- Сегментация китайского текста алгоритмом Forward Maximum Matching (FMM), реализованным вручную.
- Поддержка нескольких словарей с приоритетами.
- База примеров предложений.
- Импорт/экспорт словарей и примеров.
- Кэширование словарей в памяти (DICT_CACHE) для быстрого поиска.
"""

import os
import io
import re
import sqlite3
import tempfile
import threading
import time as time_module
from datetime import datetime, timedelta

import pandas as pd
from flask import (
    Flask, request, render_template, redirect, url_for,
    flash, g, Response, abort
)
from markupsafe import Markup, escape

DB_NAME = "chinese_dict.db"

app = Flask(__name__)
app.secret_key = "chinese-dict-secret-key"  # нужен только для flash-сообщений

# Глобальный кэш словарей: ключ — hanzi (str), значение — список записей (list[dict]),
# отсортированный по возрастанию priority (сначала более приоритетные словари).
DICT_CACHE = {}


# ---------------------------------------------------------------------------
# Работа с базой данных
# ---------------------------------------------------------------------------

def get_db():
    """Открывает новое соединение с БД. Включает поддержку внешних ключей."""
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def load_cache():
    """
    Полностью перестраивает глобальный кэш DICT_CACHE из базы данных.
    Вызывается при старте приложения и после любых изменений в таблице dictionary
    (добавление, редактирование, удаление, импорт), чтобы кэш не устаревал.
    """
    global DICT_CACHE
    conn = get_db()
    rows = conn.execute("""
        SELECT d.id, d.hanzi, d.pinyin, d.definition, d.dict_id,
               dt.name AS dict_name, dt.priority AS priority
        FROM dictionary d
        JOIN dictionaries dt ON d.dict_id = dt.id
        ORDER BY dt.priority ASC
    """).fetchall()
    conn.close()

    new_cache = {}
    for row in rows:
        entry = dict(row)
        new_cache.setdefault(entry["hanzi"], []).append(entry)

    DICT_CACHE = new_cache


def lookup_in_dictionaries(hanzi):
    """
    Единая точка входа для поиска слова во всех словарях.
    Сначала ищет в кэше DICT_CACHE, при промахе — обращается к SQLite напрямую.
    Возвращает список записей (list[dict]), отсортированный по priority (по возрастанию).

    В будущем эту функцию можно заменить на поиск в Trie или во внешнем источнике,
    не меняя остальной код приложения — весь доступ к словарю идёт только через неё.
    """
    if hanzi in DICT_CACHE:
        return DICT_CACHE[hanzi]

    # Промах кэша — ищем напрямую в базе данных
    conn = get_db()
    rows = conn.execute("""
        SELECT d.id, d.hanzi, d.pinyin, d.definition, d.dict_id,
               dt.name AS dict_name, dt.priority AS priority
        FROM dictionary d
        JOIN dictionaries dt ON d.dict_id = dt.id
        WHERE d.hanzi = ?
        ORDER BY dt.priority ASC
    """, (hanzi,)).fetchall()
    conn.close()

    entries = [dict(r) for r in rows]
    if entries:
        # кэшируем найденное, чтобы в следующий раз не ходить в БД
        DICT_CACHE[hanzi] = entries
    return entries


def get_primary_dict_id():
    """Возвращает id словаря с priority=1 (основной, доступный для редактирования)."""
    conn = get_db()
    row = conn.execute("SELECT id FROM dictionaries WHERE priority = 1").fetchone()
    conn.close()
    if row is None:
        # На случай, если основной словарь почему-то отсутствует
        abort(500, description="Не знойдзены слоўнік з priority=1")
    return row["id"]


# ---------------------------------------------------------------------------
# Резервное копирование базы данных
# ---------------------------------------------------------------------------
# Каждую ночь (по умолчанию в 03:00) фоновый поток создаёт копию БД в папке
# backups/ с датой и временем в названии файла. Реализовано на встроенном
# threading, без сторонних библиотек вроде APScheduler — для локального
# однопользовательского приложения этого достаточно и не требует
# дополнительных зависимостей в requirements.txt.

BACKUP_DIR = "backups"
BACKUP_HOUR = 3            # час (0-23), в который выполняется ночной бэкап
BACKUP_MINUTE = 0
BACKUP_RETENTION_DAYS = 30  # бэкапы старше этого срока автоматически удаляются
BACKUP_CHECK_INTERVAL_SECONDS = 30  # как часто фоновый поток проверяет время

_backup_scheduler_started = False  # защита от повторного запуска потока


def backup_database():
    """
    Создаёт резервную копию текущей базы данных в папке backups/ с именем вида
    chinese_dict_2026-09-11_03-00-00.db. Копирование выполняется через
    официальный API sqlite3.Connection.backup() — он безопасен даже если
    приложение продолжает работать с базой в этот момент (в отличие от
    обычного копирования файла). Возвращает путь к созданному файлу или
    None, если файла БД ещё не существует.
    """
    if not os.path.exists(DB_NAME):
        return None

    os.makedirs(BACKUP_DIR, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_path = os.path.join(BACKUP_DIR, f"chinese_dict_{timestamp}.db")

    source_conn = sqlite3.connect(DB_NAME)
    backup_conn = sqlite3.connect(backup_path)
    with backup_conn:
        source_conn.backup(backup_conn)
    source_conn.close()
    backup_conn.close()

    _cleanup_old_backups()
    return backup_path


def _cleanup_old_backups():
    """Удаляет резервные копии старше BACKUP_RETENTION_DAYS дней."""
    if not os.path.isdir(BACKUP_DIR):
        return
    cutoff = datetime.now() - timedelta(days=BACKUP_RETENTION_DAYS)
    for fname in os.listdir(BACKUP_DIR):
        if not (fname.startswith("chinese_dict_") and fname.endswith(".db")):
            continue
        fpath = os.path.join(BACKUP_DIR, fname)
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(fpath))
            if mtime < cutoff:
                os.remove(fpath)
        except OSError:
            pass  # файл мог быть удалён параллельно — не критично


def list_backups():
    """Возвращает список существующих резервных копий (имя, размер, дата), новые сначала."""
    if not os.path.isdir(BACKUP_DIR):
        return []
    items = []
    for fname in os.listdir(BACKUP_DIR):
        if not (fname.startswith("chinese_dict_") and fname.endswith(".db")):
            continue
        fpath = os.path.join(BACKUP_DIR, fname)
        try:
            stat = os.stat(fpath)
            items.append({
                "name": fname,
                "size_kb": round(stat.st_size / 1024, 1),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            })
        except OSError:
            continue
    items.sort(key=lambda x: x["modified"], reverse=True)
    return items


def _backup_scheduler_loop():
    """
    Фоновый цикл: раз в BACKUP_CHECK_INTERVAL_SECONDS секунд проверяет текущее
    время. Если наступил час/минута ночного бэкапа и сегодня он ещё не
    выполнялся — запускает backup_database(). Работает всё время, пока жив
    процесс приложения.
    """
    last_backup_date = None
    while True:
        now = datetime.now()
        if (now.hour == BACKUP_HOUR and now.minute == BACKUP_MINUTE
                and last_backup_date != now.date()):
            try:
                path = backup_database()
                print(f"[backup] Начная рэзервовая копія створана: {path}")
            except Exception as exc:
                print(f"[backup] Памылка пры стварэнні рэзервовай копіі: {exc}")
            last_backup_date = now.date()
        time_module.sleep(BACKUP_CHECK_INTERVAL_SECONDS)


def start_backup_scheduler():
    """Запускает фоновый поток резервного копирования (один раз за жизнь процесса)."""
    global _backup_scheduler_started
    if _backup_scheduler_started:
        return
    _backup_scheduler_started = True
    thread = threading.Thread(target=_backup_scheduler_loop, daemon=True)
    thread.start()


# ---------------------------------------------------------------------------
# Алгоритм сегментации текста (Forward Maximum Matching, реализован вручную)
# ---------------------------------------------------------------------------

def is_word_char(ch):
    """
    Определяет, является ли символ "словесным" (участвует в сегментации FMM):
    - иероглифы CJK Unified Ideographs (U+4E00-U+9FFF)
    - иероглифы CJK Extension A (U+3400-U+4DBF)
    - латинские буквы
    - цифры
    Всё остальное (пробелы, пунктуация, эмодзи и т.д.) считается разделителем.
    """
    cp = ord(ch)
    return (0x4E00 <= cp <= 0x9FFF or
            0x3400 <= cp <= 0x4DBF or
            ch.isalpha() or
            ch.isdigit())


MAX_WORD_LENGTH = 10  # максимальная длина слова, которую пробуем при FMM (для CJK/латиницы/цифр)


def is_cyrillic_char(ch):
    """
    Определяет, является ли символ кириллическим (включая белорусские
    "і" (U+0456) и "ў" (U+045E) — они входят в стандартный блок Cyrillic).
    Используется, чтобы отключать ограничение MAX_WORD_LENGTH для кириллических
    последовательностей: это задел на будущее для обратного поиска (слово -> иероглиф),
    так как переводы на кириллице нередко длиннее 10 символов.
    """
    cp = ord(ch)
    return 0x0400 <= cp <= 0x04FF


def segment_text(text):
    """
    Сегментирует текст по алгоритму Forward Maximum Matching (FMM) с ручной реализацией.

    Проходит по тексту слева направо:
    - разделители (пунктуация, пробелы, эмодзи и т.п.) добавляются в результат как есть;
    - "словесные" символы группируются в непрерывные последовательности, внутри которых
      запускается жадный поиск максимально длинной подстроки, имеющейся в каком-либо
      словаре (словари просматриваются по приоритету благодаря сортировке в
      lookup_in_dictionaries — первая запись в списке всегда самая приоритетная).
      Для последовательностей из иероглифов/латиницы/цифр поиск ограничен
      MAX_WORD_LENGTH символами. Для последовательностей, содержащих кириллицу
      (задел под будущий обратный поиск "слово -> иероглиф"), это ограничение
      снимается — ищется по всей длине непрерывного фрагмента;
    - если совпадение не найдено даже для одного символа — символ помечается как "неизвестный".

    Возвращает список кортежей:
        (text_chunk, entry_dict_or_None, is_unknown, dict_name_or_None)
    """
    result = []
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]

        if not is_word_char(ch):
            # Разделитель — добавляем как есть, без попытки поиска
            result.append((ch, None, False, None))
            i += 1
            continue

        # Находим конец непрерывной последовательности "словесных" символов,
        # чтобы не заходить подстрокой за разделитель
        run_end = i
        has_cyrillic = False
        while run_end < n and is_word_char(text[run_end]):
            if is_cyrillic_char(text[run_end]):
                has_cyrillic = True
            run_end += 1

        run_length = run_end - i
        if has_cyrillic:
            # Кириллическая последовательность — ограничение по длине не применяем
            max_possible_len = run_length
        else:
            max_possible_len = min(MAX_WORD_LENGTH, run_length)

        matched = False
        # Идём от самой длинной возможной подстроки к самой короткой (жадный FMM)
        for length in range(max_possible_len, 0, -1):
            substring = text[i:i + length]
            entries = lookup_in_dictionaries(substring)
            if entries:
                # entries уже отсортированы по priority — берём самую приоритетную запись
                best_entry = entries[0]
                result.append((substring, best_entry, False, best_entry["dict_name"]))
                i += length
                matched = True
                break

        if not matched:
            # Даже одиночный "словесный" символ не найден ни в одном словаре
            result.append((text[i], None, True, None))
            i += 1

    return result


def count_word_chars(text):
    """Считает количество 'словесных' символов в строке (для проверки, стоит ли
    показывать разбор по составу — он имеет смысл только для слов из 2+ символов)."""
    return sum(1 for ch in text if is_word_char(ch))


def decompose_word(hanzi):
    """
    "Мини-поиск" совпадений внутри самого hanzi — используется на карточке слова,
    чтобы показать, из каких более мелких частей оно может состоять (справочно,
    после основных определений). Работает как FMM в segment_text, но на самом
    первом шаге запрещает совпадение по всей длине слова целиком — иначе для
    многосимвольного слова, уже присутствующего в словаре как есть, результатом
    была бы тривиальная ссылка сама на себя, а не разбор по составу.
    """
    n = len(hanzi)
    result = []
    i = 0

    while i < n:
        ch = hanzi[i]

        if not is_word_char(ch):
            result.append((ch, None, False, None))
            i += 1
            continue

        run_end = i
        has_cyrillic = False
        while run_end < n and is_word_char(hanzi[run_end]):
            if is_cyrillic_char(hanzi[run_end]):
                has_cyrillic = True
            run_end += 1

        run_length = run_end - i
        if has_cyrillic:
            max_possible_len = run_length
        else:
            max_possible_len = min(MAX_WORD_LENGTH, run_length)

        # На первом шаге (i == 0) не даём подстроке совпасть по всей длине слова —
        # это была бы тривиальная ссылка на само слово, а не разбор по составу.
        if i == 0 and max_possible_len == n:
            max_possible_len -= 1

        matched = False
        for length in range(max_possible_len, 0, -1):
            substring = hanzi[i:i + length]
            entries = lookup_in_dictionaries(substring)
            if entries:
                best_entry = entries[0]
                result.append((substring, best_entry, False, best_entry["dict_name"]))
                i += length
                matched = True
                break

        if not matched:
            result.append((hanzi[i], None, True, None))
            i += 1

    return result


# ---------------------------------------------------------------------------
# Очистка импортируемых/отображаемых данных
# ---------------------------------------------------------------------------

# Регулярное выражение для вырезания "[традиционный_вариант]" из колонки hanzi.
# Пример: "一个个[一個個]" -> "一个个". Скобки могут быть окружены пробелами.
BRACKETS_RE = re.compile(r"\s*\[[^\]]*\]\s*")


def clean_hanzi_field(hanzi):
    """
    Убирает из иероглифа "хвост" в квадратных скобках (обычно это запись
    традиционными иероглифами, которая мешает точному совпадению при поиске)
    и обрезает пробелы по краям. Пример: "一丝[一絲]" -> "一丝".
    """
    if not hanzi:
        return hanzi
    cleaned = BRACKETS_RE.sub("", hanzi)
    return cleaned.strip()


def clean_text_field(value):
    """
    Убирает лишние пробелы по краям текстового поля (пиньинь, перевод).
    Применяется и при импорте, и при отображении — на случай, если в базе
    уже есть старые записи с ведущими/замыкающими пробелами.
    """
    if value is None:
        return value
    return value.strip()


# ---------------------------------------------------------------------------
# Конвертация пиньиня: цифровое обозначение тона -> диакритический знак
# ---------------------------------------------------------------------------

# Гласные с диакритическими знаками для тонов 1-5 (5-й — нейтральный, без знака)
PINYIN_TONE_MARKS = {
    "a": "āáǎàa",
    "e": "ēéěèe",
    "i": "īíǐìi",
    "o": "ōóǒòo",
    "u": "ūúǔùu",
    "ü": "ǖǘǚǜü",
}

# Ищем слог (буквы, включая ü/v) сразу за которым идёт цифра тона 1-5
PINYIN_NUMERIC_RE = re.compile(r"([a-zA-ZüÜ]+)([1-5])")


def _add_tone_mark(syllable, tone):
    """
    Ставит диакритический знак тона на нужную гласную слога по стандартным
    правилам пиньиня: сначала 'a', затем 'e', затем 'ou' (знак на 'o'),
    иначе — на последнюю из i/u/ü. Буква 'v' считается заменой 'ü'.
    """
    if tone not in "1234":
        # тон 5 (нейтральный) или неизвестный — знак не ставим, только чистим 'v' -> 'ü'
        return syllable.replace("v", "ü").replace("V", "Ü")

    tone_idx = int(tone) - 1
    s = syllable.replace("v", "ü").replace("V", "Ü")
    lower = s.lower()

    pos = -1
    if "a" in lower:
        pos = lower.index("a")
    elif "e" in lower:
        pos = lower.index("e")
    elif "o" in lower:
        # покрывает и "ou" (hou, gou), и одиночную "o" (wo, duo, guo)
        pos = lower.index("o")
    else:
        for idx, ch in enumerate(lower):
            if ch in "iuü":
                pos = idx  # берём последнюю подходящую гласную

    if pos == -1:
        return s  # гласных не нашли — возвращаем без изменений

    target_char = s[pos]
    is_upper = target_char.isupper()
    base = target_char.lower()
    if base not in PINYIN_TONE_MARKS:
        return s

    toned_char = PINYIN_TONE_MARKS[base][tone_idx]
    if is_upper:
        toned_char = toned_char.upper()

    return s[:pos] + toned_char + s[pos + 1:]


def convert_pinyin_numeric_to_marks(text):
    """
    Конвертирует цифровую запись тонов пиньиня (например, "ni3hao3" или "yi1ge4ge4")
    в запись с диакритическими знаками ("nǐ hǎo", "yī gè gè"). Слоги без цифры тона
    (например, уже записанные со знаками) остаются без изменений — это позволяет
    безопасно применять функцию к уже "правильному" пиньиню и к смешанным словарям.
    """
    if not text:
        return text

    def repl(match):
        syllable, tone = match.group(1), match.group(2)
        return _add_tone_mark(syllable, tone) + " "

    converted = PINYIN_NUMERIC_RE.sub(repl, text)
    # схлопываем задвоенные пробелы (если в исходнике уже были пробелы между слогами)
    converted = re.sub(r" {2,}", " ", converted).strip()
    return converted


# ---------------------------------------------------------------------------
# Вспомогательные функции для шаблонов
# ---------------------------------------------------------------------------

def highlight_hanzi(text, hanzi):
    """
    Экранирует HTML-спецсимволы в тексте примера, а затем оборачивает все вхождения
    искомого hanzi в тег <mark>. Экранирование выполняется ДО оборачивания, чтобы
    не допустить XSS и одновременно корректно подсветить совпадения.
    Возвращает объект Markup, безопасный для вставки в шаблон без потери HTML.
    """
    escaped_text = str(escape(text or ""))
    escaped_hanzi = str(escape(hanzi or ""))
    if not escaped_hanzi:
        return Markup(escaped_text)
    highlighted = escaped_text.replace(escaped_hanzi, f"<mark>{escaped_hanzi}</mark>")
    return Markup(highlighted)


# Регистрируем pinyin_marks как Jinja-фильтр, чтобы применять конвертацию
# прямо в шаблонах: {{ entry.pinyin | pinyin_marks }}
app.jinja_env.filters["pinyin_marks"] = convert_pinyin_numeric_to_marks


# ---------------------------------------------------------------------------
# Маршрут: главная страница
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    """Главная страница: приветствие для пустой базы или поиск + статистика."""
    conn = get_db()
    total_words = conn.execute("SELECT COUNT(*) AS c FROM dictionary").fetchone()["c"]

    if total_words == 0:
        conn.close()
        return render_template("index.html", is_empty=True)

    # Собираем статистику для карточки на главной странице
    total_dicts = conn.execute("SELECT COUNT(*) AS c FROM dictionaries").fetchone()["c"]
    total_examples = conn.execute("SELECT COUNT(*) AS c FROM examples").fetchone()["c"]
    per_dict = conn.execute("""
        SELECT dt.name AS name, dt.priority AS priority, COUNT(d.id) AS cnt
        FROM dictionaries dt
        LEFT JOIN dictionary d ON d.dict_id = dt.id
        GROUP BY dt.id
        ORDER BY dt.priority ASC
    """).fetchall()
    conn.close()

    stats = {
        "total_dicts": total_dicts,
        "total_words": total_words,
        "total_examples": total_examples,
        "per_dict": per_dict,
    }

    return render_template("index.html", is_empty=False, stats=stats)


# ---------------------------------------------------------------------------
# Маршрут: поиск / сегментация текста
# ---------------------------------------------------------------------------

INLINE_EXAMPLES_MAX_LEN = 10  # для запросов длиннее этого поиск по примерам не показываем
INLINE_EXAMPLES_LIMIT = 20    # сколько примеров максимум показывать в этом небольшом блоке


@app.route("/search", methods=["POST"])
def search():
    """
    Принимает текст из формы, сегментирует его и показывает результат.
    Если введённый текст короткий (до INLINE_EXAMPLES_MAX_LEN символов),
    дополнительно ищет примеры из базы, содержащие ровно эту комбинацию
    символов, и показывает их отдельным блоком под результатом сегментации.
    Для длинных запросов (или если совпадений не нашлось) блок не показывается.
    """
    text = request.form.get("text", "")
    tokens = segment_text(text)

    inline_examples = None
    stripped_text = text.strip()
    if stripped_text and len(stripped_text) <= INLINE_EXAMPLES_MAX_LEN:
        conn = get_db()
        rows = conn.execute("""
            SELECT id, chinese_text, translation
            FROM examples
            WHERE chinese_text LIKE ?
            ORDER BY LENGTH(chinese_text) ASC, id ASC
            LIMIT ?
        """, (f"%{stripped_text}%", INLINE_EXAMPLES_LIMIT)).fetchall()
        conn.close()

        if rows:
            inline_examples = [{
                "id": row["id"],
                "chinese_html": highlight_hanzi(row["chinese_text"], stripped_text),
                "translation": row["translation"],
            } for row in rows]

    return render_template(
        "results.html",
        tokens=tokens,
        original_text=text,
        inline_examples=inline_examples,
    )


# ---------------------------------------------------------------------------
# Маршрут: карточка слова
# ---------------------------------------------------------------------------

@app.route("/word/<path:hanzi>")
def word_detail(hanzi):
    """
    Показывает все записи по данному hanzi из всех словарей + примеры употребления.
    Используется <path:hanzi>, чтобы в URL могли встречаться слэши и спецсимволы.
    """
    conn = get_db()
    entries = conn.execute("""
        SELECT d.id, d.hanzi, d.pinyin, d.definition, d.dict_id,
               dt.name AS dict_name, dt.priority AS priority
        FROM dictionary d
        JOIN dictionaries dt ON d.dict_id = dt.id
        WHERE d.hanzi = ?
        ORDER BY dt.priority ASC
    """, (hanzi,)).fetchall()

    # Пагинация примеров: 50 штук за раз, от самых коротких к самым длинным
    offset = request.args.get("offset", 0, type=int)
    limit = 50
    examples_rows = conn.execute("""
        SELECT id, chinese_text, translation
        FROM examples
        WHERE chinese_text LIKE ?
        ORDER BY LENGTH(chinese_text) ASC, id ASC
        LIMIT ? OFFSET ?
    """, (f"%{hanzi}%", limit, offset)).fetchall()
    conn.close()

    # Подсвечиваем искомое слово в каждом примере
    examples = []
    for row in examples_rows:
        examples.append({
            "id": row["id"],
            "chinese_html": highlight_hanzi(row["chinese_text"], hanzi),
            "translation": row["translation"],
        })

    has_more = len(examples_rows) == limit  # если получили ровно limit — вероятно есть ещё

    # "Разбор по составу" — мини-поиск совпадений внутри самого hanzi.
    # Показываем только для слов из 2+ "словесных" символов и только если
    # разбор нашёл хотя бы одну реальную запись (иначе блок неинформативен).
    decomposition = None
    if count_word_chars(hanzi) > 1:
        raw_decomposition = decompose_word(hanzi)
        if any(entry is not None for _, entry, _, _ in raw_decomposition):
            decomposition = raw_decomposition

    return render_template(
        "word_detail.html",
        hanzi=hanzi,
        entries=entries,
        examples=examples,
        offset=offset,
        limit=limit,
        has_more=has_more,
        decomposition=decomposition,
    )


# ---------------------------------------------------------------------------
# Маршруты: добавление и редактирование слова
# ---------------------------------------------------------------------------

@app.route("/add", methods=["GET", "POST"])
def add_word():
    """
    Добавление нового слова. Всегда сохраняется в словарь с priority=1.
    GET: показывает форму (hanzi может быть предзаполнен через ?hanzi=...).
    POST: сохраняет запись и перенаправляет на карточку слова.
    """
    if request.method == "POST":
        hanzi = clean_hanzi_field(request.form.get("hanzi", ""))
        pinyin = clean_text_field(request.form.get("pinyin", ""))
        definition = clean_text_field(request.form.get("definition", ""))

        if not hanzi:
            flash("Поле 'hanzi' абавязковае для запаўнення.", "danger")
            return redirect(url_for("add_word"))

        primary_dict_id = get_primary_dict_id()

        # Дубликаты разрешены: если для этого hanzi уже есть запись(и) в основном
        # словаре, новая запись добавляется как ещё одно значение и отображается
        # на карточке слова отдельным блоком, друг под другом с остальными.
        conn = get_db()
        conn.execute("""
            INSERT INTO dictionary (hanzi, pinyin, definition, dict_id)
            VALUES (?, ?, ?, ?)
        """, (hanzi, pinyin, definition, primary_dict_id))
        conn.commit()
        conn.close()

        flash(f"Слова '{hanzi}' паспяхова дададзена.", "success")
        load_cache()  # обновляем кэш после изменения данных
        return redirect(url_for("word_detail", hanzi=hanzi))

    # GET-запрос — показываем пустую (или предзаполненную) форму
    prefill_hanzi = request.args.get("hanzi", "")
    return render_template(
        "edit_form.html",
        mode="add",
        hanzi=prefill_hanzi,
        pinyin="",
        definition="",
        entry_id=None,
    )


@app.route("/edit/<int:entry_id>", methods=["GET", "POST"])
def edit_word(entry_id):
    """
    Редактирование существующей записи. Разрешено только для записей
    из словаря с priority=1 — проверка выполняется на бэкенде.
    """
    conn = get_db()
    row = conn.execute("""
        SELECT d.id, d.hanzi, d.pinyin, d.definition, d.dict_id, dt.priority AS priority
        FROM dictionary d
        JOIN dictionaries dt ON d.dict_id = dt.id
        WHERE d.id = ?
    """, (entry_id,)).fetchone()

    if row is None:
        conn.close()
        abort(404, description="Запіс не знойдзены")

    if row["priority"] != 1:
        conn.close()
        abort(403, description="Рэдагаванне дазволена толькі для асноўнага слоўніка (priority=1)")

    if request.method == "POST":
        hanzi = clean_hanzi_field(request.form.get("hanzi", ""))
        pinyin = clean_text_field(request.form.get("pinyin", ""))
        definition = clean_text_field(request.form.get("definition", ""))

        if not hanzi:
            conn.close()
            flash("Поле 'hanzi' абавязкова для запаўнення.", "danger")
            return redirect(url_for("edit_word", entry_id=entry_id))

        # Сохраняем ТЕКУЩЕЕ (до изменения) состояние записи в историю —
        # это даёт возможность посмотреть историю и откатиться на неё позже.
        conn.execute("""
            INSERT INTO dictionary_history (entry_id, hanzi, pinyin, definition)
            VALUES (?, ?, ?, ?)
        """, (entry_id, row["hanzi"], row["pinyin"], row["definition"]))

        conn.execute("""
            UPDATE dictionary
            SET hanzi = ?, pinyin = ?, definition = ?
            WHERE id = ?
        """, (hanzi, pinyin, definition, entry_id))
        conn.commit()
        conn.close()

        flash("Запіс паспяхова абноўлены.", "success")
        load_cache()
        return redirect(url_for("word_detail", hanzi=hanzi))

    conn.close()
    return render_template(
        "edit_form.html",
        mode="edit",
        hanzi=row["hanzi"],
        pinyin=row["pinyin"] or "",
        definition=row["definition"] or "",
        entry_id=entry_id,
    )


@app.route("/entry/<int:entry_id>/history")
def entry_history(entry_id):
    """
    Показывает историю изменений словарной статьи (только для записей из
    основного словаря priority=1 — только они редактируются, а значит, только
    у них может быть история).
    """
    conn = get_db()
    entry = conn.execute("""
        SELECT d.id, d.hanzi, d.pinyin, d.definition, dt.priority AS priority
        FROM dictionary d
        JOIN dictionaries dt ON d.dict_id = dt.id
        WHERE d.id = ?
    """, (entry_id,)).fetchone()

    if entry is None:
        conn.close()
        abort(404, description="Запіс не знойдзены")

    if entry["priority"] != 1:
        conn.close()
        abort(403, description="Гісторыя даступна толькі для запісаў асноўнага слоўніка (priority=1)")

    history_rows = conn.execute("""
        SELECT id, hanzi, pinyin, definition, changed_at
        FROM dictionary_history
        WHERE entry_id = ?
        ORDER BY changed_at DESC, id DESC
    """, (entry_id,)).fetchall()
    conn.close()

    return render_template(
        "entry_history.html",
        entry=entry,
        history_rows=history_rows,
    )


@app.route("/entry/<int:entry_id>/history/restore/<int:history_id>", methods=["POST"])
def entry_history_restore(entry_id, history_id):
    """
    Откатывает запись на выбранную версию из истории. Текущее состояние
    записи ПЕРЕД откатом тоже сохраняется в историю — поэтому откат
    обратим: можно будет откатиться обратно на состояние "до отката".
    """
    conn = get_db()
    current = conn.execute("""
        SELECT d.id, d.hanzi, d.pinyin, d.definition, dt.priority AS priority
        FROM dictionary d
        JOIN dictionaries dt ON d.dict_id = dt.id
        WHERE d.id = ?
    """, (entry_id,)).fetchone()

    if current is None:
        conn.close()
        abort(404, description="Запіс не знойдзены")

    if current["priority"] != 1:
        conn.close()
        abort(403, description="Адкат даступны толькі для запісаў асноўнага слоўніка (priority=1)")

    history_entry = conn.execute("""
        SELECT hanzi, pinyin, definition FROM dictionary_history
        WHERE id = ? AND entry_id = ?
    """, (history_id, entry_id)).fetchone()

    if history_entry is None:
        conn.close()
        abort(404, description="Версія гісторыі не знойдзена")

    # Сохраняем текущее состояние (до отката) в историю, чтобы откат был обратим
    conn.execute("""
        INSERT INTO dictionary_history (entry_id, hanzi, pinyin, definition)
        VALUES (?, ?, ?, ?)
    """, (entry_id, current["hanzi"], current["pinyin"], current["definition"]))

    conn.execute("""
        UPDATE dictionary SET hanzi = ?, pinyin = ?, definition = ? WHERE id = ?
    """, (history_entry["hanzi"], history_entry["pinyin"], history_entry["definition"], entry_id))
    conn.commit()
    conn.close()

    load_cache()
    flash("Запіс адноўлены да абранай версіі.", "success")
    return redirect(url_for("word_detail", hanzi=history_entry["hanzi"]))


# ---------------------------------------------------------------------------
# Маршруты: управление словарями
# ---------------------------------------------------------------------------

@app.route("/dictionaries", methods=["GET"])
def dictionaries_list():
    """Показывает список словарей с количеством записей в каждом, а также список резервных копий БД."""
    conn = get_db()
    rows = conn.execute("""
        SELECT dt.id AS id, dt.name AS name, dt.priority AS priority, dt.copyright AS copyright,
               COUNT(d.id) AS cnt
        FROM dictionaries dt
        LEFT JOIN dictionary d ON d.dict_id = dt.id
        GROUP BY dt.id
        ORDER BY dt.priority ASC
    """).fetchall()
    conn.close()
    return render_template("dictionaries.html", dicts=rows, backups=list_backups())


@app.route("/backup_now", methods=["POST"])
def backup_now():
    """Создаёт резервную копию БД немедленно (по запросу пользователя, вне расписания)."""
    try:
        path = backup_database()
        if path:
            flash(f"Рэзервовая копія створана: {os.path.basename(path)}", "success")
        else:
            flash("Файл базы дадзеных не знойдзены - няма чаго капіяваць.", "warning")
    except Exception as exc:
        flash(f"Не ўдалося стварыць рэзервовую копію: {exc}", "danger")
    return redirect(url_for("dictionaries_list"))


@app.route("/dictionaries/add", methods=["POST"])
def dictionaries_add():
    """Добавление нового словаря (name + priority + необязательный copyright)."""
    name = request.form.get("name", "").strip()
    priority = request.form.get("priority", "").strip()
    copyright_text = request.form.get("copyright", "").strip()

    if not name or not priority.isdigit() or int(priority) < 1:
        flash("Вызначце назву і прыярытэт — цэлы лік не меншы за 1.", "danger")
        return redirect(url_for("dictionaries_list"))

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO dictionaries (name, priority, copyright) VALUES (?, ?, ?)",
            (name, int(priority), copyright_text)
        )
        conn.commit()
        flash(f"Слоўнік '{name}' дададзены.", "success")
    except sqlite3.IntegrityError:
        flash(f"Прыярытэт {priority} ужо заняты іншым слоўнікам.", "warning")
    finally:
        conn.close()

    load_cache()
    return redirect(url_for("dictionaries_list"))


@app.route("/dictionaries/delete/<int:dict_id>", methods=["POST"])
def dictionaries_delete(dict_id):
    """Удаление словаря (кроме словаря с priority=1 — основной словарь защищён)."""
    conn = get_db()
    row = conn.execute("SELECT priority FROM dictionaries WHERE id = ?", (dict_id,)).fetchone()

    if row is None:
        conn.close()
        abort(404, description="Слоўнік не знойдзены")

    if row["priority"] == 1:
        conn.close()
        flash("Нельга выдаліць асноўны слоўнік (priority=1).", "danger")
        return redirect(url_for("dictionaries_list"))

    conn.execute("DELETE FROM dictionaries WHERE id = ?", (dict_id,))  # ON DELETE CASCADE удалит связанные записи
    conn.commit()
    conn.close()

    load_cache()
    flash("Слоўнік выдалены.", "success")
    return redirect(url_for("dictionaries_list"))


@app.route("/dictionaries/priority/<int:dict_id>", methods=["POST"])
def dictionaries_change_priority(dict_id):
    """Изменение приоритета словаря."""
    new_priority = request.form.get("priority", "").strip()

    if not new_priority.isdigit() or int(new_priority) < 1:
        flash("Прыярытэт павінен быць цэлым лікам не менш за 1.", "danger")
        return redirect(url_for("dictionaries_list"))

    conn = get_db()
    try:
        conn.execute(
            "UPDATE dictionaries SET priority = ? WHERE id = ?",
            (int(new_priority), dict_id)
        )
        conn.commit()
        flash("Прыярытэт абноўлены.", "success")
    except sqlite3.IntegrityError:
        flash(f"Прыярытэт {new_priority} ужо заняты іншым слоўнікам.", "warning")
    finally:
        conn.close()

    load_cache()
    return redirect(url_for("dictionaries_list"))


@app.route("/dictionaries/copyright/<int:dict_id>", methods=["POST"])
def dictionaries_update_copyright(dict_id):
    """Сохраняет текст об авторстве/источнике словаря (например, 'BYsmall, 2023')."""
    copyright_text = request.form.get("copyright", "").strip()

    conn = get_db()
    conn.execute(
        "UPDATE dictionaries SET copyright = ? WHERE id = ?",
        (copyright_text, dict_id)
    )
    conn.commit()
    conn.close()

    flash("Інфармацыя аб аўтарстве абноўлена.", "success")
    return redirect(url_for("dictionaries_list"))


# ---------------------------------------------------------------------------
# Маршрут: список всех слов из всех словарей (с фильтром и пагинацией)
# ---------------------------------------------------------------------------

WORDS_PER_PAGE = 50


@app.route("/words")
def words_list():
    """
    Показывает список всех записей словаря (по всем словарям или по выбранному),
    с постраничной навигацией. Каждая строка ведёт на карточку слова /word/<hanzi>.
    """
    dict_filter = request.args.get("dict_id", "all")
    page = request.args.get("page", 1, type=int)
    if page < 1:
        page = 1
    offset = (page - 1) * WORDS_PER_PAGE

    conn = get_db()
    all_dicts = conn.execute(
        "SELECT id, name, priority FROM dictionaries ORDER BY priority ASC"
    ).fetchall()

    if dict_filter == "all":
        total = conn.execute("SELECT COUNT(*) AS c FROM dictionary").fetchone()["c"]
        rows = conn.execute("""
            SELECT d.id, d.hanzi, d.pinyin, d.definition,
                   dt.name AS dict_name, dt.priority AS priority
            FROM dictionary d
            JOIN dictionaries dt ON d.dict_id = dt.id
            ORDER BY dt.priority ASC, d.hanzi ASC, d.id ASC
            LIMIT ? OFFSET ?
        """, (WORDS_PER_PAGE, offset)).fetchall()
    else:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM dictionary WHERE dict_id = ?", (dict_filter,)
        ).fetchone()["c"]
        rows = conn.execute("""
            SELECT d.id, d.hanzi, d.pinyin, d.definition,
                   dt.name AS dict_name, dt.priority AS priority
            FROM dictionary d
            JOIN dictionaries dt ON d.dict_id = dt.id
            WHERE d.dict_id = ?
            ORDER BY d.hanzi ASC, d.id ASC
            LIMIT ? OFFSET ?
        """, (dict_filter, WORDS_PER_PAGE, offset)).fetchall()

    conn.close()

    total_pages = max(1, (total + WORDS_PER_PAGE - 1) // WORDS_PER_PAGE)
    if page > total_pages:
        page = total_pages

    return render_template(
        "words_list.html",
        rows=rows,
        dicts=all_dicts,
        dict_filter=dict_filter,
        page=page,
        total_pages=total_pages,
        total=total,
    )


# ---------------------------------------------------------------------------
# Маршрут: импорт словаря
# ---------------------------------------------------------------------------

@app.route("/import_dict", methods=["GET", "POST"])
def import_dict():
    """
    Импорт словаря из CSV/TXT файла (формат: hanzi \t pinyin \t definition).
    Кодировка файла строго utf-8-sig (чтобы игнорировать BOM от Excel).
    Поддерживается чекбокс "обратный порядок колонок" (слово, транскрипция,
    иероглиф) — задел на будущее для обратного поиска (перевод -> иероглиф).
    """
    conn = get_db()
    all_dicts = conn.execute(
        "SELECT id, name, priority FROM dictionaries ORDER BY priority ASC"
    ).fetchall()

    if request.method == "POST":
        target_dict_id = request.form.get("dict_id", type=int)
        uploaded_file = request.files.get("file")

        if not target_dict_id or not uploaded_file or uploaded_file.filename == "":
            conn.close()
            flash("Абярыце слоўнік і файл для імпарту.", "danger")
            return redirect(url_for("import_dict"))

        # Сохраняем загруженный файл во временный файл, чтобы pandas мог
        # надёжно определить разделитель (sep=None требует seekable-источник)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".tmp") as tmp:
            uploaded_file.save(tmp.name)
            tmp_path = tmp.name

        try:
            df = pd.read_csv(
                tmp_path,
                sep=None,                # автоматическое определение разделителя (запятая/таб)
                engine="python",
                encoding="utf-8-sig",    # строго utf-8-sig, чтобы игнорировать BOM
                header=None,             # в файле нет строки заголовка
                dtype=str,
                keep_default_na=False,   # пустые ячейки не превращаются в NaN
                na_filter=False,
            )
        except Exception as exc:
            os.remove(tmp_path)
            conn.close()
            flash(f"Не атрымалася прачытаць файл: {exc}", "danger")
            return redirect(url_for("import_dict"))

        os.remove(tmp_path)

        # Ожидаем ровно 3 колонки. По умолчанию порядок: hanzi, pinyin, definition.
        # Если отмечен чекбокс "обратный порядок" — файл в формате
        # "слово (перевод), транскрипция, иероглиф": это задел на будущее для
        # обратного поиска (перевод -> иероглиф). В этом случае колонка со словом
        # сохраняется как hanzi (по нему будет вестись поиск), а исходный иероглиф —
        # как definition (то, что покажется в результате).
        if df.shape[1] < 3:
            conn.close()
            flash("Файл павінен змяшчаць 3 слупкі.", "danger")
            return redirect(url_for("import_dict"))

        df = df.iloc[:, :3]
        reverse_columns = request.form.get("reverse_columns") == "on"

        # ВАЖНО: физический порядок колонок в файле одинаков в обоих режимах —
        # 1-я колонка всегда становится ключом поиска (hanzi), 3-я — значением
        # (definition). Обратный режим меняет только то, В КАКОЙ из этих колонок
        # реально лежит иероглиф (а значит, где убирать "[скобки]") — см. ниже.
        df.columns = ["hanzi", "pinyin", "definition"]

        # Запоминаем количество записей до импорта
        count_before = conn.execute(
            "SELECT COUNT(*) AS c FROM dictionary WHERE dict_id = ?", (target_dict_id,)
        ).fetchone()["c"]

        # Дубликаты по hanzi больше НЕ пропускаются: если один и тот же иероглиф
        # встречается в файле несколько раз с разными определениями (омонимы,
        # разные значения) — каждая строка сохраняется как отдельная запись
        # и на карточке слова будет показана отдельным блоком.
        # Также при импорте: убираем "[традиционный вариант]" из hanzi и лишние
        # пробелы по краям pinyin/definition.
        added = 0

        for _, record in df.iterrows():
            if reverse_columns:
                # В обратном файле реальный иероглиф лежит в колонке definition —
                # именно там нужно чистить "[традиционный вариант]".
                hanzi = clean_text_field(str(record["hanzi"]))
                pinyin = clean_text_field(str(record["pinyin"]))
                definition = clean_hanzi_field(str(record["definition"]))
            else:
                hanzi = clean_hanzi_field(str(record["hanzi"]))
                pinyin = clean_text_field(str(record["pinyin"]))
                definition = clean_text_field(str(record["definition"]))

            if not hanzi:
                continue

            conn.execute("""
                INSERT INTO dictionary (hanzi, pinyin, definition, dict_id)
                VALUES (?, ?, ?, ?)
            """, (hanzi, pinyin, definition, target_dict_id))
            added += 1

        conn.commit()

        count_after = conn.execute(
            "SELECT COUNT(*) AS c FROM dictionary WHERE dict_id = ?", (target_dict_id,)
        ).fetchone()["c"]
        count_added = count_after - count_before

        # Записываем результат импорта в журнал
        conn.execute("""
            INSERT INTO import_log (dict_id, import_date, count_before_import, count_added)
            VALUES (?, ?, ?, ?)
        """, (target_dict_id, datetime.now(), count_before, count_added))
        conn.commit()
        conn.close()

        load_cache()
        flash(f"Імпартавана {count_added} запісаў.", "success")
        return redirect(url_for("import_dict"))

    conn.close()
    return render_template("import_export.html", active_tab="import_dict", dicts=all_dicts)


# ---------------------------------------------------------------------------
# Маршрут: экспорт словаря
# ---------------------------------------------------------------------------

@app.route("/export_dict", methods=["GET", "POST"])
def export_dict():
    """
    Экспорт словаря (одного или всех) в TXT-файл с разделителем-табуляцией.
    Если экспортируются все словари сразу — добавляется 4-я колонка dict_name.
    """
    conn = get_db()
    all_dicts = conn.execute(
        "SELECT id, name, priority FROM dictionaries ORDER BY priority ASC"
    ).fetchall()

    if request.method == "POST":
        selection = request.form.get("dict_id", "all")

        buffer = io.StringIO()

        if selection == "all":
            rows = conn.execute("""
                SELECT d.hanzi AS hanzi, d.pinyin AS pinyin, d.definition AS definition,
                       dt.name AS dict_name
                FROM dictionary d
                JOIN dictionaries dt ON d.dict_id = dt.id
                ORDER BY dt.priority ASC, d.hanzi ASC
            """).fetchall()
            for row in rows:
                buffer.write(
                    f"{row['hanzi']}\t{row['pinyin'] or ''}\t{row['definition'] or ''}\t{row['dict_name']}\n"
                )
        else:
            rows = conn.execute("""
                SELECT hanzi, pinyin, definition
                FROM dictionary
                WHERE dict_id = ?
                ORDER BY hanzi ASC
            """, (selection,)).fetchall()
            for row in rows:
                buffer.write(
                    f"{row['hanzi']}\t{row['pinyin'] or ''}\t{row['definition'] or ''}\n"
                )

        conn.close()

        file_bytes = buffer.getvalue().encode("utf-8-sig")

        return Response(
            file_bytes,
            mimetype="text/plain",
            headers={
                "Content-Disposition": "attachment; filename=dictionary_export.txt"
            }
        )

    conn.close()
    return render_template("import_export.html", active_tab="export_dict", dicts=all_dicts)


# ---------------------------------------------------------------------------
# Маршрут: импорт примеров
# ---------------------------------------------------------------------------

@app.route("/import_examples", methods=["GET", "POST"])
def import_examples():
    """
    Импорт базы примеров из CSV/TXT файла (формат: chinese_text \t translation).
    Кодировка строго utf-8-sig.
    """
    if request.method == "POST":
        uploaded_file = request.files.get("file")

        if not uploaded_file or uploaded_file.filename == "":
            flash("Абярыце файл для імпарту.", "danger")
            return redirect(url_for("import_examples"))

        with tempfile.NamedTemporaryFile(delete=False, suffix=".tmp") as tmp:
            uploaded_file.save(tmp.name)
            tmp_path = tmp.name

        try:
            df = pd.read_csv(
                tmp_path,
                sep=None,
                engine="python",
                encoding="utf-8-sig",
                header=None,
                dtype=str,
                keep_default_na=False,
                na_filter=False,
            )
        except Exception as exc:
            os.remove(tmp_path)
            flash(f"Не атрымалася прачытаць файл: {exc}", "danger")
            return redirect(url_for("import_examples"))

        os.remove(tmp_path)

        if df.shape[1] < 2:
            flash("Файл павінен змяшчаць 2 слупкі.: chinese_text, translation.", "danger")
            return redirect(url_for("import_examples"))

        df = df.iloc[:, :2]
        df.columns = ["chinese_text", "translation"]

        conn = get_db()
        added = 0
        for _, record in df.iterrows():
            chinese_text = str(record["chinese_text"]).strip()
            translation = str(record["translation"]).strip()

            if not chinese_text:
                continue

            conn.execute(
                "INSERT INTO examples (chinese_text, translation) VALUES (?, ?)",
                (chinese_text, translation)
            )
            added += 1

        conn.commit()
        conn.close()

        flash(f"Імпартавана {added} прыкладаў.", "success")
        return redirect(url_for("import_examples"))

    return render_template("import_export.html", active_tab="import_examples", dicts=None)


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

# Загружаем кэш словарей в память сразу при старте приложения
load_cache()

if __name__ == "__main__":
    # use_reloader=False — принципиально: со включённым автоперезагрузчиком Flask
    # запускает два процесса, и фоновый поток резервного копирования запустился
    # бы дважды. Для локального однопользовательского приложения это не мешает.
    start_backup_scheduler()
    app.run(debug=True, use_reloader=False, host="0.0.0.0", port=5000)
