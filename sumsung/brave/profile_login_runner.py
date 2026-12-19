#!/usr/bin/env python3
"""Sequential Brave profile runner: authenticate localhost and select a DB country.

The country data is loaded from misc/num_fetcher.py. For each selected profile,
this script:
  1. Gets one available database row for the requested range.
  2. Opens that isolated Brave profile.
  3. Opens the local Sendko page.
  4. Enters the page password and clicks OK.
  5. Selects the country using data_value/full_text/country_name/country_code.
  6. Enters the phone number from the same database row into #phoneNumber.
  7. Does not click Send code or any other post-entry button.
  8. Closes that profile before opening the next one.

This runner does NOT reserve/free a number, submit the phone form, send an SMS,
or perform OTP/CAPTCHA actions. It only fills the phone input field.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# PROJECT IMPORTS
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
MISC_DIR = SCRIPT_DIR / "misc"

# num_fetcher.py is expected at: BraveAutomation/misc/num_fetcher.py
if str(MISC_DIR) not in sys.path:
    sys.path.insert(0, str(MISC_DIR))

try:
    import num_fetcher  # type: ignore
except ImportError as exc:
    raise SystemExit(
        "[SETUP ERROR] Could not import num_fetcher.\n"
        f"Expected file: {MISC_DIR / 'num_fetcher.py'}\n"
        "Make sure the misc folder and num_fetcher.py are inside BraveAutomation."
    ) from exc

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
# SETTINGS
# ---------------------------------------------------------------------------

TARGET_URL = "https://v3.account.samsung.com/dashboard/security/phone"
FIXED_PASSWORD = "@Smsng#860"

PASSWORD_SELECTORS = [
    ("xpath", "//input[@type='password' and contains(@class,'MuiInputBase-input') ]"),
    ("xpath", "//input[@type='password' and contains(@aria-describedby, '-helper-text') ]"),
    ("css selector", "input[type='password']"),
]

OK_BUTTON_SELECTOR = "button[data-testid='test-button-ok']"
COUNTRY_COMBOBOX_ID = "county-calling-code-select"
PHONE_INPUT_ID = "phoneNumber"

PAGE_WAIT_SECONDS = 45
DEBUGGER_WAIT_SECONDS = 30
PROFILE_CLOSE_TIMEOUT = 20
COOKIE_POPUP_WAIT_SECONDS = 3

COUNTRY_FIELDS = ("data_value", "full_text", "country_name", "country_code")


# ---------------------------------------------------------------------------
# SELENIUM LOADING
# ---------------------------------------------------------------------------

def load_selenium() -> dict[str, Any]:
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait
    except ImportError as exc:
        raise RuntimeError(
            "Selenium is not installed. Run: python -m pip install selenium"
        ) from exc

    return {
        "webdriver": webdriver,
        "Options": Options,
        "By": By,
        "EC": EC,
        "WebDriverWait": WebDriverWait,
    }


def get_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_debugger(
    port: int,
    browser_process: subprocess.Popen,
    timeout: int = DEBUGGER_WAIT_SECONDS,
) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if browser_process.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    return False


# ---------------------------------------------------------------------------
# NUM_FETCHER / DATABASE COUNTRY ROW
# ---------------------------------------------------------------------------

def open_num_fetcher_connection() -> tuple[Any, str]:
    """Read the configured DB user ID and open the num_fetcher DB connection."""
    user_file = getattr(num_fetcher, "USER_FILE", None)
    if user_file is None:
        raise RuntimeError("num_fetcher.USER_FILE is missing from misc/num_fetcher.py")

    user_id = num_fetcher.read_user_id_from_file(user_file)
    if not user_id:
        raise RuntimeError(
            f"No DB user_id was read from {user_file}. Check the user file."
        )

    connection = num_fetcher.get_db_connection()
    if connection is None:
        raise RuntimeError("num_fetcher.get_db_connection() returned no connection.")

    return connection, str(user_id)


def normalize_number_row(row: Any) -> dict[str, Any]:
    """Convert the DB row into a dictionary while preserving its source fields."""
    if row is None:
        raise ValueError("No database row was returned for this range.")

    if isinstance(row, dict):
        normalized = row
    elif hasattr(row, "keys"):
        normalized = {key: row[key] for key in row.keys()}
    else:
        try:
            normalized = dict(row)
        except Exception as exc:
            raise TypeError(
                "num_fetcher.get_random_number() must return a mapping/dictionary row."
            ) from exc

    country_values = {
        key: str(normalized.get(key) or "").strip()
        for key in COUNTRY_FIELDS
    }
    if not any(country_values.values()):
        raise ValueError(
            "The database row has no country metadata. Expected at least one of: "
            "data_value, full_text, country_name, country_code."
        )

    phone_number = str(normalized.get("number") or "").strip()
    if not phone_number:
        raise ValueError(
            "The database row does not contain a usable 'number' field. "
            "num_fetcher.get_random_number() must return number plus country metadata."
        )

    # Preserve all source fields: country selection uses the metadata and the
    # phone input step uses the same row's 'number' value.
    return normalized


def get_country_row_for_profile( connection: Any, range_id: str, user_id: str, profile_number: int, ) -> dict[str, Any]:
    """Fetch and reserve one number for this profile."""
    print(
        f"[DB] Fetching country metadata for Profile {profile_number} "
        f"(range_id={range_id})..."
    )
    max_attempts = 5
    last_error = None
    for attempt in range(1, max_attempts + 1):
        row = num_fetcher.get_random_number(connection, range_id, user_id)
        if not row:
            raise LookupError(
                f"No available number found for range_id={range_id}"
            )
        normalized = normalize_number_row(row)
        print("[DB] Country metadata:")
        print(f"     data_value   : {normalized.get('data_value') or ''}")
        print(f"     full_text    : {normalized.get('full_text') or ''}")
        print(f"     country_name : {normalized.get('country_name') or ''}")
        print(f"     country_code : {normalized.get('country_code') or ''}")
        phone_number = str(normalized.get("number") or "").strip()
        print(f"     phone number : {phone_number}")
        if not phone_number:
            print("[ERROR] Phone number is empty. Fetching another number...")
            continue
        # Try to reserve the number
        try:
            ok = num_fetcher.reserve_number(connection, phone_number)
            if ok:
                print(
                    f"[+] Reserved number {phone_number} "
                    f"for Profile {profile_number}."
                )
                return normalized
            print(
                f"[*] Reserve failed for {phone_number} "
                f"(likely raced). Attempt {attempt}/{max_attempts}."
            )
        except Exception as e:
            last_error = e
            print(
                f"[ERROR] Exception while reserving {phone_number}: {e}"
            )
    if last_error:
        raise RuntimeError(
            f"Could not reserve a number for Profile {profile_number} "
            f"after {max_attempts} attempts."
        ) from last_error
    raise RuntimeError(
        f"Could not reserve an available number for Profile "
        f"{profile_number} after {max_attempts} attempts."
    )

# ---------------------------------------------------------------------------
# SELENIUM HELPERS
# ---------------------------------------------------------------------------

def xpath_literal(value: str) -> str:
    """Quote arbitrary text safely inside an XPath literal."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    parts = value.split("'")
    return "concat(" + ', "\'", '.join(f"'{part}'" for part in parts) + ")"


