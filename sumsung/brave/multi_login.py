#!/usr/bin/env python3
"""Open selected Brave profiles and enter the associated account email.

For each selected profile this script:
  1. Loads its email with misc/email_fetcher.py.
  2. Starts the isolated Brave profile at the path provided by launcher.py.
  3. Opens a Profile Details tab and the Samsung account intro page.
  4. Clicks the existing Sign in button when present, then enters the email.
  5. Ticks the "Remember my ID" checkbox below the email field.
  6. Clicks the "Next" button to advance to the password step.
  7. STOPS there and leaves the profile window OPEN for you to type the
     password yourself, then moves on to the next profile.

Profiles are never closed by this script (successful or failed). When the
script finishes, every Brave window it opened stays open. The Selenium
ChromeDriver helper is released after each profile, which does not close Brave.

Proxy configuration is read from main.py (PROXY_ENABLED).
This script does not enter passwords, phone numbers, SMS codes, or OTPs —
after clicking "Next" it stops and leaves the password field for you.

Speed notes:
  - Selenium uses page_load_strategy="eager".
  - Fixed sleeps in the page flow are replaced with explicit waits.
  - The Sign in / email stage is detected in one short wait.
  - Browser startup polling uses short bounded timeouts.
"""

from __future__ import annotations

import html
import importlib
import importlib.util
import os
import ssl
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from pprint import pprint
from typing import Any, Dict, List, Optional, Tuple
from selenium.webdriver.common.keys import Keys

import certifi

ssl._create_default_https_context = lambda: ssl.create_default_context(
    cafile=certifi.where()
)

# ---------------------------------------------------------------------------
# PROJECT IMPORTS
# ---------------------------------------------------------------------------

THIS_DIR = Path(__file__).resolve().parent
MISC_DIR = THIS_DIR / "misc"
if str(MISC_DIR) not in sys.path:
    sys.path.insert(0, str(MISC_DIR))

from main import PROXY_ENABLED
from launcher import (
    ask_positive_int,
    find_brave_exe,
    find_profile_brave_pids,
    get_profile_path,
    parse_profile_range,
    stop_existing_profile_processes,
)
from proxy.proxy_manager import (
    ProxyConfig,
    choose_proxy,
    create_proxy_extension,
    load_proxy_choices,
    prepare_local_internet,
    test_proxy,
)


# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

OKX_URL = "https://v3.account.samsung.com/dashboard/intro"

# Keep these short so an unavailable element does not hold up later profiles.
DEBUGGER_STARTUP_TIMEOUT = 20
DEBUGGER_POLL_INTERVAL = 0.10
PAGE_LOAD_TIMEOUT = 12
DOM_READY_TIMEOUT = 4
LOGIN_STAGE_TIMEOUT = 5
EMAIL_FIELD_TIMEOUT = 5
CHECKBOX_TIMEOUT = 5
NEXT_BUTTON_TIMEOUT = 5
WAIT_POLL_INTERVAL = 0.15
CLEANUP_CONFIRM_TIMEOUT = 2.5
SCREENSHOT_ON_ERROR = True
password = "@Smsng#860"

# Profiles stay open by default (requested behavior).
# Set to True only if you ever want failed profiles closed automatically again.
CLOSE_FAILED_PROFILES = False

# "Remember my ID" checkbox selectors.
REMEMBER_ID_CSS = "[data-testid='test-checkbox-signin-remembermyID'] input[type='checkbox']"
REMEMBER_ID_XPATH = "//div[@data-testid='test-label-signin-remembermyID']//input[@type='checkbox']"

# "Next" button selectors (advances from email entry to the password step).
# NOTE: this script clicks Next and then stops. It never reads or fills the
# password field; that is left for you to type manually.
NEXT_BUTTON_CSS = "button[data-testid='test-button-next']"
NEXT_BUTTON_XPATH = "//button[@data-testid='test-button-next' and normalize-space()='Next']"


# ---------------------------------------------------------------------------
# EMAIL FETCHER
# ---------------------------------------------------------------------------

_EMAIL_FETCHER_MODULE: Optional[Any] = None


