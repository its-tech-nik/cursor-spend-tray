"""Detect the default browser and build family-specific automation launch argv."""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

log = logging.getLogger(__name__)


class BrowserFamily(str, Enum):
    FIREFOX = "firefox"
    CHROMIUM = "chromium"


@dataclass(frozen=True)
class BrowserInfo:
    """Resolved automation browser (dedicated profile, not the daily session)."""

    family: BrowserFamily
    key: str  # zen | firefox | chrome | brave | helium | chromium | …
    binary: str
    display_name: str
    desktop_id: str | None = None


# Exec basenames / desktop ids → (family, key, display)
_KNOWN: dict[str, tuple[BrowserFamily, str, str]] = {
    "zen": (BrowserFamily.FIREFOX, "zen", "Zen"),
    "zen-browser": (BrowserFamily.FIREFOX, "zen", "Zen"),
    "zen-bin": (BrowserFamily.FIREFOX, "zen", "Zen"),
    "firefox": (BrowserFamily.FIREFOX, "firefox", "Firefox"),
    "firefox-bin": (BrowserFamily.FIREFOX, "firefox", "Firefox"),
    "firefox-esr": (BrowserFamily.FIREFOX, "firefox", "Firefox"),
    "librewolf": (BrowserFamily.FIREFOX, "librewolf", "LibreWolf"),
    "floorp": (BrowserFamily.FIREFOX, "floorp", "Floorp"),
    "waterfox": (BrowserFamily.FIREFOX, "waterfox", "Waterfox"),
    "google-chrome": (BrowserFamily.CHROMIUM, "chrome", "Chrome"),
    "google-chrome-stable": (BrowserFamily.CHROMIUM, "chrome", "Chrome"),
    "chrome": (BrowserFamily.CHROMIUM, "chrome", "Chrome"),
    "chromium": (BrowserFamily.CHROMIUM, "chromium", "Chromium"),
    "chromium-browser": (BrowserFamily.CHROMIUM, "chromium", "Chromium"),
    "brave": (BrowserFamily.CHROMIUM, "brave", "Brave"),
    "brave-browser": (BrowserFamily.CHROMIUM, "brave", "Brave"),
    "helium": (BrowserFamily.CHROMIUM, "helium", "Helium"),
    "helium-browser": (BrowserFamily.CHROMIUM, "helium", "Helium"),
    "microsoft-edge": (BrowserFamily.CHROMIUM, "edge", "Edge"),
    "microsoft-edge-stable": (BrowserFamily.CHROMIUM, "edge", "Edge"),
    "vivaldi": (BrowserFamily.CHROMIUM, "vivaldi", "Vivaldi"),
    "opera": (BrowserFamily.CHROMIUM, "opera", "Opera"),
}

# Prefer Chromium when the default is missing/unsupported (per product choice).
_CHROMIUM_FALLBACKS: tuple[tuple[str, ...], ...] = (
    ("google-chrome-stable", "google-chrome", "chrome"),
    ("helium-browser", "helium"),
    ("brave", "brave-browser"),
    ("chromium", "chromium-browser"),
    ("microsoft-edge-stable", "microsoft-edge"),
    ("vivaldi",),
)

_FIREFOX_FALLBACKS: tuple[tuple[str, ...], ...] = (
    ("zen-browser", "zen"),
    ("firefox", "firefox-bin", "firefox-esr"),
    ("librewolf",),
    ("floorp",),
)

_EXTRA_PATHS: dict[str, tuple[str, ...]] = {
    "zen": (
        "/opt/zen-browser-bin/zen",
        "/opt/zen-browser-bin/zen-bin",
        "/usr/bin/zen-browser",
    ),
    "chrome": ("/usr/bin/google-chrome-stable", "/usr/bin/google-chrome"),
    "helium": ("/usr/bin/helium-browser", "/opt/helium-browser-bin/helium-browser"),
    "brave": ("/usr/bin/brave", "/usr/bin/brave-browser"),
}