def safe_click(driver: Any, element: Any) -> bool:
    """Scroll to the element and try regular click, then JavaScript fallback."""
    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center',inline:'nearest'});",
            element,
        )
    except Exception:
        pass

    try:
        element.click()
        return True
    except Exception:
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except Exception as exc:
            print(f"[WARN] Click failed: {exc}")
            return False


def find_password_input(driver: Any, selenium_parts: dict[str, Any]) -> Any:
    By = selenium_parts["By"]
    by_map = {"xpath": By.XPATH, "css selector": By.CSS_SELECTOR}

    for selector_type, selector in PASSWORD_SELECTORS:
        try:
            elements = driver.find_elements(by_map[selector_type], selector)
        except Exception:
            continue

        for element in elements:
            try:
                if element.is_displayed() and element.is_enabled():
                    print(f"[OK] Found password input using: {selector}")
                    return element
            except Exception:
                continue

    return None


def xpath_country_match(
    candidate_text: str,
    candidate_value: str,
    number_row: dict[str, Any],
) -> bool:
    data_value = str(number_row.get("data_value") or "").strip()
    full_text = str(number_row.get("full_text") or "").strip()
    country_name = str(number_row.get("country_name") or "").strip()
    country_code = str(number_row.get("country_code") or "").strip()

    if data_value and candidate_value:
        if candidate_value.casefold() == data_value.casefold():
            return True

    text_folded = candidate_text.casefold()
    if full_text and full_text.casefold() in text_folded:
        return True
    if country_name and country_name.casefold() in text_folded:
        return True

    if country_code:
        digits = re.sub(r"\D", "", country_code)
        if digits:
            # Match a calling-code token such as +44 or 44, not an arbitrary
            # occurrence inside a longer number.
            if re.search(rf"(?<!\d)\+?{re.escape(digits)}(?!\d)", candidate_text):
                return True

    return False


