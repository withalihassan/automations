
#!/usr/bin/env python3
"""
BRAVE BROWSER - ISOLATED MULTI-SPOT PROFILE LAUNCHER

Windows compatible.

EXACT DIRECTORY STRUCTURE:

C:\\smsng_spot1\\profile1
C:\\smsng_spot1\\profile2

C:\\smsng_spot2\\profile1
C:\\smsng_spot2\\profile2

Each profile has its own independent Brave user-data directory.

Existing profiles are preserved.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Set, Optional


# ============================================================
# CONFIGURATION
# ============================================================

BASE_DIR = Path("C:/")

SPOT_PREFIX = "smsng_spot"
PROFILE_PREFIX = "profile"

URL = (
    "https://chromewebstore.google.com/detail/"
    "buster-captcha-solver-for/mpbjkejclgfgadiemmefgebjfooflfhl"
    "?hl=en&pli="
)

MAX = 500


# ============================================================
# FIND BRAVE BROWSER
# ============================================================

def find_brave_exe() -> Optional[str]:

    program_files = os.environ.get(
        "PROGRAMFILES", r"C:\Program Files"
    )

    program_files_x86 = os.environ.get(
        "PROGRAMFILES(X86)", r"C:\Program Files (x86)"
    )

    local_app_data = os.environ.get(
        "LOCALAPPDATA",
        os.path.expanduser(r"~\AppData\Local")
    )

    candidates = [
        os.path.join(
            program_files,
            "BraveSoftware",
            "Brave-Browser",
            "Application",
            "brave.exe"
        ),

        os.path.join(
            program_files_x86,
            "BraveSoftware",
            "Brave-Browser",
            "Application",
            "brave.exe"
        ),

        os.path.join(
            local_app_data,
            "BraveSoftware",
            "Brave-Browser",
            "Application",
            "brave.exe"
        ),
    ]

    for path in candidates:
        if os.path.isfile(path):
            return path

    brave_path = (
        shutil.which("brave.exe")
        or shutil.which("brave")
    )

    if brave_path and os.path.isfile(brave_path):
        return brave_path

    return None


# ============================================================
# INPUT FUNCTIONS
# ============================================================

def ask_positive_int(prompt: str) -> int:

    while True:

        value = input(prompt).strip()

        if value.isdigit():

            number = int(value)

            if 0 <= number <= MAX:
                return number

        print(f"Enter a whole number between 0 and {MAX}.")


def parse_profile_range(value: str) -> List[int]:

    """
    Examples:

    1-5       -> [1, 2, 3, 4, 5]
    1,5       -> [1, 2, 3, 4, 5]
    1,3,5     -> [1, 3, 5]
    1,3,5-7   -> [1, 3, 5, 6, 7]
    """

    value = value.strip()

    if not value:
        raise ValueError("Empty profile input.")

    tokens = [
        item.strip()
        for item in value.split(",")
        if item.strip()
    ]

    profiles: Set[int] = set()

    # Preserve your original two-number comma behavior.
    if (
        len(tokens) == 2
        and all(item.isdigit() for item in tokens)
    ):

        start, end = map(int, tokens)

        profiles.update(
            range(min(start, end), max(start, end) + 1)
        )

        return sorted(profiles)

    for token in tokens:

        if "-" in token:

            parts = token.split("-", 1)

            if (
                len(parts) != 2
                or not parts[0].strip().isdigit()
                or not parts[1].strip().isdigit()
            ):
                raise ValueError(
                    f"Invalid range: {token}"
                )

            start = int(parts[0].strip())
            end = int(parts[1].strip())

            profiles.update(
                range(min(start, end), max(start, end) + 1)
            )

        else:

            if not token.isdigit():
                raise ValueError(
                    f"Invalid profile: {token}"
                )

            profiles.add(int(token))

    if not profiles:
        raise ValueError("No profiles selected.")

    if min(profiles) < 0 or max(profiles) > MAX:
        raise ValueError(f"Profiles must be between 0 and {MAX}.")

    return sorted(profiles)


# ============================================================
# GENERATE EXACT SPOT / PROFILE PATH
# ============================================================

def get_profile_path(
    spot_id: int,
    profile_num: int
) -> Path:

    """
    Exact paths:

    C:\\smsng_spot1\\profile1
    C:\\smsng_spot1\\profile2
    C:\\smsng_spot2\\profile1
    """

    spot_directory = BASE_DIR / f"{SPOT_PREFIX}{spot_id}"

    profile_directory = (
        spot_directory / f"{PROFILE_PREFIX}{profile_num}"
    )

    return profile_directory


# ============================================================
# CREATE PROFILE DIRECTORY
# ============================================================

def create_profile_directory(
    spot_id: int,
    profile_num: int
) -> Path:

    profile_directory = get_profile_path(
        spot_id,
        profile_num
    )

    # Create directory without deleting existing files.
    profile_directory.mkdir(
        parents=True,
        exist_ok=True
    )

    return profile_directory


# ============================================================
# LAUNCH BRAVE PROFILE
# ============================================================

def launch_profile(
    brave_path: str,
    spot_id: int,
    profile_num: int
) -> bool:

    try:

        # Create exact profile directory.
        user_data_dir = create_profile_directory(
            spot_id,
            profile_num
        )

        # Each directory is a completely separate
        # Brave user-data root.
        cmd = [

            brave_path,

            # Independent storage for this exact profile.
            f"--user-data-dir={user_data_dir}",

            # Internal profile inside this user-data root.
            "--profile-directory=Default",

            "--start-maximized",
            "--new-window",

            "--no-first-run",
            "--no-default-browser-check",

            # Disable Chromium Sync.
            "--disable-sync",

            URL
        ]

        process = subprocess.Popen(
            cmd,
            shell=False
        )

        print("\n" + "-" * 65)

        print(
            f"[OK] Spot {spot_id} | Profile {profile_num}"
        )

        print(f"Path      : {user_data_dir}")
        print(f"Process ID: {process.pid}")
        print("Isolation : Separate Brave user-data directory")

        print("-" * 65)

        return True

    except Exception as error:

        print(
            f"[ERROR] Spot {spot_id} "
            f"Profile {profile_num}: {error}"
        )

        return False


# ============================================================
# MAIN PROGRAM
# ============================================================

def main() -> None:

    print("\n" + "=" * 70)
    print("          BRAVE ISOLATED SPOT PROFILE LAUNCHER")
    print("=" * 70)

    # --------------------------------------------------------
    # SPOT ID
    # --------------------------------------------------------

    spot_id = ask_positive_int(
        "\nEnter spot id (numeric) -> "
    )

    if spot_id == 0:
        print("Spot ID must be greater than 0.")
        return

    # --------------------------------------------------------
    # PROFILE RANGE
    # --------------------------------------------------------

    while True:

        raw_profiles = input(
            "\nEnter profile range "
            "(1-5, 1,5, 1,3,5-7) -> "
        ).strip()

        try:

            profiles = parse_profile_range(raw_profiles)
            break

        except ValueError as error:

            print(f"Invalid input: {error}")

    # --------------------------------------------------------
    # BRAVE EXECUTABLE
    # --------------------------------------------------------

    brave_path = find_brave_exe()

    if not brave_path:

        print("\nBrave Browser was not found automatically.")

        brave_path = input(
            "Paste full path to brave.exe -> "
        ).strip().strip('"')

        if not os.path.isfile(brave_path):

            print("[ERROR] Invalid Brave executable path.")

            input("Press ENTER to exit...")
            return

    # --------------------------------------------------------
    # DISPLAY CONFIGURATION
    # --------------------------------------------------------

    spot_directory = BASE_DIR / f"{SPOT_PREFIX}{spot_id}"

    print("\n" + "=" * 70)
    print("                  LAUNCH CONFIGURATION")
    print("=" * 70)

    print(f"Spot ID         : {spot_id}")
    print(f"Brave           : {brave_path}")
    print(f"Spot directory  : {spot_directory}")
    print(f"Profiles        : {profiles}")
    print(f"Total profiles  : {len(profiles)}")
    print(f"URL             : {URL}")

    print("=" * 70)

    # --------------------------------------------------------
    # CREATE SPOT DIRECTORY
    # --------------------------------------------------------

    spot_directory.mkdir(
        parents=True,
        exist_ok=True
    )

    # --------------------------------------------------------
    # LAUNCH PROFILES
    # --------------------------------------------------------

    successful = 0
    failed = 0

    for profile_num in profiles:

        print(
            f"\n[LAUNCHING] Spot {spot_id} "
            f"- Profile {profile_num}"
        )

        result = launch_profile(
            brave_path=brave_path,
            spot_id=spot_id,
            profile_num=profile_num
        )

        if result:
            successful += 1
        else:
            failed += 1

    # --------------------------------------------------------
    # FINAL SUMMARY
    # --------------------------------------------------------

    print("\n" + "=" * 70)
    print("                     FINAL SUMMARY")
    print("=" * 70)

    print(f"Spot ID         : {spot_id}")
    print(f"Total profiles  : {len(profiles)}")
    print(f"Successful      : {successful}")
    print(f"Failed          : {failed}")

    print("\nAll selected Brave profiles processed.")

    print("\nProfile locations:")

    for profile_num in profiles:

        print(
            f"Spot {spot_id} / Profile {profile_num}: "
            f"{get_profile_path(spot_id, profile_num)}"
        )

    input("\nPress ENTER to close this CMD window...\n")


# ============================================================
# START
# ============================================================

if __name__ == "__main__":

    try:
        main()

    except KeyboardInterrupt:
        print("\nProgram interrupted.")
        input("Press ENTER to exit...")
