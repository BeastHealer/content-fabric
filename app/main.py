from __future__ import annotations

import base64
import json
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.db import data_dir, init_db, now, save_settings, session, setting_map
from app.factory import as_dict, build_from_request, load_script
from app.services.ingest import IngestError, extract_file, fetch_url, parse_plan_table
from app.services.llm import LLMError
from app.services.publish import PublishError, export_telegram, export_vk, export_yonote, export_zip
from app.services.textutil import ExportBlocked, quality_report
from app.services.video import VideoError, render_vertical

BASE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Цех", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

DEMO = os.environ.get("CEH_DEMO", "").strip().lower() in {"1", "true", "yes"}
DEMO_BLOCKED = "В демоверсии — недоступно"
templates.env.globals["demo"] = DEMO
SECRET_SETTING_KEYS = {
    "gigachat_auth_key",
    "yandex_api_key",
    "openai_api_key",
    "yonote_token",
    "telegram_bot_token",
    "vk_token",
}


def _password_ok(request: Request) -> bool:
    if DEMO:
        return True
    password = os.environ.get("CEH_PASSWORD", "").strip()
    if not password:
        return True
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header.split(" ", 1)[1].strip()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    user, _, given = decoded.partition(":")
    expected_user = os.environ.get("CEH_USER", "ceh")
    return secrets.compare_digest(user, expected_user) and secrets.compare_digest(given, password)


def _safe_back(request: Request) -> str:
    path = urlparse(request.headers.get("referer") or "/").path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return "/"
    return path


@app.middleware("http")
async def access_gate(request: Request, call_next):
    if DEMO:
        mutating = request.method not in {"GET", "HEAD", "OPTIONS"}
        packing = request.method == "GET" and request.url.path.endswith("/package")
        if mutating or packing:
            return _go(_safe_back(request), error=DEMO_BLOCKED)
    if request.url.path == "/health" or _password_ok(request):
        return await call_next(request)
    return Response("Нужен пароль", status_code=401, headers={"WWW-Authenticate": 'Basic realm="Ceh"'})


@app.get("/health")
def health():
    return {"ok": True}

ALLOWED_SUFFIXES = {".txt", ".md", ".csv", ".pdf", ".docx", ".xlsx", ".png", ".jpg", ".jpeg", ".webp"}
PLATFORMS = ("telegram", "vk", "reels", "shorts", "tiktok")


def _go(url: str, **params: str) -> RedirectResponse:
    clean = {key: value for key, value in params.items() if value}
    if not clean:
        return RedirectResponse(url, status_code=303)
    query = "&".join(f"{key}={quote(value)}" for key, value in clean.items())
    glue = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{glue}{query}", status_code=303)


