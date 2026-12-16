from __future__ import annotations

import zipfile
from pathlib import Path

import httpx

from app.services.textutil import ExportBlocked, ensure_exportable


class PublishError(Exception):
    pass


def piece_markdown(brand: dict, piece: dict, script: dict) -> str:
    variants = script.get("variants") or {}
    lines = [
        f"# {piece.get('title') or piece.get('topic')}",
        "",
        f"Бренд: {brand.get('name')}",
        f"Тема: {piece.get('topic')}",
        f"Тип: {'ролик 9:16' if piece.get('kind') == 'video' else 'текстовый пост'}",
        f"Площадка-ориентир: {piece.get('platform') or 'несколько'}",
        "",
        "Черновик утвержден сотрудником в Цехе. Автопубликации не было.",
        "",
    ]
    labels = {
        "telegram": "Telegram",
        "vk": "ВКонтакте",
        "reels": "Reels",
        "shorts": "Shorts",
        "tiktok": "TikTok",
    }
    for key, label in labels.items():
        text = str(variants.get(key) or "").strip()
        if text:
            lines.extend([f"## {label}", "", text, ""])
    if piece.get("kind") == "video":
        lines.append("## Кадры")
        lines.append("")
        for index, scene in enumerate(script.get("scenes") or [], start=1):
            lines.append(f"{index}. Экран: {scene.get('on_screen')}")
            lines.append(f"   Голос: {scene.get('voice')}")
        tags = " ".join(script.get("hashtags") or [])
        if tags:
            lines.extend(["", "Хештеги: " + tags])
        if piece.get("video_path"):
            lines.extend(["", "Видеофайл собран локально и лежит в пакете экспорта, если вы скачиваете zip."])
    return "\n".join(lines).strip() + "\n"


def export_zip(brand: dict, piece: dict, script: dict, destination: Path) -> Path:
    ensure_exportable(piece, "zip")
    destination.parent.mkdir(parents=True, exist_ok=True)
    markdown = piece_markdown(brand, piece, script)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("post.md", markdown)
        captions = []
        variants = script.get("variants") or {}
        for key in ("reels", "shorts", "tiktok", "telegram", "vk"):
            text = str(variants.get(key) or "").strip()
            if text:
                captions.append(f"## {key}\n\n{text}\n")
        archive.writestr("captions.md", "\n".join(captions))
        video = piece.get("video_path") or ""
        if video and Path(video).exists():
            archive.write(video, arcname="vertical.mp4")
    return destination


def export_yonote(settings: dict, brand: dict, piece: dict, script: dict) -> str:
    ensure_exportable(piece, "yonote")
    token = (settings.get("yonote_token") or "").strip()
    if not token:
        raise PublishError("Не задан API-ключ Yonote")
    base = (settings.get("yonote_base") or "https://app.yonote.ru").rstrip("/")
    payload = {
        "title": piece.get("title") or piece.get("topic") or "Черновик цеха",
        "text": piece_markdown(brand, piece, script),
        "publish": True,
    }
    collection = (settings.get("yonote_collection_id") or "").strip()
    if collection:
        payload["collectionId"] = collection
    parent = (settings.get("yonote_parent_id") or "").strip()
    if parent:
        payload["parentDocumentId"] = parent
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    errors: list[str] = []
    for path in ("/api/documents.create", "/api/v2/documents"):
        try:
            response = httpx.post(base + path, headers=headers, json=payload, timeout=40)
        except httpx.HTTPError as exc:
            raise PublishError(f"Yonote недоступен: {exc}") from exc
        if response.status_code < 400:
            data = response.json()
            doc = data.get("data") if isinstance(data.get("data"), dict) else data
            url = ""
            if isinstance(doc, dict):
                url = str(doc.get("url") or "")
                if url and url.startswith("/"):
                    url = base + url
            return url or "Документ создан в Yonote"
        errors.append(f"{path} → {response.status_code}: {response.text[:240]}")
    raise PublishError("Yonote не принял документ. " + " | ".join(errors))


def _variant(script: dict, *keys: str) -> str:
    variants = script.get("variants") or {}
    for key in keys:
        text = str(variants.get(key) or "").strip()
        if text:
            return text
    return ""


