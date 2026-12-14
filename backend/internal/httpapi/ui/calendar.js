'use strict';
// The schedule uses the same canonical fixtures and 24-hour window as the board.
const CalendarView=(()=>{
 const zone='Australia/Sydney';
 const dayFormat=new Intl.DateTimeFormat('en-CA',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit'});
 const headingFormat=new Intl.DateTimeFormat('en-AU',{timeZone:zone,weekday:'long',day:'numeric',month:'long'});
 const timeFormat=new Intl.DateTimeFormat('en-AU',{timeZone:zone,hour:'2-digit',minute:'2-digit',hour12:false});
 const escape=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const dayKey=value=>dayFormat.format(new Date(value));
 function upcoming(fixtures,{sport='',term='',now=Date.now()}={}){
  term=term.trim().toLowerCase();
  const seen=new Set();
  return fixtures.filter(f=>{
   const start=Date.parse(f.start);
   if(f.live||!Number.isFinite(start)||start<=now||start>now+24*3600000||seen.has(f.id))return false;
   if(sport&&f.sport!==sport)return false;
   if(term&&![f.name_a,f.name_b,f.sport].join(' ').toLowerCase().includes(term))return false;
   seen.add(f.id);return true;
  }).sort((a,b)=>Date.parse(a.start)-Date.parse(b.start)||String(a.id).localeCompare(String(b.id)));
 }
 function render(fixtures,{sport='',term='',day='',now=Date.now()}={}){
  const all=upcoming(fixtures,{sport,term,now}),groups=new Map();
  for(const f of all){const key=dayKey(f.start);if(!groups.has(key))groups.set(key,[]);groups.get(key).push(f)}
  const today=dayKey(now);
  // Dates come from fixtures: never promise coverage beyond the collection window.
  const tabs='<div class="calendar-dates" role="group" aria-label="Game date">'+
   '<button data-calendar-day="" class="'+(!day?'active':'')+'" aria-pressed="'+!day+'">All upcoming <span>'+all.length+'</span></button>'+
   [...groups].map(([key,rows])=>'<button data-calendar-day="'+escape(key)+'" class="'+(day===key?'active':'')+'" aria-pressed="'+(day===key)+'">'+escape(key===today?'Today':headingFormat.format(new Date(rows[0].start)))+' <span>'+rows.length+'</span></button>').join('')+'</div>';
  let count=0;
  const agenda=[...groups].filter(([key])=>!day||key===day).map(([key,rows])=>{
   count+=rows.length;
   return '<section class="calendar-day" aria-label="'+escape(headingFormat.format(new Date(rows[0].start)))+'"><h2>'+
    escape((key===today?'Today · ':'')+headingFormat.format(new Date(rows[0].start)))+'<span>'+rows.length+' '+(rows.length===1?'game':'games')+'</span></h2><div class="calendar-games">'+rows.map(f=>{
     const minutes=Math.max(1,Math.ceil((Date.parse(f.start)-now)/60000));
     const until=minutes<60?'In '+minutes+' min':'In '+Math.floor(minutes/60)+'h'+(minutes%60?' '+minutes%60+'m':'');
     return '<button class="calendar-game" data-calendar-fixture="'+escape(f.id)+'" aria-label="'+escape('View odds for '+f.name_a+' v '+f.name_b)+'">'+
      '<span class="calendar-time"><time datetime="'+escape(f.start)+'">'+escape(timeFormat.format(new Date(f.start)))+'</time><small>'+until+'</small></span>'+
      '<span class="calendar-match"><strong>'+escape(f.name_a)+' <span class="muted">v</span> '+escape(f.name_b)+'</strong><span class="league">'+escape(f.sport.toUpperCase())+'</span></span>'+
      '<span class="calendar-open">View odds →</span></button>';
    }).join('')+'</div></section>';
  }).join('');
  return {count,html:'<div class="calendar-toolbar"><strong>Upcoming games</strong><span>Next 24 hours · Sydney time</span></div>'+tabs+
   '<div class="calendar-agenda">'+(agenda||'<p class="empty">No upcoming games'+(day?' on this date':'')+' match your filters. Games appear here as their markets are loaded.</p>')+'</div>'};
 }
 return {dayKey,upcoming,render};
})();
if(typeof module!=='undefined')module.exports=CalendarView;
