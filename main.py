"""
OpenReview ffmpeg worker V2.

Endpoints:
    GET /health
    GET /probe
    POST /probe
    POST /thumb
    POST /poster
    POST /scrub
    POST /luminance
    POST /sprite
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import subprocess
import sys
import json
import shutil
import statistics
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from PIL import Image
from starlette.requests import ClientDisconnect

logger = logging.getLogger("openreview.ffmpeg.worker")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False

PORT = 8098
WORKER_NAME = "openreview-ffmpeg-worker"
WORKER_VERSION = 2
FFMPEG_HINT_DIR = Path(os.environ.get("FFMPEG_DIR", r"C:\ffmpeg\bin"))
MAX_JSON_BODY_BYTES = int(os.environ.get("MAX_JSON_BODY_BYTES", str(1 * 1024 * 1024)))
MAX_VIDEO_BODY_BYTES = int(os.environ.get("MAX_VIDEO_BODY_BYTES", str(128 * 1024 * 1024)))
POSTER_DEADLINE_SECONDS = float(os.environ.get("POSTER_DEADLINE_SECONDS", "60"))
SCRUB_DEADLINE_SECONDS = float(os.environ.get("SCRUB_DEADLINE_SECONDS", "180"))
FFMPEG_GRACE_SECONDS = float(os.environ.get("FFMPEG_GRACE_SECONDS", "5"))
GLOBAL_FFMPEG_CAP = int(os.environ.get("GLOBAL_FFMPEG_CAP", "1"))
BYTES_FFMPEG_CAP = int(os.environ.get("BYTES_FFMPEG_CAP", "1"))
REVIEW_FFMPEG_CAP = int(os.environ.get("REVIEW_FFMPEG_CAP", "1"))
FILMS_DEF_FFMPEG_CAP = int(os.environ.get("FILMS_DEF_FFMPEG_CAP", "1"))


class CapacityGate:
    def __init__(self, limit: int, *, name: str) -> None:
        self.limit = max(0, int(limit))
        self.name = name
        self._lock = threading.Lock()
        self._busy = 0

    def try_acquire(self) -> bool:
        with self._lock:
            if self._busy >= self.limit:
                return False
            self._busy += 1
            return True

    def release(self) -> None:
        with self._lock:
            if self._busy > 0:
                self._busy -= 1

    @property
    def busy(self) -> int:
        with self._lock:
            return self._busy


FFMPEG_SLOT = CapacityGate(GLOBAL_FFMPEG_CAP, name="global")


@asynccontextmanager
async def lifespan(app: FastAPI):
    pid = os.getpid()
    logger.info(
        "startup pid=%s worker=%s version=%s ffmpeg=%s ffprobe=%s allowed_roots=%s allow_all_paths=%s max_json_body_bytes=%s max_video_body_bytes=%s global_cap=%s bytes_cap=%s review_cap=%s films_def_cap=%s review_roots=%s films_def_roots=%s",
        pid,
        WORKER_NAME,
        WORKER_VERSION,
        _tool_path_or_not_found("ffmpeg"),
        _tool_path_or_not_found("ffprobe"),
        ALLOWED_ROOTS if ALLOWED_ROOTS else [],
        ALLOW_ALL_PATHS,
        MAX_JSON_BODY_BYTES,
        MAX_VIDEO_BODY_BYTES,
        GLOBAL_FFMPEG_CAP,
        BYTES_FFMPEG_CAP,
        REVIEW_FFMPEG_CAP,
        FILMS_DEF_FFMPEG_CAP,
        REVIEW_BUCKET_ROOTS,
        FILMS_DEF_BUCKET_ROOTS,
    )
    try:
        yield
    finally:
        logger.info("shutdown pid=%s worker=%s version=%s", pid, WORKER_NAME, WORKER_VERSION)


app = FastAPI(
    title="OpenReview ffmpeg worker",
    description="Worker FFmpeg pour OpenReview avec endpoints bytes-based et path-based.",
    version=str(WORKER_VERSION),
    lifespan=lifespan,
)


def _tool_candidates(name: str) -> list[str]:
    candidates: list[str] = []
    path = shutil.which(name)
    if path:
        candidates.append(path)

    if name in {"ffmpeg", "ffprobe"}:
        candidates.append(str(FFMPEG_HINT_DIR / f"{name}.exe"))

    return candidates


def _tool_path(name: str) -> str:
    for candidate in _tool_candidates(name):
        if candidate and Path(candidate).exists():
            return str(Path(candidate))
    raise HTTPException(503, f"{name} introuvable sur ce PC")


def _tool_path_or_not_found(name: str) -> str:
    try:
        return _tool_path(name)
    except HTTPException:
        return "not found"


def _ffmpeg() -> str:
    return _tool_path("ffmpeg")


def _ffprobe() -> str:
    return _tool_path("ffprobe")


def _read_body(request: Request) -> bytes:
    try:
        return request._body  # type: ignore[attr-defined]
    except AttributeError:
        return b""


ALLOWED_ROOTS = [
    p.strip() for p in os.environ.get("ALLOWED_ROOTS", "").split(";") if p.strip()
]
ALLOW_ALL_PATHS = os.environ.get("ALLOW_ALL_PATHS", "").strip().lower() in {"1", "true", "yes", "on"}
REVIEW_BUCKET_ROOTS = [
    p.strip() for p in os.environ.get("REVIEW_BUCKET_ROOTS", r"\\bricesodini\Video_editing\Review").split(";") if p.strip()
]
FILMS_DEF_BUCKET_ROOTS = [
    p.strip() for p in os.environ.get("FILMS_DEF_BUCKET_ROOTS", r"\\bricesodini\Video_editing\Films DEF").split(";") if p.strip()
]

PATH_BUCKET_GATES = {
    "bytes": CapacityGate(BYTES_FFMPEG_CAP, name="bytes"),
    "review": CapacityGate(REVIEW_FFMPEG_CAP, name="review"),
    "films_def": CapacityGate(FILMS_DEF_FFMPEG_CAP, name="films_def"),
}


def _normalize_path_for_compare(path: str) -> str:
    value = os.path.normcase(os.path.normpath(path.replace("/", os.sep)))
    return value.rstrip("\\/")


def _is_path_allowed(file_path: str) -> bool:
    """Vérifie que le path est dans un root autorisé (anti-traversal)."""
    if not ALLOWED_ROOTS:
        return ALLOW_ALL_PATHS

    try:
        candidate = _normalize_path_for_compare(file_path)
        for root in ALLOWED_ROOTS:
            root_norm = _normalize_path_for_compare(root)
            if candidate == root_norm or candidate.startswith(root_norm + os.sep):
                return True
    except (ValueError, OSError):
        pass
    return False


def _path_bucket_for(file_path: str) -> str:
    def _matches(candidate: str, roots: list[str]) -> bool:
        for root in roots:
            root_norm = _normalize_path_for_compare(root)
            if candidate == root_norm or candidate.startswith(root_norm + os.sep):
                return True
        return False

    try:
        candidate = _normalize_path_for_compare(file_path)
        if _matches(candidate, REVIEW_BUCKET_ROOTS):
            return "review"
        if _matches(candidate, FILMS_DEF_BUCKET_ROOTS):
            return "films_def"

        if ALLOWED_ROOTS:
            first = ALLOWED_ROOTS[0].lower()
            second = ALLOWED_ROOTS[1].lower() if len(ALLOWED_ROOTS) > 1 else ""
            if "review" in first and _matches(candidate, [ALLOWED_ROOTS[0]]):
                return "review"
            if "film" in second and _matches(candidate, [ALLOWED_ROOTS[1]]):
                return "films_def"
    except (ValueError, OSError):
        pass
    return "bytes"


@app.middleware("http")
async def _request_logging_middleware(request: Request, call_next):
    started = perf_counter()
    status_code = 500
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    request.state.request_id = request_id
    client = request.client.host if request.client else "-"
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as exc:
        logger.exception(
            "request_failed request_id=%s method=%s path=%s client=%s exc=%s",
            request_id,
            request.method,
            request.url.path,
            client,
            exc.__class__.__name__,
        )
        raise
    finally:
        elapsed_ms = (perf_counter() - started) * 1000.0
        logger.info(
            "request request_id=%s method=%s path=%s status=%s duration_ms=%.1f client=%s",
            request_id,
            request.method,
            request.url.path,
            status_code,
            elapsed_ms,
            client,
        )


async def _read_body_limited(request: Request, *, max_bytes: int, kind: str) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(413, f"{kind} trop volumineux (max {max_bytes} octets)")
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, f"{kind} trop volumineux (max {max_bytes} octets)")
            chunks.append(chunk)
    except ClientDisconnect as exc:
        logger.warning(
            "client_disconnect request_id=%s method=%s path=%s",
            getattr(request.state, "request_id", "-"),
            request.method,
            request.url.path,
        )
        raise HTTPException(499, "Client disconnected") from exc
    except MemoryError as exc:
        logger.exception(
            "body_memory_error request_id=%s method=%s path=%s kind=%s size_bytes=%s",
            getattr(request.state, "request_id", "-"),
            request.method,
            request.url.path,
            kind,
            total,
        )
        raise HTTPException(503, f"Mémoire insuffisante pendant la lecture du corps {kind.lower()}") from exc

    data = b"".join(chunks)
    if not data:
        raise HTTPException(400, "Corps de requete vide")
    return data


async def _video_bytes(request: Request) -> bytes:
    return await _read_body_limited(request, max_bytes=MAX_VIDEO_BODY_BYTES, kind="video")


async def _request_json(request: Request) -> dict[str, Any]:
    raw = await _read_body_limited(request, max_bytes=MAX_JSON_BODY_BYTES, kind="JSON")

    last_exc: Exception | None = None
    for encoding in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            payload = json.loads(raw.decode(encoding))
            if isinstance(payload, dict):
                return payload
            raise HTTPException(400, "JSON invalide: objet attendu")
        except UnicodeDecodeError as exc:
            last_exc = exc
        except json.JSONDecodeError as exc:
            last_exc = exc

    raise HTTPException(400, f"JSON invalide: {last_exc}")


@dataclass(slots=True)
class CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes


@dataclass(slots=True)
class WorkerError(Exception):
    status_code: int
    code: str
    category: str
    retryable: bool
    detail: str
    headers: dict[str, str] | None = None


CURRENT_REQUEST: ContextVar[Request | None] = ContextVar("CURRENT_REQUEST", default=None)
CURRENT_DEADLINE_SECONDS: ContextVar[float | None] = ContextVar("CURRENT_DEADLINE_SECONDS", default=None)
CURRENT_PATH_BUCKET: ContextVar[str] = ContextVar("CURRENT_PATH_BUCKET", default="bytes")

_MEDIA_ERROR_MARKERS = (
    "invalid data found when processing input",
    "moov atom not found",
    "could not find codec parameters",
    "error while decoding",
    "invalid stream specifier",
    "corrupt",
    "truncated",
)
_SOURCE_MISSING_MARKERS = (
    "no such file or directory",
    "the system cannot find the file specified",
    "cannot open",
    "not found",
)


def _request_id_from(request: Request | None) -> str:
    if request is None:
        return "-"
    return getattr(getattr(request, "state", None), "request_id", "-") or "-"


def _structured_error_payload(
    *,
    code: str,
    category: str,
    retryable: bool,
    request_id: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "category": category,
        "retryable": retryable,
        "request_id": request_id,
        "detail": detail,
    }


def _status_metadata(status_code: int) -> tuple[str, str, bool]:
    if status_code == 429:
        return "worker_overloaded", "worker_overloaded", True
    if status_code == 404:
        return "source_missing", "source_missing", False
    if status_code == 504:
        return "ffmpeg_timeout", "retryable", True
    if status_code == 503:
        return "worker_unavailable", "retryable", True
    if status_code == 499:
        return "client_disconnected", "retryable", True
    if status_code in {400, 403, 413, 422}:
        return "request_invalid", "permanent", False
    return f"http_{status_code}", "permanent", False


@app.exception_handler(WorkerError)
async def _worker_error_handler(request: Request, exc: WorkerError):
    payload = _structured_error_payload(
        code=exc.code,
        category=exc.category,
        retryable=exc.retryable,
        request_id=_request_id_from(request),
        detail=exc.detail,
    )
    headers = exc.headers or {}
    return JSONResponse(status_code=exc.status_code, content=payload, headers=headers)


@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException):
    code, category, retryable = _status_metadata(exc.status_code)
    detail = exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail, ensure_ascii=False)
    headers = dict(exc.headers or {})
    if exc.status_code == 429:
        headers.setdefault("Retry-After", "1")
    return JSONResponse(
        status_code=exc.status_code,
        content=_structured_error_payload(
            code=code,
            category=category,
            retryable=retryable,
            request_id=_request_id_from(request),
            detail=detail,
        ),
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content=_structured_error_payload(
            code="validation_error",
            category="permanent",
            retryable=False,
            request_id=_request_id_from(request),
            detail=str(exc),
        ),
    )


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class ExclusiveSlot:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy = False

    def try_acquire(self) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            return True

    def release(self) -> None:
        with self._lock:
            self._busy = False


FFMPEG_SLOT = ExclusiveSlot()


@asynccontextmanager
async def _ffmpeg_context(request: Request, *, deadline_seconds: float, path_bucket: str = "bytes"):
    request_token = CURRENT_REQUEST.set(request)
    deadline_token = CURRENT_DEADLINE_SECONDS.set(deadline_seconds)
    bucket_token = CURRENT_PATH_BUCKET.set(path_bucket)
    try:
        yield
    finally:
        CURRENT_REQUEST.reset(request_token)
        CURRENT_DEADLINE_SECONDS.reset(deadline_token)
        CURRENT_PATH_BUCKET.reset(bucket_token)


async def _wait_for_disconnect(request: Request) -> bool:
    checker = getattr(request, "is_disconnected", None)
    if checker is None:
        return False
    try:
        while True:
            if await checker():
                return True
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


def _acquire_ffmpeg_gates(*, path_bucket: str) -> list[CapacityGate]:
    bucket = PATH_BUCKET_GATES.get(path_bucket, PATH_BUCKET_GATES["bytes"])
    gates = [FFMPEG_SLOT, bucket]
    acquired: list[CapacityGate] = []
    for gate in gates:
        if gate.try_acquire():
            acquired.append(gate)
            continue
        for item in reversed(acquired):
            item.release()
        raise WorkerError(
            status_code=429,
            code="worker_overloaded",
            category="worker_overloaded",
            retryable=True,
            detail=f"Worker occupé ({bucket.name}), réessayer plus tard",
            headers={"Retry-After": "1"},
        )
    return acquired


async def _terminate_process_tree(pid: int | None) -> None:
    if not pid:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(killer.communicate(), timeout=FFMPEG_GRACE_SECONDS)
        except Exception:
            killer.kill()
            with suppress(Exception):
                await killer.communicate()
        return

    with suppress(Exception):
        os.kill(pid, 9)


async def _run_command(cmd: list[str], *, deadline_seconds: float | None = None) -> CommandResult:
    request = CURRENT_REQUEST.get()
    deadline = deadline_seconds if deadline_seconds is not None else CURRENT_DEADLINE_SECONDS.get()
    deadline = float(deadline if deadline is not None else POSTER_DEADLINE_SECONDS)
    path_bucket = CURRENT_PATH_BUCKET.get() or "bytes"
    acquired = _acquire_ffmpeg_gates(path_bucket=path_bucket)

    proc: asyncio.subprocess.Process | None = None
    communicate_task: asyncio.Task[tuple[bytes, bytes]] | None = None
    disconnect_task: asyncio.Task[bool] | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        communicate_task = asyncio.create_task(proc.communicate())
        disconnect_task = asyncio.create_task(_wait_for_disconnect(request) if request is not None else asyncio.sleep(10**6, result=False))
        done, _pending = await asyncio.wait(
            {communicate_task, disconnect_task},
            timeout=deadline,
            return_when=asyncio.FIRST_COMPLETED,
        )

        if communicate_task in done:
            stdout, stderr = communicate_task.result()
            if disconnect_task is not None:
                disconnect_task.cancel()
                with suppress(asyncio.CancelledError):
                    await disconnect_task
            return CommandResult(proc.returncode or 0, stdout, stderr)

        if disconnect_task in done:
            if communicate_task is not None:
                communicate_task.cancel()
                with suppress(asyncio.CancelledError):
                    await communicate_task
            await _terminate_process_tree(getattr(proc, "pid", None))
            raise WorkerError(
                status_code=499,
                code="client_disconnected",
                category="retryable",
                retryable=True,
                detail="Client disconnected",
            )

        if disconnect_task is not None:
            disconnect_task.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect_task
        await _terminate_process_tree(getattr(proc, "pid", None))
        stdout, stderr = await communicate_task
        result = CommandResult(proc.returncode or -1, stdout, stderr)
        raise _ffmpeg_failure_from_result(result, timeout=True)
    except asyncio.CancelledError:
        await _terminate_process_tree(getattr(proc, "pid", None) if proc is not None else None)
        raise
    finally:
        for gate in reversed(acquired):
            gate.release()


def _stderr_text(stderr: bytes) -> str:
    return stderr.decode("utf-8", "ignore").strip()[:500]


def _matches_marker(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in markers)


def _ffmpeg_failure_from_result(result: CommandResult, *, timeout: bool = False) -> WorkerError:
    text = _stderr_text(result.stderr)
    if _matches_marker(text, _SOURCE_MISSING_MARKERS):
        return WorkerError(
            status_code=404,
            code="source_missing",
            category="source_missing",
            retryable=False,
            detail=text or "source missing",
        )
    if _matches_marker(text, _MEDIA_ERROR_MARKERS):
        return WorkerError(
            status_code=422,
            code="media_invalid",
            category="permanent",
            retryable=False,
            detail=text or "media invalid",
        )
    if timeout:
        return WorkerError(
            status_code=504,
            code="ffmpeg_timeout",
            category="retryable",
            retryable=True,
            detail=text or "FFmpeg deadline exceeded",
        )
    return WorkerError(
        status_code=503,
        code="ffmpeg_failed",
        category="retryable",
        retryable=True,
        detail=text or "FFmpeg a échoué",
    )


async def _probe_bytes(ffprobe: str, video_path: Path) -> dict[str, Any]:
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-print_format",
        "json",
        str(video_path),
    ]
    result = await _run_command(cmd, deadline_seconds=POSTER_DEADLINE_SECONDS)
    if result.returncode != 0:
        raise _ffmpeg_failure_from_result(result)
    try:
        payload = json.loads(result.stdout.decode("utf-8", "ignore"))
    except json.JSONDecodeError as exc:
        raise WorkerError(
            status_code=422,
            code="media_invalid",
            category="permanent",
            retryable=False,
            detail=f"ffprobe json invalide: {exc}",
        ) from exc
    return payload


def _duration_from_probe(probe: dict[str, Any]) -> float | None:
    fmt = probe.get("format") or {}
    duration = fmt.get("duration")
    try:
        return float(duration)
    except (TypeError, ValueError):
        return None


def _first_video_stream(probe: dict[str, Any]) -> dict[str, Any] | None:
    for stream in probe.get("streams") or []:
        if stream.get("codec_type") == "video":
            return stream
    return None


async def _frame_jpeg(
    ffmpeg: str,
    video_path: Path,
    output_path: Path,
    *,
    seek: float,
    width: int,
    height: int,
    quality: int,
) -> None:
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
    )
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{seek:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        vf,
        "-q:v",
        str(quality),
        str(output_path),
    ]
    result = await _run_command(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise _ffmpeg_failure_from_result(result)


def _normalize_image_fmt(fmt: str) -> str:
    value = fmt.lower()
    if value == "jpeg":
        value = "jpg"
    if value not in {"webp", "jpg"}:
        raise HTTPException(422, "Format invalide: webp, jpg ou jpeg")
    return value


def _image_media_type(fmt: str) -> str:
    return "image/webp" if fmt == "webp" else "image/jpeg"


def _image_suffix(fmt: str) -> str:
    return ".webp" if fmt == "webp" else ".jpg"


def _codec_args(fmt: str, quality: int) -> list[str]:
    if fmt == "webp":
        return ["-c:v", "libwebp", "-lossless", "0", "-q:v", str(max(0, min(100, quality)))]
    return ["-q:v", str(max(2, min(31, quality)))]


def _quality_to_q(quality: int) -> int:
    return max(2, min(31, quality))


async def _run_ffmpeg(cmd: list[str], output_path: Path) -> bytes:
    result = await _run_command(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise _ffmpeg_failure_from_result(result)
    return output_path.read_bytes()


async def _sprite_strip_image(
    ffmpeg: str,
    video_path: Path,
    output_path: Path,
    *,
    duration: float,
    n_frames: int,
    tile_width: int,
    tile_height: int,
    fmt: str,
    quality: int,
) -> None:
    n = max(1, n_frames)
    interval = max(duration / n, 0.1)
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        (
            f"fps=1/{interval:.4f},"
            f"scale={tile_width}:{tile_height}:force_original_aspect_ratio=decrease,"
            f"pad=ceil(iw/2)*2:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"tile={n}x1"
        ),
        "-frames:v",
        "1",
        *_codec_args(fmt, quality),
        str(output_path),
    ]
    result = await _run_command(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise _ffmpeg_failure_from_result(result)


async def _generate_scrub_image(
    ffmpeg: str,
    ffprobe: str,
    video_path: Path,
    output_path: Path,
    *,
    duration: float | None,
    frame_count: int,
    tile_width: int,
    tile_height: int,
    quality: int,
    fmt: str,
) -> bytes:
    image_fmt = _normalize_image_fmt(fmt)
    total_duration = duration
    if total_duration is None:
        payload = await _maybe_await(_probe_bytes(ffprobe, video_path))
        total_duration = _duration_from_probe(payload) or float(frame_count)

    await _maybe_await(_sprite_strip_image(
        ffmpeg,
        video_path,
        output_path,
        duration=total_duration,
        n_frames=frame_count,
        tile_width=tile_width,
        tile_height=tile_height,
        fmt=image_fmt,
        quality=quality,
    ))
    return output_path.read_bytes()


async def _luminance_sample(ffmpeg: str, video_path: Path, *, seek: float) -> float:
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{seek:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        "scale=64:64:force_original_aspect_ratio=decrease,pad=64:64:(ow-iw)/2:(oh-ih)/2,format=gray",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    result = await _run_command(cmd)
    if result.returncode != 0 or not result.stdout:
        raise _ffmpeg_failure_from_result(result)
    values = list(result.stdout)
    return round(statistics.fmean(values) / 255.0, 4)


def _health_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "ffmpeg": _tool_path_or_not_found("ffmpeg"),
        "ffprobe": _tool_path_or_not_found("ffprobe"),
        "worker": WORKER_NAME,
        "version": WORKER_VERSION,
        "allowed_roots": ALLOWED_ROOTS,
        "allow_all_paths": ALLOW_ALL_PATHS,
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return _health_payload()


@app.api_route("/probe", methods=["GET", "POST"])
async def probe(request: Request) -> dict[str, Any]:
    if request.method == "GET":
        return {
            "ok": True,
            "worker": WORKER_NAME,
            "version": WORKER_VERSION,
            "endpoint": "probe",
        }

    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket="bytes"):
        ffprobe = _ffprobe()
        video_bytes = await _video_bytes(request)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_in.write_bytes(video_bytes)
            payload = await _maybe_await(_probe_bytes(ffprobe, tmp_in))

    stream = _first_video_stream(payload)
    return {
        "ok": True,
        "worker": WORKER_NAME,
        "version": WORKER_VERSION,
        "duration": _duration_from_probe(payload),
        "streams": payload.get("streams", []),
        "format": payload.get("format", {}),
        "video": stream,
    }


@app.post("/thumb")
async def thumb(
    request: Request,
    seek: float = Query(1.0, description="Position en secondes pour l'extraction"),
) -> Response:
    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        video_bytes = await _video_bytes(request)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_out = Path(tmpdir) / "thumb.jpg"
            tmp_in.write_bytes(video_bytes)
            await _maybe_await(_frame_jpeg(ffmpeg, tmp_in, tmp_out, seek=seek, width=320, height=180, quality=3))
            return Response(content=tmp_out.read_bytes(), media_type="image/jpeg")


@app.post("/poster")
async def poster(
    request: Request,
    seek: float = Query(2.0, description="Position en secondes pour l'extraction"),
) -> Response:
    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        video_bytes = await _video_bytes(request)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_out = Path(tmpdir) / "poster.jpg"
            tmp_in.write_bytes(video_bytes)
            await _maybe_await(_frame_jpeg(ffmpeg, tmp_in, tmp_out, seek=seek, width=1280, height=720, quality=4))
            return Response(content=tmp_out.read_bytes(), media_type="image/jpeg")


@app.post("/scrub")
async def scrub(
    request: Request,
    duration: float | None = Query(None, description="Duree totale de la video en secondes"),
    frame_count: int = Query(10, ge=1, le=200, description="Nombre de frames dans le scrub"),
    tile_width: int = Query(320, ge=1, description="Largeur d'une tuile"),
    tile_height: int = Query(180, ge=1, description="Hauteur d'une tuile"),
    quality: int = Query(50, ge=0, le=100, description="Qualite d'encodage"),
    fmt: str = Query("webp", pattern=r"^(webp|jpg|jpeg)$", description="Format de sortie"),
) -> Response:
    async with _ffmpeg_context(request, deadline_seconds=SCRUB_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        ffprobe = _ffprobe()
        video_bytes = await _video_bytes(request)
        image_fmt = _normalize_image_fmt(fmt)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_out = Path(tmpdir) / f"scrub{_image_suffix(image_fmt)}"
            tmp_in.write_bytes(video_bytes)

            data = await _maybe_await(_generate_scrub_image(
                ffmpeg,
                ffprobe,
                tmp_in,
                tmp_out,
                duration=duration,
                frame_count=frame_count,
                tile_width=tile_width,
                tile_height=tile_height,
                quality=quality,
                fmt=image_fmt,
            ))
            return Response(content=data, media_type=_image_media_type(image_fmt))


# ─── Path-based endpoints (NAS → PC en SMB, 0 bytes transférés) ──────────


@app.post("/thumb/path")
async def generate_thumb_path(
    request: Request,
    seek: float = Query(1.0, description="Position en secondes pour l'extraction"),
    max_width: int = Query(320, ge=1, le=4096),
    max_height: int = Query(180, ge=1, le=4096),
    quality: int = Query(70, ge=1, le=100),
) -> Response:
    """Génère un thumbnail à partir d'un file_path (SMB/mount)."""
    body = await _request_json(request)
    file_path = body.get("file_path")
    if not file_path:
        raise HTTPException(400, "file_path manquant dans le body")
    if not _is_path_allowed(file_path):
        raise HTTPException(403, f"file_path non autorisé: {file_path}")
    if not Path(file_path).exists():
        raise HTTPException(404, f"fichier introuvable: {file_path}")

    path_bucket = _path_bucket_for(file_path)
    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket=path_bucket):
        ffmpeg = _ffmpeg()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_out = Path(tmpdir) / "thumb.jpg"
            cmd = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{seek:.3f}",
                "-i",
                file_path,
                "-frames:v",
                "1",
                "-vf",
                f"scale={max_width}:{max_height}:force_original_aspect_ratio=decrease",
                "-q:v",
                str(_quality_to_q(quality)),
                str(tmp_out),
            ]
            data = await _maybe_await(_run_ffmpeg(cmd, tmp_out))
        return Response(content=data, media_type="image/jpeg")


