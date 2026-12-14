const {test}=require('node:test');
const assert=require('node:assert/strict');
const {size,choices}=require('../internal/httpapi/ui/bet-slip.js');
test('half Kelly uses edited odds and fair and rounds down to $5',()=>{
 assert.deepEqual(size('sportsbet',2,.55),{ev:.10000000000000009,stake:50});
 assert.equal(size('sportsbet',2,.527).stake,25);
 assert.equal(size('sportsbet',2.2,.55).stake,85);
 assert.equal(size('sportsbet',2,.55,2000).stake,100);
});
test('known liquidity caps sizing without rounding above it',()=>{
 assert.equal(size('sportsbet',2,.55,1000,23.8).stake,20);
 assert.equal(size('sportsbet',2,.55,1000,0).stake,0);
 assert.equal(size('sportsbet',2,.5001).stake,0);
});
test('no positive stake for invalid inputs or a negative edge',()=>{
 for(const p of [null,0,1,NaN,Infinity])assert.equal(size('sportsbet',2,p).stake,0);
 assert.equal(size('sportsbet',2,.49).stake,0);
 assert.equal(size('sportsbet',1,.55).stake,0);
 assert.equal(size('sportsbet',2,.55,NaN).stake,0);
});
test('suggestion includes exchange fees',()=>{
 const b=size('betfair',2,.55);
 assert.ok(Math.abs(b.ev-.067)<1e-12);
 assert.equal(b.stake,35);
 assert.equal(size('fourcasters',2,.55).stake,45);
 assert.ok(size('polymarket',2,.55).stake<50);
});
test('inspector choices carry the exact book, selection and side from direct and screen prices',()=>{
 const m={key:'epl_result',fixture:{name_a:'Arsenal',name_b:'Chelsea'},quotes:{
  sportsbet:{legs:[{label:'Arsenal',odds:2},{label:'Chelsea',odds:3},{label:'Draw',odds:3.5}]},
  unabated:{legs:[{label:'Arsenal',via_books:[{book:'Sportsbet',odds:2.2},{book:'FD',odds:2.1},{book:'Sportradar',odds:2.3}]},{label:'Chelsea',via_books:[{book:'FD',odds:2.9}]},{label:'Draw',via_books:[{book:'FD',odds:3.4}]}]}
 }};
 const cs=choices(m);
 assert.equal(cs.length,6);
 assert.deepEqual(cs.find(c=>c.book==='sportsbet'&&c.side===0),{book:'sportsbet',side:0,odds:2,label:'Arsenal',source:'sportsbet'});
 assert.deepEqual(cs.find(c=>c.book==='fanduel'&&c.side===2),{book:'fanduel',side:2,odds:3.4,label:'Draw',source:'unabated'});
});
test('two-way fair is shown as Yes (side 0) and converted back for the selection',()=>{
 const {yesFair,sideFair}=require('../internal/httpapi/ui/bet-slip.js');
 assert.ok(Math.abs(yesFair(1,true,.625)-.375)<1e-12);
 assert.equal(yesFair(0,true,.4),.4);
 assert.equal(yesFair(1,false,.3),.3);
 assert.equal(yesFair(1,true,null),null);
 assert.ok(Math.abs(sideFair(1,true,.375)-.625)<1e-12);
 assert.equal(sideFair(2,false,.3),.3);
});
