const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../static/local-ocr-bridge.js'),'utf8');
function fixture(id,ok=true){
  class Element{
    constructor(){this.children=[];this.handlers={};this.style={};this.hidden=false;this.value='';this.textContent='';this.classList={contains:()=>true};}
    setAttribute(){} scrollIntoView(){this.scrolled=true;} append(...children){this.children.push(...children);} before(el){this.panel=el;} replaceChildren(...children){this.children=children;}
    addEventListener(event,handler){this.handlers[event]=handler;} dispatchEvent(e){this.handlers[e.type]?.(e);} remove(){this.removed=true;}
    click(){this.handlers.click?.();}
  }
  const nodes=Object.fromEntries(['order-editor-title','view-order','order-editor','order-gross','order-distance','order-open-chat'].map(id=>[id,new Element()]));
  nodes['order-editor-title'].textContent='Записать заказ вручную';
  const calls=[];
  const base='/static/local-ocr-v3/';
  const site='https://example.test';
  const iframeDoc={location:{origin:site,pathname:base+'index.html'}, getElementById(id){return {
    read:{disabled:false},gross:{value:'540.5',valueAsNumber:540.5},distance:{value:'4.2',valueAsNumber:4.2},district:{value:'Таганский'},image:{value:'PRIVATE IMAGE'},ocr_text:{value:'PRIVATE TEXT'}
  }[id]}};
  const context={window:{Telegram:{WebApp:{initData:new URLSearchParams({user:JSON.stringify({id})}).toString()}},addEventListener(){}},URLSearchParams,location:{origin:site},document:{getElementById:id=>nodes[id],createElement:tag=>{const el=new Element();if(tag==='iframe')el.contentDocument=iframeDoc;return el;}},Event:class{constructor(type){this.type=type;}},MutationObserver:class{observe(){}},fetch:async(url,options)=>{calls.push({url,method:options?.method||'GET',body:options?.body});return {ok,json:async()=>url.endsWith('districts.json')?['Таганский']:{onboarding_complete:true}};}};
  vm.createContext(context);vm.runInContext(source,context);return {nodes,calls,iframeDoc};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  const other=fixture(1234);await tick();assert.equal(other.nodes['order-editor'].panel.hidden,false);assert.equal(other.nodes['order-open-chat'].panel.hidden,false);
  const denied=fixture(7925732814,false);await tick();assert.equal(denied.nodes['order-editor'].panel.hidden,true);
  const admin=fixture(7925732814);await tick();const panel=admin.nodes['order-editor'].panel;assert.equal(panel.hidden,false);
  const [open,box,apply,note]=panel.children;const cardEntry=admin.nodes['order-open-chat'].panel;assert.equal(cardEntry.hidden,false);cardEntry.click();assert.equal(box.hidden,false);assert.equal(panel.scrolled,true);
  apply.click();assert.equal(admin.nodes['order-gross'].value,'540.5');assert.equal(admin.nodes['order-distance'].value,'4.2');assert.match(note.textContent,/Таганский.*не сохраняется/);assert.equal(box.hidden,true);
  assert.deepEqual(admin.calls.map(x=>[x.url,x.method]),[['/api/profile','GET'],['/static/local-ocr-v3/index.html','HEAD'],['/static/local-ocr-preview/districts.json','GET'],['/static/local-ocr-preview/tesseract.js','HEAD']]);assert(admin.calls.every(x=>x.body===undefined));
  open.click();admin.nodes['order-editor-title'].textContent='Исправить заказ';apply.click();assert.equal(box.hidden,false);
  console.log('Private local OCR bridge: all authenticated profiles, manual-only fields, no image/text requests passed');
})().catch(err=>{console.error(err);process.exitCode=1;});
