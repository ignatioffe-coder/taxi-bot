"""Run like mobile_journey_smoke.py. Only a temporary DB and mocked payments."""
import asyncio
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

os.environ["BOT_TOKEN"] = "123456:synthetic-test-only"
from test_mini_app import signed_init_data
import config
import database
import mini_app


async def checkout(browser, server, width, role, previous, promo):
    uid = 92000 + width
    base = str(server.make_url("/")).rstrip("/")
    init = signed_init_data({"id": uid, "first_name": "Test"}, config.BOT_TOKEN, int(time.time()))
    database.add_user(uid, "", "Test", "")
    database.complete_onboarding(uid, "Test", role)
    database.get_subscription_access(uid)
    expiry = int(time.time()) + 86400 if previous else 0
    if previous:
        with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
            conn.execute("UPDATE user_subscriptions SET plan_id=?,paid_until=? WHERE user_id=?",
                         (previous, expiry, uid))
    page = await browser.new_page(viewport={"width": width, "height": 812}, is_mobile=True, has_touch=True)
    page.set_default_timeout(12000)
    errors, attempts, provider = [], [], {}
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.add_init_script("window.Telegram={WebApp:{ready(){},expand(){},openLink(u){window.checkout=u},initData:"
                               + json.dumps(init) + "}}")

    async def local(route):
        if route.request.url.startswith(base + "/"):
            await route.continue_()
        else:
            await route.abort()

    def mock(method, path, *, payload=None, idempotence_key=None):
        if method == "POST":
            assert path == "/payments" and idempotence_key
            attempts.append(payload)
            provider.update(id="fake-" + str(uid), status="pending", amount=payload["amount"],
                            metadata=payload["metadata"], confirmation={"confirmation_url": "https://example.invalid/pay"})
        else:
            assert method == "GET" and path == "/payments/" + provider["id"]
        return provider

    await page.route("**/*", local)
    get = page.locator
    with patch("yookassa._request", side_effect=mock), patch("yookassa.is_configured", return_value=True):
        await page.goto(base)
        await page.wait_for_selector("#onboarding-screen", state="hidden")
        await get('[data-view="profile"]').click()
        await get('#view-profile [data-open-view="plan"]').click()
        await get("#profile-subscription-button").click()
        await page.wait_for_selector("#subscription-screen:not([hidden])")
        assert await get("#subscription-plans article").count() == 1
        assert await get("#subscription-plans [data-plan-id=premium]").count() == 1
        assert "499" not in await get("#subscription-screen").text_content()
        assert "299" in await get("#subscribe-button-label").text_content()
        assert await get("#subscribe-button").is_disabled()
        if promo:
            await get("#subscription-promo-code").fill(" тест15 ")
            await page.wait_for_function("document.querySelector('#subscribe-button-label').textContent.includes('254,15')")
            assert "254,15" in await get("#subscription-consent-detail").text_content()
        assert await get(".subscription-card").evaluate("el => el.scrollWidth <= el.clientWidth")
        if folder := os.environ.get("MOVENTA_SHOTS"):
            await page.screenshot(path=str(Path(folder) / f"offer-{width}.png"))
        assert not attempts
        await get("#subscription-consent").check()
        await get("#subscribe-button").click()
        await page.wait_for_function("window.checkout === 'https://example.invalid/pay'")
        assert len(attempts) == 1 and provider["metadata"]["plan_id"] == "premium"
        assert provider["amount"] == {"currency": "RUB", "value": "254.15" if promo else "299.00"}
        assert database.get_subscription_access(uid)["paid_until"] == expiry
        provider.update(status="succeeded", paid=True)
        for _ in range(2):
            response = await page.request.post(base + "/api/yookassa/webhook",
                data={"event": "payment.succeeded", "object": {"id": provider["id"]}})
            assert response.status == 200
        await page.goto(base + "/?payment=return")
        await page.wait_for_selector("#onboarding-screen", state="hidden")
        await get('[data-view="profile"]').click()
        assert await get("#profile-tier").inner_text() == "Premium"
        sub = database.get_subscription_access(uid)
        assert sub["paid_until"] == (expiry or database.get_yookassa_payment(
            provider["metadata"]["payment_ref"])["applied_at"]) + 30 * 86400
        assert "advanced_analytics" in sub["features"] and not errors, errors
        print("PASS", width, role, previous or "free", provider["amount"]["value"], flush=True)
    await page.close()


async def main():
    with tempfile.TemporaryDirectory() as directory, patch.object(config, "DB_PATH", str(Path(directory) / "smoke.db")), \
            patch.object(config, "ADMIN_IDS", [91999]), patch.object(config, "YANDEX_MAPS_API_KEY", ""), \
            patch.object(config, "YOOKASSA_RECURRING_ENABLED", False), patch("external_factors.load_live_factors", side_effect=dict), \
            patch("external_factors.get_weather", return_value=None), patch("weather.get_weather", return_value={"ok": False}):
        database.init_db()
        database.assign_ambassador(91998, 91999)
        database.create_partner_promo_code(91998, "ТЕСТ15", 15, 91999)
        async with TestServer(mini_app.create_app()) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
            try:
                await checkout(browser, server, 320, "taxi", None, False)
                await checkout(browser, server, 393, "courier", "pro", True)
                await checkout(browser, server, 430, "taxi", "premium", True)
                assert not database.get_partner_dashboard(91998)["attributions"]
            finally:
                await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
