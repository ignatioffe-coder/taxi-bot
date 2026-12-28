/* Local OCR for every authenticated profile. No image, OCR text, or recipient data enters the app. */
(() => {
  'use strict';
  const tg = window.Telegram?.WebApp;
  const initData = tg?.initData;
  if (!initData) return;
  const BASE = '/static/local-ocr-v3/';
  const ASSETS = '/static/local-ocr-preview/';
  const byId = id => document.getElementById(id);
  const title = byId('order-editor-title');
  const view = byId('view-order');
  const form = byId('order-editor');
  if (!title || !view || !form) return;
  const isManual = () => view.classList.contains('active') && title.textContent.trim() === 'Записать заказ вручную';
  let frame = null;
  let generation = 0;
  const panel = document.createElement('section');
  panel.id = 'local-ocr-beta';
  panel.hidden = true;
  panel.setAttribute('aria-label','Распознавание на телефоне');
  panel.style.cssText = 'display:grid;gap:8px;margin:12px 0';
  const open = document.createElement('button');
  open.type = 'button'; open.className = 'secondary'; open.textContent = 'Распознать скриншоты на телефоне';
  const frameBox = document.createElement('div'); frameBox.hidden = true;
  const apply = document.createElement('button');
  apply.type = 'button'; apply.className = 'primary-button'; apply.textContent = 'Перенести поля в заказ'; apply.hidden = true;
  const note = document.createElement('p'); note.className='muted'; note.setAttribute('role','status');
  panel.append(open,frameBox,apply,note);
  form.before(panel);
  // Place the primary entry next to the legacy chat navigation too.
  const chat = byId('order-open-chat');
  const cardEntry = document.createElement('button');
  cardEntry.type = 'button'; cardEntry.className = 'action'; cardEntry.hidden = true;
  cardEntry.id = 'order-local-ocr-entry'; cardEntry.textContent = 'Распознать скриншоты на телефоне';
  if (chat) chat.before(cardEntry);
  cardEntry.addEventListener('click', () => {
    if (!isManual() || !catalog) return;
    if (!frame) open.click();
    panel.scrollIntoView({block:'start'});
  });

  function close(clear = true) {
    generation++;
    if (frame) { frame.remove(); frame = null; }
    frameBox.hidden = true; apply.hidden = true;
    open.textContent = 'Распознать скриншоты на телефоне';
    if (clear) note.textContent = '';
  }
  let catalog;
  let requested = new URLSearchParams(location.search || '').get('local_ocr') === '1';
  async function ready() {
    try {
      // Validate the actual signed Telegram session using the existing read-only API.
      const profile = await fetch('/api/profile',{headers:{'X-Telegram-Init-Data':initData},cache:'no-store'});
      if (!profile.ok || !(await profile.json()).onboarding_complete) return;
      const [asset, districts, engine] = await Promise.all([
        fetch(BASE+'index.html',{method:'HEAD',cache:'no-store'}),
        fetch(ASSETS+'districts.json',{cache:'no-store'}),
        fetch(ASSETS+'tesseract.js',{method:'HEAD',cache:'no-store'}),
      ]);
      if (!asset.ok || !districts.ok || !engine.ok) return;
      catalog = await districts.json();
      if (!Array.isArray(catalog)) return;
      const refresh = () => { panel.hidden = !isManual(); cardEntry.hidden = panel.hidden; if (panel.hidden) close(); else if (requested) { requested=false; open.click(); panel.scrollIntoView({block:'start'}); } };
      new MutationObserver(refresh).observe(view,{attributes:true,attributeFilter:['class']});
      new MutationObserver(refresh).observe(title,{childList:true,subtree:true,characterData:true});
      refresh();
      form.addEventListener('reset',()=>close());
      window.addEventListener('pagehide',()=>close());
    } catch { panel.hidden = true; }
  }
  open.addEventListener('click',()=>{
    if (!isManual() || !catalog) return;
    if (frame) { close(); return; }
    generation++;
    frame=document.createElement('iframe');
    frame.title='Распознавание на телефоне'; frame.src=BASE+'index.html';
    frame.referrerPolicy='no-referrer';
    frame.style.cssText='width:100%;height:620px;border:0;border-radius:12px';
    frameBox.replaceChildren(frame);frameBox.hidden=false;apply.hidden=false;
    open.textContent='Закрыть распознавание';
    note.textContent='Фото не отправляются. Сначала проверь цифры и выбери район забора.';
  });
  apply.addEventListener('click',()=>{
    if (!isManual() || !frame || apply.hidden) return;
    const source=frame, current=generation;
    try {
      const doc=source.contentDocument;
      if (!doc || doc.location.origin!==location.origin || doc.location.pathname!==BASE+'index.html') return;
      if (doc.getElementById('read')?.disabled) {note.textContent='Дождись завершения распознавания.';return;}
      const readNumber = id => {
        const el=doc.getElementById(id);
        return el && el.value!=='' ? el.valueAsNumber : null;
      };
      const gross=readNumber('gross'), distance=readNumber('distance');
      const district=doc.getElementById('district')?.value;
      if (source!==frame || current!==generation) return;
      const validGross=Number.isFinite(gross)&&gross>0&&gross<=100000;
      const validDistance=Number.isFinite(distance)&&distance>=0&&distance<=500;
      if (!validGross && !validDistance) {note.textContent='Не распознаны допустимые сумма или расстояние. Проверь поля.';return;}
      for (const [valid,id,value] of [[validGross,'order-gross',gross],[validDistance,'order-distance',distance]]) {
        if (valid) {const field=byId(id);field.value=String(value);field.dispatchEvent(new Event('input',{bubbles:true}));}
      }
      const districtNote=catalog.includes(district) ? ` Район забора: ${district} (справочно, не сохраняется в ручном заказе).` : '';
      close(false);
      note.textContent='Поля перенесены. Проверь сумму, расходы, дату и подтверди выполненный заказ вручную.'+districtNote;
    } catch { note.textContent='Распознавание пока недоступно. Можно заполнить форму вручную.'; }
  });
  void ready();
})();
