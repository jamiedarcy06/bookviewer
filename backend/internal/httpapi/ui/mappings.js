'use strict';
// Mapping failures: native market names a feed dropped, and player names
// only one book uses on a game (usually a misspelling that splits a player).
(function(){
 const panel=document.querySelector('#mappings-panel');
 const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const ago=x=>{const s=(Date.now()-new Date(x))/1000;return s<90?Math.round(s)+'s ago':s<5400?Math.round(s/60)+'m ago':Math.round(s/3600)+'h ago'};
 const table=(heads,rows)=>'<div class="scroll"><table><thead><tr>'+heads.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr></thead><tbody>'+(rows.join('')||'<tr><td colspan="'+heads.length+'" class="muted">None</td></tr>')+'</tbody></table></div>';
 // Names that look like a player prop; everything else is shown on request.
 const playerish=/player|points|pts|rebound|assist|three|steal|block|pra|double|yards|reception|touchdown|\btd|passing|rushing|receiving|interception|completion|attempt|scorer|\d+\+/i;
 const live=/^live\b|in-play|in play/i;
 const bookLabel=x=>(typeof bookName==='function'?bookName(x):x);
 let report=null,loading=false;
 panel.innerHTML=`<div class="archive-heading"><h2>Mappings</h2><span id="mp-at" class="muted"></span><button id="mp-reload">Refresh</button></div>
 <p class="muted">What the feeds read but could not line up. <b>Orphan players</b>: a name only one book uses on a game while other books price that game's props. Usually it's the same player spelt differently, so his rows never meet. <b>Unmapped markets</b>: a book's market name that maps to nothing and never reaches the board (counted since the server started; TAB, Ladbrokes, PointsBet, BetR, Sportsbet and Kambi report these).</p>
 <div class="check-grid"><label>League <select id="mp-sport"><option value="">All</option><option value="nba">NBA</option><option value="nfl">NFL</option><option value="ncaab">NCAAB</option><option value="ncaaf">NCAAF</option><option value="epl">EPL</option><option value="ucl">Champions League</option><option value="laliga">La Liga</option><option value="tennis">Tennis</option></select></label>
 <label>Book <select id="mp-book"><option value="">All</option></select></label>
 <label>Search <input id="mp-search" type="search" placeholder="name or market"></label>
 <label class="check"><input id="mp-suggested" type="checkbox" checked>Orphans with a likely match only</label>
 <label class="check"><input id="mp-player" type="checkbox" checked>Player-looking markets only</label>
 <label class="check"><input id="mp-live" type="checkbox">Include live markets</label></div>
 <p id="mp-error" class="error" role="alert"></p>
 <h3 id="mp-orphans-title">Orphan players</h3><div id="mp-orphans"></div>
 <h3 id="mp-unmapped-title">Unmapped markets</h3><div id="mp-unmapped"></div>`;
 const el=id=>panel.querySelector('#mp-'+id);
 function render(){
  if(!report)return;
  const sport=el('sport').value,book=el('book').value,q=el('search').value.trim().toLowerCase();
  const orphans=report.orphans.filter(o=>(!sport||o.sport===sport)&&(!book||o.venue.split(',').includes(book))&&(!el('suggested').checked||o.suggestion)&&(!q||(o.subject+' '+(o.suggestion||'')+' '+o.match).toLowerCase().includes(q)));
  const unmapped=report.unmapped.filter(u=>(!sport||u.sport===sport)&&(!book||u.venue===book)&&(!el('player').checked||playerish.test(u.market))&&(el('live').checked||!live.test(u.market))&&(!q||(u.market+' '+(u.sample||'')).toLowerCase().includes(q)));
  el('orphans-title').textContent='Orphan players ('+orphans.length+')';
  el('unmapped-title').textContent='Unmapped markets ('+unmapped.length+')';
  el('orphans').innerHTML=table(['Book','League','Match','Starts','Name on this book','Markets','Likely the same as','Books using that','Similarity'],orphans.slice(0,500).map(o=>'<tr><td>'+esc(o.venue.split(',').map(bookLabel).join(', '))+'</td><td>'+esc(o.sport.toUpperCase())+'</td><td>'+esc(o.match)+'</td><td>'+esc(new Date(o.start).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}))+'</td><td><b>'+esc(o.subject)+'</b></td><td class="muted">'+esc((o.markets||[]).join(', '))+'</td><td>'+esc(o.suggestion||'—')+'</td><td>'+(o.suggested_by||'')+'</td><td>'+(o.score?Math.round(o.score*100)+'%':'')+'</td></tr>'));
  el('unmapped').innerHTML=table(['Book','League','Market name','Example selection','Times seen','Last seen'],unmapped.slice(0,1000).map(u=>'<tr><td>'+esc(bookLabel(u.venue))+'</td><td>'+esc(u.sport.toUpperCase())+'</td><td><b>'+esc(u.market)+'</b></td><td class="muted">'+esc(u.sample||'')+'</td><td>'+u.seen+'</td><td>'+esc(ago(u.last_seen))+'</td></tr>'));
 }
 async function refresh(){
  if(loading)return;loading=true;el('error').textContent='';
  try{
   const r=await fetch('/api/mappings',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
   report=await r.json();report.orphans=report.orphans||[];report.unmapped=report.unmapped||[];
   const books=[...new Set([...report.orphans.flatMap(o=>o.venue.split(',')),...report.unmapped.map(u=>u.venue)])].sort(),cur=el('book').value;
   el('book').innerHTML='<option value="">All</option>'+books.map(b=>'<option value="'+esc(b)+'">'+esc(bookLabel(b))+'</option>').join('');el('book').value=books.includes(cur)?cur:'';
   el('at').textContent='Built '+new Date(report.at).toLocaleTimeString();render();
  }catch(e){el('error').textContent='Could not load mappings: '+e.message}
  finally{loading=false}
 }
 for(const id of ['sport','book','suggested','player','live'])el(id).addEventListener('change',render);
 el('search').addEventListener('input',render);el('reload').addEventListener('click',refresh);
 window.MappingsView={refresh};
})();