@app.post("/poster/path")
async def generate_poster_path(
    request: Request,
    seek: float = Query(1.0),
    max_width: int = Query(1280, ge=1, le=4096),
    max_height: int = Query(720, ge=1, le=4096),
    quality: int = Query(85, ge=1, le=100),
) -> Response:
    """Génère un poster 1280×720 à partir d'un file_path."""
    body = await _request_json(request)
    file_path = body.get("file_path")
    if not file_path:
        raise HTTPException(400, "file_path manquant dans le body")
    if not _is_path_allowed(file_path):
        raise HTTPException(403, f"file_path non autorisé: {file_path}")
    if not Path(file_path).exists():
        raise HTTPException(404, f"fichier introuvable: {file_path}")

    path_bucket = _path_bucket_for(file_path)
    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket=path_bucket):
        ffmpeg = _ffmpeg()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_out = Path(tmpdir) / "poster.jpg"
            cmd = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{seek:.3f}",
                "-i",
                file_path,
                "-frames:v",
                "1",
                "-vf",
                f"scale={max_width}:{max_height}:force_original_aspect_ratio=decrease",
                "-q:v",
                str(_quality_to_q(quality)),
                str(tmp_out),
            ]
            data = await _maybe_await(_run_ffmpeg(cmd, tmp_out))
        return Response(content=data, media_type="image/jpeg")


