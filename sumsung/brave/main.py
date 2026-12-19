#!/usr/bin/env python3
"""Small entry point. Put your main settings here; launcher.py does the work."""

# True = use a proxy from proxy/proxy.txt
# False = use local internet and do not load a proxy extension
PROXY_ENABLED = True

# Keep about:blank for a blank starting tab, or set your automation URL.
START_URL = "https://v3.account.samsung.com/dashboard/security/phone"

from launcher import run_launcher


if __name__ == "__main__":
    try:
        run_launcher(
            proxy_enabled=PROXY_ENABLED,
            start_url=START_URL,
        )
    except KeyboardInterrupt:
        print("\n[STOPPED] Program interrupted by user.")
    except Exception as exc:
        print(f"\n[FATAL ERROR] {type(exc).__name__}: {exc}")
