# Changelog

## Unreleased

- Preserve pre-existing site files during failed setup and removal.
- Stage unique configuration files and validate before reloading Nginx.
- Reject invalid domains and ports before system commands.
- Add regression tests and Linux CI; live certificate issuance is not tested.
