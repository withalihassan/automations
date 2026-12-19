"""Brave profile launcher and automation coordinator.

This file handles non-proxy launch flow. All proxy-specific functionality
lives in proxy/proxy_manager.py, and user automation lives in automation.py.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Optional, Set

from automation import run_automation
from proxy.proxy_manager import (
    ProxyConfig,
    choose_proxy,
    create_proxy_extension,
    load_proxy_choices,
    prepare_local_internet,
    proxy_fingerprint,
    test_proxy,
)


# ------------------------------------------------------------
# LAUNCHER SETTINGS
# ------------------------------------------------------------

BASE_DIR = Path("C:/")
SPOT_PREFIX = "smsng_spot"
PROFILE_PREFIX = "profile"
MAX_NUMBER = 500
BROWSER_STARTUP_WAIT_SECONDS = 3


def find_brave_exe() -> Optional[str]:
    """Find Brave in common Windows installation locations."""
    program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    program_files_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local_app_data = os.environ.get(
        "LOCALAPPDATA", os.path.expanduser(r"~\AppData\Local")
    )

    candidates = [
        os.path.join(
            program_files, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"
        ),
        os.path.join(
            program_files_x86, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"
        ),
        os.path.join(
            local_app_data, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"
        ),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate

    found = shutil.which("brave.exe") or shutil.which("brave")
    return found if found and os.path.isfile(found) else None


def ask_positive_int(prompt: str) -> int:
    while True:
        value = input(prompt).strip()
        if value.isdigit() and 1 <= int(value) <= MAX_NUMBER:
            return int(value)
        print(f"Enter a number between 1 and {MAX_NUMBER}.")


def parse_profile_range(value: str) -> List[int]:
    """Parse examples: 1-5, 1,5 (range), 1,3,5-7."""
    value = value.strip()
    if not value:
        raise ValueError("Profile input cannot be empty.")

    tokens = [part.strip() for part in value.split(",") if part.strip()]
    profiles: Set[int] = set()

    # Keep the existing behavior: two comma-separated numbers mean a range.
    if len(tokens) == 2 and all(part.isdigit() for part in tokens):
        first, last = map(int, tokens)
        profiles.update(range(min(first, last), max(first, last) + 1))
    else:
        for token in tokens:
            if "-" in token:
                ends = token.split("-", 1)
                if len(ends) != 2 or not all(part.strip().isdigit() for part in ends):
                    raise ValueError(f"Invalid profile range: {token}")
                first, last = (int(part.strip()) for part in ends)
                profiles.update(range(min(first, last), max(first, last) + 1))
            else:
                if not token.isdigit():
                    raise ValueError(f"Invalid profile number: {token}")
                profiles.add(int(token))

    if not profiles:
        raise ValueError("No profiles were selected.")
    if min(profiles) < 1 or max(profiles) > MAX_NUMBER:
        raise ValueError(f"Profile numbers must be between 1 and {MAX_NUMBER}.")
    return sorted(profiles)


def get_profile_path(spot_id: int, profile_number: int) -> Path:
    return BASE_DIR / f"{SPOT_PREFIX}{spot_id}" / f"{PROFILE_PREFIX}{profile_number}"


def find_profile_brave_pids(user_data_dir: Path) -> List[int]:
    """Find Brave processes whose --user-data-dir matches this exact profile."""
    if os.name != "nt":
        return []

    target = str(user_data_dir.resolve()).replace("/", "\\").replace("'", "''")
    ps_script = rf"""
