# Context

Project: OpenReview Worker
Purpose: Windows FFmpeg worker for thumbnail / poster / scrub generation.
Runtime: FastAPI worker + watchdog + scheduled task.
Operational note: the worker allowlist now includes Review and Archive roots.
Note: Vibebackbone bootstrap was applied manually in this environment; canonical init tooling was not available here.