@app.post("/scrub/path")
async def generate_scrub_path(
    request: Request,
    duration: float = Query(..., gt=0),
    frame_count: int = Query(10, ge=1, le=200),
    tile_width: int = Query(320, ge=16, le=1024),
    tile_height: int = Query(180, ge=16, le=1024),
    quality: int = Query(50, ge=1, le=100),
    fmt: str = Query("webp", pattern=r"^(webp|jpg|jpeg)$"),
) -> Response:
    """Génère un scrub strip (10 frames) à partir d'un file_path."""
    body = await _request_json(request)
    file_path = body.get("file_path")
    if not file_path:
        raise HTTPException(400, "file_path manquant dans le body")
    if not _is_path_allowed(file_path):
        raise HTTPException(403, f"file_path non autorisé: {file_path}")
    if not Path(file_path).exists():
        raise HTTPException(404, f"fichier introuvable: {file_path}")

    path_bucket = _path_bucket_for(file_path)
    async with _ffmpeg_context(request, deadline_seconds=SCRUB_DEADLINE_SECONDS, path_bucket=path_bucket):
        ffmpeg = _ffmpeg()
        ffprobe = _ffprobe()
        image_fmt = _normalize_image_fmt(fmt)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_out = Path(tmpdir) / f"scrub{_image_suffix(image_fmt)}"
            data = await _maybe_await(_generate_scrub_image(
                ffmpeg,
                ffprobe,
                Path(file_path),
                tmp_out,
                duration=duration,
                frame_count=frame_count,
                tile_width=tile_width,
                tile_height=tile_height,
                quality=quality,
                fmt=image_fmt,
            ))
        media_type = _image_media_type(image_fmt)
        return Response(content=data, media_type=media_type)


