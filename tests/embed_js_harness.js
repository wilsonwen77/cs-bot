// 在假 DOM 裡真的執行 web/embed.js，把它做了什麼吐成 JSON。
//
// 給 tests/test_embed_wobble.py 用。讀原始碼字串判斷「有沒有晃」不可靠
// （註解裡寫著 setTimeout 也會被當成有），所以直接跑：
// 晃動計時器有沒有設、間隔多少、每一次觸發有沒有呼叫 animate、視窗開著時會不會晃。
//
// 用法：node embed_js_harness.js '<json>'
//   { "src": "https://x/embed.js?tenant=uttec&wobble=10-30",
//     "reduceMotion": false, "hidden": false, "noAnimate": false,
//     "random": [0, 0.5, 0.9999] }   ← Math.random() 依序回傳這些值（不給就用真的）
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const opts = JSON.parse(process.argv[2] || '{}');
const code = fs.readFileSync(path.join(__dirname, '..', 'web', 'embed.js'), 'utf8');

const timeouts = [];
const randoms = (opts.random || []).slice();
const animations = [];

function makeElement(tag) {
  const el = {
    tagName: tag.toUpperCase(), style: {}, attrs: {}, listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
  };
  if (tag === 'button' && !opts.noAnimate) {
    el.animate = (frames, timing) => {
      const degs = frames.map((f) => Math.abs(parseFloat(((f.transform || '').match(/-?[\d.]+/) || ['0'])[0])));
      animations.push({ frames: frames.length, timing, maxDeg: Math.max(...degs) });
    };
  }
  if (tag === 'iframe') el.contentWindow = { name: 'our-frame' };
  return el;
}

const windowListeners = {};

const body = { children: [], appendChild(el) { this.children.push(el); } };
const document = {
  currentScript: { src: opts.src },
  readyState: 'complete',
  hidden: !!opts.hidden,
  body,
  createElement: makeElement,
  querySelectorAll: () => [],
  addEventListener() {},
};
const window = {
  innerWidth: opts.width || 1280,
  addEventListener(ev, fn) { (windowListeners[ev] = windowListeners[ev] || []).push(fn); },
  matchMedia: (q) => ({ matches: !!opts.reduceMotion && q.includes('reduce') }),
};
const sandbox = {
  window, document, URL,
  location: { href: 'https://www.example.com/' },
  setInterval: () => { throw new Error('embed.js 不該再用 setInterval（每次間隔要重新抽）'); },
  setTimeout: (fn, ms) => { timeouts.push({ fn, ms }); return timeouts.length; },
  Math: Object.assign(Object.create(Math), {
    random: () => (randoms.length ? randoms.shift() : Math.random()),
  }),
  requestAnimationFrame: (fn) => fn(),
  encodeURIComponent,
  parseInt,
  String,
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

const wobbles = () => timeouts.filter((t) => t.fn.name === 'wobbleTick');
const out = { wobbleDelays: wobbles().map((t) => t.ms), ticksClosed: 0, ticksOpen: 0 };
const frame = body.children.find((c) => c.tagName === 'IFRAME');
out.frameSrc = frame ? frame.src : null;

// ---------- 開關視窗：手機抽屜、遮罩、縮小訊息 ----------
const btn = body.children.find((c) => c.tagName === 'BUTTON');
const shade = body.children.find((c) => c.tagName === 'DIV');
const isOpen = () => btn.attrs['aria-expanded'] === 'true';
const fire = (ev, arg) => (windowListeners[ev] || []).forEach((fn) => fn(arg));
const snap = () => ({
  open: isOpen(),
  frameHeight: frame.style.height, frameMaxHeight: frame.style.maxHeight,
  frameRadius: frame.style.borderRadius,
  frameWidth: frame.style.width, frameBottom: frame.style.bottom,
  frameRight: frame.style.right, frameLeft: frame.style.left,
  btnDisplay: btn.style.display,
  shadeDisplay: shade ? shade.style.display : null,
});
out.hasShade = !!shade;
window.csbot.open();
out.opened = snap();
// 同源但不是我們的 iframe（例如官網上別的 iframe）
fire('message', { source: { name: 'someone-else' }, origin: new URL(opts.src).origin, data: { type: 'csbot:minimize' } });
out.afterForeignSource = isOpen();
// 我們的 iframe 但來源不對（iframe 被導到別的網域）
fire('message', { source: frame.contentWindow, origin: 'https://evil.example', data: { type: 'csbot:minimize' } });
out.afterForeignOrigin = isOpen();
// 別的訊息種類
fire('message', { source: frame.contentWindow, origin: new URL(opts.src).origin, data: { type: 'something-else' } });
out.afterOtherType = isOpen();
// 真的縮小鍵
fire('message', { source: frame.contentWindow, origin: new URL(opts.src).origin, data: { type: 'csbot:minimize' } });
out.afterMinimize = snap();
// 點遮罩
window.csbot.open();
if (shade) (shade.listeners.click || []).forEach((fn) => fn());
out.afterShadeClick = snap();
// 開著的時候轉成桌機寬度
window.csbot.open();
window.innerWidth = opts.resizeTo || window.innerWidth;
fire('resize');
out.afterResize = snap();
window.csbot.close();

if (wobbles().length) {
  animations.length = 0;
  const seen = wobbles().length;
  wobbles()[0].fn();
  out.ticksClosed = animations.length;
  out.rescheduled = wobbles().length > seen;   // 晃完要排下一次
  out.nextDelay = wobbles()[wobbles().length - 1].ms;
  out.frames = animations.length ? animations[0].frames : null;
  out.maxDeg = animations.length ? animations[0].maxDeg : null;
  window.csbot.open();
  wobbles()[0].fn();
  out.ticksOpen = animations.length - out.ticksClosed;
  out.duration = animations.length ? animations[0].timing.duration : null;
}
process.stdout.write(JSON.stringify(out));
