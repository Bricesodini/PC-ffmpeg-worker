# Context

Project: OpenReview Worker
Purpose: Windows FFmpeg worker for thumbnail / poster / scrub generation.
Runtime: FastAPI worker + watchdog + scheduled task.
Operational note: the worker allowlist now includes Review and Archive roots.
Operational note: the worker experienced a temporary unreachable period; latest ops audit points to restart instability and `/probe` body handling.
Operational note: request logs now include request_id, and lifecycle/watchdog logs now expose PID/state transitions.
Note: Vibebackbone bootstrap was applied manually in this environment; canonical init tooling was not available here.
