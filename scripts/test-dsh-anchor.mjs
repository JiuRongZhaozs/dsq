import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';

const MENU_SELECTOR = '[data-menu-material]';

function makeStyle(initial) {
  const props = { ...(initial || {}) };
  return new Proxy({
    getPropertyValue(name) { return Object.prototype.hasOwnProperty.call(props, name) ? props[name] : ''; },
    setProperty(name, value) { props[name] = String(value); },
    removeProperty(name) { delete props[name]; },
  }, {
    get(target, prop) {
      if (typeof prop !== 'string') return target[prop];
      if (prop in target) return target[prop];
      const kebab = prop.replace(/[A-Z]/g, (m) => '-' + m.toLowerCase());
      return Object.prototype.hasOwnProperty.call(props, kebab) ? props[kebab] : '';
    },
    set(target, prop, value) {
      if (typeof prop !== 'string') return true;
      const kebab = prop.replace(/[A-Z]/g, (m) => '-' + m.toLowerCase());
      if (value === undefined || value === null) delete props[kebab];
      else props[kebab] = String(value);
      return true;
    },
  });
}

function makeElement(tag, options = {}) {
  const attrs = { ...(options.attrs || {}) };
  const children = [];
  const style = makeStyle(options.style || {});
  const el = {
    nodeType: 1,
    tagName: String(tag).toUpperCase(),
    style,
    children,
    parentNode: null,
    isConnected: true,
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
    setAttribute(name, value) { attrs[name] = String(value); },
    removeAttribute(name) { delete attrs[name]; },
    appendChild(child) { children.push(child); child.parentNode = el; return child; },
    insertBefore(child) { children.unshift(child); child.parentNode = el; return child; },
    removeChild(child) { const i = children.indexOf(child); if (i >= 0) children.splice(i, 1); child.parentNode = null; return child; },
    contains(other) {
      if (other === el) return true;
      return children.some((child) => child === other || (child.contains && child.contains(other)));
    },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener() {},
    removeEventListener() {},
    getBoundingClientRect() {
      if (typeof options.rect === 'function') return options.rect(el);
      return options.rect || { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
    },
    select() {},
    setSelectionRange() {},
  };
  return el;
}

function createSandbox({ anchorSupported, nativeFar }) {
  const logs = [];
  const intervals = [];
  const trigger = makeElement('button', {
    attrs: { 'aria-haspopup': 'menu' },
    style: { 'anchor-name': '--test-anchor' },
    rect: { left: 220, top: 600, right: 340, bottom: 636, width: 120, height: 36 },
  });
  const menu = makeElement('div', {
    attrs: {
      'data-menu-material': 'translucent',
      'data-anchor-side': 'bottom',
      'data-anchor-align': 'end',
      role: 'menu',
    },
    style: { 'position-anchor': '--test-anchor' },
    rect: (el) => {
      const left = el.style.getPropertyValue('left');
      const top = el.style.getPropertyValue('top');
      if (left || top) {
        const l = Number.parseFloat(left) || 0;
        const t = Number.parseFloat(top) || 0;
        return { left: l, top: t, right: l + 200, bottom: t + 100, width: 200, height: 100 };
      }
      if (nativeFar) return { left: 140, top: 12, right: 340, bottom: 112, width: 200, height: 100 };
      return { left: 140, top: 640, right: 340, bottom: 740, width: 200, height: 100 };
    },
  });
  const html = makeElement('html', { rect: { left: 0, top: 0, right: 390, bottom: 844, width: 390, height: 844 } });
  const body = makeElement('body');
  const head = makeElement('head');
  html.appendChild(body);

  const document = {
    readyState: 'complete',
    hidden: false,
    documentElement: html,
    body,
    head,
    activeElement: body,
    createElement(tag) { return makeElement(tag); },
    getElementById() { return null; },
    querySelector(selector) { return document.querySelectorAll(selector)[0] || null; },
    querySelectorAll(selector) {
      const s = String(selector);
      if (s === MENU_SELECTOR || s.includes('data-menu-material')) return [menu];
      if (s.includes('anchor-name')) return [trigger];
      return [];
    },
    addEventListener() {},
    removeEventListener() {},
    execCommand() { return false; },
  };

  const sandbox = {
    console: {
      log(...args) { logs.push(args.map(String).join(' ')); },
      warn() {},
      error() {},
    },
    document,
    MutationObserver: class { constructor(cb) { this.cb = cb; } observe() {} disconnect() {} takeRecords() { return []; } },
    navigator: { clipboard: { writeText() { return Promise.resolve(); } } },
    setInterval(fn, ms) { intervals.push({ fn, ms }); return intervals.length; },
    setTimeout() { return 0; },
    clearInterval() {},
    clearTimeout() {},
    requestAnimationFrame() { return 0; },
    addEventListener() {},
    removeEventListener() {},
    matchMedia() { return { matches: true, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }; },
    getComputedStyle() { return { backgroundColor: 'rgb(255, 255, 255)', colorScheme: 'light', display: 'block', visibility: 'visible' }; },
    innerWidth: 390,
    innerHeight: 844,
    CSS: {
      supports(a, b) {
        if (!anchorSupported && (String(a) === 'anchor-name: --dsq-anchor-probe' ||
          String(a) === 'position-anchor: --dsq-anchor-probe' ||
          (String(a) === 'anchor-name' && String(b) === '--test-anchor'))) return false;
        return true;
      },
    },
  };
  sandbox.window = sandbox;
  return { sandbox, trigger, menu, logs, intervals };
}

function runCase(options) {
  const { sandbox, menu, logs, intervals } = createSandbox(options);
  const ctx = vm.createContext(sandbox);
  const code = fs.readFileSync(new URL('../app/src/main/assets/dsh_compat.js', import.meta.url), 'utf8');
  vm.runInContext(code, ctx, { filename: 'dsh_compat.js' });
  const tick = intervals.find((entry) => entry.ms === 150);
  assert.ok(tick, 'anchor guard interval must be registered');
  tick.fn();
  return { menu, logs };
}

{
  const { menu, logs } = runCase({ anchorSupported: true, nativeFar: true });
  assert.ok(logs.some((line) => line.includes('native anchor menu repositioned')),
    'a menu far from its native anchor must be repaired');
  assert.equal(menu.style.getPropertyValue('left'), '140px');
  assert.equal(menu.style.getPropertyValue('top'), '640px');
  assert.equal(menu.style.getPropertyValue('position-anchor'), 'auto');
  assert.equal(menu.style.getPropertyValue('position-try-fallbacks'), 'none');
  assert.equal(menu.style.getPropertyValue('position-area'), 'none');
}

{
  const { menu, logs } = runCase({ anchorSupported: true, nativeFar: false });
  assert.ok(!logs.some((line) => line.includes('native anchor menu repositioned')),
    'a correctly placed native menu must be left alone');
  assert.equal(menu.style.getPropertyValue('left'), '');
  assert.equal(menu.style.getPropertyValue('top'), '');
  assert.equal(menu.style.getPropertyValue('position-anchor'), '--test-anchor');
  assert.equal(menu.style.getPropertyValue('position-try-fallbacks'), '');
}

{
  const { menu } = runCase({ anchorSupported: false, nativeFar: true });
  assert.equal(menu.style.getPropertyValue('top'), '640px',
    'legacy WebViews still use the JS fallback for every menu');
  assert.equal(menu.style.getPropertyValue('left'), '140px');
}

console.log('ANCHOR TESTS PASSED');
