from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

from app.services.textutil import clip, parse_json_object


class LLMError(Exception):
    pass


SYSTEM = """Ты редактор контент-цеха. Пишешь черновики, которые человек ещё проверит и поправит.
Опирайся только на переданные факты из базы знаний и референсов. Не выдумывай цены, скидки, даты, адреса, отзывы и цифры.
Если факта нет — не заполняй его правдоподобной выдумкой.
Пиши по-русски, в заданном тоне. Не используй запрещённые формулировки.
Верни только один JSON-объект без пояснений и без markdown.
Схема:
{
  "title": "короткий внутренний заголовок",
  "variants": {
    "telegram": "пост с абзацами",
    "vk": "пост чуть подробнее",
    "reels": "короткая подпись",
    "shorts": "короткая подпись",
    "tiktok": "короткая подпись"
  },
  "hook": "первая фраза ролика",
  "scenes": [
    {"on_screen": "до 8 слов", "voice": "одна короткая фраза для озвучки"}
  ],
  "cta": "последняя фраза",
  "hashtags": ["#пример"]
}
Для поста заполни variants. Для ролика сделай 4 или 5 кадров: hook уже в первом кадре, cta в последнем.
Подписи reels, shorts и tiktok — до 220 знаков, их можно различаться по первой фразе.
"""


def _you(formality: str) -> str:
    return "вы" if "вы" in (formality or "").casefold() else "ты"


def _cta(audience: str, formality: str) -> str:
    if _you(formality) == "вы":
        return "Напишите в сообщения, какая задача стоит сейчас — в студии ответят по делу."
    who = clip(audience, 60) if audience else "вам"
    return f"Напиши, что для тебя сейчас важнее. Ответ придёт человеку, а не в пустоту. Ориентир аудитории: {who}."


def local_generate(brand: dict, topic: str, kind: str, notes: str, facts: list[dict], references: list[dict]) -> dict:
    you = _you(brand.get("formality") or "")
    fact = facts[0]["excerpt"] if facts else ""
    fact_line = f"По базе «{facts[0]['title']}»: {clip(fact, 280)}" if fact else "В подключённых базах нет фрагмента по этой теме, поэтому без цифр и частных обещаний."
    ref = ""
    if references:
        ref = f"Референс «{references[0]['title']}»: {clip(references[0]['excerpt'], 180)}"
    cta = _cta(brand.get("audience") or "", brand.get("formality") or "")
    note = f"\n\nПометка из плана: {clip(notes, 180)}" if notes else ""
    if you == "вы":
        lead = f"{topic}\n\nКоротко и по делу, без обещаний, которых нет в базе."
        ask = "Если нужно, поправьте формулировку под свою площадку перед выходом."
    else:
        lead = f"{topic}\n\nКоротко и по делу, без обещаний, которых нет в базе."
        ask = "Если нужно, поправь формулировку под свою площадку перед выходом."
    telegram = f"{lead}\n\n{fact_line}{note}\n\n{cta}"
    vk = (
        f"{topic}\n\n"
        f"{fact_line}\n\n"
        f"Что из этого следует: берите из текста только то, что можно проверить по базе, и не дописывайте «обычно так и бывает».\n"
        f"{ref + chr(10) + chr(10) if ref else ''}"
        f"{cta}\n\n{ask}"
    )
    caption = clip(f"{topic}. {clip(fact, 140) if fact else 'Без лишних обещаний.'} {cta}", 220)
    scenes = [
        {"on_screen": clip(topic, 42), "voice": clip(topic, 90)},
        {"on_screen": "Факт из базы", "voice": clip(fact_line, 160)},
        {"on_screen": "Без домыслов", "voice": "Если цифры нет в базе, в ролик её не ставим."},
        {"on_screen": "Что сделать", "voice": clip(cta, 140)},
    ]
    if notes:
        scenes.insert(2, {"on_screen": "Из плана", "voice": clip(notes, 140)})
    return {
        "title": clip(topic, 80),
        "variants": {
            "telegram": telegram.strip(),
            "vk": vk.strip(),
            "reels": caption,
            "shorts": caption,
            "tiktok": caption,
        },
        "hook": clip(topic, 90),
        "scenes": scenes[:5],
        "cta": cta,
        "hashtags": ["#контентцех"],
        "provider": "local",
        "kind": kind,
    }


def _prompt(brand: dict, topic: str, kind: str, platform: str, notes: str, facts: list[dict], references: list[dict]) -> str:
    fact_block = "\n".join(f"- {item['title']}: {item['excerpt']}" for item in facts) or "Фактов нет."
    ref_block = "\n".join(f"- {item['title']}: {item['excerpt']}" for item in references) or "Референсов нет."
    return (
        f"Бренд: {brand.get('name')}\n"
        f"Ниша: {brand.get('niche')}\n"
        f"Аудитория: {brand.get('audience')}\n"
        f"Тон: {brand.get('tone')}\n"
        f"Обращение: {brand.get('formality')}\n"
        f"Эмодзи: {brand.get('emoji_policy')}\n"
        f"Запрещённые формулировки:\n{brand.get('banned_phrases')}\n"
        f"Как звать к действию: {brand.get('cta_style')}\n"
        f"Дополнительные правила:\n{brand.get('extra_rules') or 'нет'}\n\n"
        f"Задача: {kind}. Площадка-ориентир: {platform or 'несколько'}.\n"
        f"Тема: {topic}\n"
        f"Заметки плана: {notes or 'нет'}\n\n"
        f"База знаний:\n{fact_block}\n\n"
        f"Референсы:\n{ref_block}\n"
    )


