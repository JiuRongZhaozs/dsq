import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';

class DOMException extends Error{constructor(msg,name){super(msg);this.name=name||'Error';}}
class FakeSignal{
  constructor(){this.aborted=false;this.reason=undefined;this._ls=[];}
  addEventListener(t,fn,o){if(t==='abort')this._ls.push({fn,once:!!(o&&o.once)});}
  removeEventListener(t,fn){if(t==='abort')this._ls=this._ls.filter(x=>x.fn!==fn);}
  _fire(){for(const l of this._ls.slice()){try{l.fn.call(this,{target:this,type:'abort'})}catch(e){}if(l.once)this.removeEventListener('abort',l.fn);}}
  throwIfAborted(){if(this.aborted)throw this.reason;}
}
class FakeController{
  constructor(){this.signal=new FakeSignal();}
  abort(reason){if(this.signal.aborted)return;this.signal.aborted=true;if(arguments.length===0)reason=new DOMException('The operation was aborted.','AbortError');this.signal.reason=reason;this.signal._fire();}
}
class FakeMutationObserver{constructor(cb){this.cb=cb;}observe(){}disconnect(){}takeRecords(){return[];}}

function makeNode(tagName){
  const attrs={};
  const el={
    nodeType:1, tagName:String(tagName||'DIV').toUpperCase(), style:{}, children:[],
    parentNode:null,
    hasAttribute(k){return Object.prototype.hasOwnProperty.call(attrs,k);},
    getAttribute(k){return Object.prototype.hasOwnProperty.call(attrs,k)?attrs[k]:null;},
    setAttribute(k,v){attrs[k]=String(v);},
    removeAttribute(k){delete attrs[k];},
    appendChild(c){this.children.push(c);if(c) c.parentNode=this;return c;},
    insertBefore(c){return this.appendChild(c);},
    removeChild(c){const i=this.children.indexOf(c);if(i>=0)this.children.splice(i,1);if(c)c.parentNode=null;return c;},
    querySelector(){return null;},
    querySelectorAll(){return [];},
    addEventListener(){},
    getBoundingClientRect(){return {width:0,height:0,left:0,top:0,right:0,bottom:0};},
    select(){},
    setSelectionRange(){},
  };
  return el;
}

const html=makeNode('HTML');
const body=makeNode('BODY');
html.nodeType=1; html.tagName='HTML'; body.nodeType=1; body.tagName='BODY';
html.appendChild(body);
const document={
  readyState:'complete',
  hidden:false,
  documentElement:html,
  body,
  createElement(tag){return makeNode(tag);},
  getElementById(){return null;},
  querySelector(){return null;},
  querySelectorAll(){return [];},
  addEventListener(){},
  execCommand(){return false;},
};
const sandbox={
  console:{log(){},warn(){},error(){}},
  document,
  AbortController:FakeController,
  AbortSignal:FakeSignal,
  DOMException,
  MutationObserver:FakeMutationObserver,
  CSS:{supports(){return true;}},
  navigator:{clipboard:{writeText(){return Promise.reject(new Error('native clipboard denied'));}}},
  androidBridge:{copied:null,copyText(text){this.copied=text;return true;}},
  setInterval(){return 0;},
  setTimeout(){return 0;},
  clearInterval(){},
  clearTimeout(){},
  innerWidth:390,
  innerHeight:844,
  addEventListener(){},
  matchMedia(){return {matches:true,addEventListener(){},removeEventListener(){},addListener(){},removeListener(){}};},
  getComputedStyle(){return {backgroundColor:'rgb(255, 255, 255)',colorScheme:'light'};},
};
sandbox.window=sandbox;
const ctx=vm.createContext(sandbox);
vm.runInContext(`
  delete globalThis.structuredClone;
  try { delete Promise.any; } catch(e) {}
  if (Promise.any) Promise.any = undefined;
  delete String.prototype.replaceAll;
  if (String.prototype.replaceAll) String.prototype.replaceAll = undefined;
  delete Array.prototype.at;
  if (Array.prototype.at) Array.prototype.at = undefined;
  delete String.prototype.at;
  if (String.prototype.at) String.prototype.at = undefined;
  delete Array.prototype.with;
  if (Array.prototype.with) Array.prototype.with = undefined;
  try { delete globalThis.Iterator; } catch(e) {}
  if (globalThis.Iterator) globalThis.Iterator = undefined;
`, ctx);
const code=fs.readFileSync(new URL('../app/src/main/assets/dsh_compat.js', import.meta.url),'utf8');
vm.runInContext(code, ctx, {filename:'dsh_compat.js'});

