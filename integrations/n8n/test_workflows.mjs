import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import {fileURLToPath} from 'node:url';
const base=path.dirname(fileURLToPath(import.meta.url));
const read=name=>JSON.parse(fs.readFileSync(path.join(base,name),'utf8'));
const d=read('revora-avenqeo-n8n-direct.json'), t=read('revora-avenqeo-n8n-temporal.json');
const node=(w,n)=>w.nodes.find(x=>x.name===n);
function run(w,name,input={},index=0,replacements=[]){
 let code=node(w,name).parameters.jsCode;
 for(const [a,b] of replacements) code=code.replace(a,b);
 return vm.runInNewContext('(function(){'+code+'})()',{$input:{first:()=>({json:input})},$runIndex:index,Intl,Date});
}
for(const wf of [d,t]){
 assert.equal(wf.active,false);assert.equal(wf.settings.timezone,'Asia/Kolkata');
 assert.equal(wf.nodes.filter(n=>n.type==='n8n-nodes-base.scheduleTrigger').length,1);
 assert.equal(wf.nodes.filter(n=>/gmail|smtp|sendmail/i.test(n.type)).length,0);
 const names=new Set(wf.nodes.map(n=>n.name));assert.equal(names.size,wf.nodes.length);
 for(const [src,v] of Object.entries(wf.connections)){assert(names.has(src));for(const line of v.main){for(const edge of line){assert(names.has(edge.node));}}}
 for(const http of wf.nodes.filter(n=>n.type==='n8n-nodes-base.httpRequest')){assert.equal(http.parameters.genericAuthType,'httpHeaderAuth');assert.equal(http.parameters.authentication,'genericCredentialType');assert(!JSON.stringify(http).includes('Bearer '));}
}
assert.throws(()=>run(d,'Prepare bounded prospecting event'),/Configure/);
const c=run(d,'Prepare bounded prospecting event',{},0,[['REPLACE_WITH_REVORA_CAMPAIGN_ID','campaign-test']])[0].json;
assert.equal(c.limit,5); assert.match(c.idempotency_key,/^avenqeo-salon-v1-\d{8}$/);
assert.throws(()=>run(d,'Validate event and send safety',{event_id:'x',status:'queued',sending_enabled:true}),/safety/);
assert.throws(()=>run(d,'Validate event and send safety',{event_id:'../x',status:'queued',sending_enabled:false}),/Invalid event/);
const e=run(d,'Validate event and send safety',{event_id:'event_123',status:'queued',sending_enabled:false})[0].json;
assert.equal(e.status,'queued');
for(let step=0;step<6;step++){
 const r=run(d,'Inspect checkpoint and enforce budget',{event_id:'event_123',status:step===5?'succeeded':'queued',remaining:5-step,counts:{created:step,private_text:'discarded'},sending_enabled:false},step)[0].json;
 assert.equal(r.more,step!==5); assert(!('private_text' in r.counts));
}
assert.throws(()=>run(d,'Inspect checkpoint and enforce budget',{event_id:'event_123',status:'retryable',sending_enabled:false},14),/Step budget/);
assert.throws(()=>run(d,'Inspect checkpoint and enforce budget',{event_id:'event_123',status:'failed',sending_enabled:false},0),/failed/);
assert.throws(()=>run(d,'Inspect checkpoint and enforce budget',{event_id:'event_123',status:'queued'},0),/safety/);
assert.equal(run(d,'Completed — review drafts in Revora',{status:'succeeded',sending_enabled:false})[0].json.approval_required,true);
assert.equal(run(t,'Verify durable workflow accepted',{status:'started',workflow_id:'wf-test',sending_enabled:false})[0].json.approval_required,true);
assert.throws(()=>run(t,'Verify durable workflow accepted',{status:'started',workflow_id:'wf-test',sending_enabled:true}),/safe execution/);
console.log('PASS: two n8n exports structurally valid, credential placeholders, draft-only and safety gating, bounded retry loop, stable date key, Temporal acceptance and no sending nodes.');