def _chat(url: str, headers: dict, payload: dict, verify: bool = True) -> str:
    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=90, verify=verify)
    except httpx.HTTPError as exc:
        raise LLMError(f"Сеть до модели не дошла: {exc}") from exc
    if response.status_code >= 400:
        raise LLMError(f"Модель ответила {response.status_code}: {response.text[:400]}")
    data = response.json()
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("В ответе модели нет текста") from exc


def _gigachat_token(auth_key: str, scope: str, verify: bool) -> str:
    try:
        response = httpx.post(
            "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
            headers={
                "Authorization": f"Basic {auth_key}",
                "RqUID": str(uuid.uuid4()),
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            data={"scope": scope or "GIGACHAT_API_PERS"},
            timeout=30,
            verify=verify,
        )
    except httpx.HTTPError as exc:
        raise LLMError(f"GigaChat OAuth недоступен: {exc}") from exc
    if response.status_code >= 400:
        raise LLMError(f"GigaChat OAuth {response.status_code}: {response.text[:300]}")
    token = response.json().get("access_token")
    if not token:
        raise LLMError("GigaChat не выдал токен")
    return token


def remote_generate(settings: dict, brand: dict, topic: str, kind: str, platform: str, notes: str, facts: list[dict], references: list[dict]) -> dict:
    provider = settings.get("llm_provider") or "local"
    prompt = _prompt(brand, topic, kind, platform, notes, facts, references)
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
    if provider == "gigachat":
        key = settings.get("gigachat_auth_key") or ""
        if not key:
            raise LLMError("Не задан ключ авторизации GigaChat")
        verify = (settings.get("gigachat_verify_ssl") or "").strip() in {"1", "true", "yes"}
        token = _gigachat_token(key, settings.get("gigachat_scope") or "GIGACHAT_API_PERS", verify)
        content = _chat(
            "https://api.giga.chat/v1/chat/completions",
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            {
                "model": settings.get("gigachat_model") or "GigaChat",
                "messages": messages,
                "temperature": 0.6,
                "max_tokens": 1800,
                "stream": False,
            },
            verify=verify,
        )
    elif provider == "yandex":
        folder = settings.get("yandex_folder_id") or ""
        api_key = settings.get("yandex_api_key") or ""
        if not folder or not api_key:
            raise LLMError("Для YandexGPT нужны идентификатор каталога и API-ключ")
        model = settings.get("yandex_model") or "yandexgpt-5-lite"
        content = _chat(
            "https://ai.api.cloud.yandex.net/v1/chat/completions",
            {
                "Authorization": f"Api-Key {api_key}",
                "OpenAI-Project": folder,
                "Content-Type": "application/json",
            },
            {"model": f"gpt://{folder}/{model}", "messages": messages, "temperature": 0.6, "max_tokens": 1800},
        )
    elif provider == "openai":
        base = (settings.get("openai_base_url") or "http://127.0.0.1:11434/v1").rstrip("/")
        model = settings.get("openai_model") or "qwen2.5:7b"
        headers = {"Content-Type": "application/json"}
        if settings.get("openai_api_key"):
            headers["Authorization"] = f"Bearer {settings['openai_api_key']}"
        content = _chat(
            f"{base}/chat/completions",
            headers,
            {"model": model, "messages": messages, "temperature": 0.6, "max_tokens": 1800},
        )
    else:
        raise LLMError(f"Неизвестный провайдер: {provider}")
    try:
        data = parse_json_object(content)
    except (json.JSONDecodeError, ValueError) as exc:
        raise LLMError(f"Ответ модели не разобрался как JSON: {exc}") from exc
    data["provider"] = provider
    data["kind"] = kind
    return normalize_draft(data, topic, kind)


def normalize_draft(data: dict, topic: str, kind: str) -> dict:
    variants = data.get("variants") if isinstance(data.get("variants"), dict) else {}
    clean = {key: str(variants.get(key) or "").strip() for key in ("telegram", "vk", "reels", "shorts", "tiktok")}
    scenes_in = data.get("scenes") if isinstance(data.get("scenes"), list) else []
    scenes = []
    for scene in scenes_in[:8]:
        if not isinstance(scene, dict):
            continue
        screen = str(scene.get("on_screen") or "").strip()
        voice = str(scene.get("voice") or "").strip()
        if screen or voice:
            scenes.append({"on_screen": screen or voice, "voice": voice or screen})
    hashtags = data.get("hashtags") if isinstance(data.get("hashtags"), list) else []
    hashtags = [str(tag).strip() for tag in hashtags if str(tag).strip()][:8]
    title = str(data.get("title") or topic).strip() or topic
    if kind == "video" and len(scenes) < 3:
        scenes = [
            {"on_screen": clip(topic, 42), "voice": str(data.get("hook") or topic)},
            {"on_screen": "Суть", "voice": clean["telegram"] or clean["vk"] or topic},
            {"on_screen": "Дальше", "voice": str(data.get("cta") or "Напишите, если нужна деталь.")},
        ]
    hook = str(data.get("hook") or (scenes[0]["voice"] if scenes else topic)).strip()
    return {
        "title": title[:140],
        "variants": clean,
        "hook": hook,
        "scenes": scenes,
        "cta": str(data.get("cta") or "").strip(),
        "hashtags": hashtags,
        "provider": data.get("provider") or "local",
        "kind": kind,
    }


def generate(settings: dict, brand: dict, topic: str, kind: str, platform: str, notes: str, facts: list[dict], references: list[dict]) -> dict[str, Any]:
    provider = (settings.get("llm_provider") or "local").strip() or "local"
    if provider == "local":
        draft = local_generate(brand, topic, kind, notes, facts, references)
        return normalize_draft(draft, topic, kind)
    return remote_generate(settings, brand, topic, kind, platform, notes, facts, references)