def export_telegram(settings: dict, piece: dict, script: dict) -> str:
    ensure_exportable(piece, "telegram")
    token = (settings.get("telegram_bot_token") or "").strip()
    chat = (settings.get("telegram_chat_id") or "").strip()
    if not token or not chat:
        raise PublishError("Нужны токен бота и chat_id канала")
    if piece.get("kind") == "video":
        path = Path(piece.get("video_path") or "")
        if not path.exists():
            raise ExportBlocked("Нет файла ролика")
        caption = _variant(script, "telegram", "reels", "shorts", "tiktok")[:1024]
        try:
            with path.open("rb") as handle:
                response = httpx.post(
                    f"https://api.telegram.org/bot{token}/sendVideo",
                    data={"chat_id": chat, "caption": caption, "supports_streaming": "true"},
                    files={"video": ("vertical.mp4", handle, "video/mp4")},
                    timeout=120,
                )
        except httpx.HTTPError as exc:
            raise PublishError(f"Telegram недоступен: {exc}") from exc
    else:
        text = _variant(script, piece.get("platform") or "telegram", "telegram", "vk")
        if not text:
            raise PublishError("В черновике нет текста")
        try:
            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text[:4096]},
                timeout=40,
            )
        except httpx.HTTPError as exc:
            raise PublishError(f"Telegram недоступен: {exc}") from exc
    data = response.json()
    if not data.get("ok"):
        raise PublishError(f"Telegram отклонил отправку: {str(data)[:300]}")
    message = data.get("result") or {}
    return f"Ушло в Telegram, message_id {message.get('message_id')}"


def export_vk(settings: dict, piece: dict, script: dict) -> str:
    ensure_exportable(piece, "vk")
    token = (settings.get("vk_token") or "").strip()
    owner = (settings.get("vk_owner_id") or "").strip()
    if not token or not owner:
        raise PublishError("Нужны ключ ВКонтакте и owner_id (для сообщества с минусом)")
    message = _variant(script, "vk", piece.get("platform") or "vk", "telegram")
    attachments = ""
    if piece.get("kind") == "video":
        attachments = _vk_video(token, owner, piece, message)
        message = _variant(script, "vk", "reels")[:4000]
    if not message and not attachments:
        raise PublishError("Нечего публиковать во ВКонтакте")
    data = {
        "owner_id": owner,
        "from_group": "1" if owner.startswith("-") else "0",
        "message": message,
        "access_token": token,
        "v": "5.199",
    }
    if attachments:
        data["attachments"] = attachments
    try:
        response = httpx.post("https://api.vk.com/method/wall.post", data=data, timeout=40)
    except httpx.HTTPError as exc:
        raise PublishError(f"ВКонтакте недоступен: {exc}") from exc
    body = response.json()
    if "error" in body:
        err = body["error"]
        raise PublishError(f"ВКонтакте: {err.get('error_msg') or err}")
    post_id = (body.get("response") or {}).get("post_id")
    return f"Запись на стене создана, post_id {post_id}"


def _vk_video(token: str, owner: str, piece: dict, description: str) -> str:
    path = Path(piece.get("video_path") or "")
    if not path.exists():
        raise ExportBlocked("Нет файла ролика")
    group_id = owner[1:] if owner.startswith("-") else ""
    payload = {
        "name": (piece.get("title") or piece.get("topic") or "Ролик")[:128],
        "description": description[:4500],
        "wallpost": "0",
        "access_token": token,
        "v": "5.199",
    }
    if group_id:
        payload["group_id"] = group_id
    try:
        saved = httpx.post("https://api.vk.com/method/video.save", data=payload, timeout=40).json()
    except httpx.HTTPError as exc:
        raise PublishError(f"video.save недоступен: {exc}") from exc
    if "error" in saved:
        raise PublishError(f"video.save: {saved['error'].get('error_msg') or saved['error']}")
    info = saved.get("response") or {}
    upload_url = info.get("upload_url")
    if not upload_url:
        raise PublishError("ВКонтакте не дал адрес загрузки видео")
    try:
        with path.open("rb") as handle:
            uploaded = httpx.post(upload_url, files={"video_file": handle}, timeout=180)
        uploaded.raise_for_status()
    except httpx.HTTPError as exc:
        raise PublishError(f"Файл ролика не загрузился: {exc}") from exc
    owner_id = info.get("owner_id")
    video_id = info.get("video_id")
    if owner_id is None or video_id is None:
        raise PublishError("ВКонтакте не вернул идентификатор видео")
    return f"video{owner_id}_{video_id}"