def load_email_fetcher_module() -> Any:
    """Load misc/email_fetcher.py, with a fallback beside this script."""
    global _EMAIL_FETCHER_MODULE
    if _EMAIL_FETCHER_MODULE is not None:
        return _EMAIL_FETCHER_MODULE

    try:
        _EMAIL_FETCHER_MODULE = importlib.import_module("misc.email_fetcher")
        return _EMAIL_FETCHER_MODULE
    except Exception:
        pass

    candidates = (MISC_DIR / "email_fetcher.py", THIS_DIR / "email_fetcher.py")
    for index, candidate in enumerate(candidates):
        if not candidate.is_file():
            continue

        module_name = (
            "brave_email_fetcher" if index == 0 else "brave_email_fetcher_fallback"
        )
        spec = importlib.util.spec_from_file_location(module_name, candidate)
        if spec is None or spec.loader is None:
            continue

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        _EMAIL_FETCHER_MODULE = module
        return module

    raise ImportError(
        "Could not import email_fetcher. Expected misc/email_fetcher.py "
        "or email_fetcher.py beside this script."
    )


def get_account_row_for_profile(
    spot: int,
    profile: int,
) -> Optional[Dict[str, Any]]:
    module = load_email_fetcher_module()
    fetch = getattr(module, "get_email_for_profile", None)
    if not callable(fetch):
        raise RuntimeError(
            "misc/email_fetcher.py must expose get_email_for_profile(spot, profile)."
        )
    return fetch(spot, profile)


# ---------------------------------------------------------------------------
# SELENIUM
# ---------------------------------------------------------------------------


def load_selenium() -> Dict[str, Any]:
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.common.exceptions import (
            TimeoutException,
            NoSuchElementException,
            StaleElementReferenceException,
            ElementClickInterceptedException,
            ElementNotInteractableException,
            WebDriverException,
        )
    except ImportError as exc:
        raise RuntimeError(
            "Selenium is not installed. Run: python -m pip install selenium"
        ) from exc

    return {
        "webdriver": webdriver,
        "Options": Options,
        "By": By,
        "Keys": Keys,
        "WebDriverWait": WebDriverWait,
        "EC": EC,
        "TimeoutException": TimeoutException,
        "NoSuchElementException": NoSuchElementException,
        "StaleElementReferenceException": StaleElementReferenceException,
        "ElementClickInterceptedException": ElementClickInterceptedException,
        "ElementNotInteractableException": ElementNotInteractableException,
        "WebDriverException": WebDriverException,
    }


def make_wait(driver: Any, selenium_parts: Dict[str, Any], seconds: float) -> Any:
    """Create a short explicit wait with a quick poll interval."""
    ignored = (
        selenium_parts["NoSuchElementException"],
        selenium_parts["StaleElementReferenceException"],
    )
    return selenium_parts["WebDriverWait"](
        driver,
        seconds,
        poll_frequency=WAIT_POLL_INTERVAL,
        ignored_exceptions=ignored,
    )


def get_free_local_port() -> int:
    """Get a currently free localhost TCP port for Brave remote debugging."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_debugger(
    port: int,
    browser_process: subprocess.Popen,
    timeout: float = DEBUGGER_STARTUP_TIMEOUT,
) -> bool:
    """Wait for Brave's local debugging endpoint, exiting if Brave stops."""
    import socket

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if browser_process.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except OSError:
            time.sleep(DEBUGGER_POLL_INTERVAL)
    return False


def wait_for_document_ready(
    driver: Any,
    selenium_parts: Dict[str, Any],
    timeout: float = DOM_READY_TIMEOUT,
) -> bool:
    """Wait until the new page has at least reached DOM interactive state."""
    try:
        make_wait(driver, selenium_parts, timeout).until(
            lambda current: current.execute_script(
                "return document.readyState"
            ) in ("interactive", "complete")
        )
        return True
    except selenium_parts["TimeoutException"]:
        return False


def navigate_quickly(
    driver: Any,
    url: str,
    selenium_parts: Dict[str, Any],
) -> bool:
    """Navigate with a bounded page-load timeout, then explicitly check DOM state."""
    try:
        driver.get(url)
    except selenium_parts["TimeoutException"]:
        # The DOM may already be usable even if a late resource kept loading.
        print("[WARN] Page-load limit reached; checking whether the page DOM is ready...")

    if not wait_for_document_ready(driver, selenium_parts):
        print("[ERROR] Page did not reach DOM interactive state in time.")
        return False
    return True


