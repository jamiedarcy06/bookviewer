'use strict';
// One active-view request at a time. Filters operate on the loaded snapshot.
const $=s=>document.querySelector(s);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const stampFormat=new Intl.DateTimeFormat('en-AU',{timeZone:'Australia/Sydney',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',hour12:false});
const validDate=x=>x&&!String(x).startsWith('0001-')&&Number.isFinite(Date.parse(x));
const date=x=>validDate(x)?stampFormat.format(new Date(x)):'Not loaded';
const pct=x=>Number.isFinite(x)?(100*x).toFixed(2)+'%':'—';
const odds=(x,available)=>OddsDisplay.odds(x,available);
const probability=x=>OddsDisplay.probability(x);
const money=x=>x==null?'—':'$'+Number(x).toFixed(2);
const volume=x=>x==null||!Number.isFinite(Number(x))?'—':'$'+Math.round(Number(x)).toLocaleString('en-AU');
const names={pinnacle:'Pinnacle',sportsbet:'Sportsbet',polymarket:'Polymarket',polymarket_us:'Poly US',kalshi:'Kalshi',fourcasters:'4casters',fourcodds:'4codds*',bestbook:'BestBook*',unabated:'Unabated*',novig:'Novig',betfair:'Betfair',ladbrokes:'Ladbrokes AU',tab:'TAB',tabtouch:'TABtouch',betr:'BetR',unibet:'Unibet',pointsbet:'PointsBet AU'};
Object.assign(names,{ladbrokesuk:'Ladbrokes UK',pointsbetca:'PointsBet CA',picktheodds:'PickTheOdds',prophetx:'ProphetX',fanduel:'FanDuel',draftkings:'DraftKings',betmgm:'BetMGM',fanatics:'Fanatics',hardrock:'Hard Rock',thescore:'theScore',bovada:'Bovada',betonline:'BetOnline',caesars:'Caesars',sportradar:'Sportradar'});
const bookName=x=>names[x]||String(x).replace(/\b\w/g,c=>c.toUpperCase());
const bookIcon=(b,feeds=[])=>{const region=({ladbrokes:'AU',ladbrokesuk:'UK',pointsbet:'AU',pointsbetca:'CA'})[b],icon=BookIcons[({ladbrokesuk:'ladbrokes',pointsbetca:'pointsbet'})[b]||b];return '<span class="book-icon">'+(icon?'<img class="book-favicon" src="/icons/'+esc(icon)+'" alt="'+esc(bookName(b))+'" width="18" height="18">':'<span class="book-initials">'+esc(bookName(b).slice(0,3))+'</span>')+(region?'<span class="book-region">'+region+'</span>':'')+(feeds.length?'<span class="book-feed">'+esc(feeds.join('/'))+'</span>':'')+'</span>'};
// Colour by the underlying book, including prices republished by odds screens.
const bookOdds=(book,value,available)=>{
 const key=({ladbrokesuk:'ladbrokes',pointsbetca:'pointsbet'})[book]||book;
 return '<span class="book-odds" data-book-color="'+esc(OddsModel.bookID(key))+'">'+odds(value,available)+'</span>';
};
const marketName=x=>x==='match_winner'?'Moneyline':String(x).replace(/^(nba|nfl|ncaab|ncaaf|epl|ucl|laliga|tennis)_/,'').replace(/_/g,' ').replace(/\b\w/g,c=>c.toUpperCase());
// What the bet is, in full: a player prop names its stat ("Anthony Black Rebounds
// Over 4.5", not "Anthony Black Over 4.5"); any other market names itself after
// the outcome ("Lakers -3.5 · 1H Line").
const betName=(m,outcome)=>{
 if(String(m.key).includes('_player_')){
  const subject=m.subject||'',stat=OddsModel.propName(m.key);
  return subject&&outcome.toLowerCase().startsWith(subject.toLowerCase()+' ')?subject+' '+stat+' '+outcome.slice(subject.length+1):outcome+' · '+stat;
 }
 return outcome+' · '+marketName(m.key);
};
let view='ev',sport='',page=0,sort='ev',descending=true,paused=false,timer=null,controller=null,generation=0;
let data=[],health=null,healthAt=0,loadedAt=null,loaded=false,tableSignature='',bookSignature='',searchTimer=null;
let gridEV=new Map();
// Paged odds screen: the board is ~40k markets (~150MB), so fetch the fixture
// list and only the shown match's markets. Filters other than league/start
// apply within the match. Local too since 2026-11-27: the whole-board download
// every 5s was a quarter of the server's remaining view-building work.
// PUBLIC (<html data-paged>, set by the public gateway) only slows the refresh.
const PAGED=true,PUBLIC=document.documentElement.dataset.paged==='1';
let fixtureList=[],pagedFixture='',pagedNav=false;
let calendarDay='',requestedFixture='';
function pagedList(){
 const now=Date.now(),until=now+24*3600000;
 return fixtureList.filter(f=>(!sport||f.sport===sport)&&Date.parse(f.start)>now&&Date.parse(f.start)<=until);
}
function pagedRows(markets){
 const shown=OddsModel.group(markets).find(g=>g.fixture.id===pagedFixture);
 return pagedList().map(f=>f.id===pagedFixture&&shown?shown:{fixture:f,sections:[]});
}
function pagedLoad(){generation++;controller?.abort();controller=null;clearTimeout(timer);const p=paused;paused=false;refresh();paused=p}
// Open mock bets by market:side:book (from /api/mockbets?keys=1), to flag the
// rows already taken; refreshed with the board and with each inspector poll.
let mockIndex=new Map();
function setMockIndex(keys){mockIndex=new Map();for(const k of keys||[]){const id=k.market_id+':'+k.side+':'+k.venue;if(!mockIndex.has(id))mockIndex.set(id,[]);mockIndex.get(id).push(k)}}
const mocksFor=(market,side,book)=>mockIndex.get(market+':'+side+':'+book)||[];
// Bet-log flags by +EV row id (/api/bet-log/ev-flags, private: the public board
// 404s it and shows every row). taken = this exact market/side/book is logged,
// so the row is hidden; related = the same selection of the game is logged at
// another book or line, so the row is kept with a warning.
let evFlags={taken:{},related:{}},takenHidden=0,evGames=new Map();
// Power-conference college teams by display name (/api/college/power), for the
// +EV board's College filter. Rows' match is "NameA v NameB" from the same names.
let powerTeams=null;
function powerCount(r){const set=powerTeams?.[r.sport];if(!set)return -1;return String(r.match||'').split(' v ').filter(n=>set.has(n)).length}
const loggedTitle=list=>list.map(b=>'Already bet: '+bookName(b.book)+' · '+b.selection+' ('+marketName(b.market)+') · $'+b.stake+' @ '+b.price+' · '+date(b.created_at)).join('\n');
const relatedFlag=list=>list?.length?'<span class="dup-flag" title="'+esc(loggedTitle(list)+'\nSame selection as this row, at another book or line')+'">⚠</span>':'';
async function refreshEvFlags(){if(view!=='ev')return;try{evFlags=await get('/api/bet-log/ev-flags');render()}catch{}}
globalThis.refreshEvFlags=refreshEvFlags;
const dur=s=>{s=Math.max(0,Math.round(s));return s<60?s+'s':s<3600?Math.floor(s/60)+'m '+String(s%60).padStart(2,'0')+'s':Math.floor(s/3600)+'h '+String(Math.floor(s%3600/60)).padStart(2,'0')+'m'};
// A book is only read when its feed polls: the move happened between the last
// read at the old price (still_at) and the first at the new one (seen_at).
function moveAfter(placed,mv){const p=Date.parse(placed),lo=Math.max(0,(Date.parse(mv.still_at)-p)/1000),hi=Math.max(0,(Date.parse(mv.seen_at)-p)/1000);return hi-lo<=2?dur(hi):dur(lo)+'–'+dur(hi)}
// A book that stops quoting within 5 min of the start and never comes back
// went off for the game (server: mockbets.KickoffWindow), not pulled it.
const moveText=mv=>mv.to?OddsDisplay.format(mv.from,'decimal')+' → '+OddsDisplay.format(mv.to,'decimal'):OddsDisplay.format(mv.from,'decimal')+(mv.kickoff?' → off at kickoff':' → pulled');
const realMoves=k=>(k.moves||0)-(k.last_move?.kickoff?1:0);
function mockTitle(list){return list.map(k=>'Mock bet @ '+OddsDisplay.format(k.odds,'decimal')+' · '+ago(k.placed_at)+(k.first_move?' · book moved '+moveText(k.first_move)+' '+moveAfter(k.placed_at,k.first_move)+' after'+(k.moves>1?' · '+k.moves+' moves, now '+(k.current?OddsDisplay.format(k.current,'decimal'):k.last_move?.kickoff?'off at kickoff':'pulled'):''):' · book unchanged')).join('\n')}
const mockFlag=list=>list.length?'<span class="mock-flag'+(list.some(k=>realMoves(k)>0)?' mock-moved':'')+'" title="'+esc(mockTitle(list))+'">M</span>':'';
const expandedLines=new Set();
const PAGE_SIZE=100;
function table(head,rows){return '<div class="scroll"><table><thead><tr>'+head.map(x=>'<th>'+esc(x)+'</th>').join('')+'</tr></thead><tbody>'+rows.join('')+'</tbody></table></div>'}
async function get(path,signal){const r=await fetch(path,{signal,cache:'no-store'});if(!r.ok)throw Error('Request failed: '+r.status);return r.json()}
function text(selector,value){const el=$(selector);if(el.textContent!==value)el.textContent=value}
function status(message,error=false){text('#status',message);$('#status').className=error?'error':'positive'}
function healthStatus(){if(!health)return;status((health.mode==='demo'?'DEMO · ':'')+(health.ready?'Recording':'Starting / attention needed')+' · '+health.markets+' markets',!health.ready)}
// Public odds screen: ~1MB gzipped per NBA match over the funnel, so every 15s, not 5s.
function schedule(){clearTimeout(timer);if(!paused&&!document.hidden)timer=setTimeout(refresh,PUBLIC&&view==='markets'?15000:5000)}
async function refresh(){
 clearTimeout(timer);
 if(paused||document.hidden||controller)return;
 const request=new AbortController(),version=generation,target=view;controller=request;
 try{
  // Health is independent of the board and need only be fetched every 15 seconds.
  if(!health||Date.now()-healthAt>15000||target==='health'){
   const h=await get('/api/health',request.signal);if(version!==generation)return;health=h;healthAt=Date.now();
   for(const b of h.picktheodds_books||[])names[b.id]=b.name;
  }
  healthStatus();
  if(target==='archive'){ArchiveView.refresh();return}
  if(target==='manual'){ManualView.refresh();return}
  if(target==='mappings'){MappingsView.refresh();return}
  if(target==='betlog'){BetLogView.refresh();return}
  let payload;
  if(target==='health')payload=health.sources||[];
  else if(target==='calendar')payload=await get('/api/fixtures',request.signal);
  else if(target==='markets'){
   if(PAGED){
    fixtureList=await get('/api/fixtures',request.signal);if(version!==generation)return;
    if(!pagedList().some(f=>f.id===pagedFixture))pagedFixture=pagedList()[0]?.id||'';
   }
   const want=PAGED?pagedFixture:null;
   const [markets,ev,keys]=await Promise.all([want===''?[]:get('/api/markets'+(want?'?fixture='+encodeURIComponent(want):''),request.signal),get('/api/ev?min_ev=0',request.signal),get('/api/mockbets?keys=1',request.signal).catch(()=>null)]);
   if(keys)setMockIndex(keys);
   payload=markets.map(OddsModel.expand);
   if(version!==generation)return;
   gridEV=OddsModel.evIndex(payload,ev.rows||[]);
  }else{
   const [p,keys,flags]=await Promise.all([get(target==='history'?'/api/history':target==='mockbets'?'/api/mockbets':'/api/ev?min_ev=0'+(target==='ev'&&$('#ev-game').value?'&focus_game='+encodeURIComponent($('#ev-game').value):''),request.signal),target==='ev'?get('/api/mockbets?keys=1',request.signal).catch(()=>null):null,target==='ev'?get('/api/bet-log/ev-flags',request.signal).catch(()=>null):null]);
   payload=p;if(keys)setMockIndex(keys);if(flags)evFlags=flags;
  }
  if(version!==generation)return;
  data=(target==='ev'||target==='parlays'?payload.rows:payload)||[];
  loadedAt=target==='ev'||target==='parlays'?payload.at:new Date().toISOString();loaded=true;
  updateBooks();render();updateStamp();
 }catch(e){if(e.name!=='AbortError'){status(e.message+' · retrying in 5s',true);text('#updated',loadedAt?'Refresh failed · retaining snapshot from '+date(loadedAt):'Unable to load board · retrying')}}
 finally{if(controller===request)controller=null;if(version===generation)schedule()}
}
function updateStamp(){text('#updated',(paused?'Paused · snapshot ':'Updated ')+date(loadedAt))}
function updateBooks(){
 if(view==='calendar')return;
 const books=[...new Set(view==='markets'?data.flatMap(m=>Object.keys(m.displayQuotes)):data.map(r=>r.venue))].sort(OddsModel.bookOrder);
 const signature=books.join('|');if(signature===bookSignature)return;bookSignature=signature;
 const selected=$('#book').value;$('#book').innerHTML='<option value="">All books</option>'+books.map(b=>'<option value="'+esc(b)+'">'+esc(bookName(b))+'</option>').join('');
 $('#book').value=books.includes(selected)?selected:'';
}
const gameKey=r=>r.match+'|'+r.start;
function gameOptions(){
 const select=$('#ev-game'),chosen=select.value,games=[...evGames].sort((a,b)=>Date.parse(a[1].start)-Date.parse(b[1].start)||a[1].match.localeCompare(b[1].match));
 // A picked game that stops passing (started, or out of the window) stays listed at 0.
 if(chosen&&!evGames.has(chosen)){const [match,start]=[chosen.slice(0,chosen.lastIndexOf('|')),chosen.slice(chosen.lastIndexOf('|')+1)];games.push([chosen,{match,start,sport:'',n:0}])}
 const options='<option value="">All games</option>'+games.map(([k,g])=>'<option value="'+esc(k)+'">'+esc((g.sport?g.sport.toUpperCase()+' · ':'')+g.match+' · '+date(g.start)+' ('+g.n+')')+'</option>').join('');
 if(select._options!==options){select.innerHTML=options;select._options=options;select.value=chosen}
}
function matchesMarket(key,filter){return !filter|| (filter==='match_winner'?key===filter:filter==='line'?/(^|_)line$/.test(key):filter==='total'?key.includes('total'):key.includes('player'))}
function filtered(){
 const term=$('#search').value.trim().toLowerCase(),book=$('#book').value,market=$('#market').value;
 const evView=view==='ev',now=Date.now(),until=now+(evView?Number($('#ev-window').value)||24:24)*3600000,minEV=Number($('#min-ev').value)/100,minConf=Number($('#min-conf').value)||0,side=$('#ev-side').value,game=evView?$('#ev-game').value:'',power=evView?$('#ev-power').value:'';
 takenHidden=0;if(evView)evGames=new Map();
 const probabilityFilter=view==='ev'&&$('#odds-range').checked,exemptMoneylines=$('#odds-range-exempt').checked,
  minProbability=Number($('#odds-range-min').value)/100,maxProbability=Number($('#odds-range-max').value)/100;
 return data.filter(r=>{
  const f=view==='markets'?r.fixture:r;
  if(view==='health')return true;
  if(sport&&f.sport!==sport)return false;
  const start=Date.parse(f.start);
  if(view!=='history'&&view!=='mockbets'&&(start<=now||start>until))return false;
  const key=view==='markets'?r.key:r.market;
  if(!matchesMarket(key,market))return false;
  if(probabilityFilter&&!(exemptMoneylines&&['match_winner','epl_result','ucl_result','laliga_result'].includes(key))&&
     !(1/r.odds>=minProbability-1e-12&&1/r.odds<=maxProbability+1e-12))return false;
  if(book&&(view==='markets'?!r.displayQuotes[book]:r.venue!==book))return false;
  if(view!=='markets'&&view!=='mockbets'&&r.ev<minEV)return false;
  if((view==='ev'||view==='history')&&side&&outcomeSide(r.outcome)!==side)return false;
  if((view==='ev'||view==='history')&&minConf>0&&!(r.confidence?.score>=minConf))return false;
  if(power&&(r.sport==='ncaab'||r.sport==='ncaaf')){const n=powerCount(r);if(n>=0&&n<(power==='both'?2:1))return false}
  if(term&&![r.match,f.name_a,f.name_b,key,marketName(key),r.subject,r.outcome].join(' ').toLowerCase().includes(term))return false;
  if(!evView)return true;
  if(evFlags.taken?.[r.id]){takenHidden++;return false}
  // Every other filter applies first, so each game's count is what picking it shows.
  const g=gameKey(r),seen=evGames.get(g);
  if(seen)seen.n++;else evGames.set(g,{match:r.match,start:r.start,sport:r.sport,n:1});
  return !game||g===game;
 });
}
const columns=[['ev','EV'],['confidence','Conf'],['sport','League'],['match','Match'],['start','Starts · Sydney'],['market','Market / selection'],['venue','Book'],['odds','Odds'],['fair','Fair'],['kelly','½ Kelly'],['depth','Depth']];
function compare(a,b){
 let x=a[sort],y=b[sort];
 if(sort==='confidence'){x=a.confidence?.score;y=b.confidence?.score}
 if(sort==='start'){x=Date.parse(x);y=Date.parse(y)}
 // Unknown depth always follows recorded values, in either direction.
 if(x==null||y==null)return x==null?(y==null?0:1):-1;
 return (typeof x==='number'?x-y:String(x).localeCompare(String(y)))*(descending?-1:1)||String(a.id).localeCompare(String(b.id));
}
const NUMERIC_COLUMNS=new Set(['ev','confidence','odds','fair','kelly','depth']);
// Confidence (fair.Rate on the server): 0-100 from source agreement, a
// reference crossing the price, a sharp anchor, source breadth and depth.
function confidenceCell(c){
 if(!c)return '<td class="num muted" title="No confidence recorded">—</td>';
 const tier=c.score>=70?'conf-high':c.score>=45?'conf-mid':'conf-low';
 const tip=['Confidence '+c.score.toFixed(0)+' / 100',
  'Agree: '+c.beats+' of '+c.sources+' fair source'+(c.sources===1?'':'s')+' call it +EV ('+Math.round(c.agree*100)+'% of weight) · '+(35*c.agree).toFixed(0)+'/35',
  'Crosses: '+(c.cross?.length?c.cross.map(bookName).join(', ')+' already pay more · 15/15':'none · 0/15'),
  'Anchor: '+(c.sharp?'sharp book in fair · 15/15':'no sharp book'),
  'Breadth: '+c.sources+' source'+(c.sources===1?'':'s')+' · '+(10*Math.min(c.sources,4)/4).toFixed(1)+'/10',
  'Liquidity: '+c.liquid.toFixed(0)+'/25'].join('\n');
 return '<td class="num" title="'+esc(tip)+'"><span class="conf '+tier+'">'+c.score.toFixed(0)+'</span>'+(c.cross?.length?'<small>✕ '+esc(c.cross.map(bookName).join(', '))+'</small>':'')+'</td>';
}
// Over/Under side of an outcome label ("Over 221.5", "LeBron James Under 25.5").
function outcomeSide(label){return /\bover\b/i.test(label||'')?'over':/\bunder\b/i.test(label||'')?'under':''}
function evRows(rows){
 return rows.map(r=>({key:view==='history'?r.id+':'+r.computed:r.id,market:r.market_id,book:r.venue,side:r.side,html:
  '<td class="num ev-cell">'+(view==='ev'?relatedFlag(evFlags.related?.[r.id]):'')+mockFlag(mocksFor(r.market_id,r.side,r.venue))+pct(r.ev)+'</td>'+confidenceCell(r.confidence)+'<td><span class="league">'+esc(r.sport.toUpperCase())+'</span></td><td><strong>'+esc(r.match)+'</strong></td><td class="num">'+esc(date(r.start))+'</td><td>'+esc(marketName(r.market))+'<small>'+esc(r.outcome)+'</small></td><td>'+esc(bookName(r.venue))+'</td><td class="num"><strong>'+bookOdds(r.venue,r.odds,r.depth)+'</strong></td><td class="num">'+probability(r.fair)+'</td><td class="num">'+money(r.kelly*500)+'</td><td class="num" title="'+(r.depth==null?'No recorded liquidity':'Stakeable at the quoted price')+'">'+volume(r.depth)+'</td>'}));
}
function gridRows(fixtures,books){
 const rows=[],span=4+books.length;
 const positiveMarkets=new Set([...gridEV.keys()].map(k=>k.split(':')[0]));
 const band=(key,label,kind,extra='')=>rows.push({key,html:'<td colspan="'+span+'" class="'+kind+'">'+label+extra+'</td>'});
 const hasEV=m=>positiveMarkets.has(m.id);
 function pair(m,coverage,alternate=false,rowKey=m.id,mainInLadder=false){
  const entries=Object.entries(m.displayQuotes),summary=OddsModel.stats(m),player=m.key.includes('_player_');
  const halves=fn=>OddsModel.sides(m).map(fn).join('');
  const half=(side,html,classes='',attrs='')=>'<div class="pair-leg '+classes+'" data-pair-side="'+side+'" '+attrs+'>'+html+'</div>';
  const selection=side=>{
   const label=OddsModel.selection(m,side);
   if(player){const subject=m.subject||'';const short=subject&&label.toLowerCase().startsWith(subject.toLowerCase()+' ')?label.slice(subject.length+1):label;return OddsModel.propName(m.key)+' · '+short;}
   return label;
  };
  rows.push({key:rowKey,market:m.id,html:
   '<td class="pinned selection paired '+(alternate?'alternate':'')+(mainInLadder?' ladder-main':'')+'"'+(mainInLadder?' title="Main line"':'')+'>'+halves(side=>half(side,'<strong>'+esc(selection(side))+'</strong>','','title="'+esc(selection(side))+'"'))+'</td>'+
   '<td class="num best-line paired">'+halves(side=>{
    const leaders=entries.filter(([b,q])=>!OddsModel.isReference(b)&&q.legs[side]?.odds>1&&q.legs[side].odds===summary.best[side]).map(([b])=>b);
    return half(side,'<strong>'+odds(summary.best[side])+'</strong><span class="best-books">'+leaders.map(b=>bookIcon(b)).join('')+'</span>','','title="'+esc(leaders.map(bookName).join(', '))+'"');
   })+'</td>'+
   '<td class="num paired" title="Mean implied probability; exchanges wider than 7pp excluded">'+halves(side=>half(side,odds(summary.average[side])))+'</td>'+
   '<td class="num" title="Hold of the best price for every outcome across all books at this exact rung, including reference-only books; not a bettable +EV signal">'+pct(summary.hold)+'</td>'+
   books.map(b=>{
    const q=m.displayQuotes[b];
    return '<td class="num paired">'+halves(side=>{
     const l=q?.legs[side];if(!l||!(l.odds>1))return coverage[b]?.[side]?half(side,'—','muted'):half(side,'','unlisted','title="No listings for this side in this market category"');
     const ev=gridEV.get(m.id+':'+side+':'+b),screen=q.source!==b;
     const delayed=Date.now()-Date.parse(q.observed)>5*60*1000;
     const title=bookName(b)+' \u00b7 '+l.label+' \u00b7 observed '+date(q.observed)+(screen?' \u00b7 via '+bookName(q.source):'')+(ev>0?' \u00b7 EV '+pct(ev):'');
     return half(side,mockFlag(screen?[]:mocksFor(m.id,side,b))+'<span class="price">'+bookOdds(b,l.odds,l)+'</span>',delayed?'delayed-quote':ev>0?'ev-cell':l.odds===summary.best[side]&&!OddsModel.isReference(b)?'top-price':'','data-quote-book="'+esc(screen?'':b)+'" title="'+esc(title)+'"');
    })+'</td>';
   }).join('')});
 }
 for(const f of fixtures){
  band('fixture:'+f.fixture.id,esc(f.fixture.name_a+' v '+f.fixture.name_b),'fixture-band','<span>'+esc(f.fixture.sport.toUpperCase()+' · '+date(f.fixture.start)+' Sydney')+'</span>');
  for(const section of f.sections){
   const positive=OddsModel.sectionHasEV(section,gridEV);
   band('section:'+f.fixture.id+':'+section.label,esc(section.label),'section-band'+(positive?' section-positive':''),positive?'<span>+EV</span>':'');
   for(const family of section.families){
    const coverage=OddsModel.coverage(family);
    pair(family.main,coverage);
    if(!family.alternates.length)continue;
    const key=f.fixture.id+':'+family.id,open=expandedLines.has(key),positive=family.alternates.some(hasEV);
    band('alts:'+key,'<button data-expand="'+esc(key)+'" aria-expanded="'+open+'">'+(open?'▾':'▸')+' '+esc((family.label.includes('_player_')?OddsModel.propName(family.label):marketName(family.label)))+' · '+family.alternates.length+' alternate lines'+(positive?' <b>+EV</b>':'')+'</button>','alternate-band'+(positive?' section-positive':''));
    // The expanded ladder includes the main line in line order (it also stays pinned above).
    if(open)for(const m of [family.main,...family.alternates].sort((a,b)=>(a.line??0)-(b.line??0)||a.id.localeCompare(b.id)))
     m===family.main?pair(m,coverage,true,'ladder-main:'+m.id,true):pair(m,coverage,true);
   }
  }
 }
 return rows;
}
// Preserve the scroll container and unchanged row nodes, including keyboard focus.
function patchTable(signature,heads,rows,grid=false){
 if(tableSignature!==signature){
  $('#content').innerHTML='<div class="scroll"><table class="'+(grid?'odds-grid':'')+'"><thead><tr>'+heads+'</tr></thead><tbody></tbody></table></div>';
  tableSignature=signature;
 }else if($('#content thead tr').innerHTML!==heads){
  $('#content thead tr').innerHTML=heads;
 }
 const tbody=$('#content tbody'),existing=new Map(Array.from(tbody.children,tr=>[tr.dataset.key,tr]));
 let cursor=tbody.firstElementChild;
 for(const row of rows){
  let tr=existing.get(row.key);existing.delete(row.key);
  if(!tr){tr=document.createElement('tr');tr.dataset.key=row.key;tr.tabIndex=0}
  if(row.mock)tr.dataset.mock=row.mock;else delete tr.dataset.mock;
  if(row.market){tr.dataset.market=row.market;tr.dataset.book=row.book||'';tr.dataset.side=row.side??'';tr.setAttribute('aria-label','Inspect market')}else{delete tr.dataset.market;tr.removeAttribute('tabindex')}
  if(tr._html!==row.html){tr.innerHTML=row.html;tr._html=row.html}
  if(tr!==cursor)tbody.insertBefore(tr,cursor);cursor=tr.nextElementSibling;
 }
 for(const tr of existing.values())tr.remove();
}
function render(){
 if(!loaded||view==='archive'||view==='manual'||view==='mappings'||view==='betlog')return;
 if(view==='parlays'){ParlayView.render($('#content'),data,{esc,bookName,pct,money,date,betName,at:loadedAt});text('#count','Different games only');return}
 if(view==='calendar'){
  const result=CalendarView.render(data,{sport,term:$('#search').value,day:calendarDay});
  const el=$('#content');if(el._calendarHTML!==result.html){el.innerHTML=result.html;el._calendarHTML=result.html}
  text('#count',result.count+' '+(result.count===1?'game':'games'));return;
 }
 const started=performance.now(),markets=filtered(),rows=view==='markets'?(PAGED?pagedRows(markets):OddsModel.group(markets)):markets,limit=view==='markets'?1:PAGE_SIZE;
 if(view==='markets'&&requestedFixture){const at=rows.findIndex(r=>r.fixture.id===requestedFixture);if(at>=0)page=at;requestedFixture=''}
 if(view!=='markets'&&view!=='health'&&view!=='mockbets')rows.sort(compare);
 
 if(view==='markets'&&PAGED){
  // Stay on the shown match across refreshes and filter changes; prev/next/
  // the picker (pagedNav) move to another, whose markets are then fetched.
  const at=rows.findIndex(r=>r.fixture.id===pagedFixture);
  if(!pagedNav&&at>=0)page=at;
  pagedNav=false;
 }
 page=Math.max(0,Math.min(page,Math.ceil(rows.length/limit)-1));
 if(view==='markets'&&PAGED&&rows.length&&rows[page].fixture.id!==pagedFixture){pagedFixture=rows[page].fixture.id;setTimeout(pagedLoad,0)}
 const visible=rows.slice(page*limit,(page+1)*limit);
 if(view==='markets'){const select=$('#fixture');const options=rows.map((f,i)=>'<option value="'+i+'">'+esc(f.fixture.name_a+' v '+f.fixture.name_b+' · '+date(f.fixture.start))+'</option>').join('');if(select._options!==options){select.innerHTML=options;select._options=options}select.value=String(page)}
 if(view==='ev')gameOptions();
 text('#count',rows.length.toLocaleString()+(view==='markets'?' matches':view==='health'?' sources':view==='mockbets'?' mock bets'+mockSummary(rows):' opportunities')+(view==='ev'&&takenHidden?' · '+takenHidden+' already bet hidden':''));
 $('#prev').disabled=page===0;$('#next').disabled=(page+1)*limit>=rows.length;
 text('#page',(rows.length?page*limit+1:0)+'–'+Math.min(rows.length,(page+1)*limit)+' of '+rows.length.toLocaleString());
 if(!rows.length){
  const message=data.length?'No rows match these filters. Reset filters to see the full board.':view==='markets'?'Waiting for fixtures starting within 24 hours.':view==='health'?'Waiting for feeds to report.':view==='mockbets'?'No mock bets yet. Open a price in the market inspector and press Mock bet.':'No +EV opportunities right now. The odds screen shows available markets.';
  if(tableSignature!=='empty:'+message){$('#content').innerHTML='<p class="empty">'+message+'</p>';tableSignature='empty:'+message}
 }else if(view==='markets'){
  // Choose columns from the entire filtered set so they stay stable across pages.
  const books=[...new Set(markets.flatMap(m=>Object.keys(m.displayQuotes)))].sort(OddsModel.bookOrder);
  const matchBooks=OddsModel.fixtureBooks(visible[0]);
  const matchMarkets=markets.filter(m=>m.fixture.id===visible[0].fixture.id);
  const heads='<th class="pinned">Market / selection</th><th class="num" title="Best line">Best</th><th class="num" title="Average implied probability; exchange width ≤ 7pp">Avg</th><th class="num" title="Combined hold of best outcome prices">Hold %</th>'+books.map(b=>{const missing=!matchBooks.has(b),feeds=OddsModel.feedLabels(missing?markets:matchMarkets,b),label=bookName(b)+(feeds.length?' · Feed: '+feeds.join(' / '):'')+(missing?' · No prices for this match':'');return '<th class="book-heading'+(missing?' match-unlisted':'')+'" title="'+esc(label)+'" aria-label="'+esc(label)+'">'+bookIcon(b,feeds)+'</th>'}).join('');
  patchTable('markets:'+books.join('|'),heads,gridRows(visible,books),true);
 }else if(view==='health'){
  const heads=['Source','Last success · Sydney','Fixtures','Quotes','Stale quotes','Fetch','Status','Last error · Sydney'].map(h=>'<th>'+h+'</th>').join('');
  patchTable('health',heads,visible.map(r=>({key:r.venue,html:'<td>'+esc(bookName(r.venue))+'</td><td>'+esc(date(r.last_success))+'</td><td>'+r.fixtures+'</td><td>'+r.quotes+'</td><td>'+r.stale_quotes+'</td><td>'+r.duration_ms+' ms</td><td class="muted">'+(r.venue==='bestbook'&&health.bestbook_stream&&!health.bestbook_stream.enabled?'Disabled':r.disabled?'Disabled':r.in_flight?'Fetching…':validDate(r.last_success)?'Idle':'Waiting')+(r.venue==='bestbook'&&health.bestbook_stream?' <button type="button" data-bestbook-enable="'+(!health.bestbook_stream.enabled)+'" aria-label="'+(health.bestbook_stream.enabled?'Disable':'Enable')+' BestBook">'+(health.bestbook_stream.enabled?'Disable':'Enable')+'</button>':'')+'</td><td class="'+(r.last_error?'error':'muted')+'">'+(r.last_error?'<small>'+esc(date(r.last_error_at))+'</small><br>'+esc(r.last_error):'—')+'</td>'})));
 }else if(view==='mockbets'){
  const heads=['Placed · Sydney','League','Match','Starts · Sydney','Market / selection','Book','Taken','Fair','EV','Now / close','Book moved','Fair now','CLV',''].map((h,i)=>'<th class="'+(i>=6&&i<13?'num':'')+'">'+h+'</th>').join('');
  patchTable('mockbets',heads,mockRows(visible));
 }else{
  const heads=columns.map(([k,label])=>'<th class="'+(NUMERIC_COLUMNS.has(k)?'num':'')+'" aria-sort="'+(sort===k?(descending?'descending':'ascending'):'none')+'"><button data-sort="'+k+'">'+label+(sort===k?(descending?' ↓':' ↑'):'')+'</button></th>').join('');
  patchTable(view+':'+sort+':'+descending,heads,evRows(visible));
 }
 $('#content').dataset.renderMs=(performance.now()-started).toFixed(1);
}
// Mock bets: paper trades flagged from the inspector. The server prices each one
// off the live board at the click and keeps the book's price + fair current
// until kickoff, when they freeze as the close (CLV).
function mockSummary(rows){
 const ev=rows.filter(r=>r.ev!=null),clv=rows.filter(r=>r.clv!=null),mean=xs=>xs.reduce((a,b)=>a+b,0)/xs.length;
 const parts=[ev.length?'avg EV '+pct(mean(ev.map(r=>r.ev))):'',clv.length?'avg CLV '+pct(mean(clv.map(r=>r.clv)))+' · beat close '+clv.filter(r=>r.clv>0).length+'/'+clv.length:''].filter(Boolean);
 return parts.length?' · '+parts.join(' · '):'';
}
// The closing fair is the last confident one before kickoff; when the final
// read had none (exchanges pulled), say how long before kickoff it was.
const closeFairEarly=r=>r.close_fair!=null&&r.last?.at&&Date.parse(r.close_fair_at)<Date.parse(r.last.at)-1000;
const closeFairAge=r=>closeFairEarly(r)?'<small>'+dur((Date.parse(r.start)-Date.parse(r.close_fair_at))/1000)+' before kickoff</small>':'';
const closeFairTitle=r=>r.close_fair==null?(r.last?.reason?'No confident fair before kickoff: '+r.last.reason:''):'Last confident fair before kickoff, read '+date(r.close_fair_at)+(closeFairEarly(r)?' · the final read had none ('+(r.last.reason||'no confident fair')+')':'');
function mockRows(rows){
 return rows.map(r=>{
  const last=r.last||{},state=r.closed?'Closed':Date.parse(r.start)<=Date.now()?'Started':'Pre-match';
  const off=(r.moves||[]).at(-1)?.kickoff;
  const nowOdds=last.odds?bookOdds(r.venue,last.odds):off?'<span class="muted" title="The book closed the market for the game">off</span>':last.at?'<span class="muted" title="The book no longer quotes this side">pulled</span>':'—';
  const clv=r.clv==null?'—':'<span class="'+(r.clv>0?'positive':'error')+'">'+(r.clv>0?'+':'')+pct(r.clv)+'</span>';
  const m={key:r.market,subject:r.subject},moves=(r.moves||[]).filter(mv=>!mv.kickoff);
  const movedTitle=moves.map(mv=>moveText(mv)+' · '+moveAfter(r.placed_at,mv)+' after the bet (last read at the old price '+date(mv.still_at)+', first at the new '+date(mv.seen_at)+')').join('\n');
  const moved=moves.length?'<span class="'+(moves[0].to&&moves[0].to>moves[0].from?'positive':'error')+'">'+moveText(moves[0])+'</span><small>after '+moveAfter(r.placed_at,moves[0])+(moves.length>1?' · '+moves.length+' moves':'')+'</small>'
   :'<span class="muted">held</span><small>'+(off?'until the off':r.steady_at&&Date.parse(r.steady_at)>Date.parse(r.placed_at)?dur((Date.parse(r.steady_at)-Date.parse(r.placed_at))/1000)+' so far':'')+'</small>';
  return {key:'mock:'+r.id,market:r.market_id,mock:r.id,book:r.venue,side:r.side,html:
   '<td class="num">'+esc(date(r.placed_at))+'</td><td><span class="league">'+esc(r.sport.toUpperCase())+'</span></td><td><strong>'+esc(r.match)+'</strong></td><td class="num">'+esc(date(r.start))+'</td>'+
   '<td>'+esc(marketName(r.market))+'<small>'+esc(betName(m,r.outcome))+'</small></td><td>'+esc(bookName(r.venue))+'</td>'+
   '<td class="num"><strong>'+bookOdds(r.venue,r.odds)+'</strong></td><td class="num" title="'+esc(r.fair_reason||'')+'">'+(r.fair==null?'—':probability(r.fair))+'</td><td class="num">'+(r.ev==null?'—':pct(r.ev))+'</td>'+
   '<td class="num" title="'+esc(state+(last.at?' · read '+date(last.at):''))+'">'+nowOdds+'<small>'+state+'</small></td><td class="num" title="'+esc(movedTitle||'No change of the book\'s price since the bet')+'">'+moved+'</td><td class="num" title="'+esc(closeFairTitle(r))+'">'+(r.close_fair==null?'—':probability(r.close_fair))+closeFairAge(r)+'</td><td class="num">'+clv+'</td>'+
   '<td><button type="button" class="text-button" data-mock-delete="'+esc(r.id)+'" aria-label="Delete mock bet" title="Delete mock bet">×</button></td>'};
 });
}
function switchView(next){
 generation++;controller?.abort();controller=null;clearTimeout(timer);
 view=next;loaded=false;data=[];page=0;tableSignature='';bookSignature='';
 delete $('#content')._calendarHTML;
 document.querySelectorAll('nav button').forEach(b=>{b.classList.toggle('active',b.dataset.view===view);if(b.dataset.view===view)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current')});
 const archive=view==='archive'||view==='manual'||view==='mappings'||view==='betlog';
 $('#fixture').hidden=view!=='markets';text('#prev',view==='markets'?'Previous match':'Previous');text('#next',view==='markets'?'Next match':'Next');
 $('#archive-panel').hidden=view!=='archive';$('#manual-panel').hidden=view!=='manual';$('#mappings-panel').hidden=view!=='mappings';$('#betlog-panel').hidden=view!=='betlog';$('#content').hidden=archive;$('.filters').hidden=archive||view==='health'||view==='parlays';$('.league-tabs').hidden=archive||view==='health'||view==='parlays';
 $('#board-pager').hidden=archive;
 $('#prev').hidden=$('#next').hidden=$('#page').hidden=view==='parlays';$('.board-heading').hidden=archive;$('#ev-filter').hidden=view==='markets'||view==='calendar';$('#ev-conf-filter').hidden=$('#ev-side-filter').hidden=view!=='ev'&&view!=='history';
 $('#market').closest('label').hidden=view==='calendar';$('#book').closest('label').hidden=view==='calendar';
 $('#prev').hidden=$('#next').hidden=$('#page').hidden=view==='calendar'||view==='parlays';
 $('#search').placeholder=view==='calendar'?'Search teams or leagues…':'Search matches, markets, players…';
 $('#odds-range-filter').hidden=view!=='ev';$('#ev-window-filter').hidden=view!=='ev';$('#ev-game-filter').hidden=view!=='ev';$('#ev-power-filter').hidden=view!=='ev';
 const titles={parlays:'Parlay builder',mockbets:'Mock bets',ev:'Positive expected value',markets:'Odds screen',calendar:'Calendar',history:'Session opportunity openings',health:'Feed coverage'};
 text('#view-title',titles[view]||'Archive & backtest');
 text('#board-note',view==='mockbets'?'Paper trades · priced by the server at the click · CLV = taken (after fee) × closing fair − 1 · tracked every 5s until kickoff · click a row for the board at the bet and at the close':view==='markets'?'Green = +EV at your Australian books or international Polymarket · hold uses all books · avg excludes exchanges > 7pp wide':view==='history'?'Openings this session · filters use recorded EV':view==='health'?'Freshness and fetch status per source · all leagues':'After fees · ½ Kelly on $1,000');
 text('#count','');text('#page','');$('#prev').disabled=true;$('#next').disabled=true;
 if(view==='parlays')text('#board-note','One sport · one sportsbook · different games');
 if(view==='calendar')text('#board-note','Upcoming fixtures currently tracked · select a game to view odds');
 $('#content').innerHTML='<p class="empty">Loading…</p>';text('#updated','Loading '+(titles[view]||'archive')+'…');
 // Navigation still loads a single snapshot when automatic updates are paused.
 const wasPaused=paused;paused=false;refresh();paused=wasPaused;
 try{localStorage.setItem('bv-view',view)}catch{}
}
// Order book: Yes = side 0. Asks buy Yes, bids sell it (back No), in implied %:
// after fees, except Poly/Poly US/4casters (as quoted). Any book's $ depth is in brackets.
const P2=x=>(100*x).toFixed(2);
const depthMoney=x=>'$'+(x>=10000?Math.round(x/1000)+'k':x>=1000?(x/1000).toFixed(1)+'k':Math.round(x).toLocaleString());
// A book that has left the market (OrderBook.withDeparted): its last price,
// greyed, with when it was last fetched and how it went.
const clock=x=>new Date(x).toLocaleTimeString();
const goneWhy=g=>g.how==='withdrawn'?'pulled '+clock(g.at):'stopped updating';
const goneTip=g=>' · GONE: last fetched '+date(g.last)+' ('+ago(g.last)+')'+(g.how==='withdrawn'?' · pulled from the book at '+date(g.at):' · feed stopped refreshing it, aged out '+date(g.at))+' · last price shown for reference, not counted';
const goneNote=g=>'<small class="ob-gone-note">last fetch '+esc(clock(g.last))+' · '+esc(ago(g.last))+' · '+esc(goneWhy(g))+'</small>';
function obSide(r,kind,selBook,selSide,marketID=''){
 if(!r)return '<td class="ob-blank'+(kind==='bid'?' ob-split':'')+'" colspan="5"></td>';
 const cls=[kind==='bid'?'ob-bid':'ob-ask',r.crossed?'ob-x':r.beatsFair?'ob-fair':r.crossedOther?'ob-xo':'',r.stale?'ob-stale':'',r.gone?'ob-gone':'',r.book===selBook&&r.side===selSide?'ob-sel':''].filter(Boolean).join(' ');
 const tip=esc(bookName(r.book)+' · '+r.label+' '+OddsDisplay.format(r.odds,'decimal')+(r.fee?' before fees':r.rawDisplay?' as quoted · '+P2(r.price)+' after fees':'')+' · '+(r.depth?depthMoney(r.depth)+' at this price':'depth unknown')+(r.gone?goneTip(r.gone):' · observed '+date(r.observed)+(r.stale?' · stale, not counted as best':'')));
 const ev=r.ev==null?'':'<span class="ob-ev '+(r.ev>0?(r.bettable?'pos':'ref'):'neg')+'">'+(r.ev>0?'+':'')+(100*r.ev).toFixed(1)+'%</span>';
 // Every book with recorded depth shows it; raw-display exchanges also say when it's missing.
 const note=[r.fee?P2(r.raw):'',r.depth?depthMoney(r.depth):r.rawDisplay?'no depth':''].filter(Boolean).join(' · ');
 const action=marketID&&!r.gone&&!OddsModel.isReference(r.book)?' data-bet-market="'+esc(marketID)+'" data-bet-book="'+esc(r.book)+'" data-bet-side="'+r.side+'"':'';
 const price=(action?'<button type="button" class="text-button ob-bet-price"'+action+' aria-label="Log '+esc(r.label)+' on '+esc(bookName(r.book))+' at '+r.odds+'">':'')+'<strong>'+P2(r.shown)+'</strong>'+(note?' <small>('+note+')</small>':'')+(action?'</button>':'');
 const td=(x,c='')=>'<td class="'+cls+(c?' '+c:'')+'" title="'+tip+'">'+x+'</td>';
 const name=esc(bookName(r.book))+(r.gone?goneNote(r.gone):'');
 return kind==='bid'
  ?td(ev)+td(OddsDisplay.format(r.odds,'decimal'),'num muted')+td(name,'num ob-name')+td(bookIcon(r.book),'ob-icon')+td(price,'num ob-price ob-split')
  :td(price,'ob-price')+td(bookIcon(r.book),'ob-icon')+td(name,'ob-name')+td(OddsDisplay.format(r.odds,'decimal'),'num muted')+td(ev,'num');
}
function orderBook(ob,selBook,selSide,marketID=''){
 if(ob.threeWay){
  return ob.outcomes.map((label,side)=>'<h3>'+esc(label)+(ob.prob?.[side]>0?' · Fair '+P2(ob.prob[side])+'%':'')+'</h3>'+table(['Book','Odds','Bid %','Ask %','Depth','EV'],ob.rows.filter(r=>r.side===side).map(r=>'<tr'+(r.gone?' class="ob-gone-row" title="'+esc(bookName(r.book)+goneTip(r.gone))+'"':'')+'><td>'+esc(bookName(r.book))+(r.gone?goneNote(r.gone):'')+'</td><td>'+(marketID&&!r.gone&&!OddsModel.isReference(r.book)?'<button type="button" class="text-button ob-bet-price" data-bet-market="'+esc(marketID)+'" data-bet-book="'+esc(r.book)+'" data-bet-side="'+side+'" aria-label="Log '+esc(label)+' on '+esc(bookName(r.book))+' at '+r.odds+'">'+odds(r.odds)+'</button>':odds(r.odds))+'</td><td>'+(r.bid>0?P2(r.bid):'—')+'</td><td>'+P2(1/r.odds)+'</td><td>'+(r.depth?depthMoney(r.depth):'—')+'</td><td>'+(r.ev!=null?pct(r.ev):'—')+'</td></tr>'))).join('');
 }

 const rows=[];
 for(let i=0;i<Math.max(ob.asks.length,ob.bids.length);i++)rows.push('<tr>'+obSide(ob.bids[i],'bid',selBook,selSide,marketID)+obSide(ob.asks[i],'ask',selBook,selSide,marketID)+'</tr>');
 const a=ob.bestAsk,b=ob.bestBid;
 // Betting a book: the summary says whether anything crosses THAT book, not
 // whether two other books cross each other.
 const mine=ob.selCross?.length?'<p class="ob-summary">'+ob.selCross.map(c=>esc(bookName(c.row.book))+' '+(c.row.side===0?'ask':'bid')+' <b>'+P2(c.row.price)+'</b> → '+(c.count?'<b class="ob-crossed">crossed '+P2(c.edge)+'</b> by '+esc(bookName(c.best.book))+' '+(c.best.side===0?'ask':'bid')+' <b>'+P2(c.best.price)+'</b>'+(c.count>1?' (+'+(c.count-1)+' more)':''):'not crossed by any book')).join(' · ')+'</p>':'';
 const summary=mine||(a&&b?'<p class="ob-summary">Best bid <b>'+P2(b.price)+'</b> '+esc(bookName(b.book))+' · best ask <b>'+P2(a.price)+'</b> '+esc(bookName(a.book))+' → '+(ob.spread<0?'<b class="ob-crossed">crossed '+P2(-ob.spread)+'</b>':'spread <b>'+P2(ob.spread)+'</b>')+'</p>':'');
 const fairNote=ob.fair!=null?'<p class="ob-summary">Fair <b>'+P2(ob.fair)+'</b> <small class="muted">· '+esc(ob.yes)+' · same terms as the book</small></p>':'';
 return fairNote+summary+'<div class="scroll ob-wrap"><table class="ob"><thead><tr><th colspan="5" class="ob-title ob-bid-title ob-split">Bids <span>· back '+esc(ob.no)+'</span></th><th colspan="5" class="ob-title ob-ask-title"><span>back '+esc(ob.yes)+' · </span>Asks</th></tr>'+
  '<tr><th>EV</th><th class="num">Odds</th><th class="num">Book</th><th></th><th class="num ob-split">Bid</th><th>Ask</th><th></th><th>Book</th><th class="num">Odds</th><th class="num">EV</th></tr></thead><tbody>'+rows.join('')+'</tbody></table></div>';
}
// Fair-value sources in the order book's terms: each venue's Yes bid / ask,
// the mid it votes, and its weight (side B's shown only when it differs).
function sourcesTable(sources){
 if(sources.some(s=>s.mid?.[2]>0))return table(['Source','Team A fair','Team B fair','Draw fair','Weight A/B/Draw','Exclusion'],sources.map(s=>'<tr><td>'+esc(bookName(s.venue))+'</td>'+[0,1,2].map(i=>'<td>'+P2(s.mid?.[i]||0)+'%</td>').join('')+'<td>'+s.weight.map(w=>w.toFixed(1)).join(' / ')+'</td><td>'+esc(s.reason||s.note||'')+'</td></tr>'));

 const c=x=>x>0?P2(x):'—';
 return table(['Source','Bid','Ask','Mid','Weight','Exclusion'],sources.map(s=>{
  const w=s.weight[0]===s.weight[1]||!(s.weight[1]>0)?s.weight[0].toFixed(1):s.weight[0].toFixed(1)+' / '+s.weight[1].toFixed(1);
  return '<tr><td>'+esc(bookName(s.venue))+(s.via?' <small class="muted">via '+esc(bookName(s.via))+'</small>':'')+'</td><td class="num">'+c(s.bid?.[0])+'</td><td class="num">'+c(s.ask?.[0])+'</td><td class="num"><strong>'+c(s.mid?.[0])+'</strong></td><td class="num">'+w+'</td><td>'+(s.reason?esc(s.reason):s.note?'<small class="muted">'+esc(s.note)+'</small>':'')+'</td></tr>'}));
}
function fairLine(f,yes){
 if(f.prob?.[2]>0)return '<p class="muted">Three-way fair (Team A / Team B / Draw): '+f.prob.map(p=>P2(p)+'%').join(' / ')+'</p>';
 return '<p class="'+(f.confident?'muted':'error')+'">'+(f.reason?esc(f.reason):'Fair '+P2(f.prob[0])+' <small>('+esc(yes)+')</small>')+'</p>';
}
// The bet's tiles in book terms: TAB backing Under @1.85 = TAB bid 45.95.
function betTiles(stat,venue,side,odds,fairSide,ev,extra='',threeWay=false){
 if(threeWay)return '<div class="detail-stats">'+stat('Odds',OddsDisplay.format(odds,'decimal'))+stat('Fair',P2(fairSide)+'%')+stat('EV',pct(ev))+extra+'</div>';

 const n=odds>1?OrderBook.net(venue,odds):0,v=OrderBook.yesView(side,n,fairSide);
 return '<div class="detail-stats">'+stat(esc(bookName(venue))+' '+v.kind,v.price!=null?P2(v.price)+' <small class="muted">@'+OddsDisplay.format(odds,'decimal')+'</small>':'—')+
  stat('Fair',v.fair!=null?P2(v.fair):'—')+stat('Edge',v.edge!=null?(v.edge>0?'+':'')+(100*v.edge).toFixed(2)+'c':'—')+stat('EV',ev==null?'—':pct(ev))+extra+'</div>';
}
// The inspector re-reads its market every DETAIL_REFRESH_MS while open, so an
// opportunity that a book has since cut (caught live: PointsBet Jazz +5.5 2.60
// -> 2.00 within ~2.5 min of a sharp move) can't sit on screen looking live.
// It also says how old the selected book's price is and what it opened at.
const DETAIL_REFRESH_MS=3000;
// Where to find the price on the book's own site: its market heading and
// selection text, verbatim. One line can come from different book markets
// (TAB's "4+ Rebounds" list vs its separate O/U at 4.5).
// The bet line names it the way the book does when we know how (market →
// selection), else in our own words.
// Some books' selection text carries no line (Sportsbet's totals are just
// "Under", the number sits in a separate handicap field), so the book's own
// current line is appended: it is the number to check before backing, and it
// follows the quote if the book moves it. A spread's quote line is side 0's.
// Only an Over/Under or a spread selection takes it: a yes/no list (anytime
// TD scorer "Malachi Fields") carries a 0.5 that is no line on the book.
const quoteLine=(m,q,side,s)=>{if(q?.line==null)return '';const spread=/_line$|handicap/.test(m.key);if(!spread&&!/\b(over|under)\b/i.test(s))return '';const v=spread&&side===1?-q.line:q.line;return spread?(v>0?'+':'')+v:String(v)};
// Polymarket: link the exact market page (the server resolves the leg's CLOB token to its slugs).
const venueLink=(m,venue,side)=>{if(venue!=='polymarket')return'';const ref=m.quotes?.[venue]?.legs?.[side]?.ref;if(!/^\d{10,100}$/.test(ref||''))return'';return ' <a class="venue-link" href="/api/venue/polymarket/open?token='+ref+'" target="_blank" rel="noopener" title="Open this market on polymarket.com">Open on Polymarket ↗</a>'};
const betLabel=(m,sel)=>{const q=m.quotes?.[sel.venue],leg=q?.legs?.[sel.side];if(!leg?.venue_market)return esc(betName(m,sel.outcome));let s=leg.venue_selection||'';if(!/\d/.test(s)){const ln=quoteLine(m,q,sel.side,s);if(ln)s=(s?s+' ':'')+ln}return esc(leg.venue_market)+(s?' → '+esc(s):'')};
// Opening the inspector asks the server to re-fetch the selected book now
// (?wake=), then polls fast until that book's price is newer than the open,
// so the price is verified before betting, not up to a rotation old.
const VERIFY_POLL_MS=1000,VERIFY_TIMEOUT_MS=30000;
let detailMocked=null,detailRequest=null,detailVersion=0,detailTimer=null,detailTarget=null,detailOpened=null,detailVerify=null,detailMainOpen=false;
// An alt rung's main line (the server's mainLine: the sibling line most books
// quote two-way), as a collapsed order book under the rung's own (user's call,
// 2026-11-19: alt "30+" ladders are one-sided, the two-way market is the main
// line). Same terms and EV as the main book; it stays open across refreshes.
function mainLineBlock(main,book,side){
 if(!main?.market)return '';
 const mm=main.market,ob=OrderBook.build(mm,main.fair,main.opportunities||[],book?{book,side}:null);
 return '<details class="main-line"'+(detailMainOpen?' open':'')+'><summary>Main line · '+esc((mm.subject?mm.subject+' ':'')+(mm.line??''))+
  ' <small class="muted">· '+main.two_way+' book'+(main.two_way===1?'':'s')+' two-way (this line: '+main.own_two_way+') · Yes = '+esc(ob.yes)+'</small></summary>'+
  orderBook(ob,book,side)+fairLine(main.fair,ob.yes)+'</details>';
}
const ago=x=>{const s=Math.max(0,Math.round((Date.now()-new Date(x))/1000));return s<60?s+'s ago':Math.floor(s/60)+'m '+String(s%60).padStart(2,'0')+'s ago'};
function scheduleDetail(version){
 clearTimeout(detailTimer);
 const tick=()=>{if(version!==detailVersion||!$('#detail').open)return;if(document.hidden){detailTimer=setTimeout(tick,1000);return}inspect(null,true)};
 detailTimer=setTimeout(tick,detailVerify?.state==='pending'?VERIFY_POLL_MS:DETAIL_REFRESH_MS);
}
// The live +EV inspector and manual replay share this exact layout.
function marketInspectorHTML(d,t,{selected=null,fresh='',moved='',actions='',main='',betting=false}={}){
 const m=d.market,selSide=t.side===''?null:Number(t.side),ob=OrderBook.build(OrderBook.withDeparted(m,d.departed),d.fair,d.opportunities||[],t.book?{book:t.book,side:selSide}:null);
 const stat=(label,value)=>'<div><span>'+label+'</span><strong>'+value+'</strong></div>';
 return '<h2 id="detail-title">'+esc(m.fixture.name_a+' v '+m.fixture.name_b)+'</h2><p class="muted">'+esc(m.fixture.sport.toUpperCase()+' · '+date(m.fixture.start)+' Sydney · '+marketName(m.key)+' · '+(m.subject||'')+' '+(m.line??'')+' · '+(ob.threeWay?'Outcomes = ':'Yes = ')+ob.yes)+'</p>'+fresh+moved+
   (selected?'<p class="detail-bet" title="'+esc(betName(m,selected.outcome))+'"><span class="detail-back">BACK</span> <strong>'+betLabel(m,selected)+'</strong> @ <strong>'+OddsDisplay.format(selected.odds,'decimal')+'</strong> <span class="muted">on '+esc(bookName(selected.venue))+(selected.depth?' · '+depthMoney(selected.depth)+' available':'')+'</span>'+venueLink(m,selected.venue,selected.side)+'</p>'+
    betTiles(stat,selected.venue,selected.side,selected.odds,selected.fair,selected.ev,stat('Kelly (1k)','$'+Math.round(selected.kelly*1000)),OddsModel.sides(m).length===3):'')+actions+
   orderBook(ob,t.book,selSide,betting?m.id:'')+main+
   '<h3>Fair-value sources'+(t.book?' · excluding '+esc(bookName(t.book)):'')+'</h3>'+sourcesTable(d.fair.sources||[])+fairLine(d.fair,ob.yes)+
   consensusBlock(d.consensus,'h3')
}
async function inspect(tr,refresh=false){
 clearTimeout(detailTimer);
 detailRequest?.abort();detailRequest=new AbortController();const version=++detailVersion;
 if(!refresh){
  $('#detail').classList.remove('detail-wide','manual-review');
  detailTarget={market:tr.dataset.market,book:tr.dataset.book||'',side:tr.dataset.side};detailOpened=null;detailMocked=null;detailMainOpen=false;BetSlip.reset();
  detailVerify=detailTarget.book?{state:'request',since:Date.now()}:null;
  $('#detail-content').innerHTML='<h2 id="detail-title">Loading market…</h2>';if(!$('#detail').open)$('#detail').showModal();
 }
 const t=detailTarget;
 try{
  const wake=detailVerify?.state==='request'?'&wake='+encodeURIComponent(t.book):'';
  const [d,keys]=await Promise.all([get('/api/market/'+encodeURIComponent(t.market)+'?exclude='+encodeURIComponent(t.book)+wake,detailRequest.signal),get('/api/mockbets?keys=1',detailRequest.signal).catch(()=>null)]);
  if(keys)setMockIndex(keys);
  if(version!==detailVersion)return;
  const m=d.market,selected=(d.opportunities||[]).find(r=>r.venue===t.book&&(t.side===''||r.side===Number(t.side)));
  if(detailVerify?.state==='request')detailVerify.state=d.woken?'pending':'none';
  if(detailVerify?.state==='pending'){
   const seen=selected?.observed||m.quotes?.[t.book]?.observed;
   if(seen&&new Date(seen)>=detailVerify.since)detailVerify.state='done';
   else if(Date.now()-detailVerify.since>VERIFY_TIMEOUT_MS)detailVerify.state='timeout';
  }
  if(!detailOpened&&selected)detailOpened={odds:selected.odds,outcome:selected.outcome};
  const stat=(label,value)=>'<div><span>'+label+'</span><strong>'+value+'</strong></div>';
  const selSide=t.side===''?null:Number(t.side),ob=OrderBook.build(m,d.fair,d.opportunities||[],t.book?{book:t.book,side:selSide}:null);
  let moved='';
  // Missing from the evaluation is not the same as pulled: a stale quote, an
  // unconfident fair or a >12pp disagreement also drop it. Only say "no longer
  // quotes" when the book's own quote has lost this side.
  const still=detailOpened&&!selected&&t.side!==''?m.quotes?.[t.book]?.legs?.[Number(t.side)]:null;
  // A book that has left the market says when: its last fetch and how it went.
  const dep=!still?(d.departed||[]).find(x=>x.venue===t.book):null,depWhen=dep?' · last fetched '+clock(dep.quote.observed)+' ('+ago(dep.quote.observed)+')'+(dep.how==='withdrawn'?', pulled '+clock(dep.gone_at):', feed stopped updating'):'';
  if(detailOpened&&!selected)moved='<p class="detail-alert">'+esc(bookName(t.book))+(still?.odds>1?' still quotes '+esc(detailOpened.outcome)+' @ '+OddsDisplay.format(still.odds,'decimal')+', but it isn\'t being priced right now (stale quote or no confident fair)':' no longer quotes '+esc(detailOpened.outcome)+esc(depWhen))+' (was '+OddsDisplay.format(detailOpened.odds,'decimal')+' when opened)</p>';
  else if(!detailOpened&&!selected&&dep)moved='<p class="detail-alert">'+esc(bookName(t.book))+' no longer quotes this market'+esc(depWhen)+' · its last price is greyed below</p>';
  else if(detailOpened&&Math.abs(selected.odds-detailOpened.odds)>1e-9)moved='<p class="detail-alert'+(selected.odds>detailOpened.odds?' detail-good':'')+'">'+esc(bookName(t.book))+(selected.odds>detailOpened.odds?' lengthened ':' shortened ')+OddsDisplay.format(detailOpened.odds,'decimal')+' → '+OddsDisplay.format(selected.odds,'decimal')+' since opened'+(selected.ev>0?'':' · no longer +EV')+'</p>';
  const age=selected?.observed?(Date.now()-new Date(selected.observed))/1000:0;
  const bk=esc(bookName(t.book)),verify=detailVerify?.state==='pending'?' · <span class="detail-checking">Re-checking '+bk+'…</span>':detailVerify?.state==='done'?' · <span class="detail-verified">✓ '+bk+' re-checked</span>':detailVerify?.state==='timeout'?' · <span class="detail-old">'+bk+' did not refresh within '+VERIFY_TIMEOUT_MS/1000+'s</span>':'';
  const choices=BetSlip.choices(m),pick=choices.find(c=>c.book===t.book&&c.side===selSide);
  const mockLeg=pick?OddsModel.expand(m).displayQuotes[t.book]?.legs[selSide]:null;
  const picker='<div class="bet-picker"><label>Log a bet from this market <select id="inspector-bet-selection"><option value="">Choose book & selection…</option>'+choices.map(c=>'<option value="'+esc(JSON.stringify([c.book,c.side]))+'"'+(c===pick?' selected':'')+'>'+esc(bookName(c.book)+' · '+c.label+' @ '+c.odds)+'</option>').join('')+'</select></label><small class="muted">Or click a bid / ask below. Match, market and selection are filled automatically.</small></div>';
  const mock=pick?'<section id="bet-slip"></section>':'';
  const fresh='<p class="detail-refresh muted">Live · refreshed '+new Date().toLocaleTimeString()+(selected?.observed?' · <span class="'+(age>60?'detail-old':'')+'">'+esc(bookName(selected.venue))+' price seen '+ago(selected.observed)+'</span>':'')+verify+'</p>';
  const dialog=$('#detail'),wrap=$('#detail-content .ob-wrap'),dialogScroll=dialog.scrollTop,wrapScroll=wrap?wrap.scrollTop:0,slipFocus=document.activeElement?.closest('#bet-slip')?document.activeElement:null;
  $('#detail-content').innerHTML=marketInspectorHTML(d,t,{selected,fresh,moved,actions:picker+mock,main:mainLineBlock(d.main,t.book,selSide),betting:true});
  if(mock)BetSlip.mount($('#bet-slip'),{market:t.market,book:t.book,name:bookName(t.book),side:selSide,match:m.fixture.name_a+' v '+m.fixture.name_b,sport:m.fixture.sport,marketName:marketName(m.key),selection:pick.label,odds:selected?.odds||mockLeg.odds,fair:selected?.fair??(d.fair.confident&&!d.fair.reason?d.fair.prob[selSide]:null),twoWay:OddsModel.sides(m).length===2,yesLabel:OddsModel.selection(m,0),depth:selected?.depth??(pick.source===t.book?OddsDisplay.depth(mockLeg):null)});
  if(slipFocus?.isConnected)slipFocus.focus({preventScroll:true});
  const main=$('#detail-content details.main-line');if(main)main.ontoggle=()=>{detailMainOpen=main.open};
  const nextWrap=$('#detail-content .ob-wrap');if(nextWrap)nextWrap.scrollTop=wrapScroll;dialog.scrollTop=dialogScroll;
  scheduleDetail(version);
 }catch(e){
  if(e.name==='AbortError')return;
  // A refresh that fails on the network keeps the last view, flagged, and retries;
  // a 404 means the market has started or left the board, so it stops.
  const gone=/ 404$/.test(e.message),line=$('#detail-content .detail-refresh');
  if(refresh&&!gone&&line){line.className='detail-refresh error';line.textContent='Refresh failed ('+e.message+') · showing the last read, retrying';scheduleDetail(version);return}
  $('#detail-content').innerHTML='<h2 id="detail-title">Market unavailable</h2><p class="error">'+esc(e.message)+'. It may have started or left the board.</p>';
 }
}
// The sportsbooks' consensus line (fair.Consensus): what the closing line
// falls back to when the exchanges are too wide. Shown beside the fair, never
// used to price a bet.
function consensusBlock(c,h){
 if(!c||!c.sources)return '';
 const used=c.sources.filter(s=>!s.reason&&(s.weight[0]>0||s.weight[1]>0));
 const head='<'+h+'>Consensus line <small class="muted">(sportsbooks devigged; the closing line when exchanges are too wide)</small></'+h+'>';
 if(!used.length)return head+'<p class="muted">'+esc(c.reason||'No book prices')+'</p>';
 return head+'<p class="'+(c.confident?'':'error')+'">'+(c.prob?.[0]>0?'A: '+probability(c.prob[0])+' · B: '+probability(c.prob[1])+' · ':'')+(c.votes||0)+' independent price'+(c.votes===1?'':'s')+(c.reason?' · '+esc(c.reason):'')+'</p>'+
  '<details><summary class="muted">'+used.length+' book'+(used.length===1?'':'s')+'</summary>'+table(['Book','A','B','Weight','How'],used.map(s=>'<tr><td>'+esc(bookName(s.venue))+(s.via?' <small class="muted">via '+esc(bookName(s.via))+'</small>':'')+'</td><td>'+probability(s.mid[0])+'</td><td>'+probability(s.mid[1])+'</td><td>'+Math.max(s.weight[0],s.weight[1]).toFixed(1)+'</td><td><small class="muted">'+esc(s.note||'')+'</small></td></tr>'))+'</details>';
}
// The main line of a recorded market's ladder, rebuilt from the recording
// when the dropdown is first opened (GET /api/inspect/main-line: segment index
// -> the busiest rungs -> the one most books quoted two-way). Lazy because
// each rebuild costs a journal walk; the live inspector gets its main line
// with every poll instead (mainLineBlock). One dropdown spans both panels of a
// comparison, each half at its panel's moment (user's call, 2026-11-19).
function mainLineParams(b,d){
 const m=d?.market,q=m&&Object.values(m.quotes||{})[0];
 if(!q||m.line==null||!q.fixture)return null;
 return {fixture:q.fixture,key:m.key,subject:m.subject||'',line:m.line,at:Date.parse(d.at)/1000,exclude:b.venue,
  start:Date.parse(b.start)/1000||'',sport:b.sport||m.fixture?.sport||'',venues:Object.keys(m.quotes).join(',')};
}
function mainHalf(p,label){
 return '<div class="main-half"'+(p?' data-ml="'+esc(JSON.stringify(p))+'"':'')+' data-label="'+esc(label)+'">'+(p?'':'<h4>'+esc(label)+'</h4><p class="muted">No read of this market here.</p>')+'</div>';
}
function mainPair(b,left,right,labels){
 const pl=mainLineParams(b,left),pr=mainLineParams(b,right);
 if(!pl&&!pr)return '';
 return '<details class="main-line main-pair" data-book="'+esc(b.venue)+'" data-side="'+b.side+'"><summary>Main line <small class="muted">· rebuilt from the recording when opened</small></summary>'+
  '<div class="main-pair-grid">'+mainHalf(pl,labels[0])+mainHalf(pr,labels[1])+'</div></details>';
}
async function loadMainHalf(el,half){
 const book=el.dataset.book,side=Number(el.dataset.side),label=half.dataset.label;
 half.dataset.loaded='1';
 half.innerHTML='<h4>'+esc(label)+'</h4><p class="muted">Finding the main line and rebuilding it… a few seconds.</p>';
 const p=half.dataset.ml;
 try{
  const r=await fetch('/api/inspect/main-line?'+new URLSearchParams(JSON.parse(p)),{cache:'no-store'});
  const d=await r.json().catch(()=>({error:'Request failed: '+r.status}));
  if(!r.ok)throw Error(d.error||'Request failed: '+r.status);
  if(half.dataset.ml!==p)return; // re-pointed (the close picker) while loading
  const tried=(d.checked||[]).map(c=>c.line+': '+(c.two_way==null?'not on the board':c.two_way+' two-way')).join(' · ');
  if(!d.main){half.innerHTML='<h4>'+esc(label)+'</h4><p class="muted">'+esc(d.none)+' (this line: '+d.own_two_way+' two-way'+(tried?' · checked '+esc(tried):'')+')</p>';return}
  const mm=d.main,ob=OrderBook.build(mm.market,mm.fair,mm.opportunities||[],{book,side}),c=mm.consensus;
  el.querySelector('summary').innerHTML='Main line · '+esc((mm.market.subject?mm.market.subject+' ':'')+(mm.market.line??''))+' <small class="muted">· Yes = '+esc(ob.yes)+'</small>';
  half.innerHTML='<h4>'+esc(label)+' · '+esc(String(mm.market.line))+' <small class="muted">'+mm.two_way+' books two-way (this line: '+mm.own_two_way+')</small></h4>'+
   orderBook(ob,book,side)+fairLine(mm.fair,ob.yes)+
   (c?.prob?.[0]>0?'<p class="'+(c.confident?'muted':'error')+'">Consensus line '+P2(c.prob[0])+' <small>('+esc(ob.yes)+' · '+(c.votes||0)+' independent prices'+(c.reason?' · '+esc(c.reason):'')+')</small></p>':'')+
   (tried?'<p class="muted"><small>Lines checked: '+esc(tried)+'</small></p>':'');
 }catch(err){if(half.dataset.ml!==p)return;half.dataset.loaded='';half.innerHTML='<h4>'+esc(label)+'</h4><p class="error">'+esc(err.message)+' · close and reopen to retry</p>'}
}
function openMainHalves(el){
 if(!el.open)return;
 el.querySelectorAll('.main-half[data-ml]').forEach(h=>{if(!h.dataset.loaded)loadMainHalf(el,h)});
}
document.addEventListener('toggle',e=>{
 if(e.target instanceof HTMLDetailsElement&&e.target.classList.contains('main-pair'))openMainHalves(e.target);
},true);
// Two moments side by side, as rows so they line up: each panel's header,
// tiles and order book; then one main-line dropdown across both; then each
// panel's departed books and fair sources (mockParts' top / bottom).
function compareGrid(b,left,right,L,R,labels){
 return '<div class="mock-compare"><section class="mock-panel" data-slot="lt">'+L.top+'</section><section class="mock-panel" data-slot="rt">'+R.top+'</section>'+
  mainPair(b,left,right,labels)+'<section class="mock-panel" data-slot="lb">'+L.bottom+'</section><section class="mock-panel" data-slot="rb">'+R.bottom+'</section></div>';
}
// A mock bet's inspector: the market as the server stored it at the click
// ("At bet") and at its latest read, frozen at kickoff ("At close"), with the
// fair and every book's EV recomputed at that moment. Static: no polling; a
// pre-match bet also offers the live inspector.
let mockInspect=null;
// One side of the comparison: the stored board at that moment, its fair and
// the bet book's price there, then the order book and fair sources.
function mockParts(b,d,which){
 if(!d)return {top:'<h3>'+(which==='entry'?'At bet':b.closed?'At close':'Latest read')+'</h3><p class="muted">No read of this market since the bet.</p>',bottom:''};
 const m=d.market,start=Date.parse(b.start),at=Date.parse(d.at);
 const before=s=>s>=0?dur(s)+' before kickoff':dur(-s)+' after kickoff';
 const selected=(d.opportunities||[]).find(r=>r.venue===b.venue&&r.side===b.side);
 const leg=m.quotes?.[b.venue]?.legs?.[b.side];
 const stat=(label,value)=>'<div><span>'+label+'</span><strong>'+value+'</strong></div>';
 const fairSide=d.fair?.confident&&!d.fair.reason&&d.fair.prob?.[b.side]>0?d.fair.prob[b.side]:null;
 const odds=selected?.odds||(leg?.odds>1?leg.odds:0),net=odds?OrderBook.net(b.venue,odds):0;
 const ev=selected?selected.ev:fairSide&&net?net*fairSide-1:null;
 const offNow=!odds&&which==='last'&&(b.moves||[]).at(-1)?.kickoff;
 const changed=odds&&Math.abs(odds-b.odds)>1e-9;
 const title=which==='entry'?'At bet':b.closed?'At close':'Latest read';
 const here=which==='entry'?'':'<p class="'+(changed?'detail-alert'+(odds>b.odds?' detail-good':''):'muted')+'">'+esc(bookName(b.venue))+(odds?(changed?' '+OddsDisplay.format(b.odds,'decimal')+' → '+OddsDisplay.format(odds,'decimal'):' still '+OddsDisplay.format(odds,'decimal')):offNow?' closed the market for the game':' no longer quoting this side')+(b.clv!=null?' · CLV '+(b.clv>0?'+':'')+pct(b.clv):'')+'</p>';
 // Book terms: the closing fair is Yes's; "fair since bet" is how far the
 // fair moved toward (+) or away from the bet, in cents.
 const yesFair=x=>x==null?null:OddsModel.sides(m).length===3||b.side===0?x:1-x;
 const closeTiles=which==='last'?stat('Closing fair',b.close_fair!=null?P2(yesFair(b.close_fair))+(closeFairEarly(b)?' <small>'+esc(date(b.close_fair_at))+'</small>':''):'—')+stat('Fair since bet',b.fair!=null&&b.close_fair!=null?(b.close_fair>b.fair?'+':'')+(100*(b.close_fair-b.fair)).toFixed(2)+'c':'—'):'';
 const stats=odds?betTiles(stat,b.venue,b.side,odds,fairSide,ev,closeTiles,OddsModel.sides(m).length===3):'<div class="detail-stats">'+stat(esc(bookName(b.venue)),offNow?'off':'—')+stat('Fair',fairSide?P2(yesFair(fairSide)):'—')+closeTiles+'</div>';
 const ob=OrderBook.build(m,d.fair,d.opportunities||[],{book:b.venue,side:b.side}),sources=d.fair.sources||[];
 return {top:'<h3>'+title+' · '+date(d.at)+' <small class="muted">'+before((start-at)/1000)+'</small></h3>'+
  (d.recorded?'':'<p class="detail-refresh detail-old">Only each book\'s two-way price was kept for this bet (no ladders, depth or observation times)</p>')+
  here+stats+orderBook(ob,b.venue,b.side),
  bottom:departedTable(b,d.departed)+
  '<h4>'+(d.fair.method==='consensus'?'Consensus line (exchanges too wide) · ':'Fair-value sources · ')+'excluding '+esc(bookName(b.venue))+'</h4>'+(sources.length?sourcesTable(sources):'<p class="muted">Not recorded for this read.</p>')+
  fairLine(d.fair,ob.yes)};
}
// Books that quoted the market earlier and were gone by this read, with their
// last price: reference only, never in this read's fair. Watched departures
// say when (gone between the last read and the first without it); the rest
// were quoted at the bet and their exit wasn't watched.
function departedTable(b,list){
 if(!list?.length)return '';
 const start=Date.parse(b.start),side=b.side;
 const rel=t=>{const s=(start-Date.parse(t))/1000;return s>=0?dur(s)+' before kickoff':dur(-s)+' after kickoff'};
 const px=(v,o)=>o>1?bookOdds(v,o):'—';
 return '<h4>Pulled before this read · '+list.length+' book'+(list.length>1?'s':'')+' <small class="muted">last price each offered · not in this fair</small></h4>'+
  '<div class="mock-departed">'+table(/^(?:epl|ucl|laliga)_(?:h1_|h2_)?result$/.test(b.market)?['Book',b.outcome,'Last read','Gone']:['Book',b.outcome,b.opposite||'Other side','Last read','Gone'],list.map(g=>'<tr><td>'+esc(bookName(g.venue))+'</td><td class="num">'+px(g.venue,g.odds[side])+'</td>'+(/^(?:epl|ucl|laliga)_(?:h1_|h2_)?result$/.test(b.market)?'':'<td class="num">'+px(g.venue,g.odds[1-side])+'</td>')+
   '<td class="num">'+(g.observed?esc(date(g.observed)):'—')+(g.known?'':'<small>at the bet</small>')+'</td>'+
   '<td class="num">'+(g.gone_at?esc(date(g.gone_at))+'<small>'+esc(rel(g.gone_at)+(g.how==='stale'?' · stopped updating, aged out':g.how==='withdrawn'?' · withdrawn':''))+'</small>':'<small>not watched</small>')+'</td></tr>'))+'</div>';
}
// A mock bet's inspector: the market as stored at the click and at its latest
// read (frozen at kickoff = the close), side by side, each with the fair and
// every book's EV recomputed at that moment. Static (no polling); a pre-match
// bet also offers the live inspector.
async function inspectMock(id){
 clearTimeout(detailTimer);detailRequest?.abort();detailRequest=new AbortController();const version=++detailVersion;
 mockInspect={id};
 $('#detail').classList.add('detail-wide');
 $('#detail-content').innerHTML='<h2 id="detail-title">Loading mock bet…</h2>';
 if(!$('#detail').open)$('#detail').showModal();
 try{
  const url=at=>'/api/mockbets/'+encodeURIComponent(id)+'/market?at='+at;
  const [entry,last]=await Promise.all([get(url('entry'),detailRequest.signal),get(url('last'),detailRequest.signal).catch(e=>{if(e.name==='AbortError')throw e;return null})]);
  if(version!==detailVersion)return;
  const b=entry.bet;mockInspect.bet=b;
  const pre=!b.closed&&Date.parse(b.start)>Date.now();
  const yes=OrderBook.build(entry.market,entry.fair,[]).yes;
  $('#detail-content').innerHTML='<h2 id="detail-title">'+esc(b.match)+'</h2><p class="muted">'+esc(b.sport.toUpperCase()+' · '+date(b.start)+' Sydney · '+marketName(b.market)+' · '+(b.subject||'')+' '+(b.line??'')+' · Yes = '+yes)+'</p>'+
   '<p class="detail-bet"><span class="detail-back">MOCK</span> <strong>'+betLabel(entry.market,{venue:b.venue,side:b.side,outcome:b.outcome})+'</strong> @ <strong>'+OddsDisplay.format(b.odds,'decimal')+'</strong> <span class="muted">on '+esc(bookName(b.venue))+' · taken '+date(b.placed_at)+'</span>'+venueLink(entry.market,b.venue,b.side)+
   (pre?' <button type="button" data-mock-live title="The live inspector on this market now">Live inspector →</button>':'')+'</p>'+
   compareGrid(b,entry,last,mockParts(b,entry,'entry'),mockParts(b,last,'last'),['At bet',b.closed?'At close':'Latest read']);
 }catch(e){
  if(e.name==='AbortError')return;
  $('#detail-content').innerHTML='<h2 id="detail-title">Mock bet unavailable</h2><p class="error">'+esc(e.message)+'</p>';
 }
}
// An archive (backtest) bet's inspector: the market rebuilt from the recording
// journal at the bet's entry and at its close (GET /api/backtest/bet/market,
// pointinspect), fair and every book's EV under the config recorded then --
// what the live inspector showed at that moment. Same panels as a mock bet's.
// Entry-only rendering for manual backtests: no close request or live action.
window.OpenManualInspector=function(html){
 clearTimeout(detailTimer);detailRequest?.abort();detailVersion++;detailTarget=null;
 const dialog=$('#detail');dialog.classList.remove('detail-wide');dialog.classList.add('manual-review');
 $('#detail-content').innerHTML=html;if(!dialog.open)dialog.showModal();dialog.scrollTop=0;
};
window.ManualMarket=function(b,d,actions='',{closing=false,current=false}={}){
 if(closing)d=ManualReview.closingSnapshot(b,d);
 let selected;
 if(closing){
  const row=(d.opportunities||[]).find(o=>o.venue===b.venue&&o.side===b.side),leg=d.market.quotes?.[b.venue]?.legs?.[b.side];
  const quoted=row?.odds||(leg?.odds>1?leg.odds:0),fairSide=d.fair?.confident?d.fair.prob?.[b.side]:null;
  selected=quoted?{...row,venue:b.venue,side:b.side,outcome:leg?.label||b.outcome,odds:quoted,fair:fairSide,ev:fairSide!=null?OrderBook.net(b.venue,quoted)*fairSide-1:null,kelly:row?.kelly||0,depth:row?.depth}:null;
 }else{
  selected={...(d.opportunities||[]).find(o=>o.venue===b.venue&&o.side===b.side),...b};
  selected.kelly??=Math.max(0,(b.net*b.fair-1)/(b.net-1))*.5;
 }
 const mb={...b,start:new Date(b.start*1000).toISOString()},p=mainLineParams(mb,d),label=current?'Current':closing?'At close':'At entry';
 const main=p?'<details class="main-line main-pair" data-book="'+esc(b.venue)+'" data-side="'+b.side+'"><summary>Main line <small class="muted">· '+label.toLowerCase()+'</small></summary>'+mainHalf(p,label)+'</details>':'';
 return marketInspectorHTML(d,{book:b.venue,side:b.side},{selected,actions,main,
  moved:d.manual_fair?'<p class="muted">Your closing fair is applied to this order book, its EV and highlights. Recorded model fair (Yes): '+P2(d.recorded_fair.prob?.[0]??0)+'%.</p>':'',
  fresh:'<p class="detail-refresh muted">'+(current?'Current':closing?'At close':'Historical')+' · '+esc(date(d.at))+' Sydney · '+dur(b.start-Date.parse(d.at)/1000)+' before kickoff</p>'+
   (closing&&!selected?'<p class="muted">'+esc(bookName(b.venue))+(current?' is not quoting this outcome now.':' was no longer quoting this outcome at the closing read.')+'</p>':'')});
};
window.ArchiveInspect=async function(b,el){
 clearTimeout(detailTimer);detailRequest?.abort();detailRequest=new AbortController();const version=++detailVersion,signal=detailRequest.signal;
 $('#detail').classList.add('detail-wide');
 const mb={start:new Date(b.start*1000).toISOString(),sport:b.sport,venue:b.venue,side:b.side,odds:b.odds,closed:true,moves:[],clv:b.clv,close_fair:b.close_fair,fair:b.fair,outcome:b.outcome};
 const load=async(at,sig)=>{
  // A close read also names the books gone since the bet (entry=): greyed under its order book.
  const r=await fetch('/api/backtest/bet/market?id='+encodeURIComponent(b.id)+'&at='+at+(String(at).startsWith('close')&&b.entry_ts?'&entry='+b.entry_ts:''),{signal:sig||signal,cache:'no-store'});
  const d=await r.json().catch(()=>({error:'Request failed: '+r.status}));
  if(!r.ok)throw Error(d.error||'Request failed: '+r.status);
  return d;
 };
 el.innerHTML='<p class="muted">Rebuilding the market from the recording at the bet and at the close… usually a few seconds; a quiet market whose books last moved hours earlier takes longer.</p>';
 const [entry,close]=await Promise.all([load(b.entry_ts).catch(e=>e),load('close').catch(e=>e)]);
 if(version!==detailVersion||entry?.name==='AbortError')return;
 const title=(which,before)=>which==='entry'?'At bet':before?before/60+' min before close':'At close';
 const parts=(d,which,before=0)=>{
  const t=title(which,before);
  if(d instanceof Error)return {top:'<h3>'+t+'</h3><p class="error">'+esc(d.message)+'</p>',bottom:''};
  const rd=d.read||{},tip='Rebuilt from the recording · read '+rd.segments+' segment'+(rd.segments===1?'':'s')+' back to '+date(rd.back_to)+(rd.boundary?' (server restart)':'')+' in '+(rd.seconds??0).toFixed(1)+'s · fair settings of that run'+(rd.fixture_record?'':' · fixture from the archive');
  const p=mockParts(mb,d,which);
  p.top=p.top.replace('</h3>',' <span class="ar-info" title="'+esc(tip)+'">ⓘ</span></h3>');
  if(before)p.top=p.top.replace('<h3>At close','<h3>'+t);
  return p;
 };
 const ok=d=>d instanceof Error?null:d;
 const yes=ok(entry)?OrderBook.build(entry.market,entry.fair,[]).yes:'';
 el.innerHTML=(yes?'<p class="muted"><small>Order book side “Yes” = '+esc(yes)+'</small></p>':'')+
  compareGrid(mb,ok(entry),ok(close),parts(entry,'entry'),parts(close,'last'),['At bet','At close']);
 // The right panel can read ahead of the close (user's call, 2026-11-19:
 // liquidity drains into kickoff, e.g. Novig's was gone by the close read):
 // a small picker at the end of its order-book summary line.
 const offsets=[0,60,120,300,600,900,1800];
 let closeRequest=null,current=0;
 const mount=()=>{
  const wrap=el.querySelector('[data-slot="rt"] .ob-wrap'),line=wrap?.previousElementSibling;
  const host=line?.classList.contains('ob-summary')?line:el.querySelector('[data-slot="rt"] h3');
  if(!host)return;
  host.insertAdjacentHTML('beforeend','<select class="ar-close-at" title="Read the right panel at the close or ahead of it">'+offsets.map(s=>'<option value="'+s+'"'+(s===current?' selected':'')+'>'+(s?'−'+s/60+' min':'Close')+'</option>').join('')+'</select>');
  host.querySelector('.ar-close-at').onchange=async e=>{
   const before=Number(e.target.value);current=before;
   closeRequest?.abort();closeRequest=new AbortController();const mine=closeRequest;
   e.target.disabled=true;
   const d=await load('close'+(before?'&before='+before:''),mine.signal).catch(x=>x);
   if(mine!==closeRequest||d?.name==='AbortError')return;
   const p=parts(d,'last',before);
   el.querySelector('[data-slot="rt"]').innerHTML=p.top;
   el.querySelector('[data-slot="rb"]').innerHTML=p.bottom;
   mount();
   // The main line's right half follows the panel's moment.
   const pair=el.querySelector('details.main-pair'),half=pair?.querySelectorAll('.main-half')[1];
   if(half){
    const np=ok(d)?mainLineParams(mb,d):null;
    half.dataset.label=title('last',before);delete half.dataset.loaded;
    if(np){half.dataset.ml=JSON.stringify(np);half.innerHTML=''}else{delete half.dataset.ml;half.innerHTML='<h4>'+esc(half.dataset.label)+'</h4><p class="muted">No read of this market here.</p>'}
    openMainHalves(pair);
   }
  };
 };
 mount();
};
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>switchView(b.dataset.view));
document.querySelectorAll('[data-sport]').forEach(b=>b.onclick=()=>{
 sport=b.dataset.sport;page=0;document.querySelectorAll('[data-sport]').forEach(x=>{x.classList.toggle('active',x===b);x.setAttribute('aria-pressed',String(x===b))});render();
});
for(const id of ['market','book','min-ev','min-conf','ev-side','ev-game'])$('#'+id).onchange=()=>{page=0;render()};
// Picking a game makes every book refresh it first (server: focus.Game); poll now so that starts at once.
$('#ev-game').addEventListener('change',()=>{if(view==='ev'&&$('#ev-game').value)refresh()});
try{const w=localStorage.getItem('bookviewer.ev.window.v1');if(w&&[...$('#ev-window').options].some(o=>o.value===w))$('#ev-window').value=w}catch{}
try{const p=localStorage.getItem('bookviewer.ev.power.v1');if(p&&[...$('#ev-power').options].some(o=>o.value===p))$('#ev-power').value=p}catch{}
$('#ev-power').onchange=()=>{try{localStorage.setItem('bookviewer.ev.power.v1',$('#ev-power').value)}catch{}page=0;render()};
get('/api/college/power').then(p=>{powerTeams={};for(const[k,v]of Object.entries(p||{}))powerTeams[k]=new Set(v);render()}).catch(()=>{});
$('#ev-window').onchange=()=>{try{localStorage.setItem('bookviewer.ev.window.v1',$('#ev-window').value)}catch{}page=0;render()};
const oddsRangeStore='bookviewer.ev.probability.v1';
function saveOddsRange(){try{localStorage.setItem(oddsRangeStore,JSON.stringify({enabled:$('#odds-range').checked,min:Number($('#odds-range-min').value),max:Number($('#odds-range-max').value),exempt:$('#odds-range-exempt').checked}))}catch{}}
function validateOddsRange(){const lo=$('#odds-range-min'),hi=$('#odds-range-max');hi.setCustomValidity(Number(lo.value)>Number(hi.value)?'Maximum must be at least the minimum.':'');return lo.checkValidity()&&hi.checkValidity()}
try{const p=JSON.parse(localStorage.getItem(oddsRangeStore)||'null');if(p&&Number.isFinite(p.min)&&Number.isFinite(p.max)&&p.min>=0&&p.max<=100&&p.min<=p.max){$('#odds-range').checked=p.enabled!==false;$('#odds-range-min').value=p.min;$('#odds-range-max').value=p.max;$('#odds-range-exempt').checked=p.exempt!==false}}catch{}
for(const id of ['odds-range','odds-range-min','odds-range-max','odds-range-exempt'])$('#'+id).onchange=()=>{if(!validateOddsRange()){$('#odds-range-min').reportValidity();$('#odds-range-max').reportValidity();return}saveOddsRange();page=0;render()};
$('#search').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{page=0;render()},120)};
$('#reset').onclick=()=>{$('#search').value='';$('#market').value='';$('#book').value='';$('#min-ev').value='0';$('#min-conf').value='0';$('#ev-side').value='';$('#ev-window').value='24';$('#ev-game').value='';$('#ev-power').value='';try{localStorage.removeItem('bookviewer.ev.window.v1');localStorage.removeItem('bookviewer.ev.power.v1')}catch{}$('#odds-range').checked=true;$('#odds-range-min').value=35;$('#odds-range-max').value=65;$('#odds-range-exempt').checked=true;validateOddsRange();saveOddsRange();calendarDay='';page=0;render()};
$('#fixture').onchange=()=>{pagedNav=true;page=Number($('#fixture').value);render();$('.scroll')?.scrollTo(0,0)};
$('#prev').onclick=()=>{pagedNav=true;page--;render();$('.scroll')?.scrollTo(0,0)};
$('#next').onclick=()=>{pagedNav=true;page++;render();$('.scroll')?.scrollTo(0,0)};
$('#content').onclick=async e=>{
 const calendarDate=e.target.closest('[data-calendar-day]');
 if(calendarDate){calendarDay=calendarDate.dataset.calendarDay;render();return}
 const game=e.target.closest('[data-calendar-fixture]');
 if(game){
  requestedFixture=game.dataset.calendarFixture;pagedFixture=requestedFixture;
  $('#search').value='';$('#market').value='';$('#book').value='';switchView('markets');return;
 }
 const toggle=e.target.closest('[data-bestbook-enable]');
 if(toggle){
  toggle.disabled=true;
  try{
   const r=await fetch('/api/feeds/bestbook',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:toggle.dataset.bestbookEnable==='true'})});
   if(!r.ok)throw Error(await r.text());
   health=await get('/api/health');healthAt=Date.now();
   if(view==='health'){data=health.sources||[];render()}
  }catch(err){status('BestBook: '+err.message,true)}finally{toggle.disabled=false}
  return;
 }

 const del=e.target.closest('[data-mock-delete]');
 if(del){
  del.disabled=true;const id=del.dataset.mockDelete;
  try{const r=await fetch('/api/mockbets/'+encodeURIComponent(id),{method:'DELETE'});if(!r.ok)throw Error(await r.text());data=data.filter(x=>x.id!==id);render()}catch(err){status('Mock bet: '+err.message,true);del.disabled=false}
  return;
 }
 const expand=e.target.closest('[data-expand]');
 if(expand){const key=expand.dataset.expand;if(expandedLines.has(key))expandedLines.delete(key);else expandedLines.add(key);render();return}
 const button=e.target.closest('[data-sort]');
 if(button){if(sort===button.dataset.sort)descending=!descending;else{sort=button.dataset.sort;descending=['ev','confidence','odds','fair','kelly','depth'].includes(sort)}page=0;render();return}
 const mockRow=e.target.closest('tr[data-mock]');if(mockRow){inspectMock(mockRow.dataset.mock);return}
 const tr=e.target.closest('[data-market]');if(tr){const cell=e.target.closest('[data-quote-book]'),leg=e.target.closest('[data-pair-side]');inspect({dataset:{...tr.dataset,book:cell?.dataset.quoteBook||tr.dataset.book||'',side:leg?.dataset.pairSide??tr.dataset.side}});}
};
$('#content').onkeydown=e=>{if((e.key==='Enter'||e.key===' ')&&e.target.matches('tr[data-market]')){e.preventDefault();if(e.target.dataset.mock)inspectMock(e.target.dataset.mock);else inspect(e.target)}};
$('#close').onclick=()=>$('#detail').close();
$('#detail-content').onclick=async e=>{
 if(e.target.closest('[data-mock-live]')){const t=mockInspect.bet;inspect({dataset:{market:t.market_id,book:t.venue,side:String(t.side)}});return}
 const bet=e.target.closest('[data-bet-market]');
 if(bet){inspect({dataset:{market:bet.dataset.betMarket,book:bet.dataset.betBook,side:bet.dataset.betSide}});return}

};
$('#detail-content').addEventListener('change',e=>{
 if(e.target.id!=='inspector-bet-selection'||!e.target.value||!detailTarget)return;
 const [book,side]=JSON.parse(e.target.value);inspect({dataset:{market:detailTarget.market,book,side:String(side)}});
});
$('#detail').addEventListener('close',()=>{detailVersion++;clearTimeout(detailTimer);detailRequest?.abort()});
$('#pause').onclick=()=>{
 paused=!paused;$('#pause').setAttribute('aria-pressed',String(paused));text('#pause',paused?'Resume updates':'Pause updates');
 if(paused){clearTimeout(timer);generation++;controller?.abort();controller=null;updateStamp()}else refresh();
};
document.addEventListener('visibilitychange',()=>{if(document.hidden){clearTimeout(timer);generation++;controller?.abort();controller=null}else refresh()});
try{document.documentElement.dataset.theme=localStorage.getItem('bv-theme')||'light'}catch{}
$('#theme').onclick=()=>{const theme=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=theme;try{localStorage.setItem('bv-theme',theme)}catch{}};
$('#odds-format').value=OddsDisplay.get();
$('#odds-format').onchange=()=>{OddsDisplay.set($('#odds-format').value);render()};
let initial='ev';try{const saved=localStorage.getItem('bv-view');if(['ev','parlays','markets','calendar','archive','manual','history','health','mappings','mockbets','betlog'].includes(saved))initial=saved}catch{}
switchView(initial);
