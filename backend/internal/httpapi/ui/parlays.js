'use strict';
(function(root){
// Only conventional sportsbooks: an exchange's singles cannot be multiplied
// into a bettable accumulator. Rows come from the server's execution allowlist.
const books=new Set(['sportsbet','ladbrokes','tab','tabtouch','betr','unibet','pointsbet','betright','crownbet','palmerbet','playup','tradiebet','dabble','neds','bluebet','boombet','betdeluxe','pinnacle','fanduel','draftkings','betmgm','fanatics','hardrock','thescore','bovada','betonline','caesars','ladbrokesuk','pointsbetca']);
const fixture=r=>r.sport+'|'+String(r.match).trim().toLowerCase();
function eligible(r,now=Date.now()){
 return books.has(r.venue)&&!!r.id&&!!r.match&&r.odds>1&&Number.isFinite(r.odds)&&r.fair>0&&r.fair<1&&Number.isFinite(r.fair)&&r.ev>0&&Date.parse(r.start)>now&&Date.parse(r.start)<=now+86400000;
}
function calculate(legs,{bankroll=1000,fraction=.5,offered=null}={}){
 if(legs.length<2)return {error:'Select at least two different games.'};
 if(legs.length>20)return {error:'Use at most 20 legs.'};
 if(new Set(legs.map(r=>r.venue)).size!==1||new Set(legs.map(r=>r.sport)).size!==1)return {error:'All legs must use the same sport and book.'};
 if(new Set(legs.map(fixture)).size!==legs.length)return {error:'One selection per game. Same-game multis are excluded.'};
 if(legs.some(r=>!eligible(r)))return {error:'A leg is no longer available at a positive edge. Remove or replace it.'};
 if(!Number.isFinite(bankroll)||bankroll<=0||!Number.isFinite(fraction)||fraction<=0||fraction>1)return {error:'Enter a positive bankroll and Kelly fraction between 0 and 1.'};
 const product=legs.reduce((p,r)=>p*r.odds,1),fair=legs.reduce((p,r)=>p*r.fair,1),odds=offered==null?product:offered;
 if(!Number.isFinite(odds)||odds<=1)return {error:'Enter final decimal odds greater than 1.'};
 const ev=odds*fair-1,edge=fair-1/odds,kelly=Math.max(0,ev/(odds-1)),stake=Math.floor(bankroll*fraction*kelly*100)/100;
 return {product,odds,fair,ev,edge,kelly,stake,profit:stake*(odds-1),expected:stake*ev};
}
root.ParlayModel={books,fixture,eligible,calculate};
if(typeof module!=='undefined')module.exports=root.ParlayModel;
if(typeof document==='undefined')return;
let rows=[],selected=new Set(),received=0,ctx=null,host=null;
const q=s=>host.querySelector(s);
function mount(el,c){
 host=el;ctx=c;
 if(q('#pl-sport'))return;
 const {esc}=ctx;
 host.innerHTML='<div class="parlays"><div class="parlay-controls"><label>Sport <select id="pl-sport" aria-label="Parlay sport"></select></label><label>Book <select id="pl-book" aria-label="Parlay book"></select></label><label>Bankroll $ <input id="pl-bankroll" type="number" min="1" value="1000"></label><label>Kelly <select id="pl-kelly"><option value="0.25">¼ Kelly</option><option value="0.5" selected>½ Kelly</option><option value="1">Full Kelly</option></select></label><label>Min leg EV % <input id="pl-min" type="number" min="0" step="0.5" value="0"></label><label>Min confidence <input id="pl-confidence" type="number" min="0" max="100" value="0"></label><label>Search <input id="pl-search" type="search" placeholder="Game, player or market"></label></div><p class="muted">Upcoming games within 24 hours · best leg EV first · one selection per game. Fair probabilities are multiplied assuming independent games. Confirm the combination and final price at the book.</p><div class="parlay-layout"><section><h2>Markets to add</h2><div id="pl-candidates"></div></section><aside class="parlay-slip"><h2>Your parlay</h2><div id="pl-legs"></div><label>Final decimal odds <input id="pl-offered" type="number" min="1.01" step="any" placeholder="Use multiplied odds"></label><p class="muted">Leave blank for estimated multiplied singles odds; enter the book’s final quote for EV and sizing. Single-bet limits do not establish a parlay limit.</p><div id="pl-summary" aria-live="polite"></div><button id="pl-clear" type="button">Clear selections</button></aside></div></div>';
 for(const id of ['pl-sport','pl-book'])q('#'+id).onchange=()=>{selected.clear();q('#pl-offered').value='';draw()};
 for(const id of ['pl-min','pl-confidence','pl-search'])q('#'+id).oninput=draw;
 for(const id of ['pl-bankroll','pl-kelly','pl-offered'])q('#'+id).oninput=summary;
 q('#pl-clear').onclick=()=>{selected.clear();q('#pl-offered').value='';draw()};
 if(host._parlayClick)host.removeEventListener('click',host._parlayClick);
 host._parlayClick=e=>{
  const b=e.target.closest('[data-parlay-add],[data-parlay-remove]');if(!b)return;
  if(b.dataset.parlayRemove)selected.delete(b.dataset.parlayRemove);
  else {const r=rows.find(r=>r.id===b.dataset.parlayAdd);if(!r||selected.size>=20||picks().some(p=>fixture(p)===fixture(r)))return;selected.add(r.id);remembered.set(r.id,r)}
  q('#pl-offered').value='';draw();
 };
 host.addEventListener('click',host._parlayClick);
}
// Keep the identity and label of missing selections, but never size from their
// old prices. Every update reconciles selected IDs against the fresh snapshot.
let remembered=new Map();
const picks=()=>[...selected].map(id=>rows.find(r=>r.id===id)||remembered.get(id)).filter(Boolean);
function options(id,values,label){const el=q(id),old=el.value;if(selected.size&&old&&!values.includes(old))values.push(old);el.innerHTML=values.map(v=>'<option value="'+ctx.esc(v)+'">'+ctx.esc(label(v))+'</option>').join('');el.value=values.includes(old)?old:values[0]||''}
function draw(){
 const {esc,bookName,pct,money,date,betName}=ctx,all=rows.filter(r=>eligible(r));
 options('#pl-sport',[...new Set(all.map(r=>r.sport))].sort(),s=>s.toUpperCase());
 options('#pl-book',[...new Set(all.filter(r=>r.sport===q('#pl-sport').value).map(r=>r.venue))].sort(),bookName);
 const sport=q('#pl-sport').value,book=q('#pl-book').value,legs=picks(),games=new Set(legs.map(fixture));
 const min=Number(q('#pl-min').value)/100,conf=Number(q('#pl-confidence').value),term=q('#pl-search').value.trim().toLowerCase();
 const candidates=all.filter(r=>r.sport===sport&&r.venue===book&&r.ev>=min&&(!conf||r.confidence?.score>=conf)&&[r.match,r.outcome,r.market,r.subject].join(' ').toLowerCase().includes(term)).sort((a,b)=>b.ev-a.ev);
 q('#pl-candidates').innerHTML=candidates.length?'<p class="muted">'+candidates.length+' markets'+(candidates.length>200?' · showing best 200; narrow the search':'')+'</p><div class="scroll"><table><thead><tr><th>Game / selection</th><th>Odds</th><th>EV</th><th>Edge</th><th>Conf</th><th></th></tr></thead><tbody>'+candidates.slice(0,200).map(r=>{
  const blocked=games.has(fixture(r)),chosen=selected.has(r.id);
  return '<tr><td><strong>'+esc(r.match)+'</strong><small>'+esc(betName({key:r.market,subject:r.subject},r.outcome))+'</small><small>'+esc(date(r.start))+'</small></td><td>'+r.odds.toFixed(3)+'</td><td class="positive">'+pct(r.ev)+'</td><td>'+((r.fair-1/r.odds)*100).toFixed(2)+' pp</td><td>'+(r.confidence?.score?.toFixed(0)??'—')+'</td><td><button type="button" data-parlay-add="'+esc(r.id)+'" '+(blocked||selected.size>=20?'disabled':'')+' title="'+(blocked?'One selection per game':'Add selection')+'">'+(chosen?'Selected':blocked?'Game selected':'Add')+'</button></td></tr>';
}).join('')+'</tbody></table></div>':'<p class="empty">No +EV sportsbook markets for these filters right now.</p>';
 q('#pl-legs').innerHTML=legs.length?legs.map(r=>'<div class="parlay-leg"><button type="button" data-parlay-remove="'+esc(r.id)+'" aria-label="Remove '+esc(r.outcome)+'">×</button><strong>'+esc(r.match)+'</strong><p>'+esc(betName({key:r.market,subject:r.subject},r.outcome))+' · '+r.odds.toFixed(3)+'</p><small>'+esc(r.sport.toUpperCase()+' · '+bookName(r.venue))+(rows.some(x=>x.id===r.id)?'':' · unavailable')+'</small></div>').join(''):'<p class="muted">Add two or more games from one sport and book.</p>';
 summary();
}
function summary(){
 const legs=picks(),{pct,money}=ctx,missing=legs.some(r=>!rows.some(x=>x.id===r.id));
 const result=missing?{error:'A selected leg is unavailable. Remove or replace it.'}:Date.now()-received>20000?{error:'Waiting for a fresh live snapshot. Sizing is unavailable.'}:calculate(legs,{bankroll:Number(q('#pl-bankroll').value),fraction:Number(q('#pl-kelly').value),offered:q('#pl-offered').value===''?null:Number(q('#pl-offered').value)});
 if(result.error){q('#pl-summary').textContent=result.error;return}
 const tile=(label,value)=>'<div><span>'+label+'</span><strong>'+value+'</strong></div>';
 q('#pl-summary').innerHTML='<p>'+legs.length+' legs · '+(q('#pl-offered').value?'Book quote entered':'Estimated from singles')+'</p><div class="parlay-stats">'+tile('Decimal odds',result.odds.toFixed(3))+tile('Fair win probability',pct(result.fair))+tile('Edge (probability)',(result.edge*100).toFixed(2)+' pp')+tile('EV (return)',pct(result.ev))+tile('Suggested stake',money(result.stake))+tile('Expected profit',money(result.expected))+tile('Profit if all win',money(result.profit))+'</div><p class="muted">Stake = bankroll × Kelly fraction × max(0, EV ÷ (odds − 1)). Positive EV does not guarantee a win.</p>';
}
setInterval(()=>{if(host?.isConnected&&q('#pl-summary'))summary()},5000);
root.ParlayView={render(el,data,c){mount(el,c);rows=data;received=Date.parse(c.at)||0;for(const r of rows)if(selected.has(r.id))remembered.set(r.id,r);for(const id of remembered.keys())if(!selected.has(id))remembered.delete(id);draw()}};
})(globalThis);
