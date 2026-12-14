const {test}=require('node:test');
const assert=require('node:assert/strict');
const calendar=require('../internal/httpapi/ui/calendar.js');
const now=Date.parse('2026-11-24T12:00:00Z'); // 23:00 Sydney: dates must split at local midnight.
const fixture=(id,start,extra={})=>({id,start,sport:'nba',name_a:'Boston Celtics',name_b:'New York Knicks',...extra});

test('calendar sorts and deduplicates upcoming fixtures within the board horizon',()=>{
 const rows=[fixture('later','2026-11-25T03:00:00Z'),fixture('earlier','2026-11-24T12:30:00Z'),
  fixture('earlier','2026-11-24T12:30:00Z'),fixture('past','2026-11-24T11:59:00Z'),
  fixture('future','2026-11-25T12:00:01Z'),fixture('live','2026-11-24T12:40:00Z',{live:true}),fixture('invalid','invalid')];
 assert.deepEqual(calendar.upcoming(rows,{now}).map(f=>f.id),['earlier','later']);
 assert.equal(calendar.upcoming([fixture('boundary','2026-11-25T12:00:00Z')],{now}).length,1);
});

test('calendar groups by Sydney date and date filters do not mix UTC days',()=>{
 const rows=[fixture('today','2026-11-24T12:30:00Z'),fixture('tomorrow','2026-11-24T13:30:00Z')];
 assert.notEqual(calendar.dayKey(rows[0].start),calendar.dayKey(rows[1].start));
 const result=calendar.render(rows,{now,day:calendar.dayKey(rows[1].start)});
 assert.equal(result.count,1);
 assert.ok(result.html.includes('data-calendar-fixture="tomorrow"'));
 assert.ok(!result.html.includes('data-calendar-fixture="today"'));
 assert.ok(result.html.includes('00:30'));
});

test('league and team filters apply to fixtures without requiring a positive EV row',()=>{
 const rows=[fixture('nba','2026-11-24T12:30:00Z'),fixture('nfl','2026-11-24T13:30:00Z',{sport:'nfl',name_a:'Seattle Seahawks'})];
 assert.deepEqual(calendar.upcoming(rows,{now,sport:'nfl',term:' SEATTLE '}).map(f=>f.id),['nfl']);
 assert.equal(calendar.render(rows,{now,term:'missing'}).count,0);
 assert.ok(calendar.render(rows,{now,sport:'epl'}).html.includes('No upcoming games'));
});

test('fixture text and identifiers are escaped in calendar buttons',()=>{
 const result=calendar.render([fixture('"<id>','2026-11-24T12:30:00Z',{name_a:'<script> & "Team"'})],{now});
 assert.ok(!result.html.includes('<script>'));
 assert.ok(result.html.includes('&lt;script&gt; &amp; &quot;Team&quot;'));
 assert.ok(result.html.includes('data-calendar-fixture="&quot;&lt;id&gt;"'));
});
