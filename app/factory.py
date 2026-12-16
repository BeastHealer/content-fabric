from __future__ import annotations

import json
from typing import Any

from app.db import now
from app.services.llm import generate
from app.services.textutil import retrieve


def as_dict(row) -> dict:
    return dict(row) if row is not None else {}


def load_script(piece: dict) -> dict:
    try:
        data = json.loads(piece.get("script_json") or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("variants", {})
    data.setdefault("scenes", [])
    data.setdefault("hashtags", [])
    data.setdefault("sources", [])
    return data


def gather_context(conn, brand_id: int, topic: str, notes: str) -> tuple[list[dict], list[dict]]:
    docs = conn.execute(
        """
        SELECT d.title, d.body, d.source
        FROM knowledge_docs d
        JOIN knowledge_bases b ON b.id = d.base_id
        WHERE d.brand_id = ? AND b.enabled = 1
        ORDER BY d.id
        """,
        (brand_id,),
    ).fetchall()
    refs = conn.execute(
        "SELECT title, body AS body, kind AS source FROM refs WHERE brand_id = ? ORDER BY id",
        (brand_id,),
    ).fetchall()
    query = " ".join(part for part in (topic, notes) if part)
    facts = retrieve([dict(row) for row in docs], query)
    references = retrieve([dict(row) for row in refs], query, limit=3, budget=1200)
    return facts, references


def _body_for(kind: str, platform: str, draft: dict) -> str:
    variants = draft["variants"]
    if kind == "video":
        return "\n\n".join(scene["voice"] for scene in draft["scenes"] if scene.get("voice")).strip()
    for key in (platform, "telegram", "vk"):
        if key in variants and variants[key].strip():
            return variants[key].strip()
    return next((text for text in variants.values() if text.strip()), "")


def insert_piece(conn, brand: dict, settings: dict, topic: str, kind: str, platform: str, notes: str, plan_item_id: int | None) -> int:
    facts, references = gather_context(conn, brand["id"], topic, notes)
    draft = generate(settings, brand, topic, kind, platform, notes, facts, references)
    script: dict[str, Any] = {
        "variants": draft["variants"],
        "scenes": draft["scenes"],
        "hook": draft["hook"],
        "cta": draft["cta"],
        "hashtags": draft["hashtags"],
        "provider": draft["provider"],
        "sources": [{"title": item["title"], "excerpt": item["excerpt"]} for item in facts + references],
    }
    stamp = now()
    cur = conn.execute(
        """
        INSERT INTO pieces (
          brand_id, plan_item_id, kind, platform, topic, title, body, script_json,
          status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)
        """,
        (
            brand["id"],
            plan_item_id,
            kind,
            platform,
            topic,
            draft["title"],
            _body_for(kind, platform, draft),
            json.dumps(script, ensure_ascii=False),
            stamp,
            stamp,
        ),
    )
    return int(cur.lastrowid)


def build_from_request(conn, brand: dict, settings: dict, topic: str, kind: str, platform: str, notes: str, plan_item_id: int | None) -> list[int]:
    kinds = ["post", "video"] if kind == "both" else [kind if kind in {"post", "video"} else "post"]
    ids = [insert_piece(conn, brand, settings, topic, item_kind, platform, notes, plan_item_id) for item_kind in kinds]
    if plan_item_id:
        conn.execute("UPDATE plan_items SET status = 'drafted' WHERE id = ?", (plan_item_id,))
    return ids
