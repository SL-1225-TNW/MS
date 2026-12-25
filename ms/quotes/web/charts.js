'use strict';
const ink='#254469', grid='#d6e0eb', muted='#536780', red='#d62e34', green='#00804b';
const palette=['#1359b9','#ec7715','#862bbd','#138981','#9c3a46','#233955','#5479c2','#b95399','#a18325','#00a1d8'];
const means=[5,10,20,60];
const hiddenMA=new Set();
let geometry=null,pointIndex=null;
const weekKey=d=>{let t=new Date(d+'T00:00:00Z');t.setUTCDate(t.getUTCDate()-(t.getUTCDay()+6)%7);return t.toISOString().slice(0,10)};
function series(a,period,adjusted){
 const groups=[],base=a.bars.at(-1);
 let key,ema12,ema26,dea=0;
 for(const row of a.bars){
  const [day,o,h,l,c,vol,amt,cash,ratio,r,w]=row;
  const f=adjusted?(w/base[10])*base[4]/c:1;
  const k=period==='week'?weekKey(day):period==='month'?day.slice(0,7):day;
  if(k!==key){
   groups.push({day,start:day,o:o*f,h:h*f,l:l*f,c:c*f,vol,amt,cash,ratio});key=k;
  }else{
   let x=groups.at(-1);x.h=Math.max(x.h,h*f);x.l=Math.min(x.l,l*f);x.c=c*f;
   x.day=day;x.vol+=vol;x.amt+=amt;x.cash+=cash;x.ratio*=ratio;
  }
 }
 groups.forEach((b,i)=>{
  b.ret=i?b.c/groups[i-1].c-1:null;
  b.ma=means.map(n=>i+1<n?null:groups.slice(i-n+1,i+1).reduce((v,x)=>v+x.c,0)/n);
  ema12=i?ema12+(b.c-ema12)*2/13:b.c;
  ema26=i?ema26+(b.c-ema26)*2/27:b.c;
  b.dif=ema12-ema26;dea+=(b.dif-dea)*2/10;b.dea=dea;b.hist=(b.dif-dea)*2;
 });
 return groups
}
function context(canvas){
 const ratio=Math.max(1,Math.min(3,window.devicePixelRatio||1)),w=canvas.clientWidth,h=canvas.clientHeight;
 canvas.width=Math.round(w*ratio);canvas.height=Math.round(h*ratio);
 const g=canvas.getContext('2d');g.scale(ratio,ratio);g.lineJoin='round';
 return {g,w,h}
}
function stroke(g,x,y,u,v,color,width=1,dots=[]){
 g.strokeStyle=color;g.lineWidth=width;g.setLineDash(dots);g.beginPath();g.moveTo(x,y);g.lineTo(u,v);g.stroke();g.setLineDash([])
}
function label(g,str,x,y,col=muted,align='left',size=11){
 g.fillStyle=col;g.font=size+'px Arial,"Microsoft YaHei",sans-serif';g.textBaseline='middle';g.textAlign=align;g.fillText(str,x,y)
}
function path(g,values,X,Y,col,width=1.15){
 g.strokeStyle=col;g.lineWidth=width;g.beginPath();let next=true;
 values.forEach((v,i)=>{if(v==null||!isFinite(v)){next=true;return}if(next)g.moveTo(X(i),Y(v));else g.lineTo(X(i),Y(v));next=false});
 g.stroke()
}
function frames(g,w,h,times,lo,hi,cmp=false){
 const L=w<500?53:66,R=w-13,T=14,B=cmp?h-29:Math.round(h*.665),S=B+30,E=h-28;
 const step=(R-L)/times.length,X=i=>L+(i+.5)*step,Y=v=>T+(hi-v)/(hi-lo)*(B-T);
 for(let n=0;n<=5;n++){
  const v=lo+(hi-lo)*n/5,y=Y(v);
  stroke(g,L,y,R,y,grid,.8,n&&n<5?[3,3]:[]);
  label(g,cmp?(v*100).toFixed(1)+'%':price(v),L-7,y,muted,'right',w<450?10:11);
 }
 const ticks=Math.max(2,Math.floor((R-L)/105));
 for(let n=0;n<=ticks;n++){
  const x=L+n*(R-L)/ticks,i=Math.round(n*(times.length-1)/ticks);
  stroke(g,x,T,x,B,grid,.7,[3,3]);if(!cmp)stroke(g,x,S,x,E,grid,.7,[3,3]);
  label(g,times[i],x,h-11,muted,n===0?'left':n===ticks?'right':'center',w<500?10:11);
 }
 stroke(g,L,T,L,B,'#b5c5d8');stroke(g,R,T,R,B,'#b5c5d8');
 return {w,h,L,R,T,B,S,E,X,Y,step,times,cmp}
}
function drawMarket(){
 const {g,w,h}=context($('mainChart')),list=chartRows;
 const end=list.length-offset,first=Math.max(0,end-viewCount);
 const bars=list.slice(first,end);if(!bars.length)return;
 let low=Math.min(...bars.map(x=>x.l)),high=Math.max(...bars.map(x=>x.h));
 const vals=bars.flatMap(b=>b.ma.filter((m,i)=>m!==null&&!hiddenMA.has(i)));
 const lo=Math.min(low,...vals),hi=Math.max(high,...vals),margin=(hi-lo||hi*.01)*.085;
 const z=frames(g,w,h,bars.map(b=>b.day),lo-margin,hi+margin),{L,R,T,B,S,E,X,Y,step}=z;
 const useLine=period==='line'||step<1.7;
 geometry={...z,bars,first};const bw=Math.max(1,Math.min(22,step*.68));
 if(useLine){
  const fill=g.createLinearGradient(0,T,0,B);fill.addColorStop(0,'#3681d72b');fill.addColorStop(1,'#3681d702');
  g.beginPath();g.moveTo(X(0),B);bars.forEach((b,i)=>g.lineTo(X(i),Y(b.c)));g.lineTo(X(bars.length-1),B);g.closePath();g.fillStyle=fill;g.fill();
  path(g,bars.map(x=>x.c),X,Y,'#1265b8',1.6);
 }else{
  bars.forEach((b,i)=>{
   const x=X(i),o=Y(b.o),c=Y(b.c),col=b.c>=b.o?red:green;
   stroke(g,x,Y(b.h),x,Y(b.l),col);
   g.strokeStyle=col;g.fillStyle=b.c>=b.o&&bw>2?'#fff':col;g.lineWidth=1;
   g.fillRect(x-bw/2,Math.min(o,c),bw,Math.max(1,Math.abs(c-o)));
   if(bw>2)g.strokeRect(x-bw/2,Math.min(o,c),bw,Math.max(.5,Math.abs(c-o)));
  })
 }
 means.forEach((n,i)=>{if(!hiddenMA.has(i))path(g,bars.map(x=>x.ma[i]),X,Y,palette[i],1.1)});
 for(const top of [true,false]){
  let index=0;
  for(let i=1;i<bars.length;i++){
   if(top?bars[i].h>bars[index].h:bars[i].l<bars[index].l)index=i
  }
  const v=top?high:low,x=X(index),dir=x>(L+R)/2?-1:1,y=Y(v),y2=y+(top?-8:8);
  if(!useLine){
   stroke(g,x,y,x+dir*11,y2,'#617087',.9);
   label(g,price(v),x+dir*14,y2,ink,dir>0?'left':'right',11)
  }
 }
 stroke(g,L,S,R,S,grid);stroke(g,L,E,R,E,grid);stroke(g,L,S,L,E,grid);stroke(g,R,S,R,E,grid);
 const macd=indicator==='macd',val=bars.map(b=>macd?b.hist:b[indicator]);
 const peak=macd?Math.max(.000001,...bars.flatMap(b=>[Math.abs(b.hist),Math.abs(b.dif),Math.abs(b.dea)])):Math.max(1,...val);
 const zero=macd?(S+E)/2:E,scale=(zero-S)/peak;
 const yv=v=>zero-v*scale;
 label(g,macd?'MACD (12, 26, 9)':indicator==='amt'?'成交额（亿元）':'成交量（万手）',L,S-13,ink);
 label(g,macd?peak.toFixed(active.fund?3:1):(peak/(indicator==='amt'?1e8:1e6)).toFixed(0),L-7,S+4,muted,'right');
 label(g,macd?'0':(peak/(indicator==='amt'?2e8:2e6)).toFixed(0),L-7,(E+S)/2,muted,'right');
 stroke(g,L,(E+S)/2,R,(E+S)/2,grid,.8,[3,3]);
 val.forEach((v,i)=>{
  const rising=macd?v>0:bars[i].c>=bars[i].o,col=rising?red:green;
  g.fillStyle=col;g.strokeStyle=col;g.lineWidth=1;
  const xx=X(i)-bw/2,yy=Math.min(zero,yv(v)),ht=Math.max(.7,Math.abs(zero-yv(v)));
  if(rising&&!macd&&bw>2)g.strokeRect(xx,yy,bw,ht);else g.fillRect(xx,yy,bw,ht)
 });
 if(macd){path(g,bars.map(b=>b.dif),X,yv,palette[0]);path(g,bars.map(b=>b.dea),X,yv,palette[1])}
 const t=bars.at(-1);
 label(g,macd?'DIF '+num(t.dif,3)+'   DEA '+num(t.dea,3):indicator==='amt'?compact(t.amt):lots(t.vol),L+105,S-13,muted);
 $('left').disabled=first===0;$('right').disabled=offset===0;
 $('zoomIn').disabled=bars.length<=2;$('zoomOut').disabled=first===0&&offset===0;
 $('spanText').textContent=bars[0].start+' — '+t.day+(step<1.7&&period!=='line'?' · 密集区显示收盘线':'');
 maReadout(t)
}
function maReadout(b){
 if(!$('legend'))return;
 $('legend').innerHTML=means.map((v,i)=>'<button data-ma="'+i+'" aria-pressed="'+!hiddenMA.has(i)+'" class="'+(hiddenMA.has(i)?'off':'')+'" style="color:'+palette[i]+'"><i></i>MA'+v+' '+price(b.ma[i])+'</button>').join('')+'<small>'+b.day+'</small>'
}
function drawCompare(){
 const {g,w,h}=context($('mainChart')),data=multi.flatMap(x=>x.values.filter(n=>n!==null)),lo=Math.min(0,...data),hi=Math.max(0,...data),margin=(hi-lo||.02)*.07;
 geometry=frames(g,w,h,dates,lo-margin,hi+margin,true);
 const {X,Y,L,R}=geometry;
 stroke(g,L,Y(0),R,Y(0),'#9caec1');
 multi.forEach(x=>path(g,x.values,X,Y,x.color,1.65))
}
function resizeChart(){
 if(!$('mainChart'))return;
 clearPoint();if(tab==='compare')drawCompare();else drawMarket()
}
function clearPoint(){
 pointIndex=null;const c=$('cross');
 if(c){c.getContext('2d').clearRect(0,0,c.width,c.height);$('detail').hidden=true}
 if(geometry&&!geometry.cmp&&$('legend'))maReadout(geometry.bars.at(-1))
}
function cursor(i,y){
 const z=geometry;if(!z)return;
 i=Math.max(0,Math.min(z.times.length-1,i));pointIndex=i;
 const {g}=context($('cross')),x=z.X(i),tip=$('detail');
 const value=(k,v,cls='')=>'<div><span>'+k+'</span><span class="'+cls+'">'+v+'</span></div>';
 stroke(g,x,z.T,x,z.cmp?z.B:z.E,'#547397',.9,[4,3]);
 if(y>=z.T&&y<=z.B)stroke(g,z.L,y,z.R,y,'#547397',.9,[4,3]);
 let html='<b>'+z.times[i]+'</b>';
 if(z.cmp){
  multi.forEach(m=>{const n=m.values[i];html+=value(short(m.a),pct(n),tone(n));
   if(n!==null){g.fillStyle=m.color;g.beginPath();g.arc(x,z.Y(n),3,0,7);g.fill()}
  })
 }else{
  const b=z.bars[i];maReadout(b);
  for(const [n,k] of [['开盘','o'],['最高','h'],['最低','l'],['收盘','c']])html+=value(n,price(b[k]));
  html+=value('涨跌幅',pct(b.ret),tone(b.ret))+value('成交量',lots(b.vol))+value('成交额',compact(b.amt));
  if(b.cash)html+=value('分红',num(b.cash,3));if(b.ratio!==1)html+=value('份额折算',b.ratio);
  if(indicator==='macd')html+=value('DIF',num(b.dif,3))+value('DEA',num(b.dea,3))
 }
 tip.innerHTML=html;tip.hidden=false;tip.style.top='10px';
 tip.style.left=(x>z.w/2?10:z.w-tip.offsetWidth-10)+'px'
}
function bindChart(){
 const c=$('mainChart');if(!c)return;
 c.onpointermove=e=>{if(e.pointerType==='mouse')cursor(Math.floor((e.offsetX-geometry.L)/geometry.step),e.offsetY)};
 c.onpointerdown=e=>{c.focus({preventScroll:true});cursor(Math.floor((e.offsetX-geometry.L)/geometry.step),e.offsetY)};
 c.onpointerleave=e=>{if(e.pointerType==='mouse')clearPoint()};
 c.onblur=clearPoint;
 c.onkeydown=e=>{if(e.key==='Escape')clearPoint();
 if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();cursor((pointIndex??geometry.times.length-1)+(e.key==='ArrowLeft'?-1:1),-1)}};
 resizeChart()
}
