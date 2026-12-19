"""Proxy-only functionality for the Brave automation launcher.

Keep proxy credentials in proxy/proxy.txt. This module handles parsing,
verification, extension generation and removal of this launcher's old
proxy-extension artifacts. launcher.py calls these public functions; main.py stays minimal.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shutil
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote


PROXY_DIR = Path(__file__).resolve().parent
PROXY_FILE = PROXY_DIR / "proxy.txt"
IP_CHECK_URL = "https://api.ipify.org/"
EXTENSION_ROOT_NAME = "ProxyAuthExtensions"
LEGACY_EXTENSION_NAME = "ProxyAuthExtension"
EXTENSION_NAME = "Isolated Authenticated Proxy"


ProxyConfig = Dict[str, Any]


def parse_proxy_line(raw_line: str, line_number: int) -> ProxyConfig:
    """Parse hostname:port:username:password (password may contain colons)."""
    parts = raw_line.strip().split(":", 3)
    if len(parts) != 4:
        raise ValueError(
            f"Invalid proxy format on line {line_number}. "
            "Expected hostname:port:username:password."
        )

    host, port_text, username, password = (part.strip() for part in parts)

    if not host or not username or not password:
        raise ValueError(
            f"Hostname, username and password cannot be empty (line {line_number})."
        )
    if any(token in host for token in ("://", "/", "\\", "@")):
        raise ValueError(
            f"Invalid hostname on line {line_number}. Do not include a protocol or path."
        )
    if not port_text.isdigit():
        raise ValueError(f"Proxy port must be numeric (line {line_number}).")

    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError(f"Proxy port must be between 1 and 65535 (line {line_number}).")

    country_match = re.search(
        r"(?:^|[-_])country-([A-Za-z]{2})(?:[-_]|$)",
        username,
        flags=re.IGNORECASE,
    )
    country = country_match.group(1).upper() if country_match else "Unknown"

    return {
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "country": country,
        "line_number": line_number,
    }


def load_proxy_choices() -> List[ProxyConfig]:
    """Read and validate all non-empty, non-comment lines in proxy.txt."""
    if not PROXY_FILE.is_file():
        raise FileNotFoundError(f"Proxy file not found: {PROXY_FILE}")

    choices: List[ProxyConfig] = []
    for line_number, raw_line in enumerate(
        PROXY_FILE.read_text(encoding="utf-8-sig").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        choices.append(parse_proxy_line(line, line_number))

    if not choices:
        raise ValueError(
            "proxy/proxy.txt has no active proxy entries. Add a line using "
            "hostname:port:username:password."
        )
    return choices


def choose_proxy(choices: List[ProxyConfig]) -> ProxyConfig:
    """Return the only proxy automatically or ask which one to use."""
    if len(choices) == 1:
        selected = choices[0]
        print(
            f"[PROXY] Using line {selected['line_number']} "
            f"(country tag: {selected['country']})."
        )
        return selected

    print("\nAvailable proxies:")
    for index, item in enumerate(choices, start=1):
        print(
            f"  {index}. Line {item['line_number']} | Country: {item['country']} | "
            f"{item['host']}:{item['port']}"
        )

    while True:
        answer = input("Select proxy number -> ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1]
        print(f"Enter a number between 1 and {len(choices)}.")


def proxy_fingerprint(proxy: ProxyConfig) -> str:
    """Return a short ID derived from the complete proxy credentials."""
    raw = "\n".join(
        str(proxy[key]) for key in ("host", "port", "username", "password")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def test_proxy(proxy: ProxyConfig) -> Optional[str]:
    """Verify proxy connectivity and return the actual exit IP, or None."""
    encoded_user = quote(str(proxy["username"]), safe="")
    encoded_password = quote(str(proxy["password"]), safe="")
    proxy_url = (
        f"http://{encoded_user}:{encoded_password}@"
        f"{proxy['host']}:{proxy['port']}"
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    request = urllib.request.Request(
        IP_CHECK_URL,
        headers={"User-Agent": "Mozilla/5.0 BraveAutomationProxyCheck/1.0"},
    )

    print("\n" + "=" * 68)
    print("                       PROXY VERIFICATION")
    print("=" * 68)
    print(f"Proxy file       : {PROXY_FILE}")
    print(f"Selected line    : {proxy['line_number']}")
    print(f"Country tag      : {proxy['country']}")
    print(f"Proxy endpoint   : {proxy['host']}:{proxy['port']}")
    print(f"Configuration ID : {proxy_fingerprint(proxy)}")

    try:
        with opener.open(request, timeout=30) as response:
            exit_ip = response.read(256).decode("utf-8", errors="replace").strip()
        ipaddress.ip_address(exit_ip)
        print(f"Verified exit IP : {exit_ip}")
        print("[OK] Proxy connection and authentication succeeded.")
        print("=" * 68)
        return exit_ip
    except Exception as exc:
        # Do not print exception text; some URL handlers may include credentials.
        print("[ERROR] Proxy verification failed; browser launch cancelled.")
        print(f"Error type       : {type(exc).__name__}")
        print("Check the proxy credentials, endpoint, protocol and provider status.")
        print("=" * 68)
        return None


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)


def _is_our_proxy_extension(settings: Any) -> bool:
    """Identify only proxy extensions generated by this project or its predecessors."""
    if not isinstance(settings, dict):
        return False

    recorded_path = str(settings.get("path", "")).replace("/", "\\").lower()
    manifest = settings.get("manifest", {})
    manifest_name = ""
    if isinstance(manifest, dict):
        manifest_name = str(manifest.get("name", "")).strip().lower()

    known_names = {
        EXTENSION_NAME.lower(),
        "local isolated proxy authentication",
    }
    known_path_tokens = (
        EXTENSION_ROOT_NAME.lower(),
        LEGACY_EXTENSION_NAME.lower(),
    )
    return (
        manifest_name in known_names
        or any(token in recorded_path for token in known_path_tokens)
    )


def _find_installed_proxy_extension_ids(profile_dir: Path) -> Set[str]:
    """Find generated proxy-extension IDs that Brave stored in the profile."""
    found: Set[str] = set()
    extensions_root = profile_dir / "Default" / "Extensions"
    if not extensions_root.is_dir():
        return found

    for extension_dir in extensions_root.iterdir():
        if not extension_dir.is_dir():
            continue
        try:
            for manifest_file in extension_dir.glob("*/manifest.json"):
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                if isinstance(manifest, dict):
                    name = str(manifest.get("name", "")).strip().lower()
                    if name in {
                        EXTENSION_NAME.lower(),
                        "local isolated proxy authentication",
                    }:
                        found.add(extension_dir.name)
                        break
        except (OSError, json.JSONDecodeError, TypeError):
            continue
    return found


def _remove_our_extension_preferences(
    profile_dir: Path, known_ids: Optional[Set[str]] = None
) -> Set[str]:
    """Remove this project's old proxy extension entries from both preference files.

    Chromium/Brave keeps extension state in Preferences and Secure Preferences.
    The previous cleanup touched only Preferences, which could leave a stale
    proxy extension registered in Secure Preferences and cause an auth prompt
    even when PROXY_ENABLED is False.
    """
    removed_ids: Set[str] = set(known_ids or set())
    default_dir = profile_dir / "Default"

    for filename in ("Preferences", "Secure Preferences"):
        preferences_file = default_dir / filename
        if not preferences_file.is_file():
            continue

        try:
            data = json.loads(preferences_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue

            changed = False
            extensions = data.get("extensions", {})
            settings_map = extensions.get("settings", {}) if isinstance(extensions, dict) else {}
            if isinstance(settings_map, dict):
                for extension_id, settings in list(settings_map.items()):
                    if str(extension_id) in removed_ids or _is_our_proxy_extension(settings):
                        removed_ids.add(str(extension_id))
                        settings_map.pop(extension_id, None)
                        changed = True

            # Secure Preferences stores integrity/MAC entries for extension settings.
            # Remove only the entries corresponding to extension IDs identified above.
            protection = data.get("protection", {})
            macs = protection.get("macs", {}) if isinstance(protection, dict) else {}
            extension_macs = (
                macs.get("extensions", {}).get("settings", {})
                if isinstance(macs, dict)
                and isinstance(macs.get("extensions", {}), dict)
                else {}
            )
            if isinstance(extension_macs, dict):
                for extension_id in list(removed_ids):
                    if extension_id in extension_macs:
                        extension_macs.pop(extension_id, None)
                        changed = True

            if changed:
                _write_text_atomic(preferences_file, json.dumps(data, ensure_ascii=False))

        except (OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
            print(
                f"[WARNING] Could not fully clean {filename}: "
                f"{type(exc).__name__}."
            )

    return removed_ids


def cleanup_proxy_artifacts(
    profile_dir: Path, keep_extension: Optional[Path] = None
) -> None:
    """Remove only proxy extensions generated by this launcher and old versions."""
    installed_ids = _find_installed_proxy_extension_ids(profile_dir)
    removed_ids = _remove_our_extension_preferences(profile_dir, installed_ids)

    # Remove the extension directories used by both the old and current launchers.
    legacy = profile_dir / LEGACY_EXTENSION_NAME
    if legacy.exists() and legacy.is_dir():
        shutil.rmtree(legacy, ignore_errors=True)

    root = profile_dir / EXTENSION_ROOT_NAME
    if root.exists() and root.is_dir():
        keep_resolved = keep_extension.resolve() if keep_extension else None
        for item in list(root.iterdir()):
            if not item.is_dir():
                continue
            if keep_resolved is not None and item.resolve() == keep_resolved:
                continue
            shutil.rmtree(item, ignore_errors=True)
        try:
            if not any(root.iterdir()):
                root.rmdir()
        except OSError:
            pass

    # Remove storage only for extension IDs proven to belong to this launcher.
    if removed_ids:
        extension_storage_names = (
            "Extensions",
            "Local Extension Settings",
            "Sync Extension Settings",
            "Extension State",
            "Extension Rules",
        )
        for storage_name in extension_storage_names:
            storage_root = profile_dir / "Default" / storage_name
            for extension_id in removed_ids:
                candidate = storage_root / extension_id
                if candidate.is_dir():
                    shutil.rmtree(candidate, ignore_errors=True)

def create_proxy_extension(
    user_data_dir: Path,
    proxy: ProxyConfig,
    start_url: str = "about:blank",
) -> Path:
    """Create the selected authenticated-proxy extension for this profile.

    The extension does not create tabs or show UI. If start_url is a real URL,
    it navigates the already-open initial tab only after applying the proxy.
    """
    fingerprint = proxy_fingerprint(proxy)
    extension_root = user_data_dir / EXTENSION_ROOT_NAME
    extension_dir = extension_root / f"Proxy_{proxy['country']}_{fingerprint}"

    cleanup_proxy_artifacts(user_data_dir, keep_extension=extension_dir)
    extension_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "manifest_version": 3,
        "name": EXTENSION_NAME,
        "version": "1.0.0",
        "description": "Applies the selected authenticated HTTP proxy to this Brave profile.",
        "minimum_chrome_version": "120",
        "permissions": ["proxy", "webRequest", "webRequestAuthProvider"],
        "host_permissions": ["<all_urls>"],
        "background": {"service_worker": "background.js"},
    }
    _write_text_atomic(extension_dir / "manifest.json", json.dumps(manifest, indent=2))

    host_js = json.dumps(str(proxy["host"]))
    port_js = int(proxy["port"])
    username_js = json.dumps(str(proxy["username"]))
    password_js = json.dumps(str(proxy["password"]))
    fingerprint_js = json.dumps(fingerprint)
    country_js = json.dumps(str(proxy["country"]))
    start_url_js = json.dumps(start_url or "about:blank")

    background_js = f'''"use strict";

const PROXY_HOST = {host_js};
const PROXY_PORT = {port_js};
const PROXY_USERNAME = {username_js};
const PROXY_PASSWORD = {password_js};
const CONFIG_ID = {fingerprint_js};
const COUNTRY_TAG = {country_js};
const START_URL = {start_url_js};

let configurationStarted = false;
const authAttempts = new Map();

chrome.webRequest.onAuthRequired.addListener(
    (details, callback) => {{
        const challenger = details.challenger || {{}};
        const challengerHost = String(challenger.host || "").toLowerCase();
        const challengerPort = Number(challenger.port || 0);
        const isOurProxy = details.isProxy &&
            challengerHost === PROXY_HOST.toLowerCase() &&
            (!challengerPort || challengerPort === PROXY_PORT);

        if (!isOurProxy) {{
            callback({{}});
            return;
        }}

        const requestId = details.requestId;
        const attempts = (authAttempts.get(requestId) || 0) + 1;
        authAttempts.set(requestId, attempts);

        if (attempts > 3) {{
            console.error("Proxy authentication failed repeatedly. Config:", CONFIG_ID);
            callback({{ cancel: true }});
            return;
        }}

        callback({{
            authCredentials: {{
                username: PROXY_USERNAME,
                password: PROXY_PASSWORD
            }}
        }});
    }},
    {{ urls: ["<all_urls>"] }},
    ["asyncBlocking"]
);

chrome.webRequest.onCompleted.addListener(
    (details) => authAttempts.delete(details.requestId),
    {{ urls: ["<all_urls>"] }}
);

chrome.webRequest.onErrorOccurred.addListener(
    (details) => authAttempts.delete(details.requestId),
    {{ urls: ["<all_urls>"] }}
);

function navigateExistingTabAfterProxyIsReady() {{
    if (!START_URL || START_URL === "about:blank") return;

    chrome.tabs.query({{ active: true, lastFocusedWindow: true }}, (tabs) => {{
        if (chrome.runtime.lastError) {{
            console.error("Could not find the initial tab:", chrome.runtime.lastError.message);
            return;
        }}
        if (tabs && tabs.length && typeof tabs[0].id === "number") {{
            chrome.tabs.update(tabs[0].id, {{ url: START_URL }});
        }}
    }});
}}

function applySelectedProxy() {{
    if (configurationStarted) return;
    configurationStarted = true;

    chrome.proxy.settings.clear({{ scope: "regular" }}, () => {{
        if (chrome.runtime.lastError) {{
            console.error("Could not clear old proxy setting:", chrome.runtime.lastError.message);
        }}

        const proxyConfiguration = {{
            mode: "fixed_servers",
            rules: {{
                singleProxy: {{
                    scheme: "http",
                    host: PROXY_HOST,
                    port: PROXY_PORT
                }},
                bypassList: ["localhost", "127.0.0.1", "[::1]"]
            }}
        }};

        chrome.proxy.settings.set(
            {{ value: proxyConfiguration, scope: "regular" }},
            () => {{
                if (chrome.runtime.lastError) {{
                    console.error("Could not apply selected proxy:", chrome.runtime.lastError.message);
                    return;
                }}

                console.log("PROXY CONFIGURED", {{
                    country: COUNTRY_TAG,
                    host: PROXY_HOST,
                    port: PROXY_PORT,
                    configId: CONFIG_ID
                }});

                navigateExistingTabAfterProxyIsReady();
            }}
        );
    }});
}}

chrome.runtime.onInstalled.addListener(applySelectedProxy);
chrome.runtime.onStartup.addListener(applySelectedProxy);
'''

    _write_text_atomic(extension_dir / "background.js", background_js)
    return extension_dir


def prepare_local_internet(profile_dir: Path) -> None:
    """Remove this launcher's proxy extension artifacts for direct/local mode."""
    cleanup_proxy_artifacts(profile_dir, keep_extension=None)
