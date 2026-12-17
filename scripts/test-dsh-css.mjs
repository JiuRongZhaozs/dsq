import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';

class DOMException extends Error{constructor(msg,name){super(msg);this.name=name||'Error';}}
class FakeSignal{constructor(){this.aborted=false;this.reason=undefined;this._ls=[];}addEventListener(t,fn,o){if(t==='abort')this._ls.push({fn,once:!!(o&&o.once)});}removeEventListener(t,fn){if(t==='abort')this._ls=this._ls.filter(x=>x.fn!==fn);}_fire(){for(const l of this._ls.slice()){try{l.fn.call(this,{target:this,type:'abort'})}catch(e){}if(l.once)this.removeEventListener('abort',l.fn);}}throwIfAborted(){if(this.aborted)throw this.reason;}}
class FakeController{constructor(){this.signal=new FakeSignal();}abort(reason){if(this.signal.aborted)return;this.signal.aborted=true;if(arguments.length===0)reason=new DOMException('The operation was aborted.','AbortError');this.signal.reason=reason;this.signal._fire();}}
const observers=[];
class FakeMutationObserver{constructor(cb){this.cb=cb;observers.push(this);}observe(){}disconnect(){}takeRecords(){return[];}}

function makeNode(tagName){
  const attrs={};
  const el={
    nodeType:1,tagName:String(tagName||'DIV').toUpperCase(),style:{},children:[],parentNode:null,
    hasAttribute(k){return Object.prototype.hasOwnProperty.call(attrs,k);},
    getAttribute(k){return Object.prototype.hasOwnProperty.call(attrs,k)?attrs[k]:null;},
    setAttribute(k,v){attrs[k]=String(v);},
    removeAttribute(k){delete attrs[k];},
    appendChild(c){this.children.push(c);if(c)c.parentNode=this;return c;},
    insertBefore(c){return this.appendChild(c);},
    removeChild(c){const i=this.children.indexOf(c);if(i>=0)this.children.splice(i,1);if(c)c.parentNode=null;return c;},
    querySelector(){return null;},
    querySelectorAll(){return [];},
    addEventListener(){},
    getBoundingClientRect(){return {width:0,height:0,left:0,top:0,right:0,bottom:0};},
    select(){},setSelectionRange(){},
  };
  return el;
}
const html=makeNode('HTML');
const body=makeNode('BODY');
const style=makeNode('STYLE');
style.id='';style.textContent=`.a{height:100dvh;color:light-dark(red,blue);background:color-mix(in srgb, red 30%, blue);translate:1px 2px}
.nested{color:light-dark(color-mix(in srgb, red, blue),color-mix(in srgb, white, black))}
@media (width <= 500px){.b{height:50dvh}}
@container (width <= 300px){.c{color:light-dark(#fff,#000)}}`;
html.appendChild(body);
html.querySelectorAll=(sel)=>sel==='style'?[style]:[];
const document={readyState:'complete',hidden:false,documentElement:html,body,head:makeNode('HEAD'),createElement(tag){return makeNode(tag);},getElementById(){return null;},querySelector(){return null;},querySelectorAll(){return [];},addEventListener(){},execCommand(){return false;}};
const sandbox={
  console:{log(){},warn(){},error(){}},
  document,AbortController:FakeController,AbortSignal:FakeSignal,DOMException,MutationObserver:FakeMutationObserver,
  navigator:{clipboard:{writeText(){return Promise.reject(new Error('denied'));}}},
  setInterval(){return 0;},setTimeout(){return 0;},clearInterval(){},clearTimeout(){},
  innerWidth:390,innerHeight:844,
  addEventListener(){},requestAnimationFrame(){return 0;},
  matchMedia(q){return {matches:false,addEventListener(){},removeEventListener(){},addListener(){},removeListener(){}};},
  getComputedStyle(){return {backgroundColor:'rgb(255, 255, 255)',colorScheme:'light'};},
  CSS:{supports(a,b){
    const x=String(a),y=String(b);
    if(x==='height'&&y==='100dvh')return false;
    if(x==='container-type: inline-size')return false;
    if(x==='color'&&/color-mix|light-dark/.test(y))return false;
    if(x==='translate'||x==='scale'||x==='rotate')return false;
    if(x==='anchor-name: --dsq-anchor-probe'||x==='position-anchor: --dsq-anchor-probe')return false;
    return true;
  }},
};
sandbox.window=sandbox;
const ctx=vm.createContext(sandbox);
vm.runInContext(`delete globalThis.structuredClone; try{delete Promise.any}catch(e){}; delete String.prototype.replaceAll; delete Array.prototype.at; delete String.prototype.at; delete Array.prototype.with; try{delete globalThis.Iterator}catch(e){}; if(globalThis.Iterator)globalThis.Iterator=undefined;`,ctx);
const code=fs.readFileSync(new URL('../app/src/main/assets/dsh_compat.js', import.meta.url),'utf8');
vm.runInContext(code,ctx,{filename:'dsh_compat.js'});
const initial=style.textContent;
assert.doesNotMatch(initial,/100dvh/);
assert.match(initial,/100vh/);
assert.match(initial,/@media \(max-width: 500px\)/);
assert.match(initial,/@media \(max-width: 300px\)/);
assert.doesNotMatch(initial,/@container/);
assert.doesNotMatch(initial,/color-mix\(/);
assert.doesNotMatch(initial,/light-dark\(/);
assert.match(initial,/var\(--dsq-cm-/);
assert.match(initial,/var\(--dsq-ld-/);
assert.match(initial,/transform: translate\(1px, 2px\)/);
// Simulate a dynamic style update and notify all observers (one should rewrite).
style.textContent='@media (width <= 400px){.d{height:10dvh;color:light-dark(white,black);background:color-mix(in srgb, green 50%, yellow)}}';
const mutation={type:'characterData',target:{nodeType:3,parentNode:style}};
for(const o of observers){try{o.cb([mutation]);}catch(e){console.log('observer error',e.message);}}
const dynamic=style.textContent;
assert.doesNotMatch(dynamic,/10dvh/);
assert.match(dynamic,/10vh/);
assert.match(dynamic,/@media \(max-width: 400px\)/);
assert.match(dynamic,/var\(--dsq-ld-/);
assert.match(dynamic,/var\(--dsq-cm-/);
assert.doesNotMatch(dynamic,/light-dark\(|color-mix\(/);
console.log('CSS TESTS PASSED');
