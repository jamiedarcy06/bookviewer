const {test}=require('node:test');
const assert=require('node:assert/strict');
const book=require('../internal/httpapi/ui/order-book.js');
const quote=(a,b,extra={})=>({observed:'2026-11-08T00:00:00Z',legs:[{label:'Over',odds:a},{label:'Under',odds:b}],...extra});
const market=quotes=>({id:'m',key:'nba_player_points',fixture:{id:'f',sport:'nba',start:'2026-11-09T00:00:00Z'},quotes});
const fair={prob:[.538,.462],confident:true,sources:[]};

test('asks are side 0 implied, bids are 1 - side 1 implied, best first',()=>{
 const ob=book.build(market({sportsbet:quote(1.98,1.80),kalshi:quote(1.835,2.105),pinnacle:quote(1.877,2.01)}),fair);
 assert.deepEqual(ob.asks.map(r=>r.book),['sportsbet','pinnacle','kalshi']);
 assert.deepEqual(ob.bids.map(r=>r.book),['kalshi','pinnacle','sportsbet']);
 assert.ok(Math.abs(ob.bids[0].price-(1-1/2.105))<1e-12);
 assert.equal(ob.yes,'Over');assert.equal(ob.no,'Under');
});

test('a cross is flagged on both sides and the spread goes negative',()=>{
 const ob=book.build(market({sportsbet:quote(1.98,1.80),kalshi:quote(1.835,2.105),pinnacle:quote(1.877,2.01)}),fair);
 assert.ok(ob.spread<0);
 assert.deepEqual(ob.asks.filter(r=>r.crossed).map(r=>r.book),['sportsbet']);
 assert.deepEqual(ob.bids.filter(r=>r.crossed).map(r=>r.book),['kalshi']);
});

test('fees move the price; stale quotes never set the best price',()=>{
 const ob=book.build(market({betfair:quote(1.93,2.0),sportsbet:quote(2.5,1.5,{stale:true}),tab:quote(1.9,1.85)}),fair);
 const bf=ob.asks.find(r=>r.book==='betfair');
 assert.ok(bf.fee&&Math.abs(bf.net-(1+.93*.94))<1e-12&&bf.price>bf.raw);
 assert.equal(ob.bestAsk.book,'tab');
 assert.equal(ob.asks.find(r=>r.book==='sportsbet').crossed,false);
});

test('screen prices become their real books; server EV is used only for an unchanged direct quote',()=>{
 const screen=quote(1.87,1.909);screen.legs[0].via_books=[{book:'FD',odds:1.87}];screen.legs[1].via_books=[{book:'FD',odds:1.909}];
 const opps=[{venue:'sportsbet',side:0,odds:1.98,ev:.07,kelly:.071},{venue:'tab',side:0,odds:1.95,ev:.05,kelly:.05}];
 const ob=book.build(market({bestbook:screen,sportsbet:quote(1.98,1.8),tab:quote(1.9,1.85)}),fair,opps);
 assert.ok(ob.asks.some(r=>r.book==='fanduel')&&!ob.asks.some(r=>r.book==='bestbook'));
 const sb=ob.asks.find(r=>r.book==='sportsbet'),tab=ob.asks.find(r=>r.book==='tab');
 assert.equal(sb.ev,.07);assert.equal(sb.kelly,.071);assert.ok(sb.bettable);
 assert.ok(Math.abs(tab.ev-(1.9*.538-1))<1e-12);assert.equal(tab.kelly,null);
 assert.equal(ob.asks.find(r=>r.book==='fanduel').bettable,false);
});

test('no EV without a confident fair',()=>{
 const ob=book.build(market({tab:quote(1.9,1.85)}),{prob:[.5,.5],confident:false});
 assert.equal(ob.asks[0].ev,null);
});

test('Poly, Poly US and 4casters show the quoted price with $ depth; best is still after fees',()=>{
 const poly=quote(2.5,1.639);poly.legs[0].levels=[{odds:2.5,stake:144.16}];
 const ob=book.build(market({polymarket:poly,fourcasters:quote(2.32,1.576),tab:quote(2.45,1.6)}),fair);
 const p=ob.asks.find(r=>r.book==='polymarket');
 assert.ok(p.rawDisplay&&!p.fee&&p.depth===144.16&&p.shown===p.raw&&p.price>p.raw);
 assert.equal(ob.asks.find(r=>r.book==='fourcasters').depth,null);
 // Sorted by the shown (quoted) price: Poly 40.0 before TAB 40.8.
 assert.deepEqual(ob.asks.map(r=>r.book),['polymarket','tab','fourcasters']);
 // After fees Poly is 41.2 > TAB 40.8, so TAB is the real best ask.
 assert.equal(ob.bestAsk.book,'tab');
});
