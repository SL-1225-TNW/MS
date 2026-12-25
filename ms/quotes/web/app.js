const $=id=>document.getElementById(id), Q=DB.q, A=DB.assets, find=id=>A.find(a=>a.id===id);
const num=(n,p=2)=>n==null||!isFinite(n)?'—':(Math.sign(n)*Math.round(Math.abs(n)*10**p+1e-8)/10**p).toFixed(p);
const digits=a=>a.fund?3:2,price=(n,a=active)=>num(n,digits(a));
const tone=n=>n==null?'flat':n>0?'up':n<0?'down':'flat', sign=n=>n>0?'+':'';
const pct=n=>n==null?'—':sign(n)+num(n*100)+'%', count=n=>n.toLocaleString('en-US');
const compact=n=>n>=1e8?num(n/1e8)+'亿':num(n/1e4)+'万';
const lots=n=>n>=1e10?num(n/1e10)+'亿手':num(n/1e6)+'万手';
const short=a=>a.fund?a.name.split('ETF')[0]+'ETF':a.name;
const colored=(value,cls)=>'<span class="'+tone(cls)+'">'+value+'</span>';
const line=(name,value)=>'<div><span>'+name+'</span><b>'+value+'</b></div>';
const names={sse:'上交所',szse:'深交所',daily:'深交所日表',csi:'中证指数',sohu:'搜狐',sina:'新浪',closing:'新浪收盘',qq:'腾讯'};
const hosts={'finance.sina.com.cn':'新浪历史行情','hq.sinajs.cn':'新浪收盘快照','q.stock.sohu.com':'搜狐证券','web.ifzq.gtimg.cn':'腾讯行情','www.csindex.com.cn':'中证指数','www.szse.cn':'深交所','yunhq.sse.com.cn':'上交所','fund.eastmoney.com':'天天基金净值','fundf10.eastmoney.com':'天天基金分红'};
const source=k=>names[k.split('_').at(-1).replace(/[0-9-]/g,'')]||k;
const labelSources=k=>k.split(',').filter(Boolean).map(source).join('、');
const py=['hs300 hs','zz500 zz','cyb cybz','kc50 kc','sz50 sz','hs300etf h tbr htbr','zz500etf nf','cybetf yfd','kc50etf hx','sz50etf hx'];
let active=A[0],tab='market',period='day',span=125,offset=0,viewCount=125,adjusted=false,indicator='amt',watch='all';
let chartRows=[],multi=[],dates=[],compareSet=new Set([A[0].id,A[1].id,A[2].id,A[3].id]),windowSize=250;
let filterStart='',filterEnd=Q.asof,pageNo=0,inspectMode='dispute',qualityAsset=A[0].id,sortBy=-1,ascending=false;
const tag=(type,val,name,checked)=>'<button class="'+(checked?'on':'')+'" aria-pressed="'+checked+'" data-'+type+'="'+val+'">'+name+'</button>';
const ranges=(type,selected)=>'<div class="ranges">'+[[22,'1月'],[63,'3月'],[125,'半年'],[250,'1年'],[750,'3年'],[99999,'全部']].map(([v,n])=>tag(type,v,n,v===selected)).join('')+'</div>';
function since(end,range){
 if(range===99999)return '0000-01-01';
 const [year,month,day]=end.split('-').map(Number),months={22:1,63:3,125:6,250:12,750:36}[range];
 const d=new Date(Date.UTC(year,month-1-months,1));
 const last=new Date(Date.UTC(d.getUTCFullYear(),d.getUTCMonth()+1,0)).getUTCDate();
 d.setUTCDate(Math.min(day,last));return d.toISOString().slice(0,10)
}
const symbol=a=>'<button class="link" data-ticker="'+a.id+'">'+short(a)+'</button>';
const assetOptions=a=>A.map(o=>'<option value="'+o.id+'" '+(o===a?'selected':'')+'>'+o.code+'　'+o.name+'</option>').join('');
const th=x=>'<th>'+x+'</th>',td=x=>'<td>'+x+'</td>',tr=(cells,attrs='')=>'<tr '+attrs+'>'+cells.map(td).join('')+'</tr>';
const table=(columns,body)=>'<div class="scroll"><table><thead><tr>'+columns.map(th).join('')+'</tr></thead><tbody>'+body+'</tbody></table></div>';
const chartBox='<div class="chartbox"><canvas id="mainChart" role="img" aria-label="行情图表，可用左右键选择日期" tabindex="0"></canvas><canvas id="cross" aria-hidden="true"></canvas><div id="detail" hidden></div></div>';
const today=a=>a.bars.at(-1),gain=(a,n)=>{const p=a.bars.at(-n-1);return p?today(a)[10]/p[10]-1:null};
const pair=a=>find(a.peer);
function spark(a){
 const vals=a.bars.slice(-25).map(b=>b[4]),min=Math.min(...vals),max=Math.max(...vals);
 const d=vals.map((v,i)=>(i?'L':'M')+(i*3.5)+' '+(33-29*(v-min)/(max-min||1))).join(' ');
 const col=today(a)[9]<0?green:red;
 return '<svg viewBox="0 0 84 37" preserveAspectRatio="none" aria-hidden="true"><path fill="'+col+'" fill-opacity=".07" d="'+d+'L84 37 L0 37Z"/><path stroke="'+col+'" stroke-width="1.3" fill="none" vector-effect="non-scaling-stroke" d="'+d+'"/></svg>'
}
function strip(){
 $('strip').innerHTML=A.filter(a=>!a.fund).map(a=>{
 const b=today(a);return '<button title="'+a.name+' · 近25个交易日收盘走势" data-ticker="'+a.id+'" class="ticker '+([active.id,active.peer].includes(a.id)?'current':'')+'"><span class="line"><b>'+a.name+'</b><small>'+a.code+'</small></span><span class="price '+tone(b[9])+'"><strong>'+price(b[4],a)+'</strong>'+pct(b[9])+'</span>'+spark(a)+'</button>'
 }).join('')
}
function quote(){
 const a=active,b=today(a),prev=a.bars.at(-2)[4],ref=(prev-b[7])/b[8],diff=Number(price(b[4]))-Number(price(ref));
 const val=n=>colored(price(n),n-ref);
 return '<div class="quote"><div><div class="headline"><h1>'+a.name+'</h1><span class="badge">'+(a.fund?'场内 ETF':'指数')+'</span></div><div class="qsub sub">'+a.code+'<button class="link" data-ticker="'+a.peer+'">'+(a.fund?'跟踪指数':'关联 ETF')+' '+pair(a).code+' ›</button></div></div>'+
 '<div class="price '+tone(diff)+'"><strong>'+price(b[4])+'</strong><span>'+sign(diff)+price(diff)+'<br>'+pct(b[4]/ref-1)+'</span></div><div class="facts">'+
 line('今开',val(b[1]))+line('最高',val(b[2]))+line('成交量',lots(b[5]))+line('振幅',num((b[2]-b[3])/ref*100)+'%')+
 line(b[7]||b[8]!==1?'除权参考':'昨收',price(ref))+line('最低',val(b[3]))+line('成交额',compact(b[6]))+line('交易日',b[0].slice(5))+'</div></div>'
}
function watchlist(){
 let items=A.filter(a=>watch==='all'||(watch==='fund')===a.fund);
 if(sortBy>=0)items.sort((a,b)=>(today(a)[sortBy]-today(b)[sortBy])*(ascending?1:-1));
 const sort=(k,v)=>'<button data-sort="'+k+'">'+v+(sortBy===k?(ascending?' ↑':' ↓'):' ↕')+'</button>';
 $('watch').innerHTML='<div class="bar"><h2>行情列表</h2><div class="tags">'+[['all','全部'],['index','指数'],['fund','ETF']].map(([k,v])=>tag('watch',k,v,watch===k)).join('')+'</div></div>'+
 table(['名称 / 代码',sort(4,'收盘'),sort(9,'涨跌幅')],items.map(a=>{
 const b=today(a);return tr(['<span class="code">'+a.code+'</span>'+symbol(a),colored(price(b[4],a),b[9]),colored(pct(b[9]),b[9])],
 'data-ticker="'+a.id+'" class="pick '+(a===active?'selected':'')+'"')
 }).join(''))+'<div class="watchfoot">行情日期 '+Q.asof+'　·　收盘后日线<br>来源　'+source(today(active)[11])+'　<button class="text" data-do="trace">查看报价核对 ›</button></div>'
}
function market(){
 chartRows=series(active,period,adjusted&&active.fund);offset=0;
 const cutoff=since(Q.asof,span);
 viewCount=chartRows.filter(x=>x.day>=cutoff).length;
 $('screen').innerHTML=quote()+'<div class="work"><section class="panel"><div class="toolbar"><div class="tabs">'+
 [['day','日K'],['week','周K'],['month','月K'],['line','收盘线']].map(([v,n])=>tag('period',v,n,period===v)).join('')+'</div>'+
 (active.fund?'<select id="adjustment" aria-label="价格口径"><option value="0">不复权</option><option value="1" '+(adjusted?'selected':'')+'>含息复权</option></select>':'')+ranges('span',span)+'</div>'+
 '<div id="legend" class="legend"></div>'+chartBox+
 '<div class="bottom"><div id="ind" class="tags">'+[['amt','成交额'],['vol','成交量'],['macd','MACD']].map(([k,v])=>tag('indicator',k,v,indicator===k)).join('')+'</div><small id="spanText"></small><div class="tools">'+
 [['left','←','向前平移'],['right','→','向后平移'],['zoomIn','＋','放大'],['zoomOut','−','缩小']].map(([k,v,h])=>'<button id="'+k+'" data-do="'+k+'" title="'+h+'" aria-label="'+h+'">'+v+'</button>').join('')+'</div></section>'+
 '<aside id="watch" class="panel watch"></aside></div><section class="panel spaced"><div class="bar"><h2>阶段表现</h2><div class="flex" style="gap:16px"><button class="text" data-do="pair">对比指数与 ETF ›</button><a href="#history">历史行情 ›</a></div></div>'+
 table(['标的','交易代码','收盘价','近 5 日','近 20 日','近 60 日','近 250 日','成交额','数据起点'],[active,pair(active)].map(a=>tr([symbol(a),a.code,price(today(a)[4],a),...[5,20,60,250].map(n=>colored(pct(gain(a,n)),gain(a,n))),compact(today(a)[6]),a.bars[0][0]])).join(''))+
 '<p class="note">阶段表现按各自交易日计算。指数用价格变化，ETF 计入历史分红和份额折算。'+(active.fund?(adjusted?'含息复权图以末日收盘价为基准。':'不复权 K 线保留分红和折算造成的原始价格跳变。'):'小图为近 25 个交易日收盘走势。')+'　<button class="text" data-do="download">导出当前标的 CSV</button></p></section>';
 watchlist();bindChart()
}
function compare(){
 const selected=A.filter(a=>compareSet.has(a.id)),first=selected.map(a=>a.bars[0][0]).sort().at(-1);
 const cutoff=since(Q.asof,windowSize);
 const gridDates=[...new Set(selected.flatMap(a=>a.bars.filter(b=>b[0]>=first&&b[0]>=cutoff).map(b=>b[0])))].sort();
 const grids=selected.map(a=>new Map(a.bars.map(b=>[b[0],b[10]])));
 dates=gridDates.slice(gridDates.findIndex(day=>grids.every(m=>m.has(day))));
 multi=selected.map((a,i)=>{const g=grids[i];return {a,color:palette[A.indexOf(a)],values:dates.map(d=>g.has(d)?g.get(d)/g.get(dates[0])-1:null)}});
 $('screen').innerHTML='<section class="panel compare"><div class="bar"><h2>区间涨跌对比</h2>'+ranges('window',windowSize)+'</div>'+
 '<div class="check">'+A.map((a,i)=>'<label><input type="checkbox" value="'+a.id+'" '+(compareSet.has(a.id)?'checked':'')+(compareSet.size===1&&compareSet.has(a.id)?' disabled':'')+'><i class="dot" style="color:'+palette[i]+'"></i>'+short(a)+'</label>').join('')+'</div>'+
 '<div class="bar"><small>'+dates[0]+' 至 '+dates.at(-1)+'　首个共同交易日归零</small><div class="tags"><button data-do="indices">全部指数</button><button data-do="funds">全部 ETF</button><button data-do="pair">当前配对</button></div></div>'+chartBox+
 '<div class="note">指数为价格指数；ETF 使用含分红、折算的收盘总回报，假设分红再投资。未扣交易成本。比较区间取已选标的共同起点，停牌不补价。</div></section>'+
 '<section class="panel spaced"><div class="bar"><h2>区间统计</h2><button class="text" data-do="download">导出对比 CSV</button></div>'+table(['标的','代码','口径','区间涨跌','区间最大回撤','有效日数','期末收盘'],multi.map(({a,values:v,color})=>{
 let peak=1,draw=0;for(const x of v){if(x===null)continue;peak=Math.max(peak,1+x);draw=Math.min(draw,(1+x)/peak-1)}
 return tr(['<i class="dot" style="color:'+color+'"></i> '+symbol(a),a.code,a.fund?'含息':'价格',colored(pct(v.at(-1)),v.at(-1)),colored(pct(draw),draw),count(v.filter(x=>x!==null).length),price(today(a)[4],a)])
 }).join(''))+'</section>';bindChart()
}
const pages=(n,total)=>'<div class="pager">共 '+count(total)+' 条　'+(total?pageNo+1:0)+' / '+Math.ceil(total/n)+' 页 <button data-do="first" '+(!pageNo?'disabled':'')+'>首页</button><button data-do="prev" '+(!pageNo?'disabled':'')+'>上一页</button><button data-do="next" '+((pageNo+1)*n>=total?'disabled':'')+'>下一页</button></div>';
function filtered(){return active.bars.filter(r=>r[0]>=(filterStart||'')&&r[0]<=filterEnd).reverse()}
function historyPage(){
 const rows=filtered(),n=25;
 $('screen').innerHTML='<section class="panel"><div class="bar"><h2>历史行情</h2><button data-do="download" class="text">导出所选区间 CSV</button></div><div class="filter">'+
 '<select aria-label="历史标的" id="security">'+assetOptions(active)+'</select><label>从 <input type="date" id="start" min="'+active.bars[0][0]+'" max="'+Q.asof+'" value="'+(filterStart||active.bars[0][0])+'"></label><label>至 <input type="date" id="end" max="'+Q.asof+'" value="'+filterEnd+'"></label><button class="plain" data-do="reset">重置</button><button class="plain" data-do="month">近 30 个交易日</button></div>'+
 table(['日期','开盘','最高','最低','收盘','涨跌幅','成交量','成交额','分红 / 份','份额倍数','采用来源','核对'],rows.slice(pageNo*n,(pageNo+1)*n).map(r=>tr([r[0],...r.slice(1,5).map(x=>price(x)),colored(pct(r[9]),r[9]),lots(r[5]),compact(r[6]),r[7]||'—',r[8]===1?'—':r[8],source(r[11]),'<button class="text" data-proof="'+r[0]+'">'+r[12].split(',').length+' 源</button>'])).join('')||'<tr><td colspan="12">该区间无可用交易日，请核对起止日期。</td></tr>')+pages(n,rows.length)+
 '<p class="note">开高低收为原始价格。涨跌幅按前一可交易日收盘计算，ETF 包括现金分红和份额变化。'+(Q.assets[active.id].halted.length?'停牌日期 '+Q.assets[active.id].halted.join('、')+'。':'')+'</p></section>'
}
function sourceStatus(){
 return '<section class="panel spaced"><div class="bar"><h2>采集状态</h2><small>'+Q.finished.slice(0,19).replace('T',' ')+' 北京时间</small></div>'+
 table(['来源','请求分片','新下载','存档或续取','故障回退','不可用','重试次数','最近获取'],Object.entries(Q.hosts).map(([k,r])=>tr([hosts[k]||k,r.n,r.downloaded,r.cached-r.fallback,r.fallback?'<b class="orange">'+r.fallback+'</b>':0,r.failed+r.error,r.retried,r.last?r.last.slice(0,19).replace('T',' '):'—'])).join(''))+
 '<p class="note">存档表示复用已核验的历史分片。故障回退只使用可校验的本地响应，采集时间保留原值，不代表本轮下载成功。净值和分红页面同属东方财富。各平台的底层数据可能同源。</p></section>'
}
function auditPage(){
 const sum=k=>Object.values(Q.assets).reduce((v,x)=>v+x[k],0),n=sum('n'),a=find(qualityAsset),s=Q.assets[qualityAsset];
 const stats=[['日线总数',count(n)],['多源四价一致',count(sum('ohlc_ok'))],['现金分红 / 份额折算',sum('dividends')+' / '+sum('splits')],['隔离的来源记录',Q.rejected]];
 $('screen').innerHTML='<div class="auditgrid">'+stats.map(([k,v])=>'<div><small>'+k+'</small><strong>'+v+'</strong></div>').join('')+'</div><section class="panel"><div class="bar"><h2>标的覆盖</h2><small>交易日历核对至 '+Q.asof+'</small></div>'+
 table(['标的','上市或发布起点','末日','应有日线','实有','停牌','双源四价','有异议日','分红','折算','净值末日'],A.map(a=>{
 const x=Q.assets[a.id];return tr(['<button class="link" data-audit="'+a.id+'">'+short(a)+'</button>',x.start,x.end,count(x.years?Object.values(x.years).reduce((n,y)=>n+y[0],0):x.n),count(x.n),x.halted.length,num(100*x.ohlc_ok/x.n,2)+'%',count(x.disputes),x.dividends,x.splits,x.nav_end||'—'],a.id===qualityAsset?'class="selected"':'')
 }).join(''))+'<p class="note">应有日线从指数正式发布或 ETF 上市日起算，排除已核实的停牌。双源四价指至少两家平台的完整开高低收在精度范围内一致。有异议日指同时存在其他不同报价。</p></section>'+
 '<section class="panel spaced" id="auditDetails"><div class="bar"><h2>逐项核对</h2><select id="audit" aria-label="核对标的">'+assetOptions(a)+'</select><div class="tags">'+[['dispute','价格分歧'],['year','分年覆盖'],['events','分红折算'],['reject','异常隔离']].map(([k,v])=>tag('mode',k,v,inspectMode===k)).join('')+'</div></div><div id="inspect"></div></section>'+sourceStatus();
 const el=$('inspect');
 if(inspectMode==='year')el.innerHTML=table(['年份','有效日线','收盘双源','四价双源','有异议日'],Object.entries(s.years).reverse().map(([yr,x])=>tr([yr,...x])).join(''));
 if(inspectMode==='events')el.innerHTML=table(['类型','记录日期','价格生效日','每份现金（元）','份额倍数','发放日'],a.events.map(([k,d,e,c,r,p])=>tr([k,d,e,c||'—',r===1?'—':r,p||'—'])).join('')||'<tr><td colspan="6">该标的在研究区间没有基金分红或折算。</td></tr>')+'<p class="note">停牌　'+(s.halted.join('、')||'无已登记停牌')+'</p>';
 if(inspectMode==='reject')el.innerHTML=table(['日期','来源','剔除原因'],DB.excluded.filter(x=>x[0]===a.id).map(x=>tr([x[1],source(x[2]),x[3]])).join('')||'<tr><td colspan="3">无隔离记录</td></tr>');
 if(inspectMode==='dispute'){
  const vals=new Map(a.bars.map(b=>[b[0],b])),rows=a.diff.filter(d=>vals.get(d[0])[13].split(',').includes(d[1]==='closing'?'closing':d[1].split('_')[1].replace(/[0-9-]/g,'')));
  const fmt=x=>x.map(n=>num(n,a.fund?3:4)).join(' / ');
  el.innerHTML=table(['日期','采用','开 / 高 / 低 / 收','异议源','开 / 高 / 低 / 收'],rows.slice(pageNo*12,(pageNo+1)*12).map(x=>{
    const b=vals.get(x[0]);return tr([x[0],source(b[11]),fmt(b.slice(1,5)),source(x[1]),fmt(x.slice(2))])
   }).join('')||'<tr><td colspan="5">没有不同报价</td></tr>')+pages(12,rows.length)+'<p class="note">同一交易日可能有多个不同报价。交易所报价优先；ETF 精确到厘，指数两位小数报价容许 0.005 点差异，其余容许 0.001 点。低精度源可能造成较多分歧。</p>'
 }
}
