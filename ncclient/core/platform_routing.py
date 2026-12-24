"""
The host-routing module for this platform: ncclient.linux.routing (nftables) on Linux,
ncclient.freebsd.routing (state file + hook, see there) on FreeBSD/OPNsense, None elsewhere.

Both expose discover_available_subnets(own_tun_dev) and apply_routes(unsafe_routes, tun_dev,
debug_log=...). Imported lazily so neither platform loads the other's code.
"""
import sys
from types import ModuleType
from typing import Optional


def module() -> Optional[ModuleType]:
    if sys.platform.startswith("linux"):
        from ncclient.linux import routing
        return routing
    if sys.platform.startswith("freebsd"):
        from ncclient.freebsd import routing
        return routing
    return None
