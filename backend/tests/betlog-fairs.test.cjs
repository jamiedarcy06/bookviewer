const {test}=require('node:test');
const assert=require('node:assert/strict');
const FairEdits=require('../internal/httpapi/ui/betlog-fairs.js');

test('54.1 to 56.5 saves a probability and restores on reopen',async()=>{
 let persisted={fair:'0.52',close_fair:'0.541'};
 const edits=new FairEdits(persisted,async body=>{persisted=JSON.parse(JSON.stringify(body))});
 edits.edit('close_fair','56.5');await edits.save();
 assert.ok(Math.abs(Number(persisted.close_fair)-.565)<1e-12);
 assert.equal(persisted.fair,'0.52');
 const reopened=new FairEdits(persisted,async()=>{});
 assert.ok(Math.abs(Number(reopened.values.close_fair)*100-56.5)<1e-12);
 edits.reset('close_fair');await edits.save();assert.equal(persisted.close_fair,'');
});

test('rapid edits queue in order, and duplicate blur/submit does not overwrite the latest',async()=>{
 const writes=[],finish=[],states=[];
 const edits=new FairEdits({fair:'.5',close_fair:'.541'},body=>{writes.push(body);return new Promise(resolve=>finish.push(resolve))},s=>states.push(s));
 edits.edit('close_fair','56.5');const first=edits.save();
 await Promise.resolve();
 edits.edit('close_fair','57');const second=edits.save();edits.save();
 assert.equal(writes.length,1);finish.shift()();await first;await Promise.resolve();
 assert.equal(writes.length,2);finish.shift()();await second;
 assert.equal(Number(writes.at(-1).close_fair),.57);assert.equal(states.at(-1),'saved');
});

test('failed saves show an error, can retry the same value, and do not block later edits',async()=>{
 let attempts=0,persisted;const states=[];
 const edits=new FairEdits({fair:'.5'},async body=>{if(++attempts===1)throw Error('disk full');persisted=body},(state,error)=>states.push([state,error?.message]));
 edits.edit('fair','56.5');await assert.rejects(edits.save(),/disk full/);
 assert.deepEqual(states.at(-1),['error','disk full']);
 await edits.save();assert.ok(Math.abs(Number(persisted.fair)-.565)<1e-12);
 edits.edit('fair','57');await edits.save();assert.equal(Number(persisted.fair),.57);
});

test('returning to the saved value clears the unsaved indicator without a write',async()=>{
 let writes=0;const states=[];
 const edits=new FairEdits({fair:'0.565'},async()=>{writes++},s=>states.push(s));
 edits.edit('fair','56.6');edits.edit('fair','56.5');await edits.save();
 assert.equal(writes,0);assert.equal(states.at(-1),'saved');
});