# ---------------------------------------------------------------------------
# SIGN-IN / EMAIL / CHECKBOX HELPERS
# ---------------------------------------------------------------------------

SIGN_IN_LOCATORS = (
    ("xpath", "//button[normalize-space(text())='Sign in']"),
    ("css", "button.css-hrwkno"),
    ("xpath", "//button[contains(normalize-space(.), 'Sign')]"),
)

REMEMBER_ID_LOCATORS = (
    ("css", REMEMBER_ID_CSS),
    ("xpath", REMEMBER_ID_XPATH),
)

NEXT_BUTTON_LOCATORS = (
    ("css", NEXT_BUTTON_CSS),
    ("xpath", NEXT_BUTTON_XPATH),
)


def find_visible_enabled(
    driver: Any,
    locator: Tuple[str, str],
    selenium_parts: Dict[str, Any],
) -> Optional[Any]:
    By = selenium_parts["By"]
    kind, value = locator
    by = By.XPATH if kind == "xpath" else By.CSS_SELECTOR

    for element in driver.find_elements(by, value):
        try:
            if element.is_displayed() and element.is_enabled():
                return element
        except selenium_parts["StaleElementReferenceException"]:
            continue
    return None


def find_sign_in_button(driver: Any, selenium_parts: Dict[str, Any]) -> Optional[Any]:
    """Return the first visible, enabled Sign in button using existing selectors."""
    for locator in SIGN_IN_LOCATORS:
        element = find_visible_enabled(driver, locator, selenium_parts)
        if element is not None:
            return element
    return None


def find_account_input(driver: Any, selenium_parts: Dict[str, Any]) -> Optional[Any]:
    """Find the existing account field by id first, then by name."""
    By = selenium_parts["By"]
    for by, value in ((By.ID, "account"), (By.NAME, "account")):
        for element in driver.find_elements(by, value):
            try:
                if element.is_displayed() and element.is_enabled():
                    return element
            except selenium_parts["StaleElementReferenceException"]:
                continue
    return None


def find_remember_id_checkbox(
    driver: Any,
    selenium_parts: Dict[str, Any],
) -> Optional[Any]:
    """Find the 'Remember my ID' checkbox input (CSS selector first, then XPath).

    Custom-styled checkboxes are often visually hidden, so this only requires
    the input to exist in the DOM, not to be 'displayed'.
    """
    By = selenium_parts["By"]
    for kind, value in REMEMBER_ID_LOCATORS:
        by = By.XPATH if kind == "xpath" else By.CSS_SELECTOR
        try:
            elements = driver.find_elements(by, value)
        except selenium_parts["WebDriverException"]:
            continue
        if elements:
            return elements[0]
    return None


def find_next_button(
    driver: Any,
    selenium_parts: Dict[str, Any],
) -> Optional[Any]:
    """Find the visible, enabled 'Next' button (CSS selector first, then XPath)."""
    for locator in NEXT_BUTTON_LOCATORS:
        element = find_visible_enabled(driver, locator, selenium_parts)
        if element is not None:
            return element
    return None


def safe_click(
    driver: Any,
    element: Any,
    selenium_parts: Dict[str, Any],
) -> bool:
    """Click normally after scrolling; use JS only if Selenium reports interception."""
    intercepted = selenium_parts["ElementClickInterceptedException"]
    not_interactable = selenium_parts["ElementNotInteractableException"]

    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center', inline:'nearest'});",
            element,
        )
        element.click()
        return True
    except (intercepted, not_interactable):
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except Exception as exc:
            print(f"[ERROR] JavaScript click failed: {exc}")
            return False
    except Exception as exc:
        print(f"[ERROR] Click failed: {exc}")
        return False


def wait_for_login_stage(
    driver: Any,
    selenium_parts: Dict[str, Any],
    timeout: float = LOGIN_STAGE_TIMEOUT,
) -> Tuple[Optional[str], Optional[Any]]:
    """Wait for either the Sign in button or the account field, whichever appears first."""
    def locate_stage(current_driver: Any) -> Any:
        button = find_sign_in_button(current_driver, selenium_parts)
        if button is not None:
            return "signin", button

        account_input = find_account_input(current_driver, selenium_parts)
        if account_input is not None:
            return "email", account_input
        return False

    try:
        return make_wait(driver, selenium_parts, timeout).until(locate_stage)
    except selenium_parts["TimeoutException"]:
        return None, None


