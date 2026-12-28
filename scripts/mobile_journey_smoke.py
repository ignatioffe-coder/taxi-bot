"""Optional integration smoke. Run from root with PYTHONPATH=.:tests and Playwright Chromium."""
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


async def smoke(browser, base, width, role, plan, uid):
    page = await browser.new_page(viewport={"width": width, "height": 812}, is_mobile=True, has_touch=True)
    page.set_default_timeout(6000)
    errors, paths = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: paths.append(r.url.split("?")[0].removeprefix(base)))
    page.on("dialog", lambda dialog: dialog.accept())
    init = signed_init_data({"id": uid, "first_name": "Test"}, config.BOT_TOKEN, int(time.time()))
    await page.add_init_script("window.Telegram={WebApp:{ready(){},expand(){},openTelegramLink(link){window.shared=link},initData:" + json.dumps(init) + "}}")
    async def local(route):
        if route.request.url.startswith(base + "/"):
            await route.continue_()
        else:
            await route.abort()
    await page.route("**/*", local)
    async def fits(view):
        await page.wait_for_selector("#view-" + view + ".active")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, view)
        assert not errors, errors
    click = page.locator
    try:
        await page.goto(base + ("/?open=estimate" if uid % 2 == 0 else "/"))
        await click("#onboarding-name").fill("Test")
        await click('#onboarding-form input[value="' + role + '"]').check(force=True)
        await click("#onboarding-vehicle").select_option("car" if role == "taxi" else "foot")
        await click("#complete-onboarding").click()
        await page.wait_for_selector("#onboarding-screen", state="hidden")
        await page.wait_for_function("document.getElementById('my-shift-finance-note').textContent.includes('ещё нет')")
        if plan != "free":
            with closing(sqlite3.connect(config.DB_PATH)) as conn, conn:
                conn.execute("UPDATE user_subscriptions SET plan_id=?,paid_until=? WHERE user_id=?",
                             (plan, int(time.time()) + 86400, uid))
            if uid == 90003:
                database.assign_ambassador(uid, uid)
            await page.reload()
            await page.wait_for_selector("#onboarding-screen", state="hidden")
        await fits("overview")
        if uid % 2:
            await click('#my-shift-next[data-action="estimate"]').click()
        await click("#offer-calculator[open]").wait_for()
        await click("#offer-payout").fill("500")
        await click("#offer-minutes").fill("30")
        await click("#offer-distance").fill("5")
        calculate = click("#offer-form button[type=submit]")
        await calculate.click()
        assert "неизвестны" in await click("#offer-net").inner_text()
        await click("#offer-costs").fill("100")
        assert await click("#offer-output").is_hidden()
        await click(".offer-threshold summary").click()
        await click("#offer-target").fill("900")
        await calculate.click()
        for field, value in (("net", "400"), ("rate", "800"), ("km", "80"), ("result", "550")):
            assert value in await click("#offer-"+field).inner_text()
        await fits("overview")
        if uid in (90000, 90003, 90004):
            await click("#offer-transfer").click()
            await fits("order")
            assert not await click("#order-finished").is_checked()
            for field, value in (("gross","500"), ("cost","100"), ("distance","5"), ("started",""), ("completed","")):
                assert value == await click("#order-"+field).input_value()
            await click("#order-cost").fill("")
        else:
            await click('#view-overview [data-open-view="order"]').click()
        assert "/api/orders/manual" not in paths
        await click("#order-gross").fill("224.26")
        await click("#order-distance").fill("2")
        await click("#order-finished").check()
        await click("#order-save").click()
        await fits("orderresult")
        await click('[data-view="overview"]').click()
        await page.wait_for_selector('#my-shift-next[data-action="orders"]')
        await click("#my-shift-next").click()
        await fits("diary")
        await click("[data-finance-tab=summary]").click()
        await click("#finance-trends summary").first.click()
        await page.wait_for_selector("#finance-chart button, #finance-chart .empty-note")
        if await click("#finance-chart button").count():
            print("Chart", width, plan, flush=True)
            await click("#finance-chart button").last.click()
            assert "·" in await click("#finance-chart .pulse-day").inner_text()
            assert await click("#finance-chart button[aria-pressed=true]").count() == 1
        await fits("diary")
        await click("[data-finance-tab=orders]").click()
        await click(".order-row").first.click()
        await click('#order-accounting button').first.click()
        await click('#order-cost').fill("24.25")
        await click('#order-save').click()
        await fits("orderresult")
        assert "200,01" in await click("#order-detail-net").inner_text()
        await click("#order-invite").click()
        from urllib.parse import parse_qs, urlsplit
        share = urlsplit(await page.evaluate("window.shared"))
        assert (share.netloc, share.path) == ("t.me", "/share/url")
        fields = parse_qs(share.query)
        assert fields["url"] == ["https://t.me/taxi_forecast_msk_bot?start=estimate"]
        assert set(fields) == {"text","url"} and not any(ch.isdigit() for ch in fields["text"][0])
        await click('[data-view="overview"]').click()
        await page.wait_for_function("document.getElementById('today-net').textContent.includes('200,01')")
        await click("#journey-overview").click()
        await fits("gamification")
        await page.wait_for_selector("#journey-cards details[open]")
        for tab in ("collection","rewards","levels","missions"):
            await click('[data-journey-tab="'+tab+'"]').click()
            await fits("gamification")
        await click("#page-back").click()
        await fits("overview")
        await click('#view-overview .overview-quick[data-open-view="shiftplanner"]').click()
        await page.wait_for_function("document.getElementById('planner-district').options.length > 1")
        await fits("shiftplanner")
        await click("#page-back").click()
        await fits("overview")
        await click('[data-view="districts"]').click()
        if plan == "free":
            await click("#subscription-close").click()
        else:
            await fits("districts")
            await page.wait_for_selector("#district-groups details", state="attached")
        await click('[data-view="profile"]').click()
        await fits("profile")
        assert not any(path.startswith(("/api/admin/", "/api/partner/")) for path in paths), paths
        if uid == 90003:
            await page.route(base + "/api/admin/summary", lambda r: r.fulfill(status=503), times=1)
            await click('[data-open-view="admin"]').click()
            await click("#admin-retry").click()
            await page.wait_for_selector("#admin-panel")
            await page.wait_for_selector("#launch-card")
            assert "3 из 100" in await click("#launch-count").inner_text()
            await click("#launch-switch button").last.click()
            assert "0 из 100" in await click("#launch-count").inner_text()
            await click("#launch-switch button").first.click()
            await click("#page-back").click()
            await fits("profile")
            for view, panel in (("admin","admin-panel"), ("partner","partner-profile-card")):
                await click('[data-open-view="'+view+'"]').click()
                await page.wait_for_selector("#"+panel)
                await fits(view)
                await click("#page-back").click()
                await fits("profile")
        await click('#view-profile [data-open-view="transport"]').click()
        await click("#add-direction-button").click()
        other = "courier" if role == "taxi" else "taxi"
        await page.wait_for_function("document.getElementById('profile-work-type').value === '"+other+"' && !document.getElementById('role-control').disabled")
        await page.reload()
        await page.wait_for_selector("#onboarding-screen", state="hidden")
        await page.wait_for_function("document.getElementById('my-shift-finance-note').textContent.includes('ещё нет')")
        assert await click('#profile-work-type').input_value() == other
        assert (await click("#today-net").inner_text()).strip() == "—"
        await click("#role-control").click()
        await click('[data-work-type="'+role+'"]').click()
        await page.wait_for_function("document.getElementById('today-net').textContent.includes('200,01')")
        await fits("overview")
        print("PASS",width,role,plan,flush=True)
    except Exception:
        print("FAILED",width,role,plan,errors, await page.locator("section.view.active").get_attribute("id"),
              await page.locator("#toast").text_content(),await page.locator("#onboarding-message").text_content(),paths[-10:],flush=True)
        raise
    finally:
        await page.close()


async def main():
    with tempfile.TemporaryDirectory() as directory, patch.object(config, "DB_PATH", str(Path(directory)/"smoke.db")), \
            patch.object(config, "ADMIN_IDS", [90003]), patch("external_factors.load_live_factors", side_effect=dict), \
            patch("external_factors.get_weather", return_value=None), patch("weather.get_weather", return_value={"ok":False,"text":"Нет данных"}):
        database.init_db()
        async with TestServer(mini_app.create_app()) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
            try:
                for i, width in enumerate((320,393,430)):
                    for j, role in enumerate(("taxi","courier")):
                        plan = ("free","premium","pro")[(i+j)%3]
                        await smoke(browser, str(server.make_url("/")).rstrip("/"), width, role, plan, 90000+2*i+j)
            finally:
                await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
