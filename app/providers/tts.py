"""Google Cloud Text-to-Speech for reminder calls in Indian languages.

Exotel's built-in robot voice only speaks English, so for other languages the Greeting URL
returns a link to an MP3 (8 kHz mono, as Exotel requires) that we synthesise here and keep in
storage. Uses the service account's default credentials (no API key); on Cloud Run that is the
courtlife-api service account. Enable the API once with:
    gcloud services enable texttospeech.googleapis.com
"""

import asyncio
import base64
import logging

import httpx

from app.core.config import settings

log = logging.getLogger("courtlife.tts")

TTS_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
_creds = None


class TtsError(Exception):
    pass


def wants_google_tts(language: str | None) -> bool:
    lang = (language or "en").lower()
    if not settings.GOOGLE_TTS_ENABLED:
        return False
    return lang in {x.strip() for x in settings.GOOGLE_TTS_LANGUAGES.split(",") if x.strip()}


def _token_sync() -> str:
    global _creds
    import google.auth
    from google.auth.transport.requests import Request

    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(Request())
    return _creds.token


async def synthesize_mp3(text: str, language: str) -> bytes:
    """Return MP3 bytes (8 kHz mono) of `text` spoken in `language` (e.g. 'te' -> te-IN)."""
    try:
        token = await asyncio.to_thread(_token_sync)
    except Exception as e:  # noqa: BLE001 - any credential failure means no TTS
        raise TtsError(f"Google credentials unavailable: {e}") from None
    body = {
        "input": {"text": text},
        "voice": {"languageCode": f"{language}-IN", "ssmlGender": "FEMALE"},
        "audioConfig": {"audioEncoding": "MP3", "sampleRateHertz": 8000, "speakingRate": 0.9},
    }
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(TTS_URL, json=body, headers={"Authorization": f"Bearer {token}"})
    if resp.status_code >= 400:
        raise TtsError(f"Google TTS {resp.status_code}: {resp.text[:300]}")
    return base64.b64decode(resp.json()["audioContent"])


def audio_key(vm_id) -> str:
    return f"voice/{vm_id}.mp3"


async def ensure_audio(vm_id, text: str, language: str) -> bytes:
    """Get the cached MP3 for a VoiceMessage, synthesising and storing it on first use."""
    from app.providers.storage import get_storage

    storage = get_storage()
    try:
        return await storage.get(audio_key(vm_id))
    except Exception:  # noqa: BLE001 - not cached yet
        log.debug("no cached audio for %s", vm_id)
    audio = await synthesize_mp3(text, language)
    try:
        await storage.put(audio_key(vm_id), audio, "audio/mpeg")
    except Exception as e:  # noqa: BLE001
        log.warning("could not cache call audio %s: %s", vm_id, e)
    return audio