@app.post("/luminance")
async def luminance(
    request: Request,
    seek: float = Query(0.0, description="Position en secondes pour l'estimation"),
) -> dict[str, Any]:
    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        video_bytes = await _video_bytes(request)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_in.write_bytes(video_bytes)
            value = await _maybe_await(_luminance_sample(ffmpeg, tmp_in, seek=seek))
    return {"ok": True, "worker": WORKER_NAME, "version": WORKER_VERSION, "luminance": value}


@app.post("/sprite")
async def sprite(
    request: Request,
    duration: float | None = Query(None, description="Duree totale de la video en secondes"),
    n_frames: int = Query(10, ge=1, le=200, description="Nombre de frames dans le sprite"),
) -> Response:
    async with _ffmpeg_context(request, deadline_seconds=SCRUB_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        ffprobe = _ffprobe()
        video_bytes = await _video_bytes(request)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_out = Path(tmpdir) / "sprite.jpg"
            tmp_in.write_bytes(video_bytes)

            total_duration = duration
            if total_duration is None:
                payload = await _maybe_await(_probe_bytes(ffprobe, tmp_in))
                total_duration = _duration_from_probe(payload) or float(n_frames)

            await _maybe_await(_sprite_strip_image(
                ffmpeg,
                tmp_in,
                tmp_out,
                duration=total_duration,
                n_frames=n_frames,
                tile_width=320,
                tile_height=180,
                fmt="jpg",
                quality=5,
            ))
            return Response(content=tmp_out.read_bytes(), media_type="image/jpeg")


@app.post("/trim")
async def trim(
    request: Request,
    skip_start: float = Query(0.0, ge=0, description="Secondes à sauter au début"),
    max_duration: float = Query(60.0, gt=0, le=300, description="Durée max du trailer final"),
):
    """Skip intro studio (5-10s) + limite durée. Retourne MP4 re-encodé (rapide)."""
    async with _ffmpeg_context(request, deadline_seconds=POSTER_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        video_bytes = await _video_bytes(request)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_out = Path(tmpdir) / "trimmed.mp4"
            tmp_in.write_bytes(video_bytes)
            cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-ss", f"{skip_start:.3f}",
                "-i", str(tmp_in),
                "-t", f"{max_duration:.3f}",
                "-c:v", "libx264", "-preset", "fast", "-crf", "23",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(tmp_out),
            ]
            data = await _run_ffmpeg(cmd, tmp_out)
    return Response(content=data, media_type="video/mp4")


@app.post("/thumb-grid")
async def thumb_grid(
    request: Request,
    duration: float = Query(..., gt=0, description="Durée totale de la vidéo en secondes"),
    rows: int = Query(3, ge=1, le=10, description="Nombre de lignes"),
    cols: int = Query(4, ge=1, le=10, description="Nombre de colonnes"),
    tile_width: int = Query(240, ge=32, le=512, description="Largeur d'une vignette"),
    tile_height: int = Query(135, ge=32, le=512, description="Hauteur d'une vignette"),
    quality: int = Query(70, ge=1, le=100, description="Qualité JPEG"),
):
    """Génère une grille rows×cols (=rows*cols vignettes) sample à intervalle régulier."""
    async with _ffmpeg_context(request, deadline_seconds=SCRUB_DEADLINE_SECONDS, path_bucket="bytes"):
        ffmpeg = _ffmpeg()
        video_bytes = await _video_bytes(request)
        if duration <= 0:
            raise HTTPException(400, "duration doit être > 0")

        n_frames = rows * cols
        n_frames = min(n_frames, max(1, int(duration)))
        interval = duration / n_frames

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in = Path(tmpdir) / "input.video"
            tmp_out = Path(tmpdir) / "grid.jpg"
            tmp_in.write_bytes(video_bytes)
            cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-i", str(tmp_in),
                "-vf", (
                    f"fps=1/{interval:.4f},"
                    f"scale={tile_width}:{tile_height}:force_original_aspect_ratio=decrease,"
                    f"pad=ceil(iw/2)*2:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2:color=black,"
                    f"tile={cols}x{rows}"
                ),
                "-frames:v", "1",
                "-q:v", str(_quality_to_q(quality)),
                str(tmp_out),
            ]
            data = await _run_ffmpeg(cmd, tmp_out)
    return Response(content=data, media_type="image/jpeg")


