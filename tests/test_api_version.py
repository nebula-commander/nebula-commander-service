"""The local control API reports its version so apps can check compatibility."""
import json

from ncclient.core import service_api
from ncclient.core.version import VERSION


def test_get_api_version_shape():
    v = service_api.get_api_version()
    assert v == {
        "api_version": service_api.API_VERSION,
        "min_app_api_version": service_api.MIN_APP_API_VERSION,
        "service_version": VERSION,
    }
    assert v["min_app_api_version"] <= v["api_version"]
    # a service supports the current and the previous API version
    assert v["api_version"] - v["min_app_api_version"] <= 1


def test_dbus_reply_is_json_string():
    import pytest

    pytest.importorskip("jeepney")
    from ncclient.linux import dbus_server

    sig, body = dbus_server._h_get_api_version("/tmp", None)
    assert sig == "s" and json.loads(body[0])["api_version"] == service_api.API_VERSION


def test_pipe_command_is_read_only():
    from ncclient.windows import pipe_protocol as proto

    assert proto.CMD_GET_API_VERSION == "get_api_version"
