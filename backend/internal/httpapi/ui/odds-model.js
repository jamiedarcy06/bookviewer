'use strict';
// Paired markets stay intact: never join opposing prices across different rungs.
(function(root){
// Pinnacle then Sportradar (both reference lines) sit between ProphetX and FanDuel (user, 2026-11-20).
const priority=['kalshi','novig','polymarket','polymarket_us','fourcasters','prophetx','pinnacle','sportradar','fanduel','draftkings'];
const australian=['betfair','sportsbet','ladbrokes','ladbrokesuk','tab','tabtouch','betr','pointsbet','pointsbetca','unibet','betright','crownbet','palmerbet','playup','tradiebet','dabble','neds','bluebet','boombet','betdeluxe'];
const exchanges=new Set(['kalshi','novig','polymarket','polymarket_us','fourcasters','betfair','pascal','predictfun']);
// Reference lines: shown in their own column, never a Best/Avg price. Sportradar
// is no-vig (both sides sum to 100%); a book adds its vig to it, so it would win
// Best on every side and no one can bet it (user, 2026-11-20).
const references=new Set(['sportradar']);
const isReference=v=>references.has(bookID(v));
function bookID(name){
 const id=String(name).toLowerCase().replace(/[^a-z0-9]/g,'');
 if(({bally:'ballybet',betonlineag:'betonline',bookmakereu:'bookmaker',b365:'bet365',betrivers:'rivers'})[id])return ({bally:'ballybet',betonlineag:'betonline',bookmakereu:'bookmaker',b365:'bet365',betrivers:'rivers'})[id];
 return ({fd:'fanduel',dk:'draftkings','4c':'fourcasters','4cx':'fourcasters','4casters':'fourcasters',polyus:'polymarket_us',polymarketus:'polymarket_us',mgm:'betmgm',hr:'hardrock',hardrockbet:'hardrock',espnbet:'thescore',ts:'thescore',pb:'pointsbet',sb:'sportsbet',lb:'ladbrokes',sr:'sportradar'})[id]||id;
}
function bookOrder(a,b){
 const rank=x=>priority.includes(x)?priority.indexOf(x):australian.includes(x)?100+australian.indexOf(x):200;
 return rank(a)-rank(b)||a.localeCompare(b);
}
function expand(m){
 const out={};
 // Direct quotes win over a delayed screen quote of the same book.
 for(const [venue,q] of Object.entries(m.quotes)){
  if(!['bestbook','fourcodds','unabated'].includes(venue)&&!bookID(venue).startsWith('sharpbook'))out[venue]={...q,source:venue};
 }
 for(const source of ['bestbook','fourcodds','unabated']){
  const q=m.quotes[source];if(!q)continue;
  q.legs.forEach((leg,side)=>{
   const prices=leg.via_books?.length?leg.via_books:leg.via?[{book:leg.via,odds:leg.odds,since:leg.source_at}]:[];
   for(const p of prices){
    const id=bookID(p.book);if(id.startsWith('sharpbook')||!(p.odds>1)||out[id]?.source===id)continue;
    if(!out[id])out[id]={...q,source,legs:[null,null]};
    // Keep BestBook when both screens cover a book; don't create a hybrid pair.
    if(out[id].source!==source)continue;
    out[id].legs[side]={...leg,odds:p.odds,via:p.book,via_books:[],source_at:p.since,delayed:true};
   }
  });
 }
 return {...m,displayQuotes:out};
}
function feedLabels(markets,book){
 const labels=new Set();
 for(const m of markets){
  const q=m.displayQuotes?.[book];if(!q)continue;
  for(const leg of q.legs){
   if(!(leg?.odds>1))continue;
   labels.add(({bestbook:'B',fourcodds:'4',unabated:'U'})[q.source]||({PickTheOdds:'P',Unabated:'U'})[leg.via]||'D');
  }
 }
 return ['D','P','4','B','U'].filter(label=>labels.has(label));
}
function sides(m){return /^(?:epl|ucl|laliga)_(?:h1_|h2_)?result$/.test(m.key)?[0,1,2]:[0,1];}
function stats(m){
 const quotes=Object.entries(m.displayQuotes||expand(m).displayQuotes).filter(([v,q])=>!q.stale&&!isReference(v));
 const best=sides(m).map(s=>Math.max(0,...quotes.map(([,q])=>q.legs[s]?.odds||0)));
 const average=sides(m).map(s=>{
  const prices=quotes.filter(([v,q])=>{
   if(!exchanges.has(v))return true;
   const l=q.legs[s],other=q.legs[1-s];
   // Width is measured in implied probability (7 percentage points).
   if(l?.bid>0&&l?.ask>0)return l.ask>=l.bid&&l.ask-l.bid<=.070000001;
   return sides(m).every(i=>q.legs[i]?.odds>1)&&sides(m).reduce((t,i)=>t+1/q.legs[i].odds,0)-1<=.070000001;
  }).map(([,q])=>q.legs[s]?.odds).filter(x=>x>1);
  return prices.length?prices.length/prices.reduce((n,x)=>n+1/x,0):null;
 });
 return {best,average,hold:best.every(x=>x>1)?best.reduce((t,o)=>t+1/o,0)-1:null};
}
function evIndex(markets,rows){
 const byID=new Map(markets.map(m=>[m.id,m])),out=new Map();
 for(const r of rows){
  const m=byID.get(r.market_id),q=m?.displayQuotes?.[r.venue];
  // EV rows are the server's execution allowlist. Screen prices and a quote
  // that changed between the two API snapshots cannot inherit their highlight.
  if(r.ev>0&&q&&!q.stale&&q.source===r.venue&&q.legs[r.side]?.odds===r.odds){
   out.set(r.market_id+':'+r.side+':'+r.venue,r.ev);
  }
 }
 return out;
}
function sectionHasEV(section,index){
 // Collapsed alternate rungs have their own +EV badge. They must not mark
 // the displayed main lines as +EV when none of those lines is executable.
 return section.families.some(({main})=>Object.keys(main.displayQuotes).some(book=>
  sides(main).some(side=>index.has(main.id+':'+side+':'+book))));
}
function selection(m,side){
 // A screen may quote only one side. Preserve the complementary contract's
 // label even when it has no price, rather than inventing a different rung.
 return Object.values(m.quotes).map(q=>q.legs[side]?.label).find(Boolean)||'Unavailable';
}
function mainRank(m){
 const qs=Object.values(m.displayQuotes||expand(m).displayQuotes).filter(q=>!q.stale&&sides(m).every(i=>q.legs[i]?.odds>1));
 const balance=qs.length?qs.reduce((n,q)=>n+Math.abs(1/q.legs[0].odds-1/q.legs[1].odds),0)/qs.length:Infinity;
 return {coverage:qs.length,balance};
}
const footballProps=['pass_yards','pass_tds','rush_yards','touchdowns','rec_yards','receptions','pass_rush_yards','rush_rec_yards','pass_completions','pass_attempts','interceptions','rush_attempts','longest_pass','longest_rush','longest_reception'];
const basketballProps=['points','rebounds','assists','threes','pra','pts_reb','pts_ast','reb_ast','steals','blocks','double_double','triple_double'];
const propLabels={pass_yards:'Passing yards',pass_tds:'Touchdown passes',rush_yards:'Rushing yards',touchdowns:'Touchdowns',rec_yards:'Receiving yards',receptions:'Receptions',pass_rush_yards:'Passing + rushing yards',rush_rec_yards:'Rushing + receiving yards',pass_completions:'Pass completions',pass_attempts:'Pass attempts',interceptions:'Interceptions thrown',rush_attempts:'Rush attempts',longest_pass:'Longest completion',longest_rush:'Longest rush',longest_reception:'Longest reception',points:'Points',rebounds:'Rebounds',assists:'Assists',threes:'Threes made',pra:'Points + rebounds + assists',pts_reb:'Points + rebounds',pts_ast:'Points + assists',reb_ast:'Rebounds + assists',steals:'Steals',blocks:'Blocks',double_double:'Double double',triple_double:'Triple double'};
function playerStat(key){
 const stat=key.replace(/^.*?_player_/,''),period=stat.match(/^(h[12]|q[1-4])_/);
 return {stat:period?stat.slice(period[0].length):stat,period:period?.[1]||''};
}
function propName(key){
 const {stat,period}=playerStat(key);
 return (period?({h1:'1H',h2:'2H',q1:'Q1',q2:'Q2',q3:'Q3',q4:'Q4'})[period]+' · ':'')+(propLabels[stat]||stat.replace(/_/g,' '));
}
function familyOrder(a,b){
 const rank=k=>{
  if(k.includes('_player_')){
   const {stat,period}=playerStat(k),order=/^(nfl|ncaaf)_/.test(k)?footballProps:basketballProps;
   const i=order.indexOf(stat),p=['','h1','h2','q1','q2','q3','q4'].indexOf(period);
   // Full-game staples first, then the same stat order for each period.
   return 100+Math.max(0,p)*100+(i<0?90:i);
  }
  return k==='match_winner'||['epl_result','ucl_result','laliga_result'].includes(k)?0:k.endsWith('_line')?1:k.endsWith('_total_points')?2:3;
 };
 return rank(a.label)-rank(b.label)||a.label.localeCompare(b.label);
}
function group(markets){
 const fixtures=new Map();
 for(const raw of markets){
  const m=raw.displayQuotes?raw:expand(raw),f=m.fixture;
  if(!fixtures.has(f.id))fixtures.set(f.id,{fixture:f,sections:new Map()});
  const player=m.key.includes('_player_'),main=['match_winner','epl_result','epl_total_goals','ucl_result','ucl_total_goals','laliga_result','laliga_total_goals','tennis_game_line','tennis_total_games','tennis_set_line',f.sport+'_line',f.sport+'_total_points'].includes(m.key);
  const section=player?'Player · '+m.subject:main?'Main lines':f.sport==='nba'?'Game markets':'Other markets';
  const sections=fixtures.get(f.id).sections;
  if(!sections.has(section))sections.set(section,new Map());
  const families=sections.get(section),id=m.key+'|'+(m.subject||'');
  if(!families.has(id))families.set(id,{id,label:m.key,markets:[]});
  families.get(id).markets.push(m);
 }
 const sectionRank=label=>label==='Main lines'?0:label==='Game markets'?1:label==='Other markets'?3:2;
 return [...fixtures.values()].sort((a,b)=>Date.parse(a.fixture.start)-Date.parse(b.fixture.start)||a.fixture.id.localeCompare(b.fixture.id)).map(f=>({...f,sections:[...f.sections].sort(([a],[b])=>sectionRank(a)-sectionRank(b)||a.localeCompare(b)).map(([label,families])=>({label,families:[...families.values()].sort(familyOrder).map(family=>{
  const ranked=[...family.markets].sort((a,b)=>{const x=mainRank(a),y=mainRank(b);return y.coverage-x.coverage||x.balance-y.balance||(a.line??0)-(b.line??0)||a.id.localeCompare(b.id)});
  return {...family,main:ranked[0],alternates:ranked.slice(1).sort((a,b)=>(a.line??0)-(b.line??0)||a.id.localeCompare(b.id))};
 })}))}));
}
// Include collapsed rungs and check each side independently.
function coverage(family){
 const out={};
 for(const m of [family.main,...family.alternates]){
  for(const [book,q] of Object.entries(m.displayQuotes)){
   if(!out[book])out[book]=sides(m).map(()=>false);
   for(const side of sides(m))if(q.legs[side]?.odds>1)out[book][side]=true;
  }
 }
 return out;
}
function fixtureBooks(fixture){
 const books=new Set();
 for(const section of fixture.sections)for(const family of section.families){
  for(const [book,sides] of Object.entries(coverage(family)))if(sides.some(Boolean))books.add(book);
 }
 return books;
}
function snapshotAge(observed,now=Date.now()){
 const t=Date.parse(observed);if(!Number.isFinite(t))return 'age unknown';
 const seconds=Math.max(0,Math.floor((now-t)/1000));
 return seconds<60?seconds+'s':seconds<3600?Math.floor(seconds/60)+'m':seconds<86400?Math.floor(seconds/3600)+'h '+Math.floor(seconds%3600/60)+'m':Math.floor(seconds/86400)+'d';
}
const api={sides,isReference,feedLabels,fixtureBooks,coverage,snapshotAge,bookID,bookOrder,expand,stats,evIndex,sectionHasEV,group,selection,familyOrder,propName};
if(typeof module!=='undefined')module.exports=api;else root.OddsModel=api;
})(globalThis);