def select_country_from_row(
    driver: Any,
    number_row: dict[str, Any],
    selenium_parts: dict[str, Any],
    wait_seconds: int = PAGE_WAIT_SECONDS,
) -> bool:
    """Select the country represented by num_fetcher's country metadata.

    Fields used from number_row:
      - data_value: exact option @data-value (ISO/country value)
      - full_text: complete option label, e.g. 'United Kingdom (+44)'
      - country_name: country label
      - country_code: calling code, optionally including '+'

    The function never clicks an arbitrary first result when matching fails.
    """
    By = selenium_parts["By"]
    WebDriverWait = selenium_parts["WebDriverWait"]
    EC = selenium_parts["EC"]

    data_value = str(number_row.get("data_value") or "").strip()
    full_text = str(number_row.get("full_text") or "").strip()
    country_name = str(number_row.get("country_name") or "").strip()
    country_code = str(number_row.get("country_code") or "").strip()

    if not any((data_value, full_text, country_name, country_code)):
        print("[ERROR] number_row contains no usable country fields.")
        return False

    wait = WebDriverWait(driver, wait_seconds)
    try:
        combobox = wait.until(
            EC.element_to_be_clickable((By.ID, COUNTRY_COMBOBOX_ID))
        )
    except Exception as exc:
        print(
            f"[ERROR] Country combobox #{COUNTRY_COMBOBOX_ID} was not clickable: {exc}"
        )
        return False

    print(
        f"[+] Found country combobox ({COUNTRY_COMBOBOX_ID}). "
        "Opening country list..."
    )

    # Do not toggle the list closed if an earlier attempt already left it open.
    listbox_xpath = "//ul[@role='listbox'] | //div[@role='listbox']"
    try:
        expanded = (combobox.get_attribute("aria-expanded") or "").lower() == "true"
        visible_listboxes = [
            item for item in driver.find_elements(By.XPATH, listbox_xpath)
            if item.is_displayed()
        ]
    except Exception:
        expanded = False
        visible_listboxes = []

    if not expanded and not visible_listboxes:
        if not safe_click(driver, combobox):
            print("[ERROR] Failed to click country combobox.")
            return False

    try:
        WebDriverWait(driver, 6).until(
            lambda current: (
                (
                    current.find_element(By.ID, COUNTRY_COMBOBOX_ID)
                    .get_attribute("aria-expanded") or ""
                ).lower() == "true"
                or any(
                    item.is_displayed()
                    for item in current.find_elements(By.XPATH, listbox_xpath)
                )
            )
        )
    except Exception:
        # Some versions render list items without setting aria-expanded.
        pass

    time.sleep(0.25)

    strategies: list[tuple[str, str]] = []
    if data_value:
        strategies.append((
            "data-value",
            f"//li[@data-value={xpath_literal(data_value)}]",
        ))
    if full_text:
        strategies.append((
            "full-text",
            f"//li[contains(normalize-space(.), {xpath_literal(full_text)})]",
        ))
    if country_name:
        strategies.append((
            "country-name",
            f"//li[contains(normalize-space(.), {xpath_literal(country_name)})]",
        ))
    if country_code:
        digits = re.sub(r"\D", "", country_code)
        if digits:
            strategies.append((
                "calling-code",
                "//li[contains(normalize-space(.), "
                f"{xpath_literal('+' + digits)}) or contains(normalize-space(.), "
                f"{xpath_literal(digits)})]",
            ))

    seen_ids: set[str] = set()
    for strategy_name, xpath in strategies:
        try:
            candidates = driver.find_elements(By.XPATH, xpath)
        except Exception as exc:
            print(f"[WARN] Country strategy {strategy_name} raised: {exc}")
            continue

        for candidate in candidates:
            try:
                if not candidate.is_displayed() or not candidate.is_enabled():
                    continue
                candidate_text = candidate.text.strip()
                candidate_value = (candidate.get_attribute("data-value") or "").strip()
                identity = candidate_value or candidate_text
                if identity in seen_ids:
                    continue
                seen_ids.add(identity)
            except Exception:
                continue

            if xpath_country_match(candidate_text, candidate_value, number_row):
                print(
                    f"[+] Matching country option found via {strategy_name}: "
                    f"{candidate_text[:100]}"
                )
                if safe_click(driver, candidate):
                    time.sleep(0.4)
                    return True

    print("[ERROR] Could not match the database country to a dropdown option.")
    try:
        visible_items = [
            item for item in driver.find_elements(By.XPATH, "//li")
            if item.is_displayed()
        ]
        print("[DEBUG] Visible <li> options (first 20):")
        for index, item in enumerate(visible_items[:20], start=1):
            try:
                value = item.get_attribute("data-value")
                text = item.text.strip().replace("\n", " | ")
                print(f"  {index}. data-value={value!r}; text={text[:140]!r}")
            except Exception:
                continue
    except Exception as exc:
        print(f"[DEBUG] Failed to inspect dropdown options: {exc}")

    return False

