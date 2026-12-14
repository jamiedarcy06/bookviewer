'use strict';
const ONE_SIDED_TIP='* No two-way price at the close: the closing fair comes from one-sided (Over-only) book quotes, devigged with an assumed hold.';
// Archive & backtest. The replay runs on the server (/api/backtest,
// internal/backtest): a kickoff day of archive is ~800 MB of JSON, far past
// what a browser can load. Rules post there; recent rule sets are precomputed
// whenever the archive republishes.
(function(){
 const odds=(x,available)=>OddsDisplay.odds(x,available),probability=x=>OddsDisplay.probability(x);
 const panel=document.querySelector('#archive-panel');
 const money=x=>x==null?'—':(x<0?'−$':'$')+Math.abs(x).toFixed(2),volume=x=>x==null?'—':'$'+Math.round(Number(x)).toLocaleString('en-AU'),
  percent=x=>x==null?'—':(x*100).toFixed(2)+'%',fixed=(x,n=2)=>x==null?'—':x.toFixed(n),
  escape=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  date=x=>x?new Date(typeof x==='number'?x*1000:x).toLocaleString():'—',
  shortDate=x=>new Date(x*1000).toLocaleString(undefined,{weekday:'short',hour:'numeric',minute:'2-digit'}),
  htmlTable=(heads,body)=>'<div class="scroll"><table><thead><tr>'+heads.map(h=>'<th>'+escape(h)+'</th>').join('')+'</tr></thead><tbody>'+body+'</tbody></table></div>',
  field=(id,label,value,step='any',extra='')=>`<label>${label}<input id="ar-${id}" type="number" min="0" step="${step}" value="${value}" ${extra}></label>`,
  check=(id,label,on)=>`<label class="check"><input id="ar-${id}" type="checkbox" ${on?'checked':''}>${label}</label>`;
 panel.innerHTML=`<div class="archive-heading"><h2>Archive & backtest</h2><button id="ar-reset">Reset rules</button><button id="ar-reload">Re-read archive</button><button id="ar-csv">Export bets (CSV)</button></div>
 <p id="ar-coverage" role="status">Loading…</p>
 <p id="ar-build" class="error" role="status" style="display:none"></p>
 <details open><summary>Entry rules</summary><div class="rule-grid">
 ${field('ev','Minimum EV (%)',5,'0.5')}${field('cap-ev','Maximum EV (%)',1000)}${field('from','From minutes before start',30,'5')}${field('until','Until minutes before start',0,'1')}
 ${field('min-odds','Minimum decimal odds',1,'0.05')}${field('max-odds','Maximum decimal odds',1000)}${field('delay','Signal must hold (seconds)',0,'1')}
 <label>Exposure<select id="ar-exposure"><option value="net">One net position per category</option><option value="line">One position per line</option><option value="none">No limit</option></select></label>
 <label title="Every directional bet backs a team: its moneyline/spread, its team total Over, its players' Overs, the other team's players' Unders. Game totals etc. are never limited.">Same-game lean<select id="ar-same-game"><option value="">Off</option><option value="book">Per book (first bet on a book fixes its team; other books may hedge)</option><option value="game">Per game (first bet fixes the team everywhere)</option></select></label>
 <label>League<select id="ar-sport"><option value="">All</option><option>nba</option><option>nfl</option><option>ncaab</option><option>ncaaf</option><option>epl</option><option>ucl</option><option>laliga</option><option>tennis</option></select></label>
 <label>First kickoff day (UTC)<input id="ar-first-day" type="date"></label><label>Last kickoff day (UTC)<input id="ar-last-day" type="date"></label>
 <label>Books to bet (Ctrl / ⌘ for several)<select id="ar-books" multiple size="5"></select></label><label>Markets (none = all)<select id="ar-markets" multiple size="5"></select></label>
 <label>Match / player search<input id="ar-search" type="search"></label>
 </div><p class="muted">Each bet is taken at the first moment it qualifies inside the window, at the price then. <b>One net position per category</b>: per game, a market (moneyline, line, total, …) or one player's stat, across every alternate line, holds at most one net position. A second Over is refused; an Under offsets it to zero (then either side may be taken again), but never on a book that holds the Over it offsets. A refused bet is taken later if it still qualifies once its category frees up.</p></details>
 <details open><summary>Confidence barriers</summary><div class="rule-grid">
 ${field('fair-liq','Fair-source liquidity, total ($)',0,'50')}${field('liq-each','…or per source at least ($)',0,'50')}${field('liq-n','…on this many sources',0,'1')}
 ${field('min-sources','Minimum fair sources',0,'1')}${field('pin-limit','Minimum Pinnacle limit ($)',0,'50')}${field('max-spread','Maximum source spread (¢; blank = any)','','0.5')}${field('max-dis','Maximum source disagreement (¢; blank = any)','','0.5')}
 ${field('depth','Minimum bet-book liquidity at this EV ($)',0,'50')}
 </div><div class="check-grid">${check('pinnacle','Pinnacle must be in the fair',false)}${check('unknown','Unknown bet-book liquidity passes',true)}</div>
 <p class="muted" id="ar-liq-note">Fair-source liquidity is each exchange in the fair value's two-sided top of book (the smaller of its best bid and best ask size), summed. It is recorded in buckets ($25, 50, 100, 250, 500, 1k, 2.5k, 5k, 10k…), so a rule reads as “at least”. Pinnacle has no ladder; its limit is the separate rule. Bet-book liquidity is the book's own ladder at this EV; the Australian books publish none, so it is unknown for them.</p></details>
 <details><summary>Fair sources (re-weighting)</summary><div class="rule-grid">
 <label title="venue=multiplier, comma separated: sportradar=1 switches it back on, pinnacle=0.5 halves it, kalshi=0 drops it. Unnamed sources keep what the live pricing settings gave them then.">Source weights<input id="ar-weights" type="text" placeholder="e.g. sportradar=1, pinnacle=0.5" spellcheck="false"></label>
 </div><div class="check-grid">${check('reweight','Re-price the fair from recorded source votes',false)}</div>
 <p class="muted" id="ar-reweight-note">Re-prices every stretch's fair value from the sources' recorded votes (mid, bid/ask, weight), with the live model's own blend, under these multipliers. Exact for every stretch the archive kept (the recorded model priced it at EV ≥ 0%); a stretch it priced below 0% isn't in the archive, so a change can't find those. Needs an archive built since 2026-11-22 (source votes); older archives refuse it.</p></details>
 <details open><summary>Staking</summary><div class="rule-grid">
 <label>Stake<select id="ar-mode"><option value="flat">Flat</option><option value="kelly">Kelly (fixed bankroll)</option></select></label>
 ${field('flat','Flat stake ($)',100,'10')}${field('bankroll','Kelly bankroll ($)',1000,'100')}${field('kelly','Kelly fraction',.25,'0.05','max="1"')}${field('shrink','EV multiplier',1,'0.05','max="1"')}
 </div><div class="check-grid">${check('cap-depth','Cap stake at recorded bet-book liquidity',false)}</div></details>
 <p id="ar-error" class="error" role="alert"></p>
 <div id="ar-summary"></div>
 <h3>Equity by game <small id="ar-curve-note"></small></h3><div id="ar-chart" class="eq-chart"></div>
 <details><summary>Equity table</summary><div id="ar-curve-table"></div></details>
 <h3>Breakdown</h3><div class="archive-display"><label>By<select id="ar-by"><option value="book">Book</option><option value="market">Market</option><option value="league">League</option><option value="ev">EV at entry</option><option value="entry">Entry time</option><option value="lean">Same-game lean</option><option value="close">Closing line source</option></select></label></div><div id="ar-breakdown"></div>
 <h3>Bets</h3><div class="archive-display"><label>Result<select id="ar-status"><option value="">All</option><option value="settled">Settled / void</option><option value="pending">Pending / unsupported</option><option value="won">Won</option><option value="lost">Lost</option></select></label></div>
 <div id="ar-table"></div><div class="pager"><button id="ar-prev">Previous</button><span id="ar-page"></span><button id="ar-next">Next</button></div>
 <details><summary>Statistical assumptions</summary><p class="muted">Expected P/L is the model's: stake × (net odds × fair − 1). σ treats one game's same market-side (alternate rungs and books) as perfectly correlated and everything else as independent; props within one game are correlated in reality, so the band is too narrow. The game-clustered z uses game-level residuals. The equity curve settles each game at once in kickoff order (ties alphabetical). Drawdown is in entry order. Settlement, closing values and how long a price lasted never select an entry.</p></details>`;
 const el=id=>document.querySelector('#ar-'+id),num=id=>Number(el(id).value),optional=id=>el(id).value===''?null:Number(el(id).value),multi=id=>Array.from(el(id).selectedOptions,o=>o.value);
 const STORE='bookviewer.backtest.rules.v1';
 let result=null,meta=null,rows=[],page=0,sort='entry_ts',descending=true,seq=0,timer=null,booksSeeded=false,loaded=false;
 function rules(){
  const cents=id=>optional(id)==null?null:optional(id)/100;
  return {min_ev:num('ev')/100,max_ev:num('cap-ev')/100,from_minutes:num('from'),until_minutes:num('until'),min_odds:num('min-odds'),max_odds:num('max-odds'),delay:num('delay'),
   sport:el('sport').value,books:multi('books'),exclude_books:[],markets:multi('markets'),first_day:el('first-day').value,last_day:el('last-day').value,search:el('search').value,
   exposure:el('exposure').value,same_game:el('same-game').value,min_sources:num('min-sources'),require_pinnacle:el('pinnacle').checked,min_pin_limit:num('pin-limit'),max_spread:cents('max-spread'),max_disagreement:cents('max-dis'),
   min_fair_liq:num('fair-liq'),min_fair_liq_each:num('liq-each'),min_liq_sources:num('liq-n'),min_depth:num('depth'),unknown_depth:el('unknown').checked,cap_depth:el('cap-depth').checked,
   stake_mode:el('mode').value,flat:num('flat'),bankroll:num('bankroll'),kelly:num('kelly'),shrink:num('shrink'),
   ...sourceWeights()};
 }
 // "sportradar=1, pinnacle=0.5" -> {reweight, source_weights}; re-weighting is
 // on with the box ticked (or any weight given).
 function sourceWeights(){
  const text=el('weights').value.trim(),weights={};
  for(const item of text?text.split(/[\s,;]+/).filter(Boolean):[]){
   const m=item.match(/^([a-z0-9_]+)=([0-9]*\.?[0-9]+)$/i);
   if(!m)throw Error('Source weights: write venue=multiplier, e.g. sportradar=1 ("'+item+'" is not)');
   weights[m[1].toLowerCase()]=Number(m[2]);
  }
  const on=el('reweight').checked||Object.keys(weights).length>0;
  return on?{reweight:true,source_weights:weights}:{};
 }
 // Restores a saved form (ids -> values), never the server's rule object.
 function save(){const form={};for(const x of panel.querySelectorAll('.rule-grid input,.rule-grid select,.check-grid input'))form[x.id]=x.type==='checkbox'?x.checked:x.multiple?multi(x.id.slice(3)):x.value;try{localStorage.setItem(STORE,JSON.stringify(form))}catch{}}
 function restore(){let form=null;try{form=JSON.parse(localStorage.getItem(STORE)||'null')}catch{}if(!form)return;for(const [id,v] of Object.entries(form)){const x=document.getElementById(id);if(!x)continue;if(x.type==='checkbox')x.checked=!!v;else if(x.multiple)x.dataset.saved=JSON.stringify(v);else x.value=v}}
 function options(id,values,selectedFn){const x=el(id);const saved=x.dataset.saved?JSON.parse(x.dataset.saved):null;const current=multi(id);x.innerHTML=values.map(v=>`<option value="${escape(v)}" ${(saved?saved.includes(v):current.length?current.includes(v):selectedFn(v))?'selected':''}>${escape(v)}</option>`).join('');delete x.dataset.saved}
 async function run(){
  const mine=++seq;el('error').textContent='';
  try{
   const body=JSON.stringify(rules());
   const response=await fetch('/api/backtest',{method:'POST',headers:{'Content-Type':'application/json'},body});
   const data=await response.json();if(mine!==seq)return;
   buildNote(data.build);
   if(response.status===202){el('coverage').textContent='Building the backtest index from the archive'+(data.status?.progress?' ('+data.status.progress+')':'')+'… first load takes about a minute.';timer=setTimeout(run,5000);return}
   if(!response.ok)throw Error(data.error||'Backtest unavailable');
   result=data.result;result.curve=result.curve||[];result.bets=result.bets||[];result.breakdowns=result.breakdowns||{};meta=result.meta;
   const m=meta;
   el('coverage').textContent=`Archive generated ${date(m.generated_at)} · recorded through ${date(m.recorded_through)} · ${m.positions.toLocaleString()} positions (${m.points.toLocaleString()} stretches within ${data.max_hours} h of kickoff at EV ≥ ${(data.floor*100).toFixed(0)}%) · kickoff days ${m.days.slice().reverse().join(', ')} · replay ${result.compute_ms.toFixed(0)} ms.`;
   // Only when there are stretches and none carries it: an archive with no
   // stretches yet (mid-rebuild) is the build note's to explain, not this.
   const noLiq=m.points>0&&!m.liq_recorded,note=el('liq-note');
   if(note.dataset.text==null)note.dataset.text=note.textContent;
   note.classList.toggle('error',noLiq);
   note.textContent=noLiq?'No fair-source liquidity is recorded in this archive, so any fair-liquidity barrier above $0 rejects every bet.':note.dataset.text;
   const rn=el('reweight-note'),rw=result.reweight;
   if(rn.dataset.text==null)rn.dataset.text=rn.textContent;
   rn.classList.toggle('error',!!rw&&rw.no_votes>0);
   rn.textContent=rw?`Re-weighted ${Object.keys(rw.weights||{}).length?Object.entries(rw.weights).map(([v,x])=>v+' × '+x).join(', '):'(recorded multipliers)'}: ${rw.repriced.toLocaleString()} stretches re-priced, ${rw.dropped.toLocaleString()} lost a usable fair`+
    (rw.no_votes?`, ${rw.no_votes.toLocaleString()} recorded before source votes (skipped)`:'')+`; closing fair re-priced for ${rw.close_new} bets, kept as recorded for ${rw.close_kept}. ${rw.note}`:rn.dataset.text;
   draw();
  }catch(e){if(mine===seq){el('error').textContent=e.message}}
 }
 // research/build_status.json: a journal replay in progress (first build or a
 // model change). While a new model replays, the page keeps serving the
 // previous model's archive (staging) until the new one catches up.
 function buildNote(b){
  const x=el('build');
  if(b&&b.model_behind&&b.caught_up&&!b.staging){
   x.textContent='This archive is built with the model pinned on '+date(b.pinned_at)+' ('+b.profile+'); the model code has changed since ('+b.model_current+'). Live pricing settings (pricing.json) still apply as recorded. To rebuild under the current code: python scripts/go_operations.py rebuild-archive (about 40 h; this archive stays up until the new one catches up).';
   x.classList.remove('error');x.classList.add('muted');x.style.display='';return}
  x.classList.add('error');x.classList.remove('muted');
  if(!b||(b.caught_up&&!b.staging)){x.style.display='none';return}
  const pct=b.head>0?Math.min(100,b.seq/b.head*100):null,
   rate=b.first_seq!=null&&b.updated>b.process_started?(b.seq-b.first_seq)/(b.updated-b.process_started):0,
   eta=rate>0&&b.head>b.seq?(b.head-b.seq)/rate/3600:null,
   progress=(pct!=null?pct.toFixed(1)+'% of the journal':'')+' (replayed through '+date(b.replayed_through)+')'+
    (eta!=null?', about '+(eta<1?Math.max(1,Math.round(eta*60))+' min':eta.toFixed(eta<10?1:0)+' h')+' to go':'');
  x.textContent=b.staging
   ?'Showing the archive built with the previous model ('+b.serving+'). The current model ('+b.profile+') is replaying the journal in the background: '+progress+'. It replaces this archive once caught up.'
   :'The archive is being rebuilt from the journal after a model change: '+progress+'. Games the replay has not reached yet have no bets until it does.';
  x.style.display='';
 }
 function schedule(){clearTimeout(timer);save();timer=setTimeout(()=>{page=0;run()},250)}
 const metric=(title,value,tone='')=>`<div><span>${title}</span><strong class="${tone}">${value}</strong></div>`,tone=x=>x>0?'positive':x<0?'error':'';
 function draw(){
  const s=result.summary,b=result.blocked||{};
  el('summary').innerHTML='<div class="metrics">'+metric('Bets / settled / pending',`${s.entries} / ${s.settled} / ${s.pending}`)+metric('W / L / void',`${s.won} / ${s.lost} / ${s.voids}`)+metric('Staked',money(s.stake))+metric('P/L',money(s.profit),tone(s.profit))+metric('ROI',percent(s.roi),tone(s.roi))+metric('Model expected',money(s.expected))+metric('P/L − expected',(s.model_z==null?'—':s.model_z.toFixed(2)+'σ')+' · clustered '+(s.clustered_z==null?'—':s.clustered_z.toFixed(2)))+metric('Avg EV / CLV',percent(s.avg_ev)+' / '+percent(s.avg_clv),tone(s.avg_clv))+metric('Beat close',percent(s.beat_close))+metric('Games',s.games)+metric('Drawdown',money(s.drawdown))+metric('Hedges / refused',`${s.hedges} / ${Object.values(b).reduce((a,x)=>a+x,0)}`)+'</div>'+
   (Object.keys(b).length?'<p class="muted">Refused and never taken: '+Object.entries(b).map(([k,v])=>`${v} ${escape(k)}`).join(', ')+'.</p>':'');
  chart(result.curve);
  el('curve-table').innerHTML=htmlTable(['#','Kickoff','Game','Bets','Staked','Game P/L','Expected','Equity','Expected equity','±1σ'],result.curve.map((g,i)=>`<tr><td>${i+1}</td><td>${escape(date(g.start))}</td><td>${escape(g.match)}${g.pending?` <small>${g.pending} unsettled</small>`:''}</td><td>${g.bets}</td><td>${money(g.stake)}</td><td class="${tone(g.profit)}">${money(g.profit)}</td><td>${money(g.expected)}</td><td>${money(g.equity)}</td><td>${money(g.expected_equity)}</td><td>${money(g.sigma)}</td></tr>`).join(''));
  breakdown();table();
 }
 function breakdown(){
  const list=result.breakdowns[el('by').value]||[];
  el('breakdown').innerHTML=htmlTable(['Group','Bets','Settled','W / L','Staked','P/L','ROI','Expected','z','Avg EV','Avg CLV','Beat close'],list.map(({key,summary:s})=>`<tr><td>${escape(key)}</td><td>${s.entries}</td><td>${s.settled}</td><td>${s.won} / ${s.lost}</td><td>${money(s.stake)}</td><td class="${tone(s.profit)}">${money(s.profit)}</td><td>${percent(s.roi)}</td><td>${money(s.expected)}</td><td>${s.model_z==null?'—':s.model_z.toFixed(2)}</td><td>${percent(s.avg_ev)}</td><td class="${tone(s.avg_clv)}">${percent(s.avg_clv)}</td><td>${percent(s.beat_close)}</td></tr>`).join(''));
 }
 // Equity curve: one step per resolved game; the model's expectation with its
 // ±1σ / ±2σ band behind it. Crosshair snaps to the nearest game.
 function chart(curve){
  const box=el('chart');
  if(!curve.length){box.innerHTML='<p class="empty">No settled games under these rules.</p>';el('curve-note').textContent='';return}
  el('curve-note').textContent=`${curve.length} games, settled at kickoff order`;
  const W=Math.max(320,box.clientWidth||900),H=300,L=64,R=110,T=14,B=30,pts=[{equity:0,expected_equity:0,sigma:0}].concat(curve);
  const ys=pts.flatMap(p=>[p.equity,p.expected_equity+2*p.sigma,p.expected_equity-2*p.sigma]);
  let lo=Math.min(0,...ys),hi=Math.max(0,...ys);const pad=(hi-lo)*.06||1;lo-=pad;hi+=pad;
  const x=i=>L+(W-L-R)*i/(pts.length-1),y=v=>T+(H-T-B)*(hi-v)/(hi-lo);
  const step=Math.pow(10,Math.floor(Math.log10((hi-lo)/4))),nice=[1,2,5,10].map(m=>m*step).find(s=>(hi-lo)/s<=6)||step*10;
  let grid='';for(let v=Math.ceil(lo/nice)*nice;v<=hi;v+=nice)grid+=`<line x1="${L}" x2="${W-R}" y1="${y(v)}" y2="${y(v)}" class="eq-grid${Math.abs(v)<nice/1e6?' eq-zero':''}"/><text x="${L-6}" y="${y(v)+3}" class="eq-axis" text-anchor="end">${money(v).replace('.00','')}</text>`;
  let xt='',lastTick='';const every=Math.max(1,Math.ceil((pts.length-1)/6));for(let i=1;i<pts.length;i+=every){const t=shortDate(pts[i].start);if(t===lastTick)continue;lastTick=t;xt+=`<text x="${x(i)}" y="${H-10}" class="eq-axis" text-anchor="middle">${escape(t)}</text>`}
  const band=k=>pts.map((p,i)=>`${i?'L':'M'}${x(i)},${y(p.expected_equity+k*p.sigma)}`).join('')+pts.slice().reverse().map((p,j)=>`L${x(pts.length-1-j)},${y(p.expected_equity-k*p.sigma)}`).join('')+'Z';
  const line=key=>pts.map((p,i)=>`${i?'L':'M'}${x(i)},${y(p[key])}`).join('');
  const last=pts[pts.length-1];
  box.innerHTML=`<div class="eq-legend"><span><i class="eq-key eq-key-actual"></i>Actual P/L</span><span><i class="eq-key eq-key-model"></i>Model expected</span><span><i class="eq-key eq-key-band"></i>±1σ / ±2σ</span></div>
  <svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" role="img" aria-label="Equity curve: actual P/L ${money(last.equity)} against model expected ${money(last.expected_equity)} over ${curve.length} games">
  <path d="${band(2)}" class="eq-band2"/><path d="${band(1)}" class="eq-band1"/>${grid}${xt}
  <path d="${line('expected_equity')}" class="eq-model"/><path d="${line('equity')}" class="eq-actual"/>
  <text x="${x(pts.length-1)+8}" y="${y(last.equity)+4}" class="eq-label">Actual ${money(last.equity)}</text>
  <text x="${x(pts.length-1)+8}" y="${y(last.expected_equity)+4+(Math.abs(y(last.equity)-y(last.expected_equity))<14?14:0)}" class="eq-label">Model ${money(last.expected_equity)}</text>
  <line class="eq-cross" x1="0" x2="0" y1="${T}" y2="${H-B}" visibility="hidden"/><circle class="eq-dot" r="5" visibility="hidden"/>
  <rect x="${L}" y="${T}" width="${W-L-R}" height="${H-T-B}" fill="transparent" class="eq-hit"/></svg><div class="eq-tip" hidden></div>`;
  const svg=box.querySelector('svg'),cross=svg.querySelector('.eq-cross'),dot=svg.querySelector('.eq-dot'),tip=box.querySelector('.eq-tip');
  svg.querySelector('.eq-hit').addEventListener('pointermove',e=>{
   const r=svg.getBoundingClientRect(),px=(e.clientX-r.left)*W/r.width,i=Math.max(1,Math.min(pts.length-1,Math.round((px-L)/((W-L-R)/(pts.length-1))))),g=pts[i];
   cross.setAttribute('x1',x(i));cross.setAttribute('x2',x(i));cross.setAttribute('visibility','visible');dot.setAttribute('cx',x(i));dot.setAttribute('cy',y(g.equity));dot.setAttribute('visibility','visible');
   tip.hidden=false;tip.innerHTML=`<b>${escape(g.match)}</b><br><small>Game ${i} · ${escape(date(g.start))} · ${g.bets} bets</small><br>Game P/L <b class="${tone(g.profit)}">${money(g.profit)}</b> (expected ${money(g.expected)})<br>Equity <b>${money(g.equity)}</b> · model ${money(g.expected_equity)} ± ${money(g.sigma)}`;
   const left=x(i)*r.width/W;tip.style.left=Math.min(left+12,r.width-240)+'px';tip.style.top='34px';
  });
  svg.querySelector('.eq-hit').addEventListener('pointerleave',()=>{cross.setAttribute('visibility','hidden');dot.setAttribute('visibility','hidden');tip.hidden=true});
 }
 const columns=[['entry_ts','Entry / kickoff'],['sport','League'],['match','Match'],['outcome','Market / outcome'],['venue','Book'],['odds','Odds / net'],['fair','Fair'],['ev','EV'],['fair_liq','Fair liq.'],['stake','Stake'],['status','Result'],['profit','P/L'],['clv','CLV']];
 function table(){
  const mode=el('status').value;
  rows=result.bets.filter(b=>!mode||(mode==='settled'?b.profit!=null:mode==='pending'?b.profit==null:b.status===mode));
  rows.sort((a,b)=>{const x=a[sort],y=b[sort];return (typeof x==='number'&&typeof y==='number'?x-y:x==null?-1:y==null?1:String(x).localeCompare(String(y)))*(descending?-1:1)||a.id.localeCompare(b.id)});
  page=Math.max(0,Math.min(page,Math.ceil(rows.length/100)-1));
  const body=rows.slice(page*100,(page+1)*100).map(b=>`<tr data-archive="${escape(b.id)}" tabindex="0" role="button"><td>${escape(date(b.entry_ts))}<br><small>${escape(date(b.start))} · ${Math.round((b.start-b.entry_ts)/60)} min before</small></td><td>${escape(b.sport.toUpperCase())}</td><td>${escape(b.match)}</td><td>${escape(b.market)}<br>${escape(b.outcome)}${b.hedge?' <small>hedge</small>':''}${b.pro?` <small>${b.lean==='against'?'vs lean · ':''}for ${escape(b.pro)}</small>`:''}</td><td>${escape(b.venue)}</td><td>${odds(b.odds,b.depth)} / ${odds(b.net)}</td><td>${probability(b.fair)}</td><td>${percent(b.ev)}</td><td>${volume(b.fair_liq)}</td><td>${money(b.stake)}${b.capped?' (capped)':''}</td><td>${escape(b.status)}<br><small>${escape(b.actual)}</small></td><td class="${tone(b.profit)}">${money(b.profit)}</td><td class="${tone(b.clv)}"${b.close_one_sided?` title="${escape(ONE_SIDED_TIP)}"`:''}>${percent(b.clv)}${b.close_one_sided?'*':''}</td></tr>`).join('');
  el('table').innerHTML=rows.length?'<div class="scroll"><table><thead><tr>'+columns.map(([k,label])=>`<th><button data-sort="${k}">${label}${sort===k?(descending?' ↓':' ↑'):''}</button></th>`).join('')+'</tr></thead><tbody>'+body+'</tbody></table></div>':'<p class="empty">No bets meet these rules.</p>';
  el('page').textContent=`${rows.length?page*100+1:0}–${Math.min(rows.length,(page+1)*100)} of ${rows.length}`;el('prev').disabled=page===0;el('next').disabled=(page+1)*100>=rows.length;
 }
 async function detail(id){
  const b=rows.find(x=>x.id===id);if(!b)return;
  const content=document.querySelector('#detail-content');
  const cells=(...values)=>'<tr>'+values.map(x=>'<td>'+(x&&typeof x==='object'?x.html:escape(x))+'</td>').join('')+'</tr>';
  // Header: who/what in two short lines, the numbers as tiles, provenance as tooltips.
  const book=typeof bookName==='function'?bookName(b.venue):b.venue,mkt=typeof marketName==='function'?marketName(b.market):b.market;
  const icon=typeof bookIcon==='function'?bookIcon(b.venue):'';
  const mins=Math.round((b.start-b.entry_ts)/60),consensus=b.close_method&&b.close_method!=='blend';
  const tile=(label,value,cls='',tip='')=>`<div${tip?` title="${escape(tip)}"`:''}><span>${label}</span><strong class="${cls}">${value}</strong></div>`;
  const status=String(b.status||'').toLowerCase(),badge=status==='won'?'ar-won':status==='lost'?'ar-lost':'ar-other';
  const P2=x=>(100*x).toFixed(2),yv=window.OrderBook?OrderBook.yesView(b.side,b.net,b.fair):{kind:'',price:null,fair:null,edge:null};
  const fairTip=`Fair sources: ${(b.sources||[]).join(', ')||'—'} · fair liquidity ${volume(b.fair_liq)}`;
  content.innerHTML=`<div class="ar-head"><h2>${escape(b.match)}</h2><span class="ar-badge ${badge}">${escape(b.status||'—')}${b.actual?' · '+escape(b.actual):''}</span></div>`+
   `<p class="ar-sub"><strong>${escape(b.outcome)}</strong> <span class="muted">· ${escape(mkt)} · ${icon}${escape(book)} · ${escape(date(b.entry_ts))}, ${mins} min before kickoff</span></p>`+
   '<div class="detail-stats">'+
    tile('Stake',money(b.stake))+
    // Order-book terms (Yes = side 0): backing side 1 is a bid of 1 - 1/net.
    tile(`${escape(book)} ${yv.kind}`,yv.price!=null?`${P2(yv.price)} <small>@${odds(b.odds,b.depth)}</small>`:'—','',`${b.outcome} @ ${b.odds} (net ${b.net})`)+
    tile('Fair → close',`${yv.fair!=null?P2(yv.fair):'—'} → ${b.close_fair!=null?P2(b.side===0?b.close_fair:1-b.close_fair):'—'}${consensus?' <small>*</small>':''}`,'',fairTip+(consensus?' · * close from '+(b.close_method==='consensus'?'books consensus (exchanges too wide)':b.close_method):''))+
    tile('Edge',yv.edge!=null?`${yv.edge>0?'+':''}${(100*yv.edge).toFixed(2)}c`:'—',tone(yv.edge),'Cents past the fair, in the order book\'s terms')+
    tile('EV',percent(b.ev),tone(b.ev),fairTip)+
    tile('CLV',percent(b.clv)+(b.close_one_sided?' <small>*</small>':''),tone(b.clv),b.close_one_sided?ONE_SIDED_TIP:'')+
    tile('P/L',money(b.profit),tone(b.profit))+
   '</div><div id="ar-inspect"></div><p class="muted" id="ar-stretches">Loading recorded stretches…</p>';
  document.querySelector('#detail').showModal();
  // The market as the live inspector showed it at the entry and at the close.
  if(window.ArchiveInspect)window.ArchiveInspect(b,content.querySelector('#ar-inspect'));
  try{
   const r=await fetch('/api/backtest/bet?id='+encodeURIComponent(id)),d=await r.json();if(!r.ok)throw Error(d.error);
   content.querySelector('#ar-stretches').outerHTML=`<h3>Recorded stretches</h3><p class="muted">Stretches within ${d.max_hours} h of kickoff at EV ≥ ${(d.floor*100).toFixed(0)}% (the backtest index). Times are journal availability. ${d.path.length>500?'Showing the first 500 of '+d.path.length+'.':''}</p>`+
    htmlTable(['From','Until','Odds / net','Fair','EV','Bet-book depth','Fair sources','Fair liquidity','Spread / disagreement'],d.path.slice(0,500).map(p=>cells(date(p.from),date(p.to),{html:odds(p.odds,p.depth)+' / '+odds(p.net)},{html:probability(p.fair)},percent(p.ev),volume(p.depth),(p.q?.src||[]).join(', '),p.q?.liq?Object.entries(p.q.liq).map(([v,x])=>v+' '+volume(x)).join(', '):'—',p.q?`${p.q.spread==null?'—':(p.q.spread*100).toFixed(1)+'¢'} / ${(p.q.dis*100).toFixed(1)}¢`:'—')).join(''));
  }catch(e){const m=content.querySelector('#ar-stretches');if(m)m.textContent='Stretches unavailable: '+e.message}
 }
 panel.addEventListener('change',e=>{if(e.target.id==='ar-by')breakdown();else if(e.target.id==='ar-status'){page=0;table()}else schedule()});
 panel.addEventListener('input',e=>{if(e.target.matches('.rule-grid input[type=number],#ar-search'))schedule()});
 panel.addEventListener('click',e=>{const sortButton=e.target.closest('[data-sort]'),row=e.target.closest('[data-archive]');if(sortButton){descending=sort===sortButton.dataset.sort?!descending:true;sort=sortButton.dataset.sort;table()}else if(row)detail(row.dataset.archive)});
 panel.addEventListener('keydown',e=>{const row=e.target.closest('[data-archive]');if(row&&(e.key==='Enter'||e.key===' ')){e.preventDefault();detail(row.dataset.archive)}});
 el('prev').onclick=()=>{page--;table()};el('next').onclick=()=>{page++;table()};
 el('reload').onclick=async()=>{await fetch('/api/backtest?reload=1');setTimeout(run,3000)};
 el('reset').onclick=()=>{try{localStorage.removeItem(STORE)}catch{}location.reload()};
 el('csv').onclick=()=>{
  const keys=['entry_ts','start','sport','match','market','outcome','venue','odds','net','fair','ev','fair_liq','stake','status','profit','clv','hedge'];
  const cell=v=>'"'+(typeof v==='number'?String(v):String(v??'').replace(/^[=+\-@]/,"'$&")).replaceAll('"','""')+'"';
  const csv=[keys.join(','),...rows.map(b=>keys.map(k=>cell(b[k])).join(','))].join('\r\n');
  const url=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'})),a=document.createElement('a');a.href=url;a.download='bookviewer-backtest.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
 };
 window.addEventListener('resize',()=>{if(result&&!panel.hidden)chart(result.curve)});
 // First load: fetch the index status for the book/market lists, then run.
 async function load(){
  if(loaded){run();return}
  try{
   const r=await fetch('/api/backtest'),d=await r.json();
   if(r.status===202){el('coverage').textContent='Building the backtest index from the archive'+(d.status?.progress?' ('+d.status.progress+')':'')+'… first load takes about a minute.';setTimeout(load,5000);return}
   if(!r.ok)throw Error(d.error||'Backtest unavailable');
   const m=d.result.meta;restore();
   options('books',m.venues,v=>!/^polymarket/.test(v));options('markets',m.groups,()=>false);
   loaded=true;run();
  }catch(e){el('error').textContent=e.message;el('coverage').textContent='No archive published yet. Live recording continues independently.'}
 }
 window.ArchiveView={refresh:load};
})();
