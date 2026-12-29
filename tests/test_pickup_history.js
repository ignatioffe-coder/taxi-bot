const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const start = source.indexOf("  const orderHistoryLimits");
const end = source.indexOf("\n  async function", source.indexOf("  async function loadScreenshotOrders"));
const calls = [];
const selected = [];
function element() {
  return { children: [], append(...items) { this.children.push(...items); },
    appendChild(item) { this.children.push(item); },
    replaceChildren() { this.children = []; },
    addEventListener(name, handler) { this[name] = handler; },
    setAttribute(name, value) { this[name] = value; } };
}
const list = element(), toggle = element();
const base = { work_type: "courier", source: "telegram_screenshot", verification_status: "confirmed",
  gross_payment_amount_kopeks: 9434, courier_demand: {rules_version: 2} };
const rows = [
  {...base, id: 1, work_date: "2026-12-20"},
  {...base, id: 2, work_date: "2026-12-28", pickup_district: "Раменки", courier_demand: null},
  {...base, id: 3, work_date: "2026-12-28", verification_status: "cancelled"},
  {...base, id: 4, work_date: "2026-12-28", source: "manual"},
];
const context = vm.createContext({
  $: id => id === "orderlist-missing-pickup" ? toggle : list,
  hasTelegramAuth: true, reviewOrders: false, ordersRequest: 0, period: "day", workType: "taxi",
  shell: {dataset: {activeView: "orderlist"}}, getMoscowDateValue: () => "2026-12-28",
  URLSearchParams, document: {createElement: element},
  orderCurrency: new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB"}),
  api: async url => {
    calls.push(url);
    const period = new URL(url, "https://example.test").searchParams.get("period");
    const orders = period === "day" ? rows.filter(o => o.work_date === "2026-12-28") : rows;
    return {json: async () => ({orders})};
  },
  showOrderDetail: async order => { selected.push(order.id); },
  showError: error => { throw error; },
});
vm.runInContext(source.slice(start, end) + "\nshowMissingPickup = true;", context);

(async () => {
  await context.loadScreenshotOrders();
  assert.match(calls[0], /work_type=courier/);
  assert.equal(toggle["aria-pressed"], "true");
  assert.equal(list.children.length, 1);
  await list.children[0].click();
  assert.deepEqual(selected, [1]);
  context.shell.dataset.activeView = "diary";
  await context.loadScreenshotOrders();
  assert.match(calls[1], /work_type=taxi/);
  assert.match(calls[1], /period=day/);
  assert.doesNotMatch(calls[0], /period=|review=/);
  assert.equal(toggle["aria-pressed"], "false");
  assert.equal(list.children.length, 3);
})().catch(error => { console.error(error); process.exitCode = 1; });

const editorStart = source.indexOf("  function readOrderEditor(");
const editorEnd = source.indexOf("  function renderPossibleMatches(", editorStart);
const editorFields = {
  "order-gross": { valueAsNumber: 94.34 },
  "order-cost": { value: "" },
  "order-distance": { value: "" },
  "order-day": { value: "2026-12-28" },
  "order-started": { value: "" },
  "order-completed": { value: "" },
  "order-demand-district": { disabled: false, value: "Раменки" },
};
const editor = vm.createContext({
  $: id => editorFields[id],
  orderEditor: { record: { work_type: "courier", courier_demand: null } },
});
vm.runInContext(source.slice(editorStart, editorEnd), editor);
const patch = editor.readOrderEditor();
assert.equal(patch.demand_context.district, "Раменки");
assert.deepEqual(Object.keys(patch.demand_context), ["district"]);
editorFields["order-demand-district"].disabled = true;
assert.equal(editor.readOrderEditor().demand_context, undefined);
