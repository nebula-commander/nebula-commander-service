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


OFFICE_IFCONFIG = """office: flags=1008043<UP,BROADCAST,RUNNING,MULTICAST,LOWER_UP> metric 0 mtu 1300
\toptions=4080000<LINKSTATE,MEXTPG>
\tinet 10.88.0.2 netmask 0xffffff00 broadcast 10.88.0.255
\tgroups: tun
"""


def _capture(monkeypatch, opnsense: bool, device_up: bool = True):
    """Fake the host: `ifconfig office` answers as a running Nebula device (or not), and
    every other command is recorded."""
    calls = []
    monkeypatch.setattr(routing, "is_opnsense", lambda: opnsense)

    def fake_run(argv, timeout=30):
        if argv[:1] == ["/sbin/ifconfig"] and len(argv) == 2:
            if device_up and argv[1] == "office":
                return subprocess.CompletedProcess(argv, 0, OFFICE_IFCONFIG, "")
            return subprocess.CompletedProcess(argv, 1, "", "does not exist")
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(routing, "_run", fake_run)
    return calls


RELOAD = ["/usr/local/sbin/configctl", "filter", "reload"]


def test_apply_publishes_device_state_and_reloads_only_on_change(state_dir, monkeypatch):
    monkeypatch.delenv("NCCLIENT_ROUTES_HOOK", raising=False)
    monkeypatch.delenv("NCCLIENT_IFGROUP", raising=False)
    calls = _capture(monkeypatch, opnsense=True)
    routing.apply_routes([{"route": "192.168.56.1/24"}, {"route": "0.0.0.0/0"}], "office", listen_port=4242)
    state = json.loads((state_dir / "office.json").read_text())
    assert state == {
        "tun_dev": "office",
        "device_present": True,
        "overlay_networks": ["10.88.0.0/24"],
        "listen_port": 4242,
        "routes": ["192.168.56.0/24"],          # host bits dropped, exit route split out
        "exit_node": True,
        "exit_routes": ["0.0.0.0/0"],
        "sources": None,                         # server sent none: unknown, not "no one"
    }
    assert calls == [RELOAD]                      # no sysctl on OPNsense

    # every poll calls apply_routes; unchanged state must not reload the filter again
    routing.apply_routes([{"route": "0.0.0.0/0"}, {"route": "192.168.56.0/24"}], "office", listen_port=4242)
    assert calls == [RELOAD]

    # routes withdrawn by the admin: the device stays published (its group rules still apply)
    routing.apply_routes([], "office", listen_port=4242)
    state = json.loads((state_dir / "office.json").read_text())
    assert state["routes"] == [] and state["exit_node"] is False and state["device_present"] is True
    assert calls == [RELOAD, RELOAD]

    # ncclient stops: state removed, filter reloaded so the plugin drops the rules
    routing.withdraw("office")
    assert not (state_dir / "office.json").exists()
    assert calls == [RELOAD, RELOAD, RELOAD]
    routing.withdraw("office")                    # already gone: nothing to reload
    assert len(calls) == 3


def test_device_appearing_later_is_a_change(state_dir, monkeypatch):
    monkeypatch.delenv("NCCLIENT_ROUTES_HOOK", raising=False)
    calls = _capture(monkeypatch, opnsense=True, device_up=False)
    routing.apply_routes([{"route": "192.168.56.0/24"}], "office", listen_port=0)
    state = json.loads((state_dir / "office.json").read_text())
    assert state["device_present"] is False and state["overlay_networks"] == []
    assert calls == [RELOAD]
    later = _capture(monkeypatch, opnsense=True, device_up=True)
    routing.apply_routes([{"route": "192.168.56.0/24"}], "office", listen_port=0)
    assert json.loads((state_dir / "office.json").read_text())["overlay_networks"] == ["10.88.0.0/24"]
    assert later == [RELOAD]   # the overlay address showing up is a change the firewall must see


def test_device_joins_interface_group(state_dir, monkeypatch):
    monkeypatch.setenv("NCCLIENT_ROUTES_HOOK", "")
    monkeypatch.setenv("NCCLIENT_IFGROUP", "nebula")
    calls = _capture(monkeypatch, opnsense=True)
    routing.apply_routes([], "office")
    assert ["/sbin/ifconfig", "office", "group", "nebula"] in calls
    monkeypatch.setenv("NCCLIENT_IFGROUP", "nebula1")   # pf group names can't end in a digit
    calls.clear()
    routing.apply_routes([], "office")
    assert not any("group" in c for c in calls)


