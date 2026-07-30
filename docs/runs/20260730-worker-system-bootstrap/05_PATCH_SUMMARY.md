---
run_id: 20260730-worker-system-bootstrap
route: FAST-MINIMAL
status: done
---

# Patch summary

## Changes
- Updated `install-worker.ps1` to prefer Python 3.12 and recreate `.venv` when the existing interpreter is not 3.12.
- This allows `Pillow==10.4.0` to install cleanly in the worker venv.
- Redeployed the worker and verified the watchdog now starts as SYSTEM.

## Verification
- `C:\openreview-worker\.venv\Scripts\python.exe -V` → 3.12.4
- `PIL.__version__` → 10.4.0
- `/health` → OK
- `/perceptual-hash` → OK
- `logs\watchdog.log` shows `mode=system`
