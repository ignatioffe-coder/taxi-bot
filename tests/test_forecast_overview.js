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
assert.equal(text("title"), "По истории смен · Арбат");
sandbox.renderNowDecision({items: ["Арбат", "Тверской"].map(district =>
  ({district, confidence: 80, score: 75, current_coefficient: 2}))});
assert.equal(text("title"), "Районы с близкими оценками");
console.log("Forecast overview checks passed");

const taxiContext = {district: "Тверской", method: "taxi_context_baseline", sample_count: 0,
  score: 100, confidence: 30, horizons: {60: 100}};
const measured = {district: "Арбат", sample_count: 3, confidence: 80, score: 75,
  current_coefficient: 2, horizons: {30: 71, 60: 75}};
assert.equal(sandbox.hasForecastHorizon(taxiContext, 60), false);
assert.equal(sandbox.hasForecastHorizon(a, 60), false);
assert.equal(sandbox.hasForecastHorizon(measured, 30), true);
assert.equal(sandbox.hasForecastHorizon(measured, 120), false);
sandbox.renderNowDecision({items: [taxiContext]});
assert.match(text("copy"), /Замеров такси пока нет/);
sandbox.renderNowDecision({items: [taxiContext, a, measured]});
assert.equal(text("title"), "По истории смен · Арбат");

// The same selected horizon drives the map and post-trip recommendation.
// A leads at 60 min, B at 120 min. Context/unknown horizon/faraway rows
// cannot silently win using their base score.
vm.runInContext(source.slice(source.indexOf("  function straightLineKm("),
  source.indexOf("  function renderMethod(")), sandbox);
sandbox.districtCenters = {
  Origin: {lat: 55.75, lon: 37.61},
  A: {lat: 55.76, lon: 37.61},
  B: {lat: 55.75, lon: 37.64},
  Context: {lat: 55.75, lon: 37.62},
  Missing: {lat: 55.75, lon: 37.63},
  Far: {lat: 56, lon: 37.65},
  Weak: {lat: 55.75, lon: 37.61},
};
const origin = sandbox.$("delivered-district");
origin.value = "Origin";
const postTrip = () => sandbox.$("after-delivery-result").textContent;
const candidate = (district, score, horizons, extras={}) => ({district, score,
  horizons, confidence: 70, sample_count: 3, ...extras});
const districtA = candidate("A", 90, {30: 86, 60: 90, 120: 30});
const districtB = candidate("B", 80, {30: 71, 60: 80, 120: 80});
const distractors = [candidate("Origin", 20, {30: 20, 60: 20, 120: 20}),
  candidate("Context", 100, {60: 100, 120: 100}, {method: "taxi_context_baseline", sample_count: 0}),
  candidate("Far", 100, {30: 100, 60: 100, 120: 100}),
  candidate("Weak", 100, {30: 100, 60: 100, 120: 100}, {confidence: 20}),
  candidate("Missing", 99, {})];
const forecast = {work_type: "taxi", status: "available", items: [districtA],
  after_delivery_candidates: [districtB, districtA, ...distractors]};
for (const [horizon, winner, value] of [[30, "A", 86], [60, "A", 90], [120, "B", 80]]) {
  sandbox.selectedHorizon = horizon;
  sandbox.renderAfterDeliveryRecommendation(forecast);
  assert.match(postTrip(), new RegExp(`^На ${horizon} мин: ${winner} .*${value}/100`));
  const map = sandbox.forecastDistrictLookup(forecast);
  assert.equal(sandbox.scoreFor(map.get(winner), horizon), value);
}
sandbox.renderAfterDeliveryRecommendation({...forecast, after_delivery_candidates: distractors});
assert.match(postTrip(), /Рекомендации пока нет/);
sandbox.renderAfterDeliveryRecommendation({...forecast, status:"baseline"});
assert.match(postTrip(), /рекомендацию не показываем/);
sandbox.renderAfterDeliveryRecommendation({...forecast, after_delivery_candidates: [], items: [districtA]});
assert.match(postTrip(), /Рекомендации пока нет/);
const afterTrip = (originItem) => {
  sandbox.selectedHorizon = 120;
  sandbox.renderAfterDeliveryRecommendation({...forecast, after_delivery_candidates:
    [districtA, districtB, originItem]});
  return postTrip();
};
assert.match(afterTrip(candidate("Origin", 90, {60: 70, 120: 90})), /90\/100.*80\/100.*преимущества переезда нет/);
assert.match(afterTrip(candidate("Origin", 80, {120: 80})), /преимущества переезда нет/);
assert.match(afterTrip(candidate("Origin", 99, {60: 99})), /мало данных для сравнения.*Рекомендации ехать нет/);
assert.match(afterTrip(candidate("Origin", 99, {120: 99}, {sample_count: 0})), /мало данных для сравнения/);
assert.match(afterTrip(candidate("Origin", 20, {120: 20})), /B.*80\/100 против 20\/100.*наблюдений: 3/);
console.log("Post-trip horizon and map checks passed");
assert.equal(sandbox.hasMapForecast(candidate("Missing",99,{}),120,"taxi"),false);
assert.equal(sandbox.hasMapForecast(districtB,120,"taxi"),true);
sandbox.selectedHorizon=120;
sandbox.renderNowDecision({work_type:"taxi",items:[candidate("Missing",99,{}),districtB]});
assert.equal(text("title"),"На 120 мин: B");
sandbox.renderNowDecision({work_type:"taxi",items:[candidate("Missing",99,{})]});
assert.equal(text("title"),"Нет оценки на 120 мин");

sandbox.selectedHorizon = 60;
sandbox.renderNowDecision({work_type:"courier", items:[{district:"Арбат", confidence:60, score:76,
  metric_type:"orders_per_hour", orders_per_hour:2, net_income_per_hour:null}]});
assert.match(text("income"), /2 заказов/);
assert.doesNotMatch(text("title"), /выгоднее/);
sandbox.renderNowDecision({work_type:"taxi", items:[measured]});
assert.match(text("income"), /75\/100/);
assert.doesNotMatch(text("income"), /₽/);
