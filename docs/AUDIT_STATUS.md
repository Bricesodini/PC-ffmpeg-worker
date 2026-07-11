# Audit status

Current status: no active VBB audit recorded.

Operational note:
- `ALLOWED_ROOTS` now includes both Review and Archive.
- The worker compare is UNC-safe and no longer uses `abspath()` for allowlist checks.
- Healthcheck confirms the updated allowlist.
- Smoke tests on `/thumb/path` and `/scrub/path` passed with the real archive config.
