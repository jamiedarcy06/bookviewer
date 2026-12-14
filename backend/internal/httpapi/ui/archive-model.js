'use strict';
// Pure replay shared by the browser and Node's offline tests. Settlement and
// future path values are never consulted while selecting an entry.
(function(root){
// Liquidity at an EV requirement: the $ on every ladder level (row.lv, best
// first: [odds, after-fee odds, $]) whose own price still meets it, capped at
// the book's own limit. Without a ladder, the recorded top-of-book depth.
// null = unknown. A $1 top level over $2000 one cent worse is $2001, not $1.
function liquidity(row,minEV){
 if(Array.isArray(row.lv)&&row.lv.length){
  let total=0;for(const [,net,stake] of row.lv)if(net*row.fair-1>=minEV-1e-12&&Number.isFinite(stake)&&stake>0)total+=stake;
  return Number.isFinite(row.limit)&&row.limit>=0?Math.min(total,row.limit):total;
 }
 return Number.isFinite(row.depth)&&row.depth>=0?row.depth:null;
}
// Fills `stake` down the ladder (levels meeting minEV), returning the blended
// after-fee price actually obtained.
function fillNet(row,stake,minEV){
 if(!Array.isArray(row.lv)||!row.lv.length||stake<=0)return row.net;
 let left=stake,paid=0,got=0;
 for(const [,net,size] of row.lv){
  if(left<=0)break;if(!(net*row.fair-1>=minEV-1e-12)||!(size>0))continue;
  const take=Math.min(left,size);paid+=take;got+=take*net;left-=take;
 }
 if(left>0){paid+=left;got+=left*row.net} // beyond the recorded ladder (cap off): top price
 return got/paid;
}
// Fair-value confidence rules read row.q (sources weighted on this side,
// Pinnacle's limit, widest source spread, largest source disagreement).
function confident(row,rules){
 const wants=rules.requirePinnacle||rules.minSources>0||rules.minPinLimit>0||Number.isFinite(rules.maxSpread)||Number.isFinite(rules.maxDisagreement);
 if(!wants)return true;
 const q=row.q;if(!q)return false;
 if(rules.requirePinnacle&&!(q.src||[]).includes('pinnacle'))return false;
 if(rules.minSources>0&&(q.src||[]).length<rules.minSources)return false;
 if(rules.minPinLimit>0&&!(q.pin>=rules.minPinLimit))return false;
 if(Number.isFinite(rules.maxSpread)&&q.spread!=null&&q.spread>rules.maxSpread)return false;
 if(Number.isFinite(rules.maxDisagreement)&&!(q.dis<=rules.maxDisagreement))return false;
 return true;
}
function select(archive, r={}) {
 const rules={threshold:.03,maxEV:Infinity,hours:4,minutes:0,minOdds:1,maxOdds:Infinity,minDepth:0,unknownDepth:true,capDepth:true,delay:0,fraction:.5,shrink:1,bankroll:1000,flatStake:0,tiers:[],...r};
 if(!Number.isFinite(rules.threshold)||rules.threshold < -1)throw Error('Invalid EV threshold');
 // The archive keeps only stretches at or above its floor: a lower rule
 // would silently see a truncated history, so it is refused.
 const floor=Number.isFinite(archive.ev_floor)?archive.ev_floor:-Infinity;
 const tiers=(rules.tiers||[]).filter(t=>t&&Number.isFinite(t.ev)&&Number.isFinite(t.depth));
 for(const t of [{ev:rules.threshold},...tiers])if(t.ev<floor-1e-12)throw Error(`EV ${(t.ev*100).toFixed(2)}% is below this archive's ${(floor*100).toFixed(2)}% floor`);
 for(const t of tiers)if(t.depth<0||t.ev>rules.maxEV)throw Error('Invalid liquidity tier');
 for(const k of ['hours','minutes','minOdds','minDepth','delay','fraction','shrink','bankroll','flatStake'])if(!Number.isFinite(rules[k])||rules[k]<0)throw Error('Invalid rule: '+k);
 if(rules.maxEV<rules.threshold||rules.maxOdds<rules.minOdds||rules.hours*60<=rules.minutes)throw Error('Rule range is empty');
 if(rules.shrink>1||rules.fraction>1)throw Error('Kelly fraction and EV multiplier must be between 0 and 1');
 const selected=[];
 for(const bet of archive.bets){
  if(rules.sport&&bet.sport!==rules.sport||rules.books?.length&&!rules.books.includes(bet.venue)||rules.markets?.length&&!rules.markets.includes(bet.market))continue;
  if(rules.search&&!`${bet.match} ${bet.outcome} ${bet.subject}`.toLowerCase().includes(rules.search.toLowerCase()))continue;
  let since=null,previousEnd=null,previousSegment=null;
  for(const row of bet.path){
   const start=Date.parse(row.start)/1000,begin=Math.max(row.from,start-rules.hours*3600),end=Math.min(row.to,start-rules.minutes*60);
   const base=row.ev<=rules.maxEV&&row.odds>=rules.minOdds&&row.odds<=rules.maxOdds&&begin<end&&confident(row,rules);
   // The base rule, or any (EV, liquidity) tier: the lowest EV requirement met.
   let need=null,available=null;
   if(base){
    const liq=liquidity(row,rules.threshold);
    if(row.ev>=rules.threshold&&(liq!==null?liq>=rules.minDepth:rules.unknownDepth)){need=rules.threshold;available=liq}
    for(const t of tiers){
     if(need!==null&&t.ev>=need||row.ev<t.ev)continue;
     const l=liquidity(row,t.ev);
     if(l!==null&&l>=t.depth){need=t.ev;available=l}
    }
   }
   const known=available!==null;
   if(need===null){since=null;previousEnd=null;continue}
   if(since===null||previousEnd===null||begin>previousEnd||previousSegment!==(row.segment??0))since=begin;
   previousEnd=end;previousSegment=row.segment??0;
   const entry=Math.max(begin,since+rules.delay);
   if(entry>=end)continue;
   // Shrink EV by shrinking fair towards this executable price's break-even.
   const adjustedFair=1/row.net+(row.fair-1/row.net)*rules.shrink;
   const kelly=Math.max(0,Math.min(1,(row.net*adjustedFair-1)/(row.net-1)));
   const requested=Math.min(rules.bankroll,rules.flatStake||kelly*rules.bankroll*rules.fraction);
   const stake=rules.capDepth&&known?Math.min(requested,available):requested;
   if(stake<=0)continue;
   const net=fillNet(row,stake,need);
   selected.push({...bet,...row,net,top_net:row.net,required_ev:need,available,entry_ts:entry,stake,requested,depth_capped:stake<requested});
   break;
  }
 }
 selected.sort((a,b)=>a.entry_ts-b.entry_ts||b.ev-a.ev||a.id.localeCompare(b.id));
 const positions=new Set(),sides=new Set(),bets=[];
 for(const b of selected){
  const side=b.market_id+'|'+b.side,position=[b.fixture_id,b.market,b.subject,b.line??''].join('|');
  if(rules.bestBook&&sides.has(side)||rules.onePosition&&positions.has(position))continue;
  sides.add(side);positions.add(position);
  // Settlement affects reporting only, after all entry decisions.
  const status=b.settlement.status;
  b.status=status;b.profit=status==='won'?b.stake*(b.net-1):status==='lost'?-b.stake:['push','void'].includes(status)?0:null;
  b.clv=b.closing&&!b.closing.provisional?b.net*b.closing.fair-1:null;
  bets.push(b);
 }
 return {bets,summary:summary(bets),rules};
}
function summary(bets){
 let profit=0,stake=0,expected=0,equity=0,peak=0,drawdown=0,settled=0,won=0,lost=0,voids=0;
 const correlated=new Map(),games=new Map();
 for(const b of bets){
  if(b.profit===null)continue;
  settled++;profit+=b.profit;stake+=b.stake;equity+=b.profit;peak=Math.max(peak,equity);drawdown=Math.max(drawdown,peak-equity);
  if(b.status==='won')won++;else if(b.status==='lost')lost++;else voids++;
  if(!['won','lost'].includes(b.status))continue;
  const e=b.stake*(b.net*b.fair-1),sd=b.stake*b.net*Math.sqrt(b.fair*(1-b.fair));
  expected+=e;
  // Same market-side across alternate rungs/books is treated as perfectly
  // correlated. Distinct groups are assumed independent for the model band.
  const group=[b.fixture_id,b.market,b.subject,b.side].join('|');
  correlated.set(group,(correlated.get(group)||0)+sd);
  games.set(b.fixture_id,(games.get(b.fixture_id)||0)+b.profit-e);
 }
 const sigma=Math.sqrt([...correlated.values()].reduce((a,v)=>a+v*v,0));
 const residuals=[...games.values()],n=residuals.length,mean=n?residuals.reduce((a,b)=>a+b,0)/n:0;
 const clusteredSE=n>1?Math.sqrt(n/(n-1)*residuals.reduce((a,v)=>a+(v-mean)**2,0)):null;
 return {entries:bets.length,settled,pending:bets.length-settled,won,lost,voids,stake,profit,roi:stake?profit/stake:null,expected,sigma,
  modelZ:sigma?(profit-expected)/sigma:null,clusteredZ:clusteredSE?(profit-expected)/clusteredSE:null,games:n,drawdown,
  unknownDepth:bets.filter(b=>b.depth==null).length,capped:bets.filter(b=>b.depth_capped).length};
}
const api={select,summary,liquidity,fillNet};if(typeof module!=='undefined'&&module.exports)module.exports=api;else root.ArchiveModel=api;
})(globalThis);
