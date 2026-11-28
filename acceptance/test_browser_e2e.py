"""Playwright + pytest browser acceptance for deep React route, new API, and witness B (#34)."""

from __future__ import annotations

import os
from typing import Any

import pytest

ALPHA_URL = os.environ.get("DEPLOYKIT_E2E_ALPHA_URL", "").rstrip("/")
BETA_URL = os.environ.get("DEPLOYKIT_E2E_BETA_URL", "").rstrip("/")
EXPECTED_RELEASE = os.environ.get("DEPLOYKIT_E2E_EXPECTED_RELEASE", "a2")


def _import_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("Playwright is not installed (install with `pip install playwright`).")
    return sync_playwright


@pytest.mark.skipif(
    not ALPHA_URL or not BETA_URL,
    reason="Set DEPLOYKIT_E2E_ALPHA_URL and DEPLOYKIT_E2E_BETA_URL to run browser acceptance.",
)
def test_deep_react_route_reload_new_api_and_witness_b() -> None:
    """Reload a deep React route on A, verify new API data in DOM, and verify B is reachable."""
    sync_playwright = _import_playwright()

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context()
        page = context.new_page()

        # 1. Open and reload a deep React route on app A.
        deep_url = f"{ALPHA_URL}/dashboard/projects/42"
        resp = page.goto(deep_url, wait_until="networkidle")
        assert resp is not None and resp.status == 200

        reload_resp = page.reload(wait_until="networkidle")
        assert reload_resp is not None and reload_resp.status == 200

        # 2. Verify data returned by the new API version is rendered in the page.
        api_text = page.locator("#api-version").inner_text()
        assert f"app_alpha:{EXPECTED_RELEASE}" in api_text

        # 3. Verify frontend release marker matches expected release.
        marker_resp = context.request.get(f"{ALPHA_URL}/deploykit-release.json")
        assert marker_resp.status == 200
        assert marker_resp.json()["release_id"] == EXPECTED_RELEASE

        # 4. Verify witness app B remains reachable and unaffected.
        beta_health = context.request.get(f"{BETA_URL}/healthz/")
        assert beta_health.status == 200
        beta_api = context.request.get(f"{BETA_URL}/api/version/")
        assert beta_api.status == 200
        assert beta_api.json()["app"] == "app_beta"

        browser.close()
