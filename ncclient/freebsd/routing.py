"""
FreeBSD (and OPNsense) subnet-router / exit-node support for ncclient.

Same two entry points as ncclient.linux.routing, chosen by ncclient.core.platform_routing:

  - discover_available_subnets(): enumerate local interfaces (`ifconfig -a`) so the backend/UI
    can offer "advertise this subnet" choices (reported on heartbeat).
  - apply_routes(): given the CIDRs this node advertises and its tun device, make forwarding work.

Unlike Linux, ncclient does **not** write packet-filter rules here. On OPNsense the firewall owns
the whole pf ruleset and rewrites it on every filter reload, so rules loaded behind its back would
silently vanish. Instead apply_routes() publishes this Nebula device's state to a small JSON file
(routing_state_dir()/<tun_dev>.json: advertised routes, exit node, overlay networks, listen port)
and runs a hook when it changed; the OPNsense plugin's firewall hook reads those files and
registers the pass and outbound-NAT rules through OPNsense's own plugin API on every reload.

The state describes the device, not just its routes, so it is published on every poll
(PUBLISHES_DEVICE): a Nebula restart recreates the device (losing its interface group) and the
overlay address only exists once Nebula is up, and both must reach the firewall. With
NCCLIENT_IFGROUP set, the device is (re)joined to that interface group (the plugin's "Nebula"
group, which OPNsense rules can use). withdraw() removes the state when ncclient stops.

On plain FreeBSD (no hook) only IP forwarding is switched on, and NAT for an exit node is left to
the administrator, the same as for other non-Linux clients.

Never raises: a routing-automation failure is logged, not allowed to take down the poll loop.
"""
import ipaddress
import json
import os
import re
import shlex
import subprocess  # nosec B404 - shell=False with fixed or validated argv
from typing import Callable, Optional

from ncclient.core import route_scope

# cli calls apply_routes() on every poll (not only when the routes change), and withdraw() on stop.
PUBLISHES_DEVICE = True
EXIT_ROUTES = ("0.0.0.0/0", "::/0")
OPNSENSE_MARKER = "/usr/local/opnsense"
DEFAULT_STATE_DIR = "/var/run/ncclient/routing"
OPNSENSE_HOOK = "/usr/local/sbin/configctl filter reload"

_TUN_DEV_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
# Interfaces that are never something to advertise: loopback, pf logging/sync, IPsec, the
# OPNsense/FreeBSD pseudo devices.
_SKIP_PREFIXES = ("lo", "pflog", "pfsync", "enc", "ipfw", "usbus", "plip")
_NEBULA_PREFIXES = ("tun", "nebula")
_WIFI_PREFIXES = ("wlan",)


def _log(msg: str, debug_log: Optional[Callable[[str], None]] = None) -> None:
    if debug_log:
        debug_log(msg)


def is_opnsense() -> bool:
    return os.path.isdir(OPNSENSE_MARKER)


def routing_state_dir() -> str:
    """Where apply_routes() publishes the desired routing state (one JSON file per tun device)."""
    return os.environ.get("NCCLIENT_ROUTING_STATE_DIR") or DEFAULT_STATE_DIR


def _hook_argv() -> Optional[list[str]]:
    """Command run after the routing state changed: NCCLIENT_ROUTES_HOOK if set (empty disables),
    else OPNsense's filter reload on OPNsense, else nothing."""
    hook = os.environ.get("NCCLIENT_ROUTES_HOOK")
    if hook is None:
        hook = OPNSENSE_HOOK if is_opnsense() else ""
    hook = hook.strip()
    return shlex.split(hook) if hook else None


def _run(argv: list[str], timeout: float = 30) -> "subprocess.CompletedProcess | None":
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)  # nosec B603
    except (subprocess.SubprocessError, OSError):
        return None


# --- Discovery -----------------------------------------------------------------------

def _netmask_prefix(mask: str) -> Optional[int]:
    """`ifconfig` prints IPv4 netmasks as hex (0xffffff00); accept dotted quads too."""
    try:
        if mask.startswith("0x"):
            value = int(mask, 16)
        else:
            value = int(ipaddress.IPv4Address(mask))
        return bin(value).count("1")
    except ValueError:
        return None


