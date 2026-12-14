const {test}=require('node:test');
const assert=require('node:assert/strict');
const model=require('../internal/httpapi/ui/odds-model.js');
const quote=(a,b,extra={})=>({observed:'2026-11-08T00:00:00Z',legs:[{label:'A',odds:a},{label:'B',odds:b}],...extra});
const market=(id,line,quotes,extra={})=>({id,key:'nfl_line',line,fixture:{id:'f',sport:'nfl',start:'2026-11-09T00:00:00Z'},quotes,...extra});

test('negative hold at reference books does not create an executable EV highlight',()=>{
 const m=model.expand(market('m',-3.5,{fanduel:quote(2.2,1.8),draftkings:quote(1.8,2.2),sportsbet:quote(1.9,1.9)}));
 assert.ok(model.stats(m).hold<0);
 assert.equal(model.evIndex([m],[]).size,0);
 const rows=[{market_id:'m',side:0,venue:'sportsbet',odds:1.9,ev:.02}];
 assert.deepEqual([...model.evIndex([m],rows)],[['m:0:sportsbet',.02]]);
});

test('EV badges require the exact direct quote, not screen, stale or changed prices',()=>{
 const screen=quote(2.2,1.8);screen.legs.forEach(l=>l.via='Sportsbet');
 const row={market_id:'m',side:0,venue:'sportsbet',odds:2.2,ev:.04};
 for(const quotes of [{bestbook:screen},{sportsbet:quote(2.1,1.8)},{sportsbet:quote(2.2,1.8,{stale:true})}]){
  assert.equal(model.evIndex([model.expand(market('m',-3.5,quotes))],[row]).size,0);
 }
 assert.equal(model.evIndex([model.expand(market('m',-3.5,{sportsbet:quote(2.2,1.8)}))],[row]).size,1);
});

test('Main lines badge does not inherit +EV from hidden alternate rungs',()=>{
 const main=model.expand(market('main',-3.5,{fanduel:quote(2.2,1.8),draftkings:quote(1.8,2.2),sportsbet:quote(1.9,1.9)}));
 const alt=model.expand(market('alt',-4.5,{sportsbet:quote(2.2,1.8)}));
 const section={families:[{main,alternates:[alt]}]};
 const altEV={market_id:'alt',side:0,venue:'sportsbet',odds:2.2,ev:.04};
 const index=model.evIndex([main,alt],[altEV]);
 assert.ok(model.stats(main).hold<0);
 assert.equal(index.has('alt:0:sportsbet'),true);
 assert.equal(model.sectionHasEV(section,index),false);
 index.set('main:0:sportsbet',.01);
 assert.equal(model.sectionHasEV(section,index),true);
});

test('every screen book is expanded by side, direct prices win, sources are not counted twice',()=>{
 const screen=quote(2.3,2.4);
 screen.legs[0].via_books=[{book:'FanDuel',odds:2.1},{book:'DraftKings',odds:2.3},{book:'Pinnacle',odds:2.2}];
 screen.legs[1].via_books=[{book:'FanDuel',odds:1.8},{book:'DraftKings',odds:1.9}];
 const m=model.expand(market('a',-3.5,{bestbook:screen,pinnacle:quote(1.9,1.95),fourcodds:quote(2,2,{legs:[{label:'A',odds:2,via:'FD'},{label:'B',odds:2,via:'Bovada'}]})}));
 assert.deepEqual(Object.keys(m.displayQuotes).sort(),['bovada','draftkings','fanduel','pinnacle']);
 assert.equal(m.displayQuotes.pinnacle.legs[0].odds,1.9);
 assert.equal(m.displayQuotes.fanduel.legs[0].odds,2.1);
 assert.equal(m.displayQuotes.fanduel.legs[1].odds,1.8);
 assert.equal(m.displayQuotes.bovada.legs[0],null);
});

