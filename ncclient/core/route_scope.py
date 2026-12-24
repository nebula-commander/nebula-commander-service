"""
Who may use a route this node advertises, for the gateway's own firewall.

Nebula admits a route's consumers with `local_cidr: <route>` and an exit node's consumers
with `local_cidr: 0.0.0.0/0`, and the second also covers every LAN behind the gateway. So the
host firewall (the Linux nftables table, the OPNsense plugin's pf rules) scopes each route to
its own consumers by source address, and lets exit traffic reach only non-private
destinations. The server sends the sources per route
(GET /api/device/advertised-routes "sources"). Servers up to 0.9.2 don't, and then an entry
has no "sources" key and nothing is scoped.

Pure functions, no platform imports.
"""
import ipaddress
from typing import Iterable, Optional

EXIT_ROUTES = ("0.0.0.0/0", "::/0")

# Destinations an exit node does not forward to: private, shared, link-local and multicast
# space. A host on such a network behind the gateway is reached by advertising its subnet
# as a route, with its own consumers.
NOT_EXIT_V4 = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4", "240.0.0.0/4",
)
NOT_EXIT_V6 = ("::1/128", "fc00::/7", "fe80::/10", "ff00::/8")


def clean_networks(values: Iterable) -> list[str]:
    """Valid CIDRs from values, normalised, collapsed (no overlaps: nftables refuses
    overlapping intervals in a set) and sorted, IPv4 first. Anything else is dropped: these
    end up in firewall rules."""
    v4, v6 = [], []
    for v in values or []:
        try:
            n = ipaddress.ip_network(str(v).strip(), strict=False)
        except ValueError:
            continue
        (v6 if n.version == 6 else v4).append(n)
    return [str(n) for nets in (v4, v6) for n in ipaddress.collapse_addresses(nets)]


def entry_sources(entry: dict) -> Optional[list[str]]:
    """The entry's sources, cleaned, or None when the server didn't send any ("unknown")."""
    raw = entry.get("sources")
    if not isinstance(raw, list):
        return None
    return clean_networks(raw)


def by_family(nets: Iterable[str]) -> tuple[list[str], list[str]]:
    v4, v6 = [], []
    for n in nets:
        (v6 if ":" in n else v4).append(n)
    return v4, v6