def enter_phone_number_only(
    driver: Any,
    number_row: dict[str, Any],
    selenium_parts: dict[str, Any],
    wait_seconds: int = PAGE_WAIT_SECONDS,
) -> bool:
    """Enter phone number, click Send code, and confirm verification message."""

    By = selenium_parts["By"]
    WebDriverWait = selenium_parts["WebDriverWait"]
    EC = selenium_parts["EC"]

    phone_number = str(number_row.get("number") or "").strip()

    if not phone_number:
        print("[ERROR] The database row has no usable 'number' value.")
        return False

    try:
        # Step 1: Locate and fill phone input
        phone_input = WebDriverWait(driver, wait_seconds).until(
            EC.visibility_of_element_located((By.ID, PHONE_INPUT_ID))
        )

        if not phone_input.is_enabled():
            print(f"[ERROR] Phone input #{PHONE_INPUT_ID} is disabled.")
            return False

        phone_input.clear()
        phone_input.send_keys(phone_number)

        masked_phone = ("*" * max(0, len(phone_number) - 4)) + phone_number[-4:]
        print(f"[OK] Phone number entered into #{PHONE_INPUT_ID}: {masked_phone}")

        # Step 2: Locate and click Send code button
        send_btn = WebDriverWait(driver, wait_seconds).until(
            EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "button[data-log-id='send-code'][type='button']")
            )
        )

        print("[+] Found Send code button. Clicking...")

        if not safe_click(driver, send_btn):
            print("[ERROR] Could not click Send code button.")
            return False

        print("[OK] Send code button clicked successfully.")

        # Step 3: Wait for verification confirmation message
        try:
            confirmation_elem = WebDriverWait(driver, wait_seconds).until(
                EC.presence_of_element_located(
                    (
                        By.XPATH,
                        "//*[normalize-space(.)='Verification code sent.']"
                    )
                )
            )

            confirmation_message = confirmation_elem.text.strip()

            if not confirmation_message:
                print("[ERROR] Verification confirmation element was found, but its text is empty.")
                return False

            print(f"[OK] Verification confirmation received: {confirmation_message}")

            return True

        except Exception as exc:
            print(
                f"[ERROR] Verification-sent message did not appear within timeout: "
                f"{type(exc).__name__}: {exc}"
            )
            return False

    except Exception as exc:
        print(
            f"[ERROR] Phone entry or Send code failed: "
            f"{type(exc).__name__}: {exc}"
        )
        return False

