const {test}=require('node:test');
const assert=require('node:assert/strict');
const model=require('../internal/httpapi/ui/odds-model.js');
test('feed badges distinguish direct, PTO and screen quotes and retain mixed coverage',()=>{
 const market=q=>({displayQuotes:{fanduel:q}});
 const leg=(via='')=>({odds:2,via});
 const direct=market({source:'fanduel',legs:[leg(),leg()]});
 const pto=market({source:'fanduel',legs:[leg('PickTheOdds'),null]});
 const bb=market({source:'bestbook',legs:[leg('FanDuel'),leg('FanDuel')]});
 const fourco=market({source:'fourcodds',legs:[null,leg('FD')]});
 assert.deepEqual(model.feedLabels([direct],'fanduel'),['D']);
 assert.deepEqual(model.feedLabels([pto],'fanduel'),['P']);
 assert.deepEqual(model.feedLabels([bb],'fanduel'),['B']);
 assert.deepEqual(model.feedLabels([fourco],'fanduel'),['4']);
 assert.deepEqual(model.feedLabels([bb,pto,direct,fourco,pto],'fanduel'),['D','P','4','B']);
 assert.deepEqual(model.feedLabels([pto],'sportsbet'),[]);
 assert.deepEqual(model.feedLabels([market({source:'polymarket_us',legs:[leg('Unabated'),leg('Unabated')]})],'fanduel'),['U']);
});
