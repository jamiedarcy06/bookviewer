const {test}=require('node:test');
const assert=require('node:assert/strict');
const model=require('../internal/httpapi/ui/odds-model.js');
test('NBA quarter lines, totals and races appear before every player',()=>{
 const fixture={id:'nba',sport:'nba',start:'2026-11-24T00:10:00Z'};
 const keys=['nba_player_threes','nba_q4_total_points','nba_race_to_points','nba_q1_line','match_winner'];
 const ms=keys.map((key,i)=>({id:String(i),key,line:i+.5,subject:key.includes('_player_')?'brandon miller':'',fixture,quotes:{kalshi:{legs:[{odds:2,label:'A'},{odds:2,label:'B'}]}}}));
 const sections=model.group(ms)[0].sections;
 assert.deepEqual(sections.map(s=>s.label),['Main lines','Game markets','Player · brandon miller']);
 assert.deepEqual(new Set(sections[1].families.map(f=>f.label)),new Set(keys.slice(1,4)));
});