@app.post("/perceptual-hash")
async def perceptual_hash(
    request: Request,
    duration: float = Query(..., gt=0, description="Durée totale en secondes"),
    frame_count: int = Query(8, ge=2, le=32, description="Nombre de frames à sampler"),
):
    """Calcule un pHash moyen sur N frames échantillonnées.

    Le pHash est un hash perceptuel 64-bit (16 hex chars) robuste aux
    transformations mineures (resize, compression, légère crop).

    Returns:
        JSON {phash: str, frames_sampled: int, duration: float}
    """
    ffmpeg = _ffmpeg()
    video_bytes = await _video_bytes(request)
    if duration <= 0:
        raise HTTPException(400, "duration doit être > 0")

    n_frames = min(frame_count, max(2, int(duration)))
    interval = duration / n_frames

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        frames_dir = Path(tmpdir) / "frames"
        frames_dir.mkdir()
        tmp_in.write_bytes(video_bytes)

        cmd = [
            ffmpeg, "-loglevel", "error",
            "-i", str(tmp_in),
            "-vf", f"fps=1/{interval:.4f},scale=32:32:force_original_aspect_ratio=decrease,pad=32:32:(ow-iw)/2:(oh-ih)/2",
            "-frames:v", str(n_frames),
            str(frames_dir / "frame_%02d.png"),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "ignore")[:300]
            raise HTTPException(500, f"ffmpeg frame extraction failed: {err}")

        frame_hashes = []
        for frame_path in sorted(frames_dir.glob("frame_*.png")):
            with Image.open(frame_path) as img:
                frame_hashes.append(_compute_phash(img))

    if not frame_hashes:
        raise HTTPException(500, "aucune frame extraite")

    final_hash = 0
    for i in range(64):
        ones = sum((h >> i) & 1 for h in frame_hashes)
        if ones > len(frame_hashes) // 2:
            final_hash |= (1 << i)

    return JSONResponse({
        "phash": f"{final_hash:016x}",
        "frames_sampled": len(frame_hashes),
        "duration": duration,
    })