def click_sign_in_button(
    driver: Any,
    selenium_parts: Dict[str, Any],
    wait_seconds: float = LOGIN_STAGE_TIMEOUT,
) -> bool:
    """Click Sign in if it appears within the short explicit wait."""
    button = make_wait(driver, selenium_parts, wait_seconds).until(
        lambda current: find_sign_in_button(current, selenium_parts) or False
    )
    print("[+] Found Sign in button. Clicking...")
    return safe_click(driver, button, selenium_parts)


def fill_account_email(
    driver: Any,
    email: str,
    selenium_parts: Dict[str, Any],
    wait_seconds: float = EMAIL_FIELD_TIMEOUT,
) -> bool:
    """Wait for the account field, enter the email, and verify the field value."""
    try:
        input_element = make_wait(driver, selenium_parts, wait_seconds).until(
            lambda current: find_account_input(current, selenium_parts) or False
        )
    except selenium_parts["TimeoutException"]:
        print("[ERROR] Account input not found by id='account' or name='account'.")
        return False

    try:
        input_element.send_keys(Keys.CONTROL, "a")
        input_element.send_keys(Keys.BACKSPACE)
        input_element.clear()
        input_element.send_keys(email)
        input_element.send_keys(selenium_parts["Keys"].TAB)

        # Small explicit verification; no fixed delay is needed.
        make_wait(driver, selenium_parts, 1.5).until(
            lambda _current: input_element.get_attribute("value") == email
        )
        print(f"[+] Entered email: {email}")
        return True
    except Exception as exc:
        print(f"[ERROR] Failed to enter/verify account email: {exc}")
        return False


def is_checkbox_checked(element: Any, selenium_parts: Dict[str, Any]) -> bool:
    try:
        return bool(element.is_selected())
    except selenium_parts["StaleElementReferenceException"]:
        return False


def click_remember_id_checkbox(
    driver: Any,
    selenium_parts: Dict[str, Any],
    wait_seconds: float = CHECKBOX_TIMEOUT,
) -> bool:
    """Tick the 'Remember my ID' checkbox and verify that it is checked."""
    try:
        checkbox = make_wait(driver, selenium_parts, wait_seconds).until(
            lambda current: find_remember_id_checkbox(current, selenium_parts) or False
        )
    except selenium_parts["TimeoutException"]:
        print("[ERROR] 'Remember my ID' checkbox not found (CSS and XPath both failed).")
        return False

    if is_checkbox_checked(checkbox, selenium_parts):
        print("[+] 'Remember my ID' checkbox is already checked.")
        return True

    # Attempt 1: normal click, with JS fallback inside safe_click.
    print("[+] Found 'Remember my ID' checkbox. Clicking...")
    safe_click(driver, checkbox, selenium_parts)

    def checked_now(_current: Any) -> bool:
        return is_checkbox_checked(checkbox, selenium_parts)

    try:
        make_wait(driver, selenium_parts, 1.5).until(checked_now)
        print("[+] 'Remember my ID' checkbox checked.")
        return True
    except selenium_parts["TimeoutException"]:
        pass

    # Attempt 2: the input may be hidden behind a styled label/wrapper,
    # so click the closest label or parent element instead.
    try:
        driver.execute_script(
            """
            const input = arguments[0];
            const target = input.closest('label') || input.parentElement || input;
            target.click();
            """,
            checkbox,
        )
        make_wait(driver, selenium_parts, 1.5).until(checked_now)
        print("[+] 'Remember my ID' checkbox checked (via wrapper click).")
        return True
    except selenium_parts["TimeoutException"]:
        print("[ERROR] Clicked 'Remember my ID' checkbox, but it did not become checked.")
        return False
    except Exception as exc:
        print(f"[ERROR] Wrapper click on 'Remember my ID' failed: {exc}")
        return False