const results=[];
async function test(name, fn){try{await fn();results.push(['PASS',name]);}catch(e){results.push(['FAIL',name,String(e&&e.stack||e)]);}}

await test('structuredClone Map', ()=>{
  const v=vm.runInContext("var __m=new Map([['a',1]]);var __c=structuredClone(__m);[__c instanceof Map,__c!==__m,__c.get('a')].join('|')", ctx);
  assert.equal(v,'true|true|1');
});
await test('structuredClone Date/Set/typed array', ()=>{
  const v=vm.runInContext("var __d=structuredClone(new Date(1234));var __s=structuredClone(new Set([1,2]));var __u=new Uint8Array([1,2,3]);var __uc=structuredClone(__u);[__d instanceof Date,__d.getTime(),__s instanceof Set,__s.has(2),__uc instanceof Uint8Array,__uc[1],__uc!==__u].join('|')", ctx);
  assert.equal(v,'true|1234|true|true|true|2|true');
});
await test('structuredClone cycle + uncloneable', ()=>{
  const v=vm.runInContext("var __o={};__o.self=__o;var __oc=structuredClone(__o);[__oc!==__o,__oc.self===__oc].join('|')", ctx);
  assert.equal(v,'true|true');
  assert.throws(()=>vm.runInContext("structuredClone(function(){})",ctx), /not cloneable|cannot clone/);
});
await test('AbortSignal.any preserves reason and accepts Set', ()=>{
  const v=vm.runInContext("var __reason=new Error('custom');var __a=new AbortController();__a.abort(__reason);var __s=AbortSignal.any(new Set([new AbortController().signal,__a.signal]));[__s.aborted,__s.reason===__reason].join('|')", ctx);
  assert.equal(v,'true|true');
});
await test('Promise.any returns AggregateError with per-index errors', async ()=>{
  const v=await vm.runInContext("Promise.any([Promise.reject(new Error('x')),Promise.reject(new Error('y'))]).catch(function(e){return [e.name,Array.isArray(e.errors),e.errors.length].join('|')})", ctx);
  assert.equal(v,'AggregateError|true|2');
});
await test('Promise.any resolves first fulfillment', async ()=>{
  const v=await vm.runInContext("Promise.any([Promise.reject(new Error('x')),Promise.resolve(42)]).then(function(v){return v})", ctx);
  assert.equal(v,42);
});
await test('replaceAll string, regex, function, non-global', ()=>{
  const v=vm.runInContext("['abc'.replaceAll('b','X'),'abc'.replaceAll('b','$&$&'),'abc'.replaceAll(/b/g,'X'),'abc'.replaceAll('b',function(m){return '['+m+']'})].join('|')", ctx);
  assert.equal(v,'aXc|abbc|aXc|a[b]c');
  assert.throws(()=>vm.runInContext("'abc'.replaceAll(/b/,'X')",ctx), /non-global RegExp/);
});
await test('at and with truncate fractional indexes', ()=>{
  const v=vm.runInContext("[ [10,20,30].at(1.9), [10,20,30].at(-1.9), 'abc'.at(1.9), [10,20,30].with(1.9,99)[1] ].join('|')", ctx);
  assert.equal(v,'20|30|b|99');
});
await test('Iterator.from wraps custom iterator and supports chain helpers', ()=>{
  const v=vm.runInContext("var __it={i:0,next:function(){return this.i<3?{value:++this.i,done:false}:{done:true}}};__it[Symbol.iterator]=function(){return this};Iterator.from(__it).map(function(x){return x*2}).toArray().join(',')", ctx);
  assert.equal(v,'2,4,6');
});
await test('clipboard wrapper falls back to androidBridge', async ()=>{
  await vm.runInContext("navigator.clipboard.writeText('hello-copy')", ctx);
  assert.equal(sandbox.androidBridge.copied,'hello-copy');
});
await test('clipboard falls back to execCommand without androidBridge', async ()=>{
  sandbox.androidBridge=undefined;
  document.execCommand=()=>true;
  await vm.runInContext("navigator.clipboard.writeText('exec-copy')", ctx);
});
for (const [status,name] of results) console.log(status, name);
if (results.some(([status])=>status==='FAIL')) process.exitCode=1;
else console.log('ALL TESTS PASSED', results.length);
