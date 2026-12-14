'use strict';
// Bounded snapshots and two speculative entry rebuilds at a time. A foreground
// request joins its preload instead of starting over.
(function(root){
 class ManualMarketCache {
  constructor(fetcher,limit=8,prefetch=2){this.fetcher=fetcher;this.limit=limit;this.prefetch=Math.max(1,prefetch);this.items=new Map();this.queue=[];this.generation=0;this.pumping=null}
  get(key){
   let item=this.items.get(key);
   if(item){this.items.delete(key);this.items.set(key,item);return item.promise}
   item={controller:new AbortController(),done:false};
   this.items.set(key,item);
   item.promise=Promise.resolve().then(()=>this.fetcher(key,item.controller.signal)).then(data=>{item.done=true;item.data=data;this.trim();return data},error=>{if(this.items.get(key)===item)this.items.delete(key);throw error});
   this.trim();return item.promise;
  }
  peek(key){return this.items.get(key)?.data||null}
  prime(key,data){const prior=this.items.get(key);prior?.controller.abort();this.items.delete(key);this.items.set(key,{controller:new AbortController(),done:true,data,promise:Promise.resolve(data)});this.trim()}
  trim(){for(const [key,item]of this.items){if(this.items.size<=this.limit)break;if(item.done)this.items.delete(key)}}
  warm(keys){this.queue=[...new Set(keys)];if(this.pumping?.generation===this.generation)return;const generation=this.generation;const run={generation};this.pumping=run;
   const worker=async()=>{while(generation===this.generation&&this.queue.length){const key=this.queue.shift();try{await this.get(key)}catch{}}};
   run.promise=Promise.all(Array.from({length:this.prefetch},worker)).finally(()=>{if(this.pumping===run)this.pumping=null});
  }
  clear(){this.generation++;this.queue=[];for(const item of this.items.values())item.controller.abort();this.items.clear();this.pumping=null}
 }
 if(typeof module!=='undefined'&&module.exports)module.exports=ManualMarketCache;else root.ManualMarketCache=ManualMarketCache;
})(typeof window!=='undefined'?window:globalThis);
