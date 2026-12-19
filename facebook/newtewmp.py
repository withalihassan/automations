import os
import platform
import shutil
import socket
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


# ============================================================
# SETTINGS
# ============================================================

WEBSITE_URL = "https://www.facebook.com/"
LIBREWOLF_BINARY = None  # Set a full executable path if auto-detection fails.

BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = BASE_DIR / "librewolf_profiles" / "my_website_profile"
KEYS_FILE = BASE_DIR / "keys.txt"
NOAC_FILE = BASE_DIR / "noac.txt"
ACCEPTED_FILE = BASE_DIR / "accepted.txt"
DEBUG_DIR = BASE_DIR / "selenium_debug"

MAX_SUCCESSFUL_CYCLES = 10

PAGE_WAIT_SECONDS = 35
POST_SUBMIT_CHECK_SECONDS = 2.5
POLL_FREQUENCY_SECONDS = 0.15

# Fixed UI-stability pauses (not randomized timing). Explicit element/page waits
# remain the primary synchronization mechanism; these pauses prevent actions
# from firing back-to-back while the local portal is rendering.
PAGE_SETTLE_SECONDS = 1.25
BEFORE_CLICK_PAUSE_SECONDS = 0.35
AFTER_CLICK_PAUSE_SECONDS = 0.85
AFTER_KEY_ENTRY_PAUSE_SECONDS = 0.65
WORKING_CLICK_DELAY_SECONDS = 1.25
KEY_DELAY_SECONDS = 0.8
# On the first page load, wait this long for a delayed cookie popup to appear.
# Increase this value if the portal displays its consent dialog slowly.
COOKIE_POPUP_STARTUP_WAIT_SECONDS = 15
COOKIE_POPUP_AFTER_NAV_WAIT_SECONDS = 6
COOKIE_POPUP_REOPEN_WAIT_SECONDS = 6
COOKIE_POPUP_DISMISS_SECONDS = 8

COOKIE_ALLOW_ALL_XPATHS = (
    "//span[normalize-space(.)='Allow all cookies']/ancestor::*[self::button or @role='button'][1]",
    "//span[normalize-space(.)='Allow all cookies']/ancestor::button[1]",
)

RECOVERY_LINK_CSS = 'a[role="link"][href^="/recover/initiate/"]'

KEY_INPUT_XPATHS = (
    "//input[@type='text' and @id = //label[@for]/@for]",
    "//div[.//label[@for]]/input[@type='text']",
)

INITIAL_CONTINUE_XPATHS = (
    "//div[@role='button' and @tabindex='0' and .//span[normalize-space()='Continue']]",
    "//span[normalize-space()='Continue']/ancestor::div[@role='button'][1]",
)

POST_RADIO_CONTINUE_XPATHS = (
    "//div[@role='button' and @tabindex='0' and .//span[normalize-space()='Continue']]",
    "//span[normalize-space()='Continue']/ancestor::div[@role='button'][1]",
)

WORKING_BUTTON_XPATHS = (
    r"""//div[@role='button' and @tabindex='0' and .//span[normalize-space(.)="Didn't get a code?"]]""",

    r"""//span[normalize-space(.)="Didn't get a code?"]/ancestor::div[@role='button'][1]""",

    r"""//span[normalize-space(.)="Didn't get a code"]/ancestor::div[@role='button'][1]""",
)


# ============================================================
# CONSOLE LOGGING / DIAGNOSTICS
# ============================================================

def log(message: str, level: str = "INFO") -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [{level}] {message}", flush=True)


def mask_key(key: str) -> str:
    if len(key) <= 4:
        return "*" * len(key)
    return "*" * (len(key) - 4) + key[-4:]


