"""
What is installed on this Windows machine, as far as updates need to know. Windows
only; every function degrades to "nothing found" elsewhere so tests can monkeypatch.

Two installer layouts exist:
- "combined": the original single MSI (UpgradeCode LEGACY), service + app together.
  Updated by the legacy single-installer fields of the manifest.
- "split": the service MSI and, optionally, the app MSI (their own UpgradeCodes),
  updated per component. The service writes its own API version; the app MSI writes
  HKLM\\Software\\NebulaCommander\\App values at install time.
A device is never migrated between layouts by an automatic update; the setup
bootstrapper does that interactively.
"""
from __future__ import annotations

import sys

LEGACY_UPGRADE_CODE = "{A7B8C9D0-E1F2-4A5B-8C9D-0E1F2A3B4C5D}"
SERVICE_UPGRADE_CODE = "{3D9A6C1E-5B7F-4E28-9A41-6C0E8B2D7F13}"
APP_UPGRADE_CODE = "{8F2B5E7A-1C4D-4A96-B3E0-9D7A6C5F2E84}"
APP_REGISTRY_KEY = r"Software\NebulaCommander\App"


def related_products(upgrade_code: str) -> "list[str]":
    """Product codes of installed products with this UpgradeCode."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    msi = ctypes.windll.msi
    out, index = [], 0
    buf = ctypes.create_unicode_buffer(39)
    while True:
        rc = msi.MsiEnumRelatedProductsW(wintypes.LPCWSTR(upgrade_code), 0, index, buf)
        if rc != 0:
            break
        out.append(buf.value)
        index += 1
    return out


def installed_layout() -> str:
    """"split" | "combined" | "none"."""
    if related_products(SERVICE_UPGRADE_CODE):
        return "split"
    if related_products(LEGACY_UPGRADE_CODE):
        return "combined"
    return "none"


def installed_app() -> "dict | None":
    """{version, app_api_version, requires_service_api} of the installed app MSI, or None."""
    if sys.platform != "win32" or not related_products(APP_UPGRADE_CODE):
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, APP_REGISTRY_KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            version = winreg.QueryValueEx(k, "AppVersion")[0]
            api = int(winreg.QueryValueEx(k, "AppApiVersion")[0])
            req = int(winreg.QueryValueEx(k, "RequiresServiceApi")[0])
    except (OSError, ValueError):
        return None
    return {"version": str(version), "app_api_version": api, "requires_service_api": req}
