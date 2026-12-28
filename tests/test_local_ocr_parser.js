const assert=require('node:assert/strict');
const {parse}=require('../static/local-ocr-v3/parser.js');
const page=(text,confidence=82)=>({lines:text.split('\n'),confidence});
const first=page('Откуда\nTEST-PRIVATE-PICKUP, 6\nКуда\nTEST-PRIVATE-RECIPIENT, 13к2\nПлатная доставка\n119,00 ₽\nОплата за заказ\n111,00 ₽\nСтоимость заказа\n92,50 ₽\nДоплата 20%\n18,50 ₽\nРасстояние\n1 км\nВес\n0,3 кг');
const second=page('Оплата за заказ\n111,00 ₽\nСтоимость заказа\n92,50 ₽\nДоплата 20%\n18,50 ₽\nРасстояние\n1 км\nНомер заказа\n1234567',65);
for(const pages of [[first],[second],[first,second],[second,first]]){
  const r=parse(pages,['Таганский','Арбат']);assert.equal(r.gross,111);assert.equal(r.distance,1);assert.equal(r.district,null);assert(!JSON.stringify(r).includes('PRIVATE'));
}
assert.deepEqual(parse([page('Оплата за заказ: 540.50 ₽\nРасстояние: 4,2 км\nОткуда: Таганский\nКуда: Арбат')],['Таганский','Арбат']),{gross:540.5,distance:4.2,district:'Таганский',grossConflict:false,distanceConflict:false});
assert.equal(parse([page('Оплата за заказ\n111,00 ₽'),page('Оплата за заказ\n112,00 ₽')]).gross,null);
assert.equal(parse([page('Оплата за заказ\n12345\nКуда\n111 ₽')]).gross,null);
assert.equal(parse([page('Куда: Арбат\nСтоимость заказа: 92,50 ₽\nПлатная доставка: 119 ₽')],['Арбат']).gross,null);
assert.equal(parse([page('Куда: Арбат')],['Арбат']).district,null);
assert.equal(parse([page('Откуда\nТаганский\nКуда\nАрбат')],['Таганский','Арбат']).district,'Таганский');
assert.equal(parse([page('Оплата за заказ: 111 ₽',20)]).gross,null);
assert.equal(parse([page('Итого исполнителю: 1 540,50 руб.\nДистанция — 4,2 км')]).gross,1540.5);
console.log('Real two-screen layout, role-independent numeric parser, conflicts and privacy passed');
