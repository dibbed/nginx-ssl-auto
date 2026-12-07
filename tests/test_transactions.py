import os
import shutil
import subprocess
from pathlib import Path

import pytest

from nginx_ssl_auto.core import SSLCertificateManager, check_ssl_expiry


@pytest.fixture
def manager(tmp_path, monkeypatch):
    m = SSLCertificateManager("example.com", 3000)
    m.conf_file = str(tmp_path / "available.conf")
    m.symlink = str(tmp_path / "enabled.conf")
    commands = []
    def sudo(*args):
        commands.append(args)
        if args[0] == "cp":
            shutil.copy2(args[-2], args[-1], follow_symlinks=False)
        elif args[0] == "rm":
            Path(args[-1]).unlink(missing_ok=True)
        elif args[0] == "ln":
            Path(args[-1]).write_text("new link")
    monkeypatch.setattr(m, "_sudo", sudo)
    monkeypatch.setattr(m, "_check_tools", lambda: {"mode": True})
    monkeypatch.setattr(m, "_write_config", lambda content: Path(m.conf_file).write_text(content))
    return m, commands


@pytest.mark.parametrize("stage", ["initial", "certificate", "final"])
def test_failed_setup_restores_original_files(manager, monkeypatch, stage):
    m, commands = manager
    Path(m.conf_file).write_bytes(b"old config")
    Path(m.symlink).write_bytes(b"old enabled")
    def failure():
        Path(m.conf_file).write_bytes(b"partially replaced")
        return {"mode": False, "error": "injected failure"}
    monkeypatch.setattr(m, "_obtain_ssl_certificate", lambda: {"mode": True})
    if stage == "initial":
        monkeypatch.setattr(m, "_create_initial_nginx_conf", failure)
    elif stage == "certificate":
        monkeypatch.setattr(m, "_obtain_ssl_certificate", failure)
    else:
        monkeypatch.setattr(m, "_create_final_nginx_conf", lambda _: failure())
    result = m.setup_ssl_certificate()
    assert result["mode"] is False
    assert Path(m.conf_file).read_bytes() == b"old config"
    assert Path(m.symlink).read_bytes() == b"old enabled"
    assert m._backup_dir is None
    assert ("nginx", "-t") in commands


def test_new_site_failure_removes_only_new_files(manager, monkeypatch):
    m, _ = manager
    monkeypatch.setattr(m, "_obtain_ssl_certificate", lambda: {"mode": False, "error": "failed"})
    assert not m.setup_ssl_certificate()["mode"]
    assert not os.path.lexists(m.conf_file)
    assert not os.path.lexists(m.symlink)


def test_remove_failure_restores_config(manager, monkeypatch):
    m, _ = manager
    Path(m.conf_file).write_bytes(b"original")
    Path(m.symlink).write_bytes(b"enabled")
    original = m._sudo
    def fail_certbot(*args):
        if args[0] == "certbot":
            raise subprocess.CalledProcessError(1, args)
        original(*args)
    monkeypatch.setattr(m, "_sudo", fail_certbot)
    assert not m.remove_ssl_certificate()["mode"]
    assert Path(m.conf_file).read_bytes() == b"original"
    assert Path(m.symlink).read_bytes() == b"enabled"


def test_invalid_inputs_never_invoke_system_commands(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("system command invoked")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "check_output", forbidden)
    for domain in ("../outside", "example.com\n", "a" * 64 + ".com"):
        m = SSLCertificateManager(domain, 3000)
        assert not m.setup_ssl_certificate()["mode"]
        assert not m.remove_ssl_certificate()["mode"]
        assert not check_ssl_expiry(domain)["success"]
    assert not SSLCertificateManager("example.com", 65536).setup_ssl_certificate()["mode"]


def test_rollback_failure_retains_recovery_files(manager, monkeypatch):
    m, _ = manager
    Path(m.conf_file).write_bytes(b"previous")
    m._snapshot()
    backup = Path(m._backup_dir)
    try:
        def fail(*args):
            raise OSError("permission denied")
        monkeypatch.setattr(m, "_sudo", fail)
        with pytest.raises(RuntimeError, match="recovery files retained"):
            m._rollback()
        assert (backup / "0").read_bytes() == b"previous"
    finally:
        shutil.rmtree(backup)
