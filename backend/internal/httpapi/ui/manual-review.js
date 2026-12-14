'use strict';
// CLV is stored on the bet's side. The two-way inspector quotes side 0 (Yes).
(function(root){
 const book=root.OrderBook||(typeof require!=='undefined'?require('./order-book.js'):null);
 const threeWay=b=>['epl_result','ucl_result','laliga_result'].includes(b.market)||b.side===2;
 const toBookFair=(b,p)=>p==null?null:!threeWay(b)&&b.side===1?1-p:p;
 const toBetFair=toBookFair;
 function closingSnapshot(b,d){
  if(b.close_fair==null)return d;
  const original=d.fair||{},prob=[...(original.prob||[0,0,0])],p=b.close_fair;
  if(threeWay(b)){
   const rest=prob.reduce((sum,x,i)=>sum+(i===b.side?0:x),0);
   for(let i=0;i<3;i++)prob[i]=i===b.side?p:rest>0?(1-p)*prob[i]/rest:(1-p)/2;
  }else{prob[0]=toBookFair(b,p);prob[1]=1-prob[0];prob[2]=0}
  const manual=b.close_method==='manual override';
  const fair={...original,prob,confident:true,reason:'',...(manual?{sources:[{venue:'manual',mid:prob,weight:prob.map(()=>1),note:'Your closing fair'}]}:{})};
  const opportunities=(d.opportunities||[]).map(o=>{
   const n=book.net(o.venue,o.odds),ev=n*prob[o.side]-1;
   return {...o,fair:prob[o.side],ev,kelly:n>1?Math.max(0,ev/(n-1)):0};
  });
  return {...d,fair,opportunities,manual_fair:manual,recorded_fair:original};
 }
 const api={threeWay,toBookFair,toBetFair,closingSnapshot};
 if(typeof module!=='undefined'&&module.exports)module.exports=api;else root.ManualReview=api;
})(globalThis);
