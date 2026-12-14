'use strict';
(function(root){
 const fee=()=>root.OrderBook||(typeof require!=='undefined'?require('./order-book.js'):null);
 const model=()=>root.OddsModel||(typeof require!=='undefined'?require('./odds-model.js'):null);
 function choices(m){
  const M=model(),expanded=M.expand(m),out=[];
  for(const [book,q]of Object.entries(expanded.displayQuotes)){
   if(M.isReference(book))continue;
   for(const side of M.sides(m)){
    const leg=q.legs[side];if(!(leg?.odds>1))continue;
    out.push({book,side,odds:leg.odds,label:leg.label||M.selection(m,side),source:q.source});
   }
  }
  return out.sort((a,b)=>M.bookOrder(a.book,b.book)||a.side-b.side);
 }
 // Rounded down to the nearest $5 so sizing never exceeds Kelly or known depth.
 function size(book,odds,fair,bankroll=1000,depth=null){
  const net=fee().net(book,odds);
  if(!Number.isFinite(net)||!(net>1)||!Number.isFinite(fair)||!(fair>0&&fair<1)||!Number.isFinite(bankroll)||!(bankroll>0))return {ev:null,stake:0};
  const ev=net*fair-1,kelly=Math.max(0,ev/(net-1))*bankroll*.5;
  const cap=Number.isFinite(depth)&&depth>=0?depth:Infinity;
  return {ev,stake:Math.floor((Math.min(kelly,cap)+1e-9)/5)*5};
 }
 // Two-way fairs are entered as Yes cents, then converted to the selected side.
 const yesFair=(side,twoWay,pSide)=>pSide==null||!twoWay||side===0?pSide:1-pSide;
 const sideFair=(side,twoWay,shown)=>shown==null||!twoWay||side===0?shown:1-shown;
 let node=null,key='',current=null,dirty=new Set(),pending=false,saved=false,requestID='',check=null,checkedAt=0,checking=false;
 const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const dollars=v=>'$'+(Number(v)||0).toFixed(2);
 function warnings(){
  const box=node?.querySelector('[data-slip-warn]');if(!box)return;
  const out=[];
  if(check){
   const stake=Number(el('stake').value)||0;
   if(!check.balance_recorded)out.push('No balance logged for '+esc(current.name)+'. Add its deposits in Bet log so stakes can be checked.');
   else if(stake>check.cash_available+1e-9)out.push('Stake '+dollars(stake)+' is more than the '+dollars(check.cash_available)+' logged as available on '+esc(current.name)+'.');
   const name=b=>typeof bookName==='function'?bookName(b):b;
   for(const d of check.duplicates||[])out.push('Same bet already logged'+(d.book===current.book?'':' at '+esc(name(d.book)))+': <strong>'+esc(d.selection)+'</strong> ('+dollars(d.stake)+' @ '+esc(d.price)+').');
   for(const c of check.conflicts)out.push('Pulls against your open '+esc(current.name)+' bet: <strong>'+esc(c.selection)+'</strong> ('+esc(c.market)+', '+dollars(c.stake)+' @ '+esc(c.price)+'): '+esc(c.reason)+'.');
  }
  box.innerHTML=out.map(x=>'<p class="error">⚠ '+x+'</p>').join('')+(check?.notes||[]).map(x=>'<p class="muted">'+esc(x)+'</p>').join('');
 }
 async function loadCheck(){
  if(checking||saved)return;
  const k=key,qs=new URLSearchParams({market:current.market,book:current.book,side:current.side});
  checking=true;checkedAt=Date.now();
  try{const r=await fetch('/api/bet-log/check?'+qs);if(r.ok&&k===key){check=await r.json();warnings()}}catch{}finally{checking=false}
 }
 const el=n=>node.querySelector('[name="'+n+'"]');
 function calculate(){
  const odds=Number(el('odds').value),p=sideFair(current.side,current.twoWay,Number(el('fair').value)/100);
  const same=Math.abs(odds-current.odds)<1e-8;
  const result=size(current.book,odds,p,Number(el('bankroll').value),same?current.depth:null);
  if(!dirty.has('stake'))el('stake').value=result.stake||'';
  const v=current.twoWay&&result.ev!=null?fee().yesView(current.side,fee().net(current.book,odds),p):null;
  node.querySelector('[data-slip-ev]').textContent=result.ev==null?'Enter odds and fair':(v?.edge!=null?(v.edge>=0?'+':'')+(v.edge*100).toFixed(2)+'c edge · ':'')+(result.ev*100).toFixed(2)+'% EV after fees';
  node.querySelector('[data-slip-size]').textContent='Suggested stake: $'+result.stake+' · ½ Kelly, rounded down to $5'+(same&&current.depth!=null?' · capped at quoted liquidity':'');
  warnings();
  node.querySelector('[data-slip-depth]').textContent=!same?'Liquidity is unknown at your edited odds.':current.depth==null?'No liquidity recorded at this price.':'Quoted liquidity: $'+current.depth.toFixed(2);
 }
 function defaults(){
  if(saved||pending)return;
  const shown=yesFair(current.side,current.twoWay,current.fair);
  for(const name of ['odds','fair'])if(!dirty.has(name))el(name).value=name==='odds'?current.odds:shown==null?'':Number((shown*100).toFixed(3));
  const v=current.twoWay?fee().yesView(current.side,fee().net(current.book,current.odds),current.fair):null;
  node.querySelector('[data-slip-current]').textContent=current.twoWay
   ?'Latest quote: '+current.name+' '+v.kind+' '+(v.price==null?'?':(v.price*100).toFixed(2))+' @'+current.odds+' · model fair: '+(shown==null?'unavailable':(shown*100).toFixed(2))+(current.yesLabel?' (Yes = '+current.yesLabel+')':'')
   :'Latest quote: '+current.odds+' · model fair: '+(current.fair==null?'unavailable':(current.fair*100).toFixed(2)+'%');
  if(!saved)calculate();
 }
 function reset(){node=null;key='';current=null;dirty=new Set();pending=false;saved=false;check=null;checkedAt=0}
 function mount(target,info){
  const nextKey=info.market+'|'+info.book+'|'+info.side;
  if(nextKey!==key){reset();key=nextKey}
  current=info;
  if(!node){
   const fairLabel=info.twoWay?'Fair (Yes, c)':'Your fair (%)';
   requestID=root.crypto.randomUUID();
   node=document.createElement('section');node.id='bet-slip';node.className='bet-slip';
   node.innerHTML='<h3>Record or flag this selection</h3><p data-slip-match></p><p><strong data-slip-selection></strong></p><p class="muted">Place the bet with your bookie, then record the accepted odds and stake here. Or flag it to track CLV without placing a bet.</p><p data-slip-current class="muted"></p><form class="bet-slip-form">'+
    '<label>Decimal odds<input name="odds" type="number" min="1.000001" step="any" required></label>'+
    '<label>'+fairLabel+'<input name="fair" type="number" min="0.000001" max="99.999999" step="any" required></label>'+
    '<label>Bankroll $<input name="bankroll" type="number" min="0.01" step="any" value="1000" required></label>'+
    '<label>Stake $<input name="stake" type="number" min="0.01" step="any" required></label>'+
    '<label>Notes<input name="note" type="text" maxlength="2000"></label>'+
    '<button type="button" data-slip-reset>Use current odds & fair</button><button type="submit">Record placed bet</button><button type="button" data-slip-flag title="Track CLV without placing a bet">⚑ Flag for CLV</button></form>'+
    '<p><strong data-slip-ev></strong> · <span data-slip-size></span></p><p data-slip-depth class="muted"></p><div data-slip-warn class="slip-warn" role="status"></div><p data-slip-status role="status"></p>';
   node.addEventListener('input',e=>{if(e.target.name){dirty.add(e.target.name);calculate()}});
   node.querySelector('[data-slip-reset]').onclick=()=>{for(const name of ['odds','fair','stake'])dirty.delete(name);defaults()};
   const save=async (e,flag=false)=>{
    e.preventDefault();if(pending||saved)return;
    const activeNode=node,c={...current},form=node.querySelector('form'),button=form.querySelector('[type=submit]'),status=node.querySelector('[data-slip-status]');
    if(flag&&!el('odds').reportValidity())return;
    if(flag&&el('fair').value!==''&&!el('fair').reportValidity())return;
    const body={market:c.market,book:c.book,side:c.side,odds:Number(el('odds').value),fair:el('fair').value===''?0:sideFair(c.side,c.twoWay,Number(el('fair').value)/100),stake:flag?0:Number(el('stake').value),flag,note:el('note').value,request_id:requestID};
    pending=true;for(const input of form.elements)input.disabled=true;status.textContent='Saving…';
    try{
     const response=await fetch('/api/bet-log/from-market',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
     if(!response.ok)throw Error((await response.text()).trim());
     if(node!==activeNode)return;
     saved=true;status.className='positive';status.textContent=flag?'⚑ Flagged @ '+body.odds+' on '+c.name+' for CLV. No bet placed. View it in Bet log.':'Recorded $'+body.stake.toFixed(2)+' @ '+body.odds+' on '+c.name+'. View it in Bet log.';
     for(const input of form.elements)input.disabled=true;
     button.textContent=flag?'Selection flagged':'Bet recorded';root.BetLogView?.refresh();root.refreshEvFlags?.();
    }catch(err){status.className='error';status.textContent=err.message;for(const input of form.elements)input.disabled=false}finally{if(node===activeNode)pending=false}
   };
   node.querySelector('form').onsubmit=e=>save(e);
   node.querySelector('[data-slip-flag]').onclick=e=>save(e,true);
  }
  if(target!==node)target.replaceWith(node);
  node.querySelector('[data-slip-match]').textContent=info.match+' · '+info.sport.toUpperCase();
  node.querySelector('[data-slip-selection]').textContent=info.selection+' · '+info.marketName+' · '+info.name;
  defaults();
  if(!check||Date.now()-checkedAt>20000)loadCheck();
 }
 const api={size,choices,mount,reset,yesFair,sideFair};
 if(typeof module!=='undefined')module.exports=api;else root.BetSlip=api;
})(globalThis);
