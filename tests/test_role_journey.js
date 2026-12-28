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