def save_debug_snapshot(driver, label: str) -> None:
    """Save the current page screenshot and HTML when a workflow step fails."""
    if driver is None:
        return

    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = DEBUG_DIR / f"{stamp}_{safe_label}"

    try:
        path = prefix.with_suffix(".png")
        driver.save_screenshot(str(path))
        log(f"Screenshot saved: {path}", "DEBUG")
    except WebDriverException as exc:
        log(f"Could not save screenshot: {exc}", "WARNING")

    try:
        path = prefix.with_suffix(".html")
        path.write_text(driver.page_source, encoding="utf-8")
        log(f"Page HTML saved: {path}", "DEBUG")
    except (OSError, WebDriverException) as exc:
        log(f"Could not save page HTML: {exc}", "WARNING")


# ============================================================
# LOCALHOST GUARD AND KEY FILES
# ============================================================

def ensure_local_url(url: str) -> None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(
            "Safety check failed: the script only runs against localhost, "
            "127.0.0.1, or ::1."
        )


def ensure_driver_local_url(driver) -> None:
    """Stop if the browser has navigated away from the configured local host."""
    ensure_local_url(driver.current_url)


def ensure_element_navigation_is_local(driver, element) -> None:
    """Validate anchor destinations and HTML form actions before clicking."""
    ensure_driver_local_url(driver)

    tag_name = (element.tag_name or "").lower()
    if tag_name == "a":
        href = element.get_attribute("href")
        if href:
            ensure_local_url(urljoin(driver.current_url, href))

    form_action = driver.execute_script(
        "const form = arguments[0].closest('form'); "
        "return form ? (form.getAttribute('action') || window.location.href) : null;",
        element,
    )
    if form_action:
        ensure_local_url(urljoin(driver.current_url, form_action))


def wait_for_document_ready(driver, timeout: int = PAGE_WAIT_SECONDS) -> None:
    """Wait until the current local document reports that loading is complete."""
    WebDriverWait(
        driver,
        timeout,
        poll_frequency=POLL_FREQUENCY_SECONDS,
    ).until(lambda current_driver: current_driver.execute_script(
        "return document.readyState"
    ) == "complete")


def open_local_url(
    driver,
    url: str,
    cookie_wait_seconds: float = COOKIE_POPUP_REOPEN_WAIT_SECONDS,
) -> None:
    """Open a local URL, then wait for and dismiss a delayed cookie popup."""
    ensure_local_url(url)
    try:
        driver.get(url)
    except TimeoutException:
        # A slow page load should not skip the cookie check. Selenium may still
        # have the page partially rendered and interactive.
        log("Page-load timeout while opening the local URL; checking the current page.", "WARNING")
    finally:
        # Check the final address even if Selenium reports a page-load timeout.
        ensure_driver_local_url(driver)

    try:
        wait_for_document_ready(driver, timeout=PAGE_WAIT_SECONDS)
    except TimeoutException:
        log("Document did not report readyState=complete in time; waiting for the required page elements instead.", "WARNING")

    time.sleep(PAGE_SETTLE_SECONDS)

    # Do not start the next page interaction until this popup check has finished.
    handle_cookie_popup(driver, timeout=cookie_wait_seconds)


def load_rejected_keys() -> set[str]:
    NOAC_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOAC_FILE.touch(exist_ok=True)
    with NOAC_FILE.open("r", encoding="utf-8-sig") as handle:
        return {line.strip() for line in handle if line.strip()}


def load_accepted_keys() -> set[str]:
    ACCEPTED_FILE.parent.mkdir(parents=True, exist_ok=True)
    ACCEPTED_FILE.touch(exist_ok=True)
    with ACCEPTED_FILE.open("r", encoding="utf-8-sig") as handle:
        return {line.strip() for line in handle if line.strip()}


