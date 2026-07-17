# Context

Project: OpenReview Worker
Purpose: Windows FFmpeg worker for thumbnail / poster / scrub generation.
Runtime: FastAPI worker + watchdog + system scheduled task.
Operational note: the worker allowlist now includes Review and Films DEF roots.
Operational note: automatic startup no longer depends on the Brice session; the watchdog is installed to start at boot.
Operational note: watchdog startup logs now include an explicit boot marker with mode=system/user, identity, and session id so boot-before-profile can be distinguished.
Operational note: the worker experienced a temporary unreachable period; latest ops audit points to restart instability and `/probe` body handling.
Operational note: request logs now include request_id, and lifecycle/watchdog logs now expose PID/state transitions.
Operational note: FFmpeg execution is now async with configurable caps (global + Review + Films DEF + bytes bucket), immediate 429 on contention, distinct poster/scrub deadlines, and structured error payloads.
Operational note: local verification shows /health remains responsive during a long scrub simulation (p95 ~17 ms) and the 2+2 canary code path is covered by tests; live restart now boots with global_cap=4, review_cap=2, films_def_cap=2, bytes_cap=1.
Note: Vibebackbone bootstrap was applied manually in this environment; canonical init tooling was not available here.
