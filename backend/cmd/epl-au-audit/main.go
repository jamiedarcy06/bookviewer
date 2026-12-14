// Read-only EPL discovery through the production scheduler and venue transports.
package main

import (
 "bookviewer/internal/feeds"
 "bookviewer/internal/transport"
 "context"
 "encoding/json"
 "fmt"
 "net/http"
 "net/url"
 "os"
 "path/filepath"
 "strings"
 "time"
)

var out string
func get(ctx context.Context,s *transport.Scheduler,h map[string]string,name,path string) any {
 var raw []byte; var at time.Time; var err error
 for i:=0;i<3;i++ {
  c,cancel:=context.WithTimeout(ctx,25*time.Second)
  req,_:=http.NewRequestWithContext(c,"GET",path,nil)
  req.Header.Set("User-Agent","Bookviewer/2 (read-only market data)")
  for k,v:=range h {req.Header.Set(k,v)}
  raw,at,err=s.Do(c,req,"board",0);cancel()
  if err==nil || !strings.Contains(err.Error(),"HTTP 403:") || !strings.HasPrefix(name,"tab_"){break}
 }
 meta:=map[string]any{"name":name,"url":path,"at":at,"bytes":len(raw),"transport":"production transport.Scheduler"}
 if err!=nil {meta["error"]=err.Error()}; b,_:=json.Marshal(meta);fmt.Println(string(b));os.WriteFile(filepath.Join(out,name+"_meta.json"),b,0644)
 if err!=nil{return nil};os.WriteFile(filepath.Join(out,name+"_go.json"),raw,0644)
 var v any;json.Unmarshal(raw,&v);return v
}
func dict(v any)map[string]any{m,_:=v.(map[string]any);return m}
func array(v any)[]any{a,_:=v.([]any);return a}
func str(v any)string{s,_:=v.(string);return s}
func walk(v any,f func(map[string]any)) {switch z:=v.(type){case map[string]any:f(z);for _,x:=range z{walk(x,f)};case []any:for _,x:=range z{walk(x,f)}}}
func main(){out=os.Args[1];ctx,cancel:=context.WithTimeout(context.Background(),4*time.Minute);defer cancel()
 venue:=os.Args[2];s:=transport.New(ctx,time.Second,nil);h:=map[string]string{}
 if venue=="pointsbet"{if err:=s.UseBrowserTLS();err!=nil{panic(err)}};if venue=="tab"{sess:=&feeds.TABSession{};if err:=sess.Configure(s);err!=nil{panic(err)};if err:=sess.Ensure(ctx);err!=nil{panic(err)}}
 switch venue {
 case "pointsbet":
 h=map[string]string{"Accept":"application/json, text/plain, */*","Accept-Language":"en-US,en;q=0.9","Origin":"https://pointsbet.com.au","Referer":"https://pointsbet.com.au/"}
 d:=get(ctx,s,h,"pointsbet_catalog","https://api.au.pointsbet.com/api/v2/sports/soccer/competitions")
 seen:=map[string]bool{};walk(d,func(m map[string]any){if str(m["name"])=="English Premier League" && !seen[str(m["key"])] {seen[str(m["key"])]=true;get(ctx,s,h,"pointsbet_epl","https://api.au.pointsbet.com/api/mes/v3/events/featured/competition/"+url.PathEscape(str(m["key"]))+"?page=1")}})
 case "tab":
 h=feeds.TABHeaders();root:="https://api.beta.tab.com.au/v1/tab-info-service/sports/Soccer"
 d:=get(ctx,s,h,"tab_catalog",root+"?jurisdiction=NSW")
 walk(d,func(m map[string]any){if str(m["name"])=="English Premier League" {link:=str(dict(m["_links"])["matches"]);if link!="" {matches:=get(ctx,s,h,"tab_epl",link);a:=array(dict(matches)["matches"]);if len(a)>0 {detail:=str(dict(dict(a[0])["_links"])["self"]);if detail!=""{get(ctx,s,h,"tab_epl_detail",detail)}}}}})
 case "ladbrokes":
 // Use the actual web-app operation manifest, as production Ladbrokes.refresh does.
 req,_:=http.NewRequestWithContext(ctx,"GET","https://www.ladbrokes.com.au/sports/tennis",nil);raw,_,err:=s.Do(ctx,req,"board",0);if err!=nil{panic(err)};os.WriteFile(filepath.Join(out,"ladbrokes_manifest_page.html"),raw,0644)
 page:=string(raw);start:=strings.Index(page,"/assets/vendor-graphql-ops-web-");if start<0{panic("manifest missing")};path:=strings.Split(page[start:],`"`)[0];req,_=http.NewRequestWithContext(ctx,"GET","https://www.ladbrokes.com.au"+path,nil);raw,_,err=s.Do(ctx,req,"board",0);if err!=nil{panic(err)};os.WriteFile(filepath.Join(out,"ladbrokes_manifest.js"),raw,0644)
 fmt.Println("MANIFEST",len(raw))
 q:=func(name,operation,hash string,vars map[string]any)any {v,_:=json.Marshal(vars);e,_:=json.Marshal(map[string]any{"persistedQuery":map[string]any{"version":1,"sha256Hash":hash}});p:=url.Values{"operationName":{operation},"variables":{string(v)},"extensions":{string(e)}};return get(ctx,s,h,name,"https://api.ladbrokes.com.au/gql/router?"+p.Encode())}
 region:=q("ladbrokes_region","SportingRegionScreen","53bdcc049ee7e6bbfc3b172194bac45e72207acd33397e6eee6a5ba266c1cb78",map[string]any{"category":"SOCCER","regionSlug":"uk-ireland","statuses":[]string{"OPEN"},"includeLeagues":true,"includeUpcomingEvents":true,"upcomingEventsCount":1000,"upcomingEventsGroupBy":"LEAGUE","includeRegions":false})
 seen:=map[string]bool{};walk(region,func(m map[string]any){n:=strings.ToLower(str(m["name"]));if (n=="english premier league"||n=="premier league")&&!seen[str(m["id"])] {seen[str(m["id"])]=true;u:=strings.Split(str(m["url"]),"/");if len(u)>0{q("ladbrokes_epl","SportingCompetitionScreen","2fd0c21755f04cc22957f8549a2906a06d972d708107be7392e715257f8090e2",map[string]any{"category":"SOCCER","regionSlug":"uk-ireland","competitionSlug":u[len(u)-1],"statuses":[]string{"OPEN","LIVE"},"excludeCategoryIds":[]string{},"includeLeagues":false,"includeFutures":false,"futuresCountOnly":false,"futuresGroupBy":"LEAGUE","includeUpcomingEvents":true,"upcomingEventsCount":20,"upcomingEventsGroupBy":"UNSPECIFIED"})}}})
 case "url":
 if len(os.Args)>4 {get(ctx,s,h,os.Args[3],os.Args[4])}
 case "verify":
  // Recheck previously discovered source routes with the acquisition setup in main.go.
  raw,_:=os.ReadFile(filepath.Join(out,"au_details.json"));var jobs []map[string]any;json.Unmarshal(raw,&jobs)
  for _,j:=range jobs {n:=str(j["name"]);switch n {
   case "unibet_detail","tabtouch_detail":h=map[string]string{"Accept":"application/json, text/plain, */*","Origin":"https://www.unibet.com.au","Referer":"https://www.unibet.com.au/"}
   case "betr_json":s.UseHTTP1();h=map[string]string{"Accept":"application/json","Content-Type":"application/json","Origin":"https://www.betr.com.au","Referer":"https://www.betr.com.au/"}
   case "sportsbet_soccer":h=map[string]string{"Accept":"application/json","apptoken":"cxp-desktop-web","channel":"cxp","Referer":"https://www.sportsbet.com.au/"}
   default:continue
   };get(ctx,s,h,n+"_established",str(j["url"]))
  }
 }
}
