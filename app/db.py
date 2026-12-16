from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


def data_dir() -> Path:
    path = Path(os.environ.get("CEH_DATA", "data")).resolve()
    path.mkdir(parents=True, exist_ok=True)
    (path / "uploads").mkdir(exist_ok=True)
    (path / "videos").mkdir(exist_ok=True)
    (path / "work").mkdir(exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "ceh.sqlite"


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


SCHEMA = """
CREATE TABLE IF NOT EXISTS brands (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  niche TEXT DEFAULT '',
  audience TEXT DEFAULT '',
  tone TEXT DEFAULT 'живой, конкретный, без канцелярита',
  formality TEXT DEFAULT 'на ты',
  emoji_policy TEXT DEFAULT 'без эмодзи',
  banned_phrases TEXT DEFAULT 'в современном мире\nдавайте разберёмся\nважно отметить\nпогрузимся',
  cta_style TEXT DEFAULT 'один конкретный следующий шаг, без выдуманных скидок',
  extra_rules TEXT DEFAULT '',
  primary_color TEXT DEFAULT '#1F3A34',
  accent_color TEXT DEFAULT '#E7A23A',
  logo_path TEXT DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_bases (
  id INTEGER PRIMARY KEY,
  brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_docs (
  id INTEGER PRIMARY KEY,
  base_id INTEGER NOT NULL REFERENCES knowledge_bases(id) ON DELETE CASCADE,
  brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  source TEXT DEFAULT '',
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refs (
  id INTEGER PRIMARY KEY,
  brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  locator TEXT DEFAULT '',
  body TEXT DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
  id INTEGER PRIMARY KEY,
  brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_items (
  id INTEGER PRIMARY KEY,
  plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
  brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
  planned_on TEXT DEFAULT '',
  topic TEXT NOT NULL,
  format TEXT NOT NULL DEFAULT 'post',
  platform TEXT DEFAULT '',
  rubric TEXT DEFAULT '',
  notes TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'planned'
);

CREATE TABLE IF NOT EXISTS pieces (
  id INTEGER PRIMARY KEY,
  brand_id INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
  plan_item_id INTEGER REFERENCES plan_items(id) ON DELETE SET NULL,
  kind TEXT NOT NULL,
  platform TEXT DEFAULT '',
  topic TEXT NOT NULL,
  title TEXT DEFAULT '',
  body TEXT DEFAULT '',
  script_json TEXT DEFAULT '{}',
  internal_note TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'draft',
  video_path TEXT DEFAULT '',
  approved_at TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exports (
  id INTEGER PRIMARY KEY,
  piece_id INTEGER NOT NULL REFERENCES pieces(id) ON DELETE CASCADE,
  target TEXT NOT NULL,
  ok INTEGER NOT NULL,
  detail TEXT DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def init_db() -> None:
    with session() as conn:
        conn.executescript(SCHEMA)
        if os.environ.get("CEH_SEED", "1") == "1":
            count = conn.execute("SELECT COUNT(*) AS n FROM brands").fetchone()["n"]
            if count == 0:
                _seed(conn)


def _seed(conn: sqlite3.Connection) -> None:
    created = now()
    cur = conn.execute(
        """
        INSERT INTO brands (
          name, niche, audience, tone, formality, emoji_policy, banned_phrases,
          cta_style, extra_rules, primary_color, accent_color, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "Северная керамика",
            "гончарная студия и мастер-классы",
            "новички 25–40 лет, которые хотят руками сделать первую чашку, а не слушать лекцию",
            "тёплый, прямой, как мастер в мастерской. Короткие фразы. Без восторгов.",
            "на вы",
            "без эмодзи",
            "в современном мире\nдавайте разберёмся\nважно отметить\nпогрузимся\nуникальный опыт",
            "один конкретный шаг: написать в сообщения или записаться на ближайшую дату, если она есть в базе",
            "Не выдумывай цены, даты набора и места. Если факта нет в базе — так и напиши, что уточняется в студии.",
            "#24312C",
            "#D4742A",
            created,
        ),
    )
    brand_id = cur.lastrowid
    base = conn.execute(
        "INSERT INTO knowledge_bases (brand_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
        (brand_id, "Мастерская", created),
    ).lastrowid
    docs = [
        (
            "Карточка шамота",
            "Шамотная масса студии выдерживает обжиг до 1280 °C. Её берут для посуды, которую ставят в духовку. "
            "Красная глина студии идёт на декоративные штуки и не обещается как духовкостойкая. "
            "Первый обжиг ученика студия делает сама, домой сырое изделие не отдают.",
        ),
        (
            "Мастер-класс",
            "Мастер-класс длится 2,5 часа, группа до 8 человек. С собой ничего не нужно: фартук, глина и обжиг входят. "
            "Адрес: набережная Северной верфи, дом 4. Ближайшие открытые даты в базе не указаны — их называют в сообщениях студии. "
            "Скидок «только сегодня» студия не делает.",
        ),
    ]
    for title, body in docs:
        conn.execute(
            "INSERT INTO knowledge_docs (base_id, brand_id, title, source, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (base, brand_id, title, "seed", body, created),
        )
    conn.execute(
        "INSERT INTO refs (brand_id, kind, title, locator, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            brand_id,
            "url",
            "Ориентир по тону",
            "https://example.com/severnaya",
            "Короткие абзацы. Сначала факт, потом что сделать руками. Не продавать «арт-терапию».",
            created,
        ),
    )
    plan_id = conn.execute(
        "INSERT INTO plans (brand_id, name, created_at) VALUES (?, ?, ?)",
        (brand_id, "Неделя студии", created),
    ).lastrowid
    start = date.today() + timedelta(days=1)
    rows = [
        (0, "Как выбрать глину для первого обжига", "post", "telegram", "польза", "Без обещания, что посуда сразу годится в духовку"),
        (1, "Три ошибки новичков на круге", "video", "reels", "разбор", "Крупный текст, до 30 секунд"),
        (3, "Что взять с собой на мастер-класс", "both", "vk", "анонс", "Фартук уже есть в студии"),
    ]
    for offset, topic, fmt, platform, rubric, notes in rows:
        conn.execute(
            """
            INSERT INTO plan_items (plan_id, brand_id, planned_on, topic, format, platform, rubric, notes, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned')
            """,
            (plan_id, brand_id, (start + timedelta(days=offset)).isoformat(), topic, fmt, platform, rubric, notes),
        )


def setting_map(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {row["key"]: row["value"] for row in rows}


def save_settings(conn: sqlite3.Connection, values: dict[str, str]) -> None:
    for key, value in values.items():
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value.strip()),
        )
