"""Component-aware updates: compatibility, ordering, manifest validation, the updater flow."""
import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ncclient.core import components as comp
from ncclient.core import updates
from ncclient.core.updates import UpdateError

SHA = "b" * 64
SVC_URL = "https://github.com/nebula-commander/nebula-commander-distribution/releases/download/service-v{v}/NebulaCommanderService-windows-amd64.msi"
APP_URL = "https://github.com/nebula-commander/nebula-commander-distribution/releases/download/app-v{v}/NebulaCommanderApp-windows-amd64.msi"
KEY = "windows-amd64"


def svc(version, api=2, min_app=1, history=()):
    return {"version": version, "api_version": api, "min_app_api_version": min_app,
            "assets": {KEY: {"url": SVC_URL.format(v=version), "sha256": SHA}}, "history": list(history)}


def app(version, app_api=2, requires=2, history=()):
    return {"version": version, "app_api_version": app_api, "requires_service_api": requires,
            "assets": {KEY: {"url": APP_URL.format(v=version), "sha256": SHA}}, "history": list(history)}


def installed_svc(version="0.10.0", api=2, min_app=1):
    return {"version": version, "api_version": api, "min_app_api_version": min_app}


def installed_app(version="0.2.0", app_api=2, requires=2):
    return {"version": version, "app_api_version": app_api, "requires_service_api": requires}


def test_up_to_date_has_no_steps():
    c = {"service": svc("0.10.0"), "app": app("0.2.0")}
    assert comp.plan_updates(c, KEY, installed_svc(), installed_app()) == []


def test_app_only_update():
    c = {"service": svc("0.10.0"), "app": app("0.2.1")}
    steps = comp.plan_updates(c, KEY, installed_svc(), installed_app())
    assert [(s.component, s.version) for s in steps] == [("app", "0.2.1")]


def test_service_only_update_without_app_installed():
    c = {"service": svc("0.10.1"), "app": app("0.2.1")}
    steps = comp.plan_updates(c, KEY, installed_svc(), None)
    assert [(s.component, s.version) for s in steps] == [("service", "0.10.1")]


def test_app_needing_newer_service_installs_service_first():
    c = {"service": svc("0.11.0", api=3), "app": app("0.3.0", app_api=3, requires=3)}
    steps = comp.plan_updates(c, KEY, installed_svc(), installed_app())
    assert [s.component for s in steps] == ["service", "app"]


def test_service_dropping_old_app_api_installs_app_first():
    # new service only serves app API >= 2; installed app speaks 1 -> the app must go first
    c = {"service": svc("0.12.0", api=3, min_app=2), "app": app("0.3.0", app_api=2, requires=2)}
    steps = comp.plan_updates(c, KEY, installed_svc(), installed_app(app_api=1, requires=1))
    assert [s.component for s in steps] == ["app", "service"]


def test_falls_back_to_older_compatible_release_from_history():
    old_svc = svc("0.10.5", api=2, min_app=1)
    c = {"service": svc("0.12.0", api=3, min_app=3, history=[old_svc]), "app": app("0.2.0")}
    steps = comp.plan_updates(c, KEY, installed_svc(), installed_app(app_api=2))
    assert [(s.component, s.version) for s in steps] == [("service", "0.10.5")]


def test_no_compatible_path_raises():
    c = {"service": svc("0.12.0", api=3, min_app=3), "app": app("0.2.0")}
    with pytest.raises(comp.NoUpdatePath):
        comp.plan_updates(c, KEY, installed_svc(), installed_app(app_api=1, requires=1))


def test_compatible_rules():
    s = {"api_version": 2, "min_app_api_version": 1}
    assert comp.compatible(s, {"app_api_version": 1, "requires_service_api": 1})
    assert not comp.compatible(s, {"app_api_version": 3, "requires_service_api": 1})
    assert not comp.compatible(s, {"app_api_version": 2, "requires_service_api": 3})
    assert comp.compatible(s, None)


# --- manifest ------------------------------------------------------------------------

def _signed(manifest):
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    body = json.dumps(manifest).encode()
    return body, base64.b64encode(priv.sign(body)), [pub]


def _manifest(**over):
    m = {"schema": 1, "version": "0.9.3", "assets": {}, "components": {"service": svc("0.10.0"), "app": app("0.2.0")}}
    m.update(over)
    return m


