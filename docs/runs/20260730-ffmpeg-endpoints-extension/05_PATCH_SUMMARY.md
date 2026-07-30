---
run_id: 20260730-ffmpeg-endpoints-extension
route: FAST-MINIMAL
status: done
---

# Patch summary

## Changes
- Added `POST /trim` for fast trailer trimming with re-encode to MP4.
- Added `POST /thumb-grid` for regular N×M thumbnail grids.
- Added `POST /perceptual-hash` for 64-bit perceptual hashing across sampled frames.
- Added `Pillow==10.4.0` to `requirements.txt`.

## Verification
- `python -m py_compile main.py`
- `/health` returned `ok=true`, `version=2`
- `/trim` returned a valid MP4
- `/thumb-grid` returned a valid JPEG
- `/perceptual-hash` returned JSON with `frames_sampled=8`
