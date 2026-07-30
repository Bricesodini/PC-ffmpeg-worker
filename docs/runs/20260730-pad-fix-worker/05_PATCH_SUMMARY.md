---
run_id: 20260730-pad-fix-worker
route: FAST-MINIMAL
status: done
---

# Patch summary

## Changes
- Replaced the `pad={W}:{H}` pattern with `pad=ceil(iw/2)*2:ceil(ih/2)*2:...:color=black`.
- Applied the fix to `/thumb-grid` and the shared strip helper used by `/scrub` and `/sprite`.

## Verification
- `python -m py_compile main.py`
- `/thumb-grid` returned a valid JPEG
- `/scrub` returned a valid WebP
- `/sprite` returned a valid JPEG