def data_dir_for_app(app_name: str = "cursor-spend-tray") -> Path:
    path = Path.home() / ".local" / "share" / app_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def profile_dir_for(info: BrowserInfo, app_name: str = "cursor-spend-tray") -> Path:
    """Dedicated profile so scraping does not attach to the daily session."""
    # Keep historical Zen path so existing logins survive.
    name = "zen-profile" if info.key == "zen" else f"{info.key}-profile"
    path = data_dir_for_app(app_name) / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def clear_dedicated_profile(
    info: BrowserInfo,
    *,
    app_name: str = "cursor-spend-tray",
    stop_timeout: float = 8.0,
) -> Path:
    """Stop the automation browser and wipe its dedicated profile directory.

    Used after authenticator HTTP 429 / stuck Cloudflare state so the next
    headed sign-in starts from a clean cookie jar.
    """
    stop_automation_browser(info, app_name=app_name, timeout=stop_timeout)
    # Brief pause so Chromium can release SQLite / leveldb locks.
    time.sleep(0.4)
    path = profile_dir_for(info, app_name)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            time.sleep(0.6)
            shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            raise OSError(f"Could not fully remove profile at {path}")
    path.mkdir(parents=True, exist_ok=True)
    log.info("Cleared dedicated %s profile at %s", info.display_name, path)
    return path


def list_installed_browsers() -> list[BrowserInfo]:
    """Return automation-capable browsers whose binaries resolve on this machine.

    Dedupes by key (brave / brave-browser → one Brave). Order: default browser
    first when it is supported, then remaining display names alphabetically.
    """
    meta_by_key: dict[str, tuple[BrowserFamily, str, str]] = {}
    for _token, (family, key, display) in _KNOWN.items():
        meta_by_key.setdefault(key, (family, key, display))

    installed: list[BrowserInfo] = []
    for key, (family, _key, display) in meta_by_key.items():
        binary = _resolve_binary(_binaries_for_key(key))
        if not binary:
            continue
        installed.append(
            BrowserInfo(
                family=family,
                key=key,
                binary=binary,
                display_name=display,
            )
        )

    default = detect_default_browser()
    default_key = default.key if default is not None else None

    def sort_key(info: BrowserInfo) -> tuple[int, str]:
        primary = 0 if info.key == default_key else 1
        return (primary, info.display_name.lower())

    return sorted(installed, key=sort_key)


def resolve_browser_by_key(key: str) -> BrowserInfo | None:
    """Resolve a known automation browser key if its binary is installed."""
    key = key.strip().lower()
    if not key:
        return None
    for info in list_installed_browsers():
        if info.key == key:
            return info
    # Prefer an explicit binary resolve even if list_installed skipped a race.
    binary = _resolve_binary(_binaries_for_key(key))
    if not binary:
        return None
    for token, (family, known_key, display) in _KNOWN.items():
        if known_key == key:
            return BrowserInfo(
                family=family, key=known_key, binary=binary, display_name=display
            )
    return None


def resolve_automation_browser(preferred_key: str | None = None) -> BrowserInfo:
    """Pick the browser used for scraping: preferred key, else default, else fallbacks."""
    if preferred_key:
        chosen = resolve_browser_by_key(preferred_key)
        if chosen is not None:
            log.info(
                "Using configured browser %s (%s, %s)",
                chosen.display_name,
                chosen.family.value,
                chosen.binary,
            )
            return chosen
        log.info("Configured browser key %r not installed; falling back", preferred_key)

    detected = detect_default_browser()
    if detected is not None:
        log.info(
            "Using default browser %s (%s, %s)",
            detected.display_name,
            detected.family.value,
            detected.binary,
        )
        return detected

    for names in _CHROMIUM_FALLBACKS:
        found = _resolve_binary(names)
        if found:
            key = _KNOWN.get(
                Path(found).name.lower(), (BrowserFamily.CHROMIUM, "chrome", "Chrome")
            )
            info = BrowserInfo(
                family=key[0], key=key[1], binary=found, display_name=key[2]
            )
            log.info(
                "No usable default; falling back to %s (%s)",
                info.display_name,
                info.binary,
            )
            return info

    for names in _FIREFOX_FALLBACKS:
        found = _resolve_binary(names)
        if found:
            key = _KNOWN.get(
                Path(found).name.lower(), (BrowserFamily.FIREFOX, "firefox", "Firefox")
            )
            info = BrowserInfo(
                family=key[0], key=key[1], binary=found, display_name=key[2]
            )
            log.info(
                "No Chromium fallback; using %s (%s)", info.display_name, info.binary
            )
            return info

    # Last resort: keep today's Zen-oriented defaults so the popup still shows a command.
    zen = _resolve_binary(("zen-browser", "zen")) or "zen-browser"
    return BrowserInfo(
        family=BrowserFamily.FIREFOX,
        key="zen",
        binary=zen,
        display_name="Zen",
    )


