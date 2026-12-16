from __future__ import annotations

import shutil
import subprocess
import sys
import wave
from pathlib import Path


class SpeechError(Exception):
    pass


def write_silence(path: Path, seconds: float, rate: int = 22050) -> None:
    frames = int(max(0.4, seconds) * rate)
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * frames)


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "r") as handle:
        return handle.getnframes() / float(handle.getframerate() or 1)


def _powershell() -> str:
    return shutil.which("powershell") or shutil.which("pwsh") or "powershell"


def synthesize(text: str, path: Path, engine: str) -> str:
    """Возвращает подпись движка, которым собрана дорожка."""
    spoken = " ".join((text or "").split())
    if not spoken:
        write_silence(path, 1.2)
        return "silence"
    chosen = (engine or "auto").strip() or "auto"
    if chosen == "silence":
        write_silence(path, min(6.0, 1.2 + len(spoken) / 18))
        return "silence"
    if chosen in {"auto", "sapi"} and sys.platform == "win32":
        try:
            _sapi(spoken, path)
            return "sapi"
        except SpeechError:
            if chosen == "sapi":
                raise
    write_silence(path, min(6.0, 1.2 + len(spoken) / 18))
    return "silence"


def _sapi(text: str, path: Path) -> None:
    script = path.with_suffix(".txt")
    script.write_text(text, encoding="utf-8")
    ps = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$picked = $false
foreach ($v in $s.GetInstalledVoices()) {{
  if ($v.VoiceInfo.Culture.Name -like 'ru*') {{
    $s.SelectVoice($v.VoiceInfo.Name)
    $picked = $true
    break
  }}
}}
if (-not $picked) {{ throw 'NO_RU_VOICE' }}
$s.Rate = 0
$s.SetOutputToWaveFile('{path.as_posix()}')
$text = Get-Content -Raw -Encoding UTF8 '{script.as_posix()}'
$s.Speak($text)
$s.Dispose()
"""
    try:
        completed = subprocess.run(
            [_powershell(), "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SpeechError("Озвучка Windows не ответила вовремя") from exc
    finally:
        script.unlink(missing_ok=True)
    if completed.returncode != 0 or not path.exists() or path.stat().st_size < 100:
        message = (completed.stderr or completed.stdout or "").strip()
        if "NO_RU_VOICE" in message:
            raise SpeechError("В Windows нет русского голоса. Поставьте языковой пакет «Русский» или выберите тишину в настройках.")
        raise SpeechError(message[-400:] or "Windows Speech не собрал wav")
