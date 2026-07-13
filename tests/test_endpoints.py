from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect


@pytest.fixture()
def main_mod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("FFMPEG_DIR", str(tmp_path))
    monkeypatch.delenv("ALLOW_ALL_PATHS", raising=False)

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    if "main" in sys.modules:
        mod = importlib.reload(sys.modules["main"])
    else:
        mod = importlib.import_module("main")
    return mod


@pytest.fixture()
def client(main_mod):
    mod = main_mod
    mod._tool_path_or_not_found = lambda name: f"{name}.exe"  # type: ignore[assignment]
    return TestClient(mod.app)


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    payload = r.json()
    assert payload["ok"] is True
    assert payload["worker"] == "openreview-ffmpeg-worker"
    assert payload["version"] == 2
    assert payload["allowed_roots"]
    assert payload["allow_all_paths"] is False


def test_path_allowlist(main_mod, tmp_path: Path):
    allowed = tmp_path / "video.mp4"
    allowed.write_bytes(b"x")

    assert main_mod._is_path_allowed(str(allowed)) is True
    assert main_mod._is_path_allowed(str(tmp_path.parent / "outside.mp4")) is False


def test_path_allowlist_supports_unc_paths(main_mod):
    main_mod.ALLOWED_ROOTS = [r"\\bricesodini\Video_editing\Review", r"\\bricesodini\Video_editing\Films DEF"]

    assert main_mod._is_path_allowed(r"\\bricesodini\Video_editing\Review\Safari\video.mp4") is True
    assert main_mod._is_path_allowed(r"\\bricesodini\Video_editing\Films DEF\Annonay c'est vous\test.mp4") is True
    assert main_mod._is_path_allowed(r"\\bricesodini\Video_editing\ReviewX\video.mp4") is False


@pytest.mark.parametrize("endpoint,media_type", [
    ("/thumb/path?seek=1&max_width=320&max_height=180", "image/jpeg"),
    ("/poster/path?seek=1&max_width=1280&max_height=720", "image/jpeg"),
    ("/scrub/path?duration=5&frame_count=10&tile_width=320&tile_height=180&fmt=webp", "image/webp"),
])
def test_path_endpoints(client, main_mod, tmp_path: Path, endpoint: str, media_type: str):
    video = tmp_path / "Safari" / "2026_07" / "BAB Guépards.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"fake-video")

    def fake_run_ffmpeg(cmd, output_path):
        output_path.write_bytes(b"out-bytes")
        return b"out-bytes"

    def fake_sprite_strip_image(ffmpeg, video_path, output_path, **kwargs):
        output_path.write_bytes(b"out-bytes")

    main_mod._run_ffmpeg = fake_run_ffmpeg  # type: ignore[assignment]
    main_mod._sprite_strip_image = fake_sprite_strip_image  # type: ignore[assignment]

    r = client.post(endpoint, json={"file_path": str(video)})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(media_type)
    assert r.content == b"out-bytes"


def test_path_endpoint_rejects_outside_root(client, tmp_path: Path):
    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"fake")

    r = client.post("/thumb/path?seek=1&max_width=320&max_height=180", json={"file_path": str(outside)})
    assert r.status_code == 403


def test_path_endpoints_disabled_without_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("ALLOWED_ROOTS", raising=False)
    monkeypatch.delenv("ALLOW_ALL_PATHS", raising=False)
    monkeypatch.setenv("FFMPEG_DIR", str(tmp_path))

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    mod = importlib.reload(sys.modules["main"]) if "main" in sys.modules else importlib.import_module("main")

    assert mod._is_path_allowed(r"\\server\share\video.mp4") is False


def test_legacy_scrub_uses_shared_logic(client, main_mod, tmp_path: Path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake-video")

    def fake_probe_bytes(ffprobe, video_path):
        return {"format": {"duration": "5.0"}, "streams": []}

    def fake_sprite_strip_image(ffmpeg, video_path, output_path, **kwargs):
        output_path.write_bytes(b"scrub-bytes")

    main_mod._probe_bytes = fake_probe_bytes  # type: ignore[assignment]
    main_mod._sprite_strip_image = fake_sprite_strip_image  # type: ignore[assignment]

    r = client.post("/scrub?frame_count=10&tile_width=320&tile_height=180&fmt=webp", content=video.read_bytes())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/webp")
    assert r.content == b"scrub-bytes"


def test_request_json_accepts_cp1252(main_mod):
    class FakeRequest:
        def __init__(self, body: bytes):
            self._body = body
            self.headers = {}
            self.method = "POST"
            self.url = SimpleNamespace(path="/probe")
            self.state = SimpleNamespace(request_id="rid-1")

        async def stream(self):
            yield self._body

    req = FakeRequest(__import__("json").dumps({"file_path": r"C:\dossier\BAB Gépards.mp4"}, ensure_ascii=False).encode("cp1252"))
    payload = asyncio.run(main_mod._request_json(req))
    assert payload["file_path"].endswith("BAB Gépards.mp4")


def test_read_body_limited_rejects_oversized(main_mod):
    class FakeRequest:
        def __init__(self):
            self.headers = {"content-length": "8"}
            self.method = "POST"
            self.url = SimpleNamespace(path="/probe")
            self.state = SimpleNamespace(request_id="rid-2")

        async def stream(self):
            yield b"1234"
            yield b"5678"

    req = FakeRequest()
    with pytest.raises(main_mod.HTTPException) as exc:
        asyncio.run(main_mod._read_body_limited(req, max_bytes=6, kind="JSON"))
    assert exc.value.status_code == 413


def test_read_body_limited_handles_disconnect(main_mod):
    class FakeRequest:
        def __init__(self):
            self.headers = {}
            self.method = "POST"
            self.url = SimpleNamespace(path="/probe")
            self.state = SimpleNamespace(request_id="rid-3")

        async def stream(self):
            raise ClientDisconnect()
            yield b""

    req = FakeRequest()
    with pytest.raises(main_mod.HTTPException) as exc:
        asyncio.run(main_mod._read_body_limited(req, max_bytes=10, kind="video"))
    assert exc.value.status_code == 499
