"""Offline release gates for the bundled files and the seed's failure paths."""
from array import array
from pathlib import Path
import sys
import wave

from fastapi import HTTPException
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import platform_media
from platform_auth import PUBLIC_GUEST
from platform_storage import database
from seed_public_samples import MEDIA, SAMPLES, seed_memories


def test_bundled_public_media_decodes():
    for name, mime, _ in MEDIA:
        data = (SAMPLES / name).read_bytes()
        assert len(data) < 250_000
        assert platform_media.inspect_media(name, mime, data)[0] == mime
    with wave.open(str(SAMPLES / "maintenance-notice.wav")) as audio:
        assert audio.getcomptype() == "NONE" and audio.getsampwidth() == 2 and audio.getnchannels() == 1
        assert 3 <= audio.getnframes() / audio.getframerate() <= 6
        pcm = array("h", audio.readframes(audio.getnframes()))
        assert max(pcm) - min(pcm) > 1000


def test_seed_rejects_unconfigured_and_empty_asr_before_index(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_STATE_DIR", str(tmp_path))
    name, mime, required = MEDIA[-1]
    data = (SAMPLES / name).read_bytes()
    provider = platform_media.LocalMetadata()
    monkeypatch.setattr(platform_media, "media_provider", lambda kind: provider)
    monkeypatch.setattr(platform_media, "index_text", lambda *args: pytest.fail("metadata reached the index"))

    def attempt(expected_status):
        with pytest.raises(HTTPException) as error:
            platform_media.persist(PUBLIC_GUEST, name, mime, data, required_provider=required)
        assert error.value.status_code == expected_status

    attempt(503)
    # The ASR transport returns file metadata when a real response has no transcript.
    provider.name = required
    attempt(502)
    attempt(502)
    with database() as conn:
        rows = conn.execute("SELECT parsed,source_id,lease FROM media").fetchall()
    assert [tuple(row) for row in rows] == [(0, None, None)]


def test_seed_memories_is_idempotent_and_scoped(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_STATE_DIR", str(tmp_path))
    seed_memories()
    with database() as conn:
        initial = conn.execute("SELECT * FROM memory ORDER BY id").fetchall()
    seed_memories()
    with database() as conn:
        assert conn.execute("SELECT * FROM memory ORDER BY id").fetchall() == initial
    assert {row["kind"] for row in initial} == {"preference", "procedural"}
    assert all((row["owner"], row["tenant"]) == (PUBLIC_GUEST.username, PUBLIC_GUEST.tenant) for row in initial)
