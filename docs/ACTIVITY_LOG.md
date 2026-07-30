# Activity Log

## 2026-07-30
- Added `POST /trim`, `POST /thumb-grid`, and `POST /perceptual-hash` to the OpenReview ffmpeg worker.
- Added Pillow 10.4.0 dependency for perceptual hash support.
- Verified locally: `/health`, `/trim`, `/thumb-grid`, `/perceptual-hash` on a generated test trailer.
- Updated deployment bootstrap to recreate the venv on Python 3.12 so Pillow 10.4.0 installs cleanly.
- Redeployed the worker under the SYSTEM watchdog task; `/health` and `/perceptual-hash` pass on the live PC.
- Patched the `pad` filter in `/thumb-grid` and the shared strip helper to avoid failures when scaled frames already match target dimensions.
- Re-verified `/thumb-grid`, `/scrub`, and `/sprite` sequentially after the patch.
