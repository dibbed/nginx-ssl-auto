# Start here: Nginx SSL Auto

## Who this is for

Administrators maintaining Nginx reverse proxies and TLS certificates on supported Linux systems.

## Three practical use cases

1. Inspect setup options before changing a server.
2. Check an existing certificate expiry.
3. Exercise rollback using temporary configuration fixtures before any production change.

## First experience

Read [installation and usage](../README.md). In a disposable virtual environment install `python -m pip install -e '.[dev]'`, run `nginx-ssl-auto --help` and `python -m pytest -ra`. Do not run real setup/remove against a production host merely to test the tool.

## Where it fits

Automates a specific configuration workflow on top of Nginx and Certbot. For simple one-site setups, direct Certbot/Nginx commands may be enough. Concurrent external configuration changes and certificate issuance/deletion are not rolled back.

## Inspectable evidence

[Rollback tests](../tests/test_transactions.py).

## Feedback

[Report installation friction or a reproducible issue](https://github.com/dibbed/nginx-ssl-auto/issues/new/choose). Include OS, version, minimal reproduction and expected versus actual behavior. Never include API keys, personal data or production backups.


## Verified first step (2026-12-07)

```sh
python -m nginx_ssl_auto.cli --help
```

Exited successfully in a fresh Python 3.12 environment. This verifies only CLI startup or the offline mock; it does not verify a real external service.
