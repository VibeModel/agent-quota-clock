// Exercise the actual page script with a small DOM adapter and offline API fixtures.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.join(__dirname, '../frontend', name), 'utf8');
const html = read('index.html');
const script = read('app.js');
const groups = ['codex', 'gemini', 'claude-gpt'];
const flush = () => new Promise(resolve => setImmediate(resolve));

function element() {
  const events = new Map();
  const children = new Map();
  return {
    style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {} },
    addEventListener(name, fn) { events.set(name, fn); },
    async emit(name, target = this) {
      assert.ok(events.has(name), 'missing event: ' + name);
      await events.get(name)({target, preventDefault() {}});
      await flush();
    },
    querySelector(key) {
      if (!children.has(key)) children.set(key, element());
      return children.get(key);
    },
    closest() { return this; },
    setAttribute() {},
    showModal() { this.open = true; },
    close() { this.open = false; },
  };
}

function page(storage = new Map()) {
  const byId = new Map(), fields = new Map();
  const id = key => byId.get(key);
  for (const [tag] of html.matchAll(/<[a-z][^>]*>/g)) {
    const el = element();
    el.hidden = /\shidden\b/.test(tag);
    el.open = /\sopen\b/.test(tag);
    for (const [, key, value] of tag.matchAll(/(id|data-[\w-]+)="([^"]+)"/g)) {
      if (key === 'id') {
        assert.ok(!byId.has(value), 'duplicate id ' + value);
        byId.set(value, el);
      } else {
        fields.set('[' + key + '="' + value + '"]', el);
        el.dataset[key.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase())] = value;
      }
    }
  }
  const select = selector => fields.get(selector.slice(selector.indexOf('[')));
  const field = (group, key) => select('[data-sub-' + key + '="' + group + '"]');
  const calls = [], copied = [], messages = [], prompts = [];
  const state = {confirm: false, reset: Date.now() + 180000, confidence: 'high', expired: false, agPoll: 60};
  const context = {
    document: {
      getElementById: id, querySelector: select, addEventListener() {},
      querySelectorAll: selector => selector.startsWith('#countToggle')
        ? [4, 8].map(n => select('[data-count="' + n + '"]'))
        : selector.split(',').map(select),
    },
    localStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v)},
    navigator: {clipboard: {writeText: async text => copied.push(text)}},
    location: {reload() { state.reloaded = true; }},
    confirm: text => { prompts.push(text); return state.confirm; },
    Notification: class {
      static permission = 'granted';
      constructor(title, options) { messages.push(options.tag); }
    },
    setInterval(fn, delay) {
      if (delay > 1000) { state.poll = fn; state.delay = delay; }
      return delay;
    },
    clearInterval() {}, setTimeout() {},
    async fetch(url, req) {
      calls.push({url, req});
      const ok = data => ({ok: true, status: 200, json: async () => data});
      if (url === '/api/pair') return ok({token: 'demo-session'});
      if (url.startsWith('/api/config')) return ok(JSON.parse(req.body));
      if (url.startsWith('/api/usage')) return ok({
        status: 'live', pollIntervalSeconds: url.includes('antigravity') ? state.agPoll : 30,
        fiveHour: {state: state.phase || 'active', resetsAtMs: state.reset, confidence: state.confidence},
        weekly: {}, enabled: true,
      });
      if (url.startsWith('/api/schedule')) {
        if (state.expired) return ok({status: 'expired', expiredAt: Math.floor(Date.now()/1000)-2, nodes: []});
        const n = Number(url.match(/count=(\d+)/)[1]);
        return ok({status:'live', nodes:Array.from({length:n}, (_, i) =>
          ({kind:i ? 'predicted' : 'actual', atMs:state.reset + i*18000000}))});
      }
      return ok({enabled: false, maxPerDay: 6, modelLabel: 'example-model'});
    },
  };
  context.window = context;
  vm.runInNewContext(script, context, {filename: 'app.js'});
  async function pair() {
    id('pairCode').value = '00000000';
    await id('pairForm').emit('submit');
    assert.equal(id('pairBox').open, false);
    assert.ok(state.poll, id('pairError').textContent);
  }
  async function manual(group) {
    const mode = field(group, 'mode');
    mode.value = 'manual';
    await mode.emit('change');
  }
  return {id, select, field, calls, copied, messages, prompts, state, pair, manual, storage};
}

