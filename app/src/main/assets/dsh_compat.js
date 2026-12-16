// Legacy WebView polyfills, adapted from @dsh-android/dsh-host-web-compat (MIT).
if(typeof AbortSignal!=='undefined'&&!AbortSignal.any){AbortSignal.any=function(s){var c=new AbortController(),f=function(){c.abort()};for(var i=0;i<s.length;i++){if(s[i].aborted){c.abort();return c.signal}s[i].addEventListener('abort',f,{once:true})}return c.signal}};
if(typeof AbortSignal!=='undefined'&&!AbortSignal.timeout){AbortSignal.timeout=function(ms){var c=new AbortController();setTimeout(function(){try{c.abort(new DOMException('TimeoutError','TimeoutError'))}catch(e){c.abort()}},ms);return c.signal}};
if(typeof structuredClone==='undefined'){structuredClone=function(v){return JSON.parse(JSON.stringify(v))}};
if(typeof Object.hasOwn==='undefined'){Object.hasOwn=function(o,k){return Object.prototype.hasOwnProperty.call(o,k)}};
if(typeof Array.prototype.at==='undefined'){Array.prototype.at=function(i){var l=this.length,t=Number(i)||0;if(t<0)t=Math.max(l+t,0);return t<0||t>=l?undefined:this[t]}};
if(typeof String.prototype.replaceAll==='undefined'){String.prototype.replaceAll=function(s,r){if(s instanceof RegExp)throw new TypeError('replaceAll: search must be a string');return this.split(s).join(r)}};
if(typeof crypto!=='undefined'&&crypto.getRandomValues&&typeof crypto.randomUUID==='undefined'){crypto.randomUUID=function(){var b=new Uint8Array(16);crypto.getRandomValues(b);b[6]=(b[6]&0x0f)|0x40;b[8]=(b[8]&0x3f)|0x80;return Array.prototype.map.call(b,function(x){return('0'+x.toString(16)).slice(-2)}).join('').replace(/(.{8})(.{4})(.{4})(.{4})(.{12})/,'$1-$2-$3-$4-$5')}};
if(typeof Promise!=='undefined'&&typeof Promise.withResolvers==='undefined'){Promise.withResolvers=function(){var resolve,reject;var promise=new this(function(res,rej){resolve=res;reject=rej});return{promise:promise,resolve:resolve,reject:reject}}};
if(typeof Iterator==='undefined'){(function(){
    var proto=Object.getPrototypeOf(Object.getPrototypeOf([][Symbol.iterator]()));
    var def=function(name,fn){if(typeof proto[name]==='undefined')Object.defineProperty(proto,name,{value:fn,writable:true,configurable:true})};
    // The wrapper MUST inherit %IteratorPrototype%: a plain object answers next() but loses every
    // chained helper, so iter.map(f).toArray() throws "toArray is not a function" (measured
    // 2026-09-10 on WebView 110 — the helpers themselves only exist because this snippet adds them).
    var box=function(src){var o=Object.create(proto);o.next=function(){return src.next()};o[Symbol.iterator]=function(){return o};return o};
    def('map',function(fn){var s=this,i=0;return box({next:function(){var r=s.next();return r.done?r:{done:false,value:fn(r.value,i++)}}})});
    def('filter',function(fn){var s=this,i=0;return box({next:function(){for(;;){var r=s.next();if(r.done)return r;if(fn(r.value,i++))return r}}})});
    def('take',function(n){var s=this,i=0;return box({next:function(){return i++>=n?{done:true,value:undefined}:s.next()}})});
    def('drop',function(n){var s=this,i=0,dropped=false;return box({next:function(){if(!dropped){while(i++<n)s.next();dropped=true}return s.next()}})});
    def('flatMap',function(fn){var s=this,inner=null;return box({next:function(){for(;;){if(inner){var r=inner.next();if(!r.done)return r;inner=null}var o=s.next();if(o.done)return o;inner=fn(o.value)[Symbol.iterator]()}}})});
    def('toArray',function(){var out=[],r;while(!(r=this.next()).done)out.push(r.value);return out});
    def('forEach',function(fn){var i=0,r;while(!(r=this.next()).done)fn(r.value,i++)});
    def('some',function(fn){var i=0,r;while(!(r=this.next()).done)if(fn(r.value,i++))return true;return false});
    def('every',function(fn){var i=0,r;while(!(r=this.next()).done)if(!fn(r.value,i++))return false;return true});
    def('find',function(fn){var i=0,r;while(!(r=this.next()).done)if(fn(r.value,i++))return r.value;return undefined});
    def('reduce',function(fn,init){var acc=init,first=arguments.length<2,i=0,r;while(!(r=this.next()).done){var v=r.value;if(first){acc=v;first=false}else{acc=fn(acc,v,i++)}}if(first)throw new TypeError('reduce of empty iterator');return acc});
    var from=function(x){
      if(x==null)throw new TypeError('Iterator.from requires an iterable or iterator');
      if(typeof x.next==='function')return typeof x[Symbol.iterator]==='function'?x:box(x);
      var f=x[Symbol.iterator];
      if(typeof f!=='function')throw new TypeError('Iterator.from requires an iterable or iterator');
      return f.call(x);
    };
    var IteratorCtor=function Iterator(){throw new TypeError('Iterator is not directly constructable')};
    IteratorCtor.from=from;
    // The real Iterator is a constructor whose .prototype IS %IteratorPrototype%. Bundled pdfjs
    // (inside ui-sidebar-documentpreview) patches Iterator.prototype.join behind a
    // typeof Iterator.prototype.join !== 'function' guard at module init, so a bare {from} object
    // leaves .prototype undefined and the guard throws "Cannot read properties of undefined
    // (reading 'join')" — which the loader reports as a failed loader entry and the WHOLE plugin
    // tree stays on "Failed to load plugins" (measured 2026-09-10 on WebView 110, right after the
    // missing-Iterator error was cleared).
    Object.defineProperty(IteratorCtor,'prototype',{value:proto,writable:false,configurable:false});
    Object.defineProperty(globalThis,'Iterator',{value:IteratorCtor,writable:true,configurable:true});
  })()};