def parse_ifconfig(output: str) -> list[dict]:
    """Parse `ifconfig -a` into [{name, ether, inet: [cidr...], groups: [...]}], in order."""
    ifaces: list[dict] = []
    cur: Optional[dict] = None
    for line in output.splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+): flags=", line)
        if m:
            cur = {"name": m.group(1), "ether": False, "inet": [], "groups": []}
            ifaces.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("ether "):
            cur["ether"] = True
        elif s.startswith("groups:"):
            cur["groups"] = s.split()[1:]
        elif s.startswith("inet "):
            m = re.match(r"inet (\d+\.\d+\.\d+\.\d+)(?:/(\d+))?(?:.*?netmask (\S+))?", s)
            if not m:
                continue
            prefix = int(m.group(2)) if m.group(2) else (_netmask_prefix(m.group(3)) if m.group(3) else None)
            if prefix is None:
                continue
            try:
                net = ipaddress.ip_interface(f"{m.group(1)}/{prefix}").network
            except ValueError:
                continue
            if net.is_link_local or net.is_loopback:
                continue
            cur["inet"].append(str(net))
    return ifaces


def _classify(iface: dict) -> Optional[str]:
    name = iface["name"]
    if name.startswith(_SKIP_PREFIXES):
        return None
    if "tun" in iface["groups"] or name.startswith(_NEBULA_PREFIXES):
        return "nebula"
    if name.startswith(_WIFI_PREFIXES) or "wlan" in iface["groups"]:
        return "wifi"
    if iface["ether"]:
        return "ethernet"
    return None


def discover_available_subnets(own_tun_dev: Optional[str] = None) -> list[dict]:
    """
    Interfaces with an IPv4 network an admin might want to advertise, in the same
    [{interface, cidr, kind}] shape as ncclient.linux.routing. Best-effort, never raises.
    own_tun_dev (this node's own Nebula device) is excluded.
    """
    r = _run(["/sbin/ifconfig", "-a"], timeout=10)
    if r is None or r.returncode != 0:
        return []
    subnets: list[dict] = []
    for iface in parse_ifconfig(r.stdout or ""):
        if own_tun_dev and iface["name"] == own_tun_dev:
            continue
        kind = _classify(iface)
        if not kind or not iface["inet"]:
            continue
        subnets.append({"interface": iface["name"], "cidr": iface["inet"][0], "kind": kind})
    return subnets


# --- Applying -------------------------------------------------------------------------

def _state_path(tun_dev: str) -> str:
    return os.path.join(routing_state_dir(), f"{tun_dev}.json")


def _write_state(path: str, state: dict) -> bool:
    """Write the state file atomically; True if its content changed."""
    content = json.dumps(state, indent=2, sort_keys=True) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def _set_forwarding(routes: list[str], debug_log: Optional[Callable[[str], None]]) -> None:
    """Plain FreeBSD only (OPNsense manages forwarding itself). Never switched back off, like
    the Linux side: something else on the host may rely on it."""
    want = ["net.inet.ip.forwarding=1"]
    if any(":" in r for r in routes):
        want.append("net.inet6.ip6.forwarding=1")
    for kv in want:
        r = _run(["/sbin/sysctl", kv], timeout=5)
        if r is None or r.returncode != 0:
            _log(f"sysctl {kv} failed: {(r.stderr if r else '').strip()}", debug_log)


def _device_details(tun_dev: str) -> Optional[dict]:
    """The device as `ifconfig` sees it right now, or None if it doesn't exist (yet)."""
    r = _run(["/sbin/ifconfig", tun_dev], timeout=10)
    if r is None or r.returncode != 0:
        return None
    parsed = parse_ifconfig(r.stdout or "")
    return parsed[0] if parsed else None


