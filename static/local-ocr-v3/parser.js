/* Only explicit financial labels and district names leave this parser. */
(function(root, factory) {
  const parser = factory();
  if (typeof module === 'object' && module.exports) module.exports = parser;
  else root.MoventaLocalOCR = parser;
})(typeof globalThis === 'object' ? globalThis : this, function() {
  'use strict';
  const norm = s => String(s).replace(/[\u00a0\u202f\t]+/g,' ').replace(/ +/g,' ').trim();
  const normalizedName = s => norm(s).toLowerCase().replaceAll('ё','е');
  const labelGross = /^(?:оплата(?:\s+за\s+заказ)?|итого\s+(?:исполнителю|к\s+оплате)|order\s+pay)\s*[:—–-]?\s*(.*)$/iu;
  const labelDistance = /^(?:расстояние|дистанция|distance)\s*[:—–-]?\s*(.*)$/iu;
  // Unit is mandatory: never read an order number, date or house number as a payment/distance.
  const amount = /^(\d{1,6}(?: \d{3})*(?:[,.]\d{1,2})?)\s*(?:₽|[рp]\.?|руб(?:\.|лей)?|RUB)$/iu;
  const kilometers = /^(\d{1,3}(?:[,.]\d{1,3})?)\s*(?:км|km)$/iu;
  const number = (s, re, max, min) => {
    const m = s.match(re);
    if (!m) return null;
    const value = Number(m[1].replace(/ /g,'').replace(',','.'));
    return Number.isFinite(value) && value >= min && value <= max ? value : null;
  };
  function unique(values) {return values.size === 1 ? [...values][0] : null;}
  function parse(pages, districtNames = []) {
    const gross = new Set(), distance = new Set(), areas = new Set();
    const names = new Map(districtNames.map(s => [normalizedName(s),s]));
    let ambiguousPickup = false;
    for (const page of pages) {
      // Recognized numbers are suggestions and must be confirmed. Ignore unusable pages.
      if (!Number.isFinite(page.confidence) || page.confidence < 45) continue;
      const lines = page.lines.map(norm).filter(Boolean);
      for (let i=0;i<lines.length;i++) {
        const line=lines[i];
        for (const [label,unit,max,min,target] of [[labelGross,amount,100000,0.01,gross],[labelDistance,kilometers,500,0,distance]]) {
          const match=line.match(label);
          if (!match) continue;
          const tail=match[1].trim();
          const value=number(tail || lines[i+1] || '',unit,max,min);
          if(value!==null) target.add(value);
        }
        const pickup = line.match(/^(?:откуда|адрес отправления|забрать|точка [аa])\s*(?:[:—–-]\s*)?$/iu);
        const inline = line.match(/^(?:откуда|адрес отправления|забрать|точка [аa])\s*[:—–-]\s*(.+)$/iu);
        if (!pickup && !inline) continue;
        const candidate = normalizedName((inline ? inline[1] : lines[i+1] || '').replace(/^район\s+/iu,''));
        const name = names.get(candidate);
        if (!name || page.confidence < 80) ambiguousPickup=true;
        else areas.add(name);
      }
    }
    return {gross:unique(gross),distance:unique(distance),district:ambiguousPickup?null:unique(areas),
      grossConflict:gross.size>1,distanceConflict:distance.size>1};
  }
  return {parse};
});