if(typeof Object.groupBy==='undefined'){Object.groupBy=function(items,key){var out=Object.create(null),i=0,arr=Array.from(items);for(var k=0;k<arr.length;k++){var g=key(arr[k],i++);if(out[g]===undefined)out[g]=[];out[g].push(arr[k])}return out}};
if(typeof Map.groupBy==='undefined'){Map.groupBy=function(items,key){var out=new Map(),i=0,arr=Array.from(items);for(var k=0;k<arr.length;k++){var g=key(arr[k],i++);var bucket=out.get(g);if(bucket===undefined){bucket=[];out.set(g,bucket)}bucket.push(arr[k])}return out}};
(function(){var S=typeof Set!=='undefined'&&Set.prototype;if(!S)return;var def=function(n,f){if(typeof S[n]==='undefined')Object.defineProperty(S,n,{value:f,writable:true,configurable:true})};
    def('union',function(other){var out=new Set(this);for(var v of other)out.add(v);return out});
    def('intersection',function(other){var out=new Set();for(var v of this)if(other.has(v))out.add(v);return out});
    def('difference',function(other){var out=new Set();for(var v of this)if(!other.has(v))out.add(v);return out});
    def('symmetricDifference',function(other){var out=new Set();for(var v of this)if(!other.has(v))out.add(v);for(var w of other)if(!this.has(w))out.add(w);return out});
    def('isSubsetOf',function(other){for(var v of this)if(!other.has(v))return false;return true});
    def('isSupersetOf',function(other){for(var v of other)if(!this.has(v))return false;return true});
    def('isDisjointFrom',function(other){for(var v of this)if(other.has(v))return false;return true});
  })();