def _brand(conn, brand_id: int) -> dict:
    row = conn.execute("SELECT * FROM brands WHERE id = ?", (brand_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Бренд не найден")
    return dict(row)


def _piece(conn, piece_id: int) -> dict:
    row = conn.execute("SELECT * FROM pieces WHERE id = ?", (piece_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Черновик не найден")
    return dict(row)


def _store(upload: UploadFile, folder: str) -> Path:
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise IngestError("Файл такого типа цех не принимает")
    destination = data_dir() / folder / f"{uuid.uuid4().hex}{suffix}"
    destination.write_bytes(upload.file.read())
    if destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise IngestError("Файл пустой")
    return destination


def _script_from_form(form, previous: dict) -> dict:
    variants = {key: str(form.get(key) or "").strip() for key in PLATFORMS}
    screens = form.getlist("scene_screen")
    voices = form.getlist("scene_voice")
    scenes = []
    for screen, voice in zip(screens, voices):
        screen = str(screen).strip()
        voice = str(voice).strip()
        if screen or voice:
            scenes.append({"on_screen": screen or voice, "voice": voice or screen})
    if not scenes:
        scenes = previous.get("scenes") or []
    tags = str(form.get("hashtags") or "").replace(",", " ").split()
    script = dict(previous)
    script["variants"] = variants
    script["scenes"] = scenes
    script["hashtags"] = tags[:8]
    return script


def _apply_editor(conn, piece: dict, form, status: str) -> dict:
    previous = load_script(piece)
    script = _script_from_form(form, previous)
    title = str(form.get("title") or piece["topic"]).strip()[:140]
    note = str(form.get("internal_note") or "").strip()[:2000]
    if piece["kind"] == "video":
        body = "\n\n".join(scene["voice"] for scene in script["scenes"]).strip()
    else:
        body = script["variants"].get(piece.get("platform") or "telegram") or script["variants"].get("telegram") or script["variants"].get("vk") or ""
    approved_at = now() if status == "approved" else ""
    video_path = piece.get("video_path") or ""
    conn.execute(
        """
        UPDATE pieces
        SET title = ?, body = ?, script_json = ?, internal_note = ?, status = ?, approved_at = ?, video_path = ?, updated_at = ?
        WHERE id = ?
        """,
        (title, body, json.dumps(script, ensure_ascii=False), note, status, approved_at, video_path, now(), piece["id"]),
    )
    updated = _piece(conn, piece["id"])
    return updated


@app.get("/")
def home(request: Request):
    with session() as conn:
        brands = [dict(row) for row in conn.execute("SELECT * FROM brands ORDER BY id")]
        drafts = [dict(row) for row in conn.execute("SELECT * FROM pieces WHERE status = 'draft' ORDER BY updated_at DESC LIMIT 30")]
        approved = [dict(row) for row in conn.execute("SELECT * FROM pieces WHERE status = 'approved' ORDER BY approved_at DESC LIMIT 30")]
        names = {row["id"]: row["name"] for row in brands}
    return templates.TemplateResponse(
        request,
        "home.html",
        {"brands": brands, "drafts": drafts, "approved": approved, "names": names, "msg": request.query_params.get("msg"), "error": request.query_params.get("error")},
    )


@app.post("/brands")
def create_brand(name: str = Form(...), niche: str = Form(""), audience: str = Form("")):
    title = name.strip()
    if not title:
        return _go("/", error="Нужно имя бренда")
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO brands (name, niche, audience, created_at) VALUES (?, ?, ?, ?)",
            (title[:120], niche.strip(), audience.strip(), now()),
        )
        brand_id = cur.lastrowid
        conn.execute(
            "INSERT INTO knowledge_bases (brand_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
            (brand_id, "Основная база", now()),
        )
    return _go(f"/brands/{brand_id}", msg="Бренд создан. Задайте стиль и подключите базу.")


@app.get("/brands/{brand_id}")
def brand_page(request: Request, brand_id: int):
    with session() as conn:
        brand = _brand(conn, brand_id)
        bases = [dict(row) for row in conn.execute("SELECT * FROM knowledge_bases WHERE brand_id = ? ORDER BY id", (brand_id,))]
        docs = [dict(row) for row in conn.execute("SELECT * FROM knowledge_docs WHERE brand_id = ? ORDER BY id DESC", (brand_id,))]
        refs = [dict(row) for row in conn.execute("SELECT * FROM refs WHERE brand_id = ? ORDER BY id DESC", (brand_id,))]
        plans = [dict(row) for row in conn.execute("SELECT * FROM plans WHERE brand_id = ? ORDER BY id DESC", (brand_id,))]
        items = [dict(row) for row in conn.execute("SELECT * FROM plan_items WHERE brand_id = ? ORDER BY planned_on, id", (brand_id,))]
        pieces = [dict(row) for row in conn.execute("SELECT * FROM pieces WHERE brand_id = ? ORDER BY id DESC", (brand_id,))]
    return templates.TemplateResponse(
        request,
        "brand.html",
        {
            "brand": brand,
            "bases": bases,
            "docs": docs,
            "refs": refs,
            "plans": plans,
            "items": items,
            "pieces": pieces,
            "msg": request.query_params.get("msg"),
            "error": request.query_params.get("error"),
        },
    )


@app.post("/brands/{brand_id}/style")
def save_style(
    brand_id: int,
    niche: str = Form(""),
    audience: str = Form(""),
    tone: str = Form(""),
    formality: str = Form("на ты"),
    emoji_policy: str = Form(""),
    banned_phrases: str = Form(""),
    cta_style: str = Form(""),
    extra_rules: str = Form(""),
    primary_color: str = Form("#24312C"),
    accent_color: str = Form("#D4742A"),
    logo: UploadFile | None = File(None),
):
    with session() as conn:
        brand = _brand(conn, brand_id)
        logo_path = brand.get("logo_path") or ""
        if logo and logo.filename:
            try:
                stored = _store(logo, "uploads")
            except IngestError as exc:
                return _go(f"/brands/{brand_id}", error=str(exc))
            if stored.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                stored.unlink(missing_ok=True)
                return _go(f"/brands/{brand_id}", error="Логотип нужен картинкой png, jpg или webp")
            logo_path = str(stored)
        conn.execute(
            """
            UPDATE brands SET niche=?, audience=?, tone=?, formality=?, emoji_policy=?, banned_phrases=?,
            cta_style=?, extra_rules=?, primary_color=?, accent_color=?, logo_path=? WHERE id=?
            """,
            (niche.strip(), audience.strip(), tone.strip(), formality.strip(), emoji_policy.strip(), banned_phrases.strip(), cta_style.strip(), extra_rules.strip(), primary_color.strip()[:7], accent_color.strip()[:7], logo_path, brand_id),
        )
    return _go(f"/brands/{brand_id}", msg="Стиль сохранён. Новые черновики пойдут уже с ним.")


@app.post("/brands/{brand_id}/bases")
def add_base(brand_id: int, name: str = Form(...)):
    title = name.strip()
    if not title:
        return _go(f"/brands/{brand_id}", error="У базы нужно имя")
    with session() as conn:
        _brand(conn, brand_id)
        conn.execute(
            "INSERT INTO knowledge_bases (brand_id, name, enabled, created_at) VALUES (?, ?, 1, ?)",
            (brand_id, title[:80], now()),
        )
    return _go(f"/brands/{brand_id}#knowledge", msg="База подключена")


@app.post("/brands/{brand_id}/bases/{base_id}/toggle")
def toggle_base(brand_id: int, base_id: int):
    with session() as conn:
        row = conn.execute("SELECT enabled FROM knowledge_bases WHERE id = ? AND brand_id = ?", (base_id, brand_id)).fetchone()
        if row is None:
            raise HTTPException(404)
        conn.execute("UPDATE knowledge_bases SET enabled = ? WHERE id = ?", (0 if row["enabled"] else 1, base_id))
    return _go(f"/brands/{brand_id}#knowledge", msg="База обновлена. В генерацию попадают только включённые.")


@app.post("/brands/{brand_id}/knowledge")
def add_knowledge(
    brand_id: int,
    base_id: int = Form(...),
    title: str = Form(""),
    text: str = Form(""),
    file: UploadFile | None = File(None),
):
    try:
        body = text.strip()
        source = "вставка"
        doc_title = title.strip()
        if file and file.filename:
            stored = _store(file, "uploads")
            extracted = extract_file(stored).strip()
            body = (body + "\n\n" + extracted).strip() if body else extracted
            source = file.filename
            doc_title = doc_title or Path(file.filename).stem
        if not body:
            raise IngestError("Нет текста: вставьте его или приложите файл, из которого он читается")
        doc_title = doc_title or "Документ"
    except IngestError as exc:
        return _go(f"/brands/{brand_id}#knowledge", error=str(exc))
    with session() as conn:
        _brand(conn, brand_id)
        owned = conn.execute("SELECT id FROM knowledge_bases WHERE id = ? AND brand_id = ?", (base_id, brand_id)).fetchone()
        if owned is None:
            return _go(f"/brands/{brand_id}#knowledge", error="База не найдена")
        conn.execute(
            "INSERT INTO knowledge_docs (base_id, brand_id, title, source, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (base_id, brand_id, doc_title[:160], source[:200], body[:80_000], now()),
        )
    return _go(f"/brands/{brand_id}#knowledge", msg="Документ лёг в базу")


@app.post("/knowledge/{doc_id}/delete")
def delete_doc(doc_id: int):
    with session() as conn:
        row = conn.execute("SELECT brand_id FROM knowledge_docs WHERE id = ?", (doc_id,)).fetchone()
        if row is None:
            raise HTTPException(404)
        conn.execute("DELETE FROM knowledge_docs WHERE id = ?", (doc_id,))
    return _go(f"/brands/{row['brand_id']}#knowledge", msg="Документ убран из базы")


@app.post("/brands/{brand_id}/references")
def add_reference(
    brand_id: int,
    title: str = Form(""),
    url: str = Form(""),
    note: str = Form(""),
    file: UploadFile | None = File(None),
):
    try:
        body = note.strip()
        locator = ""
        kind = "note"
        ref_title = title.strip()
        if url.strip():
            fetched = fetch_url(url.strip())
            body = (fetched + ("\n\n" + body if body else "")).strip()
            locator = url.strip()
            kind = "url"
            ref_title = ref_title or url.strip()[:80]
        if file and file.filename:
            stored = _store(file, "uploads")
            extracted = extract_file(stored).strip()
            body = (body + "\n\n" + extracted).strip() if body else extracted
            locator = locator or str(stored)
            kind = "file" if kind == "note" else kind
            ref_title = ref_title or Path(file.filename).stem
        if len(body) < 10:
            raise IngestError("Референс пустой. Дайте ссылку, файл или хотя бы пару фраз, что в нём важно.")
        ref_title = ref_title or "Референс"
    except IngestError as exc:
        return _go(f"/brands/{brand_id}#references", error=str(exc))
    with session() as conn:
        _brand(conn, brand_id)
        conn.execute(
            "INSERT INTO refs (brand_id, kind, title, locator, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (brand_id, kind, ref_title[:160], locator[:500], body[:80_000], now()),
        )
    return _go(f"/brands/{brand_id}#references", msg="Референс добавлен и попадёт в следующие черновики")


@app.post("/references/{ref_id}/delete")
def delete_ref(ref_id: int):
    with session() as conn:
        row = conn.execute("SELECT brand_id FROM refs WHERE id = ?", (ref_id,)).fetchone()
        if row is None:
            raise HTTPException(404)
        conn.execute("DELETE FROM refs WHERE id = ?", (ref_id,))
    return _go(f"/brands/{row['brand_id']}#references", msg="Референс удалён")


@app.post("/brands/{brand_id}/plans/import")
def import_plan(brand_id: int, name: str = Form(""), file: UploadFile = File(...)):
    try:
        payload = file.file.read()
        items = parse_plan_table(file.filename or "plan.csv", payload)
    except IngestError as exc:
        return _go(f"/brands/{brand_id}#plan", error=str(exc))
    with session() as conn:
        _brand(conn, brand_id)
        plan_name = name.strip() or f"Импорт {Path(file.filename or 'план').stem}"
        plan_id = conn.execute(
            "INSERT INTO plans (brand_id, name, created_at) VALUES (?, ?, ?)",
            (brand_id, plan_name[:120], now()),
        ).lastrowid
        for item in items:
            conn.execute(
                """
                INSERT INTO plan_items (plan_id, brand_id, planned_on, topic, format, platform, rubric, notes, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned')
                """,
                (plan_id, brand_id, item["planned_on"], item["topic"], item["format"], item["platform"], item["rubric"], item["notes"]),
            )
    return _go(f"/brands/{brand_id}#plan", msg=f"В календарь добавлено строк: {len(items)}")


@app.post("/brands/{brand_id}/plans/items")
def add_plan_item(
    brand_id: int,
    plan_id: int = Form(...),
    planned_on: str = Form(""),
    topic: str = Form(...),
    format: str = Form("post"),
    platform: str = Form(""),
    rubric: str = Form(""),
    notes: str = Form(""),
):
    title = topic.strip()
    if not title:
        return _go(f"/brands/{brand_id}#plan", error="У строки календаря нужна тема")
    fmt = format if format in {"post", "video", "both"} else "post"
    with session() as conn:
        _brand(conn, brand_id)
        owned = conn.execute("SELECT id FROM plans WHERE id = ? AND brand_id = ?", (plan_id, brand_id)).fetchone()
        if owned is None:
            plan_id = conn.execute(
                "INSERT INTO plans (brand_id, name, created_at) VALUES (?, ?, ?)",
                (brand_id, "Календарь", now()),
            ).lastrowid
        conn.execute(
            """
            INSERT INTO plan_items (plan_id, brand_id, planned_on, topic, format, platform, rubric, notes, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned')
            """,
            (plan_id, brand_id, planned_on.strip()[:32], title[:300], fmt, platform.strip()[:40], rubric.strip()[:80], notes.strip()[:500]),
        )
    return _go(f"/brands/{brand_id}#plan", msg="Строка календаря добавлена")


@app.post("/brands/{brand_id}/generate")
def generate_piece(
    brand_id: int,
    topic: str = Form(""),
    kind: str = Form("post"),
    platform: str = Form(""),
    notes: str = Form(""),
    plan_item_id: int = Form(0),
):
    try:
        with session() as conn:
            brand = _brand(conn, brand_id)
            settings = setting_map(conn)
            item_topic, item_kind, item_platform, item_notes = topic.strip(), kind, platform.strip(), notes.strip()
            linked = None
            if plan_item_id:
                row = conn.execute("SELECT * FROM plan_items WHERE id = ? AND brand_id = ?", (plan_item_id, brand_id)).fetchone()
                if row is None:
                    return _go(f"/brands/{brand_id}#plan", error="Строка календаря не найдена")
                linked = plan_item_id
                item_topic = row["topic"]
                item_kind = row["format"]
                item_platform = row["platform"] or ""
                item_notes = " ".join(part for part in (row["rubric"], row["notes"]) if part)
            if not item_topic:
                return _go(f"/brands/{brand_id}#queue", error="Нужна тема")
            ids = build_from_request(conn, brand, settings, item_topic, item_kind, item_platform, item_notes, linked)
    except LLMError as exc:
        return _go(f"/brands/{brand_id}#queue", error=str(exc))
    if len(ids) == 1:
        return _go(f"/pieces/{ids[0]}", msg="Черновик готов. Его можно править, сам он никуда не уйдёт.")
    return _go(f"/brands/{brand_id}#queue", msg="Собраны два черновика: пост и ролик. Оба ждут сотрудника.")


@app.get("/pieces/{piece_id}")
def editor(request: Request, piece_id: int):
    with session() as conn:
        piece = _piece(conn, piece_id)
        brand = _brand(conn, piece["brand_id"])
        script = load_script(piece)
        warnings = quality_report(brand, piece, script)
        history = [dict(row) for row in conn.execute("SELECT * FROM exports WHERE piece_id = ? ORDER BY id DESC", (piece_id,))]
    return templates.TemplateResponse(
        request,
        "editor.html",
        {
            "piece": piece,
            "brand": brand,
            "script": script,
            "warnings": warnings,
            "history": history,
            "msg": request.query_params.get("msg"),
            "error": request.query_params.get("error"),
        },
    )


@app.post("/pieces/{piece_id}/save")
async def save_piece(piece_id: int, request: Request):
    form = await request.form()
    action = str(form.get("action") or "save")
    with session() as conn:
        piece = _piece(conn, piece_id)
        brand = _brand(conn, piece["brand_id"])
        previous = load_script(piece)
        script = _script_from_form(form, previous)
        preview = dict(piece)
        preview["title"] = str(form.get("title") or piece["topic"])
        preview["body"] = "\n".join(scene["voice"] for scene in script["scenes"]) if piece["kind"] == "video" else script["variants"].get("telegram", "")
        warnings = quality_report(brand, preview, script)
        if action == "approve" and warnings and str(form.get("ack") or "") != "1":
            _apply_editor(conn, piece, form, "draft")
            return _go(f"/pieces/{piece_id}", error="Текст сохранён как черновик. Есть замечания: поправьте их или отметьте, что сотрудник их видел, и утвердите снова.")
        was_approved = piece["status"] == "approved"
        status = "approved" if action == "approve" else "draft"
        _apply_editor(conn, piece, form, status)
    if action == "approve":
        return _go(f"/pieces/{piece_id}", msg="Версия утверждена. Теперь её можно выгрузить. Пока вы не нажмёте выгрузку, наружу ничего не уйдёт.")
    if was_approved:
        return _go(f"/pieces/{piece_id}", msg="Правка сохранена. Утверждение снято: выгрузка снова закрыта, пока не утвердите эту версию.")
    return _go(f"/pieces/{piece_id}", msg="Черновик сохранён.")


@app.post("/pieces/{piece_id}/render")
async def render_piece(piece_id: int, request: Request):
    form = await request.form()
    with session() as conn:
        piece = _piece(conn, piece_id)
        if piece["kind"] != "video":
            return _go(f"/pieces/{piece_id}", error="У текстового поста нет ролика")
        brand = _brand(conn, piece["brand_id"])
        settings = setting_map(conn)
        _apply_editor(conn, piece, form, "draft")
        piece = _piece(conn, piece_id)
        script = load_script(piece)
        scenes = script.get("scenes") or []
        work = data_dir() / "work" / f"piece-{piece_id}"
        if work.exists():
            for child in work.iterdir():
                if child.is_file():
                    child.unlink()
        output = data_dir() / "videos" / f"piece-{piece_id}.mp4"
        try:
            engine = render_vertical(brand, scenes, work, output, settings.get("voice_engine") or "auto")
        except VideoError as exc:
            return _go(f"/pieces/{piece_id}", error=str(exc))
        conn.execute(
            "UPDATE pieces SET video_path = ?, status = 'draft', approved_at = '', updated_at = ? WHERE id = ?",
            (str(output), now(), piece_id),
        )
    voice = "с русской озвучкой Windows" if engine == "sapi" else "без голоса: на экране только текст"
    return _go(f"/pieces/{piece_id}", msg=f"Ролик собран {voice}. Это всё ещё черновик: утвердите его перед выгрузкой.")


@app.post("/pieces/{piece_id}/reopen")
def reopen(piece_id: int):
    with session() as conn:
        _piece(conn, piece_id)
        conn.execute("UPDATE pieces SET status = 'draft', approved_at = '', updated_at = ? WHERE id = ?", (now(), piece_id))
    return _go(f"/pieces/{piece_id}", msg="Снова черновик. Выгрузка закрыта, пока не утвердите заново.")


@app.post("/pieces/{piece_id}/regenerate")
def regenerate(piece_id: int):
    try:
        with session() as conn:
            piece = _piece(conn, piece_id)
            brand = _brand(conn, piece["brand_id"])
            settings = setting_map(conn)
            fresh_id = build_from_request(conn, brand, settings, piece["topic"], piece["kind"], piece["platform"] or "", piece.get("internal_note") or "", piece.get("plan_item_id"))[0]
            note = piece.get("internal_note") or ""
            if note:
                conn.execute("UPDATE pieces SET internal_note = ? WHERE id = ?", (note, fresh_id))
    except LLMError as exc:
        return _go(f"/pieces/{piece_id}", error=str(exc))
    return _go(f"/pieces/{fresh_id}", msg="Новый черновик рядом со старым. Старый не трогал.")


@app.get("/pieces/{piece_id}/video")
def video_file(piece_id: int):
    with session() as conn:
        piece = _piece(conn, piece_id)
    path = Path(piece.get("video_path") or "")
    if not path.exists():
        raise HTTPException(404, "Ролик ещё не собран")
    return FileResponse(path, media_type="video/mp4", filename=f"ceh-{piece_id}.mp4")


@app.get("/pieces/{piece_id}/package")
def package(piece_id: int):
    with session() as conn:
        piece = _piece(conn, piece_id)
        brand = _brand(conn, piece["brand_id"])
        script = load_script(piece)
        try:
            path = export_zip(brand, piece, script, data_dir() / "work" / f"package-{piece_id}.zip")
        except ExportBlocked as exc:
            return _go(f"/pieces/{piece_id}", error=str(exc))
        conn.execute(
            "INSERT INTO exports (piece_id, target, ok, detail, created_at) VALUES (?, 'zip', 1, ?, ?)",
            (piece_id, path.name, now()),
        )
    return FileResponse(path, media_type="application/zip", filename=f"ceh-{piece_id}.zip")


@app.post("/pieces/{piece_id}/export")
def export_piece(piece_id: int, target: str = Form(...)):
    with session() as conn:
        piece = _piece(conn, piece_id)
        brand = _brand(conn, piece["brand_id"])
        script = load_script(piece)
        settings = setting_map(conn)
        try:
            if target == "yonote":
                detail = export_yonote(settings, brand, piece, script)
            elif target == "telegram":
                detail = export_telegram(settings, piece, script)
            elif target == "vk":
                detail = export_vk(settings, piece, script)
            else:
                return _go(f"/pieces/{piece_id}", error="Неизвестное направление выгрузки")
            conn.execute(
                "INSERT INTO exports (piece_id, target, ok, detail, created_at) VALUES (?, ?, 1, ?, ?)",
                (piece_id, target, detail[:500], now()),
            )
        except (ExportBlocked, PublishError) as exc:
            conn.execute(
                "INSERT INTO exports (piece_id, target, ok, detail, created_at) VALUES (?, ?, 0, ?, ?)",
                (piece_id, target, str(exc)[:500], now()),
            )
            return _go(f"/pieces/{piece_id}", error=str(exc))
    return _go(f"/pieces/{piece_id}", msg=detail)


@app.get("/settings")
def settings_page(request: Request):
    with session() as conn:
        current = setting_map(conn)
    if DEMO:
        current = {
            key: ("••••" if key in SECRET_SETTING_KEYS and value else value)
            for key, value in current.items()
        }
    return templates.TemplateResponse(
        request,
        "settings.html",
        {"s": current, "msg": request.query_params.get("msg"), "error": request.query_params.get("error")},
    )


@app.post("/settings")
def save_settings_form(
    llm_provider: str = Form("local"),
    gigachat_auth_key: str = Form(""),
    gigachat_scope: str = Form("GIGACHAT_API_PERS"),
    gigachat_model: str = Form("GigaChat"),
    gigachat_verify_ssl: str = Form(""),
    yandex_api_key: str = Form(""),
    yandex_folder_id: str = Form(""),
    yandex_model: str = Form("yandexgpt-5-lite"),
    openai_base_url: str = Form("http://127.0.0.1:11434/v1"),
    openai_api_key: str = Form(""),
    openai_model: str = Form("qwen2.5:7b"),
    voice_engine: str = Form("auto"),
    yonote_base: str = Form("https://app.yonote.ru"),
    yonote_token: str = Form(""),
    yonote_collection_id: str = Form(""),
    yonote_parent_id: str = Form(""),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
    vk_token: str = Form(""),
    vk_owner_id: str = Form(""),
):
    provider = llm_provider if llm_provider in {"local", "gigachat", "yandex", "openai"} else "local"
    voice = voice_engine if voice_engine in {"auto", "sapi", "silence"} else "auto"
    values = {
        "llm_provider": provider,
        "gigachat_auth_key": gigachat_auth_key,
        "gigachat_scope": gigachat_scope or "GIGACHAT_API_PERS",
        "gigachat_model": gigachat_model or "GigaChat",
        "gigachat_verify_ssl": "1" if gigachat_verify_ssl else "",
        "yandex_api_key": yandex_api_key,
        "yandex_folder_id": yandex_folder_id,
        "yandex_model": yandex_model or "yandexgpt-5-lite",
        "openai_base_url": openai_base_url,
        "openai_api_key": openai_api_key,
        "openai_model": openai_model,
        "voice_engine": voice,
        "yonote_base": yonote_base or "https://app.yonote.ru",
        "yonote_token": yonote_token,
        "yonote_collection_id": yonote_collection_id,
        "yonote_parent_id": yonote_parent_id,
        "telegram_bot_token": telegram_bot_token,
        "telegram_chat_id": telegram_chat_id,
        "vk_token": vk_token,
        "vk_owner_id": vk_owner_id,
    }
    with session() as conn:
        save_settings(conn, values)
    return _go("/settings", msg="Настройки записаны локально, в базу цеха. В репозиторий они не попадают.")
