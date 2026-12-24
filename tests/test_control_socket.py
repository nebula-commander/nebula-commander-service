"""Nebula 1.12+ opens a local control socket, by default /var/run/nebula/ctl.sock for every
instance on the host. The supervisor gives each network its own, in the network's directory."""
import sys
import threading

import pytest
import yaml

from ncclient.core import config, token_store
from ncclient.core import supervisor as supervisor_mod
from ncclient.core.supervisor import Supervisor


@pytest.fixture
def sup(monkeypatch, tmp_path):
    monkeypatch.setenv("NEBULA_COMMANDER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(token_store, "_shared_dpapi_active", lambda: False)
    monkeypatch.setattr(supervisor_mod.sys, "platform", "linux")
    out = tmp_path / "out"
    out.mkdir()
    config.save_settings({"enrollments": [{"id": "aaaa1111", "server": "https://a"},
                                          {"id": "bbbb2222", "server": "https://b"}]})
    return Supervisor(str(out), 60, None, None, threading.Event(), log=lambda m: None)


def _socket(sup, eid, config_bytes):
    out = sup._socket_filter(eid)(config_bytes)
    return (yaml.safe_load(out).get("local_api") or {}).get("control", {}).get("socket")


def test_each_network_gets_its_own_socket(sup):
    a = _socket(sup, "aaaa1111", b"listen:\n  port: 0\n")
    b = _socket(sup, "bbbb2222", b"listen:\n  port: 0\n")
    assert a == str(config.enrollment_dir(sup.output_dir, "aaaa1111")) + "/ctl.sock"
    assert a != b


def test_a_socket_from_the_server_is_kept(sup):
    assert _socket(sup, "aaaa1111", b"local_api:\n  control:\n    socket: /run/x.sock\n") == "/run/x.sock"


def test_unchanged_on_windows_and_for_long_paths(sup, monkeypatch):
    monkeypatch.setattr(supervisor_mod.sys, "platform", "win32")
    assert sup._socket_filter("aaaa1111")(b"listen:\n  port: 0\n") == b"listen:\n  port: 0\n"
    monkeypatch.setattr(supervisor_mod.sys, "platform", "linux")
    sup.output_dir = "/" + "x" * 120
    assert sup._socket_filter("aaaa1111")(b"listen:\n  port: 0\n") == b"listen:\n  port: 0\n"


def test_part_of_the_config_filter(sup):
    out = sup._config_filter("aaaa1111", "a")(b"tun:\n  dev: nc-a\nlisten:\n  port: 0\n")
    assert yaml.safe_load(out)["local_api"]["control"]["socket"].endswith("/ctl.sock")