if(typeof Array.fromAsync==='undefined'){Array.fromAsync=async function(items,mapFn){var out=[],i=0;for await (var v of items){out.push(mapFn?await mapFn(v,i++):v)}return out}};
if (typeof AbortSignal!=='undefined' && AbortSignal.prototype && typeof AbortSignal.prototype.throwIfAborted!=='function') {
  AbortSignal.prototype.throwIfAborted=function(){if(this.aborted){throw (this.reason!==undefined?this.reason:(typeof DOMException==='function'?new DOMException('The operation was aborted.','AbortError'):new Error('The operation was aborted.')))}};
}
try { window.__dsqCompat = true; } catch (e) {}
try { console.log('[dsq-compat] legacy polyfills loaded'); } catch (e) {}
if(typeof URL!=='undefined'&&typeof URL.canParse!=='function'){URL.canParse=function(u,b){try{new URL(u,b);return true}catch(e){return false}};}
if(typeof URL!=='undefined'&&typeof URL.parse!=='function'){URL.parse=function(u,b){try{return new URL(u,b)}catch(e){return null}};}
if(typeof Array.prototype.findLast!=='function'){Array.prototype.findLast=function(fn,t){for(var i=this.length-1;i>=0;i--)if(fn.call(t,this[i],i,this))return this[i];return undefined};}
if(typeof Array.prototype.findLastIndex!=='function'){Array.prototype.findLastIndex=function(fn,t){for(var i=this.length-1;i>=0;i--)if(fn.call(t,this[i],i,this))return i;return -1};}
if(typeof Array.prototype.toSorted!=='function'){Array.prototype.toSorted=function(cmp){return Array.prototype.slice.call(this).sort(cmp)};}
if(typeof Array.prototype.toReversed!=='function'){Array.prototype.toReversed=function(){return Array.prototype.slice.call(this).reverse()};}
if(typeof Array.prototype.toSpliced!=='function'){Array.prototype.toSpliced=function(){var a=Array.prototype.slice.call(this);Array.prototype.splice.apply(a,arguments);return a};}
if(typeof Array.prototype.with!=='function'){Array.prototype.with=function(i,v){var a=Array.prototype.slice.call(this);var n=Number(i)||0;if(n<0)n=a.length+n;if(n<0||n>=a.length)throw new RangeError('Invalid index');a[n]=v;return a};}
if(typeof Promise.any!=='function'){Promise.any=function(iter){return new Promise(function(resolve,reject){var arr=Array.from(iter),left=arr.length,errs=new Array(left);if(left===0){reject(new Error('All promises were rejected'));return}arr.forEach(function(p,i){Promise.resolve(p).then(resolve,function(e){errs[i]=e;if(--left===0)reject(new Error('All promises were rejected'))})})})};}
/*
 * Mobile directory-picker layout fix.
 *
 * The official "Select Workspace Directory" dialog is a two-column Miller
 * browser with 256px minimum column widths. On a phone-width window the
 * columns overflow horizontally and the UI pins the right (child) column into
 * view as soon as a row is selected. Creating a new folder selects that
 * folder and loads its (empty) child column, which scrolls the parent column
 * -- the one showing the new folder under "Home" -- completely off-screen.
 * Fit both columns in the available width on narrow screens and bring the
 * selected row into view, so the new folder stays visible after creation.
 */
