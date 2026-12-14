const {test}=require('node:test');
const assert=require('node:assert/strict');
const model=require('../internal/httpapi/ui/odds-model.js');
const book=require('../internal/httpapi/ui/order-book.js');
const result=()=>({id:'epl-result',key:'epl_result',fixture:{id:'f',sport:'epl',name_a:'Fulham',name_b:'Manchester City',start:'2026-11-21T12:30:00Z'},quotes:{
 pinnacle:{legs:[{label:'Fulham',odds:8},{label:'Manchester City',odds:1.4},{label:'Draw',odds:5}]},
 sportsbet:{legs:[{label:'Fulham',odds:7.5},{label:'Manchester City',odds:1.4},{label:'Draw',odds:5.5}]}
}});
test('EPL moneyline remains three-way through stats, coverage and EV highlighting',()=>{
 const m=model.expand(result()),s=model.stats(m);
 assert.deepEqual(model.sides(m),[0,1,2]);assert.deepEqual(s.best,[8,1.4,5.5]);
 assert.ok(Math.abs(s.hold-(1/8+1/1.4+1/5.5-1))<1e-12);
 const ev=model.evIndex([m],[{market_id:m.id,side:2,venue:'sportsbet',odds:5.5,ev:.04}]);
 assert.ok(ev.has(m.id+':2:sportsbet'));
 const grouped=model.group([m]);assert.equal(grouped[0].sections[0].label,'Main lines');
 assert.equal(model.sectionHasEV(grouped[0].sections[0],ev),true);
 assert.deepEqual(model.coverage(grouped[0].sections[0].families[0]).sportsbet,[true,true,true]);
});
test('missing draw never turns an EPL moneyline into home versus away',()=>{
 const m=result();for(const q of Object.values(m.quotes))q.legs[2]={label:'Draw',odds:0};
 assert.deepEqual(model.sides(m),[0,1,2]);assert.equal(model.stats(m).hold,null);
 const ob=book.build(m,{confident:true,prob:[.1,.7,.2]});
 assert.equal(ob.threeWay,true);assert.deepEqual(ob.outcomes,['Fulham','Manchester City','Draw']);
 assert.deepEqual(ob.asks,[]);assert.deepEqual(ob.bids,[]);
 assert.equal(ob.rows.some(r=>r.side===2),false);
});
test('three-way inspector prices the draw directly and does not flip away into a bid',()=>{
 const m=result(),ob=book.build(m,{confident:true,prob:[.12,.69,.19]});
 const draw=ob.rows.find(r=>r.side===2&&r.book==='sportsbet');
 assert.ok(Math.abs(draw.ev-(5.5*.19-1))<1e-12);
 assert.equal(ob.rows.find(r=>r.side===1&&r.book==='sportsbet').odds,1.4);
});

for(const league of ['ucl']){
 test(league+' result renders all three independent outcomes in board and inspector',()=>{
  const m=result();m.key=league+'_result';m.fixture.sport=league;
  assert.deepEqual(model.sides(m),[0,1,2]);
  assert.deepEqual(model.stats(m).best,[8,1.4,5.5]);
  assert.equal(model.group([m])[0].sections[0].label,'Main lines');
  const ob=book.build(m,{confident:true,prob:[.12,.69,.19]});
  assert.equal(ob.threeWay,true);assert.equal(ob.rows.find(r=>r.side===2&&r.book==='sportsbet').odds,5.5);
  for(const q of Object.values(m.quotes))q.legs[2]={label:'Draw',odds:0};
  assert.equal(model.stats(m).hold,null);assert.deepEqual(model.sides(m),[0,1,2]);
 });
}

test('live UI has a fixed 24-hour horizon and no time-selector reset reference',()=>{
 const fs=require('node:fs'),path=require('node:path'),root=path.join(__dirname,'../internal/httpapi/ui');
 const html=fs.readFileSync(path.join(root,'index.html'),'utf8'),app=fs.readFileSync(path.join(root,'app.js'),'utf8');
 assert.ok(html.includes('data-sport="ucl"'));assert.ok(!html.includes('id="hours"'));assert.ok(!app.includes("$('#hours')"));assert.ok(!html.includes('7 days'));assert.ok(!app.includes('7 days'));
});
