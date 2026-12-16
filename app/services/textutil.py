from __future__ import annotations

import json
import re
from typing import Iterable


_WORD = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9-]{4,}")


def clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]).rstrip(".,;:") + "…"


def chunks(text: str, size: int = 700) -> list[str]:
    parts = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    if not parts:
        parts = [text.strip()] if text and text.strip() else []
    out: list[str] = []
    buf = ""
    for part in parts:
        if len(buf) + len(part) + 2 <= size:
            buf = (buf + "\n\n" + part).strip()
        else:
            if buf:
                out.append(buf)
            if len(part) <= size:
                buf = part
            else:
                for i in range(0, len(part), size):
                    out.append(part[i : i + size])
                buf = ""
    if buf:
        out.append(buf)
    return out


def _tokens(text: str) -> set[str]:
    return {m.group(0).casefold() for m in _WORD.finditer(text or "")}


def _overlap(query: set[str], text: str) -> int:
    if not query:
        return 1
    tokens = _tokens(text)
    score = len(query & tokens)
    if score:
        return score
    for left in query:
        if len(left) < 4:
            continue
        stem = left[:5]
        if any(token.startswith(stem) or stem.startswith(token[:5]) for token in tokens if len(token) >= 4):
            score += 1
    return score


def retrieve(docs: Iterable[dict], query: str, limit: int = 4, budget: int = 2500) -> list[dict]:
    q = _tokens(query)
    scored: list[tuple[int, dict]] = []
    docs = list(docs)
    for doc in docs:
        for chunk in chunks(doc.get("body") or ""):
            overlap = _overlap(q, chunk)
            if overlap <= 0:
                continue
            scored.append((overlap, {"title": doc.get("title") or "Фрагмент", "excerpt": chunk, "source": doc.get("source") or ""}))
    scored.sort(key=lambda item: item[0], reverse=True)
    picked: list[dict] = []
    used = 0
    for _, item in scored:
        if len(picked) >= limit or used >= budget:
            break
        excerpt = clip(item["excerpt"], min(700, budget - used))
        if not excerpt:
            continue
        picked.append({**item, "excerpt": excerpt})
        used += len(excerpt)
    return picked


def parse_json_object(text: str) -> dict:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Модель не вернула JSON")
    data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("Ожидался JSON-объект")
    return data


def banned_list(raw: str) -> list[str]:
    return [line.strip() for line in (raw or "").splitlines() if line.strip()]


PLATFORM_LIMITS = {
    "telegram": 1200,
    "vk": 1500,
    "reels": 300,
    "shorts": 300,
    "tiktok": 300,
}


def quality_report(brand: dict, piece: dict, script: dict) -> list[str]:
    warnings: list[str] = []
    phrases = banned_list(brand.get("banned_phrases") or "")
    blobs = [piece.get("title") or "", piece.get("body") or ""]
    variants = script.get("variants") or {}
    if isinstance(variants, dict):
        blobs.extend(str(v) for v in variants.values())
    for scene in script.get("scenes") or []:
        if isinstance(scene, dict):
            blobs.append(str(scene.get("on_screen") or ""))
            blobs.append(str(scene.get("voice") or ""))
    haystack = "\n".join(blobs).casefold()
    for phrase in phrases:
        if phrase.casefold() in haystack:
            warnings.append(f"Есть запрещённая формулировка: «{phrase}»")
    if piece.get("kind") == "post":
        for key, limit in PLATFORM_LIMITS.items():
            text = str(variants.get(key) or "")
            if text and len(text) > limit:
                warnings.append(f"{key}: {len(text)} знаков при ориентире {limit}")
        if not any(str(variants.get(k) or "").strip() for k in ("telegram", "vk")):
            warnings.append("Нет текста ни для Telegram, ни для ВКонтакте")
    else:
        scenes = [s for s in (script.get("scenes") or []) if isinstance(s, dict) and (s.get("voice") or s.get("on_screen"))]
        if len(scenes) < 3:
            warnings.append("В ролике меньше трёх кадров — для Shorts/Reels/TikTok этого мало")
        if len(scenes) > 8:
            warnings.append("Больше восьми кадров: ролик раздуется и его будет тяжело смотреть")
        for index, scene in enumerate(scenes, start=1):
            if len(str(scene.get("on_screen") or "")) > 80:
                warnings.append(f"Кадр {index}: текст на экране длиннее 80 знаков, на телефоне не прочитается")
    return warnings


class ExportBlocked(Exception):
    pass


def ensure_exportable(piece: dict, target: str) -> None:
    if piece.get("status") != "approved":
        raise ExportBlocked("Черновик не утвержден. Цех сам ничего не публикует.")
    if target in {"telegram", "vk"} and piece.get("kind") == "video" and not (piece.get("video_path") or "").strip():
        raise ExportBlocked("Нет файла ролика. Соберите видео и утвердите его отдельно.")