(function(){
  if(window.__dsqPickerLayoutFix)return;
  window.__dsqPickerLayoutFix=true;
  var NARROW_MAX=620;
  var dvhOk=true;
  try{dvhOk=!!(window.CSS&&CSS.supports&&CSS.supports('height','100dvh'));}catch(e){}
  function isNarrow(){
    var w=window.innerWidth||document.documentElement.clientWidth||0;
    return w>0&&w<=NARROW_MAX;
  }
  function isDirectoryDialog(dialog){
    var text=(dialog.innerText||dialog.textContent||'')+' '+(dialog.getAttribute('aria-label')||'');
    return text.indexOf('选择工作区目录')>=0||text.indexOf('Select Workspace Directory')>=0||
      text.indexOf('新建文件夹')>=0||text.indexOf('New folder')>=0;
  }
  function findMillerRow(dialog){
    var lists=dialog.querySelectorAll('[role="list"]');
    for(var i=0;i<lists.length;i++){
      var el=lists[i].parentElement;
      while(el&&el!==dialog){
        if(el.getAttribute&&el.getAttribute('data-dsq-miller')==='narrow')return el;
        var cs=window.getComputedStyle?window.getComputedStyle(el):null;
        var ox=cs?cs.overflowX:'';
        if((ox==='auto'||ox==='scroll')&&el.querySelector('[role="list"]'))return el;
        el=el.parentElement;
      }
    }
    return null;
  }
  function selectedKey(row){
    var sel=row.querySelector('[aria-current="true"]');
    if(!sel)return '';
    var list=sel.closest?sel.closest('[role="list"]'):null;
    var idx='';
    if(list&&list.parentElement){
      var siblings=list.parentElement.children;
      for(var i=0;i<siblings.length;i++)if(siblings[i]===list){idx=String(i);break;}
    }
    return idx+'|'+(sel.textContent||'');
  }
  function fitColumns(row,narrow){
    var kids=row.children;
    var cols=row.querySelectorAll('[role="list"]');
    if(narrow){
      row.setAttribute('data-dsq-miller','narrow');
      row.style.overflowX='hidden';
      for(var i=0;i<kids.length;i++){
        var kid=kids[i];
        if(kid.getAttribute('role')==='list'||(kid.querySelector&&kid.querySelector('[role="list"]'))){
          kid.style.flex='1 1 0%';
          kid.style.minWidth='0px';
          kid.style.width='auto';
        }
      }
      for(var c=0;c<cols.length;c++){
        cols[c].style.minWidth='0px';
        cols[c].style.width='auto';
      }
      if(row.scrollLeft!==0)row.scrollLeft=0;
    }else if(row.getAttribute('data-dsq-miller')==='narrow'){
      row.removeAttribute('data-dsq-miller');
      row.style.overflowX='';
      for(var j=0;j<kids.length;j++){
        kids[j].style.flex='';
        kids[j].style.minWidth='';
        kids[j].style.width='';
      }
      for(var d=0;d<cols.length;d++){
        cols[d].style.minWidth='';
        cols[d].style.width='';
      }
    }
  }
  function scan(){
    try{
      var dialogs=document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog');
      var narrow=isNarrow();
      for(var i=0;i<dialogs.length;i++){
        var dialog=dialogs[i];
        var rect=dialog.getBoundingClientRect?dialog.getBoundingClientRect():null;
        if(rect&&rect.width===0&&rect.height===0)continue;
        if(!isDirectoryDialog(dialog))continue;
        if(!dvhOk){
          // The official dialog height uses 100dvh without a vh fallback.
          // Older WebViews drop that declaration entirely, collapsing the
          // column area; give the card an explicit viewport-height fallback.
          dialog.style.height='500px';
          dialog.style.maxHeight='calc(100vh - 32px)';
        }
        var row=findMillerRow(dialog);
        if(!row)continue;
        fitColumns(row,narrow);
        if(!narrow)continue;
        var key=selectedKey(row);
        if(key&&key!==row.getAttribute('data-dsq-sel')){
          row.setAttribute('data-dsq-sel',key);
          var sel=row.querySelector('[aria-current="true"]');
          if(sel){
            try{sel.scrollIntoView({block:'nearest',inline:'nearest'});}
            catch(e){try{sel.scrollIntoView(false);}catch(e2){}}
          }
        }
      }
    }catch(e){}
  }
  window.setInterval(scan,350);
  window.addEventListener('resize',scan);
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',scan);
  else scan();
})();
/* String helpers used by newer client bundles. */
if(typeof String.prototype.at!=='function'){String.prototype.at=function(i){var s=String(this),l=s.length,t=Number(i)||0;if(t<0)t=Math.max(l+t,0);return t<0||t>=l?undefined:s.charAt(t)};}
(function(){
  if(typeof String.prototype.isWellFormed!=='function'){
    String.prototype.isWellFormed=function(){
      var s=String(this);
      for(var i=0;i<s.length;i++){
        var c=s.charCodeAt(i);
        if(c>=0xD800&&c<=0xDBFF){
          if(i+1>=s.length)return false;
          var d=s.charCodeAt(i+1);
          if(d<0xDC00||d>0xDFFF)return false;
          i++;
        }else if(c>=0xDC00&&c<=0xDFFF)return false;
      }
      return true;
    };
  }
  if(typeof String.prototype.toWellFormed!=='function'){
    String.prototype.toWellFormed=function(){
      var s=String(this),out='';
      for(var i=0;i<s.length;i++){
        var c=s.charCodeAt(i);
        if(c>=0xD800&&c<=0xDBFF){
          if(i+1<s.length){
            var d=s.charCodeAt(i+1);
            if(d>=0xDC00&&d<=0xDFFF){out+=s.charAt(i)+s.charAt(i+1);i++;continue;}
          }
          out+='\uFFFD';
        }else if(c>=0xDC00&&c<=0xDFFF){
          out+='\uFFFD';
        }else{
          out+=s.charAt(i);
        }
      }
      return out;
    };
  }
})();
/*
 * CSS compatibility rewrites for older Chromium WebViews.
 *
 *  - dvh/svh/lvh viewport units are unsupported before Chromium 108; fall
 *    back to classic vh/vw units.
 *  - Media Queries Level 4 range syntax (width<=767px) is unsupported before
 *    Chromium 104; translate it to classic (max-width: 767px) /
 *    (min-width: ...) conditions. Without this the settings panel, for
 *    example, stays in its 824px desktop layout inside a phone viewport and
 *    looks extremely cramped.
 *
 * Styles are injected as <style> tags, so rewrite them as they arrive.
 */
