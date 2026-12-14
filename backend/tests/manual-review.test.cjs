const {test}=require('node:test');
const assert=require('node:assert/strict');
const review=require('../internal/httpapi/ui/manual-review.js');
const order=require('../internal/httpapi/ui/order-book.js');
const near=(a,b)=>assert.ok(Math.abs(a-b)<1e-12,`${a} != ${b}`);
const snapshot=()=>({fair:{confident:true,prob:[.4442,.5558,0],sources:[{venue:'pinnacle'}]},opportunities:[{venue:'unibet',side:1,odds:1.81,ev:.0059}],market:{id:'m',key:'nba_player_points',fixture:{sport:'nba'},quotes:{unibet:{observed:'2026-11-12T00:00:00Z',legs:[{label:'Allen Over 11.5',odds:1.92},{label:'Allen Under 11.5',odds:1.81}]}}}});

test('Under fair and user input use the order book Yes basis and round-trip',()=>{
 const bet={market:'nba_player_points',side:1};
 near(review.toBookFair(bet,.5558),.4442);
 near(review.toBetFair(bet,.4),.6);
 for(const p of [0,.4,1])near(review.toBookFair(bet,review.toBetFair(bet,p)),p);
 assert.equal(review.toBookFair(bet,null),null);
});
test('closing override changes the same fair, EV, Kelly and green highlights throughout the book',()=>{
 const bet={market:'nba_player_points',side:1,close_fair:.6,close_method:'manual override'};
 const original=snapshot(),d=review.closingSnapshot(bet,original);
 near(d.fair.prob[0],.4);near(d.fair.prob[1],.6);
 near(d.opportunities[0].ev,1.81*.6-1);
 assert.equal(d.fair.sources[0].venue,'manual');
 near(original.fair.prob[0],.4442);assert.equal(original.opportunities[0].ev,.0059);
 const ob=order.build(d.market,d.fair,d.opportunities,{book:'unibet',side:1});
 near(ob.fair,.4);near(ob.bids[0].ev,1.81*.6-1);assert.equal(ob.bids[0].beatsFair,true);
});
test('recorded fair stays tied to the book and boundary fair values remain usable',()=>{
 for(const p of [0,.5558,1]){
  const d=review.closingSnapshot({market:'nba_player_points',side:1,close_fair:p},snapshot());
  near(order.build(d.market,d.fair,d.opportunities).fair,1-p);
  near(order.yesView(1,1.81,p).fair,1-p);
 }
});
test('three-way fairs remain on the selection and preserve the other outcomes ratio',()=>{
 const b={market:'epl_result',side:1,close_fair:.5},d=snapshot();d.fair.prob=[.4,.3,.3];
 assert.equal(review.toBetFair(b,.5),.5);
 const out=review.closingSnapshot(b,d);near(out.fair.prob.reduce((s,p)=>s+p,0),1);near(out.fair.prob[0]/out.fair.prob[2],4/3);
});
