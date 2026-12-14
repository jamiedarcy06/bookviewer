const {test}=require('node:test');
const assert=require('node:assert/strict');
const {eligible,calculate}=require('../internal/httpapi/ui/parlays.js');
const leg=(id,extra={})=>({id,match:id,sport:'nba',venue:'sportsbet',odds:2,fair:.55,ev:.1,start:new Date(Date.now()+3600000).toISOString(),...extra});
const close=(a,b)=>assert.ok(Math.abs(a-b)<1e-10,`${a} != ${b}`);
test('independent games compound EV, probability edge and half Kelly correctly',()=>{
 const r=calculate([leg('a'),leg('b')]);
 close(r.odds,4);close(r.fair,.3025);close(r.ev,.21);close(r.edge,.0525);
 close(r.kelly,.07);close(r.stake,35);close(r.expected,7.35);close(r.profit,105);
});
test('final book quote, bankroll and fraction drive sizing; negative EV stakes zero',()=>{
 const legs=[leg('a'),leg('b')];
 const r=calculate(legs,{bankroll:2000,fraction:.25,offered:5});
 close(r.ev,.5125);close(r.stake,64.06);
 assert.equal(calculate(legs,{offered:3}).stake,0);
 for(const offered of [0,1,NaN,Infinity])assert.ok(calculate(legs,{offered}).error);
 for(const bankroll of [0,-10,NaN,Infinity])assert.ok(calculate(legs,{bankroll}).error);
 for(const fraction of [0,-1,2,NaN])assert.ok(calculate(legs,{fraction}).error);
});
test('same game is excluded across markets, start-time discrepancies and sides',()=>{
 assert.ok(calculate([leg('a'),leg('b',{match:'A',market:'nba_player_points',side:1,start:new Date(Date.now()+7200000).toISOString()})]).error);
 assert.ok(calculate([leg('a'),leg('b',{sport:'nfl'})]).error);
 assert.ok(calculate([leg('a'),leg('b',{venue:'tab'})]).error);
 assert.ok(calculate([leg('a')]).error);
 assert.ok(calculate(Array.from({length:21},(_,i)=>leg(String(i)))).error);
});
test('exchanges, reference screens, started games and nonpositive legs are excluded',()=>{
 for(const venue of ['polymarket','betfair','novig','fourcasters','kalshi','bestbook','unabated','sportradar','unknown'])assert.equal(eligible(leg('a',{venue})),false);
 for(const extra of [{ev:0},{fair:0},{fair:1},{odds:Infinity},{start:new Date(0).toISOString()},{start:new Date(Date.now()+25*3600000).toISOString()}]){
  assert.equal(eligible(leg('a',extra)),false);
  assert.ok(calculate([leg('a'),leg('b',extra)]).error);
 }
});