$target = '{target}'
$found = @()
$processes = Get-CimInstance -ClassName Win32_Process -Filter "Name = 'brave.exe'"
foreach ($process in $processes) {{
    $commandLine = [string]$process.CommandLine
    if ([string]::IsNullOrWhiteSpace($commandLine)) {{ continue }}
    $normalized = $commandLine.Replace('/', '\\')
    $index = $normalized.IndexOf($target, [System.StringComparison]::OrdinalIgnoreCase)
    if ($index -lt 0) {{ continue }}
    $before = $normalized.Substring(0, $index)
    $afterIndex = $index + $target.Length
    $after = if ($afterIndex -lt $normalized.Length) {{ $normalized.Substring($afterIndex) }} else {{ '' }}
    if ($before -match '(?i)--user-data-dir="?=$' -and
        ($after.Length -eq 0 -or $after[0] -eq '"' -or [char]::IsWhiteSpace($after[0]))) {{
        $found += [int]$process.ProcessId
    }}
}}
$found | ForEach-Object {{ $_ }}
"""

    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
        shell=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"Could not inspect existing Brave processes: {detail}")

    pids: List[int] = []
    for line in result.stdout.splitlines():
        if line.strip().isdigit():
            pid = int(line.strip())
            if pid not in pids:
                pids.append(pid)
    return pids


def stop_existing_profile_processes(user_data_dir: Path) -> bool:
    """Ask before stopping only the selected profile's Brave processes."""
    try:
        pids = find_profile_brave_pids(user_data_dir)
    except Exception as exc:
        print(f"[ERROR] Could not check existing Brave processes: {exc}")
        return False

    if not pids:
        print("[OK] No existing Brave process found for this profile.")
        return True

    print("\n[NOTICE] Brave is still running for the selected profile.")
    print(f"Profile folder : {user_data_dir}")
    print(f"Process IDs    : {', '.join(map(str, pids))}")
    answer = input(
        "Stop this profile's Brave process tree? Unsaved work may be lost (Y/N) -> "
    ).strip().lower()
    if answer not in {"y", "yes"}:
        print("[CANCELLED] Close the selected profile and run the launcher again.")
        return False

    for pid in pids:
        subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=25,
            shell=False,
        )

    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            remaining = find_profile_brave_pids(user_data_dir)
        except Exception as exc:
            print(f"[ERROR] Could not verify Brave shutdown: {exc}")
            return False
        if not remaining:
            print("[OK] Selected profile has fully stopped.")
            return True
        time.sleep(0.5)

    print("[ERROR] Brave is still running for this profile. Launch cancelled.")
    return False


def launch_profile(
    brave_path: str,
    spot_id: int,
    profile_number: int,
    proxy_enabled: bool,
    selected_proxy: Optional[ProxyConfig],
    start_url: str,
) -> Optional[subprocess.Popen]:
    """Launch one isolated Brave profile in proxy or direct mode."""
    profile_dir = get_profile_path(spot_id, profile_number)

    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
        if not stop_existing_profile_processes(profile_dir):
            return None

        command = [
            brave_path,
            f"--user-data-dir={profile_dir}",
            "--profile-directory=Default",
            "--start-maximized",
            "--new-window",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-background-mode",
        ]

        if proxy_enabled:
            if selected_proxy is None:
                raise RuntimeError("Proxy mode is enabled, but no proxy was selected.")

            extension_dir = create_proxy_extension(
                profile_dir,
                selected_proxy,
                start_url=start_url,
            )
            command.append(f"--load-extension={extension_dir.resolve()}")
            # Extension configures the proxy and, if needed, navigates this same tab.
            command.append("about:blank")
            print(f"Proxy extension : {extension_dir}")
            print(f"Proxy country   : {selected_proxy['country']}")
            print(f"Proxy config ID : {proxy_fingerprint(selected_proxy)}")
        else:
            # Remove proxy extensions left by this launcher and older versions.
            prepare_local_internet(profile_dir)

            # Force direct networking and prevent any stale extension from
            # re-applying an authenticated proxy or displaying an auth dialog.
            # Extensions remain installed in the profile; they are disabled
            # for this direct-mode browser session only.
            command.extend([
                "--no-proxy-server",
                "--proxy-bypass-list=localhost;127.0.0.1;[::1]",
                "--disable-extensions",
                start_url or "about:blank",
            ])
            print("Internet mode   : LOCAL / DIRECT")
            print("Proxy extension : NOT LOADED")
            print("Other extensions: DISABLED for this direct-mode session")

        process = subprocess.Popen(command, shell=False)
        print(f"[OK] Spot {spot_id} | Profile {profile_number} | PID {process.pid}")
        return process

    except Exception as exc:
        print(f"[ERROR] Spot {spot_id} | Profile {profile_number}")
        print(f"Reason: {type(exc).__name__}: {exc}")
        return None


