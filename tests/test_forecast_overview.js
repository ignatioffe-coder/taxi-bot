const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const rank = source.slice(source.indexOf("  function scoreFor("), source.indexOf("  function updateWeatherBadge("));
const overview = source.slice(source.indexOf("  function renderNowDecision("),
  source.indexOf("  function renderPickupDelaySignals("));
const elements = new Map();
const sandbox = {
  selectedHorizon: 60,
  currency: new Intl.NumberFormat("ru-RU"),
  $: (id) => {
    if (!elements.has(id)) elements.set(id, {});
    return elements.get(id);
  },
};
vm.createContext(sandbox);
vm.runInContext(rank + overview, sandbox);
const text = (id) => elements.get("now-decision-" + id).textContent;
const near = (district, raw) => ({ district, method: "poi_baseline", confidence: 25,
  score: 100, ranking_horizons: {30: raw, 60: raw, 120: raw}, poi_snapshot_date: "2026-11-12" });
const a = near("Тверской", 101), b = near("Замоскворечье", 100);
for (const horizon of [30, 60, 120]) {
  sandbox.selectedHorizon = horizon;
  for (const items of [[a, b], [b, a]]) {
    sandbox.renderNowDecision({items});
    assert.equal(text("title"), "Районы с потенциалом");
    assert.match(text("copy"), /^Тверской, Замоскворечье.*2026-11-12.*без замеров/);
    assert.equal(text("income"), "Нет оценки дохода");
  }
}
sandbox.renderNowDecision({items: [a, {district: "Арбат", confidence: 81, score: 78, net_income_per_hour: 400}]});
assert.equal(text("title"), "Сейчас выгоднее: Арбат");
sandbox.renderNowDecision({items: ["Арбат", "Тверской"].map(district =>
  ({district, confidence: 80, score: 75, current_coefficient: 2}))});
assert.equal(text("title"), "Районы с близкими оценками");
console.log("Forecast overview checks passed");