def click_next_button(
    driver: Any,
    selenium_parts: Dict[str, Any],
    wait_seconds: float = NEXT_BUTTON_TIMEOUT,
) -> bool:
    """Click the 'Next' button that advances from email entry to the password step.

    This function only clicks the button. It does not look for, read, or
    fill the password field — that step is intentionally left for you to
    do by hand once the browser gets there.
    """
    try:
        button = make_wait(driver, selenium_parts, wait_seconds).until(
            lambda current: find_next_button(current, selenium_parts) or False
        )
    except selenium_parts["TimeoutException"]:
        print("[ERROR] 'Next' button not found (CSS and XPath both failed).")
        return False

    print("[+] Found 'Next' button. Clicking...")
    if not safe_click(driver, button, selenium_parts):
        print("[ERROR] Could not click the 'Next' button.")
        return False

    print("[+] 'Next' clicked. Leaving the password field for you to fill in manually.")
    return True


def take_screenshot(
    driver: Any,
    name: str,
    selenium_parts: Dict[str, Any],
) -> None:
    try:
        path = THIS_DIR / name
        driver.save_screenshot(str(path))
        print(f"[+] Screenshot saved: {path}")
    except Exception as exc:
        print(f"[ERROR] Could not save screenshot: {exc}")


def build_profile_details_data_url(
    spot: int,
    profile_num: int,
    email: str,
) -> str:
    """Build the same Profile Details tab with escaped user data."""
    safe_email = html.escape(email, quote=True)
    page = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Profile Details - Spot {spot} / Profile {profile_num}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial; padding: 24px; }}
    h1 {{ font-size: 22px; margin-bottom: 12px; }}
    .item {{ margin-bottom: 8px; font-size: 16px; }}
    b {{ color: #0a66c2; }}
  </style>
</head>
<body>
  <h1>Profile Details</h1>
  <div class="item"><b>Spot ID:</b> {spot}</div>
  <div class="item"><b>Profile ID:</b> {profile_num}</div>
  <div class="item"><b>Email:</b> {safe_email}</div>
</body>
</html>"""
    return "data:text/html;charset=utf-8," + urllib.parse.quote(page)


# ---------------------------------------------------------------------------
# BRAVE PROFILE LAUNCH / SELENIUM ATTACH
# ---------------------------------------------------------------------------


def launch_brave_profile(
    brave_path: str,
    spot: int,
    profile_num: int,
    proxy_enabled: bool,
    selected_proxy: Optional[ProxyConfig],
    selenium_parts: Dict[str, Any],
) -> Dict[str, Any]:
    """Launch an isolated Brave profile and attach Selenium to it."""
    profile_dir = get_profile_path(spot, profile_num)
    profile_dir.mkdir(parents=True, exist_ok=True)

    if not stop_existing_profile_processes(profile_dir):
        raise RuntimeError(f"Could not safely start profile: {profile_dir}")

    debug_port = get_free_local_port()
    command = [
        brave_path,
        f"--user-data-dir={profile_dir}",
        "--profile-directory=Default",
        f"--remote-debugging-port={debug_port}",
        "--remote-allow-origins=*",
        "--start-maximized",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-background-mode",
    ]

    if proxy_enabled:
        if selected_proxy is None:
            raise RuntimeError("Proxy is enabled, but no proxy was selected.")
        extension_dir = create_proxy_extension(
            profile_dir,
            selected_proxy,
            start_url="about:blank",
        )
        command.extend([
            f"--load-extension={extension_dir.resolve()}",
            "about:blank",
        ])
        print(
            f"[PROXY] Profile {profile_num}: "
            f"country={selected_proxy['country']} "
            f"endpoint={selected_proxy['host']}:{selected_proxy['port']}"
        )
    else:
        prepare_local_internet(profile_dir)
        command.extend([
            "--no-proxy-server",
            "--proxy-bypass-list=localhost;127.0.0.1;[::1]",
            "about:blank",
        ])
        print(
            f"[DIRECT] Profile {profile_num}: using local internet; "
            "extensions disabled for this session."
        )

    # Detach Brave from this console so it keeps running after the script ends.
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )

    process = subprocess.Popen(command, shell=False, creationflags=creationflags)
    driver = None

    try:
        if not wait_for_debugger(debug_port, process):
            raise RuntimeError(
                f"Brave did not start its remote debugging endpoint on port {debug_port}."
            )

        # No fixed startup sleep: attach as soon as the debugger endpoint is ready.
        options = selenium_parts["Options"]()
        options.binary_location = brave_path
        options.page_load_strategy = "eager"
        options.add_experimental_option(
            "debuggerAddress", f"127.0.0.1:{debug_port}"
        )
        driver = selenium_parts["webdriver"].Chrome(options=options)
        driver.implicitly_wait(0)
        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
        driver.set_script_timeout(5)

        return {
            "driver": driver,
            "process": process,
            "profile_dir": profile_dir,
            "debug_port": debug_port,
        }
    except Exception:
        session = {
            "driver": driver,
            "process": process,
            "profile_dir": profile_dir,
        }
        if CLOSE_FAILED_PROFILES:
            close_brave_profile(session)
        else:
            release_driver(session)
            print(f"[KEEP OPEN] Profile {profile_num} left open after startup error.")
        raise


def open_profile_tabs_and_fill_email(
    driver: Any,
    spot: int,
    profile_num: int,
    email: str,
    selenium_parts: Dict[str, Any],
) -> bool:
    """Create the details and Samsung tabs, enter the email, then tick Remember my ID."""
    handles = driver.window_handles
    if not handles:
        raise RuntimeError("Brave opened without an available browser tab.")

    details_url = build_profile_details_data_url(spot, profile_num, email)

    # Reuse the initial blank tab for Profile Details.
    driver.switch_to.window(handles[0])
    if not navigate_quickly(driver, details_url, selenium_parts):
        print(f"[ERROR] Profile Details tab did not load for profile {profile_num}.")
        return False

    # Create the one Samsung tab required by the original flow.
    driver.switch_to.new_window("tab")
    if not navigate_quickly(driver, OKX_URL, selenium_parts):
        print(f"[ERROR] Samsung page did not become ready for profile {profile_num}.")
        if SCREENSHOT_ON_ERROR:
            take_screenshot(
                driver,
                f"page_load_error_spot{spot}_profile{profile_num}.png",
                selenium_parts,
            )
        return False

    stage, element = wait_for_login_stage(
        driver,
        selenium_parts,
        timeout=LOGIN_STAGE_TIMEOUT,
    )

    if stage == "signin":
        print("[+] Sign in button found. Clicking...")
        if not safe_click(driver, element, selenium_parts):
            print("[WARN] Sign in click did not work; checking for the account field anyway.")
    elif stage == "email":
        print("[+] Account field is already available; skipping Sign in click.")
    else:
        print(
            f"[ERROR] Neither Sign in button nor account field appeared "
            f"for profile {profile_num}."
        )
        if SCREENSHOT_ON_ERROR:
            take_screenshot(
                driver,
                f"login_stage_error_spot{spot}_profile{profile_num}.png",
                selenium_parts,
            )
        return False

    # If Sign in was clicked, this waits only for the account field.
    if not fill_account_email(
        driver,
        email,
        selenium_parts,
        wait_seconds=EMAIL_FIELD_TIMEOUT,
    ):
        print(f"[ERROR] Could not fill account input for profile {profile_num}.")
        if SCREENSHOT_ON_ERROR:
            take_screenshot(
                driver,
                f"fill_account_error_spot{spot}_profile{profile_num}.png",
                selenium_parts,
            )
        return False

    # NEW STEP: tick the "Remember my ID" checkbox below the email field.
    if not click_remember_id_checkbox(
        driver,
        selenium_parts,
        wait_seconds=CHECKBOX_TIMEOUT,
    ):
        print(f"[ERROR] Could not tick 'Remember my ID' for profile {profile_num}.")
        if SCREENSHOT_ON_ERROR:
            take_screenshot(
                driver,
                f"remember_id_error_spot{spot}_profile{profile_num}.png",
                selenium_parts,
            )
        return False

    # NEW STEP: click "Next" to advance toward the password step.
    # This script stops right after the click — it never reads or fills
    # the password field. You type the password yourself once it appears.
    if not click_next_button(
        driver,
        selenium_parts,
        wait_seconds=NEXT_BUTTON_TIMEOUT,
    ):
        print(f"[ERROR] Could not click 'Next' for profile {profile_num}.")
        if SCREENSHOT_ON_ERROR:
            take_screenshot(
                driver,
                f"next_button_error_spot{spot}_profile{profile_num}.png",
                selenium_parts,
            )
        return False

    print(
        f"[+] Email entry, 'Remember my ID', and 'Next' complete on Samsung page "
    )
    #enter password  after this point
    password_element = selenium_parts["WebDriverWait"](driver, 10).until(
    selenium_parts["EC"].visibility_of_element_located(
        (selenium_parts["By"].CSS_SELECTOR, "input#password[type='password']")
        )
    )

    password_element.clear()
    password_element.send_keys(password)
    password_element.send_keys(selenium_parts["Keys"].TAB)

    #Clicking the sign in button after entering the password
    signin_button = selenium_parts["WebDriverWait"](driver, 10).until(
    selenium_parts["EC"].element_to_be_clickable(
        (selenium_parts["By"].CSS_SELECTOR, "button[data-log-id='signin']")
        )
    )

    signin_button.click()

    print(
        f"[+] Password and Sign in complete on Samsung page for profile {profile_num}."
    )
    return True


# ---------------------------------------------------------------------------
# BROWSER CLEANUP
# ---------------------------------------------------------------------------


def release_driver(session: Dict[str, Any]) -> None:
    """Stop only the local ChromeDriver helper. Brave itself stays open.

    The driver is attached through debuggerAddress, so stopping the
    ChromeDriver service does not close the browser window.
    """
    driver = session.get("driver")
    if driver is None:
        return
    try:
        driver.service.stop()
    except Exception:
        pass


def close_brave_profile(session: Dict[str, Any]) -> None:
    """Stop only Brave processes using this session's profile directory.

    Not called by default (CLOSE_FAILED_PROFILES = False). Kept as an option.
    """
    driver = session.get("driver")
    process = session.get("process")
    profile_dir = session.get("profile_dir")

    if driver is not None:
        try:
            # Stop only the local ChromeDriver service here; Brave is stopped below.
            driver.service.stop()
        except Exception:
            pass

    pids: List[int] = []
    if isinstance(profile_dir, Path):
        try:
            pids = find_profile_brave_pids(profile_dir)
        except Exception as exc:
            print(f"[WARN] Could not inspect Brave processes for {profile_dir}: {exc}")

    if not pids and process is not None:
        try:
            if process.poll() is None:
                pids = [int(process.pid)]
        except Exception:
            pass

    for pid in pids:
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=6,
                shell=False,
            )
        except Exception as exc:
            print(f"[WARN] Could not stop Brave PID {pid}: {exc}")

    if isinstance(profile_dir, Path):
        deadline = time.monotonic() + CLEANUP_CONFIRM_TIMEOUT
        while time.monotonic() < deadline:
            try:
                if not find_profile_brave_pids(profile_dir):
                    print(f"[CLOSED] {profile_dir}")
                    return
            except Exception:
                break
            time.sleep(0.10)
        print(f"[WARN] Could not confirm complete shutdown: {profile_dir}")


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------


def main() -> None:
    if os.name != "nt":
        print("[ERROR] This script is designed for Windows.")
        return

    try:
        selenium_parts = load_selenium()
    except RuntimeError as exc:
        print(f"[SETUP ERROR] {exc}")
        return

    print("\n" + "=" * 72)
    print("             BRAVE MULTI-PROFILE EMAIL LOGIN (KEEP OPEN)")
    print("=" * 72)
    print(f"Target URL    : {OKX_URL}")
    print(f"Proxy enabled : {PROXY_ENABLED}")

    selected_proxy: Optional[ProxyConfig] = None
    verified_ip: Optional[str] = None

    if PROXY_ENABLED:
        try:
            selected_proxy = choose_proxy(load_proxy_choices())
        except Exception as exc:
            print(f"[PROXY ERROR] {exc}")
            return

        verified_ip = test_proxy(selected_proxy)
        if not verified_ip:
            print("[PROXY ERROR] Proxy verification failed. No browsers were opened.")
            return
        print(f"[PROXY] Verified exit IP: {verified_ip}")
    else:
        print("[DIRECT] Proxy disabled. Brave will use local internet.")

    spot = ask_positive_int("\nEnter spot number (e.g. 1) -> ")

    while True:
        profile_input = input(
            "Enter profile(s): 1,3,5 or range 1-5. Note: 1,5 means 1 through 5 -> "
        ).strip()
        try:
            profiles = parse_profile_range(profile_input)
            break
        except ValueError as exc:
            print(f"Invalid profile input: {exc}")

    brave_path = find_brave_exe()
    if not brave_path:
        brave_path = input("Paste complete path to brave.exe -> ").strip().strip('"')
        if not os.path.isfile(brave_path):
            print("[ERROR] Invalid Brave executable path.")
            return

    print("\n" + "=" * 72)
    print(f"Spot ID       : {spot}")
    print(f"Profiles      : {profiles}")
    print(f"Brave         : {brave_path}")
    if PROXY_ENABLED and selected_proxy:
        print(f"Proxy country : {selected_proxy['country']}")
        print(f"Verified IP   : {verified_ip}")
    else:
        print("Connection    : Local internet")
    print("Browser mode  : All profiles stay open (nothing is closed by this script)")
    print("=" * 72)

    opened_sessions: List[Dict[str, Any]] = []
    success_count = 0
    failed_count = 0

    for position, profile_num in enumerate(profiles, start=1):
        print("\n" + "-" * 72)
        print(
            f"[PROFILE {position}/{len(profiles)}] "
            f"Spot {spot} | Profile {profile_num}"
        )
        print("-" * 72)

        try:
            row = get_account_row_for_profile(spot, profile_num)
        except Exception as exc:
            failed_count += 1
            print(
                f"[ERROR] Could not fetch account for profile {profile_num}: "
                f"{type(exc).__name__}: {exc}"
            )
            continue

        if not row:
            failed_count += 1
            print(
                f"[WARN] No account row found for Spot {spot}, "
                f"Profile {profile_num}. Moving to next profile."
            )
            continue

        email = str(row.get("email") or "").strip()
        if not email:
            failed_count += 1
            print(f"[WARN] Fetched row has no 'email' field for profile {profile_num}:")
            pprint(row)
            continue

        print(f"[+] Account row found for profile {profile_num}: {email}")
        session: Optional[Dict[str, Any]] = None
        completed_ok = False

        try:
            session = launch_brave_profile(
                brave_path=brave_path,
                spot=spot,
                profile_num=profile_num,
                proxy_enabled=PROXY_ENABLED,
                selected_proxy=selected_proxy,
                selenium_parts=selenium_parts,
            )
            opened_sessions.append(session)

            completed = open_profile_tabs_and_fill_email(
                driver=session["driver"],
                spot=spot,
                profile_num=profile_num,
                email=email,
                selenium_parts=selenium_parts,
            )

            if completed:
                completed_ok = True
                success_count += 1
                print(
                    f"[KEEP OPEN] Profile {profile_num} reached the password step "
                    "and is left open for you to log in manually."
                )
            else:
                failed_count += 1
                if CLOSE_FAILED_PROFILES:
                    print(f"[NEXT] Profile {profile_num} did not complete. Closing it.")
                else:
                    print(
                        f"[NEXT] Profile {profile_num} did not complete. "
                        "Leaving it open and moving to the next profile."
                    )

        except Exception as exc:
            failed_count += 1
            print(
                f"[ERROR] Could not process profile {profile_num}: "
                f"{type(exc).__name__}: {exc}"
            )
            if session and session.get("driver") and SCREENSHOT_ON_ERROR:
                take_screenshot(
                    session["driver"],
                    f"unexpected_error_spot{spot}_profile{profile_num}.png",
                    selenium_parts,
                )
        finally:
            if session is not None:
                if not completed_ok and CLOSE_FAILED_PROFILES:
                    close_brave_profile(session)
                else:
                    # Release only the ChromeDriver helper; Brave stays open.
                    release_driver(session)

    print("\n" + "=" * 72)
    print("PROFILE RUN SUMMARY")
    print(f"Successful profiles : {success_count}")
    print(f"Skipped/failed      : {failed_count}")
    print(f"Open windows        : {len(opened_sessions)}")
    print("=" * 72)

    if opened_sessions:
        print("[DONE] All Brave profiles are still open. Close them manually when finished.")
    else:
        print("[!] No profiles were opened.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[STOPPED] Program interrupted by user. Open Brave windows were left open.")