def _compute_phash(img: Image.Image, size: int = 8) -> int:
    """Calcule un pHash 64-bit sur une image PIL.

    Algorithme simplifié :
    1. Resize à 32×32 grayscale
    2. Resize à size×size (8×8)
    3. Calcul médiane
    4. Pour chaque pixel : 1 si > médiane, 0 sinon → 64 bits
    """
    img = img.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    pixels = list(img.resize((size, size), Image.Resampling.LANCZOS).getdata())
    median = sorted(pixels)[len(pixels) // 2]
    h = 0
    for i, p in enumerate(pixels):
        if p > median:
            h |= (1 << i)
    return h


if __name__ == "__main__":
    import uvicorn

    print(f"Demarrage du worker ffmpeg sur http://0.0.0.0:{PORT}")
    print(f"ffmpeg : {_tool_path_or_not_found('ffmpeg')}")
    print(f"ffprobe: {_tool_path_or_not_found('ffprobe')}")
    if not ALLOWED_ROOTS:
        if ALLOW_ALL_PATHS:
            print("WARNING: ALLOWED_ROOTS est vide (mode dev: tout est autorise)")
        else:
            print("WARNING: ALLOWED_ROOTS est vide (paths SMB desactivees; definir ALLOWED_ROOTS ou ALLOW_ALL_PATHS=1)")
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False)
