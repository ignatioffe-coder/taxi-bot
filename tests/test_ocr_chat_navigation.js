const fs=require('node:fs');const vm=require('node:vm');const assert=require('node:assert/strict');const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../static/app.js'),'utf8');
const block=source.slice(source.indexOf('  async function refreshOcrEntry()'),source.indexOf('  function fitCoefficientMapToViewport()'));
let clicked,closed=0,assigned,consent={version:null,accepted:false};
const button={disabled:true,addEventListener:(name,fn)=>{clicked=fn;}};const status={textContent:''};
const state={$:(id)=>id==='order-open-chat'?button:status,api:async()=>({json:async()=>({ocr:consent})}),tg:{openTelegramLink:(link)=>{assigned=link;},close:()=>{closed++;}},hasTelegramAuth:true,window:{location:{assign:(link)=>{assigned=link;}}}};
vm.createContext(state);vm.runInContext(block,state);
(async()=>{for(const c of [{version:null,accepted:false},{version:'v1',accepted:false},{version:'v1',accepted:true}]){consent=c;await state.refreshOcrEntry();assert.equal(button.disabled,false);}
state.clicked;clicked();assert.equal(assigned,'https://t.me/taxi_forecast_msk_bot');state.tg.openTelegramLink=()=>{throw Error('older client')};clicked();assert.equal(closed,1);state.tg=null;state.hasTelegramAuth=false;assigned=null;clicked();assert.equal(assigned,'https://t.me/taxi_forecast_msk_bot');state.api=async()=>{throw Error('offline')};await state.refreshOcrEntry();assert.equal(button.disabled,false);assert.match(status.textContent,/Не удалось/);console.log('OCR chat navigation works independently of consent');})().catch(err=>{console.error(err);process.exitCode=1;});