(function(){
  if(window.__dsqCssCompatFix)return;
  window.__dsqCssCompatFix=true;
  var unitsOk=true;
  try{unitsOk=!!(window.CSS&&CSS.supports&&CSS.supports('height','100dvh'));}catch(e){}
  var rangeOk=true;
  try{rangeOk=!!(window.matchMedia&&window.matchMedia('(width <= 99999px)').matches);}catch(e){}
  var containerOk=true;
  try{containerOk=!!(window.CSS&&CSS.supports&&CSS.supports('container-type: inline-size'));}catch(e){}
  if(unitsOk&&rangeOk&&containerOk)return;
  var unitRe=/(\d+(?:\.\d+)?)(?:d|s|l)(vh|vw|vmin|vmax)\b/g;
  var hasUnitRe=/(?:d|s|l)(?:vh|vw|vmin|vmax)\b/;
  function adjusted(value,unit,delta){
    var n=parseFloat(value);
    if(isNaN(n))return value+unit;
    n=Math.round((n+delta)*100)/100;
    return String(n)+unit;
  }
  function mediaProp(prop){
    var p=String(prop).toLowerCase();
    if(p==='inline-size')return 'width';
    if(p==='block-size')return 'height';
    return p;
  }
  function convertMediaConditions(prelude){
    // (width <= 767px), (height < 900px), ...
    prelude=prelude.replace(/\(\s*(width|height|inline-size|block-size)\s*(<=|<|>=|>)\s*(\d+(?:\.\d+)?)(px|em|rem)\s*\)/gi,function(m,prop,op,val,unit){
      var p=mediaProp(prop);
      if(op==='<=')return '(max-'+p+': '+val+unit+')';
      if(op==='<')return '(max-'+p+': '+adjusted(val,unit,-0.01)+')';
      if(op==='>=')return '(min-'+p+': '+val+unit+')';
      return '(min-'+p+': '+adjusted(val,unit,0.01)+')';
    });
    // (300px <= width), ...
    prelude=prelude.replace(/\(\s*(\d+(?:\.\d+)?)(px|em|rem)\s*(<=|<|>=|>)\s*(width|height|inline-size|block-size)\s*\)/gi,function(m,val,unit,op,prop){
      var p=mediaProp(prop);
      if(op==='<=')return '(min-'+p+': '+val+unit+')';
      if(op==='<')return '(min-'+p+': '+adjusted(val,unit,0.01)+')';
      if(op==='>=')return '(max-'+p+': '+val+unit+')';
      return '(max-'+p+': '+adjusted(val,unit,-0.01)+')';
    });
    return prelude;
  }
  function rewriteMediaRanges(css){
    return css.replace(/@media([^{]+)\{/g,function(m,prelude){
      if(!/[<>]/.test(prelude))return m;
      return '@media'+convertMediaConditions(prelude)+'{';
    });
  }
  function convertContainerPrelude(prelude){
    var match=/^\s*(?:[A-Za-z0-9_-]+\s+)?\(\s*(width|inline-size)\s*(<=|<|>=|>)\s*(\d+(?:\.\d+)?)(px|em|rem)\s*\)\s*$/.exec(prelude);
    if(!match)return null;
    var p='width',op=match[2],val=match[3],unit=match[4];
    if(op==='<=')return '(max-'+p+': '+val+unit+')';
    if(op==='<')return '(max-'+p+': '+adjusted(val,unit,-0.01)+')';
    if(op==='>=')return '(min-'+p+': '+val+unit+')';
    return '(min-'+p+': '+adjusted(val,unit,0.01)+')';
  }
  function rewriteContainerQueries(css){
    return css.replace(/@container([^{]+)\{/g,function(m,prelude){
      var converted=convertContainerPrelude(prelude);
      return converted===null?m:'@media '+converted+'{';
    });
  }
  function fixStyle(el){
    if(!el||el.nodeType!==1||el.tagName!=='STYLE'||el.getAttribute('data-dsq-css')==='1')return;
    var text=el.textContent||'';
    var changed=false;
    if(!unitsOk&&hasUnitRe.test(text)){
      var nextUnits=text.replace(unitRe,'$1$2');
      if(nextUnits!==text){text=nextUnits;changed=true;}
    }
    if(!rangeOk&&text.indexOf('@media')>=0&&(text.indexOf('<')>=0||text.indexOf('>')>=0)){
      var nextMedia=rewriteMediaRanges(text);
      if(nextMedia!==text){text=nextMedia;changed=true;}
    }
    if(!containerOk&&text.indexOf('@container')>=0){
      var nextContainer=rewriteContainerQueries(text);
      if(nextContainer!==text){text=nextContainer;changed=true;}
    }
    if(!changed)return;
    el.setAttribute('data-dsq-css','1');
    el.textContent=text;
  }
  function scanNode(node){
    if(!node)return;
    if(node.nodeType===1){
      if(node.tagName==='STYLE'){fixStyle(node);return;}
      if(node.querySelectorAll){
        var styles=node.querySelectorAll('style');
        for(var i=0;i<styles.length;i++)fixStyle(styles[i]);
      }
    }
  }
  var observer=new MutationObserver(function(mutations){
    for(var i=0;i<mutations.length;i++){
      var mutation=mutations[i];
      if(mutation.type==='childList'){
        for(var j=0;j<mutation.addedNodes.length;j++)scanNode(mutation.addedNodes[j]);
        if(mutation.target&&mutation.target.tagName==='STYLE')fixStyle(mutation.target);
      }else if(mutation.type==='characterData'&&mutation.target&&mutation.target.parentNode&&mutation.target.parentNode.tagName==='STYLE'){
        fixStyle(mutation.target.parentNode);
      }
    }
  });
  function start(){
    scanNode(document.documentElement||document);
    var target=document.documentElement||document;
    if(target&&target.nodeType===1)observer.observe(target,{childList:true,subtree:true,characterData:true});
  }
  if(document.documentElement)start();
  else document.addEventListener('DOMContentLoaded',start);
})();
/*
 * CSS anchor-positioning fallback for Chromium WebViews before 125.
 *
 * Menus and submenus are fixed-position portals whose placement normally comes
 * from CSS anchor positioning. Without it the anchor-based insets are dropped
 * and the fallback declarations pin menus to the bottom-right corner. Track
 * the trigger/menu row of the latest pointer or keyboard interaction and
 * position open menu cards next to it ourselves. Modern WebViews keep the
 * native CSS behavior.
 */
(function(){
  if(window.__dsqAnchorFix)return;
  window.__dsqAnchorFix=true;
  var anchorSupported=true;
  try{
    anchorSupported=!!(window.CSS&&CSS.supports&&
      CSS.supports('anchor-name: --dsq-anchor-probe')&&
      CSS.supports('position-anchor: --dsq-anchor-probe'));
  }catch(e){anchorSupported=false;}
  if(anchorSupported)return;
  try{console.log('[dsq-compat] CSS anchor positioning fallback active');}catch(e){}
  var lastTrigger=null,lastTriggerAt=0;
  var lastMenuItem=null,lastMenuItemAt=0;
  var lastPoint=null,lastPointAt=0;
  function inMenu(el){return !!(el&&el.closest&&el.closest('[data-menu-material]'));}
  function classify(target){
    if(!target||!target.closest)return null;
    var item=target.closest('[role="menuitem"]');
    if(item&&inMenu(item))return {kind:'item',el:item};
    var trigger=target.closest('button,[role="button"],a,[aria-haspopup]');
    if(trigger&&inMenu(trigger))return {kind:'item',el:trigger};
    if(trigger)return {kind:'trigger',el:trigger};
    return null;
  }
  function noteEvent(event,withPoint){
    if(withPoint&&typeof event.clientX==='number'){
      lastPoint={x:event.clientX,y:event.clientY};
      lastPointAt=Date.now();
    }
    var found=classify(event.target);
    if(!found)return;
    if(found.kind==='item'){lastMenuItem=found.el;lastMenuItemAt=Date.now();}
    else{lastTrigger=found.el;lastTriggerAt=Date.now();}
  }
  function onPointer(event){noteEvent(event,true);}
  function onHover(event){noteEvent(event,false);}
  function onKey(event){
    if(event.key==='Enter'||event.key===' '||event.key==='ArrowDown'||
      event.key==='ArrowRight'||event.key==='ContextMenu')noteEvent(event,false);
  }
  document.addEventListener('pointerdown',onPointer,true);
  document.addEventListener('click',onPointer,true);
  document.addEventListener('contextmenu',onPointer,true);
  document.addEventListener('pointerover',onHover,true);
  document.addEventListener('focusin',onHover,true);
  document.addEventListener('keydown',onKey,true);
  function fresh(time,el){return !!(el&&el.isConnected&&(Date.now()-time<15000));}
  function rectOf(el){
    if(!el||!el.getBoundingClientRect)return null;
    return el.getBoundingClientRect();
  }
  function hasArea(rect){return !!(rect&&(rect.width>0||rect.height>0));}
  function parentMenuOf(menu){
    var itemMenu=lastMenuItem&&lastMenuItem.closest
      ? lastMenuItem.closest('[data-menu-material]') : null;
    if(itemMenu&&itemMenu!==menu)return itemMenu;
    var candidates=document.querySelectorAll('[data-menu-material][data-anchor-side]');
    for(var i=0;i<candidates.length;i++){
      var m=candidates[i];
      if(m!==menu&&hasArea(m.getBoundingClientRect()))return m;
    }
    return null;
  }
  function isSubmenu(menu){
    return menu.hasAttribute('data-submenu-layout')||
      (menu.getAttribute('style')||'').indexOf('--dsh-submenu-parent')>=0;
  }
  function triggerByControls(menu){
    var id=menu.getAttribute('id');
    if(!id)return null;
    var candidates=document.querySelectorAll('[aria-controls]');
    for(var i=0;i<candidates.length;i++){
      if(candidates[i].getAttribute('aria-controls')===id)return candidates[i];
    }
    return null;
  }
  function storeAnchor(menu){
    if(menu.__dsqAnchor)return menu.__dsqAnchor;
    var submenu=isSubmenu(menu);
    var anchor=null;
    if(submenu){
      if(fresh(lastMenuItemAt,lastMenuItem)){
        var owner=lastMenuItem.closest?lastMenuItem.closest('[data-menu-material]'):null;
        if(owner!==menu)anchor={kind:'element',el:lastMenuItem};
      }
      if(!anchor){
        var parent=parentMenuOf(menu);
        if(parent)anchor={kind:'parent',el:parent};
      }
    }else if(menu.hasAttribute('data-context-menu')&&lastPoint&&
        Date.now()-lastPointAt<15000){
      anchor={kind:'point',x:lastPoint.x,y:lastPoint.y};
    }else if(triggerByControls(menu)){
      anchor={kind:'element',el:triggerByControls(menu)};
    }else if(fresh(lastTriggerAt,lastTrigger)){
      anchor={kind:'element',el:lastTrigger};
    }else{
      var active=document.activeElement;
      if(active&&active!==document.body&&!inMenu(active)&&
          hasArea(rectOf(active))){
        anchor={kind:'element',el:active};
      }else if(lastPoint&&Date.now()-lastPointAt<15000){
        anchor={kind:'point',x:lastPoint.x,y:lastPoint.y};
      }
    }
    if(!anchor){
      var fallbackParent=parentMenuOf(menu);
      if(fallbackParent)anchor={kind:'parent',el:fallbackParent};
    }
    menu.__dsqAnchor=anchor;
    return anchor;
  }
  function placeMenu(menu){
    var current=rectOf(menu);
    if(!hasArea(current))return;
    var submenu=isSubmenu(menu);
    var layout=menu.getAttribute('data-submenu-layout');
    var anchor=storeAnchor(menu);
    if(!anchor)return;
    if(submenu&&layout==='page'){
      var pageParent=parentMenuOf(menu);
      if(pageParent)anchor={kind:'parent',el:pageParent};
    }
    var ar=null;
    if(anchor.kind==='point'){
      ar={left:anchor.x,right:anchor.x,top:anchor.y,bottom:anchor.y,width:0,height:0};
    }else if(anchor.el){
      var rect=rectOf(anchor.el);
      if(hasArea(rect))ar={left:rect.left,right:rect.right,top:rect.top,bottom:rect.bottom,width:rect.width,height:rect.height};
    }
    if(!ar)ar={left:12,right:12,top:12,bottom:12,width:0,height:0};
    menu.style.position='fixed';
    menu.style.right='auto';
    menu.style.bottom='auto';
    menu.style.margin='0';
    menu.style.left='0px';
    menu.style.top='0px';
    if(!(submenu&&layout==='page'))menu.style.minWidth='';
    var mr=rectOf(menu);
    var mw=mr.width||0,mh=mr.height||0;
    var vw=window.innerWidth||document.documentElement.clientWidth||360;
    var vh=window.innerHeight||document.documentElement.clientHeight||600;
    var margin=12,gap=4;
    var maxW=Math.max(120,vw-2*margin),maxH=Math.max(80,vh-2*margin);
    if(mw>maxW){menu.style.maxWidth=maxW+'px';mw=maxW;}
    if(mh>maxH){menu.style.maxHeight=maxH+'px';mh=maxH;}
    var side=menu.getAttribute('data-anchor-side');
    var align=menu.getAttribute('data-anchor-align');
    if(menu.hasAttribute('data-model-menu')){
      if(!side)side='top';
      if(!align)align='end';
    }
    if(!side)side='bottom';
    if(!align)align='start';
    var left,top;
    if(anchor.kind==='point'){
      left=ar.left;
      top=ar.top;
      if(left+mw>vw-margin)left=vw-margin-mw;
      if(top+mh>vh-margin)top=vh-margin-mh;
      left=Math.max(margin,left);
      top=Math.max(margin,top);
    }else if(submenu&&layout==='page'){
      left=ar.left;
      top=Math.max(margin,ar.top);
      if(ar.width>0)menu.style.minWidth=Math.min(ar.width,maxW)+'px';
      if(left+mw>vw-margin)left=Math.max(margin,vw-margin-mw);
      if(left<margin)left=margin;
    }else if(submenu){
      var rr=anchor.el?rectOf(anchor.el):ar;
      if(!rr)rr=ar;
      left=rr.right+gap;
      if(left+mw>vw-margin)left=rr.left-gap-mw;
      top=Math.min(rr.top,vh-margin-mh);
      top=Math.max(margin,top);
      left=Math.max(margin,Math.min(left,vw-margin-mw));
    }else if(side==='right'){
      left=ar.right+gap;
      if(left+mw>vw-margin)left=ar.left-gap-mw;
      top=Math.max(margin,Math.min(ar.top,vh-margin-mh));
      left=Math.max(margin,Math.min(left,vw-margin-mw));
    }else if(side==='top'){
      top=ar.top-gap-mh;
      if(top<margin)top=ar.bottom+gap;
      left=align==='end'?ar.right-mw:ar.left;
      left=Math.max(margin,Math.min(left,vw-margin-mw));
      top=Math.max(margin,Math.min(top,vh-margin-mh));
    }else{
      top=ar.bottom+gap;
      if(top+mh>vh-margin)top=ar.top-gap-mh;
      left=align==='end'?ar.right-mw:ar.left;
      left=Math.max(margin,Math.min(left,vw-margin-mw));
      top=Math.max(margin,Math.min(top,vh-margin-mh));
    }
    var finalLeft=Math.round(left);
    var finalTop=Math.round(top);
    if(menu.style.left!==finalLeft+'px')menu.style.left=finalLeft+'px';
    if(menu.style.top!==finalTop+'px')menu.style.top=finalTop+'px';
  }
  var MENU_SELECTOR='[data-menu-material][data-anchor-side],'+
    '[data-menu-material][data-submenu-layout],'+
    '[data-menu-material][data-model-menu],'+
    '[data-menu-material][style*="--dsh-submenu-parent"]';
  function placeMenus(){
    try{
      var menus=document.querySelectorAll(MENU_SELECTOR);
      for(var i=0;i<menus.length;i++)placeMenu(menus[i]);
    }catch(e){}
  }
  var scheduled=false;
  function schedulePlace(){
    if(scheduled)return;
    scheduled=true;
    var run=function(){scheduled=false;placeMenus();};
    if(window.requestAnimationFrame)window.requestAnimationFrame(run);
    else window.setTimeout(run,0);
  }
  window.setInterval(placeMenus,150);
  window.addEventListener('resize',schedulePlace);
  window.addEventListener('scroll',schedulePlace,true);
  try{
    var observer=new MutationObserver(function(mutations){
      var relevant=false;
      for(var i=0;i<mutations.length&&!relevant;i++){
        var mutation=mutations[i];
        if(mutation.type!=='childList')continue;
        for(var j=0;j<mutation.addedNodes.length;j++){
          var node=mutation.addedNodes[j];
          if(node&&node.nodeType===1&&
            ((node.matches&&node.matches('[data-menu-material]'))||
             (node.querySelector&&node.querySelector('[data-menu-material]')))){
            relevant=true;break;
          }
        }
      }
      if(relevant)placeMenus();
    });
    if(document.documentElement)observer.observe(document.documentElement,
      {childList:true,subtree:true});
  }catch(e){}
  schedulePlace();
})();