def read_test_keys() -> list[str]:
    """Load non-empty keys, excluding keys already rejected or accepted."""
    if not KEYS_FILE.is_file():
        raise FileNotFoundError(
            f"Missing {KEYS_FILE}. Create keys.txt with one local test key per line."
        )

    rejected = load_rejected_keys()
    accepted = load_accepted_keys()

    with KEYS_FILE.open("r", encoding="utf-8-sig") as handle:
        source_keys = [line.strip() for line in handle if line.strip()]

    if not source_keys:
        raise ValueError("keys.txt does not contain any non-empty keys.")

    already_processed = rejected | accepted
    remaining = []
    seen = set(already_processed)
    for key in source_keys:
        if key not in seen:
            remaining.append(key)
            seen.add(key)
    skipped = len(source_keys) - len(remaining)

    log(f"Loaded {len(source_keys)} non-empty entries from keys.txt.", "OK")
    if skipped:
        log(f"Skipping {skipped} key(s) already recorded in noac.txt or accepted.txt.", "INFO")
    if not remaining:
        log("No unused keys remain in keys.txt.", "WARNING")
    return remaining


def append_rejected_key(key: str, logged_keys: set[str]) -> bool:
    """Append a rejected key immediately, once, and as a single line."""
    if key in logged_keys:
        log("Key is already in noac.txt; duplicate line not written.", "INFO")
        return False

    with NOAC_FILE.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(key + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    logged_keys.add(key)
    log(f"Rejected key saved in: {NOAC_FILE}", "OK")
    return True


def append_accepted_key(key: str, accepted_keys: set[str]) -> bool:
    """Persist a successfully completed key once, so later cycles skip it."""
    if key in accepted_keys:
        log("Key is already in accepted.txt; duplicate line not written.", "INFO")
        return False

    with ACCEPTED_FILE.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(key + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    accepted_keys.add(key)
    log(f"Successfully completed key saved in: {ACCEPTED_FILE}", "OK")
    return True


# ============================================================
# LIBREWOLF SETUP
# ============================================================

def find_librewolf() -> str:
    if LIBREWOLF_BINARY:
        binary = Path(LIBREWOLF_BINARY).expanduser()
        if binary.is_file():
            return str(binary)
        raise FileNotFoundError(f"LibreWolf executable not found: {binary}")

    system = platform.system()
    candidates = []

    if system == "Darwin":
        candidates = [
            Path("/Applications/LibreWolf.app/Contents/MacOS/librewolf"),
            Path.home() / "Applications/LibreWolf.app/Contents/MacOS/librewolf",
            Path("/Applications/LibreWolf.app/Contents/MacOS/firefox"),
        ]
    elif system == "Windows":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "LibreWolf/librewolf.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "LibreWolf/librewolf.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/LibreWolf/librewolf.exe",
        ]
    elif system == "Linux":
        candidates = [
            Path("/usr/bin/librewolf"),
            Path("/usr/lib/librewolf/librewolf"),
            Path("/opt/librewolf/librewolf"),
        ]

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    found = shutil.which("librewolf")
    if found:
        return found

    raise FileNotFoundError(
        "Could not find LibreWolf. Set LIBREWOLF_BINARY to its executable path."
    )


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ============================================================
# ELEMENT HELPERS
# ============================================================

def find_visible_enabled(driver, by: By, locator: str):
    try:
        elements = driver.find_elements(by, locator)
    except WebDriverException:
        return None

    for element in elements:
        try:
            if element.is_displayed() and element.is_enabled():
                return element
        except StaleElementReferenceException:
            continue
    return None


def get_key_input(driver):
    for xpath in KEY_INPUT_XPATHS:
        element = find_visible_enabled(driver, By.XPATH, xpath)
        if element:
            return element
    return None


def wait_for_key_input(driver):
    log("Locating the enrollment-key input...")
    return WebDriverWait(driver, PAGE_WAIT_SECONDS, poll_frequency=POLL_FREQUENCY_SECONDS).until(
        lambda current_driver: get_key_input(current_driver) or False
    )


def find_button(driver, xpaths):
    for xpath in xpaths:
        element = find_visible_enabled(driver, By.XPATH, xpath)
        if element:
            return element
    return None


def click_element(driver, element, description: str) -> None:
    ensure_element_navigation_is_local(driver, element)
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    time.sleep(BEFORE_CLICK_PAUSE_SECONDS)
    try:
        element.click()
    except (
        ElementClickInterceptedException,
        ElementNotInteractableException,
        StaleElementReferenceException,
    ):
        log(f"Normal click did not work for {description}; trying JavaScript click.", "WARNING")
        driver.execute_script("arguments[0].click();", element)
    ensure_driver_local_url(driver)
    log(f"Clicked {description}.", "OK")
    time.sleep(AFTER_CLICK_PAUSE_SECONDS)


def click_button_by_xpaths(driver, xpaths, description: str, timeout: int = PAGE_WAIT_SECONDS) -> None:
    button = WebDriverWait(driver, timeout, poll_frequency=POLL_FREQUENCY_SECONDS).until(
        lambda current_driver: find_button(current_driver, xpaths) or False
    )
    click_element(driver, button, description)


def find_cookie_allow_button(driver, require_enabled: bool = True):
    """Find the visible Allow all cookies button using both supplied XPaths."""
    for xpath in COOKIE_ALLOW_ALL_XPATHS:
        try:
            elements = driver.find_elements(By.XPATH, xpath)
        except WebDriverException:
            continue

        for button in elements:
            try:
                if not button.is_displayed():
                    continue
                if require_enabled and not button.is_enabled():
                    continue
                return button
            except StaleElementReferenceException:
                continue
    return None


def handle_cookie_popup(driver, timeout: float = COOKIE_POPUP_STARTUP_WAIT_SECONDS) -> bool:
    """Wait for an optional cookie popup, accept it, and verify it disappears.

    The function waits for the full supplied detection window when the popup is
    not immediately present. This is important because the portal may render
    its cookie dialog several seconds after the page itself has loaded.
    """
    ensure_driver_local_url(driver)
    timeout = max(0.0, timeout)
    deadline = time.monotonic() + timeout
    cookie_button = None
    visible_but_disabled = False

    log(
        f"Checking for the 'Allow all cookies' popup (up to {timeout:g} seconds)...",
        "INFO",
    )

    while True:
        # Prefer the enabled control, but remember if the popup is visible
        # while its button is still disabled/loading.
        cookie_button = find_cookie_allow_button(driver, require_enabled=True)
        if cookie_button:
            break

        visible_but_disabled = (
            find_cookie_allow_button(driver, require_enabled=False) is not None
        )
        if time.monotonic() >= deadline:
            if visible_but_disabled:
                save_debug_snapshot(driver, "cookie_popup_button_disabled")
                raise RuntimeError(
                    "The cookie popup is visible, but 'Allow all cookies' did not "
                    "become enabled before the wait timed out."
                )
            log("No cookie popup detected during the initial wait; continuing.", "INFO")
            return False

        time.sleep(min(POLL_FREQUENCY_SECONDS, max(0.0, deadline - time.monotonic())))

    log("Cookie popup detected. Clicking 'Allow all cookies'...", "OK")

    try:
        click_element(driver, cookie_button, "Allow all cookies")
    except (ElementClickInterceptedException, ElementNotInteractableException,
            StaleElementReferenceException, WebDriverException) as exc:
        log(f"Standard cookie-button click failed ({type(exc).__name__}); retrying with a fresh element.", "WARNING")
        cookie_button = find_cookie_allow_button(driver, require_enabled=True)
        if not cookie_button:
            # The popup may have disappeared while Selenium was attempting the click.
            if find_cookie_allow_button(driver, require_enabled=False) is None:
                log("Cookie popup disappeared during the click; continuing.", "OK")
                return True
            save_debug_snapshot(driver, "cookie_popup_click_failed")
            raise RuntimeError(
                "The cookie popup is still visible, but its button could not be located again."
            ) from exc

        # Keep the same localhost checks while using JavaScript as a final click fallback.
        ensure_driver_local_url(driver)
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", cookie_button)
        driver.execute_script("arguments[0].click();", cookie_button)
        ensure_driver_local_url(driver)

    popup_gone = lambda current_driver: (
        find_cookie_allow_button(current_driver, require_enabled=False) is None
    )

    # Give the normal click a short opportunity to close the dialog.
    try:
        WebDriverWait(
            driver,
            min(3, COOKIE_POPUP_DISMISS_SECONDS),
            poll_frequency=POLL_FREQUENCY_SECONDS,
        ).until(popup_gone)
        log("Cookie popup dismissed successfully. Continuing with the workflow.", "OK")
        return True
    except TimeoutException:
        pass

    # If the popup is still visible, retry once with JavaScript on a freshly
    # located element. This handles portals whose overlay intercepts normal clicks.
    retry_button = find_cookie_allow_button(driver, require_enabled=True)
    if retry_button:
        log("Cookie popup is still visible; retrying the button with JavaScript click.", "WARNING")
        ensure_driver_local_url(driver)
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", retry_button)
        driver.execute_script("arguments[0].click();", retry_button)
        ensure_driver_local_url(driver)

    try:
        WebDriverWait(
            driver,
            COOKIE_POPUP_DISMISS_SECONDS,
            poll_frequency=POLL_FREQUENCY_SECONDS,
        ).until(popup_gone)
        log("Cookie popup dismissed successfully after retry. Continuing with the workflow.", "OK")
        return True
    except TimeoutException as exc:
        save_debug_snapshot(driver, "cookie_popup_not_dismissed")
        raise RuntimeError(
            "The 'Allow all cookies' button was clicked and retried, but the popup "
            "is still visible. The workflow has stopped before entering any key."
        ) from exc


def click_enrollment_link(driver, description: str = "enrollment/recovery link") -> None:
    ensure_driver_local_url(driver)

    def link_ready_or_dismiss_cookie(current_driver):
        # A cookie banner can appear late, including while the link is loading.
        handle_cookie_popup(current_driver, timeout=0)
        return EC.element_to_be_clickable((By.CSS_SELECTOR, RECOVERY_LINK_CSS))(current_driver)

    link = WebDriverWait(
        driver, PAGE_WAIT_SECONDS, poll_frequency=POLL_FREQUENCY_SECONDS
    ).until(link_ready_or_dismiss_cookie)
    click_element(driver, link, description)

    # A consent dialog may also be rendered on the enrollment page. Clear it
    # before locating or entering any key.
    handle_cookie_popup(driver, timeout=COOKIE_POPUP_AFTER_NAV_WAIT_SECONDS)


def enter_key(driver, key: str) -> None:
    ensure_driver_local_url(driver)
    # Final safety check: do not type while a cookie popup is still displayed.
    handle_cookie_popup(driver, timeout=0)
    input_element = wait_for_key_input(driver)
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", input_element)
    input_element.click()
    input_element.clear()
    input_element.send_keys(key)

    def value_is_set(current_driver):
        current = get_key_input(current_driver)
        if not current:
            return False
        try:
            return current if current.get_attribute("value") == key else False
        except StaleElementReferenceException:
            return False

    WebDriverWait(driver, 5, poll_frequency=0.1).until(value_is_set)
    log(f"Key entered and verified: {mask_key(key)}", "OK")
    time.sleep(AFTER_KEY_ENTRY_PAUSE_SECONDS)


def wait_for_post_submit_state(driver) -> str:
    """After a short render wait, classify by whether the key input remains.

    The local portal's next-step Continue button is then used as the required
    positive interaction check. No radio element is located, waited for, or
    clicked. If the input remains visible, the key is recorded as rejected.
    """
    log(
        f"Waiting {POST_SUBMIT_CHECK_SECONDS:g} seconds for the page to update after submission...",
        "INFO",
    )
    time.sleep(POST_SUBMIT_CHECK_SECONDS)

    if get_key_input(driver):
        log(
            "Enrollment-key input is still visible after submission; recording this key as rejected.",
            "WARNING",
        )
        return "rejected"

    log(
        "Enrollment-key input is no longer visible. Treating this as the next-stage state; no radio check will be performed.",
        "OK",
    )
    return "accepted"

def reset_rejected_form_for_next_key(driver) -> None:
    """Clear the still-visible key field; reload the same local form as fallback."""
    log("Preparing the key field for the next test key...")
    input_element = get_key_input(driver)

    if input_element:
        try:
            input_element.clear()

            def field_is_empty(current_driver):
                current = get_key_input(current_driver)
                if not current:
                    return False
                try:
                    return (current.get_attribute("value") or "") == ""
                except StaleElementReferenceException:
                    return False

            WebDriverWait(driver, 5, poll_frequency=0.1).until(field_is_empty)
            log("Enrollment-key input cleared successfully.", "OK")
            time.sleep(KEY_DELAY_SECONDS)
            return
        except (TimeoutException, WebDriverException) as exc:
            log(f"Could not clear the current input ({exc}); reloading the local form.", "WARNING")

    current_url = driver.current_url
    ensure_local_url(current_url)
    log(f"Reloading local form: {current_url}", "INFO")
    open_local_url(
        driver,
        current_url,
        cookie_wait_seconds=COOKIE_POPUP_REOPEN_WAIT_SECONDS,
    )

    input_element = get_key_input(driver)
    if not input_element:
        # If the route returns to the landing page, click the same enrollment link again.
        click_enrollment_link(driver, "enrollment/recovery link after reload")
        wait_for_key_input(driver)

    log("Local enrollment form is ready for the next test key.", "OK")
    time.sleep(KEY_DELAY_SECONDS)


def click_working_twice(driver) -> None:
    for click_number in (1, 2):
        log(f"Locating the working button ({click_number}/2)...")
        click_button_by_xpaths(
            driver,
            WORKING_BUTTON_XPATHS,
            f"working button ({click_number}/2)",
            timeout=PAGE_WAIT_SECONDS,
        )
        if click_number == 1:
            log(f"Waiting {WORKING_CLICK_DELAY_SECONDS} second before second click...")
            time.sleep(WORKING_CLICK_DELAY_SECONDS)


def go_back_twice_to_key_input(driver) -> None:
    """Use browser history twice and wait until the next key input is ready.

    This deliberately avoids reloading WEBSITE_URL or reopening the enrollment
    link between successful cycles. The browser must remain on the configured
    local host throughout both history navigations.
    """
    ensure_driver_local_url(driver)

    for back_number in (1, 2):
        log(f"Navigating backward in browser history ({back_number}/2)...", "INFO")
        try:
            driver.back()
        except TimeoutException:
            # Firefox may report a page-load timeout even though history
            # navigation has started. Verify the destination and wait below.
            log(
                f"Browser-back navigation {back_number}/2 timed out; checking the page now displayed.",
                "WARNING",
            )

        ensure_driver_local_url(driver)

        try:
            wait_for_document_ready(driver, timeout=PAGE_WAIT_SECONDS)
        except TimeoutException:
            log(
                f"Page did not report readyState=complete after back {back_number}/2; "
                "waiting for the required key input after both back actions.",
                "WARNING",
            )

        time.sleep(PAGE_SETTLE_SECONDS)
        ensure_driver_local_url(driver)

    # A cookie dialog may reappear during browser-history navigation.
    handle_cookie_popup(
        driver,
        timeout=COOKIE_POPUP_REOPEN_WAIT_SECONDS,
    )

    log("Waiting for the enrollment-key input after going back twice...")
    try:
        wait_for_key_input(driver)
    except TimeoutException as exc:
        save_debug_snapshot(driver, "key_input_not_found_after_two_back_actions")
        raise TimeoutException(
            "The browser went back twice, but the enrollment-key input did not "
            "appear. The script stopped without reloading the page."
        ) from exc

    log("Enrollment-key input is ready for the next key.", "OK")
    time.sleep(KEY_DELAY_SECONDS)


# ============================================================
# PROCESS KEYS
# ============================================================

def process_keys(
    driver,
    keys: list[str],
    logged_keys: set[str],
    accepted_keys: set[str],
):
    rejected_this_run = 0

    for index, key in enumerate(keys, start=1):
        log("-" * 60)
        log(f"Starting test key {index}/{len(keys)}: {mask_key(key)}")

        try:
            ensure_driver_local_url(driver)
            enter_key(driver, key)
            log("Submitting key by clicking the first Continue button...")
            click_button_by_xpaths(
                driver,
                INITIAL_CONTINUE_XPATHS,
                "Continue (submit enrollment key)",
            )

            state = wait_for_post_submit_state(driver)

            if state == "rejected":
                append_rejected_key(key, logged_keys)
                rejected_this_run += 1

                if index < len(keys):
                    reset_rejected_form_for_next_key(driver)
                    continue

                log("All remaining keys have been processed; the enrollment-key input remained visible.", "WARNING")
                return False, rejected_this_run

            if state == "accepted":
                log(
                    "Next-stage state detected because the enrollment-key input disappeared. "
                    "Waiting for the next Continue button; no radio will be selected.",
                    "OK",
                )
                click_button_by_xpaths(
                    driver,
                    POST_RADIO_CONTINUE_XPATHS,
                    "Continue (next enrollment step)",
                    timeout=PAGE_WAIT_SECONDS,
                )

                click_working_twice(driver)
                log("Accepted-state button sequence completed.", "OK")

                # Count a cycle only after the entire successful sequence above.
                append_accepted_key(key, accepted_keys)
                return True, rejected_this_run

            log(
                "This key's result is inconclusive. Stopping without writing it to noac.txt.",
                "WARNING",
            )
            save_debug_snapshot(driver, f"inconclusive_key_{index}")
            return False, rejected_this_run

        except Exception as exc:
            log(f"Error while processing key {index}: {type(exc).__name__}: {exc}", "ERROR")
            save_debug_snapshot(driver, f"key_{index}_error")
            log("Stopping so a Selenium or page error is not mistaken for a rejected key.", "ERROR")
            return False, rejected_this_run

    return False, rejected_this_run


# ============================================================
# MAIN
# ============================================================

def main() -> None:
    driver = None
    successful_cycles = 0
    rejected_count_total = 0

    try:
        print("\n" + "=" * 68)
        print("        LOCAL STUDENT PORTAL - ENROLLMENT KEY TEST")
        print("=" * 68)

        ensure_local_url(WEBSITE_URL)
        log(f"Localhost guard passed: {WEBSITE_URL}", "OK")
        log(f"Successful workflow target: {MAX_SUCCESSFUL_CYCLES}", "INFO")

        NOAC_FILE.touch(exist_ok=True)
        ACCEPTED_FILE.touch(exist_ok=True)
        logged_keys = load_rejected_keys()
        accepted_keys = load_accepted_keys()
        keys = read_test_keys()
        if not keys:
            log("No unused keys are available. Nothing to process.", "WARNING")
            return

        log(f"Keys available to test: {len(keys)}", "OK")
        log(f"Rejected-key file: {NOAC_FILE}", "INFO")
        log(f"Accepted-key file: {ACCEPTED_FILE}", "INFO")

        browser_binary = find_librewolf()
        log(f"LibreWolf executable: {browser_binary}", "OK")

        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        log(f"Persistent profile: {PROFILE_DIR}", "INFO")

        options = Options()
        options.binary_location = browser_binary
        options.add_argument("-profile")
        options.add_argument(str(PROFILE_DIR))
        options.set_preference("browser.startup.homepage", WEBSITE_URL)
        options.set_preference("browser.startup.page", 1)
        options.set_preference("browser.shell.checkDefaultBrowser", False)

        service = Service(service_args=["--marionette-port", str(get_free_port())])
        log("Starting LibreWolf...")
        driver = webdriver.Firefox(service=service, options=options)
        driver.set_page_load_timeout(60)
        log("LibreWolf started successfully.", "OK")

        log(f"Opening local portal: {WEBSITE_URL}")
        try:
            open_local_url(
                driver,
                WEBSITE_URL,
                cookie_wait_seconds=COOKIE_POPUP_STARTUP_WAIT_SECONDS,
            )
        except TimeoutException:
            ensure_driver_local_url(driver)
            log("Initial page load timed out; checking the page currently displayed.", "WARNING")

        log("Waiting for the enrollment link...")
        click_enrollment_link(driver)

        # One successful cycle means the next-stage Continue action and both
        # working clicks completed. Rejected keys do not increase this counter.
        while successful_cycles < MAX_SUCCESSFUL_CYCLES:
            log("=" * 60)
            log(
                f"STARTING SUCCESSFUL WORKFLOW {successful_cycles + 1}/"
                f"{MAX_SUCCESSFUL_CYCLES}",
                "INFO",
            )

            keys = read_test_keys()
            if not keys:
                log(
                    "No unused keys remain. Ending before reaching the cycle target.",
                    "WARNING",
                )
                break

            accepted, rejected_this_cycle = process_keys(
                driver,
                keys,
                logged_keys,
                accepted_keys,
            )
            rejected_count_total += rejected_this_cycle

            if not accepted:
                log(
                    "The current workflow did not complete successfully. "
                    "Stopping without increasing the successful-cycle count.",
                    "WARNING",
                )
                break

            successful_cycles += 1
            log(
                f"Successful workflow cycles: {successful_cycles}/"
                f"{MAX_SUCCESSFUL_CYCLES}",
                "OK",
            )

            if successful_cycles >= MAX_SUCCESSFUL_CYCLES:
                log("Reached the 10-successful-cycle target.", "OK")
                break

            # Keep the same browser tab and navigate back twice instead of
            # reloading WEBSITE_URL or clicking the enrollment link again.
            go_back_twice_to_key_input(driver)

        log("=" * 68)
        log("RUN FINISHED")
        log(f"Successful workflow cycles: {successful_cycles}/{MAX_SUCCESSFUL_CYCLES}")
        log(f"Rejected keys added this run: {rejected_count_total}")
        log(f"Accepted keys recorded: {len(accepted_keys)}")
        log(f"Rejected-key file: {NOAC_FILE}")
        log(f"Accepted-key file: {ACCEPTED_FILE}")
        if driver:
            ensure_driver_local_url(driver)
            log(f"Final URL: {driver.current_url}")
            log(f"Page title: {driver.title}")
        log("Press ENTER to close LibreWolf.")
        input()

    except FileNotFoundError as exc:
        log(str(exc), "FILE ERROR")
    except ValueError as exc:
        log(str(exc), "CONFIG ERROR")
    except TimeoutException as exc:
        log(f"A required element did not appear before timeout: {exc}", "TIMEOUT")
        if driver:
            try:
                ensure_driver_local_url(driver)
                log(f"Current URL: {driver.current_url}", "DEBUG")
            except ValueError as guard_exc:
                log(str(guard_exc), "SAFETY ERROR")
            save_debug_snapshot(driver, "main_timeout")
    except WebDriverException as exc:
        log(f"Selenium/browser error: {exc}", "SELENIUM ERROR")
        if driver:
            try:
                ensure_driver_local_url(driver)
                log(f"Current URL: {driver.current_url}", "DEBUG")
            except ValueError as guard_exc:
                log(str(guard_exc), "SAFETY ERROR")
            save_debug_snapshot(driver, "main_selenium_error")
    except KeyboardInterrupt:
        log("Automation stopped by user.", "INFO")
    except Exception as exc:
        log(f"Unexpected error: {type(exc).__name__}: {exc}", "ERROR")
        if driver:
            save_debug_snapshot(driver, "unexpected_error")
    finally:
        if driver:
            try:
                driver.quit()
                log("LibreWolf closed.", "OK")
            except WebDriverException:
                log("LibreWolf could not be closed cleanly.", "WARNING")


if __name__ == "__main__":
    main()