def run_launcher(proxy_enabled: bool, start_url: str = "about:blank") -> None:
    """Run the interactive profile launcher using settings from main.py."""
    if os.name != "nt":
        print("[ERROR] This setup is designed for Windows.")
        return

    print("\n" + "=" * 72)
    print("             BRAVE PROFILE LAUNCHER / AUTOMATION")
    print("=" * 72)
    print(f"Proxy enabled : {proxy_enabled}")
    print(f"Start URL     : {start_url}")

    selected_proxy: Optional[ProxyConfig] = None
    verified_ip: Optional[str] = None

    if proxy_enabled:
        try:
            selected_proxy = choose_proxy(load_proxy_choices())
        except Exception as exc:
            print(f"[PROXY ERROR] {exc}")
            return

        verified_ip = test_proxy(selected_proxy)
        if not verified_ip:
            return
    else:
        print("[OK] Proxy disabled. Brave will use local internet directly.")

    spot_id = ask_positive_int("\nEnter spot id -> ")
    while True:
        raw_profiles = input(
            "Enter profile range (1-5, 1,5, 1,3,5-7) -> "
        ).strip()
        try:
            profiles = parse_profile_range(raw_profiles)
            break
        except ValueError as exc:
            print(f"Invalid input: {exc}")

    brave_path = find_brave_exe()
    if not brave_path:
        print("\nBrave Browser was not found automatically.")
        brave_path = input("Paste complete path to brave.exe -> ").strip().strip('"')
        if not os.path.isfile(brave_path):
            print("[ERROR] Invalid Brave executable path.")
            return

    print("\n" + "=" * 72)
    print("                       LAUNCH SETTINGS")
    print("=" * 72)
    print(f"Spot ID       : {spot_id}")
    print(f"Profiles      : {profiles}")
    print(f"Brave         : {brave_path}")
    print(f"Proxy enabled : {proxy_enabled}")
    if proxy_enabled and selected_proxy is not None:
        print(f"Country tag   : {selected_proxy['country']}")
        print(f"Verified IP   : {verified_ip}")
        print(f"Config ID     : {proxy_fingerprint(selected_proxy)}")
    else:
        print("Connection    : Local internet (no proxy extension)")
    print("=" * 72)

    successes = 0
    failures = 0

    for profile_number in profiles:
        print(f"\n[LAUNCHING] Spot {spot_id} | Profile {profile_number}")
        process = launch_profile(
            brave_path=brave_path,
            spot_id=spot_id,
            profile_number=profile_number,
            proxy_enabled=proxy_enabled,
            selected_proxy=selected_proxy,
            start_url=start_url,
        )
        if process is None:
            failures += 1
            continue

        successes += 1
        time.sleep(BROWSER_STARTUP_WAIT_SECONDS)
        run_automation(
            spot_id=spot_id,
            profile_number=profile_number,
            profile_dir=get_profile_path(spot_id, profile_number),
            brave_process=process,
        )
        time.sleep(1)

    print("\n" + "=" * 72)
    print("                           FINAL SUMMARY")
    print("=" * 72)
    print(f"Spot ID          : {spot_id}")
    print(f"Profiles selected: {len(profiles)}")
    print(f"Successfully run : {successes}")
    print(f"Failed           : {failures}")
    if proxy_enabled:
        country = selected_proxy["country"] if selected_proxy else "N/A"
        print(f"Proxy country    : {country}")
        print(f"Verified exit IP : {verified_ip or 'N/A'}")
    else:
        print("Internet mode    : Local / Direct")
    print("No IP-check tab or extension-created tab is opened.")
    print("=" * 72)
