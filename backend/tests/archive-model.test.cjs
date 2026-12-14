const {test}=require('node:test');
const assert=require('node:assert/strict');
const {select,summary}=require('../internal/httpapi/ui/archive-model.js');
const epoch=Date.parse('2026-11-07T00:00:00Z')/1000;
const point=(from,to,changes={})=>({from:epoch+from,to:epoch+to,start:new Date((epoch+7200)*1000).toISOString(),odds:2.2,net:2.2,fair:.5,ev:.1,depth:100,...changes});
const bet=(id,path,changes={})=>({id,fixture_id:'f',market_id:'m',sport:'nba',match:'BOS v NYK',market:'match_winner',subject:'',line:null,side:0,venue:'sportsbet',outcome:'BOS',settlement:{status:'won'},path,...changes});
const run=(bets,rules={})=>select({bets},rules);
const near=(a,b)=>assert.ok(Math.abs(a-b)<1e-8,`${a} != ${b}`);

test('negative EV research uses fixed stakes, and closing values never choose entries',()=>{
 const b=bet('negative',[point(0,30,{odds:1.9,net:1.9,fair:.5,ev:-.05})],{closing:{fair:.6,provisional:false}});
 assert.equal(run([b],{threshold:-.1}).bets.length,0);
 const selected=run([b],{threshold:-.1,flatStake:10}).bets[0];
 assert.equal(selected.stake,10);near(selected.clv,1.9*.6-1);
 const provisional=run([{...b,closing:{fair:.1,provisional:true}}],{threshold:-.1,flatStake:10}).bets[0];
 assert.equal(provisional.clv,null);assert.equal(provisional.entry_ts,selected.entry_ts);
 assert.throws(()=>run([b],{threshold:-1.1}),/threshold/);
});

