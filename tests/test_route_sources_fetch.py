"""_fetch_advertised_routes(with_sources=True): route entries for apply_routes, with the
server's per-route "sources" when it sent them (and no "sources" key when it didn't)."""
import ncclient.cli as ncclient


class _Resp:
    ok = True

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _fetch(monkeypatch, body, **kw):
    monkeypatch.setattr(ncclient.requests, "get", lambda *a, **k: _Resp(body))
    return ncclient._fetch_advertised_routes("https://nc.invalid", "t", **kw)


def test_plain_fetch_still_returns_cidrs(monkeypatch):
    assert _fetch(monkeypatch, {"routes": ["10.1.0.0/16"], "sources": {"10.1.0.0/16": []}}) == ["10.1.0.0/16"]


def test_entries_carry_sources(monkeypatch):
    got = _fetch(monkeypatch, {"routes": ["10.1.0.0/16", "0.0.0.0/0"],
                               "sources": {"10.1.0.0/16": ["10.88.0.3/32"], "0.0.0.0/0": []}}, with_sources=True)
    assert got == [{"route": "10.1.0.0/16", "sources": ["10.88.0.3/32"]}, {"route": "0.0.0.0/0", "sources": []}]


def test_old_server_without_sources_means_unknown(monkeypatch):
    assert _fetch(monkeypatch, {"routes": ["10.1.0.0/16"]}, with_sources=True) == [{"route": "10.1.0.0/16"}]
