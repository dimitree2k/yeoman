"""Groq cannot read AMR recordings, so they are converted to WAV before upload."""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest
from yeoman_gateway.providers import transcription
from yeoman_gateway.providers.transcription import GroqTranscriptionProvider

# Synthetic AMR-NB clip: the file marker plus one second of empty 4.75 kbit/s frames.
AMR_CLIP = b"#!AMR\n" + (b"\x04" + bytes(12)) * 50


@pytest.fixture
def uploads(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Stand in for Groq: reject AMR like the real API and record each upload."""
    bodies: list[bytes] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        bodies.append(body)
        if b"#!AMR" in body:
            return httpx.Response(400, json={"error": {"message": "unsupported file"}})
        return httpx.Response(200, json={"text": "hello"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **_: real_client(transport=httpx.MockTransport(respond))
    )
    return bodies


async def _transcribe(path: Path) -> str:
    return await GroqTranscriptionProvider(api_key="test").transcribe(path)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_amr_named_ogg_is_uploaded_as_wav(tmp_path: Path, uploads: list[bytes]) -> None:
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(AMR_CLIP)

    assert await _transcribe(audio) == "hello"
    assert len(uploads) == 1
    assert b'filename="voice.wav"' in uploads[0]
    assert b"RIFF" in uploads[0]


@pytest.mark.asyncio
async def test_other_audio_is_uploaded_unchanged(tmp_path: Path, uploads: list[bytes]) -> None:
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"OggS-synthetic")

    assert await _transcribe(audio) == "hello"
    assert b'filename="voice.ogg"' in uploads[0]
    assert b"OggS-synthetic" in uploads[0]


@pytest.mark.asyncio
async def test_amr_is_not_uploaded_when_conversion_fails(
    tmp_path: Path, uploads: list[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcription.shutil, "which", lambda _: None)
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(AMR_CLIP)

    assert await _transcribe(audio) == ""
    assert uploads == []
