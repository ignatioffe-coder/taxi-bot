const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
function part(from, to) {
  const start = source.indexOf("  " + from);
  const end = source.indexOf("  " + to, start + 1);
  assert.ok(start >= 0 && end > start);
  return source.slice(start, end);
}
const calls = [];
let release;
const oldRequest = new Promise(resolve => { release = resolve; });
const ctx = vm.createContext({
  workType: "courier", sections: {admin: true, partner: true}, sectionRequest: 1, hasTelegramAuth: true,
  api: async url => ({json: async () => url.endsWith("summary") && ctx.sectionRequest === 1
    ? oldRequest : { marker: "current", reports: [] }}),
  renderAdminPanel: summary => calls.push(summary.marker),
  updateProfilePrivileges: () => assert.fail("Unexpected privilege change"),
});
vm.runInContext(
  part("async function loadAdminUsers(", "async function savePartnerAdminAction(")
  + part("function marketReading(", "function coefficientColor(")
  + part("function incomeSplit(", "function renderIncomeSplit(")
  + part("function myShiftNextAction(", "function renderMyShift(")
  + part("function calculateIncomeRates(", '$("offer-form").addEventListener('), ctx);
assert.equal(ctx.marketReading(1.8), "+80%");
ctx.workType = "taxi";
assert.equal(ctx.marketReading(1.85), "1,85×");
assert.equal(ctx.myShiftNextAction(null, {unknown_order_costs:true, unknown_expense_records:1}).action, "orders");
assert.equal(ctx.myShiftNextAction(null, {unknown_expense_records:1}).action, "edit-shifts");
assert.equal(ctx.myShiftNextAction(null, {pending_orders:1}).action, "orders");
assert.equal(ctx.calculateOffer(224.26, 24.25, 60, 2, 200).net, 200.01);
assert.equal(ctx.calculateOffer(224.26, NaN, 60, 2, 200).rate, null);
(async () => {
  const stale = ctx.loadAdminPanel(1);
  await new Promise(resolve => setImmediate(resolve));
  ctx.sectionRequest = 2;
  await ctx.loadAdminPanel(2);
  release({marker:"old"});
  await stale;
  assert.deepEqual(calls, ["current"]);
})().catch(error => { console.error(error); process.exitCode = 1; });

assert.equal(ctx.myShiftNextAction(null, {records:0}).action, "estimate");
assert.equal(ctx.calculateOffer(300, 100, 30, 2, 400).reachesTarget, true);
assert.equal(ctx.calculateOffer(300, 100, 30, 2, 400.01).reachesTarget, false);
assert.equal(ctx.calculateOffer(300, 0, NaN, 2, 100).reachesTarget, null);
assert.equal(ctx.calculateOffer(300, 0, 30, 0, 100).perKm, null);
const shareContext = vm.createContext({ URLSearchParams, tg: null,
  window: {open: (url, target, flags) => {
    const link = new URL(url);
    assert.equal(link.origin + link.pathname, "https://t.me/share/url");
    assert.equal(link.searchParams.get("url"), "https://t.me/taxi_forecast_msk_bot?start=estimate");
    assert.deepEqual([...link.searchParams.keys()], ["url", "text"]);
    assert.doesNotMatch(link.searchParams.get("text"), /[0-9]/);
    assert.equal(flags, "noopener,noreferrer");
  }}});
vm.runInContext(part("function inviteColleague(", 'document.querySelectorAll("[data-invite]")'), shareContext);
shareContext.inviteColleague();

assert.equal(ctx.incomeSplit(10000, null), null);
assert.equal(ctx.incomeSplit(0, 0), null);
assert.equal(ctx.incomeSplit(10000, 0).retained, 100);
assert.equal(ctx.incomeSplit(10000, 10000).retained, 0);
assert.equal(ctx.incomeSplit(10000, 10001).loss, 0.01);
assert.equal(ctx.incomeSplit(22426, 2425).retained, 20001 / 22426 * 100);
assert.equal(ctx.offerMinimum(900, 40, 100), 70000);
assert.equal(ctx.offerMinimum(100.01, 1, 0.01), 168);
