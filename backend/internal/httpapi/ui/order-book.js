'use strict';
// The market inspector's order book. A two-way market is one contract: side 0
// is "Yes". A book's side-0 price is an ASK (what buying Yes costs) and its
// side-1 price, flipped, is a BID (backing No = selling Yes at 1 - p(No)).
// Best/cross/spread use after-fee prices, so a cross is a real arb. Exchanges
// whose fee is small and per-share (Polymarket, Poly US, 4casters) DISPLAY
// their raw quoted price with the book's $ depth instead (user's call,
// 2026-11-10); their EV is still after fees.
const RAW_DISPLAY=new Set(['polymarket','polymarket_us','fourcasters']);
// $ stakeable at the top of book: first ladder level, capped by a book limit.
function depthOf(leg){
 const top=leg?.levels?.[0]?.stake,lim=leg?.limit;
 if(top>0&&lim>0)return Math.min(top,lim);
 return top>0?top:lim>0?lim:null;
}
(function(root){
const Model=root.OddsModel||(typeof require!=='undefined'?require('./odds-model.js'):null);
// Mirrors fair.Net in backend/internal/fair/fair.go: keep the two in step.
function net(venue,odds){
 if(!(odds>1))return null;
 if(venue==='betfair')return 1+(odds-1)*.94;
 if(venue==='fourcasters')return 1+(odds-1)*.99;
 if(venue==='polymarket'||venue==='polymarket_us'){
  const rate=venue==='polymarket_us'?.0695:.05,p=1/odds;
  return 1/(p*(1+rate*(1-p)));
 }
 return odds;
}
function build(market,fair,opportunities=[],sel=null){
 const m=market.displayQuotes?market:Model.expand(market);
 if(Model.sides(m).length===3){
  const prob=fair?.confident&&!fair.reason?fair.prob:null,rows=[];
  for(const [book,q]of Object.entries(m.displayQuotes))for(const side of [0,1,2]){
   const l=q.legs[side];if(!(l?.odds>1))continue;
   const o=opportunities.find(o=>o.venue===book&&o.side===side),n=net(book,l.odds);
   rows.push({book,side,odds:l.odds,bid:l.bid,depth:depthOf(l),ev:q.stale?null:o?.ev??(prob?n*prob[side]-1:null),stale:q.stale,gone:q.gone||null,observed:q.observed});
  }
  rows.sort((a,b)=>a.side-b.side||b.odds-a.odds||a.book.localeCompare(b.book));
  const outcomes=[0,1,2].map(i=>Model.selection(m,i));return {threeWay:true,outcomes,rows,prob,yes:outcomes.join(' / '),no:'',asks:[],bids:[]};
 }
 const prob=fair&&fair.confident&&!fair.reason&&fair.prob?.slice(0,2).length===2&&fair.prob.slice(0,2).every(p=>Number.isFinite(p)&&p>=0&&p<=1)?fair.prob:null;
 // Opportunity rows are the server's own EV for bettable books, each against
 // a fair that excludes that book; only a direct, unchanged quote uses them.
 const opps=new Map(opportunities.map(o=>[o.venue+':'+o.side,o]));
 const bettable=new Set(opportunities.map(o=>o.venue));
 const asks=[],bids=[];
 for(const [book,q] of Object.entries(m.displayQuotes)){
  q.legs.forEach((leg,side)=>{
   const n=net(book,leg?.odds);if(!n)return;
   const o=q.source===book?opps.get(book+':'+side):null,own=o&&o.odds===leg.odds;
   // A departed book's last price (q.gone, withDeparted) is shown greyed
   // with no EV: it can't be taken.
   const ev=q.gone?null:own?o.ev:prob?n*prob[side]-1:null;
   const raw=RAW_DISPLAY.has(book);
   const row={book,side,odds:leg.odds,net:n,fee:n!==leg.odds&&!raw,rawDisplay:raw,depth:depthOf(leg),ev,kelly:own?o.kelly:null,
    bettable:!q.gone&&bettable.has(book)&&q.source===book,stale:!!q.stale,gone:q.gone||null,observed:q.observed,label:leg.label};
   const price=side===0?1/n:1-1/n,quoted=side===0?1/leg.odds:1-1/leg.odds;
   (side===0?asks:bids).push({...row,price,raw:quoted,shown:raw?quoted:price});
  });
 }
 // Rows sort by the price shown; the best (and so any cross) is after fees.
 asks.sort((a,b)=>a.shown-b.shown||a.book.localeCompare(b.book));
 bids.sort((a,b)=>b.shown-a.shown||a.book.localeCompare(b.book));
 const live=rs=>rs.filter(r=>!r.stale);
 const bestAsk=live(asks).reduce((x,r)=>!x||r.price<x.price?r:x,null),bestBid=live(bids).reduce((x,r)=>!x||r.price>x.price?r:x,null);
 // With a book being bet (sel: {book, side}; side null = either of its
 // sides), only crosses WITH that book are marked: its row, and each live row
 // on the other side that crosses it (user's call, 2026-11-18: two other
 // books crossing each other is noise when you're betting this one).
 // Without one, every row past the opposite best is marked.
 const mine=sel?.book?[...asks,...bids].filter(r=>r.book===sel.book&&!r.stale&&(sel.side==null||r.side===sel.side)):null;
 let selCross=null;
 if(mine){
  for(const r of [...asks,...bids])r.crossed=false;
  selCross=mine.map(r=>{
   const other=(r.side===0?bids:asks).filter(o=>!o.stale&&o.book!==r.book&&(r.side===0?o.price>r.price:o.price<r.price));
   for(const o of other)o.crossed=true;
   r.crossed=other.length>0;
   const best=other.reduce((x,o)=>!x||(r.side===0?o.price>x.price:o.price<x.price)?o:x,null);
   return {row:r,count:other.length,best,edge:best?Math.abs(best.price-r.price):0};
  });
  // Crosses between OTHER books still get a quieter light-blue shade
  // (user's call, 2026-11-19), so they're visible without competing with
  // the bet book's own crosses, which keep the orange.
  for(const r of asks)r.crossedOther=!r.crossed&&!r.stale&&!!bestBid&&r.price<bestBid.price;
  for(const r of bids)r.crossedOther=!r.crossed&&!r.stale&&!!bestAsk&&r.price>bestAsk.price;
 }else{
  for(const r of asks)r.crossed=!r.stale&&!!bestBid&&r.price<bestBid.price;
  for(const r of bids)r.crossed=!r.stale&&!!bestAsk&&r.price>bestAsk.price;
 }
 // Any book asking below fair or bidding above it (after fees, so +EV to
 // take) is green (user's call, 2026-11-19). Shading precedence in the
 // inspector: crossed with the bet book (orange) > beats fair (green) >
 // crossed between other books (blue).
 const fairYes=prob?prob[0]:null;
 for(const r of asks)r.beatsFair=!r.stale&&fairYes!=null&&r.price<fairYes;
 for(const r of bids)r.beatsFair=!r.stale&&fairYes!=null&&r.price>fairYes;
 return {selCross,yes:m.quotes&&Object.values(m.quotes)[0]?.legs?.[0]?.label||'Yes',no:m.quotes&&Object.values(m.quotes)[0]?.legs?.[1]?.label||'No',
  asks,bids,bestAsk,bestBid,spread:bestAsk&&bestBid?bestAsk.price-bestBid.price:null,fair:prob?prob[0]:null};
}
// One bet in the order book's own terms (user's call, 2026-11-19: "visualise
// everything in terms of the orderbook"). Side 0 is buying Yes at an ASK of
// 1/net; side 1 is backing No, i.e. selling Yes at a BID of 1 - 1/net. The fair
// is Yes's; edge is how far the bet sits past it in cents (+ = value).
function yesView(side,net,fairSide){
 const kind=side===0?'ask':'bid',price=net>1?(side===0?1/net:1-1/net):null;
 const fair=Number.isFinite(fairSide)&&fairSide>=0&&fairSide<=1?(side===0?fairSide:1-fairSide):null;
 const edge=price!=null&&fair!=null?(side===0?fair-price:price-fair):null;
 return {kind,price,fair,edge};
}
// Books that have left the market (the live inspector's `departed`: withdrawn
// by their feed, or aged out), added back as stale rows carrying their last
// quote and `gone` {how, at, last}: greyed in the order book with when they
// were last fetched, never a best price, cross, fair or EV. A book still
// quoted (directly or through a screen) keeps its live row.
function withDeparted(market,departed){
 if(!departed?.length)return market;
 const m=market.displayQuotes?market:Model.expand(market),dq={...m.displayQuotes};
 for(const d of departed){
  if(!d?.quote?.legs)continue;
  const one=Model.expand({...market,quotes:{[d.venue]:d.quote}}).displayQuotes;
  for(const [book,q] of Object.entries(one)){
   if(dq[book])continue;
   dq[book]={...q,stale:true,gone:{how:d.how,at:d.gone_at,last:d.quote.observed}};
  }
 }
 // Yes / No labels come from the first live quote; with every book gone, a departed one's.
 const quotes=Object.keys(market.quotes||{}).length?market.quotes:{[departed[0].venue]:departed[0].quote};
 return {...m,quotes,displayQuotes:dq};
}
const api={net,build,depthOf,yesView,withDeparted,RAW_DISPLAY};
if(typeof module!=='undefined')module.exports=api;else root.OrderBook=api;
})(globalThis);
