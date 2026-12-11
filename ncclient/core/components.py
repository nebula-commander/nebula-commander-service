"""
Component-aware updates (platform independent): the service and the desktop app are
versioned and released separately, and the signed manifest carries one entry per
component under "components" next to the legacy single-installer fields.

  components.service = {version, api_version, min_app_api_version, assets, history}
  components.app     = {version, app_api_version, requires_service_api, assets, history}

`assets` maps an asset key (e.g. "windows-amd64") to {url, sha256}; `history` lists
older releases of the same component (newest first, same fields) so a compatible pair
can still be found when the newest of one side doesn't fit the installed other side.

Compatibility between a service S and an app A:
    S.min_app_api_version <= A.app_api_version <= S.api_version
    and S.api_version >= A.requires_service_api
(The service keeps supporting the previous API version, see service_api.API_VERSION.)
"""
from __future__ import annotations

from dataclasses import dataclass

from ncclient.core.updates import is_newer, parse_version

SERVICE = "service"
APP = "app"


class NoUpdatePath(Exception):
    """No order of component installs keeps service and app compatible."""


@dataclass(frozen=True)
class Step:
    component: str
    version: str
    asset: dict  # {url, sha256}
    from_version: "str | None" = None


def compatible(service: dict, app: "dict | None") -> bool:
    """True if `service` (api_version, min_app_api_version) can serve `app`
    (app_api_version, requires_service_api). No app installed is always compatible."""
    if not app:
        return True
    try:
        return (int(service["min_app_api_version"]) <= int(app["app_api_version"]) <= int(service["api_version"])
                and int(service["api_version"]) >= int(app["requires_service_api"]))
    except (KeyError, TypeError, ValueError):
        return False


def _candidates(entry: dict, asset_key: str) -> "list[dict]":
    """The component's newest release first, then its history, that ship `asset_key`."""
    out = []
    for item in [entry] + list(entry.get("history") or []):
        if isinstance(item, dict) and parse_version(str(item.get("version", ""))) and asset_key in (item.get("assets") or {}):
            out.append(item)
    out.sort(key=lambda i: parse_version(i["version"]), reverse=True)
    return out


def _version_ge(a: str, b: str) -> bool:
    return a == b or is_newer(a, b)


def plan_updates(components: dict, asset_key: str, service_installed: dict, app_installed: "dict | None") -> "list[Step]":
    """Steps (in install order) that bring the install to the newest compatible pair.

    service_installed: {version, api_version, min_app_api_version}.
    app_installed: {version, app_api_version, requires_service_api} or None (no app:
    the app is never installed by an update, only by its own installer).
    Returns [] when up to date. Raises NoUpdatePath when an update exists but no
    install order keeps the pair compatible."""
    svc_entry = components.get(SERVICE) if isinstance(components, dict) else None
    app_entry = components.get(APP) if isinstance(components, dict) else None
    svc_cands = [c for c in _candidates(svc_entry, asset_key) if _version_ge(c["version"], service_installed["version"])] if svc_entry else []
    if not svc_cands:
        svc_cands = [None]  # nothing newer / nothing offered: keep what's installed
    if app_installed and app_entry:
        app_cands = [c for c in _candidates(app_entry, asset_key) if _version_ge(c["version"], app_installed["version"])] or [None]
    else:
        app_cands = [None]

    def svc_meta(c):
        return service_installed if c is None or c["version"] == service_installed["version"] else c

    def app_meta(c):
        return app_installed if c is None or (app_installed and c["version"] == app_installed["version"]) else c

    best = None
    for sc in svc_cands:
        for ac in app_cands:
            if not compatible(svc_meta(sc), app_meta(ac)):
                continue
            key = (parse_version((sc or service_installed)["version"]), parse_version((ac or app_installed or {"version": "0.0.0"})["version"]))
            if best is None or key > best[0]:
                best = (key, sc, ac)
    if best is None:
        raise NoUpdatePath("No newer service/app pair is compatible with what is installed")
    _, sc, ac = best
    svc_step = None
    if sc is not None and sc["version"] != service_installed["version"]:
        svc_step = Step(SERVICE, sc["version"], sc["assets"][asset_key], service_installed["version"])
    app_step = None
    if ac is not None and app_installed and ac["version"] != app_installed["version"]:
        app_step = Step(APP, ac["version"], ac["assets"][asset_key], app_installed["version"])
    steps = [s for s in (svc_step, app_step) if s]
    if len(steps) < 2:
        # a single step must keep the *other* side compatible with it
        if svc_step and not compatible(sc, app_installed):
            raise NoUpdatePath("The new service would not work with the installed app")
        if app_step and not compatible(service_installed, ac):
            raise NoUpdatePath("The new app needs a newer service")
        return steps
    for order in ([svc_step, app_step], [app_step, svc_step]):
        first = order[0]
        mid_service = sc if first.component == SERVICE else service_installed
        mid_app = ac if first.component == APP else app_installed
        if compatible(mid_service, mid_app):
            return order
    raise NoUpdatePath("No install order keeps the service and the app compatible")