def _ensure_group(tun_dev: str, details: Optional[dict], debug_log: Optional[Callable[[str], None]]) -> None:
    group = (os.environ.get("NCCLIENT_IFGROUP") or "").strip()
    if not group or details is None or group in details["groups"]:
        return
    if not _TUN_DEV_RE.match(group) or group[-1].isdigit():   # pf: group names must not end in a digit
        _log(f"NCCLIENT_IFGROUP {group!r} is not a usable interface group name", debug_log)
        return
    r = _run(["/sbin/ifconfig", tun_dev, "group", group], timeout=10)
    if r is None or r.returncode != 0:
        _log(f"ifconfig {tun_dev} group {group} failed: {(r.stderr if r else '').strip()}", debug_log)
    else:
        details["groups"].append(group)


def _run_hook(debug_log: Optional[Callable[[str], None]]) -> None:
    argv = _hook_argv()
    if not argv:
        return
    r = _run(argv, timeout=120)
    if r is None or r.returncode != 0:
        _log(f"routing hook {' '.join(argv)!r} failed: {((r.stderr or r.stdout) if r else '').strip()}", debug_log)
    else:
        _log(f"routing hook ran: {' '.join(argv)}", debug_log)


def withdraw(tun_dev: str, debug_log: Optional[Callable[[str], None]] = None) -> None:
    """ncclient is stopping (or leaving the network): drop the device's state, so the plugin
    drops its rules. Never raises."""
    try:
        if not tun_dev or not _TUN_DEV_RE.match(tun_dev):
            return
        path = _state_path(tun_dev)
        if os.path.exists(path):
            os.remove(path)
            _run_hook(debug_log)
    except Exception as e:
        _log(f"withdrawing routing state failed: {e}", debug_log)


def apply_routes(
    unsafe_routes: list[dict],
    tun_dev: str,
    debug_log: Optional[Callable[[str], None]] = None,
    listen_port: Optional[int] = None,
) -> None:
    """
    Idempotent and cheap (one `ifconfig`, one file compare): publish the device's state with
    this node's advertised CIDRs (possibly none) and run the hook when the state changed.
    listen_port: Nebula's configured UDP port (0 = random), for the firewall's WAN rule.
    Never raises.
    """
    try:
        if not tun_dev or not _TUN_DEV_RE.match(tun_dev):
            _log(f"Not applying subnet routing: unusable tun device name {tun_dev!r}", debug_log)
            return
        routes: list[str] = []
        # Per route, its consumers' source CIDRs (route_scope), or None when the server didn't
        # send them: the plugin then scopes each route to the device's own overlay network.
        sources: Optional[dict[str, list[str]]] = None
        for entry in unsafe_routes or []:
            try:
                route = str(ipaddress.ip_network(str(entry.get("route") or ""), strict=False))
            except ValueError:
                _log(f"Skipping invalid advertised route {entry!r}", debug_log)
                continue
            routes.append(route)
            entry_sources = route_scope.entry_sources(entry)
            if entry_sources is not None:
                sources = sources or {}
                sources[route] = route_scope.clean_networks(sources.get(route, []) + entry_sources)
        routes = sorted(set(routes))
        details = _device_details(tun_dev)
        _ensure_group(tun_dev, details, debug_log)
        # Only what the firewall needs, and nothing that changes on its own (no timestamps):
        # every content change costs a filter reload.
        changed = _write_state(_state_path(tun_dev), {
            "tun_dev": tun_dev,
            "device_present": details is not None,
            "overlay_networks": details["inet"] if details else [],
            "listen_port": int(listen_port) if isinstance(listen_port, int) and 0 <= listen_port <= 65535 else None,
            "routes": [r for r in routes if r not in EXIT_ROUTES],
            "exit_node": any(r in EXIT_ROUTES for r in routes),
            "exit_routes": [r for r in routes if r in EXIT_ROUTES],
            "sources": sources,
        })
        if not is_opnsense() and routes:
            _set_forwarding(routes, debug_log)
            if any(r in EXIT_ROUTES for r in routes):
                _log("exit node on plain FreeBSD: configure NAT (pf nat-on) for the overlay yourself", debug_log)
        if changed:
            _run_hook(debug_log)
    except Exception as e:  # never take down the poll loop
        _log(f"applying advertised routes failed: {e}", debug_log)