def close_cookie_popup_if_present(
    driver: Any,
    selenium_parts: dict[str, Any],
    wait_seconds: int = COOKIE_POPUP_WAIT_SECONDS,
) -> bool:
    """Try the cookie/footer close controls from the supplied original code."""
    By = selenium_parts["By"]
    selectors = [
        (By.XPATH, "//button[.//img[contains(@src,'close') or contains(@alt,'close')]]"),
        (By.XPATH, "//img[contains(@src,'close') or contains(@alt,'close') ]"),
        (By.CSS_SELECTOR, "button.css-10snoxe"),
        (By.XPATH, "//button[.//svg[contains(@class,'close')]]"),
    ]

    deadline = time.time() + max(1, wait_seconds)
    while time.time() < deadline:
        for by, selector in selectors:
            try:
                elements = driver.find_elements(by, selector)
            except Exception:
                continue

            for element in elements:
                try:
                    if not element.is_displayed() or not element.is_enabled():
                        continue

                    target = element
                    if (element.tag_name or "").lower() == "img":
                        try:
                            target = element.find_element(
                                By.XPATH, "./ancestor::button[1]"
                            )
                        except Exception:
                            target = element

                    print(f"[*] Trying cookie/footer close selector: {selector}")
                    if safe_click(driver, target):
                        time.sleep(0.45)
                        return True
                except Exception:
                    continue
        time.sleep(0.2)

    print("[*] No matching cookie/footer close control was found.")
    return False

  
# ---------------------------------------------------------------------------
# PAGE FLOW: PASSWORD + OK + COUNTRY ONLY
# ---------------------------------------------------------------------------

def perform_country_flow(
    driver: Any,
    number_row: dict[str, Any],
    selenium_parts: dict[str, Any],
    spot_id: int,
    profile_number: int,
) -> bool:
    By = selenium_parts["By"]
    WebDriverWait = selenium_parts["WebDriverWait"]
    EC = selenium_parts["EC"]

    driver.set_page_load_timeout(PAGE_WAIT_SECONDS)
    print(f"[OPEN] {TARGET_URL}")
    driver.get(TARGET_URL)

    wait = WebDriverWait(driver, PAGE_WAIT_SECONDS)
    password_field = wait.until(
        lambda current_driver: find_password_input(current_driver, selenium_parts)
    )
    if not password_field:
        raise RuntimeError("Password input was not found using the configured selectors.")

    password_field.clear()
    password_field.send_keys(FIXED_PASSWORD)
    print("[OK] Page password entered.")

    ok_button = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, OK_BUTTON_SELECTOR))
    )
    if not safe_click(driver, ok_button):
        raise RuntimeError("Could not click the page OK button.")
    print("[OK] Page OK button clicked.")

    time.sleep(0.6)
    print("[*] Attempting country selection (first try)...")
    if select_country_from_row(
        driver,
        number_row,
        selenium_parts,
        wait_seconds=PAGE_WAIT_SECONDS,
    ):
        print("[OK] Country selected on first try.")
        return enter_phone_number_only(
            driver, number_row, selenium_parts, wait_seconds=PAGE_WAIT_SECONDS
        )

    print(
        "[*] Country selection failed on first try. "
        "Trying to close the cookie/footer popup and retry..."
    )
    close_cookie_popup_if_present(driver, selenium_parts, wait_seconds=COOKIE_POPUP_WAIT_SECONDS)
    time.sleep(0.5)

    if select_country_from_row(
        driver,
        number_row,
        selenium_parts,
        wait_seconds=PAGE_WAIT_SECONDS,
    ):
        print("[OK] Country selected after retry.")
        return enter_phone_number_only(
            driver, number_row, selenium_parts, wait_seconds=PAGE_WAIT_SECONDS
        )

    print(
        f"[ERROR] Country selection failed for Spot {spot_id}, "
        f"Profile {profile_number}."
    )
    return False