def detect_default_browser() -> BrowserInfo | None:
    """Resolve the XDG default web browser into a known Firefox/Chromium family entry."""
    desktop_id = _default_desktop_id()
    if not desktop_id:
        return None
    desktop_path = _find_desktop_file(desktop_id)
    exec_bin = _exec_from_desktop(desktop_path) if desktop_path else None
    candidates = [
        Path(exec_bin).name.lower() if exec_bin else "",
        desktop_id.lower().removesuffix(".desktop"),
        re.sub(r"^userapp-", "", desktop_id.lower().removesuffix(".desktop")),
    ]
    for cand in candidates:
        if not cand:
            continue
        tokens = {cand, cand.split("-")[0]}
        # userapp-Zen-8D5D62 → also try "zen"
        stripped = re.sub(r"^userapp-", "", cand)
        tokens.add(stripped)
        tokens.add(stripped.split("-")[0])
        for token in tokens:
            known = _KNOWN.get(token)
            if not known:
                continue
            family, key, display = known
            binary = exec_bin or _resolve_binary(_binaries_for_key(key))
            if not binary:
                continue
            return BrowserInfo(
                family=family,
                key=key,
                binary=binary,
                display_name=display,
                desktop_id=desktop_id,
            )
    # Fuzzy: basename contains a known token
    if exec_bin:
        name = Path(exec_bin).name.lower()
        for token, known in _KNOWN.items():
            if token in name:
                family, key, display = known
                return BrowserInfo(
                    family=family,
                    key=key,
                    binary=exec_bin,
                    display_name=display,
                    desktop_id=desktop_id,
                )
    log.info("Default browser desktop %s is unsupported", desktop_id)
    return None


def launch_argv(
    info: BrowserInfo,
    *,
    port: int,
    app_name: str = "cursor-spend-tray",
    headless: bool = True,
    url: str | None = None,
) -> list[str]:
    """Argv for an isolated automation instance with remote debugging enabled."""
    profile = str(profile_dir_for(info, app_name))
    if info.family is BrowserFamily.FIREFOX:
        argv = [
            info.binary,
            "--new-instance",
            "--profile",
            profile,
        ]
        if headless:
            argv.append("--headless")
        argv.extend(
            [
                f"--remote-debugging-port={port}",
                "--remote-allow-hosts=localhost",
            ]
        )
    else:
        argv = [
            info.binary,
            f"--user-data-dir={profile}",
        ]
        if headless:
            argv.append("--headless=new")
        argv.extend(
            [
                f"--remote-debugging-port={port}",
                "--no-first-run",
                "--no-default-browser-check",
            ]
        )
    if url:
        argv.append(url)
    return argv


def _cmdline_uses_profile(parts: list[str], profile: str) -> bool:
    joined = " ".join(parts)
    if (
        profile in parts
        or f"--profile={profile}" in joined
        or f"--user-data-dir={profile}" in joined
    ):
        return True
    if "--user-data-dir" in parts:
        try:
            idx = parts.index("--user-data-dir")
            if idx + 1 < len(parts) and parts[idx + 1] == profile:
                return True
        except ValueError:
            pass
    if "--profile" in parts:
        try:
            idx = parts.index("--profile")
            if idx + 1 < len(parts) and parts[idx + 1] == profile:
                return True
        except ValueError:
            pass
    return False


def _iter_automation_main_procs(
    info: BrowserInfo, *, app_name: str = "cursor-spend-tray"
) -> list[tuple[int, list[str]]]:
    """Main-process (pid, argv) rows for the dedicated automation profile."""
    profile = str(profile_dir_for(info, app_name))
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    found: list[tuple[int, list[str]]] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        parts = [p.decode(errors="ignore") for p in raw.split(b"\0") if p]
        if not parts:
            continue
        joined = " ".join(parts)
        if "-contentproc" in joined or "--type=" in joined:
            continue
        if not _cmdline_uses_profile(parts, profile):
            continue
        found.append((int(entry.name), parts))
    return found


