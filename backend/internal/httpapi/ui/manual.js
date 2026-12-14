'use strict';
// Entries preload without future results. Closing inspectors require a saved decision.
(function(){
 const panel=document.querySelector('#manual-panel');
 const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const cash=x=>x==null?'—':(x<0?'−$':'$')+Math.abs(x).toFixed(2),pct=x=>x==null?'—':(100*x).toFixed(2)+'%',
  when=x=>new Date(typeof x==='number'?x*1000:x).toLocaleString(),tone=x=>x>0?'positive':x<0?'error':'';
 const field=(id,label,value,type='number',extra='')=>`<label>${label}<input id="mn-${id}" type="${type}" value="${value}" ${type==='number'?'min="0" step="any"':''} ${extra}></label>`;
 panel.innerHTML=`<div class="archive-heading"><h2>Manual backtest</h2><label>Saved sessions <select id="mn-sessions"><option value="">New session</option></select></label><button id="mn-new">New session</button><button id="mn-export" disabled>Export decisions</button></div>
 <p class="muted">Review qualifying trades in the market inspector. Trade or Pass, then reveal CLV and results.</p>
 <p id="mn-error" class="error" role="alert"></p>
 <form id="mn-setup"><div class="archive-heading"><label>Parameter preset<select id="mn-presets"><option value="">Current settings</option><option value="band">35–65% odds</option><option value="all">All odds</option></select></label><label>Preset name<input id="mn-preset-name" type="text" maxlength="120" placeholder="My parameters"></label><button id="mn-preset-save" type="button">Save preset</button><button id="mn-preset-delete" type="button" disabled>Delete preset</button></div><p id="mn-preset-status" class="muted" role="status">Presets and setup settings are saved in this browser.</p><div class="rule-grid mn-quick-rules">
 ${field('ev','Minimum EV (%)',5)}${field('from','Minutes before kickoff',30)}${field('flat','Stake per trade ($)',100)}${field('bankroll','Starting portfolio ($)',1000)}
 </div><div class="check-grid"><label><input id="mn-probability-range" type="checkbox" checked>Filter quoted probability</label>${field('min-probability','Minimum quoted probability (%)',35,'number','max="100" required')}${field('max-probability','Maximum quoted probability (%)',65,'number','max="100" required')}<label><input id="mn-probability-exempt" type="checkbox" checked>Exempt moneylines / 1x2</label></div><p class="muted">Quoted probability = 100 ÷ decimal odds, before fees. Bounds are inclusive. Polymarket bets are excluded unless enabled in session settings.</p><details><summary>Filters and session settings</summary><div class="rule-grid">
 ${field('name','Session name','','text')}${field('max-ev','Maximum EV (%)',1000)}
 ${field('until','Until minutes before kickoff',0)}
 ${field('delay','Signal must hold (seconds)',0)}
 <label>League<select id="mn-sport"><option value="">All</option><option>nba</option><option>nfl</option><option>ncaab</option><option>ncaaf</option><option>epl</option><option>ucl</option><option>laliga</option><option>tennis</option></select></label>
 ${field('first','First kickoff day (UTC)','','date')}${field('last','Last kickoff day (UTC)','','date')}
 <label>Books (none selected = all allowed)<select id="mn-books" multiple size="5"></select></label><label>Markets (none selected = all)<select id="mn-markets" multiple size="5"></select></label>
 ${field('search','Match / player search','','search')}
 ${field('sources','Minimum fair sources',0)}${field('fair-liq','Minimum fair liquidity ($)',0)}${field('depth','Minimum bet-book liquidity ($)',0)}
 </div><div class="check-grid"><label><input id="mn-include-poly" type="checkbox">Include Polymarket / Poly US bets</label><label><input id="mn-pin" type="checkbox">Pinnacle must be in the fair</label><label><input id="mn-unknown" type="checkbox" checked>Unknown liquidity passes</label><label><input id="mn-cap" type="checkbox">Cap stakes at recorded liquidity</label></div>
 </details><p class="muted">Entries are offered chronologically, once per position at its first qualifying moment. You control exposure by choosing trades. Stakes use the fixed starting portfolio; returns do not compound. Entry prices, results and closing values are frozen when the session starts.</p>
 <button id="mn-start" type="submit">Start manual session</button></form>
 <div id="mn-session" hidden><div class="archive-heading"><h3 id="mn-title"></h3><span id="mn-progress"></span><button id="mn-finish">Finish session</button></div>
 <div id="mn-stage" aria-live="polite"></div><h3>Your portfolio</h3><div id="mn-summary" class="metrics"></div>
 <p class="muted">CLV = after-fee entry odds × closing fair − 1. Portfolio return = realised P/L ÷ starting portfolio. ROI uses settled stakes. Pending trades have no realised P/L; missing closing lines have no CLV unless you supply a closing fair. Override fair after a decision or from the decision log. Reveals can give information about later entries on the same game.</p>
 <details><summary>Decision log</summary><div id="mn-log"></div></details></div>`;
 const el=id=>document.getElementById('mn-'+id),num=id=>Number(el(id).value),multi=id=>Array.from(el(id).selectedOptions,o=>o.value);
 let initialized=false,loading=false,defaults=null,state=null,reveal=false,busy=false,renderVersion=0,marketData=null,noteDraft='',cacheSession='',closeTimer=null,entryTimer=null;
 const STORE='bookviewer.manual.session.v1';
 const PRESETS='bookviewer.manual.presets.v1',DRAFT='bookviewer.manual.setup.v1';
 let presets=[],presetsReady=false;
 const setupFields=()=>Array.from(el('setup').querySelectorAll('input,select')).filter(x=>!['mn-name','mn-presets','mn-preset-name'].includes(x.id));
 function setupValues(){return Object.fromEntries(setupFields().map(x=>[x.id,x.multiple?Array.from(x.selectedOptions,o=>o.value):x.type==='checkbox'?x.checked:x.value]))}
 function applyValues(values){for(const x of setupFields()){if(!Object.hasOwn(values,x.id))continue;const v=values[x.id];if(x.multiple){for(const o of x.options)o.selected=Array.isArray(v)&&v.includes(o.value)}else if(x.type==='checkbox')x.checked=v===true;else x.value=String(v)}}
 function saveDraft(){try{localStorage.setItem(DRAFT,JSON.stringify(setupValues()))}catch{}}
 function presetOptions(){el('presets').innerHTML='<option value="">Current settings</option><option value="band">35–65% odds</option><option value="all">All odds</option>'+presets.map((p,i)=>`<option value="saved-${i}">${esc(p.name)}</option>`).join('')}
 function initPresets(){if(presetsReady)return;presetsReady=true;try{const saved=JSON.parse(localStorage.getItem(PRESETS)||'[]');if(Array.isArray(saved))presets=saved.filter(p=>typeof p.name==='string'&&p.values&&typeof p.values==='object');const draft=JSON.parse(localStorage.getItem(DRAFT)||'null');if(draft)applyValues(draft)}catch{}presetOptions()}
 el('setup').addEventListener('input',e=>{if(!setupFields().includes(e.target))return;el('presets').value='';el('preset-delete').disabled=true;saveDraft()});
 el('presets').onchange=()=>{const key=el('presets').value,saved=key.startsWith('saved-')?presets[Number(key.slice(6))]:null;if(saved){applyValues(saved.values);el('preset-name').value=saved.name}else if(key==='band'||key==='all'){el('probability-range').checked=key==='band';el('min-probability').value=35;el('max-probability').value=65;el('probability-exempt').checked=true}el('preset-delete').disabled=!saved;saveDraft()};
 el('preset-save').onclick=()=>{const name=el('preset-name').value.trim();if(!name){error(Error('Enter a preset name.'));return}const next=presets.filter(p=>p.name!==name);next.push({name,values:setupValues()});try{localStorage.setItem(PRESETS,JSON.stringify(next));presets=next;presetOptions();el('presets').value='saved-'+(presets.length-1);el('preset-delete').disabled=false;el('preset-status').textContent='Saved preset: '+name;error(null);saveDraft()}catch{error(Error('This browser could not save the preset.'))}};
 el('preset-delete').onclick=()=>{const index=Number(el('presets').value.slice(6));if(!el('presets').value.startsWith('saved-'))return;const next=presets.filter((_,i)=>i!==index);try{localStorage.setItem(PRESETS,JSON.stringify(next));presets=next;presetOptions();el('preset-delete').disabled=true;el('preset-status').textContent='Preset deleted.'}catch{error(Error('This browser could not delete the preset.'))}};
 const marketCache=new ManualMarketCache(async(path,signal)=>{
  const r=await fetch('/api/backtest/manual/'+path,{signal,cache:'no-store'}),d=await r.json();
  if(!r.ok){const e=Error(d.error||'Market unavailable');e.retry=d.retry===true;throw e}return d;
 });
 const marketKey=(entry,closing=false)=>state.id+'/market?entry='+encodeURIComponent(entry)+(closing?'&at=close':'');
 function warmNext(){marketCache.warm(state.finished?[]:[state.next,...(state.upcoming||[])].filter(Boolean).map(b=>marketKey(b.id)))}

 async function api(path,body){const r=await fetch('/api/backtest/manual'+path,{cache:'no-store',...(body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})});const d=await r.json();if(!r.ok)throw Error(d.error||'Request failed: '+r.status);return d}
 function remember(){try{localStorage.setItem(STORE,state.id)}catch{}}
 function error(e){el('error').textContent=e?.message||'';const inline=el('dialog-error');if(inline)inline.textContent=e?.message||''}
 async function sessions(){const d=await api('');defaults=d.defaults;
  el('sessions').innerHTML='<option value="">New session</option>'+d.sessions.map(s=>`<option value="${esc(s.id)}">${esc(s.name)} · ${s.decisions.length}/${s.total}${s.finished?' · finished':''}</option>`).join('');
  if(state)el('sessions').value=state.id;
  return d;
 }
 function syncSessionOption(){let option=Array.from(el('sessions').options).find(o=>o.value===state.id);if(!option){option=new Option('',state.id);el('sessions').add(option)}option.textContent=state.name+' · '+state.decisions.length+'/'+state.total+(state.finished?' · finished':'');el('sessions').value=state.id}
 async function refresh(){
  if(initialized||loading)return;loading=true;
  try{const d=await sessions(),meta=d.status.meta||{};
   el('books').innerHTML=(meta.venues||[]).map(b=>`<option value="${esc(b)}" ${/^polymarket/.test(b)?'':'selected'}>${esc(b)}</option>`).join('');
   el('markets').innerHTML=(meta.groups||[]).map(b=>`<option value="${esc(b)}">${esc(b)}</option>`).join('');
   initPresets();
   let id;try{id=localStorage.getItem(STORE)}catch{}
   if(id&&d.sessions.some(s=>s.id===id)){state=await api('/'+id);initialized=true;reveal=false;error(null);render();el('sessions').value=id;return}
   if(!d.status.ready){error(Error('Archive index is loading. This page will retry.'));return}
   initialized=true;error(null);
  }catch(e){error(e)}finally{loading=false}
 }
 function rules(){return {...defaults,min_ev:num('ev')/100,max_ev:num('max-ev')/100,from_minutes:num('from'),until_minutes:num('until'),min_odds:1,max_odds:Number.MAX_VALUE,min_probability:el('probability-range').checked?num('min-probability')/100:0,max_probability:el('probability-range').checked?num('max-probability')/100:0,probability_moneylines_exempt:el('probability-exempt').checked,delay:num('delay'),sport:el('sport').value,books:multi('books'),exclude_books:el('include-poly').checked?[]:['polymarket','polymarket_us'],markets:multi('markets'),first_day:el('first').value,last_day:el('last').value,search:el('search').value,exposure:'none',same_game:'',flat:num('flat'),bankroll:num('bankroll'),stake_mode:'flat',min_sources:num('sources'),min_fair_liq:num('fair-liq'),min_depth:num('depth'),require_pinnacle:el('pin').checked,unknown_depth:el('unknown').checked,cap_depth:el('cap').checked}}
 el('setup').onsubmit=async e=>{e.preventDefault();if(busy)return;busy=true;el('start').disabled=true;
  try{if(el('probability-range').checked&&num('min-probability')>num('max-probability'))throw Error('Minimum quoted probability must not exceed the maximum.');saveDraft();if(!(num('flat')>0&&num('bankroll')>0))throw Error('Stake and starting portfolio must be positive.');state=await api('',{name:el('name').value,rules:rules()});remember();reveal=false;error(null);render();syncSessionOption()}catch(e){error(e)}finally{busy=false;el('start').disabled=false}
 };
 function results(d){const b=d.bet;return `<h3>${d.action==='trade'?'Trade recorded':'Passed · hypothetical result'}</h3><p><strong>${esc(b.outcome)}</strong> · ${esc(b.match)} · ${esc(b.venue)}</p><div class="metrics">${tile('Result',esc(b.status||'Pending'))}${tile(d.action==='trade'?'P/L':'Hypothetical P/L',cash(b.profit),tone(b.profit))}${tile('CLV',pct(b.clv)+(b.close_one_sided?'*':''),tone(b.clv))}${tile(ManualReview.threeWay(b)?'Closing fair · selection':'Closing fair · Yes',b.close_fair==null?'—':OddsDisplay.probability(ManualReview.toBookFair(b,b.close_fair)))}</div><p class="muted">${esc(b.actual||'')}${b.profit==null?' · Settlement pending or unsupported.':''}${b.clv==null?' · No final closing fair recorded.':''}${b.close_method?' · Close: '+esc(b.close_method):''}${b.close_one_sided?' · * One-sided closing quotes; assumed hold.':''}</p>${d.fair_override!=null?'<p class="muted">Manual closing fair applied. Recorded fair: '+pct(ManualReview.toBookFair(b,d.recorded_close_fair))+' · recorded CLV: '+pct(d.recorded_clv)+'</p>':''}${d.note?'<p>Note: '+esc(d.note)+'</p>':''}`}
 const tile=(label,value,cls='')=>`<div><span>${label}</span><strong class="${cls}">${value}</strong></div>`;
 function render(){
  clearTimeout(closeTimer);clearInterval(entryTimer);if(cacheSession!==state.id){marketCache.clear();cacheSession=state.id}marketData=null;noteDraft='';closeReview();const version=++renderVersion;
  if(state.closing_market&&state.decisions.some(d=>d.bet.id===state.closing_market.entry_id))marketCache.prime(marketKey(state.closing_market.entry_id,true),state.closing_market);
  el('setup').hidden=true;el('session').hidden=false;el('export').disabled=false;
  el('title').textContent=state.name;el('progress').textContent=`${state.decisions.length} of ${state.total} reviewed${state.finished?' · finished':''}`;
  el('finish').hidden=state.finished;
  const s=state.summary;
  el('summary').innerHTML=tile('Trades',s.entries)+tile('Passed',state.decisions.filter(d=>d.action==='pass').length)+tile('Settled / pending',s.settled+' / '+s.pending)+tile('Realised P/L',cash(s.profit),tone(s.profit))+tile('Portfolio value',cash(state.bankroll))+tile('Portfolio return',pct(state.return),tone(state.return))+tile('ROI on settled stakes',pct(s.roi),tone(s.roi))+tile('Stake-weighted CLV',pct(state.weighted_clv),tone(state.weighted_clv));
  el('log').innerHTML=state.decisions.length?`<div class="scroll"><table><thead><tr>${['Decision','Entry','Match / outcome','Book','Stake','Result','P/L','CLV','Note'].map(x=>'<th>'+x+'</th>').join('')}</tr></thead><tbody>${state.decisions.slice().reverse().map(d=>{const b=d.bet;return `<tr><td>${esc(d.action)}<small>${esc(when(d.at))}</small></td><td>${esc(when(b.entry_ts))}</td><td>${esc(b.match)}<small>${esc(b.market+' · '+b.outcome)}</small></td><td>${esc(b.venue)}</td><td>${d.action==='trade'?cash(b.stake):'—'}</td><td>${esc(b.status||'Pending')}</td><td>${d.action==='trade'?cash(b.profit):'—'}</td><td>${pct(b.clv)}${d.fair_override!=null?'<small>Manual fair</small>':''}</td><td>${esc(d.note)} <button type="button" data-mn-review="${esc(b.id)}">Review / fair</button></td></tr>`}).join('')}</tbody></table></div>`:'<p class="muted">No decisions yet.</p>';
  el('log').querySelectorAll('[data-mn-review]').forEach(button=>button.onclick=()=>showResult(state.decisions.find(d=>d.bet.id===button.dataset.mnReview)));
  const last=state.decisions.at(-1);
  if(reveal&&last){
   el('stage').innerHTML='<button id="mn-review">View last decision</button>';
   el('review').onclick=()=>showResult(last);showResult(last);return;
  }
  if(!state.next){el('stage').innerHTML='<p class="empty">'+(state.total?'Session finished. Your decisions and portfolio are saved.':'No entries match these rules. Start a new session with a wider date range or different rules.')+'</p>';return}
  const b=state.next;
  el('stage').innerHTML='<p><strong>'+esc(b.outcome)+'</strong> · '+esc(b.match)+'</p><button id="mn-review">Open market inspector</button>';
  marketData=marketCache.peek(marketKey(b.id));el('review').onclick=()=>showEntry(b,version);showEntry(b,version);if(marketData)warmNext();else loadMarket(b,version);
 }
 function closeReview(){const dialog=document.querySelector('#detail');if(dialog.classList.contains('manual-review')){dialog.close();dialog.classList.remove('manual-review')}}
 function showResult(last){
  const closing=marketCache.peek(marketKey(last.bet.id,true));
  window.OpenManualInspector(results(last)+overrideForm(last)+(state.next?'<div class="mn-actions"><button id="mn-next">Next market →</button></div>':'<p>Session finished. Your decisions and portfolio are saved.</p>')+'<div id="mn-closing">'+(closing?window.ManualMarket(last.bet,closing,'',{closing:true}):'<p class="muted">Loading closing market inspector…</p>')+'</div>');
  bindOverride(last);
  if(state.next)el('next').onclick=()=>{reveal=false;render()};
  if(!closing)loadClosing(last.bet,el('closing'));warmNext();
 }
 function overrideForm(d){return `<form id="mn-fair-form" class="detail-mock"><label>Override closing fair (%) · ${ManualReview.threeWay(d.bet)?esc(d.bet.outcome):'order book Yes'}<input id="mn-override-fair" type="number" min="0" max="100" step="any" required value="${d.fair_override==null?'':100*ManualReview.toBookFair(d.bet,d.fair_override)}" placeholder="e.g. 55"></label><button type="submit">Apply fair</button><button id="mn-fair-reset" type="button" ${d.fair_override==null?'disabled':''}>Use recorded fair</button><small class="muted">Enter the fair in the same terms as the order book. CLV is calculated on your bet’s side.</small><p id="mn-fair-error" class="error" role="alert"></p></form>`}
 function bindOverride(d){
  const save=async fair=>{if(busy)return;busy=true;const sessionID=state.id;el('fair-form').querySelectorAll('button').forEach(b=>b.disabled=true);
   try{state=await api('/'+sessionID+'/fair',{entry:d.bet.id,fair:ManualReview.toBetFair(d.bet,fair)});error(null);render();showResult(state.decisions.find(x=>x.bet.id===d.bet.id));syncSessionOption()}catch(e){if(el('fair-error'))el('fair-error').textContent=e.message;el('fair-form')?.querySelectorAll('button').forEach(b=>b.disabled=false)}finally{busy=false}
  };
  el('fair-form').onsubmit=e=>{e.preventDefault();if(el('fair-form').reportValidity())save(num('override-fair')/100)};
  el('fair-reset').onclick=()=>save(null);
 }
 async function loadClosing(b,host){
  clearTimeout(closeTimer);
  try{
   const d=await marketCache.get(marketKey(b.id,true));if(!host.isConnected)return;
   host.innerHTML=window.ManualMarket(b,d,'',{closing:true});
  }catch(e){if(e.name==='AbortError'||!host.isConnected)return;
   host.innerHTML='<p class="muted">'+esc(e.message)+'</p>';
   if(e.retry){closeTimer=setTimeout(()=>{if(host.isConnected)loadClosing(b,host)},5000)}
   else{host.insertAdjacentHTML('beforeend','<button id="mn-close-retry">Retry closing market</button>');el('close-retry').onclick=()=>loadClosing(b,host)}
  }
 }
 function actions(b){return `<div class="detail-mock mn-actions"><button id="mn-trade" ${marketData?'':'disabled'}>Trade ${cash(b.stake)}</button><button id="mn-pass">Pass</button><label><span class="sr-only">Decision note</span><input id="mn-note" type="text" maxlength="4000" value="${esc(noteDraft)}" placeholder="Optional decision note"></label><small class="muted">${state.decisions.length+1} / ${state.total}</small></div><p id="mn-dialog-error" class="error" role="alert"></p>`}
 function showEntry(b,version){
  if(version!==renderVersion)return;
  const html=marketData?window.ManualMarket(b,marketData,actions(b)):'<h2 id="detail-title">'+esc(b.match)+'</h2><p class="detail-bet"><span class="detail-back">BACK</span><strong>'+esc(b.outcome)+'</strong> @ '+OddsDisplay.format(b.odds,'decimal')+'</p><p id="mn-entry-wait" class="muted" role="status">Loading the recorded market at entry…</p>'+actions(b);
  window.OpenManualInspector(html);bindActions();
 }
 function bindActions(){el('trade').onclick=()=>decide('trade');el('pass').onclick=()=>decide('pass');el('note').oninput=e=>{noteDraft=e.target.value}}
 async function loadMarket(b,version){
  clearInterval(entryTimer);const began=Date.now();entryTimer=setInterval(()=>{if(version!==renderVersion){clearInterval(entryTimer);return}const wait=el('entry-wait');if(wait){const seconds=Math.floor((Date.now()-began)/1000);wait.textContent='Loading the recorded market at entry… '+seconds+'s'+(seconds>=10?' · Rebuilding this historical market from disk.':'')}},1000);
  try{
   const d=await marketCache.get(marketKey(b.id));if(version!==renderVersion)return;if(d.entry_id!==b.id)throw Error('Session changed in another tab. Select the saved session to reload.');marketData=d;
   const dialog=document.querySelector('#detail');if(dialog.open&&dialog.classList.contains('manual-review'))showEntry(b,version);
   warmNext();
  }catch(e){if(e.name==='AbortError'||version!==renderVersion)return;error(e);
   const dialog=document.querySelector('#detail');if(dialog.open&&dialog.classList.contains('manual-review')){
    document.querySelector('#detail-content').insertAdjacentHTML('beforeend','<p class="error">'+esc(e.message)+'</p><button id="mn-retry">Retry market</button>');el('retry').onclick=()=>{el('retry').disabled=true;loadMarket(b,version)};
   }
  }finally{if(version===renderVersion)clearInterval(entryTimer)}
 }

 async function decide(action){if(busy)return;busy=true;el('trade').disabled=true;el('pass').disabled=true;const id=state.id;
  try{state=await api('/'+id+'/decision',{entry:state.next.id,action,note:el('note').value});reveal=true;error(null);render();syncSessionOption()}catch(e){error(e);if(el('trade'))el('trade').disabled=!marketData;if(el('pass'))el('pass').disabled=false}finally{busy=false}
 }
 el('finish').onclick=async()=>{if(busy)return;busy=true;try{state=await api('/'+state.id+'/finish',{});error(null);reveal=false;render();syncSessionOption()}catch(e){error(e)}finally{busy=false}};
 el('new').onclick=()=>{if(busy)return;closeReview();clearTimeout(closeTimer);marketCache.clear();renderVersion++;el('session').hidden=true;el('setup').hidden=false;el('sessions').value='';el('export').disabled=true;error(null)};
 el('sessions').onchange=async()=>{if(!el('sessions').value){el('new').click();return}if(busy)return;busy=true;try{state=await api('/'+el('sessions').value);initialized=true;remember();reveal=false;error(null);render()}catch(e){error(e)}finally{busy=false}};
 el('export').onclick=()=>{if(!state)return;const keys=['decision','decided_at','entry_ts','match','market','outcome','venue','odds','net','stake','status','profit','clv','closing_fair','fair_override','recorded_closing_fair','recorded_clv','orderbook_fair_override','note'];const cell=x=>'"'+String(x??'').replace(/^[=+\-@]/,"'$&").replaceAll('"','""')+'"';const rows=state.decisions.map(d=>[d.action,d.at,d.bet.entry_ts,d.bet.match,d.bet.market,d.bet.outcome,d.bet.venue,d.bet.odds,d.bet.net,d.action==='trade'?d.bet.stake:0,d.bet.status,d.action==='trade'?d.bet.profit:null,d.bet.clv,d.bet.close_fair,d.fair_override,d.recorded_close_fair,d.recorded_clv,ManualReview.toBookFair(d.bet,d.fair_override),d.note]);const url=URL.createObjectURL(new Blob([[keys,...rows].map(row=>row.map(cell).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));const a=document.createElement('a');a.href=url;a.download='manual-backtest-'+state.id+'.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)};
 window.ManualView={refresh};
})();
