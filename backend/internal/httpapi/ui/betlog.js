'use strict';
(function(){
 const panel=document.querySelector('#betlog-panel');
 const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const money=v=>new Intl.NumberFormat(undefined,{style:'currency',currency:'AUD'}).format(Number(v)||0);
 const signed=v=>'<span class="'+(v<0?'error':'positive')+'">'+money(v)+'</span>';
 const fairText=v=>v==null||v===''?'—':(Number(v)*100).toFixed(2)+'%';
 const percentInput=v=>String(Number((Number(v)*100).toFixed(8)));
 const pctCell=v=>v==null?'—':'<span class="'+(v<0?'error':'positive')+'">'+(v>0?'+':'')+(100*v).toFixed(2)+'%</span>';
 // Equal weight per placed bet; missing values do not count as zero.
 const average=(bets,key)=>{const values=bets.filter(b=>!['flagged','void'].includes(b.status)&&typeof b[key]==='number'&&Number.isFinite(b[key])).map(b=>b[key]);return {value:values.length?values.reduce((a,b)=>a+b,0)/values.length:null,count:values.length}};
 const averageCell=(bets,key)=>{const a=average(bets,key);return '<span title="Equal-weight average of '+a.count+' placed bets with '+(key==='ev'?'placement EV':'CLV; includes provisional live values')+'. Flags and void bets excluded.">'+pctCell(a.value)+' <small>('+a.count+' bets)</small></span>'};
 const when=v=>v?new Date(v).toLocaleString():'—';
 const table=(heads,rows)=>'<div class="scroll"><table><thead><tr>'+heads.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr></thead><tbody>'+(rows.join('')||'<tr><td colspan="'+heads.length+'" class="muted">No entries</td></tr>')+'</tbody></table></div>';
 const cell=v=>String(v).startsWith('<td')?v:'<td>'+v+'</td>',row=xs=>'<tr>'+xs.map(cell).join('')+'</tr>';
 const field=(name,label,type='text',extra='')=>'<label>'+label+'<input name="'+name+'" type="'+type+'" '+extra+' required></label>';
 const nowLocal=()=>{const d=new Date();return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16)};
 let data=null,loading=false,editing=null;
 panel.innerHTML=`<div class="archive-heading"><h2>Bet log</h2><span class="muted">Placed bets & CLV flags · amounts in recorded account dollars</span><button id="bl-refresh">Refresh</button><a href="/api/bet-log/bets.csv">Export bets</a><a href="/api/bet-log/ledger.csv">Export ledger</a></div>
 <p class="muted">Your personal account record. Grey ⚑ entries track CLV without a placed bet and are excluded from financial totals. Results are entered manually. P/L includes the legacy Betfair commission rates; bonus stakes are excluded from cash losses. Balances reflect logged activity, not a live account balance.</p>
 <p id="bl-error" class="error" role="status"></p><div id="bl-summary" class="bl-stats"></div>
 <h3>By bookie</h3><div id="bl-books"></div>
 <details class="bl-form-section"><summary>Add or edit a bet</summary><form id="bl-bet-form" class="bl-form">
 ${field('bookie','Bookie','text','list="bl-book-list"')}${field('sport','Sport','text','list="bl-sport-list"')}${field('match','Match')}${field('market','Market')}${field('selection','Selection')}${field('price','Decimal odds','number','min="1.000001" step="any"')}${field('stake','Stake $','number','min="0" step="any"')}${field('created_at','Placed','datetime-local')}
 <label>Fair (%) <input name="fair" type="number" min="0.000001" max="99.999999" step="any"></label><label>Closing fair (%) <input name="close_fair" type="number" min="0.000001" max="99.999999" step="any"></label><label>Status <select name="status"><option value="open">Open</option><option value="won">Won</option><option value="lost">Lost</option><option value="void">Void</option><option value="flagged">⚑ Flagged (not placed)</option></select></label><label><input name="snr_bonus" type="checkbox">Stake-not-returned bonus</label><label>Notes <input name="notes"></label>
 <button type="submit" id="bl-save">Add bet</button><button type="button" id="bl-cancel" hidden>Cancel edit</button></form></details>
 <datalist id="bl-book-list"></datalist><datalist id="bl-sport-list">${['nba','nfl','ncaab','ncaaf','epl','ucl','laliga','tennis','mlb','afl','nrl','racing'].map(x=>'<option value="'+x+'">').join('')}</datalist>
 <div class="archive-heading"><h3>Bets</h3><label>Bookie <select id="bl-book"><option value="">All bookies</option></select></label><label>Status <select id="bl-status"><option value="">All results</option><option>open</option><option>won</option><option>lost</option><option>void</option><option>flagged</option></select></label><label>Search <input type="search" id="bl-search" placeholder="Match, selection, notes…"></label><span id="bl-count" class="muted"></span></div><div id="bl-bets"></div>
 <details class="bl-form-section"><summary>Deposits & withdrawals</summary><form id="bl-ledger-form" class="bl-form">${field('bookie','Bookie','text','list="bl-book-list"')}<label>Type <select name="kind"><option value="deposit">Deposit</option><option value="withdrawal">Withdrawal</option></select></label>${field('amount','Amount $','number','min="0.01" step="any"')}${field('created_at','Transferred','datetime-local')}<label>Notes <input name="notes"></label><button type="submit">Add transfer</button></form><div id="bl-ledger"></div></details>
 <details class="bl-form-section"><summary>Imported bonus credits</summary><div id="bl-bonus"></div></details>`;
 const q=s=>panel.querySelector(s);
 q('#bl-bet-form').elements.created_at.value=nowLocal();q('#bl-ledger-form').elements.created_at.value=nowLocal();
 function render(){
  if(!data)return;
  const s=data.summary;
  q('#bl-summary').innerHTML=[['Realized P/L',signed(s.realized_profit)],['Avg EV',averageCell(data.bets||[],'ev')],['Avg CLV',averageCell(data.bets||[],'clv')],['Bets',s.bets||0],['Flags',s.flags||0],['Open stake',money(s.open_stake)],['Won / lost / void',(s.bets_won||0)+' / '+(s.bets_lost||0)+' / '+(s.bets_void||0)],['Net deposited',money(s.net_deposited)]].map(([k,v])=>'<div><small>'+k+'</small><strong>'+v+'</strong></div>').join('');
  const books=data.bookie_balances||[],selected=q('#bl-book').value;
  const options='<option value="">All bookies</option>'+books.map(b=>'<option value="'+esc(b.bookie)+'">'+esc(b.bookie)+'</option>').join('');
  if(q('#bl-book').innerHTML!==options){q('#bl-book').innerHTML=options;q('#bl-book').value=selected}
  q('#bl-book-list').innerHTML=[...new Set([...books.map(b=>b.bookie),'sportsbet','betfair','ladbrokes','tab','tabtouch','pointsbet','betr','unibet','polymarket'])].sort().map(b=>'<option value="'+esc(b)+'">').join('');
  q('#bl-books').innerHTML=table(['Bookie','Trades','Open','Won','Lost','Staked (settled cash)','P/L','Avg EV','Avg CLV','Deposited','Withdrawn','Cash available','Pending stake'],books.map(b=>{const bets=(data.bets||[]).filter(x=>x.bookie===b.bookie);return row([esc(b.bookie),b.bets||0,b.bets_open||0,b.bets_won||0,b.bets_lost||0,money(b.settled_stake),signed(b.realized_profit),averageCell(bets,'ev'),averageCell(bets,'clv'),money(b.deposit),money(b.withdrawal),money(b.cash_available),money(b.open_stake)])}));
  renderBets();
  q('#bl-ledger').innerHTML=table(['Transferred','Bookie','Type','Amount','Notes',''],[...(data.ledger||[])].sort((a,b)=>b.created_at.localeCompare(a.created_at)).map(r=>row([esc(when(r.created_at)),esc(r.bookie),esc(r.kind),money(r.amount),esc(r.notes),'<button data-delete-ledger="'+esc(r.id)+'">Delete</button>'])));
  q('#bl-bonus').innerHTML=table(['Bookie','Value','Expiry','Redeemed','Notes'],(data.bonus_bets||[]).map(r=>row([esc(r.bookie),money(r.amount),esc(r.expires_at||'—'),/^(1|true)$/i.test(r.redeemed)?'Yes':'No',esc(r.notes)])));
 }
 function renderBets(){
  const book=q('#bl-book').value,status=q('#bl-status').value,search=q('#bl-search').value.toLowerCase();
  const bets=(data.bets||[]).filter(b=>(!book||b.bookie===book)&&(!status||b.status===status)&&[b.match,b.selection,b.market,b.notes,b.sport].join(' ').toLowerCase().includes(search));
  const pnl=bets.reduce((a,b)=>a+Number(b.profit||0),0);q('#bl-count').innerHTML=bets.length+' bets · P/L '+money(pnl)+' · Avg EV '+averageCell(bets,'ev')+' · Avg CLV '+averageCell(bets,'clv');
  q('#bl-bets').innerHTML=table(['Placed','Bookie','Sport','Match','Market / selection','Odds','Fair','Stake','Bonus','Status','P/L','Conf','EV','CLV','Notes',''],bets.map(b=>row([esc(when(b.created_at)),esc(b.bookie),esc(b.sport.toUpperCase()),(b.status==='flagged'?'⚑ ':'')+esc(b.match),esc(b.market)+'<small>'+esc(b.selection)+'</small>',Number(b.price).toFixed(3),fairText(b.fair),b.status==='flagged'?'—':money(b.stake),/^(1|true)$/i.test(b.snr_bonus)?'SNR':'—','<select aria-label="Result for '+esc(b.selection)+'" data-result="'+esc(b.id)+'">'+['open','won','lost','void','flagged'].map(x=>'<option'+(x===b.status?' selected':'')+'>'+x+'</option>').join('')+'</select>'+(b.auto_settled&&b.status!=='open'?'<small title="'+esc(b.settled_why||'')+'">Auto · '+esc(b.settled_actual||b.auto_settled)+'</small>':''),['open','flagged'].includes(b.status)?'—':signed(b.profit),b.confidence&&typeof confidenceCell==='function'?confidenceCell(b.confidence):'<td class="num muted" title="No placement snapshot (entered manually)">—</td>',pctCell(b.ev),b.clv==null?'—':'<span class="'+(b.clv<0?'error':'positive')+'">'+(b.clv>0?'+':'')+(100*b.clv).toFixed(2)+'%</span>'+(b.clv_manual?'<small>Manual fair</small>':b.clv_provisional?'<small>Live · until start</small>':''),esc(b.notes),'<button data-edit="'+esc(b.id)+'">Edit</button> <button data-delete-bet="'+esc(b.id)+'">Delete</button>'])));
  q('#bl-bets').querySelectorAll('tbody tr').forEach((tr,i)=>{if(!bets[i])return;tr.classList.toggle('bl-flagged',bets[i].status==='flagged');tr.dataset.inspectBet=bets[i].id;tr.tabIndex=0;tr.setAttribute('aria-label','Inspect '+bets[i].selection);tr.style.cursor='pointer'});
 }
 async function refresh(){if(loading||panel.hidden)return;loading=true;try{const r=await fetch('/api/bet-log');if(!r.ok)throw Error(await r.text());data=await r.json();render();q('#bl-error').textContent=''}catch(e){q('#bl-error').textContent=e.message}finally{loading=false}}
 async function write(path,method,body){const r=await fetch('/api/bet-log/'+path,{method,headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});if(!r.ok)throw Error(await r.text());await refresh()}
 function cancel(){editing=null;q('#bl-bet-form').reset();q('#bl-bet-form').elements.created_at.value=nowLocal();q('#bl-save').textContent='Add bet';q('#bl-cancel').hidden=true}
 q('#bl-cancel').onclick=cancel;q('#bl-refresh').onclick=refresh;
 for(const id of ['#bl-book','#bl-status','#bl-search'])q(id).addEventListener('input',renderBets);
 for(const kind of ['bet','ledger'])q('#bl-'+kind+'-form').onsubmit=async e=>{e.preventDefault();const form=e.target,button=form.querySelector('[type=submit]');button.disabled=true;try{const body=Object.fromEntries(new FormData(form));body.created_at=new Date(body.created_at).toISOString();body.bookie=body.bookie.trim().toLowerCase();if(kind==='bet'){body.sport=body.sport.trim().toLowerCase();body.snr_bonus=String(form.elements.snr_bonus.checked);for(const key of ['fair','close_fair'])body[key]=body[key]===''?'':String(Number(body[key])/100)}await write(kind==='bet'?'bets'+(editing?'/'+editing:''):'ledger',kind==='bet'&&editing?'PATCH':'POST',body);if(kind==='bet')cancel();else{form.reset();form.elements.created_at.value=nowLocal()}}catch(err){q('#bl-error').textContent=err.message}finally{button.disabled=false}};
 panel.addEventListener('change',async e=>{const id=e.target.dataset.result;if(!id)return;e.target.disabled=true;try{await write('bets/'+id,'PATCH',{status:e.target.value})}catch(err){q('#bl-error').textContent=err.message;renderBets()}});
 panel.addEventListener('click',async e=>{
  if(!e.target.closest('button,input,select,a')){const tr=e.target.closest('[data-inspect-bet]');if(tr){inspectBet(tr.dataset.inspectBet);return}}
  const t=e.target.closest('button');if(!t)return;
  if(t.dataset.edit){const b=data.bets.find(x=>x.id===t.dataset.edit);editing=b.id;const f=q('#bl-bet-form');f.reset();for(const [k,v] of Object.entries(b)){const el=f.elements.namedItem(k);if(!el)continue;if(el.type==='checkbox')el.checked=/^(1|true)$/i.test(v);else if(k==='created_at'){const d=new Date(v);el.value=new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16)}else el.value=['fair','close_fair'].includes(k)&&v!==''?Number(v)*100:v}q('#bl-save').textContent='Save changes';q('#bl-cancel').hidden=false;f.closest('details').open=true;f.scrollIntoView({block:'center'});return}
  const id=t.dataset.deleteBet||t.dataset.deleteLedger;if(!id)return;if(!confirm('Delete this logged '+(t.dataset.deleteBet?'bet':'transfer')+'?'))return;t.disabled=true;try{await write((t.dataset.deleteBet?'bets/':'ledger/')+id,'DELETE')}catch(err){q('#bl-error').textContent=err.message;t.disabled=false}
 });

 panel.addEventListener('keydown',e=>{if(e.target.matches('[data-inspect-bet]')&&['Enter',' '].includes(e.key)){e.preventDefault();inspectBet(e.target.dataset.inspectBet)}});
 let inspectVersion=0;
 async function inspectBet(id){
  const b=data.bets.find(x=>x.id===id);if(!b)return;
  const version=++inspectVersion,snapshots={};
  const control=(key,label)=>'<div class="detail-mock"><label><span data-fair-label="'+key+'">'+label+'</span> (%) · '+esc(b.selection)+'<input form="bl-fairs-form" name="'+key+'" type="number" min="0.000001" max="99.999999" step="any" value="'+(b[key]?percentInput(b[key]):'')+'" placeholder="Recorded fair"></label><button type="button" data-reset-fair="'+key+'">Use recorded fair</button></div>';
  window.OpenManualInspector('<h2>'+esc(b.match)+'</h2><p>'+esc(b.market+' · '+b.selection+' · '+b.bookie)+' · '+Number(b.price).toFixed(3)+' · '+money(b.stake)+'</p><form id="bl-fairs-form" class="detail-mock"><button type="submit">Save both fairs</button><button type="button" id="bl-inspector-refresh">Refresh lines</button><span id="bl-fair-status" role="status"></span></form><p id="bl-inspector-clv" class="muted"></p><div class="bl-compare"><section class="bl-market-panel"><h3>At bet placement</h3>'+control('fair','Placement fair')+'<div id="bl-entry-market" aria-live="polite">Loading placement market…</div></section><section class="bl-market-panel"><h3 id="bl-last-heading">Current / closing line</h3>'+control('close_fair','Current / closing fair')+'<div id="bl-last-market" aria-live="polite">Loading current or standard closing market…</div></section></div>');
  document.querySelector('#detail').classList.add('detail-wide');
  const host=document.querySelector('#detail-content'),form=host.querySelector('#bl-fairs-form'),status=host.querySelector('#bl-fair-status');
  const input=key=>host.querySelector('[name="'+key+'"]');
  const active=()=>version===inspectVersion&&form.isConnected;
  const edits=new BetLogFairEdits(b,async body=>{await write('bets/'+id,'PATCH',body);Object.assign(b,body)},(state,error)=>{
   if(!active())return;
   form.querySelector('[type=submit]').disabled=state==='saving';
   status.textContent=state==='saving'?'Saving…':state==='saved'?'Both fairs saved. CLV updated in the bet log.':error.message;
  }),draft=edits.values;
  let saveTimer;
  const save=()=>{clearTimeout(saveTimer);if(!form.reportValidity()||Object.values(draft).some(v=>v!==''&&!(Number(v)>0&&Number(v)<1)))return;return edits.save().catch(()=>{})};
  function recordedFair(which){
   const result=snapshots[which];if(!result)return null;
   if(which==='last'&&result.closed&&result.close_fair!=null)return result.close_fair;
   const f=result.snapshot.fair;
   return f?.confident&&!f.reason?f.prob?.[Number(b.side)]:null;
  }
  function renderMarket(which){
   const result=snapshots[which];if(!result||!active())return;
   const d=result.snapshot,side=Number(b.side),key=which==='entry'?'fair':'close_fair',p=draft[key]!==''?Number(draft[key]):recordedFair(which);
   const base={...b,close_fair:null,side,venue:b.bookie,outcome:b.selection,odds:Number(b.price),net:OrderBook.net(b.bookie,Number(b.price)),fair:draft.fair!==''?Number(draft.fair):recordedFair('entry'),start:Date.parse(d.market.fixture.start)/1000};
   let snap=d;
   if(p>0&&p<1)base.ev=base.net*p-1;
   if(p>0&&p<1){snap=ManualReview.closingSnapshot({...base,close_fair:p,close_method:draft[key]!==''?'manual override':result.close_method},d);snap={...snap,manual_fair:false,fair:{...snap.fair,sources:(snap.fair.sources||[]).map(source=>source.venue==='manual'?{...source,note:which==='entry'?'Your placement fair':'Your current / closing fair'}:source)}}}
   const target=host.querySelector(which==='entry'?'#bl-entry-market':'#bl-last-market');
   target.innerHTML=(draft[key]!==''?'<p class="muted">Your fair: '+(p*100).toFixed(2)+'% on '+esc(b.selection)+'.</p>':'')+window.ManualMarket(base,snap,'',{closing:which==='last',current:which==='last'&&!result.closed});
   if(which==='last'){
    host.querySelector('#bl-last-heading').textContent=result.closed?'Standard closing line':'Current line';
    host.querySelector('[data-fair-label="close_fair"]').textContent=result.closed?'Closing fair':'Current / closing fair';
    host.querySelector('#bl-inspector-clv').textContent=p>0&&p<1?(result.closed?'CLV':'Current value')+': '+((base.net*p-1)*100).toFixed(2)+'%'+(draft.close_fair!==''?' · Your fair':result.close_method?' · '+result.close_method:''):'';
   }
  }
  host.querySelector('#bl-inspector-refresh').onclick=()=>inspectBet(id);
  for(const key of ['fair','close_fair']){
   input(key).oninput=()=>{edits.edit(key,input(key).value);renderMarket(key==='fair'?'entry':'last');status.textContent='Unsaved change · saving shortly…';clearTimeout(saveTimer);saveTimer=setTimeout(save,600)};
   input(key).onchange=save;
   input(key).onblur=save;
   input(key).onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();save()}};
   host.querySelector('[data-reset-fair="'+key+'"]').onclick=()=>{edits.reset(key);const p=recordedFair(key==='fair'?'entry':'last');input(key).value=p>0&&p<1?percentInput(p):'';renderMarket(key==='fair'?'entry':'last');save()};
  }
  form.onsubmit=e=>{e.preventDefault();save()};
  const show=async which=>{
   const target=host.querySelector(which==='entry'?'#bl-entry-market':'#bl-last-market');
   try{
    const r=await fetch('/api/bet-log/bets/'+encodeURIComponent(id)+'/market?at='+which,{cache:'no-store'});if(!r.ok)throw Error(await r.text());const result=await r.json();if(!active())return;
    snapshots[which]=result;renderMarket(which);
    const key=which==='entry'?'fair':'close_fair',p=recordedFair(which);
    if(input(key).value===''&&draft[key]===''&&document.activeElement!==input(key)&&p>0&&p<1)input(key).value=percentInput(p);
   }catch(e){if(active())target.textContent=e.message}
  };
  show('entry');show('last');
 }
 window.BetLogView={refresh};
})();
