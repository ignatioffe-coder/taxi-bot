"use strict";

const byId=id=>document.getElementById(id);
const status=byId('status'), district=byId('district');
const base=new URL('../local-ocr-preview/',location.href);
const districts=fetch(new URL('districts.json',base)).then(r=>r.ok?r.json():[]).catch(()=>[]);
districts.then(names=>{if(Array.isArray(names))names.forEach(name=>district.add(new Option(name,name)));});
let run;
function cleanup(current, text) {
  if(run!==current)return;
  clearTimeout(current.timeout);
  current.cancelled=true;
  if(current.worker)void current.worker.terminate().catch(()=>{});
  if(text)status.textContent=text;
  byId('cancel').disabled=true;byId('read').disabled=false;
  run=null;
}
byId('cancel').onclick=()=>run&&cleanup(run,'Отменено. Можно выбрать снимки снова.');
window.addEventListener('pagehide',()=>run&&cleanup(run));
async function loadImage(file) {
  // WKWebView versions without createImageBitmap use a local blob URL.
  const url=URL.createObjectURL(file);
  try{
    const img=new Image();
    await new Promise((resolve,reject)=>{img.onload=resolve;img.onerror=reject;img.src=url;});
    if(!img.naturalWidth||!img.naturalHeight||img.naturalWidth*img.naturalHeight>12000000)throw Error('dimensions');
    const scale=Math.min(1,2700/Math.max(img.naturalWidth,img.naturalHeight));
    const canvas=document.createElement('canvas');
    canvas.width=Math.max(1,Math.round(img.naturalWidth*scale));
    canvas.height=Math.max(1,Math.round(img.naturalHeight*scale));
    const ctx=canvas.getContext('2d',{alpha:false});
    ctx.fillStyle='#fff';ctx.fillRect(0,0,canvas.width,canvas.height);ctx.drawImage(img,0,0,canvas.width,canvas.height);
    return canvas;
  }finally{URL.revokeObjectURL(url);}
}
byId('read').onclick=async()=>{
  if(run)return;
  const files=[...byId('files').files];
  if(!files.length||files.length>2||files.some(f=>!['image/png','image/jpeg'].includes(f.type)||f.size>8*1024*1024)){
    status.textContent='Выбери один или два PNG/JPEG до 8 МБ каждый.';return;
  }
  const current={cancelled:false,worker:null,index:0};
  run=current;
  current.timeout=setTimeout(()=>cleanup(current,'Распознавание заняло слишком много времени. Попробуй один снимок или заполни поля.'),120000);
  byId('read').disabled=true;byId('cancel').disabled=false;
  byId('gross').value='';byId('distance').value='';district.value='';
  status.textContent='Загружаем движок распознавания…';
  try{
    const worker=await Tesseract.createWorker(['rus','eng'],1,{
      workerPath:new URL('worker.min.js',base).href,corePath:new URL('tesseract-core-lstm.wasm.js',base).href,
      langPath:base.href.replace(/\/$/,''),gzip:true,workerBlobURL:false,cacheMethod:'none',
      logger:m=>{if(run===current&&m.status==='recognizing text')status.textContent='Снимок '+(current.index+1)+' из '+files.length+': '+Math.round(m.progress*100)+'%';}
    });
    current.worker=worker;
    if(current.cancelled){await worker.terminate();return;}
    const pages=[];
    for(const [index,file] of files.entries()){
      current.index=index;status.textContent='Распознаём снимок '+(index+1)+' из '+files.length+'…';
      const canvas=await loadImage(file);
      if(current.cancelled)return;
      try{
        await worker.setParameters({tessedit_pageseg_mode:'6'});
        const {data}=await worker.recognize(canvas);
        if(current.cancelled)return;
        let page={confidence:data.confidence,lines:data.text.split(/\r?\n/u)};
        const first=MoventaLocalOCR.parse([page]);
        // Alternate layout for sparse order details. Do not select a conflicting amount.
        if(first.gross===null||first.distance===null){
          await worker.setParameters({tessedit_pageseg_mode:'11'});
          const second=await worker.recognize(canvas);
          if(current.cancelled)return;
          pages.push(page,{confidence:second.data.confidence,lines:second.data.text.split(/\r?\n/u)});
        }else pages.push(page);
      }finally{canvas.width=1;canvas.height=1;}
    }
    const names=await districts;
    if(current.cancelled)return;
    const result=MoventaLocalOCR.parse(pages,Array.isArray(names)?names:[]);
    byId('gross').value=result.gross??'';byId('distance').value=result.distance??'';
    const found=[result.gross!==null?'оплата':null,result.distance!==null?'расстояние':null].filter(Boolean);
    const messages=[found.length?'Распознано: '+found.join(', ')+'. Проверь цифры.':'Не удалось уверенно извлечь сумму и расстояние. Можно исправить поля или выбрать другие снимки.'];
    if(result.grossConflict||result.distanceConflict)messages.push('Найдены разные значения; конфликтующие поля оставлены пустыми.');
    if(result.district)messages.push('Предложен район забора: '+result.district+'. Подтверди его в списке.');
    else messages.push('Район забора не определён, можно выбрать вручную.');
    status.textContent=messages.join(' ');
  }catch{if(!current.cancelled)status.textContent='Снимок не распознан. Попробуй ещё раз или заполни поля.';}
  finally{cleanup(current);}
};
