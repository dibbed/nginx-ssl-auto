import threading
from nginx_ssl_auto.core import SSLCertificateManager

def test_overlapping_transactions_do_not_snapshot_twice(tmp_path, monkeypatch):
    first = SSLCertificateManager("one.example", 3000)
    second = SSLCertificateManager("two.example", 3001)
    for m in (first, second):
        m.conf_file = str(tmp_path / (m.domain_name + ".conf"))
        m.symlink = str(tmp_path / (m.domain_name + ".enabled"))
        monkeypatch.setattr(m, "_discard_snapshot", lambda: None)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    results = []
    monkeypatch.setattr(first, "_snapshot", lambda: calls.append("first"))
    monkeypatch.setattr(second, "_snapshot", lambda: calls.append("second"))
    def hold():
        entered.set()
        assert release.wait(5)
        return {"mode": True}
    t = threading.Thread(target=lambda: results.append(first._transaction([hold])))
    t.start()
    try:
        assert entered.wait(5)
        result = second._transaction([lambda: {"mode": True}])
        assert result["mode"] is False
        assert calls == ["first"]
    finally:
        release.set()
        t.join(5)
    assert results == [{"mode": True}]
    assert second._transaction([lambda: {"mode": True}]) == {"mode": True}
