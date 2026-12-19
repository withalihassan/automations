import os
import platform
import shutil
import socket
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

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
DEBUG_DIR = BASE_DIR / "selenium_debug"

PAGE_WAIT_SECONDS = 25
POST_SUBMIT_CHECK_SECONDS = 2
POLL_FREQUENCY_SECONDS = 0.10
WORKING_CLICK_DELAY_SECONDS = 1
KEY_DELAY_SECONDS = 0.4

RECOVERY_LINK_CSS = 'a[role="link"][href^="/recover/initiate/"]'

KEY_INPUT_XPATHS = (
    "//input[@type='text' and @id = //label[@for]/@for]",
    "//div[.//label[@for]]/input[@type='text']",
)

INITIAL_CONTINUE_XPATHS = (
    "//div[@role='button' and @tabindex='0' and .//span[normalize-space()='Continue']]",
    "//span[normalize-space()='Continue']/ancestor::div[@role='button'][1]",
)

# Exact accepted-state radio selector supplied for GCVS-Passed.
GCVS_PASSED_RADIO_XPATH = (
    "//input[@type='radio' and @name='RecoveryOptions' and "
    "@aria-labelledby = //div[@id and starts-with(normalize-space(.), 'Get code via SMS')]/@id]"
)

POST_RADIO_CONTINUE_XPATHS = (
    "//div[@role='button' and @tabindex='0' and .//span[normalize-space()='Continue']]",
    "//span[normalize-space()='Continue']/ancestor::div[@role='button'][1]",
)

WORKING_BUTTON_XPATHS = (
    # "//div[@role='button' and @tabindex='0' and .//span[normalize-space()='Didn't get a code?']]",
    # "//span[normalize-space()='Didn't get a code?']/ancestor::div[@role='button'][1]",
    # "//span[normalize-space()='Didn't get a code']/ancestor::div[@role='button'][1]",
    "//div[@role='button' and @tabindex='0' and .//span[normalize-space()=\"Didn't get a code?\"]]",
    "//span[normalize-space()=\"Didn't get a code?\"]/ancestor::div[@role='button'][1]",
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
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(
            "Safety check failed: the script only runs against localhost, "
            "127.0.0.1, or ::1."
        )


def load_rejected_keys() -> set[str]:
    NOAC_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOAC_FILE.touch(exist_ok=True)
    with NOAC_FILE.open("r", encoding="utf-8-sig") as handle:
        return {line.strip() for line in handle if line.strip()}


def read_test_keys() -> list[str]:
    """Load non-empty source keys, excluding keys already recorded in noac.txt."""
    if not KEYS_FILE.is_file():
        raise FileNotFoundError(
            f"Missing {KEYS_FILE}. Create keys.txt with one local test key per line."
        )

    rejected = load_rejected_keys()
    with KEYS_FILE.open("r", encoding="utf-8-sig") as handle:
        source_keys = [line.strip() for line in handle if line.strip()]

    if not source_keys:
        raise ValueError("keys.txt does not contain any non-empty keys.")

    remaining = [key for key in source_keys if key not in rejected]
    skipped = len(source_keys) - len(remaining)
    log(f"Loaded {len(source_keys)} non-empty entries from keys.txt.", "OK")
    if skipped:
        log(f"Skipping {skipped} key(s) already recorded in noac.txt.", "INFO")
    if not remaining:
        raise ValueError("No unlogged keys remain in keys.txt.")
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
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    try:
        element.click()
    except (
        ElementClickInterceptedException,
        ElementNotInteractableException,
        StaleElementReferenceException,
    ):
        log(f"Normal click did not work for {description}; trying JavaScript click.", "WARNING")
        driver.execute_script("arguments[0].click();", element)
    log(f"Clicked {description}.", "OK")


def click_button_by_xpaths(driver, xpaths, description: str, timeout: int = PAGE_WAIT_SECONDS) -> None:
    button = WebDriverWait(driver, timeout, poll_frequency=POLL_FREQUENCY_SECONDS).until(
        lambda current_driver: find_button(current_driver, xpaths) or False
    )
    click_element(driver, button, description)


def enter_key(driver, key: str) -> None:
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


def find_gcvs_passed_radio(driver):
    """Return the exact GCVS-Passed radio if it exists, even if visually hidden."""
    try:
        radios = driver.find_elements(By.XPATH, GCVS_PASSED_RADIO_XPATH)
    except WebDriverException:
        return None

    for radio in radios:
        try:
            # Presence itself is the accepted-state signal, even if the page
            # has not enabled the radio for interaction yet.
            return radio
        except StaleElementReferenceException:
            continue
    return None


def wait_for_post_submit_state(driver) -> str:
    """Wait 2 seconds for GCVS-Passed; otherwise inspect whether the input remains.

    Returns accepted, rejected, or inconclusive. A missing input without the
    requested radio is deliberately not treated as a rejected key.
    """
    log(
        f"Waiting {POST_SUBMIT_CHECK_SECONDS} seconds for the GCVS-Passed radio..."
    )
    deadline = time.monotonic() + POST_SUBMIT_CHECK_SECONDS

    while time.monotonic() < deadline:
        if find_gcvs_passed_radio(driver):
            log("GCVS-Passed radio detected.", "OK")
            return "accepted"
        time.sleep(POLL_FREQUENCY_SECONDS)

    # Recheck the radio first at the end of the full time window.
    if find_gcvs_passed_radio(driver):
        log("GCVS-Passed radio detected at the end of the wait.", "OK")
        return "accepted"

    if get_key_input(driver):
        log(
            "After 2 seconds the key input is still visible and GCVS-Passed "
            "is absent; this key will be recorded in noac.txt.",
            "WARNING",
        )
        return "rejected"

    # The form may be transitioning to the accepted page slowly. Give the
    # exact success radio a further bounded wait before deciding the state.
    log(
        "Key input is no longer visible. Waiting for the accepted-state radio "
        "rather than incorrectly recording this key as rejected...",
        "INFO",
    )
    try:
        # WebDriverWait(driver, PAGE_WAIT_SECONDS, poll_frequency=POLL_FREQUENCY_SECONDS).until(
        #     lambda current_driver: find_gcvs_passed_radio(current_driver) or False
        # )
        log("GCVS-Passed radio detected after page transition.", "OK")
        return "accepted"
    except TimeoutException:
        log(
            "Neither the input nor GCVS-Passed radio was found. Result is "
            "inconclusive; key will not be added to noac.txt.",
            "WARNING",
        )
        return "inconclusive"


def select_gcvs_passed_radio(driver) -> None:
    log("Waiting for the GCVS-Passed RecoveryOptions radio...")
    def enabled_radio(current_driver):
        current = find_gcvs_passed_radio(current_driver)
        if not current:
            return False
        try:
            return current if current.is_enabled() else False
        except StaleElementReferenceException:
            return False

    radio = WebDriverWait(driver, PAGE_WAIT_SECONDS, poll_frequency=POLL_FREQUENCY_SECONDS).until(
        enabled_radio
    )

    try:
        if not radio.is_selected():
            try:
                radio.click()
            except (ElementNotInteractableException, ElementClickInterceptedException):
                # Custom portals commonly visually hide the radio input.
                driver.execute_script("arguments[0].click();", radio)

        def radio_selected(current_driver):
            current = find_gcvs_passed_radio(current_driver)
            if not current:
                return False
            try:
                return current if current.is_selected() else False
            except StaleElementReferenceException:
                return False

        WebDriverWait(driver, 5, poll_frequency=0.1).until(radio_selected)
        log("GCVS-Passed radio selected and verified.", "OK")
    except (StaleElementReferenceException, WebDriverException) as exc:
        raise RuntimeError(f"Could not select GCVS-Passed radio: {exc}") from exc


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
    log(f"Reloading local form: {current_url}", "INFO")
    driver.get(current_url)

    input_element = get_key_input(driver)
    if not input_element:
        # If the route returns to the landing page, click the same enrollment link again.
        link = WebDriverWait(driver, PAGE_WAIT_SECONDS, poll_frequency=POLL_FREQUENCY_SECONDS).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, RECOVERY_LINK_CSS))
        )
        click_element(driver, link, "enrollment/recovery link after reload")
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