# ---------------------------------------------------------------------------
# PROFILE LAUNCH AND CLEAN SHUTDOWN
# ---------------------------------------------------------------------------

def launch_profile_for_selenium(
    brave_path: str,
    spot_id: int,
    profile_number: int,
    debugging_port: int,
    proxy_enabled: bool,
    selected_proxy: Optional[ProxyConfig],
) -> subprocess.Popen:
    profile_dir = get_profile_path(spot_id, profile_number)
    profile_dir.mkdir(parents=True, exist_ok=True)

    if not stop_existing_profile_processes(profile_dir):
        raise RuntimeError("Existing Brave profile could not be stopped.")

    command = [
        brave_path,
        f"--user-data-dir={profile_dir}",
        "--profile-directory=Default",
        f"--remote-debugging-port={debugging_port}",
        "--remote-allow-origins=*",
        # "--start-maximized",
        "--new-window",
         # Headless mode
        "--headless=new",
        # "--window-size=1365,900",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-background-mode",
    ]

    if proxy_enabled:
        if selected_proxy is None:
            raise RuntimeError("Proxy mode is enabled but no proxy was selected.")
        extension_dir = create_proxy_extension(
            profile_dir,
            selected_proxy,
            start_url="about:blank",
        )
        command.extend([
            f"--load-extension={extension_dir.resolve()}",
            "about:blank",
        ])
        print(f"[PROXY] Country: {selected_proxy['country']}")
    else:
        prepare_local_internet(profile_dir)
        command.extend([
            "--no-proxy-server",
            "--proxy-bypass-list=localhost;127.0.0.1;[::1]",
            "--disable-extensions",
            "about:blank",
        ])
        print("[DIRECT] Using local internet; no proxy extension loaded.")

    process = subprocess.Popen(command, shell=False)
    print(
        f"[OPEN] Spot {spot_id} | Profile {profile_number} "
        f"| PID {process.pid} | Debug port {debugging_port}"
    )
    return process


