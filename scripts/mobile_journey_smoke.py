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
    page.set_default_timeout(15000)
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
    async def capture(name):
        if folder := os.environ.get("MOVENTA_SHOTS"):
            await page.evaluate("window.scrollTo(0,0)")
            await page.wait_for_timeout(240)
            print(width, role, name, await page.evaluate("document.documentElement.scrollHeight"), flush=True)
            await page.screenshot(path=str(Path(folder)/f"{width}-{role}-{name}.png"), animations="disabled")

    click = page.locator
    try:
        # Exercise a missing key and a blocked map provider without any off-site requests.
        config.YANDEX_MAPS_API_KEY = "synthetic-key" if uid == 90003 else ""
        await page.goto(base + ("/?open=estimate" if uid % 2 == 0 else "/"))
        await click("#onboarding-name").fill("Test")
        await capture("intro")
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
        await capture("empty")
        if uid % 2:
            await click('#my-shift-next[data-action="estimate"]').click()
        await click("#offer-calculator[open]").wait_for()
        await click("#offer-payout").fill("500")
        await click("#offer-minutes").fill("30")
        await click("#offer-distance").fill("5")
        calculate = click("#offer-form button[type=submit]")
        await calculate.click()
        assert "неизвестны" in await click("#offer-net").inner_text()
        assert await click("#offer-wait").is_hidden()
        assert await click("#offer-costs").input_value() == ""
        await click("#offer-zero").click()
        assert await click("#offer-costs").input_value() == "0"
        assert "500" in await click("#offer-net").inner_text()
        assert await click("#offer-zero").is_hidden()
        assert "/api/orders/manual" not in paths
        await click("#offer-costs").fill("100")
        assert await click("#offer-output").is_hidden()
        await click(".offer-threshold summary").click()
        await click("#offer-target").fill("900")
        await calculate.click()
        for field, value in (("net", "400"), ("rate", "800"), ("km", "80"), ("result", "550")):
            assert value in await click("#offer-"+field).inner_text()
        await fits("overview")
        await click('[data-extra="10"]').click()
        scenario = await click("#offer-scenario").inner_text()
        assert all(part in scenario for part in ("40 мин", "600", "700")), scenario
        assert await click("#offer-minutes").input_value() == "30"
        assert "800" in await click("#offer-rate").inner_text()
        await fits("overview")
        if os.environ.get("MOVENTA_SHOTS"):
            await click("#offer-output").evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")
            await page.screenshot(path=str(Path(os.environ["MOVENTA_SHOTS"])/f"{width}-{role}-wait.png"), animations="disabled")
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
        await capture("order")
        await click("#order-finished").check()
        await click("#order-save").click()
        await fits("orderresult")
        await page.wait_for_selector("#order-accounting details summary")
        assert await click("#order-split").is_hidden()
        assert await click("#order-accounting .danger-button").is_hidden()
        await capture("result")
        await click("#order-accounting details summary").first.click()
        assert await click("#order-accounting .danger-button").is_visible()
        await click('[data-view="overview"]').click()
        await page.wait_for_selector('#my-shift-next[data-action="orders"]')
        await click("#my-shift-next").click()
        await fits("diary")
        await page.wait_for_selector('#orders-review[aria-pressed=true]')
        await page.wait_for_selector(".order-row")
        assert "уточни расходы" in await click(".order-row").first.inner_text()
        await capture("review")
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
        await capture("history")
        await click(".order-row").first.click()
        await click('#order-accounting button').first.click()
        await click('#order-cost').fill("24.25")
        await click('#order-save').click()
        await fits("orderresult")
        assert "200,01" in await click("#order-detail-net").inner_text()
        assert "89,2%" in await click("#order-split").inner_text()
        await capture("net")
        await click("#order-invite").click()
        from urllib.parse import parse_qs, urlsplit
        share = urlsplit(await page.evaluate("window.shared"))
        assert (share.netloc, share.path) == ("t.me", "/share/url")
        fields = parse_qs(share.query)
        assert fields["url"] == ["https://t.me/taxi_forecast_msk_bot?start=estimate"]
        assert set(fields) == {"text","url"} and not any(ch.isdigit() for ch in fields["text"][0])
        await click('[data-view="overview"]').click()
        await page.wait_for_function("document.getElementById('today-net').textContent.includes('200,01')")
        assert "89,2%" in await click("#today-split").inner_text()
        assert not await click("#offer-calculator[open]").count()
        await capture("overview")
        if uid == 90001:
            await click("#my-shift-next").click()
            await fits("diary")
            await click("[data-finance-tab=orders]").click()
            await click("#orders-review").click()
            await page.wait_for_selector("#screenshot-orders-list .empty-note")
            assert "Нет заказов для сверки" in await click("#screenshot-orders-list").inner_text()
            await click("#orders-review").click()
            await page.wait_for_selector(".order-row")
            async def unavailable(route):
                await route.fulfill(status=503, body="temporary")
            await page.route("**/api/overview/insights?*", unavailable)
            await click('[data-view="overview"]').click()
            await page.wait_for_selector("#today-retry")
            assert await click("#today-split").is_hidden()
            assert "не загрузились" in await click("#my-shift-finance-note").inner_text()
            await page.unroute("**/api/overview/insights?*", unavailable)
            await click("#today-retry").click()
            await page.wait_for_selector("#today-split")
            assert await click("#today-retry").is_hidden()
            assert "200,01" in await click("#today-net").inner_text()
        await click("#journey-overview").click()
        await fits("gamification")
        await page.wait_for_selector("#journey-cards details[open]")
        await capture("ready")
        await click("#journey-cards details[open] [data-journey-action=claim]").click()
        await page.wait_for_selector('#journey-cards [data-state="claimed"]')
        assert await click("#journey-level-progress").evaluate("el => el.value") == 1
        for tab in ("collection","rewards","levels","missions"):
            await click('[data-journey-tab="'+tab+'"]').click()
            await fits("gamification")
            await capture(tab)
            if tab == "collection":
                assert await click("#journey-badges article").count() == 1
                await click('#journey-frames [data-journey-id="city"]').click()
                await page.wait_for_selector('#journey-chapters [data-journey-id="city"][aria-pressed=true]')
                assert await click("#journey-city").is_visible()
                await capture("city")
            if tab == "levels":
                assert await click("#pulse-record").is_visible()
                await click('#progress-levels [data-open-view="missions"]').click()
                await fits("missions")
                await capture("tasks")
                await click("#page-back").click()
                await fits("gamification")
        await click("#page-back").click()
        await fits("overview")
        await click('#view-overview .overview-quick[data-open-view="shiftplanner"]').click()
        await page.wait_for_function("document.getElementById('planner-district').options.length > 1")
        await fits("shiftplanner")
        await capture("planner")
        await click("#page-back").click()
        await fits("overview")
        await click('[data-view="districts"]').click()
        if plan == "free":
            await capture("free")
            assert "/api/map-config" not in paths and not await click("#pulse-map").is_visible()
            await click("#subscription-close").click()
        else:
            await fits("districts")
            await page.wait_for_selector("#district-groups details", state="attached")
            await page.wait_for_selector("#pulse-map")
            assert await click("#pulse-shapes path").count() == 132
            await page.wait_for_selector("#pulse-labels span")
            if await click("#horizon-switch").is_visible():
                assert await click('#horizon-switch button[aria-pressed=true]').count() == 1
            await capture("map")
            if uid == 90003:
                assert await click("#pulse-mode").is_visible()
                assert any("api-maps.yandex.ru" in path for path in paths)
            # Active observation layer uses this role's latest measurements only.
            await click('[data-map-layer="coefficients"]').click()
            await page.wait_for_selector('#pulse-shapes path[data-name="Раменки"][data-measured=true]', state="attached")
            assert "1 из 132" in await click("#map-report-count").inner_text()
            assert not await click("#horizon-switch").is_visible()
            await page.wait_for_function("""() => {
                const box = document.querySelector('#pulse-labels').getBoundingClientRect();
                return [...document.querySelectorAll('#pulse-labels span')].some(label => {
                    const r = label.getBoundingClientRect();
                    return label.textContent === 'Раменки' && r.left >= box.left && r.right <= box.right
                        && r.top >= box.top && r.bottom <= box.bottom;
                });
            }""")
            await capture("observations")
            await click("#pulse-plus").click()
            await click("#pulse-reset").click()
            assert await click("#pulse-minus").is_disabled()
            await click("#pulse-pick").click()
            await click("#map-manual-district").select_option(label="Раменки")
            await page.wait_for_selector("#district-sheet[open]")
            assert await click("#district-sheet-title").inner_text() == "Раменки"
            value = "1,8×" if role == "taxi" else "+60%"
            assert value in await click("#district-sheet-details").inner_text()
            await capture("district")
            await click("#district-sheet button[aria-label=Закрыть]").click()
            # Use the visible map, independent of keyboard/list selection.
            area = await click("#pulse-scroll").bounding_box()
            await page.touchscreen.tap(area["x"] + area["width"]/2, area["y"] + area["height"]/2)
            await page.wait_for_selector("#district-sheet[open]")
            await click("#district-sheet button[aria-label=Закрыть]").click()
            await click('[data-map-layer="forecast"]').click()
            assert await click('[data-map-layer="forecast"]').get_attribute("aria-pressed") == "true"
            await fits("districts")
        await click('[data-view="profile"]').click()
        await fits("profile")
        await capture("profile")
        await click("#pulse-collection").click()
        await fits("gamification")
        await page.wait_for_selector("#journey-collection")
        await click("#page-back").click()
        await fits("profile")
        for view in ("privacy", "support", "notifications", "documents"):
            await click('#view-profile [data-open-view="'+view+'"]').click()
            await fits(view)
            await capture(view)
            await click("#page-back").click()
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
                await capture(view)
                await click("#page-back").click()
                await fits("profile")
        await click('#view-profile [data-open-view="transport"]').click()
        await fits("transport")
        assert await click("#base-bonus-level").is_visible() == (role == "courier")
        if role == "courier":
            assert not await click("#fuel-type").is_visible()
            await click("#vehicle-type").select_option("car")
            assert await click("#fuel-type").is_visible()
            await click("#vehicle-type").select_option("foot")
            assert not await click("#vehicle-make").is_visible()
            assert await click("#weekly-income-goal").is_visible()
        await capture("transport")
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
        await click('[data-view="profile"]').click()
        await click("#pulse-collection").click()
        await page.wait_for_selector("#journey-badges article")
        assert await click("#journey-badges article").count() == 1
        await fits("gamification")
        if uid == 90001:
            # Simulate the saved, allowlisted result of a photo with both costs and district missing.
            record = database.save_manual_work_order(uid, role, "synthetic-pickup", {
                "gross_payment_amount_kopeks": 33000, "distance_km": 3, "cash_cost_kopeks": None,
                "entered_work_date": config.get_moscow_time().date().isoformat(),
                "started_at": None, "completed_at": None,
            }, chat_ocr=True)
            assert record["saved"]
            await click('[data-view="diary"]').click()
            await click('[data-finance-tab="orders"]').click()
            await click(".order-row").filter(has_text="Заказ из скриншота").click()
            assert await click("#order-accounting").get_by_text("Указать расходы").is_visible()
            await click("#order-accounting").get_by_text("Указать район забора").click()
            await page.wait_for_selector("#order-demand-district:focus")
            await click("#order-demand-district").select_option(label="Раменки")
            await click("#order-save").click()
            await fits("orderresult")
            assert "Раменки" in await click("#order-detail-route").inner_text()
            assert await click("#order-split").is_hidden()
            assert len(database.get_work_orders(uid, role)) == 2
        print("PASS",width,role,plan,flush=True)
    except Exception:
        print("FAILED",width,role,plan,errors, await page.locator("section.view.active").get_attribute("id"),
              await page.locator("#toast").text_content(),await page.locator("#onboarding-message").text_content(),paths[-10:],flush=True)
        raise
    finally:
        await page.close()


async def main():
    with tempfile.TemporaryDirectory() as directory, patch.object(config, "DB_PATH", str(Path(directory)/"smoke.db")), \
            patch.object(config, "YANDEX_MAPS_API_KEY", ""), patch.object(config, "ADMIN_IDS", [90003]), patch("external_factors.load_live_factors", side_effect=dict), \
            patch("external_factors.get_weather", return_value=None), patch("weather.get_weather", return_value={"ok":False,"text":"Нет данных"}):
        database.init_db()
        for role, value in (("taxi", 1.8), ("courier", 1.6)):
            assert database.add_coefficient(90010, "", "Раменки", value, work_type=role)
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