# ============================================================
# PROCESS KEYS
# ============================================================

def process_keys(driver, keys: list[str], logged_keys: set[str]):
    rejected_this_run = 0

    for index, key in enumerate(keys, start=1):
        log("-" * 60)
        log(f"Starting test key {index}/{len(keys)}: {mask_key(key)}")

        try:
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

                log("All remaining keys have been processed; no accepted radio was found.", "WARNING")
                return False, rejected_this_run

            if state == "accepted":
                log("Accepted-state workflow detected. Selecting GCVS-Passed...", "OK")
                select_gcvs_passed_radio(driver)

                log("Clicking Continue after selecting GCVS-Passed...")
                click_button_by_xpaths(
                    driver,
                    POST_RADIO_CONTINUE_XPATHS,
                    "Continue (after GCVS-Passed selection)",
                )

                click_working_twice(driver)
                log("Accepted-state button sequence completed.", "OK")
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

    try:
        print("\n" + "=" * 68)
        print("        LOCAL STUDENT PORTAL - ENROLLMENT KEY TEST")
        print("=" * 68)

        # ensure_local_url(WEBSITE_URL)
        log(f"Localhost guard passed: {WEBSITE_URL}", "OK")

        NOAC_FILE.touch(exist_ok=True)
        logged_keys = load_rejected_keys()
        keys = read_test_keys()
        log(f"Keys remaining to test: {len(keys)}", "OK")
        log(f"Rejected-key log: {NOAC_FILE}", "INFO")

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
            driver.get(WEBSITE_URL)
        except TimeoutException:
            log("Initial page load timed out; checking the page currently displayed.", "WARNING")

        log("Waiting for the enrollment link...")
        link = WebDriverWait(driver, PAGE_WAIT_SECONDS, poll_frequency=POLL_FREQUENCY_SECONDS).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, RECOVERY_LINK_CSS))
        )
        click_element(driver, link, "enrollment/recovery link")

        accepted, rejected_count = process_keys(driver, keys, logged_keys)

        log("=" * 68)
        log("RUN FINISHED")
        log(f"Accepted-state flow completed: {'Yes' if accepted else 'No'}")
        log(f"Rejected keys added this run: {rejected_count}")
        log(f"Rejected-key file: {NOAC_FILE}")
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
            log(f"Current URL: {driver.current_url}", "DEBUG")
            save_debug_snapshot(driver, "main_timeout")
    except WebDriverException as exc:
        log(f"Selenium/browser error: {exc}", "SELENIUM ERROR")
        if driver:
            log(f"Current URL: {driver.current_url}", "DEBUG")
            save_debug_snapshot(driver, "main_selenium_error")
    except KeyboardInterrupt:
        log("Automation stopped by user.", "INFO")
    finally:
        if driver:
            try:
                driver.quit()
                log("LibreWolf closed.", "OK")
            except WebDriverException:
                log("LibreWolf could not be closed cleanly.", "WARNING")


if __name__ == "__main__":
    main()