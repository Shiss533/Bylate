# -*- coding: utf-8 -*-
"""
init_db.py
Скрипт первоначальной инициализации базы данных SQLite для электронного китайского словаря.
Создаёт все 4 таблицы, включает поддержку внешних ключей и добавляет
дефолтный словарь с priority=1, если словарей ещё нет.

Запуск: python init_db.py
"""

import sqlite3
import os
import re

# Имя файла базы данных (лежит рядом с app.py)
DB_NAME = "chinese_dict.db"

# Регулярное выражение для вырезания "[традиционный_вариант]" из колонки hanzi
_BRACKETS_RE = re.compile(r"\s*\[[^\]]*\]\s*")


def _clean_hanzi(hanzi):
    """Убирает '[...]' и обрезает пробелы. Используется в миграции существующих данных."""
    if not hanzi:
        return hanzi
    return _BRACKETS_RE.sub("", hanzi).strip()


def migrate_add_copyright_column(conn):
    """
    Добавляет колонку `copyright` в таблицу dictionaries, если её там ещё нет
    (для баз данных, созданных до появления этой возможности). В SQLite
    ALTER TABLE ... ADD COLUMN безопасен и не требует пересоздания таблицы.
    """
    cursor = conn.cursor()
    columns = [row[1] for row in cursor.execute("PRAGMA table_info(dictionaries)").fetchall()]
    if "copyright" not in columns:
        cursor.execute("ALTER TABLE dictionaries ADD COLUMN copyright TEXT DEFAULT ''")
        conn.commit()
        print("Добавлена колонка 'copyright' в таблицу dictionaries.")


def migrate_clean_existing_data(conn):
    """
    Приводит уже существующие записи словаря к чистому виду (актуально для баз,
    импортированных до появления этой очистки):
    - убирает "[традиционный вариант]" из hanzi;
    - обрезает пробелы по краям pinyin и definition.
    Записи, которые уже в порядке, не трогаются.
    """
    cursor = conn.cursor()
    rows = cursor.execute("SELECT id, hanzi, pinyin, definition FROM dictionary").fetchall()
    updates = []
    for row_id, hanzi, pinyin, definition in rows:
        new_hanzi = _clean_hanzi(hanzi)
        new_pinyin = (pinyin or "").strip()
        new_definition = (definition or "").strip()
        if new_hanzi != (hanzi or "") or new_pinyin != (pinyin or "") or new_definition != (definition or ""):
            updates.append((new_hanzi, new_pinyin, new_definition, row_id))

    if updates:
        cursor.executemany(
            "UPDATE dictionary SET hanzi = ?, pinyin = ?, definition = ? WHERE id = ?",
            updates
        )
        conn.commit()
        print(f"Очищено {len(updates)} существующих записей (убраны [скобки] и лишние пробелы).")


def migrate_remove_unique_constraint(conn):
    """
    Миграция для баз данных, созданных предыдущей версией скрипта.
    Раньше на таблице dictionary было ограничение UNIQUE(hanzi, dict_id),
    из-за которого при импорте дубликаты (два определения одного иероглифа
    в одном словаре) пропускались. Теперь дубликаты разрешены, поэтому
    ограничение убирается путём пересборки таблицы (в SQLite ограничения
    UNIQUE нельзя удалить через ALTER TABLE — только через пересоздание таблицы).
    Все существующие данные при этом сохраняются.
    """
    cursor = conn.cursor()
    row = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='dictionary'"
    ).fetchone()

    if row is None or row[0] is None:
        return  # таблицы ещё нет — миграция не нужна, она уже создана без UNIQUE

    table_sql_normalized = row[0].replace(" ", "").replace("\n", "").replace("\t", "")
    if "UNIQUE(hanzi,dict_id)" not in table_sql_normalized:
        return  # старого ограничения нет — миграция не требуется

    print("Обнаружена старая схема БД с UNIQUE(hanzi, dict_id) — выполняется миграция...")

    # На время пересборки таблицы отключаем проверку внешних ключей
    cursor.execute("PRAGMA foreign_keys = OFF;")
    cursor.execute("ALTER TABLE dictionary RENAME TO dictionary_old_migration")
    cursor.execute("""
        CREATE TABLE dictionary (
            id INTEGER PRIMARY KEY,
            hanzi TEXT NOT NULL,
            pinyin TEXT,
            definition TEXT,
            dict_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(dict_id) REFERENCES dictionaries(id) ON DELETE CASCADE
        )
    """)
    cursor.execute("""
        INSERT INTO dictionary (id, hanzi, pinyin, definition, dict_id, created_at)
        SELECT id, hanzi, pinyin, definition, dict_id, created_at FROM dictionary_old_migration
    """)
    cursor.execute("DROP TABLE dictionary_old_migration")
    cursor.execute("PRAGMA foreign_keys = ON;")
    conn.commit()

    print("Миграция завершена: все существующие записи сохранены, ограничение снято.")


