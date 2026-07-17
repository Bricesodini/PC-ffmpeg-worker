# Session

Current focus:
1. Bootstrap Vibebackbone governance in this repo.
2. Harden worker request-body handling, async FFmpeg execution, and operational logs.
3. Remove dependency on the Brice session for automatic worker startup.
4. Preserve /health responsiveness during long media jobs with capacity=1 and structured retryable errors.

Status: boot-start watchdog installed as a system scheduled task; worker startup no longer depends on an interactive Brice session. Logs now include an explicit boot marker with mode=system/user, identity, session id, request_id, startup/shutdown, and watchdog PID events.

Latest worker hardening:
- FFmpeg execution moved to async subprocess handling with configurable caps per bucket (global / bytes / Review / Films DEF).
- Busy requests return HTTP 429 with Retry-After instead of waiting invisibly.
- Server deadlines now differ for poster vs scrub paths.
- Structured error payloads added for overload, missing source, timeout, and media corruption.
- Local verification passed; /health stayed fast under simulated long scrub.
- Canary restart now boots with global_cap=4, review_cap=2, films_def_cap=2, bytes_cap=1.

Next step after reboot:
- confirm `logs/watchdog.log` contains `mode=system`
- confirm `logs/service.log` shows the worker starting on 8098
- confirm `/health` returns OK before any Brice profile interaction
- if needed, recheck the live service with the new 429/timeout semantics
