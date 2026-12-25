function render(){
 geometry=null;pointIndex=null;
 document.querySelectorAll('.menu a').forEach(a=>a.classList.toggle('active',a.hash==='#'+tab));
 strip();({market,compare,history:historyPage,quality:auditPage})[tab]();
 document.title=(tab==='market'?active.name+'('+active.code+')':{compare:'走势对比',quality:'数据核对',history:'历史行情'}[tab])+' · MS 量化'
}
function route(){
 const hash=location.hash.slice(1);tab=['market','history','quality','compare'].includes(hash)?hash:'market';pageNo=0;render();window.scrollTo(0,0)
}
function go(t){if(location.hash==='#'+t)route();else location.hash=t}
function selectTicker(t){
 active=find(t);qualityAsset=active.id;adjusted=false;filterStart='';filterEnd=Q.asof;watch='all';go('market')
}
function pop(title,html){
 $('mt').textContent=title;$('content').innerHTML=html;$('modal').showModal()
}
function proof(r){
 const feed=DB.feeds[r[11]];
 pop(active.name+'　'+r[0],'<p>采用 '+source(r[11])+'，采集于 '+feed[1].slice(0,19).replace('T',' ')+'。</p><p>四价相符　'+labelSources(r[12])+'</p><p>有不同报价　'+(labelSources(r[13])||'无')+'</p><p>价格按开、高、低、收顺序显示。</p><code>'+r.slice(1,5).join(' / ')+'</code><button class="text" data-do="quality">前往数据核对 ›</button>')
}
function csv(){
 let name,rows;
 if(tab==='compare'){
  name='走势对比_'+dates[0]+'_'+dates.at(-1);rows=[['日期',...multi.map(m=>m.a.name+'区间涨跌率')],...dates.map((d,i)=>[d,...multi.map(m=>m.values[i])])]
 }else{
  const items=tab==='history'?filtered().reverse():active.bars;
  if(items.length===0){pop('导出行情','当前日期范围内没有可导出的交易日。');return}
  name=active.code+'_'+items[0][0]+'_'+items.at(-1)[0];
  rows=[['交易代码','名称','日期','开盘','最高','最低','收盘','成交量（股或份）','成交额（元）','每份分红','份额倍数','单期回报（小数）','累计净值（首日为1）','价格来源','四价相符来源','不同来源'],...items.map(r=>[active.id,active.name,...r.slice(0,11),source(r[11]),labelSources(r[12]),labelSources(r[13])])]
 }
 const text=rows.map(r=>r.map(v=>'"'+String(v??'').replaceAll('"','""')+'"').join(',')).join('\r\n');
 const url=URL.createObjectURL(new Blob(['\ufeff'+text],{type:'text/csv;charset=utf-8'}));
 const a=document.createElement('a');a.href=url;a.download='MS_'+name+'.csv';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000)
}
const cmd={
 help:()=>pop('更新收盘行情','<p>本页使用本机快照，未接入实时行情。北京时间 18 时以后纳入当日日线。</p><p>在 MS 项目目录双击 <b>更新行情.cmd</b>，或在该目录执行</p><code>python -X utf8 -m ms.quotes refresh</code><p>核对通过后可重新打开页面。来源不足会保留上一次已核验的数据。<button class="text" data-do="quality">查看采集状态 ›</button></p>'),
 trace:()=>proof(today(active)),quality:()=>{$('modal').close();qualityAsset=active.id;inspectMode='dispute';go('quality')},
 download:csv,reset:()=>{filterStart='';filterEnd=Q.asof;pageNo=0;historyPage()},
 month:()=>{filterStart=active.bars.at(-30)[0];filterEnd=Q.asof;pageNo=0;historyPage()},
 indices:()=>{compareSet=new Set(A.filter(a=>!a.fund).map(a=>a.id));compare()},
 funds:()=>{compareSet=new Set(A.filter(a=>a.fund).map(a=>a.id));compare()},
 pair:()=>{compareSet=new Set([active.id,active.peer]);go('compare')},
 left:()=>shift(1),right:()=>shift(-1),zoomIn:()=>zoom(.7),zoomOut:()=>zoom(1.45),
 first:()=>changePage(0),prev:()=>changePage(pageNo-1),next:()=>changePage(pageNo+1)
};
function changePage(next){
 pageNo=Math.max(0,next);
 if(tab==='quality'){auditPage();$('auditDetails').scrollIntoView({block:'start'})}
 else{historyPage();$('screen').scrollIntoView({block:'start'})}
}
function shift(direction){
 offset=Math.min(Math.max(0,chartRows.length-viewCount),Math.max(0,offset+direction*Math.ceil(viewCount/3)));
 resizeChart()
}
function zoom(k){
 viewCount=Math.min(chartRows.length,Math.max(k<1?2:3,Math.round(viewCount*k)));
 offset=Math.min(chartRows.length-viewCount,offset);
 document.querySelectorAll('[data-span]').forEach(b=>{b.classList.remove('on');b.setAttribute('aria-pressed',false)});
 resizeChart()
}
document.addEventListener('click',e=>{
 if(!e.target.closest('.finder')||e.target.closest('[data-ticker]'))$('results').hidden=true;
 const el=e.target.closest('button, [data-ticker]');if(!el||el.disabled)return;const x=el.dataset;
 if(x.ticker){selectTicker(x.ticker);$('search').value=''}
 else if(x.watch){watch=x.watch;watchlist()}
 else if(x.sort){ascending=sortBy===+x.sort?!ascending:false;sortBy=+x.sort;watchlist()}
 else if(x.period){period=x.period;market()}
 else if(x.span){span=+x.span;market()}
 else if(x.window){windowSize=+x.window;compare()}
 else if(x.indicator){indicator=x.indicator;document.querySelectorAll('#ind button').forEach(b=>{b.classList.toggle('on',b===el);b.setAttribute('aria-pressed',b===el)});resizeChart()}
 else if(x.ma!==undefined){const n=+x.ma;hiddenMA.has(n)?hiddenMA.delete(n):hiddenMA.add(n);resizeChart()}
 else if(x.mode){inspectMode=x.mode;pageNo=0;auditPage()}
 else if(x.audit){qualityAsset=x.audit;pageNo=0;auditPage();$('auditDetails').scrollIntoView({block:'start'})}
 else if(x.proof)proof(active.bars.find(b=>b[0]===x.proof));
 else if(x.do)cmd[x.do]()
});
document.addEventListener('change',e=>{
 const el=e.target;
 if(el.id==='adjustment'){adjusted=el.value==='1';market()}
 else if(el.id==='security'){active=find(el.value);qualityAsset=active.id;adjusted=false;filterStart='';filterEnd=Q.asof;pageNo=0;render()}
 else if(el.id==='audit'){qualityAsset=el.value;pageNo=0;auditPage()}
 else if(el.id==='start'||el.id==='end'){
  filterStart=$('start').value;filterEnd=$('end').value||Q.asof;pageNo=0;historyPage()
 }else if(el.type==='checkbox'){
  el.checked?compareSet.add(el.value):compareSet.delete(el.value);
  if(compareSet.size===0)compareSet.add(el.value);compare()
 }
});
let matches=[],sel=0;
function search(){
 const v=$('search').value.trim().toLowerCase().replaceAll(' ','');
 matches=A.filter((a,i)=>(a.id+' '+a.name.toLowerCase()+' '+py[i]).includes(v));
 sel=0;$('results').hidden=false;
 $('results').innerHTML=matches.map((a,i)=>'<button type="button" data-ticker="'+a.id+'" class="'+(!i?'current':'')+'"><b>'+a.code+'</b>'+a.name+'</button>').join('')||'<p>未找到已接入的证券</p>'
}
$('search').oninput=search;$('search').onfocus=search;
$('search').onkeydown=e=>{
 if(e.key==='Escape')$('results').hidden=true;
 if(['ArrowUp','ArrowDown'].includes(e.key)&&matches.length){
  e.preventDefault();sel=(sel+(e.key==='ArrowUp'?-1:1)+matches.length)%matches.length;
  [...$('results').children].forEach((b,i)=>{b.classList.toggle('current',sel===i);if(sel===i)b.scrollIntoView({block:'nearest'})})
 }
};
$('lookup').onsubmit=e=>{e.preventDefault();if($('results').hidden)search();if(matches.length){selectTicker(matches[sel].id);$('results').hidden=true;$('search').value='';$('search').blur()}};
$('dismiss').onclick=()=>$('modal').close();
$('dateStamp').textContent='收盘行情　'+Q.asof+'　周'+'日一二三四五六'[new Date(Q.asof+'T00:00Z').getUTCDay()];
$('foot').textContent='批次 '+Q.batch+'　·　'+A.length+' 个标的　·　'+count(A.reduce((n,a)=>n+a.bars.length,0))+' 条日线';
let pending;
window.addEventListener('resize',()=>{cancelAnimationFrame(pending);pending=requestAnimationFrame(resizeChart)});
window.addEventListener('hashchange',route);route();
