const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { runInNewContext } = require("node:vm");

const app = readFileSync(join(__dirname, "../static/app.js"), "utf8");
const functionSource = (name, next) => {
  const start = app.indexOf(`  function ${name}(`);
  const end = app.indexOf(`  function ${next}(`, start);
  assert.ok(start >= 0 && end > start);
  return app.slice(start, end);
};
const { calculateIncomeRates, manualOrderMinutes } = runInNewContext(
  functionSource("calculateIncomeRates", "calculateOffer")
  + functionSource("manualOrderMinutes", "renderOrderFinance")
  + "({ calculateIncomeRates, manualOrderMinutes });",
);

const minutes = manualOrderMinutes("2026-12-23 23:50:00", "2026-12-24T00:10:00");
assert.equal(minutes, 20);
assert.equal(manualOrderMinutes("2026-12-23 12:00:00", "2026-12-23 12:00:01"), 1 / 60);
assert.equal(manualOrderMinutes("2026-12-23 12:00", "2026-12-23 12:00"), 0);
assert.ok(Number.isNaN(manualOrderMinutes(null, "2026-12-23 12:00")));
assert.ok(Number.isNaN(manualOrderMinutes("2026-02-30 12:00", "2026-03-02 12:00")));
assert.equal(calculateIncomeRates(80, minutes, 3).rate, 240);
assert.equal(calculateIncomeRates(80, minutes, 3).perKm, 80 / 3);
assert.equal(calculateIncomeRates(-80, minutes, 3).rate, -240);
assert.equal(calculateIncomeRates(0, minutes, 3).rate, 0);
assert.equal(calculateIncomeRates(null, minutes, 3).rate, null);
assert.equal(calculateIncomeRates(80, -2, 0).rate, null);
assert.equal(calculateIncomeRates(80, NaN, 0).perKm, null);
assert.equal(calculateIncomeRates(80, minutes, 1e-320).perKm, null);
console.log("Manual order timing and net-rate checks passed");
