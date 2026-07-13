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

import logging
import os
import sys
import json
import shutil
import statistics
import subprocess
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    pid = os.getpid()
    logger.info(
        "startup pid=%s worker=%s version=%s ffmpeg=%s ffprobe=%s allowed_roots=%s allow_all_paths=%s max_json_body_bytes=%s max_video_body_bytes=%s",
        pid,
        WORKER_NAME,
        WORKER_VERSION,
        _tool_path_or_not_found("ffmpeg"),
        _tool_path_or_not_found("ffprobe"),
        ALLOWED_ROOTS if ALLOWED_ROOTS else [],
        ALLOW_ALL_PATHS,
        MAX_JSON_BODY_BYTES,
        MAX_VIDEO_BODY_BYTES,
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


def _run(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, capture_output=True)


def _probe_bytes(ffprobe: str, video_path: Path) -> dict[str, Any]:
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
    result = _run(cmd)
    if result.returncode != 0:
        raise HTTPException(500, result.stderr.decode("utf-8", "ignore")[:500])
    try:
        payload = json.loads(result.stdout.decode("utf-8", "ignore"))
    except json.JSONDecodeError as exc:
        raise HTTPException(500, f"ffprobe json invalide: {exc}") from exc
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


def _frame_jpeg(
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
    result = _run(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise HTTPException(500, result.stderr.decode("utf-8", "ignore")[:500])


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


def _run_ffmpeg(cmd: list[str], output_path: Path) -> bytes:
    result = _run(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise HTTPException(500, result.stderr.decode("utf-8", "ignore")[:500])
    return output_path.read_bytes()


def _sprite_strip_image(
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
            f"pad={tile_width}:{tile_height}:(ow-iw)/2:(oh-ih)/2,"
            f"tile={n}x1"
        ),
        "-frames:v",
        "1",
        *_codec_args(fmt, quality),
        str(output_path),
    ]
    result = _run(cmd)
    if result.returncode != 0 or not output_path.exists():
        raise HTTPException(500, result.stderr.decode("utf-8", "ignore")[:500])


def _generate_scrub_image(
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
        payload = _probe_bytes(ffprobe, video_path)
        total_duration = _duration_from_probe(payload) or float(frame_count)

    _sprite_strip_image(
        ffmpeg,
        video_path,
        output_path,
        duration=total_duration,
        n_frames=frame_count,
        tile_width=tile_width,
        tile_height=tile_height,
        fmt=image_fmt,
        quality=quality,
    )
    return output_path.read_bytes()


def _luminance_sample(ffmpeg: str, video_path: Path, *, seek: float) -> float:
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
    result = _run(cmd)
    if result.returncode != 0 or not result.stdout:
        raise HTTPException(500, result.stderr.decode("utf-8", "ignore")[:500])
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

    ffprobe = _ffprobe()
    video_bytes = await _video_bytes(request)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        tmp_in.write_bytes(video_bytes)
        payload = _probe_bytes(ffprobe, tmp_in)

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
    ffmpeg = _ffmpeg()
    video_bytes = await _video_bytes(request)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        tmp_out = Path(tmpdir) / "thumb.jpg"
        tmp_in.write_bytes(video_bytes)
        _frame_jpeg(ffmpeg, tmp_in, tmp_out, seek=seek, width=320, height=180, quality=3)
        return Response(content=tmp_out.read_bytes(), media_type="image/jpeg")


@app.post("/poster")
async def poster(
    request: Request,
    seek: float = Query(2.0, description="Position en secondes pour l'extraction"),
) -> Response:
    ffmpeg = _ffmpeg()
    video_bytes = await _video_bytes(request)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        tmp_out = Path(tmpdir) / "poster.jpg"
        tmp_in.write_bytes(video_bytes)
        _frame_jpeg(ffmpeg, tmp_in, tmp_out, seek=seek, width=1280, height=720, quality=4)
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
    ffmpeg = _ffmpeg()
    ffprobe = _ffprobe()
    video_bytes = await _video_bytes(request)
    image_fmt = _normalize_image_fmt(fmt)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        tmp_out = Path(tmpdir) / f"scrub{_image_suffix(image_fmt)}"
        tmp_in.write_bytes(video_bytes)

        data = _generate_scrub_image(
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
        )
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
    ffmpeg = _ffmpeg()
    body = await _request_json(request)
    file_path = body.get("file_path")
    if not file_path:
        raise HTTPException(400, "file_path manquant dans le body")
    if not _is_path_allowed(file_path):
        raise HTTPException(403, f"file_path non autorisé: {file_path}")
    if not Path(file_path).exists():
        raise HTTPException(404, f"fichier introuvable: {file_path}")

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
        data = _run_ffmpeg(cmd, tmp_out)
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
    ffmpeg = _ffmpeg()
    body = await _request_json(request)
    file_path = body.get("file_path")
    if not file_path:
        raise HTTPException(400, "file_path manquant dans le body")
    if not _is_path_allowed(file_path):
        raise HTTPException(403, f"file_path non autorisé: {file_path}")
    if not Path(file_path).exists():
        raise HTTPException(404, f"fichier introuvable: {file_path}")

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
        data = _run_ffmpeg(cmd, tmp_out)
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
    ffmpeg = _ffmpeg()
    body = await _request_json(request)
    file_path = body.get("file_path")
    if not file_path:
        raise HTTPException(400, "file_path manquant dans le body")
    if not _is_path_allowed(file_path):
        raise HTTPException(403, f"file_path non autorisé: {file_path}")
    if not Path(file_path).exists():
        raise HTTPException(404, f"fichier introuvable: {file_path}")

    ffprobe = _ffprobe()
    image_fmt = _normalize_image_fmt(fmt)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_out = Path(tmpdir) / f"scrub{_image_suffix(image_fmt)}"
        data = _generate_scrub_image(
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
        )
    media_type = _image_media_type(image_fmt)
    return Response(content=data, media_type=media_type)


@app.post("/luminance")
async def luminance(
    request: Request,
    seek: float = Query(0.0, description="Position en secondes pour l'estimation"),
) -> dict[str, Any]:
    ffmpeg = _ffmpeg()
    video_bytes = await _video_bytes(request)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        tmp_in.write_bytes(video_bytes)
        value = _luminance_sample(ffmpeg, tmp_in, seek=seek)
    return {"ok": True, "worker": WORKER_NAME, "version": WORKER_VERSION, "luminance": value}


@app.post("/sprite")
async def sprite(
    request: Request,
    duration: float | None = Query(None, description="Duree totale de la video en secondes"),
    n_frames: int = Query(10, ge=1, le=200, description="Nombre de frames dans le sprite"),
) -> Response:
    ffmpeg = _ffmpeg()
    ffprobe = _ffprobe()
    video_bytes = await _video_bytes(request)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_in = Path(tmpdir) / "input.video"
        tmp_out = Path(tmpdir) / "sprite.jpg"
        tmp_in.write_bytes(video_bytes)

        total_duration = duration
        if total_duration is None:
            payload = _probe_bytes(ffprobe, tmp_in)
            total_duration = _duration_from_probe(payload) or float(n_frames)

        _sprite_strip_image(
            ffmpeg,
            tmp_in,
            tmp_out,
            duration=total_duration,
            n_frames=n_frames,
            tile_width=320,
            tile_height=180,
            fmt="jpg",
            quality=5,
        )
        return Response(content=tmp_out.read_bytes(), media_type="image/jpeg")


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