def init_db():
    """Создаёт файл БД (если его нет) и все необходимые таблицы."""

    db_exists = os.path.exists(DB_NAME)

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    # Включаем поддержку внешних ключей (в SQLite это нужно делать на каждом соединении)
    cursor.execute("PRAGMA foreign_keys = ON;")

    # Таблица словарей (метаданные: название, приоритет и источник/авторство)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS dictionaries (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            priority INTEGER UNIQUE NOT NULL,
            copyright TEXT DEFAULT ''
        )
    """)
    conn.commit()

    # Если таблица dictionaries существовала ещё до появления поля copyright — добавляем его
    migrate_add_copyright_column(conn)

    # Таблица словарных статей (иероглиф, пиньинь, перевод, ссылка на словарь).
    # ВАЖНО: начиная с этой версии UNIQUE(hanzi, dict_id) убран специально —
    # одному иероглифу в одном словаре может соответствовать несколько разных
    # определений (например, разные значения/омонимы), они хранятся как отдельные
    # записи и показываются друг под другом на карточке слова.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS dictionary (
            id INTEGER PRIMARY KEY,
            hanzi TEXT NOT NULL,
            pinyin TEXT,
            definition TEXT,
            dict_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(dict_id) REFERENCES dictionaries(id) ON DELETE CASCADE
        )
    """)
    conn.commit()

    # Если БД была создана предыдущей версией скрипта (со старым ограничением
    # UNIQUE(hanzi, dict_id)) — выполняем миграцию без потери данных.
    migrate_remove_unique_constraint(conn)

    # Приводим уже существующие записи к чистому виду: убираем "[скобки]" из
    # hanzi и лишние пробелы из pinyin/definition (актуально для ранее
    # импортированных словарей).
    migrate_clean_existing_data(conn)

    # Таблица истории изменений словарных статей. Перед каждым редактированием
    # записи (через /edit) в неё сохраняется её предыдущее состояние — это даёт
    # возможность посмотреть историю изменений и откатиться на любую версию.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS dictionary_history (
            id INTEGER PRIMARY KEY,
            entry_id INTEGER NOT NULL,
            hanzi TEXT NOT NULL,
            pinyin TEXT,
            definition TEXT,
            changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(entry_id) REFERENCES dictionary(id) ON DELETE CASCADE
        )
    """)

    # Таблица примеров предложений (китайский текст + перевод)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS examples (
            id INTEGER PRIMARY KEY,
            chinese_text TEXT NOT NULL,
            translation TEXT
        )
    """)

    # Таблица журнала импортов (для статистики импортов по словарям)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS import_log (
            id INTEGER PRIMARY KEY,
            dict_id INTEGER NOT NULL,
            import_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            count_before_import INTEGER NOT NULL,
            count_added INTEGER NOT NULL,
            FOREIGN KEY(dict_id) REFERENCES dictionaries(id) ON DELETE CASCADE
        )
    """)

    conn.commit()

    # Проверяем, есть ли уже хотя бы один словарь. Если нет — создаём основной словарь.
    cursor.execute("SELECT COUNT(*) FROM dictionaries")
    count = cursor.fetchone()[0]

    if count == 0:
        cursor.execute(
            "INSERT INTO dictionaries (name, priority) VALUES (?, ?)",
            ("Асноўны слоўнік", 1)
        )
        conn.commit()
        print("Создан словарь по умолчанию: 'Основной словарь' (priority=1).")

    conn.close()

    if db_exists:
        print(f"База данных '{DB_NAME}' уже существовала — структура проверена/обновлена.")
    else:
        print(f"База данных '{DB_NAME}' успешно создана.")


if __name__ == "__main__":
    init_db()
