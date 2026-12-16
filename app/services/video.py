from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.services.tts import synthesize, wav_seconds


class VideoError(Exception):
    pass


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = []
    if bold:
        candidates.extend(
            [
                Path(r"C:\Windows\Fonts\segoeuib.ttf"),
                Path(r"C:\Windows\Fonts\arialbd.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            ]
        )
    candidates.extend(
        [
            Path(r"C:\Windows\Fonts\segoeui.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
    )
    for candidate in candidates:
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size=size)
    return ImageFont.load_default()


def _hex(value: str, fallback: str) -> str:
    raw = (value or "").strip()
    if len(raw) == 7 and raw.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in raw[1:]):
        return raw
    return fallback


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, width: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        trial = word if not current else f"{current} {word}"
        if draw.textlength(trial, font=font) <= width:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines[:8]


def _paste_logo(image: Image.Image, logo_path: str) -> None:
    if not logo_path:
        return
    path = Path(logo_path)
    if not path.exists():
        return
    try:
        logo = Image.open(path).convert("RGBA")
    except OSError:
        return
    logo.thumbnail((120, 120))
    image.paste(logo, (80, 72), logo)


def render_slide(path: Path, brand: dict, screen: str, index: int, total: int, last: bool) -> None:
    bg = _hex(brand.get("primary_color") or "", "#24312C")
    accent = _hex(brand.get("accent_color") or "", "#D4742A")
    image = Image.new("RGB", (1080, 1920), bg)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 1080, 28), fill=accent)
    _paste_logo(image, brand.get("logo_path") or "")
    kicker_font = _font(32, bold=True)
    title_font = _font(78 if len(screen) < 28 else 64, bold=True)
    meta_font = _font(34)
    draw.text((80, 150 if not brand.get("logo_path") else 210), (brand.get("name") or "Цех")[:42], font=kicker_font, fill=accent)
    lines = _wrap(draw, screen, title_font, 900)
    line_h = 92
    block_h = line_h * max(1, len(lines))
    y = max(420, (1920 - block_h) // 2 - 40)
    for line in lines:
        draw.text((80, y), line, font=title_font, fill="#F6F1E7")
        y += line_h
    draw.text((80, 1760), f"{index}  /  {total}", font=meta_font, fill="#E7D7C3")
    if last:
        draw.text((80, 1680), "9:16", font=meta_font, fill=accent)
    image.save(path, "PNG")


def _ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise VideoError("ffmpeg не найден в PATH. Без него вертикальный ролик не собрать.")
    return found


def _run(cmd: list[str], cwd: Path) -> None:
    completed = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "")[-800:]
        raise VideoError(f"ffmpeg остановился: {tail}")


def render_vertical(brand: dict, scenes: list[dict], work: Path, output: Path, voice_engine: str) -> str:
    if len(scenes) < 1:
        raise VideoError("Нет кадров для сборки")
    work.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg()
    clips: list[Path] = []
    engines: list[str] = []
    total = len(scenes)
    for index, scene in enumerate(scenes, start=1):
        screen = str(scene.get("on_screen") or scene.get("voice") or "").strip()
        voice = str(scene.get("voice") or screen).strip()
        png = work / f"slide_{index:02d}.png"
        wav = work / f"voice_{index:02d}.wav"
        clip = work / f"clip_{index:02d}.mp4"
        render_slide(png, brand, screen, index, total, last=index == total)
        engines.append(synthesize(voice, wav, voice_engine))
        duration = max(1.6, wav_seconds(wav) + 0.25)
        _run(
            [
                ffmpeg,
                "-y",
                "-loop",
                "1",
                "-i",
                png.name,
                "-i",
                wav.name,
                "-t",
                f"{duration:.2f}",
                "-c:v",
                "libx264",
                "-tune",
                "stillimage",
                "-pix_fmt",
                "yuv420p",
                "-r",
                "30",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-shortest",
                "-movflags",
                "+faststart",
                clip.name,
            ],
            work,
        )
        clips.append(clip)
    listing = work / "list.txt"
    listing.write_text("".join(f"file '{clip.name}'\n" for clip in clips), encoding="utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            listing.name,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output),
        ],
        work,
    )
    if not output.exists() or output.stat().st_size < 1000:
        raise VideoError("Ролик не получился")
    used = "sapi" if "sapi" in engines else "silence"
    return used
