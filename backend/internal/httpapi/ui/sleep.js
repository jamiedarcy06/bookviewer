// Sleep (CLV-only) menu in the app bar (2026-12-06). Schedules
// DATA/operations/sleep.json through /api/sleep; the supervisor restarts the
// backend collecting only open bets' games until then, and back in full mode
// after. The page loses its connection for a minute or two at each switch.
(function(){
  const menu=document.getElementById('sleep');
  if(!menu)return;
  const label=document.getElementById('sleep-label'),until=document.getElementById('sleep-until'),
        go=document.getElementById('sleep-go'),wake=document.getElementById('sleep-wake'),note=document.getElementById('sleep-note');
  const hhmm=t=>t.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
  const day=t=>{const d=new Date();return t.toDateString()===d.toDateString()?'':t.toLocaleDateString([],{weekday:'short'})+' ';};
  // The next occurrence of HH:MM (local); today if still ahead, else tomorrow.
  const next=v=>{const [h,m]=v.split(':').map(Number);const t=new Date();t.setHours(h,m,0,0);if(t<=new Date())t.setDate(t.getDate()+1);return t;};
  function show(s){
    const w=s&&s.scheduled,now=Date.now()/1000;
    const active=!!(w&&w.from<=now);
    menu.classList.toggle('sleeping',!!(s&&s.clv_only)||active);
    menu.classList.toggle('scheduled',!!w&&!active);
    wake.hidden=!w&&!(s&&s.clv_only);
    if(w){
      const f=new Date(w.from*1000),u=new Date(w.until*1000);
      label.textContent=active?'Asleep → '+day(u)+hhmm(u):'Sleep at '+day(f)+hhmm(f);
      note.textContent=(active?'Asleep':'Scheduled '+day(f)+hhmm(f))+' until '+day(u)+hhmm(u)+(s.clv_only?' · tracking '+s.games+' game'+(s.games===1?'':'s'):active?' · restarting in CLV-only mode…':'');
      wake.textContent=active?'Wake now':'Cancel';
    }else if(s&&s.clv_only){
      label.textContent='Waking…';note.textContent='Sleep over; restarting in full mode…';wake.hidden=true;
    }else{
      label.textContent='Sleep';note.textContent='';
    }
  }
  async function refresh(){
    try{const r=await fetch('/api/sleep',{cache:'no-store'});if(r.ok)show(await r.json());}catch(_){label.textContent=menu.classList.contains('sleeping')?'Restarting…':label.textContent;}
  }
  async function post(body){
    note.textContent='Saving…';
    try{
      const r=await fetch('/api/sleep',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if(!r.ok){note.textContent=(await r.text()).trim();return;}
      show(await r.json());
    }catch(e){note.textContent=String(e);}
  }
  if(!until.value)until.value='22:00';
  go.addEventListener('click',()=>{if(!until.value){note.textContent='Pick a time';return;}post({until:next(until.value).toISOString()});});
  wake.addEventListener('click',()=>post({wake:true}));
  document.addEventListener('click',e=>{if(menu.open&&!menu.contains(e.target))menu.open=false;});
  refresh();setInterval(refresh,15000);
})();