def test_apply_plain_freebsd_enables_forwarding_without_hook(state_dir, monkeypatch):
    monkeypatch.delenv("NCCLIENT_ROUTES_HOOK", raising=False)
    calls = _capture(monkeypatch, opnsense=False)
    routing.apply_routes([{"route": "10.1.0.0/16"}, {"route": "::/0"}], "office")
    assert ["/sbin/sysctl", "net.inet.ip.forwarding=1"] in calls
    assert ["/sbin/sysctl", "net.inet6.ip6.forwarding=1"] in calls
    assert not any(c[0].endswith("configctl") for c in calls)


def test_apply_custom_hook_and_disabled_hook(state_dir, monkeypatch):
    calls = _capture(monkeypatch, opnsense=True)
    monkeypatch.setenv("NCCLIENT_ROUTES_HOOK", "/usr/local/bin/my-hook --reload")
    routing.apply_routes([{"route": "10.2.0.0/16"}], "office")
    assert calls == [["/usr/local/bin/my-hook", "--reload"]]
    monkeypatch.setenv("NCCLIENT_ROUTES_HOOK", "")
    routing.apply_routes([{"route": "10.3.0.0/16"}], "office")
    assert len(calls) == 1   # empty hook disables it; the state file still changed
    assert json.loads((state_dir / "office.json").read_text())["routes"] == ["10.3.0.0/16"]


def test_apply_rejects_unsafe_tun_dev_and_never_raises(state_dir, monkeypatch):
    _capture(monkeypatch, opnsense=True)
    routing.apply_routes([{"route": "10.0.0.0/8"}], "../etc")
    assert not state_dir.exists()
    monkeypatch.setattr(routing, "_write_state", lambda *a: (_ for _ in ()).throw(OSError("ro fs")))
    routing.apply_routes([{"route": "10.0.0.0/8"}], "office")   # logged, not raised
    routing.withdraw("../etc")


def test_cli_listen_port_and_withdraw_helpers(tmp_path, monkeypatch):
    from ncclient import cli
    (tmp_path / "config.yaml").write_text("listen:\n  host: 0.0.0.0\n  port: 4242\n")
    assert cli._config_listen_port(str(tmp_path)) == 4242
    assert cli._config_listen_port(str(tmp_path / "missing")) is None
    seen = []
    fake = types.SimpleNamespace(
        PUBLISHES_DEVICE=True,
        withdraw=lambda dev, debug_log=None: seen.append(("withdraw", dev)),
        apply_routes=lambda *a, **k: seen.append(("apply", a)),
    )
    monkeypatch.setattr(cli.platform_routing, "module", lambda: fake)
    cli._withdraw_host_routing("office", None, None)     # publishing platforms withdraw even without routes
    assert seen == [("withdraw", "office")]
    fake_linux = types.SimpleNamespace(apply_routes=lambda routes, dev, debug_log=None: seen.append(("apply", routes, dev)))
    monkeypatch.setattr(cli.platform_routing, "module", lambda: fake_linux)
    cli._withdraw_host_routing("office", None, None)     # Linux: nothing installed, nothing to clear
    cli._withdraw_host_routing("office", ["10.0.0.0/8"], None)
    assert seen[1:] == [("apply", [], "office")]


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


def test_apply_publishes_route_sources(state_dir, monkeypatch):
    monkeypatch.delenv("NCCLIENT_ROUTES_HOOK", raising=False)
    monkeypatch.delenv("NCCLIENT_IFGROUP", raising=False)
    _capture(monkeypatch, opnsense=True)
    routing.apply_routes([
        {"route": "192.168.56.0/24", "sources": ["10.88.0.3/32", "10.88.0.3", "bogus", "172.20.0.0/24"]},
        {"route": "0.0.0.0/0", "sources": ["10.88.0.4/32"]},
        {"route": "10.50.0.0/16", "sources": []},
    ], "office")
    state = json.loads((state_dir / "office.json").read_text())
    assert state["sources"] == {
        "192.168.56.0/24": ["10.88.0.3/32", "172.20.0.0/24"],   # cleaned, de-duplicated
        "0.0.0.0/0": ["10.88.0.4/32"],
        "10.50.0.0/16": [],                                      # no consumers: no one
    }