def automation_main_procs(
    info: BrowserInfo, *, app_name: str = "cursor-spend-tray"
) -> list[tuple[int, list[str]]]:
    """Public (pid, argv) rows for the dedicated profile's main process(es)."""
    return _iter_automation_main_procs(info, app_name=app_name)


def browser_is_running(
    info: BrowserInfo, *, app_name: str = "cursor-spend-tray"
) -> bool:
    """True when the dedicated automation profile instance is up."""
    return bool(_iter_automation_main_procs(info, app_name=app_name))


def browser_is_headless(
    info: BrowserInfo, *, app_name: str = "cursor-spend-tray"
) -> bool | None:
    """True/False when the dedicated profile is running; None if it is not."""
    procs = _iter_automation_main_procs(info, app_name=app_name)
    if not procs:
        return None
    for _pid, parts in procs:
        joined = " ".join(parts)
        if "--headless" in joined or any(p.startswith("--headless=") for p in parts):
            return True
    return False


def stop_automation_browser(
    info: BrowserInfo,
    *,
    app_name: str = "cursor-spend-tray",
    timeout: float = 8.0,
) -> bool:
    """SIGTERM (then SIGKILL) the dedicated automation profile main process(es)."""
    procs = _iter_automation_main_procs(info, app_name=app_name)
    if not procs:
        return True
    for pid, _parts in procs:
        try:
            os.kill(pid, signal.SIGTERM)
            log.info("Sent SIGTERM to %s pid %s", info.display_name, pid)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            log.warning("Cannot stop %s pid %s: %s", info.display_name, pid, exc)
            return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _iter_automation_main_procs(info, app_name=app_name):
            return True
        time.sleep(0.15)
    for pid, _parts in _iter_automation_main_procs(info, app_name=app_name):
        try:
            os.kill(pid, signal.SIGKILL)
            log.warning("Sent SIGKILL to %s pid %s", info.display_name, pid)
        except (ProcessLookupError, PermissionError):
            continue
    return not bool(_iter_automation_main_procs(info, app_name=app_name))


def _default_desktop_id() -> str | None:
    for argv in (
        ["xdg-settings", "get", "default-web-browser"],
        ["xdg-mime", "query", "default", "x-scheme-handler/https"],
        ["xdg-mime", "query", "default", "x-scheme-handler/http"],
    ):
        try:
            out = subprocess.check_output(
                argv, text=True, stderr=subprocess.DEVNULL
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            continue
        if out and "no default" not in out.lower():
            return out
    # mimeapps.list fallback
    for path in (
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        / "mimeapps.list",
        Path.home() / ".config" / "mimeapps.list",
    ):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            if line.startswith("x-scheme-handler/https="):
                value = line.split("=", 1)[1].strip()
                if value:
                    return value.split(";")[0].strip() or None
    return None


def _find_desktop_file(desktop_id: str) -> Path | None:
    bases = [
        Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")),
        Path("/usr/local/share"),
        Path("/usr/share"),
    ]
    for base in bases:
        candidate = base / "applications" / desktop_id
        if candidate.is_file():
            return candidate
    return None


def _exec_from_desktop(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in text.splitlines():
        if not raw.startswith("Exec="):
            continue
        # Skip Desktop Action groups — first Exec in [Desktop Entry] wins.
        cmd = raw[5:].strip()
        # Strip field codes and split
        cmd = re.sub(r"\s*%[a-zA-Z]", "", cmd).strip()
        if not cmd:
            continue
        parts = shlex.split(cmd)
        if not parts:
            continue
        binary = parts[0]
        if Path(binary).is_file() or shutil.which(binary):
            return shutil.which(binary) or binary
        return binary
    return None


def _binaries_for_key(key: str) -> tuple[str, ...]:
    reverse: list[str] = []
    for name, (_fam, k, _disp) in _KNOWN.items():
        if k == key:
            reverse.append(name)
    return tuple(dict.fromkeys(reverse))  # preserve order, unique


def _resolve_binary(names: tuple[str, ...]) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
        key = _KNOWN.get(name, (None, name, None))[1]
        for candidate in _EXTRA_PATHS.get(key or "", ()):
            if Path(candidate).is_file():
                return candidate
        # bare path if name looks absolute
        if name.startswith("/") and Path(name).is_file():
            return name
    return None