test('average uses probability, excludes wide exchanges and hold uses the same paired rung',()=>{
 const m=model.expand(market('a',-3.5,{sportsbet:quote(2,2.2),pinnacle:quote(4,1.4),kalshi:quote(10,10,{legs:[{odds:10,bid:.1,ask:.2},{odds:10,bid:.1,ask:.2}]})}));
 const s=model.stats(m);
 assert.ok(Math.abs(s.average[0]-1/.375)<1e-9);
 assert.deepEqual(s.best,[10,10]);
 assert.equal(s.hold,-.8);
 const single=model.stats(model.expand(market('b',-4.5,{sportsbet:quote(2,0)})));
 assert.equal(single.hold,null);
});

test('matches sort soonest first, main markets lead and player props group alphabetically',()=>{
 const ms=[market('alt',-7.5,{pinnacle:quote(3,1.4)}),market('main',-3.5,{pinnacle:quote(1.9,1.9),sportsbet:quote(1.9,1.9)}),market('ml',null,{pinnacle:quote(2,2)},{key:'match_winner'}),market('total',45.5,{pinnacle:quote(2,2)},{key:'nfl_total_points'}),market('z',50.5,{pinnacle:quote(2,2)},{key:'nfl_player_rec_yards',subject:'Z Player'}),market('a',20.5,{pinnacle:quote(2,2)},{key:'nfl_player_rush_yards',subject:'A Player'}),market('earlier',null,{pinnacle:quote(2,2)},{key:'match_winner',fixture:{id:'early',sport:'nfl',start:'2026-11-08T01:00:00Z'}})];
 const grouped=model.group(ms);
 assert.equal(grouped[0].fixture.id,'early');
 assert.deepEqual(grouped[1].sections.map(s=>s.label),['Main lines','Player · A Player','Player · Z Player']);
 const families=grouped[1].sections[0].families;
 assert.deepEqual(families.map(f=>f.main.id),['ml','main','total']);
 assert.equal(families[1].alternates[0].id,'alt');
 assert.equal(families[1].main.line,-3.5);
});

test('book columns follow requested order before Australian and remaining books',()=>{
 assert.deepEqual(['bovada','sportsbet','draftkings','pinnacle','fourcasters','fanduel','polymarket_us','polymarket','novig','kalshi','prophetx'].sort(model.bookOrder),['kalshi','novig','polymarket','polymarket_us','fourcasters','prophetx','pinnacle','fanduel','draftkings','sportsbet','bovada']);
});

test('football props put full-game staples before supplementary stats and periods',()=>{
 const keys=['h1_pass_yards','longest_pass','receptions','pass_attempts','touchdowns','rec_yards','rush_yards','pass_tds','pass_yards'];
 const ms=keys.map((key,i)=>market('p'+i,10.5,{pinnacle:quote(2,2)},{key:'nfl_player_'+key,subject:'Quarterback'}));
 assert.deepEqual(model.group(ms)[0].sections[0].families.map(f=>f.label),['pass_yards','pass_tds','rush_yards','touchdowns','rec_yards','receptions','pass_attempts','longest_pass','h1_pass_yards'].map(k=>'nfl_player_'+k));
 assert.equal(model.propName('nfl_player_pass_tds'),'Touchdown passes');
 assert.equal(model.propName('nfl_player_h1_pass_yards'),'1H · Passing yards');
});

test('basketball props follow points, rebounds, assists, threes, combinations and defense',()=>{
 const keys=['blocks','pra','threes','assists','rebounds','points','steals'];
 const sorted=keys.map(k=>({label:'nba_player_'+k})).sort(model.familyOrder);
 assert.deepEqual(sorted.map(f=>f.label),['points','rebounds','assists','threes','pra','steals','blocks'].map(k=>'nba_player_'+k));
});

test('a missing screen price retains the opposite selection label at the same rung',()=>{
 const q=quote(2.2,0);q.legs[0].via='FanDuel';
 q.legs[0].label='Atlanta +3.5';q.legs[1].label='Cincinnati -3.5';
 const m=model.expand(market('a',3.5,{bestbook:q}));
 assert.equal(model.selection(m,1),'Cincinnati -3.5');
 assert.equal(model.stats(m).hold,null);
});


