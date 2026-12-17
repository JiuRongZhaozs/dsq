// Legacy WebView polyfills, adapted from @dsh-android/dsh-host-web-compat (MIT).
if(typeof AbortSignal!=='undefined'&&!AbortSignal.any){
  AbortSignal.any=function(signals){
    var c=new AbortController();
    var list=Array.from(signals);
    var i,s;
    for(i=0;i<list.length;i++){
      s=list[i];
      if(s===null||s===undefined||typeof s.aborted!=='boolean'||
        typeof s.addEventListener!=='function'){
        throw new TypeError('AbortSignal.any: invalid signal');
      }
    }
    for(i=0;i<list.length;i++){
      s=list[i];
      if(s.aborted){c.abort(s.reason);return c.signal;}
    }
    var installed=[];
    function onAbort(event){
      var target=event&&event.target?event.target:this;
      for(var k=0;k<installed.length;k++){
        installed[k].removeEventListener('abort',onAbort);
      }
      if(!c.signal.aborted)c.abort(target&&target.reason);
    }
    for(i=0;i<list.length;i++){
      s=list[i];
      s.addEventListener('abort',onAbort,{once:true});
      installed.push(s);
    }
    return c.signal;
  };
}
if(typeof AbortSignal!=='undefined'&&!AbortSignal.timeout){AbortSignal.timeout=function(ms){var c=new AbortController();setTimeout(function(){try{c.abort(new DOMException('TimeoutError','TimeoutError'))}catch(e){c.abort()}},ms);return c.signal}};
if(typeof structuredClone==='undefined'){(function(){
  function cloneValue(value,seen){
    if(typeof value==='function'||typeof value==='symbol'){
      throw new TypeError('structuredClone: value is not cloneable');
    }
    if(value===null||typeof value!=='object')return value;
    if(seen.has(value))return seen.get(value);
    var tag=Object.prototype.toString.call(value);
    var copy;
    if(tag==='[object Date]')return new Date(value.getTime());
    if(tag==='[object RegExp]'){
      var flags=typeof value.flags==='string'?value.flags:
        (value.global?'g':'')+(value.ignoreCase?'i':'')+
        (value.multiline?'m':'')+(value.dotAll?'s':'')+
        (value.unicode?'u':'')+(value.sticky?'y':'');
      return new RegExp(value.source,flags);
    }
    if(tag==='[object ArrayBuffer]')return value.slice(0);
    if(typeof ArrayBuffer!=='undefined'&&ArrayBuffer.isView(value)){
      var buffer=value.buffer.slice(0);
      if(tag==='[object DataView]'){
        return new DataView(buffer,value.byteOffset,value.byteLength);
      }
      return new value.constructor(buffer,value.byteOffset,value.length);
    }
    if(typeof Blob!=='undefined'&&value instanceof Blob){
      return value.slice(0,value.size,value.type);
    }
    if(typeof File!=='undefined'&&value instanceof File){
      return new File([value],value.name,
        {type:value.type,lastModified:value.lastModified});
    }
    if(tag==='[object Map]'){
      copy=new Map();seen.set(value,copy);
      value.forEach(function(v,k){
        copy.set(cloneValue(k,seen),cloneValue(v,seen));
      });
      return copy;
    }
    if(tag==='[object Set]'){
      copy=new Set();seen.set(value,copy);
      value.forEach(function(v){copy.add(cloneValue(v,seen));});
      return copy;
    }
    if(tag==='[object Error]'){
      try{copy=new value.constructor(value.message);}
      catch(e){copy=new Error(value.message);}
      try{copy.name=value.name;copy.stack=value.stack;}
      catch(e){}
      return copy;
    }
    if(tag==='[object Array]'){
      copy=new Array(value.length);seen.set(value,copy);
      for(var i=0;i<value.length;i++){
        if(i in value)copy[i]=cloneValue(value[i],seen);
      }
      return copy;
    }
    if(tag==='[object Object]'){
      copy={};seen.set(value,copy);
      for(var k in value){
        if(Object.prototype.hasOwnProperty.call(value,k)){
          copy[k]=cloneValue(value[k],seen);
        }
      }
      return copy;
    }
    throw new TypeError('structuredClone: cannot clone '+tag);
  }
  structuredClone=function(value){return cloneValue(value,new Map());};
})();}
if(typeof Object.hasOwn==='undefined'){Object.hasOwn=function(o,k){return Object.prototype.hasOwnProperty.call(o,k)}};
if(typeof Array.prototype.at==='undefined'){Array.prototype.at=function(i){var l=this.length,t=Number(i);if(isNaN(t))t=0;t=t<0?Math.ceil(t):Math.floor(t);if(t<0)t=Math.max(l+t,0);return t<0||t>=l?undefined:this[t]};}
if(typeof String.prototype.replaceAll==='undefined'){
  String.prototype.replaceAll=function(searchValue,replaceValue){
    if(searchValue instanceof RegExp){
      if(!searchValue.global){
        throw new TypeError('String.prototype.replaceAll called with a non-global RegExp argument');
      }
      return this.replace(searchValue,replaceValue);
    }
    var search=String(searchValue).replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
    return this.replace(new RegExp(search,'g'),replaceValue);
  };
}
if(typeof crypto!=='undefined'&&crypto.getRandomValues&&typeof crypto.randomUUID==='undefined'){crypto.randomUUID=function(){var b=new Uint8Array(16);crypto.getRandomValues(b);b[6]=(b[6]&0x0f)|0x40;b[8]=(b[8]&0x3f)|0x80;return Array.prototype.map.call(b,function(x){return('0'+x.toString(16)).slice(-2)}).join('').replace(/(.{8})(.{4})(.{4})(.{4})(.{12})/,'$1-$2-$3-$4-$5')}};
if(typeof Promise!=='undefined'&&typeof Promise.withResolvers==='undefined'){Promise.withResolvers=function(){var resolve,reject;var promise=new this(function(res,rej){resolve=res;reject=rej});return{promise:promise,resolve:resolve,reject:reject}}};
if(typeof Iterator==='undefined'){(function(){
    var proto=Object.getPrototypeOf(Object.getPrototypeOf([][Symbol.iterator]()));
    var def=function(name,fn){if(typeof proto[name]==='undefined')Object.defineProperty(proto,name,{value:fn,writable:true,configurable:true})};
    // The wrapper MUST inherit %IteratorPrototype%: a plain object answers next() but loses every
    // chained helper, so iter.map(f).toArray() throws "toArray is not a function" (measured
    // 2026-09-10 on WebView 110 — the helpers themselves only exist because this snippet adds them).
    var box=function(src){var o=Object.create(proto);o.next=function(){return src.next()};o[Symbol.iterator]=function(){return o};if(typeof src.return==='function')o.return=function(){return src.return()};return o};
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
    def('reduce',function(fn,init){
      var acc,i=0,r=this.next();
      if(arguments.length>=2){acc=init;}
      else{
        if(r.done)throw new TypeError('reduce of empty iterator');
        acc=r.value;i=1;r=this.next();
      }
      while(!r.done){acc=fn(acc,r.value,i++);r=this.next();}
      return acc;
    });
    var from=function(x){
      if(x==null)throw new TypeError('Iterator.from requires an iterable or iterator');
      var method=x[Symbol.iterator];
      var iter;
      if(method===undefined||method===null){
        if(typeof x.next!=='function'){
          throw new TypeError('Iterator.from requires an iterable or iterator');
        }
        iter=x;
      }else{
        if(typeof method!=='function'){
          throw new TypeError('Iterator.from requires an iterable or iterator');
        }
        iter=method.call(x);
        if(iter===null||(typeof iter!=='object'&&typeof iter!=='function')){
          throw new TypeError('Iterator.from returned a non-object iterator');
        }
        if(typeof iter.next!=='function'){
          throw new TypeError('Iterator.from requires an iterator with next');
        }
      }
      return box(iter);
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
if(typeof Array.prototype.with!=='function'){Array.prototype.with=function(i,v){var a=Array.prototype.slice.call(this);var n=Number(i);if(isNaN(n))n=0;n=n<0?Math.ceil(n):Math.floor(n);if(n<0)n=a.length+n;if(n<0||n>=a.length)throw new RangeError('Invalid index');a[n]=v;return a};}
if(typeof Promise.any!=='function'){(function(){
  function aggregateError(errors){
    var message='All promises were rejected';
    if(typeof AggregateError==='function')return new AggregateError(errors,message);
    var error=new Error(message);
    error.name='AggregateError';
    error.errors=errors;
    return error;
  }
  Promise.any=function(iterable){
    return new Promise(function(resolve,reject){
      var items;
      try{items=Array.from(iterable);}
      catch(e){reject(e);return;}
      var errors=new Array(items.length),left=items.length;
      if(left===0){reject(aggregateError(errors));return;}
      items.forEach(function(item,index){
        Promise.resolve(item).then(resolve,function(error){
          errors[index]=error;
          left--;
          if(left===0)reject(aggregateError(errors));
        });
      });
    });
  };
})();}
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
if(typeof String.prototype.at!=='function'){String.prototype.at=function(i){var s=String(this),l=s.length,t=Number(i);if(isNaN(t))t=0;t=t<0?Math.ceil(t):Math.floor(t);if(t<0)t=Math.max(l+t,0);return t<0||t>=l?undefined:s.charAt(t)};}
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
    if(!el||el.nodeType!==1||el.tagName!=='STYLE')return;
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
 * CSS Color 5 and individual transform fallbacks for older Chromium WebViews.
 *
 * color-mix() (Chromium 111+) and light-dark() (Chromium 123+) are used for
 * hover tints, state backgrounds, borders, shadows and theme-dependent
 * colors. Rewrite every expression to a generated custom property and resolve
 * those properties at runtime against the active theme. The srgb mixing
 * follows CSS Color 5 (premultiplied alpha), the same model as csstools'
 * postcss-color-mix-function, and nested color-mix()/light-dark() calls are
 * resolved recursively. Individual translate/scale/rotate properties
 * (Chromium 104+) are translated to transform functions so centering and
 * keyframe motion keep working.
 */
(function(){
  if(window.__dsqColorCompatFix)return;
  window.__dsqColorCompatFix=true;
  var mixOk=true;
  try{mixOk=!!(window.CSS&&CSS.supports&&CSS.supports('color','color-mix(in srgb, red, blue)'));}catch(e){mixOk=false;}
  var lightDarkOk=true;
  try{lightDarkOk=!!(window.CSS&&CSS.supports&&CSS.supports('color','light-dark(#000, #fff)'));}catch(e){lightDarkOk=false;}
  var transformOk=true;
  try{transformOk=!!(window.CSS&&CSS.supports&&CSS.supports('translate','1px')&&CSS.supports('scale','1')&&CSS.supports('rotate','1deg'));}catch(e){transformOk=false;}
  if(mixOk&&lightDarkOk&&transformOk)return;
  var mixDefs=[],ldDefs=[],defsByName={},defsByKey={},mixIndex=0,ldIndex=0;
  var mixReplacementCount=0,ldReplacementCount=0;
  function splitTopLevel(text,separator){
    var parts=[],depth=0,start=0;
    for(var i=0;i<text.length;i++){
      var ch=text.charAt(i);
      if(ch==='(')depth++;
      else if(ch===')')depth--;
      else if(ch===separator&&depth===0){parts.push(text.slice(start,i));start=i+1;}
    }
    parts.push(text.slice(start));
    return parts;
  }
  function findCalls(text,prefix){
    var out=[],pos=0,needle=prefix+'(';
    while(pos<text.length){
      var start=text.indexOf(needle,pos);
      if(start<0)break;
      var i=start+needle.length,depth=1;
      while(i<text.length&&depth>0){
        var ch=text.charAt(i);
        if(ch==='(')depth++;
        else if(ch===')')depth--;
        i++;
      }
      if(depth!==0)break;
      var inner=text.slice(start+needle.length,i-1);
      out.push({start:start,end:i,inner:inner});
      var nested=findCalls(inner,prefix);
      for(var n=0;n<nested.length;n++){
        out.push({
          start:start+needle.length+nested[n].start,
          end:start+needle.length+nested[n].end,
          inner:nested[n].inner
        });
      }
      pos=i;
    }
    return out;
  }
  function parseColorArg(arg){
    arg=arg.trim();
    if(!arg)return null;
    var pct=null;
    var match=/\s+(\d+(?:\.\d+)?)%\s*$/.exec(arg);
    if(match){pct=parseFloat(match[1]);arg=arg.slice(0,match.index).trim();}
    if(!arg)return null;
    return {token:arg,pct:pct};
  }
  function splitSpaceTopLevel(value){
    var tokens=[],depth=0,current='';
    for(var i=0;i<value.length;i++){
      var ch=value.charAt(i);
      if(ch==='(')depth++;
      else if(ch===')')depth--;
      if(depth===0&&/\s/.test(ch)){
        if(current){tokens.push(current);current='';}
      }else{
        current+=ch;
      }
    }
    if(current)tokens.push(current);
    return tokens;
  }
  function transformDeclaration(prop,value){
    var important='';
    var bang=/\s*!important\s*$/i.exec(value);
    if(bang){important=' !important';value=value.slice(0,bang.index);}
    value=value.trim();
    if(!value||value.toLowerCase()==='none')return null;
    var tokens=splitSpaceTopLevel(value);
    if(!tokens.length)return null;
    var fn=null;
    if(prop==='translate'){
      if(tokens.length===1)fn='translate('+tokens[0]+')';
      else if(tokens.length===2)fn='translate('+tokens[0]+', '+tokens[1]+')';
      else if(tokens.length===3)fn='translate3d('+tokens.join(', ')+')';
    }else if(prop==='scale'){
      if(tokens.length===1)fn='scale('+tokens[0]+')';
      else if(tokens.length===2)fn='scale('+tokens[0]+', '+tokens[1]+')';
      else if(tokens.length===3)fn='scale3d('+tokens.join(', ')+')';
    }else if(prop==='rotate'){
      if(tokens.length===1)fn='rotate('+tokens[0]+')';
      else if(tokens.length===2){
        var axis=tokens[0].toLowerCase();
        if(axis==='x')fn='rotateX('+tokens[1]+')';
        else if(axis==='y')fn='rotateY('+tokens[1]+')';
        else if(axis==='z')fn='rotateZ('+tokens[1]+')';
        else fn='rotate('+value+')';
      }else if(tokens.length===4){
        fn=tokens[0].toLowerCase()==='3d'
          ?'rotate3d('+tokens.slice(1).join(', ')+')'
          :'rotate3d('+tokens.join(', ')+')';
      }else{
        fn='rotate('+value+')';
      }
    }
    return fn?'transform: '+fn+important:null;
  }
  function rewriteTransformProps(css){
    return css.replace(/(^|[;{])(\s*)(translate|scale|rotate)\s*:\s*([^;{}]+)/g,function(m,prefix,space,prop,value){
      var converted=transformDeclaration(prop.toLowerCase(),value);
      return converted?prefix+space+converted:m;
    });
  }
  function addLightDarkDef(args){
    var key=args[0].trim()+'\u0000'+args[1].trim();
    var name=defsByKey['ld:'+key];
    if(!name){
      name='--dsq-ld-'+ldIndex++;
      defsByKey['ld:'+key]=name;
      var def={kind:'ld',name:name,args:[args[0].trim(),args[1].trim()]};
      defsByName[name]=def;
      ldDefs.push(def);
      ldReplacementCount++;
    }
    return name;
  }
  function addColorMixDef(expr){
    var key='mix:'+expr;
    var name=defsByKey[key];
    if(!name){
      name='--dsq-cm-'+mixIndex++;
      defsByKey[key]=name;
      var def={kind:'mix',name:name,expr:expr};
      defsByName[name]=def;
      mixDefs.push(def);
      mixReplacementCount++;
    }
    return name;
  }
  function rewriteColorFunctions(text){
    if(mixOk&&lightDarkOk)return text;
    for(var guard=0;guard<4000;guard++){
      var candidates=[];
      var ldCalls=findCalls(text,'light-dark');
      var mixCalls=findCalls(text,'color-mix');
      var i;
      for(i=0;i<ldCalls.length;i++){
        if(ldCalls[i].inner.indexOf('light-dark(')<0&&
            ldCalls[i].inner.indexOf('color-mix(')<0){
          candidates.push({kind:'ld',call:ldCalls[i]});
        }
      }
      for(i=0;i<mixCalls.length;i++){
        if(mixCalls[i].inner.indexOf('light-dark(')<0&&
            mixCalls[i].inner.indexOf('color-mix(')<0){
          candidates.push({kind:'mix',call:mixCalls[i]});
        }
      }
      if(!candidates.length)break;
      candidates.sort(function(a,b){return a.call.start-b.call.start;});
      var changed=false;
      for(var c=0;c<candidates.length;c++){
        var candidate=candidates[c],call=candidate.call,name=null;
        if(candidate.kind==='ld'){
          var args=splitTopLevel(call.inner,',');
          if(args.length!==2)continue;
          name=addLightDarkDef(args);
        }else{
          var expr=call.inner;
          if(!/^\s*in\s+srgb\s*,/i.test(expr))continue;
          var rest=expr.replace(/^\s*in\s+srgb\s*,\s*/i,'');
          if(splitTopLevel(rest,',').length!==2)continue;
          name=addColorMixDef(expr);
        }
        text=text.slice(0,call.start)+'var('+name+')'+text.slice(call.end);
        changed=true;
        break;
      }
      if(!changed)break;
    }
    return text;
  }
  function rewriteStyle(el){
    if(!el||el.nodeType!==1||el.tagName!=='STYLE')return false;
    var text=el.textContent||'';
    var hasColor=text.indexOf('color-mix(')>=0||text.indexOf('light-dark(')>=0;
    if(!hasColor&&transformOk)return false;
    var next=text;
    if(!mixOk||!lightDarkOk){
      if(next.indexOf('light-dark(')>=0||next.indexOf('color-mix(')>=0){
        next=rewriteColorFunctions(next);
      }
    }
    if(!transformOk&&(next.indexOf('translate:')>=0||next.indexOf('scale:')>=0||next.indexOf('rotate:')>=0)){
      next=rewriteTransformProps(next);
    }
    if(next===text)return false;
    el.textContent=next;
    return true;
  }
  function parseComputedColor(value){
    if(!value)return null;
    var match=/^rgba?\(\s*([0-9.]+)(?:,\s*|\s+)([0-9.]+)(?:,\s*|\s+)([0-9.]+)(?:\s*(?:,|\/)\s*([0-9.]+)(%?))?\s*\)$/.exec(value);
    if(!match)return null;
    var alpha=match[4]===undefined?1:parseFloat(match[4])/(match[5]==='%'?100:1);
    return {r:parseFloat(match[1]),g:parseFloat(match[2]),b:parseFloat(match[3]),a:alpha};
  }
  function toCss(color){
    var r=Math.max(0,Math.min(255,Math.round(color.r)));
    var g=Math.max(0,Math.min(255,Math.round(color.g)));
    var b=Math.max(0,Math.min(255,Math.round(color.b)));
    var a=Math.max(0,Math.min(1,Math.round(color.a*1000)/1000));
    return a>=1?'rgb('+r+', '+g+', '+b+')':'rgba('+r+', '+g+', '+b+', '+a+')';
  }
  function isDarkScheme(){
    var scheme='';
    try{scheme=(window.getComputedStyle(document.documentElement).colorScheme||'').toLowerCase();}catch(e){}
    if(!scheme){try{scheme=(window.getComputedStyle(document.body).colorScheme||'').toLowerCase();}catch(e){}}
    if(scheme.indexOf('dark')>=0&&scheme.indexOf('light')>=0){
      try{return !!(window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches);}catch(e){return false;}
    }
    if(scheme.indexOf('dark')>=0)return true;
    if(scheme.indexOf('light')>=0)return false;
    if(document.body&&document.body.hasAttribute('data-ds-dark-theme'))return true;
    if(document.documentElement&&document.documentElement.hasAttribute('data-ds-dark-theme'))return true;
    try{return !!(window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches);}catch(e){return false;}
  }
  function resolveToken(token,ctx){
    token=String(token).trim();
    if(!token)return null;
    var dynamic=/^var\(\s*(--dsq-(?:cm|ld)-\d+)\s*\)$/.exec(token);
    if(dynamic)return resolveDefinition(dynamic[1],ctx);
    if(token==='transparent')return {r:0,g:0,b:0,a:0};
    if(ctx.colorCache[token]!==undefined)return ctx.colorCache[token];
    if(/color-mix\(|light-dark\(/.test(token)){ctx.colorCache[token]=null;return null;}
    var varRe=/var\(\s*(--[A-Za-z0-9_-]+)/g;
    var varMatch;
    while((varMatch=varRe.exec(token))){
      var varName=varMatch[1];
      if(varName.indexOf('--dsq-cm-')===0||varName.indexOf('--dsq-ld-')===0){
        ctx.colorCache[token]=null;
        return null;
      }
      var resolved=ctx.bodyStyle.getPropertyValue(varName).trim();
      if(!resolved||/color-mix\(|light-dark\(/.test(resolved)){
        ctx.colorCache[token]=null;
        return null;
      }
    }
    ctx.probe.style.color='rgb(7, 23, 41)';
    ctx.probe.style.color=token;
    var computed=window.getComputedStyle(ctx.probe).color;
    var parsed=parseComputedColor(computed);
    if(parsed&&parsed.r===7&&parsed.g===23&&parsed.b===41&&parsed.a===1&&
      token.replace(/\s+/g,'')!=='rgb(7,23,41)'){
      parsed=null;
    }
    ctx.colorCache[token]=parsed;
    return parsed;
  }
  function mixColors(expr,ctx){
    if(!/^\s*in\s+srgb\s*,/i.test(expr))return null;
    var rest=expr.replace(/^\s*in\s+srgb\s*,\s*/i,'');
    var args=splitTopLevel(rest,',');
    if(args.length!==2)return null;
    var a=parseColorArg(args[0]),b=parseColorArg(args[1]);
    if(!a||!b)return null;
    var c1=resolveToken(a.token,ctx),c2=resolveToken(b.token,ctx);
    if(!c1||!c2)return null;
    var p1=a.pct,p2=b.pct;
    if(p1===null&&p2===null){p1=50;p2=50;}
    else if(p1===null){p1=100-p2;}
    else if(p2===null){p2=100-p1;}
    p1=Math.max(0,Math.min(100,p1));
    p2=Math.max(0,Math.min(100,p2));
    var sum=p1+p2;
    if(sum<=0)return null;
    var w1=p1/sum,w2=p2/sum;
    var alpha=c1.a*w1+c2.a*w2;
    if(alpha<=0)return {r:0,g:0,b:0,a:0};
    var r=(c1.r*c1.a*w1+c2.r*c2.a*w2)/alpha;
    var g=(c1.g*c1.a*w1+c2.g*c2.a*w2)/alpha;
    var bl=(c1.b*c1.a*w1+c2.b*c2.a*w2)/alpha;
    return {r:r,g:g,b:bl,a:alpha};
  }
  function resolveDefinition(name,ctx){
    if(ctx.defCache[name]!==undefined)return ctx.defCache[name];
    if(ctx.resolving[name])return null;
    var def=defsByName[name];
    if(!def){ctx.defCache[name]=null;return null;}
    ctx.resolving[name]=true;
    var result=null;
    try{
      if(def.kind==='mix'){
        result=mixColors(def.expr,ctx);
      }else if(def.kind==='ld'){
        var preferred=ctx.dark?def.args[1]:def.args[0];
        result=resolveToken(preferred,ctx);
        if(!result)result=resolveToken(ctx.dark?def.args[0]:def.args[1],ctx);
      }
    }finally{
      delete ctx.resolving[name];
    }
    ctx.defCache[name]=result;
    return result;
  }
  var probe=null,varsStyle=null,updateTimer=null;
  function ensureProbe(){
    if(!probe){
      probe=document.createElement('div');
      probe.setAttribute('aria-hidden','true');
      probe.style.position='fixed';
      probe.style.left='-9999px';
      probe.style.top='-9999px';
      probe.style.visibility='hidden';
      probe.style.pointerEvents='none';
    }
    if(!probe.parentNode&&document.body)document.body.appendChild(probe);
  }
  function ensureVarsStyle(){
    if(varsStyle&&varsStyle.parentNode)return varsStyle;
    varsStyle=document.getElementById('dsq-dynamic-colors');
    if(!varsStyle){
      varsStyle=document.createElement('style');
      varsStyle.id='dsq-dynamic-colors';
      (document.head||document.documentElement).appendChild(varsStyle);
    }
    return varsStyle;
  }
  function updateDynamicColors(){
    if(!mixDefs.length&&!ldDefs.length)return;
    if(!document.body||!document.documentElement)return;
    ensureProbe();
    var ctx={
      probe:probe,
      bodyStyle:window.getComputedStyle(document.body),
      dark:isDarkScheme(),
      colorCache:Object.create(null),
      defCache:Object.create(null),
      resolving:Object.create(null)
    };
    var css='';
    for(var i=0;i<ldDefs.length;i++){
      var ld=ldDefs[i];
      var ldColor=resolveDefinition(ld.name,ctx);
      if(ldColor)css+=ld.name+':'+toCss(ldColor)+';';
    }
    for(var j=0;j<mixDefs.length;j++){
      var mix=mixDefs[j];
      var mixed=resolveDefinition(mix.name,ctx);
      if(mixed)css+=mix.name+':'+toCss(mixed)+';';
    }
    var style=ensureVarsStyle();
    var text=':root{'+css+'}';
    if(style.textContent!==text)style.textContent=text;
  }
  function scheduleUpdate(){
    if(updateTimer!==null)return;
    updateTimer=window.setTimeout(function(){
      updateTimer=null;
      try{updateDynamicColors();}catch(e){}
    },60);
  }
  function scanNode(node){
    if(!node)return;
    if(node.nodeType===1){
      if(node.tagName==='STYLE'){rewriteStyle(node);return;}
      if(node.querySelectorAll){
        var styles=node.querySelectorAll('style');
        for(var i=0;i<styles.length;i++)rewriteStyle(styles[i]);
      }
    }
  }
  var observer=new MutationObserver(function(mutations){
    var touched=false;
    for(var i=0;i<mutations.length;i++){
      var mutation=mutations[i];
      if(mutation.type==='childList'){
        for(var j=0;j<mutation.addedNodes.length;j++)scanNode(mutation.addedNodes[j]);
        if(mutation.target&&mutation.target.tagName==='STYLE'&&
          mutation.target.id!=='dsq-dynamic-colors'){
          if(rewriteStyle(mutation.target))touched=true;
        }
      }else if(mutation.type==='characterData'&&mutation.target&&
        mutation.target.parentNode&&mutation.target.parentNode.tagName==='STYLE'&&
        mutation.target.parentNode.id!=='dsq-dynamic-colors'){
        if(rewriteStyle(mutation.target.parentNode))touched=true;
      }
    }
    if(touched||mixDefs.length||ldDefs.length)scheduleUpdate();
  });
  function init(){
    scanNode(document.documentElement||document);
    var target=document.documentElement||document;
    if(target&&target.nodeType===1){
      observer.observe(target,{childList:true,subtree:true,characterData:true});
    }
    var attrObserver=new MutationObserver(function(){scheduleUpdate();});
    var attrOpts={attributes:true,attributeFilter:['class','style','data-ds-dark-theme','data-theme','data-color-scheme']};
    try{if(document.documentElement)attrObserver.observe(document.documentElement,attrOpts);}catch(e){}
    var observeBody=function(){
      try{if(document.body)attrObserver.observe(document.body,attrOpts);}catch(e){}
      scheduleUpdate();
    };
    if(document.body)observeBody();
    else document.addEventListener('DOMContentLoaded',observeBody);
    try{
      var mq=window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)');
      if(mq){if(mq.addEventListener)mq.addEventListener('change',scheduleUpdate);else if(mq.addListener)mq.addListener(scheduleUpdate);}
    }catch(e){}
    scheduleUpdate();
    window.setTimeout(scheduleUpdate,250);
    window.setTimeout(scheduleUpdate,1000);
    window.setTimeout(scheduleUpdate,2500);
  }
  if(document.documentElement)init();
  else document.addEventListener('DOMContentLoaded',init);
  try{
    console.log('[dsq-compat] color compatibility ready'+
      ' (color-mix='+(!mixOk)+', light-dark='+(!lightDarkOk)+', transform='+(!transformOk)+')');
  }catch(e){}
})();
/*
 * CSS anchor-positioning guard and fallback for Chromium WebViews.
 *
 * Menus and submenus are fixed-position portals whose placement normally comes
 * from CSS anchor positioning. Without it the anchor-based insets are dropped
 * and the fallback declarations pin menus to the wrong corner. Some Chromium
 * versions support anchor(). But they can still choose a position-try fallback
 * that leaves the menu far from its trigger. Track the trigger/menu row of the
 * latest interaction, keep native placement when it is adjacent, and only take
 * over when it is clearly misplaced. Older WebViews use the JS placement for
 * every menu.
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
  if(anchorSupported){
    try{console.log('[dsq-compat] anchor guard active (native CSS anchor support detected)');}catch(e){}
  }else{
    try{console.log('[dsq-compat] CSS anchor positioning fallback active');}catch(e){}
  }
  var lastTrigger=null,lastTriggerAt=0;
  var lastMenuItem=null,lastMenuItemAt=0;
  var lastPoint=null,lastPointAt=0;
  function inMenu(el){return !!(el&&el.closest&&el.closest('[data-menu-material]'));}
  function classify(target,allowRaw){
    if(!target||!target.closest)return null;
    var item=target.closest('[role="menuitem"]');
    if(item&&inMenu(item))return {kind:'item',el:item};
    var trigger=target.closest('button,[role="button"],[role="combobox"],a,[aria-haspopup],[aria-expanded],input,textarea,select,[contenteditable="true"]');
    if(trigger&&inMenu(trigger))return {kind:'item',el:trigger};
    if(trigger)return {kind:'trigger',el:trigger};
    if(allowRaw&&!inMenu(target)&&target!==document.body&&
      target!==document.documentElement){
      var cursor='';
      try{cursor=window.getComputedStyle(target).cursor||'';}catch(e){}
      if(cursor==='pointer'||target.hasAttribute('role')||
        target.hasAttribute('tabindex')||target.hasAttribute('aria-haspopup')){
        return {kind:'trigger',el:target};
      }
    }
    return null;
  }
  function noteEvent(event,withPoint,allowRaw){
    if(withPoint&&typeof event.clientX==='number'){
      lastPoint={x:event.clientX,y:event.clientY};
      lastPointAt=Date.now();
    }
    var found=classify(event.target,allowRaw);
    if(!found)return;
    if(found.kind==='item'){lastMenuItem=found.el;lastMenuItemAt=Date.now();}
    else{lastTrigger=found.el;lastTriggerAt=Date.now();}
  }
  function onPointer(event){noteEvent(event,true,true);}
  function onHover(event){noteEvent(event,false,false);}
  function onKey(event){
    if(event.key==='Enter'||event.key===' '||event.key==='ArrowDown'||
      event.key==='ArrowRight'||event.key==='ContextMenu')noteEvent(event,false,false);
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
  function styleValue(el,prop,camel){
    try{
      var value='';
      if(el&&el.style){
        if(el.style.getPropertyValue)value=el.style.getPropertyValue(prop);
        if(!value&&camel&&el.style[camel]!==undefined)value=el.style[camel];
      }
      return String(value==null?'':value).trim();
    }catch(e){return '';}
  }
  function anchorNameOfMenu(menu){
    var value=styleValue(menu,'position-anchor','positionAnchor');
    if(!value)return '';
    var name=value.split(/[\s,]+/)[0];
    return name.indexOf('--')===0?name:'';
  }
  function findAnchorByName(name){
    if(!name)return null;
    var candidates=document.querySelectorAll('[style*="anchor-name"]');
    for(var i=0;i<candidates.length;i++){
      var el=candidates[i];
      var names=styleValue(el,'anchor-name','anchorName');
      if(!names)continue;
      var parts=names.split(/[\s,]+/);
      for(var j=0;j<parts.length;j++){
        if(parts[j]===name)return el;
      }
    }
    return null;
  }
  function storeAnchor(menu){
    if(menu.__dsqAnchor){
      var cached=menu.__dsqAnchor;
      if(cached.kind==='element'||cached.kind==='parent'){
        if(cached.el&&(cached.el.isConnected!==undefined
            ?cached.el.isConnected
            :(document.documentElement&&document.documentElement.contains(cached.el)))){
          return cached;
        }
        menu.__dsqAnchor=null;
      }else{
        return cached;
      }
    }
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
    }else{
      var nativeAnchor=findAnchorByName(anchorNameOfMenu(menu));
      if(nativeAnchor&&nativeAnchor!==menu&&menu.contains&&!menu.contains(nativeAnchor)){
        anchor={kind:'element',el:nativeAnchor};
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
    }
    if(!anchor){
      var fallbackParent=parentMenuOf(menu);
      if(fallbackParent)anchor={kind:'parent',el:fallbackParent};
    }
    menu.__dsqAnchor=anchor;
    return anchor;
  }
  function canRepairNativeMenu(menu,anchor){
    return anchorSupported&&!isSubmenu(menu)&&
      !menu.hasAttribute('data-context-menu')&&
      menu.hasAttribute('data-anchor-side')&&
      anchor&&anchor.kind==='element'&&!!anchor.el;
  }
  function nativeMenuNearAnchor(menu,anchor){
    var mr=rectOf(menu),ar=rectOf(anchor.el);
    if(!hasArea(mr)||!hasArea(ar))return true;
    var vw=window.innerWidth||document.documentElement.clientWidth||360;
    var vh=window.innerHeight||document.documentElement.clientHeight||600;
    // If the trigger is off-screen, a window fallback is legitimate.
    if(ar.bottom<0||ar.top>vh||ar.right<0||ar.left>vw)return true;
    var side=menu.getAttribute('data-anchor-side')||'bottom';
    var slack=24;
    if(side==='left'||side==='right'){
      var hGap=Math.max(mr.left-ar.right,ar.left-mr.right);
      return hGap<=slack;
    }
    var vGap=Math.max(mr.top-ar.bottom,ar.top-mr.bottom);
    return vGap<=slack;
  }
  function placeMenu(menu){
    var current=rectOf(menu);
    if(!hasArea(current)){menu.__dsqAnchor=null;return;}
    try{
      var computed=window.getComputedStyle?window.getComputedStyle(menu):null;
      if(computed&&(computed.display==='none'||computed.visibility==='hidden')){
        menu.__dsqAnchor=null;
        return;
      }
    }catch(e){}
    var submenu=isSubmenu(menu);
    var layout=menu.getAttribute('data-submenu-layout');
    var anchor=storeAnchor(menu);
    if(!anchor)return;
    if(anchorSupported&&!menu.__dsqAnchorOverride){
      if(!canRepairNativeMenu(menu,anchor))return;
      if(nativeMenuNearAnchor(menu,anchor))return;
      menu.__dsqAnchorOverride=true;
      try{console.log('[dsq-compat] native anchor menu repositioned');}catch(e){}
    }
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
    // Our geometry is authoritative now; stop native position-try candidates
    // from overriding the repaired insets on later layouts.
    try{
      menu.style.positionAnchor='auto';
      menu.style.positionTryFallbacks='none';
      menu.style.positionArea='none';
    }catch(e){}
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
    }else if(side==='left'){
      left=ar.left-gap-mw;
      if(left<margin)left=ar.right+gap;
      top=Math.max(margin,Math.min(ar.top,vh-margin-mh));
      left=Math.max(margin,Math.min(left,vw-margin-mw));
    }else if(side==='top'){
      top=ar.top-gap-mh;
      if(top<margin)top=ar.bottom+gap;
      if(align==='end')left=ar.right-mw;
      else if(align==='center')left=ar.left+(ar.width-mw)/2;
      else left=ar.left;
      left=Math.max(margin,Math.min(left,vw-margin-mw));
      top=Math.max(margin,Math.min(top,vh-margin-mh));
    }else{
      top=ar.bottom+gap;
      if(top+mh>vh-margin)top=ar.top-gap-mh;
      if(align==='end')left=ar.right-mw;
      else if(align==='center')left=ar.left+(ar.width-mw)/2;
      else left=ar.left;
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
    '[data-menu-material][style*="--dsh-submenu-parent"],'+
    '[data-install-registry],'+
    '[data-subagent-panel],'+
    'body > [role="menu"]:not([data-menu-material]),'+
    'body > [role="dialog"][aria-label]:not([aria-modal="true"]),'+
    'body > ul[aria-label]';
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
/*
 * Report the resolved page background and light/dark state to the Android
 * shell so the status and navigation bars can blend with the page like a
 * browser. The shell maps the [dsq-theme] console line to system-bar colors
 * and icon tint; this also follows runtime theme switches.
 */
(function(){
  if(window.__dsqThemeReporter)return;
  window.__dsqThemeReporter=true;
  var last='';
  function toHex(color){
    if(!color)return '';
    var match=/^rgba?\(\s*([0-9.]+)(?:,\s*|\s+)([0-9.]+)(?:,\s*|\s+)([0-9.]+)(?:\s*(?:,|\/)\s*([0-9.]+)(%?))?\s*\)$/i.exec(String(color).trim());
    if(!match)return '';
    var alpha=match[4]===undefined?1:(match[5]==='%'?parseFloat(match[4])/100:parseFloat(match[4]));
    if(alpha<=0)return '';
    function hex(value){
      value=Math.max(0,Math.min(255,Math.round(parseFloat(value))));
      var text=value.toString(16);
      return text.length<2?'0'+text:text;
    }
    return '#'+hex(match[1])+hex(match[2])+hex(match[3]);
  }
  function darkTheme(html,body,scheme){
    if(/dark/.test(scheme))return true;
    if(body){
      if(body.hasAttribute('data-ds-dark-theme'))return true;
      if((body.getAttribute('data-theme')||'').toLowerCase()==='dark')return true;
      if((body.getAttribute('data-color-scheme')||'').toLowerCase()==='dark')return true;
    }
    if(html){
      if(html.hasAttribute('data-ds-dark-theme'))return true;
      if((html.getAttribute('data-theme')||'').toLowerCase()==='dark')return true;
    }
    return false;
  }
  function report(force){
    try{
      var html=document.documentElement,body=document.body;
      if(!html&&!body)return;
      var bg='';
      if(body)bg=toHex(window.getComputedStyle(body).backgroundColor);
      if(!bg&&html)bg=toHex(window.getComputedStyle(html).backgroundColor);
      var scheme='';
      if(html)scheme=(window.getComputedStyle(html).colorScheme||'').toLowerCase();
      if(!scheme&&body)scheme=(window.getComputedStyle(body).colorScheme||'').toLowerCase();
      var dark=darkTheme(html,body,scheme);
      var payload=(bg||'')+'|'+(dark?'1':'0');
      if(!force&&payload===last)return;
      last=payload;
      console.log('[dsq-theme] '+JSON.stringify({bg:bg||'',dark:!!dark}));
    }catch(e){}
  }
  function schedule(){
    window.setTimeout(function(){report(false);},70);
  }
  report(true);
  if(document.readyState==='loading'){
    document.addEventListener('DOMContentLoaded',function(){report(true);});
  }
  window.addEventListener('load',function(){report(true);});
  try{
    var observer=new MutationObserver(function(){schedule();});
    var options={attributes:true,attributeFilter:['class','style','data-ds-dark-theme','data-theme','data-color-scheme']};
    if(document.documentElement)observer.observe(document.documentElement,options);
    if(document.body)observer.observe(document.body,options);
    else document.addEventListener('DOMContentLoaded',function(){
      if(document.body)observer.observe(document.body,options);
    });
  }catch(e){}
  try{
    var media=window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)');
    if(media){
      var onChange=function(){report(true);};
      if(media.addEventListener)media.addEventListener('change',onChange);
      else if(media.addListener)media.addListener(onChange);
    }
  }catch(e){}
  document.addEventListener('visibilitychange',function(){
    if(!document.hidden)report(true);
  });
  window.setTimeout(function(){report(false);},700);
  window.setTimeout(function(){report(false);},1800);
})();
/*
 * Android WebView rejects navigator.clipboard.writeText with NotAllowedError,
 * and the upstream writeClipboard() only falls back to execCommand when the
 * API is absent. Wrap the API so copy buttons still work: native API first,
 * then the app's androidBridge.copyText, then execCommand('copy').
 */
(function(){
  if(window.__dsqClipboardFallback)return;
  window.__dsqClipboardFallback=true;
  function viaBridge(text){
    try{
      if(window.androidBridge&&typeof window.androidBridge.copyText==='function'){
        return window.androidBridge.copyText(String(text))===true;
      }
    }catch(e){}
    return false;
  }
  function viaExec(text){
    try{
      if(!document.body||typeof document.execCommand!=='function')return false;
      var el=document.createElement('textarea');
      el.value=String(text);
      el.setAttribute('readonly','');
      el.style.position='fixed';
      el.style.left='-9999px';
      el.style.top='0';
      document.body.appendChild(el);
      el.select();
      if(el.setSelectionRange)el.setSelectionRange(0,el.value.length);
      var ok=false;
      try{ok=document.execCommand('copy')===true;}catch(e){ok=false;}
      if(el.parentNode)el.parentNode.removeChild(el);
      return ok;
    }catch(e){return false;}
  }
  function failed(){
    try{
      if(!document.body||document.getElementById('dsh-clipboard-failed'))return;
      var el=document.createElement('div');
      el.id='dsh-clipboard-failed';
      el.setAttribute('role','status');
      el.textContent='复制失败——请长按选中文字后手动复制';
      el.style.cssText='position:fixed;left:50%;bottom:calc(env(safe-area-inset-bottom,0px) + 24px);transform:translateX(-50%);z-index:2147483647;max-width:86vw;padding:8px 14px;border-radius:999px;background:rgba(0,0,0,.86);color:#fff;font-size:13px;line-height:1.4;text-align:center';
      document.body.appendChild(el);
      setTimeout(function(){try{el.parentNode&&el.parentNode.removeChild(el);}catch(e){}},3000);
    }catch(e){}
  }
  function write(text){
    if(viaBridge(text))return Promise.resolve();
    if(viaExec(text))return Promise.resolve();
    failed();
    return Promise.reject(new Error('clipboard write failed'));
  }
  try{
    var nc=navigator.clipboard;
    if(nc&&typeof nc.writeText==='function'){
      if(nc.writeText.__dsqClipboardFallback)return;
      var original=nc.writeText.bind(nc);
      var wrapped=function(text){
        try{return Promise.resolve(original(text)).catch(function(){return write(text);});}
        catch(e){return write(text);}
      };
      wrapped.__dsqClipboardFallback=true;
      try{nc.writeText=wrapped;}catch(e){
        try{Object.defineProperty(nc,'writeText',{value:wrapped,writable:true,configurable:true});}catch(x){}
      }
      return;
    }
    var shim={writeText:function(text){return write(text);}};
    try{Object.defineProperty(navigator,'clipboard',{value:shim,writable:true,configurable:true});}
    catch(e){try{navigator.clipboard=shim;}catch(x){}}
  }catch(e){}
})();
