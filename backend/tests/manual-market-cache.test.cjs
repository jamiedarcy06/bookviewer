const {test}=require('node:test');
const assert=require('node:assert/strict');
const Cache=require('../internal/httpapi/ui/manual-market-cache.js');
const turn=()=>new Promise(resolve=>setImmediate(resolve));

test('a closing snapshot delivered with the saved decision renders without another fetch',async()=>{
 let calls=0;const c=new Cache(async()=>{calls++;throw Error('closing fetch should not happen')});
 const snapshot={entry_id:'decided-entry',fair:{prob:[.4,.6,0]}};
 c.prime('session/market?entry=decided-entry&at=close',snapshot);
 assert.equal(c.peek('session/market?entry=decided-entry&at=close'),snapshot);
 assert.equal(await c.get('session/market?entry=decided-entry&at=close'),snapshot);
 assert.equal(calls,0);
});
test('foreground joins the preload and finished snapshots are reused',async()=>{
 const calls=[],resolve={};const c=new Cache(key=>{calls.push(key);return new Promise(r=>resolve[key]=r)},8,1);
 c.warm(['a','b','c']);await turn();assert.deepEqual(calls,['a']);
 const a=c.get('a');resolve.a({entry_id:'a'});await a;await turn();assert.deepEqual(calls,['a','b']);
 assert.deepEqual(await c.get('a'),{entry_id:'a'});assert.equal(calls.filter(x=>x==='a').length,1);
 resolve.b({entry_id:'b'});await turn();resolve.c({entry_id:'c'});await turn();
 assert.deepEqual(c.peek('c'),{entry_id:'c'});
});
test('warming only follows explicit entry keys; switching session cancels old work',async()=>{
 const calls=[],signals={};const c=new Cache((key,signal)=>{calls.push(key);signals[key]=signal;return new Promise((resolve,reject)=>signal.addEventListener('abort',()=>reject(Error('aborted'))))},8,1);
 c.warm(['session1/entry1','session1/entry2']);await turn();c.clear();await turn();
 assert.equal(signals['session1/entry1'].aborted,true);assert.deepEqual(calls,['session1/entry1']);assert.equal(c.items.size,0);
});

test('two upcoming entry rebuilds can preload together without exceeding the bound',async()=>{
 const calls=[],resolve={};const c=new Cache(key=>{calls.push(key);return new Promise(r=>resolve[key]=r)});
 c.warm(['a','b','c']);await turn();assert.deepEqual(calls,['a','b']);
 resolve.a({});await turn();assert.deepEqual(calls,['a','b','c']);
 resolve.b({});resolve.c({});await turn();
});
test('failed rebuilds retry and completed snapshots stay bounded',async()=>{
 let attempts=0;const c=new Cache(async key=>{if(key==='bad'&&attempts++===0)throw Error('temporary');return {key}},2);
 await assert.rejects(c.get('bad'));assert.deepEqual(await c.get('bad'),{key:'bad'});
 await c.get('one');await c.get('two');assert.equal(c.items.size,2);assert.equal(c.peek('bad'),null);
});
