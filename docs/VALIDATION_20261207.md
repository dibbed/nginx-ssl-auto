# Local validation, 2026-12-07

- Real Nginx 1.18.0: private prefix, HTTP response before/after reload, invalid-config rollback, failed reload command rollback and cross-process lock verified.
- Reproduce on Linux with `python scripts/verify_nginx_live.py --nginx /usr/sbin/nginx`.
- Certbot ACME issuance, Docker execution and production systemd behavior were not exercised. External non-cooperating edits are outside the lock's protection.

Results are local observations, not production guarantees or published CI runs.

Final local pytest: 57 passed.