test('after-fee Kelly, depth cap and EV shrink',()=>{
 const b=bet('a',[point(0,30)]);
 near(run([b]).bets[0].stake,1000*.5*(2.2*.5-1)/1.2);
 near(run([b],{shrink:.5}).bets[0].stake,1000*.5*(2.2*.5-1)/1.2*.5);
 const capped=bet('b',[point(0,30,{depth:10,odds:2.3,net:2.2})]);
 assert.equal(run([capped]).bets[0].stake,10);
 near(run([capped],{capDepth:false}).bets[0].stake,1000*.5*(2.2*.5-1)/1.2);
});
test('reaction delay uses contemporaneous quote and resets at a gap or failed filter',()=>{
 const b=bet('a',[point(0,10),point(10,30,{odds:2.4,net:2.4,ev:.2})]);
 const chosen=run([b],{delay:15}).bets[0];
 assert.equal(chosen.entry_ts,epoch+15);assert.equal(chosen.odds,2.4);
 assert.equal(run([bet('a',[point(0,10),point(20,30)])],{delay:15}).bets.length,0);
 assert.equal(run([bet('a',[point(0,10,{segment:0}),point(10,20,{segment:1})])],{delay:15}).bets.length,0);
 assert.equal(run([bet('a',[point(0,10),point(10,20,{ev:.01}),point(20,30)])],{delay:15}).bets.length,0);
});
test('kickoff window uses each interval start, not a future correction',()=>{
 const b=bet('a',[point(0,10),point(10,50,{start:new Date((epoch+14400)*1000).toISOString()})]);
 assert.equal(run([b],{hours:3,delay:15}).bets.length,0);
 assert.equal(run([b],{hours:3}).bets[0].entry_ts,epoch);
});
test('unknown liquidity, max EV, odds and sizing guard entries',()=>{
 const b=bet('a',[point(0,30,{depth:null})]);
 assert.equal(run([b],{unknownDepth:false}).bets.length,0);
 assert.equal(run([b],{unknownDepth:true,minDepth:500}).bets.length,1);
 assert.equal(run([b],{maxEV:.05}).bets.length,0);
 assert.equal(run([b],{minOdds:3}).bets.length,0);
 assert.equal(run([b],{shrink:0}).bets.length,0);
 assert.throws(()=>run([b],{delay:NaN}));
 assert.throws(()=>run([b],{shrink:2}));
});
test('one book chooses earliest entry then best EV, never a later better price',()=>{
 const a=bet('a',[point(0,30)]),b=bet('b',[point(0,30,{ev:.15})],{venue:'tabtouch'}),c=bet('c',[point(1,30,{ev:.3})],{venue:'unibet'});
 assert.equal(run([a,b,c],{bestBook:true}).bets[0].id,'b');
 assert.equal(run([a,c],{bestBook:true}).bets[0].id,'a');
 assert.equal(run([a,b,c]).bets.length,3);
 assert.equal(run([a,bet('d',[point(0,30)],{side:1})],{onePosition:true}).bets.length,1);
});
test('settlement never changes entry choice, unknown remains pending',()=>{
 const b=bet('a',[point(0,30)]),won=run([b]).bets[0],pending=run([{...b,settlement:{status:'pending'}}]).bets[0];
 assert.equal(won.entry_ts,pending.entry_ts);assert.equal(won.stake,pending.stake);assert.equal(pending.profit,null);
 assert.equal(run([{...b,settlement:{status:'void'}}]).summary.expected,0);
});
test('correlated alternate lines and books sum their sigmas within a side',()=>{
 const b=bet('a',[point(0,30)]),first=run([b]).bets[0];
 const s=summary([first,{...first,id:'other',market_id:'other-rung',line:1.5}]);
 near(s.sigma,2*first.stake*first.net*Math.sqrt(.25));
 assert.equal(s.games,1);assert.equal(s.clusteredZ,null);
});
test('a deep level behind a thin top is liquidity at the EV it still meets',()=>{
 // $1 at 2.5 (40c) over $2000 at 2.44 (41c): fair .45 -> 12.5% then 9.8% EV.
 const lv=[[2.5,2.5,1],[2.44,2.44,2000]],row=point(0,30,{odds:2.5,net:2.5,fair:.45,ev:2.5*.45-1,depth:1,lv});
 const b=bet('deep',[row]);
 assert.equal(run([b],{minDepth:500}).bets.length,1);                 // 2001 available at >= 3%
 assert.equal(run([b],{threshold:.11,minDepth:500}).bets.length,0);   // only $1 still >= 11%
 const chosen=run([b],{flatStake:1000}).bets[0];
 assert.equal(chosen.stake,1000);assert.equal(chosen.available,2001);
 near(chosen.net,(1*2.5+999*2.44)/1000);                                 // blended fill price
 near(chosen.top_net,2.5);
 assert.equal(run([bet('limit',[{...row,limit:300}])],{flatStake:1000}).bets[0].stake,300);
});
test('liquidity tiers accept lower EV only with enough depth',()=>{
 const thin=bet('thin',[point(0,30,{ev:.04,depth:50,lv:[[2.08,2.08,50]],fair:.5,odds:2.08,net:2.08})]);
 const deep=bet('deep',[point(0,30,{ev:.04,depth:5000,lv:[[2.08,2.08,5000]],fair:.5,odds:2.08,net:2.08})],{market_id:'m2'});
 const rules={threshold:.06,tiers:[{ev:.03,depth:1000}]};
 assert.deepEqual(run([thin,deep],rules).bets.map(b=>b.id),['deep']);
 assert.equal(run([thin,deep],rules).bets[0].required_ev,.03);
 assert.equal(run([thin,deep],{threshold:.06}).bets.length,0);
});
test('fair-confidence rules read the stretch quality and refuse unknown quality',()=>{
 const q={src:['kalshi','pinnacle'],pin:1500,spread:.02,dis:.01};
 const good=bet('g',[point(0,30,{q})]),bare=bet('b',[point(0,30)],{market_id:'m3'});
 assert.equal(run([good,bare],{requirePinnacle:true}).bets.map(b=>b.id).join(),'g');
 assert.equal(run([good],{minSources:3}).bets.length,0);
 assert.equal(run([good],{minPinLimit:1000}).bets.length,1);
 assert.equal(run([good],{minPinLimit:2000}).bets.length,0);
 assert.equal(run([good],{maxSpread:.01}).bets.length,0);
 assert.equal(run([good],{maxDisagreement:.005}).bets.length,0);
 assert.equal(run([good,bare]).bets.length,2);
});
test('rules below the archive EV floor are refused, not silently truncated',()=>{
 const b=bet('a',[point(0,30)]);
 assert.throws(()=>select({bets:[b],ev_floor:0},{threshold:-.01}),/floor/);
 assert.throws(()=>select({bets:[b],ev_floor:0},{threshold:.03,tiers:[{ev:-.01,depth:1}]}),/floor/);
 assert.equal(select({bets:[b],ev_floor:0},{threshold:0}).bets.length,1);
});