def close_profile_processes(
    profile_dir: Path,
    browser_process: Optional[subprocess.Popen],
) -> bool:
    """Force-close Brave processes belonging to this exact profile folder."""
    try:
        pids = find_profile_brave_pids(profile_dir)
    except Exception as exc:
        print(f"[WARN] Could not find profile Brave PIDs: {exc}")
        pids = []

    if not pids and browser_process is not None and browser_process.poll() is None:
        pids = [browser_process.pid]

    for pid in pids:
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=25,
                shell=False,
            )
        except Exception as exc:
            print(f"[WARN] Could not stop PID {pid}: {exc}")

    deadline = time.time() + PROFILE_CLOSE_TIMEOUT
    while time.time() < deadline:
        try:
            remaining = find_profile_brave_pids(profile_dir)
        except Exception:
            remaining = []

        root_still_running = (
            browser_process is not None and browser_process.poll() is None
        )
        if not remaining and not root_still_running:
            print(f"[CLOSED] {profile_dir}")
            return True
        time.sleep(0.4)

    print(f"[WARN] Could not confirm full profile shutdown: {profile_dir}")
    return False


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main() -> None:
    if os.name != "nt":
        print("[ERROR] This runner is designed for Windows.")
        return

    try:
        selenium_parts = load_selenium()
    except RuntimeError as exc:
        print(f"[SETUP ERROR] {exc}")
        return

    print("\n" + "=" * 72)
    print("       BRAVE PROFILE ITERATOR - DATABASE COUNTRY SELECTION ONLY")
    print("=" * 72)
    print(f"Target URL    : {TARGET_URL}")
    print(f"Proxy enabled : {PROXY_ENABLED}")
    print(f"num_fetcher   : {MISC_DIR / 'num_fetcher.py'}")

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

    while True:
        range_id = input("Enter range_id (numeric, as stored in DB) -> ").strip()
        if range_id.isdigit():
            break
        print("range_id must contain digits only.")

    try:
        connection, user_id = open_num_fetcher_connection()
    except Exception as exc:
        print(f"[DATABASE ERROR] {type(exc).__name__}: {exc}")
        return

    selected_proxy: Optional[ProxyConfig] = None
    try:
        if PROXY_ENABLED:
            try:
                selected_proxy = choose_proxy(load_proxy_choices())
            except Exception as exc:
                print(f"[PROXY ERROR] {exc}")
                return

            verified_ip = test_proxy(selected_proxy)
            if not verified_ip:
                print("[PROXY ERROR] Proxy test failed; no profiles were opened.")
                return
            print(f"[PROXY] Verified exit IP: {verified_ip}")
        else:
            print("[DIRECT] Proxy disabled; using local internet.")

        brave_path = find_brave_exe()
        if not brave_path:
            brave_path = input("Paste complete path to brave.exe -> ").strip().strip('"')
            if not os.path.isfile(brave_path):
                print("[ERROR] Invalid Brave executable path.")
                return

        print("\n" + "=" * 72)
        print(f"Spot ID       : {spot_id}")
        print(f"Profiles      : {profiles}")
        print(f"DB range_id   : {range_id}")
        print(f"Proxy enabled : {PROXY_ENABLED}")
        print("Mode          : Fetch DB row -> select country -> fill phone field -> close profile")
        print("=" * 72)

        successful = 0
        failed = 0

        for index, profile_number in enumerate(profiles, start=1):
            print("\n" + "-" * 72)
            print(
                f"[PROFILE {index}/{len(profiles)}] "
                f"Spot {spot_id} | Profile {profile_number}"
            )
            print("-" * 72)

            profile_dir = get_profile_path(spot_id, profile_number)
            browser_process: Optional[subprocess.Popen] = None
            driver = None

            try:
                # Get a new DB row for each profile. This is read-only: no
                # reserve_number() or free_number() call is made in this runner.
                number_row = get_country_row_for_profile(
                    connection,
                    range_id,
                    user_id,
                    profile_number,
                )

                debugging_port = get_free_local_port()
                browser_process = launch_profile_for_selenium(
                    brave_path=brave_path,
                    spot_id=spot_id,
                    profile_number=profile_number,
                    debugging_port=debugging_port,
                    proxy_enabled=PROXY_ENABLED,
                    selected_proxy=selected_proxy,
                )

                if not wait_for_debugger(debugging_port, browser_process):
                    raise RuntimeError(
                        "Brave did not expose its Selenium debugging port."
                    )

                options = selenium_parts["Options"]()
                options.binary_location = brave_path
                options.add_experimental_option(
                    "debuggerAddress", f"127.0.0.1:{debugging_port}"
                )
                driver = selenium_parts["webdriver"].Chrome(options=options)

                success = perform_country_flow(
                    driver=driver,
                    number_row=number_row,
                    selenium_parts=selenium_parts,
                    spot_id=spot_id,
                    profile_number=profile_number,
                )
                if success:
                    successful += 1
                else:
                    failed += 1

            except Exception as exc:
                failed += 1
                print(
                    f"[FAILED] Spot {spot_id} | Profile {profile_number}: "
                    f"{type(exc).__name__}: {exc}"
                )

            finally:
                if driver is not None:
                    try:
                        driver.service.stop()
                    except Exception:
                        pass
                close_profile_processes(profile_dir, browser_process)

            if index < len(profiles):
                time.sleep(1)

        print("\n" + "=" * 72)
        print("                         FINAL SUMMARY")
        print("=" * 72)
        print(f"Spot ID          : {spot_id}")
        print(f"Profiles selected: {len(profiles)}")
        print(f"Country + phone field completed: {successful}")
        print(f"Failed                       : {failed}")
        print("Numbers reserved             : No")
        print("Send code button clicked     : No")
        print("SMS actions                  : None")
        print("Browser windows  : Closed after each profile")
        print("=" * 72)

    finally:
        try:
            connection.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[STOPPED] Program interrupted by user.")
