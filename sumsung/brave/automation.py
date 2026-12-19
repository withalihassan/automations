"""User automation workflow.

Add Selenium or other browser automation inside run_automation().
Keep proxy setup and Brave launching in launcher.py / proxy/.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_automation(
    spot_id: int,
    profile_number: int,
    profile_dir: Path,
    brave_process: subprocess.Popen,
) -> None:
    """Called after each selected Brave profile has been launched.

    Args:
        spot_id: Selected Spot ID.
        profile_number: Selected profile number.
        profile_dir: Brave user-data directory for this profile.
        brave_process: Popen object returned by the Brave launch command.

    Add your own automation below. Example:
        from selenium import webdriver
        ...
    """
    # --------------------------------------------------------
    # ADD YOUR AUTOMATION WORKFLOW HERE
    # --------------------------------------------------------
    pass
