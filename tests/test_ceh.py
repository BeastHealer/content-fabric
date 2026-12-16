import io
import zipfile
from urllib.parse import unquote

from openpyxl import Workbook

from app.services.publish import export_zip
from app.services.textutil import ExportBlocked, ensure_exportable, retrieve
from app.services.video import render_vertical


def test_calendar_import_and_draft_stays_unapproved(client):
    created = client.post("/brands", data={"name": "Тестовая пекарня", "niche": "хлеб", "audience": "соседи"}, follow_redirects=False)
    assert created.status_code == 303
    brand_url = created.headers["location"]
    brand_id = brand_url.split("?")[0].rstrip("/").split("/")[-1]
    table = "дата;тема;формат;площадка;рубрика;заметки\n2026-12-20;Закваска на ночь;post;telegram;польза;без чудес\n".encode("utf-8")
    imported = client.post(
        f"/brands/{brand_id}/plans/import",
        data={"name": "Неделя"},
        files={"file": ("plan.csv", table, "text/csv")},
        follow_redirects=False,
    )
    assert imported.status_code == 303
    page = client.get(f"/brands/{brand_id}")
    assert "Закваска на ночь" in page.text
    item_id = page.text.split('name="plan_item_id" value="')[1].split('"')[0]
    generated = client.post(f"/brands/{brand_id}/generate", data={"plan_item_id": item_id}, follow_redirects=False)
    assert generated.status_code == 303
    piece_url = generated.headers["location"].split("?")[0]
    editor = client.get(piece_url)
    assert "черновик" in editor.text
    assert "Кнопки выгрузки закрыты" in editor.text
    piece_id = piece_url.rstrip("/").split("/")[-1]
    blocked = client.get(f"/pieces/{piece_id}/package", follow_redirects=False)
    assert blocked.status_code == 303
    assert "не утвержден" in unquote(blocked.headers["location"])


def test_xlsx_plan_and_knowledge_fact_reaches_draft(client):
    created = client.post("/brands", data={"name": "Мастерская"}, follow_redirects=False)
    brand_id = created.headers["location"].split("?")[0].rstrip("/").split("/")[-1]
    page = client.get(f"/brands/{brand_id}")
    base_id = page.text.split('name="base_id"')[1].split('value="')[1].split('"')[0]
    client.post(
        f"/brands/{brand_id}/knowledge",
        data={"base_id": base_id, "title": "Шамот", "text": "Шамотная масса студии выдерживает обжиг до 1280 градусов."},
    )
    book = Workbook()
    sheet = book.active
    sheet.append(["дата", "тема", "формат", "площадка", "рубрика", "заметки"])
    sheet.append(["2026-12-21", "Чем шамот отличается от красной глины", "video", "reels", "продукт", ""])
    buffer = io.BytesIO()
    book.save(buffer)
    imported = client.post(
        f"/brands/{brand_id}/plans/import",
        data={"name": "Книга"},
        files={"file": ("plan.xlsx", buffer.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert imported.status_code == 303
    page = client.get(f"/brands/{brand_id}")
    assert "Чем шамот" in page.text
    item_id = page.text.split('name="plan_item_id" value="')[1].split('"')[0]
    generated = client.post(f"/brands/{brand_id}/generate", data={"plan_item_id": item_id}, follow_redirects=True)
    assert "1280" in generated.text
    assert generated.text.index("черновик") > 0


def test_export_guard_and_zip_after_approve(client):
    try:
        ensure_exportable({"status": "draft", "kind": "post"}, "yonote")
        raised = False
    except ExportBlocked:
        raised = True
    assert raised
    created = client.post("/brands", data={"name": "Выгрузка"}, follow_redirects=False)
    brand_id = created.headers["location"].split("?")[0].rstrip("/").split("/")[-1]
    generated = client.post(
        f"/brands/{brand_id}/generate",
        data={"topic": "Как хранить хлеб", "kind": "post", "platform": "vk"},
        follow_redirects=False,
    )
    piece_url = generated.headers["location"].split("?")[0]
    saved = client.post(
        f"{piece_url}/save",
        data={
            "action": "approve",
            "title": "Хлеб",
            "telegram": "Хлеб лучше доедать, чем прятать в холодильник.",
            "vk": "Хлеб в холодильнике черствеет быстрее. Держите его в хлебнице.",
            "reels": "Не кладите хлеб в холодильник.",
            "shorts": "Не кладите хлеб в холодильник.",
            "tiktok": "Не кладите хлеб в холодильник.",
            "hashtags": "#хлеб",
            "internal_note": "проверка",
        },
        follow_redirects=True,
    )
    assert "Версия утверждена" in saved.text
    package = client.get(f"{piece_url}/package")
    assert package.status_code == 200
    with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
        text = archive.read("post.md").decode("utf-8")
    assert "хлебнице" in text
    assert "проверка" not in text
    missing = client.post(f"{piece_url}/export", data={"target": "yonote"}, follow_redirects=True)
    assert "Не задан API-ключ Yonote" in missing.text


def test_health_and_password(client, monkeypatch):
    assert client.get("/health").json()["ok"] is True
    monkeypatch.setenv("CEH_PASSWORD", "secret-pass")
    monkeypatch.setenv("CEH_USER", "ceh")
    closed = client.get("/")
    assert closed.status_code == 401
    opened = client.get("/", auth=("ceh", "secret-pass"))
    assert opened.status_code == 200
    monkeypatch.delenv("CEH_PASSWORD")


def test_retrieve_russian_stem():
    docs = [{"title": "Карточка", "body": "Шамотная масса выдерживает обжиг.", "source": "kb"}]
    found = retrieve(docs, "первый обжиг глины")
    assert found
    assert "обжиг" in found[0]["excerpt"]


def test_vertical_video(tmp_path):
    brand = {"name": "Цех", "primary_color": "#24312C", "accent_color": "#D4742A", "logo_path": ""}
    scenes = [
        {"on_screen": "Глина", "voice": "Берём факт из базы."},
        {"on_screen": "Дальше", "voice": "Без выдуманных цен."},
    ]
    output = tmp_path / "reel.mp4"
    engine = render_vertical(brand, scenes, tmp_path / "work", output, "silence")
    assert engine == "silence"
    assert output.stat().st_size > 1000


def test_zip_blocks_draft(tmp_path):
    piece = {"status": "draft", "kind": "post", "title": "A", "topic": "A", "platform": "vk", "video_path": ""}
    try:
        export_zip({"name": "Бренд"}, piece, {"variants": {}, "scenes": []}, tmp_path / "a.zip")
        assert False
    except ExportBlocked as exc:
        assert "не утвержден" in str(exc)
