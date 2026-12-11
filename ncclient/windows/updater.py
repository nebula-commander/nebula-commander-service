"""
Automatic updates for the Windows install (install kind "windows", ncclient/core/updates.py).

A thread in the service (service.py) sleeps until a random moment in the configured
window, checks the signed manifest and, if there's a newer release and automatic
updates are on - or right away when an administrator clicks "Install now" (a plain
"Check now" only checks):
  1. downloads the MSI named in the manifest into %ProgramData%\\nebula-commander\\
     updates\\ (SYSTEM/Administrators-only, see harden.py),
  2. checks its SHA-256 against the signed manifest,
  3. records pending-update.json, and
  4. starts msiexec detached from the service (its own process tree, outside the
     service's job), because the MSI stops this service while it upgrades it.
When the upgraded service starts, record_pending_result() compares the running
version with what was being installed and records success or failure.

Progress (install_phase "downloading" with byte counts, then "installing") goes into
update-status.json for the desktop app's progress bar - see updates.set_phase().
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import subprocess  # nosec B404 - fixed msiexec argv, no shell
import threading
import time
from typing import Callable, Optional

from ncclient.core import components, updates
from ncclient.core.config import config_dir
from ncclient.core.version import VERSION, is_dev_build
from ncclient.windows import msi_products

ASSET_KEY = "windows-amd64"  # the only MSI there is; it also runs on ARM64
_HTTP_TIMEOUT = 60
_IDLE_RECHECK = 3600  # seconds; re-read settings at least this often while off
_PROGRESS_EVERY = 0.5  # seconds between download-progress writes

# Process creation flags for a child that must outlive this service.
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def updates_dir() -> str:
    return os.path.join(config_dir(), "updates")


def _pending_path() -> str:
    return os.path.join(updates_dir(), "pending-update.json")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def download_verified(url: str, sha256: str, dest: str,
                      progress: "Optional[Callable[[int, int], None]]" = None) -> None:
    """Stream url to dest, keeping it only if its SHA-256 matches the signed manifest.
    progress(done, total) is called now and then (total is 0 when unknown)."""
    import requests

    part = dest + ".part"
    h = hashlib.sha256()
    try:
        with requests.get(url, headers={"User-Agent": f"ncclient/{VERSION}"}, timeout=_HTTP_TIMEOUT, stream=True) as r:
            r.raise_for_status()
            try:
                total = int(r.headers.get("Content-Length") or 0)
            except ValueError:
                total = 0
            done, last = 0, 0.0
            with open(part, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    h.update(chunk)
                    f.write(chunk)
                    done += len(chunk)
                    if progress and time.monotonic() - last >= _PROGRESS_EVERY:
                        last = time.monotonic()
                        progress(done, total)
            if progress:
                progress(done, total or done)
    except Exception as e:
        _unlink(part)
        raise updates.UpdateError(f"Download failed ({url}): {e}") from e
    if h.hexdigest() != sha256:
        _unlink(part)
        raise updates.UpdateError("The downloaded installer doesn't match the signed manifest - discarded")
    os.replace(part, dest)


def _unlink(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _clean_old_installers(keep: str) -> None:
    try:
        for name in os.listdir(updates_dir()):
            path = os.path.join(updates_dir(), name)
            if path != keep and name.lower().endswith((".msi", ".part")):
                _unlink(path)
    except OSError:
        pass


def msiexec_argv(msi: str, log: str) -> "list[str]":
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return [os.path.join(system_root, "System32", "msiexec.exe"), "/i", msi, "/qn", "/norestart", "/l*v", log]


def start_install(manifest: dict, log: Callable[[str], None]) -> dict:
    """Download, verify and launch the MSI for `manifest`. Returns the pending record."""
    asset = (manifest.get("assets") or {}).get(ASSET_KEY)
    if not asset:
        raise updates.UpdateError(f"The update manifest has no {ASSET_KEY} installer")
    os.makedirs(updates_dir(), exist_ok=True)
    version = manifest["version"]
    msi = os.path.join(updates_dir(), f"NebulaCommander-{version}.msi")
    if not (os.path.isfile(msi) and _sha256_file(msi) == asset["sha256"]):
        updates.set_phase("downloading", version, download_done=0, download_total=0)
        download_verified(asset["url"], asset["sha256"], msi, progress=lambda done, total: updates.set_phase(
            "downloading", version, download_done=done, download_total=total))
    _clean_old_installers(keep=msi)
    # From here the MSI stops this service; the upgraded one records the outcome.
    updates.set_phase("installing", version)
    msi_log = os.path.join(updates_dir(), f"install-{version}.log")
    pending = {"version": version, "from_version": VERSION, "msi": msi, "log": msi_log,
               "started": updates._now_iso()}
    with open(_pending_path(), "w", encoding="utf-8") as f:
        json.dump(pending, f, indent=2)
    log(f"Auto-update: installing Nebula Commander {version} (log: {msi_log})")
    flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(  # nosec B603 - fixed argv: msiexec + our verified MSI
            msiexec_argv(msi, msi_log), creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB,
            close_fds=True, cwd=updates_dir(),
        )
    except PermissionError:
        # In a job that forbids breakaway: still detached, which is enough when the
        # job doesn't kill its processes on close (the SCM doesn't put services in one).
        subprocess.Popen(  # nosec B603
            msiexec_argv(msi, msi_log), creationflags=flags, close_fds=True, cwd=updates_dir(),
        )
    return pending


# --- split installs (service MSI + app MSI, versioned separately) ------------------------

def installed_state() -> "tuple[dict, dict | None]":
    """(service meta, app meta or None) in the shape components.plan_updates wants."""
    from ncclient.core import service_api

    service = {"version": VERSION, "api_version": service_api.API_VERSION,
               "min_app_api_version": service_api.MIN_APP_API_VERSION}
    return service, msi_products.installed_app()


def check_components(kind: str = "windows") -> dict:
    """Like updates.check(), for a split install: fetch + verify the manifest, work out
    which component updates (if any) apply, and record the result in update-status.json.
    The result carries "steps" (not persisted) when there is something to install."""
    status = updates.load_status()
    status["last_check"] = updates._now_iso()
    try:
        manifest = updates.fetch_manifest()
        comps = manifest.get("components") or {}
        service, app = installed_state()
        steps = components.plan_updates(comps, ASSET_KEY, service, app)
    except (updates.UpdateError, components.NoUpdatePath) as e:
        status.update(last_result="error", last_error=str(e))
        updates.save_status(status)
        return status
    latest = (comps.get(components.SERVICE) or {}).get("version") or manifest["version"]
    changes = {s_.component: s_.version for s_ in steps}
    status.update(last_result="update_available" if steps else "up_to_date", last_error=None,
                  latest_version=latest, available_version=(changes.get(components.SERVICE) or changes.get(components.APP)),
                  available_components=changes or None)
    status.pop("instructions", None)
    updates.save_status(status)
    return {**status, "steps": steps} if steps else status


def _msi_name(step: "components.Step") -> str:
    return f"NebulaCommander-{step.component}-{step.version}.msi"


def start_component_install(steps: "list[components.Step]", log: Callable[[str], None]) -> dict:
    """Download and verify every MSI first, then run them one after another from a single
    detached cmd.exe (the service MSI stops this service, so the chain can't be ours).
    Stops at the first failing step. Returns the pending record."""
    os.makedirs(updates_dir(), exist_ok=True)
    target = steps[0].version
    paths = []
    for step in steps:
        msi = os.path.join(updates_dir(), _msi_name(step))
        if not (os.path.isfile(msi) and _sha256_file(msi) == step.asset["sha256"]):
            updates.set_phase("downloading", target, download_done=0, download_total=0)
            download_verified(step.asset["url"], step.asset["sha256"], msi, progress=lambda done, total: updates.set_phase(
                "downloading", target, download_done=done, download_total=total))
        paths.append(msi)
    _clean_old_installers_except(paths)
    updates.set_phase("installing", target)
    msi_log = os.path.join(updates_dir(), f"install-{'+'.join(s_.component + '-' + s_.version for s_ in steps)}.log")
    pending = {"steps": [{"component": s_.component, "version": s_.version, "from_version": s_.from_version, "msi": m}
                         for s_, m in zip(steps, paths)],
               "log": msi_log, "started": updates._now_iso(),
               # legacy keys: the service step (or the first step) so older bookkeeping still reads it
               "version": target, "from_version": steps[0].from_version, "msi": paths[0]}
    with open(_pending_path(), "w", encoding="utf-8") as f:
        json.dump(pending, f, indent=2)
    log("Auto-update: installing " + ", ".join(f"{s_.component} {s_.version}" for s_ in steps) + f" (log: {msi_log})")
    chain = chain_command(paths, msi_log)
    flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(chain, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB, close_fds=True, cwd=updates_dir())  # nosec B603 - our verified MSIs, no shell
    except PermissionError:
        subprocess.Popen(chain, creationflags=flags, close_fds=True, cwd=updates_dir())  # nosec B603
    return pending


def chain_command(msis: "list[str]", log: str) -> str:
    """One command line: msiexec for each MSI, `&&`-chained so a failure stops the rest."""
    parts = [subprocess.list2cmdline(msiexec_argv(m, log)) for m in msis]
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return f'{os.path.join(system_root, "System32", "cmd.exe")} /s /c "' + " && ".join(parts) + '"'


def _clean_old_installers_except(keep: "list[str]") -> None:
    try:
        for name in os.listdir(updates_dir()):
            path = os.path.join(updates_dir(), name)
            if path not in keep and name.lower().endswith((".msi", ".part")):
                _unlink(path)
    except OSError:
        pass


def record_pending_result(log: Callable[[str], None]) -> None:
    """Called at service start: did the install we launched last time succeed?"""
    try:
        with open(_pending_path(), "r", encoding="utf-8") as f:
            pending = json.load(f)
    except (OSError, ValueError):
        return
    status = updates.clear_phase(updates.load_status())
    if pending.get("steps"):
        _record_component_result(pending, status, log)
        return
    target = pending.get("version")
    if VERSION == target:
        status.update(last_install_result="updated", last_install_error=None,
                      last_install_changes={"Nebula Commander": f"{pending.get('from_version')} -> {target}"},
                      available_version=None, last_result="up_to_date")
        log(f"Auto-update: now running {target}")
        _unlink(pending.get("msi", ""))
    elif VERSION == pending.get("from_version"):
        # The service restarted without the upgrade having happened (MSI failed and
        # rolled back, or hasn't run). Leave the MSI so the next window can retry.
        status.update(last_install_result="error",
                      last_install_error=f"Installing {target} failed - see {pending.get('log')}")
        log(f"Auto-update: installing {target} failed - see {pending.get('log')}")
    else:
        status.update(last_install_result="updated", last_install_error=None)
    status["last_install_attempt"] = pending.get("started")
    updates.save_status(status)
    _unlink(_pending_path())


def _record_component_result(pending: dict, status: dict, log: Callable[[str], None]) -> None:
    """Outcome of a multi-MSI install: each step is judged by what is installed now."""
    app = msi_products.installed_app()
    changes, failed = {}, []
    for step in pending["steps"]:
        now = VERSION if step["component"] == components.SERVICE else (app or {}).get("version")
        if now == step["version"]:
            changes[step["component"]] = f"{step.get('from_version')} -> {step['version']}"
            _unlink(step.get("msi", ""))
        else:
            failed.append(f"{step['component']} {step['version']}")
    if failed:
        status.update(last_install_result="error",
                      last_install_error=f"Installing {', '.join(failed)} failed - see {pending.get('log')}")
        log(f"Auto-update: installing {', '.join(failed)} failed - see {pending.get('log')}")
    else:
        status.update(last_install_result="updated", last_install_error=None, available_version=None,
                      available_components=None, last_result="up_to_date")
        log("Auto-update: " + ", ".join(f"{k} {v}" for k, v in changes.items()))
    if changes:
        status["last_install_changes"] = changes
    status["last_install_attempt"] = pending.get("started")
    updates.save_status(status)
    _unlink(_pending_path())


class Updater(threading.Thread):
    """Sleeps until the next window slot, then checks and (if on) installs."""

    def __init__(self, stop_event: threading.Event, log: Callable[[str], None]) -> None:
        super().__init__(name="auto-update", daemon=True)
        self._stop_event = stop_event
        self._log = log
        self._wake = threading.Event()
        self._run_now: "str | None" = None
        self._lock = threading.Lock()

    # --- ServiceHooks side -----------------------------------------------------------

    def reschedule(self) -> None:
        self._wake.set()

    def check_now(self) -> None:
        """Check only - an available update is installed by install_now() or in the window."""
        self._request("check")

    def install_now(self) -> None:
        """Check, then install an available update right away (automatic updates on or off)."""
        self._request("install")

    def _request(self, action: str) -> None:
        with self._lock:
            # "install" wins over a "check" that hasn't run yet.
            if self._run_now != "install":
                self._run_now = action
        self._wake.set()

    # --- thread ------------------------------------------------------------------------

    def run(self) -> None:
        try:
            record_pending_result(self._log)
        except Exception as e:  # never let bookkeeping stop updates
            self._log(f"Auto-update: could not record the last install: {e}")
        try:
            if updates.load_status().get("install_phase"):
                updates.clear_phase()  # left over from a run this service never finished
        except Exception:  # nosec B110 - best-effort cleanup; a stale phase is ignored after 30 min anyway
            pass
        not_before: "_dt.datetime | None" = None
        while not self._stop_event.is_set():
            try:
                not_before = self._tick(not_before)
            except Exception as e:
                self._log(f"Auto-update: {e}")
                self._sleep(_IDLE_RECHECK)

    def _sleep(self, seconds: float) -> bool:
        """Wait up to `seconds`; True if woken early (settings changed / check now)."""
        woke = self._wake.wait(timeout=max(0.0, seconds))
        self._wake.clear()
        return woke or self._stop_event.is_set()

    def _take_run_now(self) -> "str | None":
        with self._lock:
            run_now, self._run_now = self._run_now, None
        return run_now

    def _tick(self, not_before: "_dt.datetime | None") -> "_dt.datetime | None":
        settings = updates.auto_update_settings()
        run_now = self._take_run_now()
        if run_now:
            self.run_once(install=run_now == "install")
            return not_before
        if not settings["enabled"]:
            self._sleep(_IDLE_RECHECK)
            return None
        now = _dt.datetime.now()
        start = max(now, not_before) if not_before else now
        when = updates.next_run(start, settings["window_start"], settings["window_end"])
        if self._sleep((when - now).total_seconds()):
            return not_before  # settings changed or "check now": re-plan
        self.run_once(install=True)
        return updates.window_end_after(when, settings["window_start"], settings["window_end"])

    def run_once(self, install: bool) -> dict:
        if msi_products.installed_layout() == "split":
            return self._run_components(install)
        result = updates.check("windows")
        manifest = result.pop("manifest", None)
        if result.get("last_result") == "error":
            self._log(f"Auto-update check failed: {result.get('last_error')}")
            return result
        if not manifest or not install or is_dev_build():
            return result
        status = updates.load_status()
        status["last_install_attempt"] = updates._now_iso()
        try:
            start_install(manifest, self._log)
            status = {**updates.load_status(), "last_install_attempt": status["last_install_attempt"]}
            status.update(last_install_result="installing", last_install_error=None)
        except (updates.UpdateError, OSError) as e:
            status = updates.clear_phase({**updates.load_status(), "last_install_attempt": status["last_install_attempt"]})
            status.update(last_install_result="error", last_install_error=str(e))
            self._log(f"Auto-update install failed: {e}")
        updates.save_status(status)
        return status

    def _run_components(self, install: bool) -> dict:
        result = check_components()
        steps = result.pop("steps", None)
        if result.get("last_result") == "error":
            self._log(f"Auto-update check failed: {result.get('last_error')}")
            return result
        if not steps or not install or is_dev_build():
            return result
        attempt = updates._now_iso()
        try:
            start_component_install(steps, self._log)
            status = {**updates.load_status(), "last_install_attempt": attempt,
                      "last_install_result": "installing", "last_install_error": None}
        except (updates.UpdateError, OSError) as e:
            status = updates.clear_phase({**updates.load_status(), "last_install_attempt": attempt})
            status.update(last_install_result="error", last_install_error=str(e))
            self._log(f"Auto-update install failed: {e}")
        updates.save_status(status)
        return status