def test_manifest_with_components_verifies():
    body, sig, keys = _signed(_manifest())
    assert updates.verify_manifest(body, sig, keys)["components"]["app"]["version"] == "0.2.0"


def test_component_asset_outside_official_repos_rejected():
    m = _manifest()
    m["components"]["app"]["assets"][KEY]["url"] = "https://evil.example/x.msi"
    body, sig, keys = _signed(m)
    with pytest.raises(UpdateError, match="outside the official"):
        updates.verify_manifest(body, sig, keys)


def test_component_history_assets_are_checked_too():
    bad = app("0.1.0")
    bad["assets"][KEY]["url"] = "https://evil.example/x.msi"
    m = _manifest()
    m["components"]["app"]["history"] = [bad]
    body, sig, keys = _signed(m)
    with pytest.raises(UpdateError, match="outside the official"):
        updates.verify_manifest(body, sig, keys)


def test_component_without_stable_version_rejected():
    m = _manifest()
    m["components"]["service"]["version"] = "0.10.0-rc1"
    body, sig, keys = _signed(m)
    with pytest.raises(UpdateError, match="no stable version"):
        updates.verify_manifest(body, sig, keys)


def test_old_clients_still_accept_the_extended_manifest():
    # the legacy fields are untouched, so a schema-1 reader that ignores "components" works
    body, sig, keys = _signed(_manifest())
    assert updates.verify_manifest(body, sig, keys)["schema"] == 1


# --- the Windows updater ---------------------------------------------------------------

def test_chain_command_chains_with_and(monkeypatch):
    from ncclient.windows import updater

    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    cmd = updater.chain_command(["C:\\u\\a.msi", "C:\\u\\b.msi"], "C:\\u\\log.txt")
    assert cmd.count("msiexec.exe") == 2 and " && " in cmd and "/qn" in cmd
    assert cmd.rstrip().endswith('"')


def test_check_components_records_available_update(tmp_path, monkeypatch):
    from ncclient.windows import updater

    monkeypatch.setattr(updates, "config_dir", lambda: str(tmp_path))
    manifest = _manifest(components={"service": svc("0.10.0"), "app": app("0.2.1")})
    monkeypatch.setattr(updates, "fetch_manifest", lambda url=None: manifest)
    monkeypatch.setattr(updater, "installed_state", lambda: (installed_svc(), installed_app()))
    result = updater.check_components()
    assert result["last_result"] == "update_available"
    assert result["available_components"] == {"app": "0.2.1"}
    assert [s.component for s in result["steps"]] == ["app"]
    assert "steps" not in updates.load_status()


def test_check_components_reports_no_path(tmp_path, monkeypatch):
    from ncclient.windows import updater

    monkeypatch.setattr(updates, "config_dir", lambda: str(tmp_path))
    manifest = _manifest(components={"service": svc("0.12.0", api=3, min_app=3), "app": app("0.2.0")})
    monkeypatch.setattr(updates, "fetch_manifest", lambda url=None: manifest)
    monkeypatch.setattr(updater, "installed_state", lambda: (installed_svc(), installed_app(app_api=1, requires=1)))
    result = updater.check_components()
    assert result["last_result"] == "error" and "compatible" in result["last_error"]


def test_record_component_result(tmp_path, monkeypatch):
    from ncclient.windows import updater

    monkeypatch.setattr(updates, "config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(updater, "config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(updater, "VERSION", "0.10.1")
    monkeypatch.setattr(updater.msi_products, "installed_app", lambda: {"version": "0.2.0"})
    (tmp_path / "updates").mkdir()
    pending = {"steps": [{"component": "service", "version": "0.10.1", "from_version": "0.10.0", "msi": ""},
                         {"component": "app", "version": "0.2.1", "from_version": "0.2.0", "msi": ""}],
               "log": "x.log", "started": "2026-12-11T00:00:00Z"}
    (tmp_path / "updates" / "pending-update.json").write_text(json.dumps(pending))
    updater.record_pending_result(lambda m: None)
    status = updates.load_status()
    assert status["last_install_result"] == "error" and "app 0.2.1" in status["last_install_error"]
    assert status["last_install_changes"] == {"service": "0.10.0 -> 0.10.1"}
