const {test}=require('node:test');
const assert=require('node:assert/strict');
const display=require('../internal/httpapi/ui/odds-display.js');
test('percentage is the default, with no percent sign; decimal and American preserve value',()=>{
 assert.equal(display.format(2),'50.00');
 assert.equal(display.format(4),'25.00');
 assert.equal(display.format(1.5,'decimal'),'1.500');
 assert.equal(display.format(1.5,'american'),'-200');
 assert.equal(display.format(2,'american'),'+100');
 assert.equal(display.format(4,'american'),'+300');
 for(const value of [null,undefined,NaN,Infinity,0,1])assert.equal(display.format(value),'—');
});
test('selection persists, updates rendered prices, and falls back for unknown formats',()=>{
 const saved={},el={dataset:{decimalOdds:'4'}};
 global.localStorage={setItem:(key,value)=>saved[key]=value};
 global.document={querySelectorAll:()=>[el]};
 display.set('american');
 assert.equal(saved['bv-odds-format'],'american');
 assert.equal(el.textContent,'+300');
 assert.equal(display.format(2),'+100');
 display.set('unknown');
 assert.equal(el.textContent,'25.00');
 delete global.localStorage;delete global.document;
});
