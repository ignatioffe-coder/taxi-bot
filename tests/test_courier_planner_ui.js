const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const location = source.slice(source.indexOf("  async function localDistrictFromLocation("),
  source.indexOf("  async function detectCurrentDistrict("));
const summary = source.slice(source.indexOf("  function plannerSummary("),
  source.indexOf("  function renderPlannerHours("));
let accepted = false;
let prompts = 0;
const apiPaths = [];
const state = {
  window: {isSecureContext: true},
  tg: null,
  districtCenters: {"Тверской": {lat: 55.77, lon: 37.60}, "Арбат": {lat: 55.75, lon: 37.58}},
  navigator: {geolocation: {getCurrentPosition: (resolve) => {
    prompts++;
    resolve({coords: {latitude: 55.751, longitude: 37.581}});
  }}},
  api: async (url) => {
    apiPaths.push(url);
    return {json: async () => ({geolocation: {accepted}})};
  },
  plannerHour: (hour) => String(hour).padStart(2, "0") + ":00",
  plannerWindow: (range) => range.start_hour + ":00–" + range.end_hour + ":00",
  currency: new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB"}),
};
vm.createContext(state);
vm.runInContext(location + summary, state);

async function run() {
  await assert.rejects(state.localDistrictFromLocation(() => {}), /Выбери район вручную/);
  assert.equal(prompts, 0);
  accepted = true;
  assert.equal(await state.localDistrictFromLocation(() => {}), "Арбат");
  assert.equal(prompts, 1);
  assert.deepEqual(apiPaths, ["/api/privacy/consents", "/api/privacy/consents"]);
  const cold = {status: "illustrative_profile", preferences: {district: "Тверской"},
    nearest_window: {start_hour: 12, end_hour: 15}};
  assert.match(state.plannerSummary(cold), /Тверской.*условное окно.*Личных замеров нет/);
  const details = state.plannerHourDetails({hour: 12, available: true, is_example: true, estimates: {},
    weather: "Снег"}, cold);
  assert.match(details, /условное окно без замеров.*Open-Meteo/);
  assert.doesNotMatch(details, /₽|заказа\/ч/);
  assert.match(state.plannerSummary({status: "insufficient_history"}), /мало для сравнения/);
  console.log("Courier planner client checks passed");
}
run().catch((error) => { console.error(error); process.exitCode = 1; });
assert.match(state.plannerSummary({status:"setup",work_type:"taxi"}),/район начала смены/);
assert.match(state.plannerSummary({status:"insufficient_history",work_type:"taxi"}),/известными расходами/);
const taxiDetails=state.plannerHourDetails({hour:18,available:true,estimates:{net_income_per_hour:{value:600,days:5},economic_income_per_hour:{value:500,days:4}}},{work_type:"taxi"});
assert.match(taxiDetails,/с учтённым износом/);
assert.match(state.plannerHourDetails({hour:18,available:true,estimates:{orders_per_hour:{value:4,days:5}}},{work_type:"taxi"}),/нет оценки чистого дохода/);

// A slow response for the old role must never overwrite the new role's card.
const nodes = new Map();
const pending = [];
const race = {
  $: (id) => { if (!nodes.has(id)) nodes.set(id,{}); return nodes.get(id); },
  workType: "courier", hasTelegramAuth: true, plannerRequest: 0,
  plannerEndpoint: (role) => `/api/${role}/shift-planner`,
  api: async (url) => new Promise(resolve => pending.push({url, resolve})),
  plannerSummary: state.plannerSummary,
};
vm.createContext(race);
vm.runInContext(source.slice(source.indexOf("  async function loadShiftPlanner("),source.indexOf("  for (let hour = 0; hour <= 24; hour++)")),race);
async function roleRace() {
  const courier = race.loadShiftPlanner();
  race.workType = "taxi";
  const taxi = race.loadShiftPlanner();
  assert.deepEqual(pending.map(x=>x.url),["/api/courier/shift-planner?day=today","/api/taxi/shift-planner?day=today"]);
  pending[1].resolve({json:async()=>({work_type:"taxi",status:"setup",decision:"setup"})});
  await taxi;
  assert.match(nodes.get("planner-card-summary").textContent,/район начала смены/);
  pending[0].resolve({json:async()=>({work_type:"courier",status:"setup",decision:"setup"})});
  await courier;
  assert.match(nodes.get("planner-card-summary").textContent,/район начала смены/);
  console.log("Taxi planner role-switch checks passed");
}
roleRace().catch(error=>{console.error(error);process.exitCode=1;});
