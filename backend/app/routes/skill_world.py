from pathlib import Path
import hashlib
import hmac
import threading
import os
import tempfile
import logging
import time

from fastapi import APIRouter, HTTPException, Request

from app.routes.chat import (
    _aivoice_speak_url,
    normalize_tts_text,
    request_aivoice_tts,
)

router = APIRouter()
logger = logging.getLogger("skill-world-audio")

def _initialize_audio_dir(persistent_root: Path, local_root: Path):
    try:
        if os.path.ismount(persistent_root):
            target = persistent_root / "generated-audio" / "skill-world"
            target.mkdir(parents=True, exist_ok=True)
            return target, True
    except OSError:
        logger.exception("Persistent audio storage unavailable; shared generation disabled")
    local_root.mkdir(parents=True, exist_ok=True)
    return local_root, False


GENERATED_SKILL_WORLD_AUDIO_DIR, SHARED_AUDIO_DURABLE = _initialize_audio_dir(
    Path("/var/data"), Path(__file__).resolve().parents[1] / "generated-audio" / "skill-world"
)

_LOCKS = [threading.Lock() for _ in range(64)]
_ALLOWED_FORMATS = {"mp3", "m4a", "wav"}


def _sanitize_audio_format(format_value: str | None) -> str:
    requested = (format_value or "mp3").strip().lower().lstrip(".")
    return requested if requested in _ALLOWED_FORMATS else "mp3"


def _cache_audio_filename(
    *,
    text: str,
    voice: str,
    audio_format: str,
    speed: float | None,
    pitch: float | None,
    cache_key: str | None,
) -> Path:
    explicit_key = " ".join((cache_key or "").split())
    if explicit_key:
        key_material = f"explicit|{explicit_key}|{normalize_tts_text(text)}|{voice}|{audio_format}|{speed}|{pitch}"
    else:
        key_material = f"text|{normalize_tts_text(text)}|{voice}|{audio_format}|{speed}|{pitch}"
    digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
    return GENERATED_SKILL_WORLD_AUDIO_DIR / f"{digest}.{audio_format}"


def _generated_skill_world_audio_url(audio_file: Path) -> str:
    # Garvey-style contract: return a browser-fetchable URL under /generated-audio/skill-world/.
    return f"/generated-audio/skill-world/{audio_file.name}"


@router.post("/api/skill-world/audio")
def generate_skill_world_audio(payload: dict, request: Request):
    text = normalize_tts_text(payload.get("text", ""))
    text_present = bool(text)
    upstream_url = _aivoice_speak_url()
    upstream_status = None
    upstream_content_type = None
    audio_url_created = False

    def capture_upstream_debug(url: str, status_code: int, content_type: str | None) -> None:
        nonlocal upstream_url, upstream_status, upstream_content_type
        upstream_url = url
        upstream_status = status_code
        upstream_content_type = content_type

    try:
        if not text_present:
            raise HTTPException(status_code=400, detail="No text provided for TTS.")

        voice = payload.get("voice") or payload.get("voice_model") or "alloy"
        requested_format = _sanitize_audio_format(payload.get("format"))
        speed = payload.get("speed")
        pitch = payload.get("pitch")
        cache_key = payload.get("cache_key")

        cached_file = _cache_audio_filename(
            text=text,
            voice=voice,
            audio_format=requested_format,
            speed=speed,
            pitch=pitch,
            cache_key=cache_key,
        )
        lock = _LOCKS[int(cached_file.stem[:8], 16) % len(_LOCKS)]
        with lock:
            cached = cached_file.is_file() and cached_file.stat().st_size > 0
            started = time.perf_counter()

            if cached:
                upstream_status = "cache_hit"
            else:
                audio_bytes = request_aivoice_tts(
                    text=text,
                    voice=voice,
                    format=requested_format,
                    speed=speed,
                    pitch=pitch,
                    debug_callback=capture_upstream_debug,
                )
                if not audio_bytes:
                    raise HTTPException(status_code=502, detail="Empty narration audio.")
                with tempfile.NamedTemporaryFile(dir=cached_file.parent, delete=False) as temp:
                    temp.write(audio_bytes)
                    temp_path = Path(temp.name)
                try:
                    temp_path.replace(cached_file)
                finally:
                    temp_path.unlink(missing_ok=True)

        audio_url = _generated_skill_world_audio_url(cached_file)
        audio_url_created = True
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return {
            "audio_url": audio_url,
            "cached": cached,
            "voice": voice,
            "format": requested_format,
            "latency_ms": elapsed_ms,
        }
    finally:
        logger.info(
            "route=/api/skill-world/audio text_present=%s upstream_url=%s "
            "upstream_status=%s upstream_content_type=%s audio_url_created=%s",
            str(text_present).lower(),
            upstream_url,
            upstream_status,
            upstream_content_type,
            str(audio_url_created).lower(),
        )


@router.post("/api/shared-audio/garvey/kwanzaa")
def generate_garvey_kwanzaa_audio(payload: dict, request: Request):
    secret = os.environ.get("GARVEY_SHARED_AUDIO_SECRET", "").strip()
    if not secret or not hmac.compare_digest(request.headers.get("x-garvey-audio-secret", ""), secret):
        raise HTTPException(status_code=401, detail="Unauthorized shared audio request")
    if not SHARED_AUDIO_DURABLE:
        raise HTTPException(status_code=503, detail="Persistent audio storage unavailable")
    text = payload.get("text")
    page = payload.get("page")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 1000 or type(page) is not int or not 1 <= page <= 21:
        raise HTTPException(status_code=400, detail="Invalid Kwanzaa narration")
    return generate_skill_world_audio({"text": text, "cache_key": f"garvey/kwanzaa/page-{page:02d}", "voice": "alloy", "format": "mp3", "speed": 0.9, "pitch": 0}, request)
