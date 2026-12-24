"""
FreeBSD / OPNsense host routing (ncclient.freebsd.routing): interface discovery from
`ifconfig -a`, and apply_routes() publishing the advertised CIDRs as a per-device state file
for the OPNsense plugin instead of touching pf itself.
"""
import json
import os
import subprocess
import sys
import types

import pytest

from ncclient.core import platform_routing
from ncclient.freebsd import routing

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _ifconfig_fixture() -> str:
    with open(os.path.join(FIXTURES, "freebsd-opnsense-ifconfig.txt"), encoding="utf-8") as f:
        return f.read()


def test_parse_ifconfig_hex_netmask_and_groups():
    ifaces = {i["name"]: i for i in routing.parse_ifconfig(_ifconfig_fixture())}
    assert ifaces["vtnet1"]["inet"] == ["192.168.56.0/24"]
    assert ifaces["vtnet1"]["ether"] is True
    assert ifaces["lo0"]["inet"] == []          # loopback dropped
    assert "tun" in ifaces["office"]["groups"]  # a Nebula device named after its network


def test_discover_skips_own_tun_and_pseudo_devices(monkeypatch):
    monkeypatch.setattr(
        routing, "_run",
        lambda argv, timeout=30: subprocess.CompletedProcess(argv, 0, _ifconfig_fixture(), ""),
    )
    got = routing.discover_available_subnets(own_tun_dev="office")
    names = [s["interface"] for s in got]
    assert {"interface": "vtnet1", "cidr": "192.168.56.0/24", "kind": "ethernet"} in got
    assert {"interface": "vtnet0", "cidr": "172.30.0.0/24", "kind": "ethernet"} in got
    assert "office" not in names                       # own overlay device
    assert not any(n.startswith(("lo", "pflog", "pfsync", "enc")) for n in names)
    # another Nebula network on the same host is still offered, as kind "nebula"
    assert {"interface": "lab", "cidr": "10.77.0.0/16", "kind": "nebula"} in got


def test_discover_never_raises(monkeypatch):
    monkeypatch.setattr(routing, "_run", lambda argv, timeout=30: None)
    assert routing.discover_available_subnets() == []


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NCCLIENT_ROUTING_STATE_DIR", str(tmp_path / "routing"))
    return tmp_path / "routing"


def _capture_hook(monkeypatch, opnsense: bool):
    calls = []
    monkeypatch.setattr(routing, "is_opnsense", lambda: opnsense)

    def fake_run(argv, timeout=30):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(routing, "_run", fake_run)
    return calls


def test_apply_writes_state_and_reloads_filter_on_opnsense(state_dir, monkeypatch):
    monkeypatch.delenv("NCCLIENT_ROUTES_HOOK", raising=False)
    calls = _capture_hook(monkeypatch, opnsense=True)
    routing.apply_routes([{"route": "192.168.56.1/24"}, {"route": "0.0.0.0/0"}], "office")
    state = json.loads((state_dir / "office.json").read_text())
    assert state["routes"] == ["192.168.56.0/24"]        # host bits dropped, exit route split out
    assert state["exit_node"] is True and state["exit_routes"] == ["0.0.0.0/0"]
    assert calls == [["/usr/local/sbin/configctl", "filter", "reload"]]   # no sysctl on OPNsense

    # unchanged state: no second reload
    routing.apply_routes([{"route": "0.0.0.0/0"}, {"route": "192.168.56.0/24"}], "office")
    assert len(calls) == 1

    # routes withdrawn: file removed, filter reloaded so the plugin drops the rules
    routing.apply_routes([], "office")
    assert not (state_dir / "office.json").exists()
    assert len(calls) == 2


def test_apply_plain_freebsd_enables_forwarding_without_hook(state_dir, monkeypatch):
    monkeypatch.delenv("NCCLIENT_ROUTES_HOOK", raising=False)
    calls = _capture_hook(monkeypatch, opnsense=False)
    routing.apply_routes([{"route": "10.1.0.0/16"}, {"route": "::/0"}], "lab")
    assert ["/sbin/sysctl", "net.inet.ip.forwarding=1"] in calls
    assert ["/sbin/sysctl", "net.inet6.ip6.forwarding=1"] in calls
    assert not any(c[0].endswith("configctl") for c in calls)


def test_apply_custom_hook_and_disabled_hook(state_dir, monkeypatch):
    calls = _capture_hook(monkeypatch, opnsense=True)
    monkeypatch.setenv("NCCLIENT_ROUTES_HOOK", "/usr/local/bin/my-hook --reload")
    routing.apply_routes([{"route": "10.2.0.0/16"}], "office")
    assert calls == [["/usr/local/bin/my-hook", "--reload"]]
    monkeypatch.setenv("NCCLIENT_ROUTES_HOOK", "")
    routing.apply_routes([{"route": "10.3.0.0/16"}], "office")
    assert len(calls) == 1   # empty hook disables it; the state file still changed
    assert json.loads((state_dir / "office.json").read_text())["routes"] == ["10.3.0.0/16"]


def test_apply_rejects_unsafe_tun_dev_and_never_raises(state_dir, monkeypatch):
    _capture_hook(monkeypatch, opnsense=True)
    routing.apply_routes([{"route": "10.0.0.0/8"}], "../etc")
    assert not state_dir.exists()
    monkeypatch.setattr(routing, "_write_state", lambda *a: (_ for _ in ()).throw(OSError("ro fs")))
    routing.apply_routes([{"route": "10.0.0.0/8"}], "office")   # logged, not raised


def test_platform_dispatch(monkeypatch):
    monkeypatch.setattr(sys, "platform", "freebsd15")
    assert platform_routing.module() is routing
    monkeypatch.setattr(sys, "platform", "linux")
    from ncclient.linux import routing as linux_routing
    assert platform_routing.module() is linux_routing
    monkeypatch.setattr(sys, "platform", "darwin")
    assert platform_routing.module() is None


def test_os_platform_reports_opnsense(monkeypatch):
    from ncclient import cli
    monkeypatch.setattr(sys, "platform", "freebsd15")
    monkeypatch.setattr(routing, "is_opnsense", lambda: True)
    assert cli._detect_os_platform() == "opnsense"
    monkeypatch.setattr(routing, "is_opnsense", lambda: False)
    assert cli._detect_os_platform() == "freebsd"


def test_dns_is_skipped_on_freebsd(monkeypatch):
    from ncclient.core import dns_apply
    monkeypatch.setattr(sys, "platform", "freebsd15")
    monkeypatch.setattr(dns_apply, "_apply_linux", lambda *a, **k: pytest.fail("Linux DNS path on FreeBSD"))
    monkeypatch.setattr(dns_apply, "_remove_linux", lambda *a, **k: pytest.fail("Linux DNS path on FreeBSD"))
    cfg = {"domain": "office.nebula", "dns_servers": ["10.88.0.1"]}
    assert dns_apply.apply_split_horizon_dns(config_dict=cfg, tun_dev="office") is False
    assert dns_apply.remove_split_horizon_dns("office") is True
    assert dns_apply.ensure_split_horizon_dns(cfg, "office") is False


def test_auto_update_unsupported_on_freebsd(monkeypatch):
    from ncclient.core import updates
    monkeypatch.setattr(sys, "platform", "freebsd15")
    monkeypatch.setenv("NEBULA_COMMANDER_INSTALL_KIND", "package")   # must not reach the Linux timer code
    assert updates.install_kind() == "unsupported"