test('Unabated expands source books without replacing direct or existing screen pairs',()=>{
 const u=quote(2.3,2.4);u.legs[0].via_books=[{book:'FanDuel',odds:2.3},{book:'Caesars',odds:2.1}];u.legs[1].via_books=[{book:'FanDuel',odds:2.4},{book:'Caesars',odds:1.9}];
 const b=quote(2,2);b.legs[0].via='FanDuel';b.legs[1].via='FanDuel';
 const m=model.expand(market('u',2.5,{unabated:u,bestbook:b,polymarket_us:quote(1.8,2.1)}));
 assert.equal(m.displayQuotes.caesars.source,'unabated');
 assert.equal(m.displayQuotes.caesars.legs[0].odds,2.1);
 assert.equal(m.displayQuotes.fanduel.source,'bestbook');
 assert.equal(m.displayQuotes.polymarket_us.source,'polymarket_us');
 assert.equal(m.displayQuotes.unabated,undefined);
});


test('stale snapshots show prices but cannot set best, average or hold',()=>{
 const stale=quote(50,50,{stale:true});stale.legs.forEach(l=>l.via='Unabated');
 const m=model.expand(market('stale',2.5,{polymarket_us:stale,sportsbet:quote(2,1.9)}));
 assert.equal(m.displayQuotes.polymarket_us.legs[0].odds,50);
 assert.deepEqual(model.stats(m).best,[2,1.9]);
 assert.ok(Math.abs(model.stats(m).average[1]-1.9)<1e-12);
 assert.equal(model.snapshotAge('2026-11-08T01:00:00Z',Date.parse('2026-11-08T01:17:00Z')),'17m');
 assert.equal(model.snapshotAge('2026-11-08T01:17:00Z',Date.parse('2026-11-08T01:17:12Z')),'12s');
});


test('SharpBook variants are excluded and 4CX uses the direct 4casters quote',()=>{
 const screen=quote(3,3);screen.legs.forEach(l=>l.via_books=[{book:'SHARPBOOKC',odds:10},{book:'SharpBook A',odds:8},{book:'4CX',odds:3}]);
 const m=model.expand(market('aliases',1.5,{fourcasters:quote(2,2),sharpbook:quote(20,20),fourcodds:screen}));
 assert.deepEqual(Object.keys(m.displayQuotes),['fourcasters']);
 assert.equal(m.displayQuotes.fourcasters.legs[0].odds,2);
 assert.deepEqual(model.stats(m).best,[2,2]);
 const fallback=model.expand(market('fallback',1.5,{fourcodds:screen}));
 assert.deepEqual(Object.keys(fallback.displayQuotes),['fourcasters']);
 assert.equal(fallback.displayQuotes.fourcasters.legs[0].odds,3);
});

test('category coverage includes collapsed alternates and keeps unlisted sides separate',()=>{
 const main=model.expand(market('main',3.5,{sportsbet:quote(0,1.9),pinnacle:quote(1.9,1.9)}));
 const alt=model.expand(market('alt',4.5,{sportsbet:quote(0,2.1),fanduel:quote(2.2,0)}));
 const coverage=model.coverage({main,alternates:[alt]});
 assert.deepEqual(coverage.sportsbet,[false,true]);
 assert.deepEqual(coverage.fanduel,[true,false]);
 assert.deepEqual(coverage.pinnacle,[true,true]);
 assert.equal(coverage.tab,undefined);
});

test('match coverage counts a single price anywhere, including collapsed props, but not empty quotes',()=>{
 const ms=[market('main',3.5,{sportsbet:quote(0,0),pinnacle:quote(1.9,1.9)}),market('prop',10.5,{fanduel:quote(0,2.1)},{key:'nfl_player_rec_yards',subject:'Player'}),market('alt',20.5,{tab:quote(2.5,0)},{key:'nfl_player_rec_yards',subject:'Player'})];
 const f=model.group(ms)[0];
 assert.deepEqual([...model.fixtureBooks(f)].sort(),['fanduel','pinnacle','tab']);
});