test('pairing precedes all reads; refresh and logout use the session', async () => {
  const p = page();
  assert.equal(p.calls.length, 0);
  assert.equal(p.id('pairBox').open, true);
  await p.pair();
  await p.id('syncBtn').emit('click');
  await p.id('logout').emit('click');
  assert.equal(p.calls.filter(c => c.url.startsWith('/api/refresh')).length, 2);
  for (const {req} of p.calls.slice(1)) {
    assert.equal(req.headers.Authorization, 'Bearer demo-session');
    if (req.method === 'POST') assert.equal(req.body, '{}');
  }
  assert.ok(p.state.reloaded);
});

test('fold and independent manual controls persist without storing the session', async () => {
  const p = page();
  await p.pair();
  assert.equal(p.id('settingsFold').open, false);
  assert.equal(p.id('settingsSummary').textContent, '点击展开');
  p.id('settingsFold').open = true;
  await p.id('settingsFold').emit('toggle');
  assert.equal(p.id('settingsSummary').textContent, '点击收起');
  await p.manual('gemini');
  const before = p.calls.length;
  await p.field('gemini', 'now').emit('click');
  assert.equal(p.calls.length, before);
  assert.ok(![...p.storage.values()].join('').includes('demo-session'));
  const restored = page(p.storage);
  await restored.pair();
  for (const g of groups) {
    assert.equal(restored.field(g, 'manual').hidden, g !== 'gemini');
    assert.equal(restored.field(g, 'mode').value, g === 'gemini' ? 'manual' : 'auto');
  }
  assert.match(restored.id('overviewGrid').innerHTML, /MANUAL/);
});

test('manual Codex keeps AG schedules current; each copy uses its own group', async () => {
  const p = page();
  await p.pair();
  await p.manual('codex');
  assert.equal(p.state.delay, 60000);
  await p.id('countToggle').emit('click', p.select('[data-count="8"]'));
  for (const group of groups) {
    await p.select('[data-copy-schedule="' + group + '"]').emit('click');
  }
  assert.match(p.copied[0], /^Codex.*手动/);
  assert.match(p.copied[1], /^Gemini Models/);
  assert.match(p.copied[2], /^Claude and GPT models/);
  for (const text of p.copied) assert.match(text, /第8次/);
  p.field('gemini', 'poll').value = '45';
  await p.field('gemini', 'poll').emit('change');
  assert.equal(p.field('claude-gpt', 'poll').value, '45');
  assert.equal(p.state.delay, 45000);
});

test('declining confirmation blocks all heartbeat writes', async () => {
  const p = page();
  await p.pair();
  const before = p.calls.length;
  p.id('heartbeat').checked = true;
  await p.id('heartbeat').emit('change');
  for (const group of groups.slice(1)) {
    const hb = p.id('ag-hb-' + group);
    hb.checked = true;
    await p.id('settingsBody').emit('change', hb);
    assert.equal(hb.checked, false);
  }
  assert.equal(p.calls.length, before);
  assert.equal(p.prompts.length, 3);
  assert.match(p.prompts[1], /example-model/);
  p.state.confirm = true;
  const hb = p.id('ag-hb-gemini');
  hb.checked = true;
  await p.id('overviewGrid').emit('change', hb);
  assert.match(p.calls.at(-1).url, /heartbeat.*group=gemini/);
  assert.equal(JSON.parse(p.calls.at(-1).req.body).enabled, true);
});

test('AG alerts are per-group, deduplicated and reject low-confidence changes', async () => {
  const p = page();
  await p.pair();
  const toggle = p.field('gemini', 'notify');
  toggle.checked = true;
  await toggle.emit('change');
  const tick = async () => { p.state.poll(); await flush(); };
  await tick();
  await tick();
  assert.equal(p.messages.length, 1);
  p.state.confidence = 'low';
  p.state.reset += 18000000;
  await tick();
  assert.equal(p.messages.length, 1);
  p.state.confidence = 'high';
  p.state.phase = 'unstarted';
  await tick();
  assert.equal(p.messages.length, 1);
  p.state.phase = 'active';
  await tick();
  p.state.reset += 1000;
  await tick();
  assert.equal(p.messages.length, 2);
  assert.match(p.messages.at(-1), /^chg:ag:gemini:/);
  p.state.expired = true;
  await tick();
  assert.match(p.messages.at(-1), /^exp:ag:gemini:/);
  assert.ok(p.messages.every(tag => tag.includes('gemini')));
});
