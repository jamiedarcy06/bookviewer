 'use strict';
// Persist complete fair edits in order, even when a second edit arrives mid-save.
(function(root){
 class FairEdits {
  constructor(initial,persist,notify=()=>{}){
   this.values={fair:initial.fair||'',close_fair:initial.close_fair||''};
   this.persist=persist;this.notify=notify;this.queue=Promise.resolve();this.last=JSON.stringify(this.values);
  }
  edit(key,percent){this.values[key]=percent===''?'':String(Number(percent)/100)}
  reset(key){this.values[key]=''}
  save(){
   const body={...this.values},token=JSON.stringify(body);
   if(token===this.last)return this.queue.then(()=>{if(token===this.last)this.notify('saved')});
   this.last=token;this.notify('saving');
   this.queue=this.queue.then(async()=>{
    try{await this.persist(body);if(token===this.last)this.notify('saved')}
    catch(error){if(token===this.last){this.last=null;this.notify('error',error)}throw error}
   },()=>{});
   // A failed request must not swallow the next queued edit.
   const task=this.queue;this.queue=task.catch(()=>{});return task;
  }
 }
 if(typeof module!=='undefined'&&module.exports)module.exports=FairEdits;else root.BetLogFairEdits=FairEdits;
})(globalThis);
