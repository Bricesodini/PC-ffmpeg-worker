from __future__ import annotations

import asyncio
import importlib
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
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


def test_health_stays_fast_during_long_scrub_and_busy_requests_get_429(main_mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake-video")

    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_generate_scrub_image(*args, **kwargs):
        assert main_mod.FFMPEG_SLOT.try_acquire() is True
        started.set()
        try:
            await release.wait()
            return b"scrub-bytes"
        finally:
            main_mod.FFMPEG_SLOT.release()

    monkeypatch.setattr(main_mod, "_generate_scrub_image", fake_generate_scrub_image)

    async def scenario():
        transport = httpx.ASGITransport(app=main_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
            first = asyncio.create_task(
                async_client.post(
                    "/scrub/path?duration=5&frame_count=10&tile_width=320&tile_height=180&quality=50&fmt=webp",
                    json={"file_path": str(video)},
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2)

            health_times = []
            for _ in range(20):
                t0 = time.perf_counter()
                health = await async_client.get("/health")
                health_times.append(time.perf_counter() - t0)
                assert health.status_code == 200

            t0 = time.perf_counter()
            second = await async_client.post("/poster/path", json={"file_path": str(video)})
            elapsed = time.perf_counter() - t0

            release.set()
            first_response = await first

            assert first_response.status_code == 200
            assert first_response.content == b"scrub-bytes"
            assert second.status_code == 429
            assert elapsed < 1.0
            assert second.headers["retry-after"] == "1"
            payload = second.json()
            assert payload["code"] == "worker_overloaded"
            assert payload["category"] == "worker_overloaded"
            assert payload["retryable"] is True
            assert payload["request_id"]
            p95 = sorted(health_times)[int(len(health_times) * 0.95) - 1]
            assert p95 < 0.25

    asyncio.run(scenario())


def test_canary_two_plus_two_path_capacity_and_health(main_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    review_root = tmp_path / "Review"
    films_root = tmp_path / "Films DEF"
    review_root.mkdir(parents=True, exist_ok=True)
    films_root.mkdir(parents=True, exist_ok=True)

    review_file = review_root / "clip-review.mp4"
    films_file = films_root / "clip-films.mp4"
    review_file.write_bytes(b"x")
    films_file.write_bytes(b"x")

    main_mod.ALLOWED_ROOTS = [str(review_root), str(films_root)]
    main_mod.REVIEW_BUCKET_ROOTS = [str(review_root)]
    main_mod.FILMS_DEF_BUCKET_ROOTS = [str(films_root)]
    main_mod.FFMPEG_SLOT = main_mod.CapacityGate(4, name="global")
    main_mod.PATH_BUCKET_GATES = {
        "bytes": main_mod.CapacityGate(1, name="bytes"),
        "review": main_mod.CapacityGate(2, name="review"),
        "films_def": main_mod.CapacityGate(2, name="films_def"),
    }
    monkeypatch.setattr(main_mod, "_ffmpeg", lambda: "ffmpeg")

    started = 0
    started_event = asyncio.Event()
    release = asyncio.Event()
    lock = asyncio.Lock()

    class FakeProcess:
        def __init__(self, output_path: Path):
            self.pid = id(output_path) % 100000
            self.returncode = 0
            self.output_path = output_path

        async def communicate(self):
            nonlocal started
            async with lock:
                started += 1
                if started >= 4:
                    started_event.set()
            await release.wait()
            self.output_path.write_bytes(b"ok-bytes")
            return b"", b""

    async def fake_create_subprocess_exec(*args, **kwargs):
        return FakeProcess(Path(args[-1]))

    monkeypatch.setattr(main_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    async def scenario():
        transport = httpx.ASGITransport(app=main_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
            tasks = [
                asyncio.create_task(async_client.post("/poster/path?seek=1&max_width=1280&max_height=720", json={"file_path": str(review_file)})),
                asyncio.create_task(async_client.post("/scrub/path?duration=5&frame_count=10&tile_width=320&tile_height=180&fmt=webp", json={"file_path": str(review_file)})),
                asyncio.create_task(async_client.post("/poster/path?seek=1&max_width=1280&max_height=720", json={"file_path": str(films_file)})),
                asyncio.create_task(async_client.post("/scrub/path?duration=5&frame_count=10&tile_width=320&tile_height=180&fmt=webp", json={"file_path": str(films_file)})),
            ]
            await asyncio.wait_for(started_event.wait(), timeout=3)

            health_times = []
            for _ in range(10):
                t0 = time.perf_counter()
                health = await async_client.get("/health")
                health_times.append(time.perf_counter() - t0)
                assert health.status_code == 200

            fifth = await async_client.post("/poster/path?seek=1&max_width=1280&max_height=720", json={"file_path": str(review_file)})
            assert fifth.status_code == 429
            assert fifth.headers["retry-after"] == "1"

            release.set()
            results = await asyncio.gather(*tasks)

            assert all(r.status_code == 200 for r in results)
            assert started == 4
            p95 = sorted(health_times)[int(len(health_times) * 0.95) - 1]
            assert p95 < 0.25

    asyncio.run(scenario())


def test_timeout_kills_ffmpeg_process_tree(main_mod, monkeypatch: pytest.MonkeyPatch):
    class FakeProcess:
        def __init__(self):
            self.pid = 4321
            self.returncode = None
            self.killed = False
            self.done = asyncio.Event()

        async def communicate(self):
            await self.done.wait()
            if self.returncode is None:
                self.returncode = -9 if self.killed else 0
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9
            self.done.set()

    proc = FakeProcess()
    terminate_called = asyncio.Event()

    async def fake_create_subprocess_exec(*args, **kwargs):
        return proc

    async def fake_terminate_process_tree(pid):
        assert pid == proc.pid
        terminate_called.set()
        proc.kill()

    class FakeRequest:
        async def is_disconnected(self):
            return False

    monkeypatch.setattr(main_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(main_mod, "_terminate_process_tree", fake_terminate_process_tree)

    async def scenario():
        async with main_mod._ffmpeg_context(FakeRequest(), deadline_seconds=0.05):
            with pytest.raises(main_mod.WorkerError) as exc:
                await main_mod._run_command(["ffmpeg", "-i", "input.mp4"])

        assert exc.value.status_code == 504
        assert exc.value.category == "retryable"
        assert terminate_called.is_set() is True
        assert proc.killed is True
        assert proc.returncode == -9

    asyncio.run(scenario())


def test_client_disconnect_cleans_up_process_tree(main_mod, monkeypatch: pytest.MonkeyPatch):
    class FakeProcess:
        def __init__(self):
            self.pid = 9876
            self.returncode = None
            self.killed = False
            self.done = asyncio.Event()

        async def communicate(self):
            await self.done.wait()
            if self.returncode is None:
                self.returncode = -9 if self.killed else 0
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9
            self.done.set()

    proc = FakeProcess()
    terminate_called = asyncio.Event()

    async def fake_create_subprocess_exec(*args, **kwargs):
        return proc

    async def fake_terminate_process_tree(pid):
        assert pid == proc.pid
        terminate_called.set()
        proc.kill()

    class DisconnectingRequest:
        async def is_disconnected(self):
            return True

    monkeypatch.setattr(main_mod.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(main_mod, "_terminate_process_tree", fake_terminate_process_tree)

    async def scenario():
        async with main_mod._ffmpeg_context(DisconnectingRequest(), deadline_seconds=1.0):
            with pytest.raises(main_mod.WorkerError) as exc:
                await main_mod._run_command(["ffmpeg", "-i", "input.mp4"])

        assert exc.value.status_code == 499
        assert exc.value.category == "retryable"
        assert terminate_called.is_set() is True
        assert proc.killed is True

    asyncio.run(scenario())


def test_structured_error_payloads_for_media_and_missing_source(main_mod, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"fake-video")

    async def fake_run_corrupt(cmd):
        return main_mod.CommandResult(
            returncode=1,
            stdout=b"",
            stderr=b"Invalid data found when processing input",
        )

    async def fake_run_missing(cmd):
        return main_mod.CommandResult(
            returncode=1,
            stdout=b"",
            stderr=b"No such file or directory",
        )

    monkeypatch.setattr(main_mod, "_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(main_mod, "_run_command", fake_run_corrupt)

    client = TestClient(main_mod.app)
    corrupt = client.post("/poster/path", json={"file_path": str(video)})
    assert corrupt.status_code == 422
    corrupt_payload = corrupt.json()
    assert corrupt_payload["code"] == "media_invalid"
    assert corrupt_payload["category"] == "permanent"
    assert corrupt_payload["retryable"] is False
    assert corrupt_payload["request_id"]

    monkeypatch.setattr(main_mod, "_run_command", fake_run_missing)
    missing = client.post("/poster/path", json={"file_path": str(video)})
    assert missing.status_code == 404
    missing_payload = missing.json()
    assert missing_payload["code"] == "source_missing"
    assert missing_payload["category"] == "source_missing"
    assert missing_payload["retryable"] is False
    assert missing_payload["request_id"]
