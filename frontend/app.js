/* 订阅额度时钟前端：Codex + Antigravity 真实额度 + 未来窗口预测 */
(() => {
  'use strict';

  const PERIOD = 5 * 60 * 60 * 1000;
  const COLORS = ['#6fe5cb', '#a79bff', '#7dbaff', '#f8cc7f', '#f6949b', '#88c9ff', '#e0a6f0', '#9fd5a5'];
  const STORAGE_KEY = 'codex5hclock.v2';
  const LEGACY_KEY = 'codex5hclock.v1';
  const OPEN_KEY = 'codex5hclock.sources.v1';
  const $ = (id) => document.getElementById(id);
  const q = (root, key) => (root ? root.querySelector('[data-k="' + key + '"]') : null);
  const subField = (subId, attr) => document.querySelector('[data-sub-' + attr + '="' + subId + '"]');
  const pad = (n) => String(n).padStart(2, '0');
  const escapeHtml = (value) => String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
  const durationText = (seconds) => {
    if (!Number.isFinite(seconds)) return '—';
    const total = Math.abs(Math.floor(seconds));
    const days = Math.floor(total / 86400);
    const clock = pad(Math.floor((total % 86400) / 3600)) + ':' + pad(Math.floor((total % 3600) / 60)) + ':' + pad(total % 60);
    return days > 0 ? days + '天 ' + clock : clock;
  };

  const hm = (ms) => { const d = new Date(ms); return pad(d.getHours()) + ':' + pad(d.getMinutes()); };
  const hms = (ms) => { const d = new Date(ms); return hm(ms) + ':' + pad(d.getSeconds()); };
  const ymd = (ms) => { const d = new Date(ms); return (d.getMonth() + 1) + '月' + d.getDate() + '日'; };
  const rel = (ms) => {
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const target = new Date(new Date(ms).getFullYear(), new Date(ms).getMonth(), new Date(ms).getDate()).getTime();
    const days = Math.round((target - today) / 86400000);
    if (days === 0) return '今天';
    if (days === 1) return '明天';
    if (days === 2) return '后天';
    if (days === -1) return '昨天';
    return ymd(ms);
  };
  // rel() 在超过两天时会直接返回「11月2日」，避免出现「11月2日 11月2日」。
  const whenText = (ms) => (rel(ms).includes('月') ? rel(ms) + ' ' + hm(ms) : rel(ms) + ' ' + ymd(ms) + ' ' + hm(ms));
  const localField = (ms) => {
    const d = new Date(ms);
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + 'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  };
  const readField = (value) => {
    if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(value)) return null;
    const [date, time] = value.split('T');
    const [y, m, d] = date.split('-').map(Number);
    const [hh, mm] = time.split(':').map(Number);
    const result = new Date(y, m - 1, d, hh, mm);
    const ok = result.getFullYear() === y && result.getMonth() === m - 1 && result.getDate() === d
      && result.getHours() === hh && result.getMinutes() === mm;
    return ok ? result.getTime() : null;
  };

  const WINDOW_STATE_TEXT = {
    active: '窗口进行中',
    expired: '窗口已到期',
    unstarted: '未确认启动',
    exhausted: '额度耗尽',
    unknown: '状态未知',
  };

  const RESET_STATUS_TEXT = {
    available: '可用',
    redeeming: '兑换中',
    redeemed: '已使用',
    unknown: '状态未知',
  };

  // 时钟区按订阅折叠展示：Codex 与 Antigravity 两组共用同一套面板结构。
  const SOURCES = [
    { id: 'codex', label: 'Codex', sub: 'codex app-server' },
    { id: 'gemini', label: 'Gemini Models', sub: 'Antigravity · agy' },
    { id: 'claude-gpt', label: 'Claude and GPT models', sub: 'Antigravity · agy' },
  ];
  const SUB_IDS = SOURCES.map((src) => src.id);
  const subLabel = (subId) => {
    const src = SOURCES.find((item) => item.id === subId);
    return src ? src.label : subId;
  };

  const state = {
    mode: 'auto',
    count: 4,
    notify: false,
    pollSec: 30,
    agPollSec: 60,
    usage: null,
    schedule: null,
    backendUp: false,
    busy: false,
    manual: { basis: 'start', anchorMs: null },
    lastConfirmedReset: null,
    seenNotify: new Set(),
    hb: null,
    ag: {},
    agOrder: [
      { id: 'gemini', label: 'Gemini Models' },
      { id: 'claude-gpt', label: 'Claude and GPT models' },
    ],
    agPrefs: {
      gemini: { mode: 'auto', basis: 'start', anchorMs: null, notify: false },
      'claude-gpt': { mode: 'auto', basis: 'start', anchorMs: null, notify: false },
    },
    overviewKey: '',
    open: { codex: true, gemini: false, 'claude-gpt': false },
    roots: {},
    clocksKeys: {},
  };

  /* ---------- 本地存储 ---------- */
  function loadSettings() {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null'); } catch (e) { saved = null; }
    if (saved && typeof saved === 'object') {
      if (saved.mode === 'manual' || saved.mode === 'auto') state.mode = saved.mode;
      if (saved.count === 4 || saved.count === 8) state.count = saved.count;
      state.notify = Boolean(saved.notify);
      if (Number.isFinite(saved.pollSec)) state.pollSec = saved.pollSec;
      if (saved.manual && Number.isFinite(saved.manual.anchorMs)) {
        state.manual = { basis: saved.manual.basis === 'reset' ? 'reset' : 'start', anchorMs: saved.manual.anchorMs };
      }
      if (saved.agPrefs && typeof saved.agPrefs === 'object') {
        for (const gid of ['gemini', 'claude-gpt']) {
          const raw = saved.agPrefs[gid];
          if (!raw || typeof raw !== 'object') continue;
          const pref = state.agPrefs[gid];
          if (raw.mode === 'manual' || raw.mode === 'auto') pref.mode = raw.mode;
          if (raw.basis === 'reset' || raw.basis === 'start') pref.basis = raw.basis;
          if (Number.isFinite(raw.anchorMs)) pref.anchorMs = raw.anchorMs;
          pref.notify = Boolean(raw.notify);
        }
      }
    }
    if (!Number.isFinite(state.manual.anchorMs)) {
      let legacy = null;
      try { legacy = JSON.parse(localStorage.getItem(LEGACY_KEY) || 'null'); } catch (e) { legacy = null; }
      if (legacy && Number.isFinite(legacy.anchorMs) && legacy.anchorMs > 0) {
        state.manual = { basis: legacy.basis === 'reset' ? 'reset' : 'start', anchorMs: legacy.anchorMs };
      }
    }
  }

  function saveSettings() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({
        mode: state.mode, count: state.count, notify: state.notify, pollSec: state.pollSec, manual: state.manual, agPrefs: state.agPrefs,
      }));
    } catch (e) { /* 忽略隐私模式下的写入失败 */ }
  }

  function loadOpenState() {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(OPEN_KEY) || 'null'); } catch (e) { saved = null; }
    if (saved && typeof saved === 'object') {
      for (const src of SOURCES) {
        if (typeof saved[src.id] === 'boolean') state.open[src.id] = saved[src.id];
      }
    }
  }

  function saveOpenState() {
    try { localStorage.setItem(OPEN_KEY, JSON.stringify(state.open)); } catch (e) { /* 忽略写入失败 */ }
  }

  /* ---------- 预测 ---------- */
  function manualNodes(now, basis, anchorMs) {
    if (!Number.isFinite(anchorMs)) return null;
    let base = anchorMs + (basis === 'start' ? PERIOD : 0);
    if (base <= now) {
      // 手动模式是用户声明的周期假设：已过的时间顺延到下一个周期。
      base += Math.ceil((now - base + 1) / PERIOD) * PERIOD;
    }
    const nodes = [];
    for (let i = 0; i < state.count; i += 1) nodes.push({ atMs: base + i * PERIOD, kind: 'manual', confirmed: false });
    return { status: 'manual', nodes, baseMs: base, source: 'manual' };
  }

  function manualSchedule(now) {
    return manualNodes(now, state.manual.basis, state.manual.anchorMs) || { status: 'demo', nodes: [], baseMs: null, source: 'manual' };
  }

  function scheduleBase(payload, nodes) {
    if (nodes.length) return nodes[0].atMs;
    // Expired windows have no future nodes. The API still provides epoch seconds.
    const expired = payload?.expiredAt ?? payload?.actualResetsAt;
    return payload?.status === 'expired' && Number.isFinite(expired) ? expired * 1000 : null;
  }

  function applyServerSchedule(payload) {
    if (!payload || !Array.isArray(payload.nodes)) return;
    const nodes = payload.nodes.map((node) => ({
      atMs: Number(node.atMs), kind: node.kind || 'predicted', confirmed: Boolean(node.confirmed),
    })).filter((node) => Number.isFinite(node.atMs));
    state.schedule = {
      status: payload.status,
      nodes,
      baseMs: scheduleBase(payload, nodes),
      message: payload.message || null,
      source: 'app-server',
    };
  }

  function currentSchedule(now) {
    if (state.mode === 'manual') return manualSchedule(now);
    return state.schedule || { status: 'unavailable', nodes: [], baseMs: null, source: 'app-server' };
  }

  function agPref(gid) {
    if (!state.agPrefs[gid]) state.agPrefs[gid] = { mode: 'auto', basis: 'start', anchorMs: null, notify: false };
    return state.agPrefs[gid];
  }

  function agScheduleNow(gid, now) {
    const pref = agPref(gid);
    if (pref.mode === 'manual') {
      return manualNodes(now, pref.basis, pref.anchorMs) || { status: 'manual', nodes: [], baseMs: null, source: 'manual' };
    }
    const raw = agSlot(gid).schedule;
    const nodes = raw && Array.isArray(raw.nodes)
      ? raw.nodes.map((node) => ({ atMs: Number(node.atMs), kind: node.kind || 'predicted', confirmed: Boolean(node.confirmed) }))
        .filter((node) => Number.isFinite(node.atMs))
      : [];
    return {
      status: raw ? raw.status : 'unavailable',
      nodes,
      baseMs: scheduleBase(raw, nodes),
      message: raw ? raw.message || null : null,
      source: 'antigravity',
    };
  }

  function notifyEnabledFor(subId) {
    if (subId === 'codex') return Boolean(state.notify);
    return Boolean(agPref(subId).notify);
  }

  function scheduleLineHtml(sched) {
    const source = sched || {};
    const nodes = (source.nodes || []).map((node) => ({ atMs: Number(node.atMs), kind: node.kind }))
      .filter((node) => Number.isFinite(node.atMs)).slice(0, 3);
    if (!nodes.length) return '<div class="ov-sched">5H 日程：暂无（' + escapeHtml(source.status || 'unknown') + '）</div>';
    const times = nodes.map((node) => rel(node.atMs) + ' ' + hm(node.atMs)).join(' → ');
    return '<div class="ov-sched" title="预测假设：到期后立即发一次请求启动下一轮窗口">5H 日程' + (source.status === 'manual' ? '（手动）' : '') + '：' + escapeHtml(times) + '</div>';
  }

  function resetClocks() {
    state.clocksKeys = {};
  }

  /* ---------- 状态徽章 ---------- */
  function badgeInfo() {
    if (state.mode === 'manual') return { text: 'MANUAL · 手动', cls: 'badge-manual' };
    if (!state.usage) return { text: 'OFFLINE · 未连接', cls: 'badge-offline' };
    const usage = state.usage;
    if (!state.backendUp) return { text: 'STALE · 已离线', cls: 'badge-stale' };
    if (usage.status === 'stale') return { text: 'STALE · 已过期', cls: 'badge-stale' };
    if (usage.status === 'unavailable') return { text: 'UNAVAILABLE · 无数据', cls: 'badge-offline' };
    const five = usage.fiveHour || {};
    if (five.state === 'unstarted' || (five.state === 'active' && five.confidence === 'low')) {
      return { text: 'PREDICTED · 预测', cls: 'badge-predicted' };
    }
    return { text: 'LIVE · 实时', cls: 'badge-live' };
  }

  /* ---------- 折叠面板结构 ---------- */
  function quotaRowHtml(prefix, color, label) {
    return '<div class="quota-row">'
      + '<div class="quota-head"><span class="quota-label"><i class="dot" style="background:' + color + '"></i>' + label + ' 剩余</span>'
      + '<span class="quota-value"><b data-k="remain' + prefix + '">—</b><small data-k="used' + prefix + '"></small></span></div>'
      + '<div class="quota-bar"><div data-k="bar' + prefix + '" style="background:' + color + '"></div></div>'
      + (prefix === '7d' ? '<div class="quota-countdown"><span>距离下次 7D 刷新</span><strong data-k="countdown7d">—</strong></div>' : '')
      + '<div class="quota-meta"><span data-k="reset' + prefix + '">下次刷新 —</span><span data-k="state' + prefix + '">—</span></div>'
      + '</div>';
  }

  function sourcePanelHtml(src) {
    const resetPanel = src.id === 'codex'
      ? '<section class="panel reset-panel" data-k="resetPanel" hidden>'
        + '<div class="panel-heading"><h2>重置卡剩余期限</h2><span class="reset-count" data-k="resetCount">—</span></div>'
        + '<div class="reset-list" data-k="resetList"></div><p class="reset-foot" data-k="resetFoot"></p></section>'
      : '';
    return '<details class="source" data-source="' + src.id + '">'
      + '<summary class="source-summary">'
        + '<span class="source-caret" aria-hidden="true"></span>'
        + '<span class="source-id"><span class="source-name">' + escapeHtml(src.label) + '</span>'
        + '<span class="source-sub">' + escapeHtml(src.sub) + '</span></span>'
        + '<span class="mode-badge source-badge" data-k="badge">—</span>'
        + '<span class="source-facts"><span data-k="factRemain">5H 剩余 —</span>'
        + '<span data-k="factNext">下次刷新 —</span>'
        + '<span class="source-count" data-k="factCount">--:--:--</span></span>'
      + '</summary>'
      + '<div class="source-body"><div class="layout">'
        + '<section class="panel dial-panel">'
          + '<div class="panel-heading"><h2>24 小时时钟</h2><small data-k="localTime">--:--:--</small></div>'
          + '<div class="dial-wrap"><svg data-k="dial" viewBox="0 0 380 380" role="img" aria-label="24 小时表盘，显示当前时间与未来刷新时间"></svg></div>'
          + '<div class="dial-legend"><span><i class="dot" style="background:#f8cc7f"></i>当前时间</span>'
          + '<span><i class="dot" style="background:#6fe5cb"></i>下次刷新</span>'
          + '<span><i class="dot" style="background:#a79bff"></i>后续节点</span></div>'
          + '<p class="dial-hint">以 00:00 为正上方，每格 1 小时。<br>彩色序号对应右侧刷新钟表。</p>'
        + '</section>'
        + '<div class="right">'
          + '<section class="panel count-panel">'
            + '<div class="count-head"><span>距离下次 5H 刷新</span><strong data-k="countState">—</strong></div>'
            + '<div class="count" data-k="countdown" aria-live="off">--:--:--</div>'
            + '<div class="next-text" data-k="nextText">正在读取…</div>'
            + '<div class="progress"><div data-k="progressBar"></div></div>'
            + '<div class="bar-meta"><span data-k="windowStart">区间开始 —</span><span data-k="windowEnd">结束 —</span></div>'
            + '<div class="notice" data-k="notice" hidden></div>'
          + '</section>'
          + resetPanel
          + '<section class="panel quota-panel">'
            + '<div class="panel-heading"><h2>额度状态</h2><span class="plan-tag" data-k="planTag">未连接</span></div>'
            + quotaRowHtml('5h', '#6fe5cb', '5H')
            + quotaRowHtml('7d', '#7dbaff', '7D')
            + '<div class="quota-foot"><span data-k="lastSync">最近同步 —</span><span data-k="quotaError"></span></div>'
          + '</section>'
          + '<section class="panel events-panel">'
            + '<div class="events-head"><h2>未来刷新钟表</h2></div>'
            + '<div class="clock-grid" data-k="clockGrid"></div>'
          + '</section>'
        + '</div>'
      + '</div></div>'
    + '</details>';
  }

  function buildSources() {
    const list = $('sourceList');
    if (!list) return;
    list.innerHTML = SOURCES.map(sourcePanelHtml).join('');
    for (const src of SOURCES) {
      const root = list.querySelector('[data-source="' + src.id + '"]');
      if (!root) continue;
      root.open = Boolean(state.open[src.id]);
      root.addEventListener('toggle', () => {
        state.open[src.id] = root.open;
        saveOpenState();
        if (root.open) render();
      });
      state.roots[src.id] = root;
    }
  }

  /* ---------- 绘制 ---------- */
  function frame(ms, accent) {
    const d = new Date(ms);
    let ticks = '';
    for (let i = 0; i < 12; i += 1) {
      const angle = (i / 12) * 2 * Math.PI - Math.PI / 2;
      const r1 = i % 3 === 0 ? 30 : 33;
      const r2 = 36;
      ticks += '<line x1="' + (40 + Math.cos(angle) * r1).toFixed(2) + '" y1="' + (40 + Math.sin(angle) * r1).toFixed(2)
        + '" x2="' + (40 + Math.cos(angle) * r2).toFixed(2) + '" y2="' + (40 + Math.sin(angle) * r2).toFixed(2)
        + '" stroke="' + (i % 3 === 0 ? '#72859d' : '#3d5268') + '" stroke-width="' + (i % 3 === 0 ? 1.8 : 1) + '" stroke-linecap="round"/>';
    }
    const minutes = d.getMinutes();
    const hours = d.getHours() % 12;
    const a1 = (hours + minutes / 60) * 30;
    const a2 = minutes * 6;
    return '<svg viewBox="0 0 80 80" role="img" aria-label="' + hm(ms) + ' 的模拟钟面">'
      + '<circle cx="40" cy="40" r="39" fill="#0a1628" stroke="#3a5365" stroke-width="1.2"/>'
      + '<circle cx="40" cy="40" r="27.5" fill="none" stroke="#253950" stroke-width=".8"/>' + ticks
      + '<g transform="rotate(' + a1 + ' 40 40)"><line x1="40" y1="42" x2="40" y2="21" stroke="#edf5ff" stroke-width="3.1" stroke-linecap="round"/></g>'
      + '<g transform="rotate(' + a2 + ' 40 40)"><line x1="40" y1="44" x2="40" y2="12" stroke="' + accent + '" stroke-width="2.2" stroke-linecap="round"/></g>'
      + '<circle cx="40" cy="40" r="3" fill="' + accent + '"/><circle cx="40" cy="40" r="1.1" fill="#0b1423"/></svg>';
  }

  function renderDial(root, now, nodes) {
    const target = q(root, 'dial');
    if (!target) return;
    const cx = 190;
    const cy = 190;
    const angleOf = (ms) => {
      const d = new Date(ms);
      return ((d.getHours() + d.getMinutes() / 60 + d.getSeconds() / 3600) / 24) * 2 * Math.PI - Math.PI / 2;
    };
    let svg = '<defs><radialGradient id="innerShade"><stop stop-color="#182b3e"/><stop offset="1" stop-color="#0e1c2d"/></radialGradient></defs>'
      + '<circle cx="190" cy="190" r="169" fill="#0d1929" stroke="#304357" stroke-width="1.4"/>'
      + '<circle cx="190" cy="190" r="145" fill="url(#innerShade)" stroke="#263d4f" stroke-width="1"/>'
      + '<circle cx="190" cy="190" r="120" fill="none" stroke="#294155" stroke-width="1" stroke-dasharray="2 7"/>';
    for (let h = 0; h < 24; h += 1) {
      const angle = (h / 24) * 2 * Math.PI - Math.PI / 2;
      const big = h % 6 === 0;
      const r1 = big ? 151 : 157;
      svg += '<line x1="' + (cx + Math.cos(angle) * r1).toFixed(2) + '" y1="' + (cy + Math.sin(angle) * r1).toFixed(2)
        + '" x2="' + (cx + Math.cos(angle) * 164).toFixed(2) + '" y2="' + (cy + Math.sin(angle) * 164).toFixed(2)
        + '" stroke="' + (big ? '#8aacc0' : '#456074') + '" stroke-width="' + (big ? 2.8 : 1.7) + '" stroke-linecap="round"/>';
      if (h % 3 === 0) {
        svg += '<text x="' + (cx + Math.cos(angle) * 137).toFixed(1) + '" y="' + (cy + Math.sin(angle) * 137 + 4).toFixed(1)
          + '" fill="' + (big ? '#b5cee0' : '#6f8ba3') + '" font-size="' + (big ? 13 : 11) + '" font-weight="600" text-anchor="middle">' + pad(h) + '</text>';
      }
    }
    nodes.slice(0, 4).forEach((node, index) => {
      const angle = angleOf(node.atMs);
      const x = cx + Math.cos(angle) * 111;
      const y = cy + Math.sin(angle) * 111;
      const color = COLORS[index];
      const opacity = node.kind === 'actual' ? '1' : '.82';
      svg += '<circle cx="' + x.toFixed(1) + '" cy="' + y.toFixed(1) + '" r="14.3" fill="' + color + '" opacity=".14"/>'
        + '<circle cx="' + x.toFixed(1) + '" cy="' + y.toFixed(1) + '" r="10.6" fill="' + color + '" stroke="#0e1a2a" stroke-width="1.6" opacity="' + opacity + '"/>'
        + '<text x="' + x.toFixed(1) + '" y="' + (y + 4).toFixed(1) + '" fill="#0c1828" font-size="11" font-weight="800" text-anchor="middle">' + (index + 1) + '</text>';
    });
    const handAngle = angleOf(now);
    svg += '<line x1="' + cx + '" y1="' + cy + '" x2="' + (cx + Math.cos(handAngle) * 98).toFixed(2) + '" y2="' + (cy + Math.sin(handAngle) * 98).toFixed(2)
      + '" stroke="#f8cc7f" stroke-width="2.2" stroke-linecap="round"/><circle cx="' + cx + '" cy="' + cy + '" r="5" fill="#f8cc7f"/><circle cx="' + cx + '" cy="' + cy + '" r="2" fill="#132234"/>';
    svg += '<text x="190" y="169" font-size="11" fill="#98b4c5" text-anchor="middle">现在</text>'
      + '<text x="190" y="195" font-size="23" font-weight="750" letter-spacing="-.5" fill="#e8f5ff" text-anchor="middle">' + hms(now) + '</text>'
      + '<text x="190" y="216" font-size="10.5" fill="#7896ad" text-anchor="middle">24 小时制</text>';
    target.innerHTML = svg;
  }

  const KIND_TEXT = { actual: '实际', predicted: '预测', estimated: '估算', manual: '手动' };
  const KIND_CLASS = { actual: 'kind-actual', predicted: 'kind-predicted', estimated: 'kind-estimated', manual: 'kind-manual' };

  function renderClocks(root, id, nodes) {
    const grid = q(root, 'clockGrid');
    if (!grid) return;
    if (!nodes.length) {
      grid.innerHTML = '<article class="clock-card"><div class="clock-details"><div class="clock-label">等待校准</div>'
        + '<div class="clock-time">--:--</div><div class="clock-date">暂无真实刷新时间</div></div></article>';
      state.clocksKeys[id] = '';
      return;
    }
    const key = nodes.map((n) => n.atMs + n.kind).join(',');
    if (key === state.clocksKeys[id]) return;
    state.clocksKeys[id] = key;
    grid.innerHTML = nodes.map((node, index) => (
      '<article class="clock-card"><div class="clock-face">' + frame(node.atMs, COLORS[index % COLORS.length]) + '</div>'
      + '<div class="clock-details"><div class="clock-label"><i class="marker" style="background:' + COLORS[index % COLORS.length] + '"></i>'
      + '第 ' + (index + 1) + ' 次刷新 <span class="clock-kind ' + (KIND_CLASS[node.kind] || '') + '">' + (KIND_TEXT[node.kind] || '预测') + '</span></div>'
      + '<div class="clock-time">' + hm(node.atMs) + '</div>'
      + '<div class="clock-date">' + rel(node.atMs) + ' · ' + ymd(node.atMs) + '</div></div></article>'
    )).join('');
  }

  function renderCountdown(root, now, sched, view) {
    const countdown = q(root, 'countdown');
    const notice = q(root, 'notice');
    if (!countdown || !notice) return;
    const base = sched.baseMs;

    if (sched.status === 'expired') {
      countdown.classList.add('is-idle');
      countdown.textContent = '窗口已到期';
      q(root, 'nextText').textContent = '下一轮窗口尚未确认启动 · 未来刷新时间等待校准';
      q(root, 'countState').textContent = '等待校准';
      notice.hidden = false;
      notice.innerHTML = '<strong>当前窗口已到期</strong>下一轮窗口尚未确认启动。<br>未来刷新时间等待服务端校准，本地不会自动加 5 小时冒充实时状态。';
      q(root, 'progressBar').style.width = '100%';
      q(root, 'windowStart').textContent = '上一个窗口已结束';
      q(root, 'windowEnd').textContent = '结束 ' + rel(base) + ' ' + hm(base);
      return;
    }

    notice.hidden = true;
    if (!Number.isFinite(base)) {
      countdown.classList.add('is-idle');
      countdown.textContent = '—';
      q(root, 'countState').textContent = view && view.enabled === false ? '已关闭' : '无数据';
      q(root, 'nextText').textContent = sched.status === 'demo'
        ? '可切换到手动模式指定时间基准'
        : sched.status === 'unavailable'
          ? '服务端未给出重置时间（窗口尚未启动）'
          : '尚未获取到真实刷新时间';
      q(root, 'progressBar').style.width = '0%';
      q(root, 'windowStart').textContent = '区间开始 —';
      q(root, 'windowEnd').textContent = '结束 —';
      return;
    }

    countdown.classList.remove('is-idle');
    const remain = Math.max(0, Math.floor((base - now) / 1000));
    countdown.textContent = pad(Math.floor(remain / 3600)) + ':' + pad(Math.floor((remain % 3600) / 60)) + ':' + pad(remain % 60);

    const isManual = sched.status === 'manual';
    const unconfirmed = sched.status === 'unconfirmed';
    q(root, 'countState').textContent = isManual ? '手动基准' : unconfirmed ? '预测倒计时' : '实时倒计时';
    q(root, 'nextText').textContent = rel(base) + ' ' + ymd(base) + ' · ' + hm(base)
      + (isManual ? ' 刷新（手动预测）' : unconfirmed ? ' 刷新（尚未确认锚定）' : ' 刷新（服务端实际）');

    const previous = base - PERIOD;
    const percent = Math.min(100, Math.max(0, ((now - previous) / PERIOD) * 100));
    q(root, 'progressBar').style.width = percent.toFixed(3) + '%';
    q(root, 'windowStart').textContent = rel(previous) + ' ' + hm(previous);
    q(root, 'windowEnd').textContent = rel(base) + ' ' + hm(base);
  }

  function renderQuota(root, view) {
    const usage = view.usage;
    // 断线时保留最后一次有效数据，只是标记为过期，而不是清空面板。
    const online = Boolean(usage);
    const five = online ? usage.fiveHour || {} : {};
    const weekly = online ? usage.weekly || {} : {};
    const stale = online && view.stale;

    const fill = (prefix, window) => {
      const remain = window.remainingPercent;
      const used = window.usedPercent;
      q(root, 'remain' + prefix).textContent = Number.isFinite(remain) ? Math.round(remain) + '%' : '—';
      q(root, 'used' + prefix).textContent = Number.isFinite(used) ? '已用 ' + Math.round(used) + '%' : '';
      q(root, 'bar' + prefix).style.width = Number.isFinite(remain) ? Math.max(0, Math.min(100, remain)) + '%' : '0%';
      const resetMs = window.resetsAtMs;
      q(root, 'reset' + prefix).textContent = Number.isFinite(resetMs) ? '下次刷新 ' + whenText(resetMs) : '下次刷新 —';
      const stateText = WINDOW_STATE_TEXT[window.state] || '—';
      const confidence = window.confidence === 'low' ? '（低置信）' : '';
      const stateEl = q(root, 'state' + prefix);
      stateEl.textContent = Number.isFinite(remain) ? stateText + confidence : (window.evidence || '—');
      stateEl.title = window.evidence || '';
    };

    fill('5h', five);
    fill('7d', weekly);

    const planTag = q(root, 'planTag');
    if (planTag) {
      const name = view.label + (view.planText ? ' ' + view.planText : '');
      if (!online || usage.status === 'unavailable') {
        planTag.textContent = view.manual ? '手动模式' : (view.enabled === false ? '已关闭' : '未连接');
      } else if (stale) {
        planTag.textContent = name + ' · 已过期';
      } else {
        planTag.textContent = name + ' · 已连接';
      }
    }

    const observed = online ? usage.observedAtMs : null;
    const lastSync = q(root, 'lastSync');
    if (lastSync) {
      if (Number.isFinite(observed)) {
        const age = Math.round((Date.now() - observed) / 1000);
        const ageText = stale ? '（已过期 ' + (age >= 60 ? Math.round(age / 60) + ' 分钟' : age + ' 秒') + '）' : '';
        lastSync.textContent = '最近同步 ' + hms(observed) + ageText;
      } else {
        lastSync.textContent = '最近同步 —';
      }
    }

    const error = (online && usage.error ? usage.error.message : '') || (view.error || '');
    const errorEl = q(root, 'quotaError');
    if (errorEl) {
      errorEl.textContent = error;
      errorEl.className = error ? 'err' : '';
    }
  }

  function renderWeeklyCountdown(root, now, weekly) {
    const el = q(root, 'countdown7d');
    if (!el) return;
    const resetMs = weekly ? weekly.resetsAtMs : null;
    if (!Number.isFinite(resetMs)) {
      el.textContent = '—';
      el.classList.add('is-idle');
      el.title = '';
      return;
    }
    const remain = Math.floor((resetMs - now) / 1000);
    if (remain <= 0) {
      el.textContent = '等待刷新…';
      el.classList.add('is-idle');
      el.title = '重置时间已过，等待服务端读取更新';
      return;
    }
    const days = Math.floor(remain / 86400);
    const clock = pad(Math.floor((remain % 86400) / 3600)) + ':' + pad(Math.floor((remain % 3600) / 60)) + ':' + pad(remain % 60);
    el.textContent = days > 0 ? days + '天 ' + clock : clock;
    el.classList.remove('is-idle');
    el.title = '下次刷新 ' + whenText(resetMs);
  }

  /* ---------- Codex 重置卡 ---------- */
  function resetCreditsData() {
    return state.mode === 'auto' && state.usage ? state.usage.resetCredits : null;
  }

  function renderResetBadge() {
    const badge = $('resetBadge');
    if (!badge) return;
    const data = resetCreditsData();
    const count = data && Number.isFinite(data.availableCount) ? data.availableCount : 0;
    if (!data || count <= 0) {
      badge.hidden = true;
      return;
    }
    const cards = Array.isArray(data.credits) ? data.credits : [];
    let urgent = false;
    let soonest = Infinity;
    for (const card of cards) {
      const remain = Number.isFinite(card.remainingSeconds) ? card.remainingSeconds : null;
      if (remain === null) continue;
      if (remain <= 24 * 3600) urgent = true;
      soonest = Math.min(soonest, remain);
    }
    badge.hidden = false;
    badge.textContent = '重置卡 ' + count + ' 张 · '
      + (soonest === Infinity ? '有效期未知' : (soonest < 0 ? '已过期' : durationText(soonest)));
    badge.className = 'mode-badge ' + (urgent || soonest < 0 ? 'badge-stale' : 'badge-ghost');
  }

  function renderResetPanel(root) {
    const panel = q(root, 'resetPanel');
    if (!panel) return;
    const data = resetCreditsData();
    const count = data && Number.isFinite(data.availableCount) ? data.availableCount : 0;
    // 没有重置卡时完全隐藏，不打扰正常窗口视图。
    if (!data || count <= 0) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    q(root, 'resetCount').textContent = count + ' 张可用';

    const cards = Array.isArray(data.credits) ? data.credits : [];
    let urgent = false;
    q(root, 'resetList').innerHTML = cards.map((card, index) => {
      const expires = Number.isFinite(card.expiresAtMs) ? card.expiresAtMs : null;
      const remain = Number.isFinite(card.remainingSeconds) ? card.remainingSeconds : null;
      const soon = remain !== null && remain <= 24 * 3600;
      if (soon) urgent = true;
      const timeText = expires === null ? '长期有效' : (remain < 0 ? '已过期' : durationText(remain));
      const title = card.title || ('重置卡 ' + (index + 1));
      const bits = [RESET_STATUS_TEXT[card.status] || '状态未知'];
      if (expires !== null) bits.push('到期 ' + whenText(expires));
      if (card.description) bits.push(card.description);
      return '<div class="reset-item' + (soon ? ' is-urgent' : '') + '">'
        + '<div class="reset-item-main"><div class="reset-item-title">' + escapeHtml(title) + '</div>'
        + '<div class="reset-item-meta">' + escapeHtml(bits.join(' · ')) + '</div></div>'
        + '<div class="reset-item-time">' + escapeHtml(timeText)
        + '<small>' + (expires === null ? '有效期未知' : (remain < 0 ? '等待服务端更新' : '剩余有效期')) + '</small></div></div>';
    }).join('');

    const notes = [];
    if (data.detailsAvailable === false) notes.push('服务端只给出可用张数，未提供有效期详情；本页不会猜测到期时间。');
    else if (data.listTruncated) notes.push('服务端仅返回部分卡片详情，其余卡片的有效期未知。');
    if (data.expiresUnknownCount > 0) notes.push('其中 ' + data.expiresUnknownCount + ' 张未给出到期时间。');
    if (!notes.length) notes.push('到期时间来自 Codex 只读额度接口；过期后请以服务端最新结果为准。');
    q(root, 'resetFoot').textContent = notes.join(' ');
    panel.classList.toggle('is-urgent', urgent);
  }

  function checkResetCreditNotifications(data) {
    if (!state.notify || !data || !Array.isArray(data.credits)) return;
    data.credits.forEach((card, index) => {
      const remain = Number.isFinite(card.remainingSeconds) ? card.remainingSeconds : null;
      if (remain === null || remain <= 0) return;
      const id = [card.expiresAtMs, card.grantedAtMs, index].join('-');
      const name = '重置卡 ' + (index + 1);
      if (remain <= 24 * 3600) {
        pushNotification('rc24:' + id, 'Codex 重置卡即将过期', name + '将在 ' + durationText(remain) + ' 后过期，请及时使用。');
      }
      if (remain <= 3600) {
        pushNotification('rc1h:' + id, 'Codex 重置卡 1 小时内过期', name + '仅剩 ' + durationText(remain) + '，错过就会失效。');
      }
    });
  }

  function renderConnection() {
    const chip = $('connChip');
    const text = $('connText');
    chip.classList.remove('is-offline', 'is-warn');
    if (state.mode === 'manual') {
      text.textContent = 'Codex 手动模式';
      chip.classList.add('is-warn');
    } else if (!state.backendUp) {
      text.textContent = '本地服务未连接';
      chip.classList.add('is-offline');
    } else if (state.usage && state.usage.status === 'stale') {
      text.textContent = 'Codex 额度数据已过期';
      chip.classList.add('is-warn');
    } else if (state.usage && state.usage.status === 'unavailable') {
      text.textContent = '无法读取 Codex 额度';
      chip.classList.add('is-offline');
    } else {
      text.textContent = '已连接 · Codex + Antigravity 只读';
    }
  }

  /* ---------- 全局额度卡片（Codex + Antigravity） ---------- */
  function agSlot(id) {
    if (!state.ag[id]) state.ag[id] = { usage: null, schedule: null, hb: null, error: null };
    return state.ag[id];
  }

  const pctText = (value) => (Number.isFinite(value) ? Math.round(value) + '%' : '—');

  function windowRowHtml(label, color, window) {
    const data = window || {};
    const remain = data.remainingPercent;
    const used = data.usedPercent;
    const resetMs = data.resetsAtMs;
    const width = Number.isFinite(remain) ? Math.max(0, Math.min(100, remain)) : 0;
    const stateText = Number.isFinite(remain)
      ? (WINDOW_STATE_TEXT[data.state] || '—') + (data.confidence === 'low' ? '（低置信）' : '')
      : (data.evidence || '—');
    const resetText = Number.isFinite(resetMs) ? '重置 ' + whenText(resetMs) : '重置 —';
    return '<div class="ov-row">'
      + '<div class="ov-row-head"><span class="ov-label"><i class="dot" style="background:' + color + '"></i>' + label + ' 剩余</span>'
      + '<span class="ov-value"><b>' + pctText(remain) + '</b><small>' + (Number.isFinite(used) ? '已用 ' + Math.round(used) + '%' : '') + '</small></span></div>'
      + '<div class="quota-bar"><div style="width:' + width.toFixed(1) + '%;background:' + color + '"></div></div>'
      + '<div class="ov-row-meta"><span>' + escapeHtml(resetText) + '</span><span title="' + escapeHtml(data.evidence || '') + '">' + escapeHtml(stateText) + '</span></div>'
      + '</div>';
  }

  function usageBadge(usage, enabled, backendUp) {
    if (enabled === false || (usage && usage.error && usage.error.code === 'disabled')) return { text: '已关闭', cls: 'badge-offline' };
    if (!usage) return { text: '未连接', cls: 'badge-offline' };
    if (backendUp === false) return { text: '离线', cls: 'badge-offline' };
    if (usage.status === 'live') return { text: 'LIVE', cls: 'badge-live' };
    if (usage.status === 'stale') return { text: 'STALE', cls: 'badge-stale' };
    if (usage.status === 'unavailable') return { text: '无数据', cls: 'badge-offline' };
    return { text: String(usage.status || '未知'), cls: 'badge-ghost' };
  }

  function observedText(usage, stale) {
    const observed = usage && usage.observedAtMs;
    if (!Number.isFinite(observed)) return '最近同步 —';
    const age = Math.round((Date.now() - observed) / 1000);
    const ageText = stale ? '（已过期 ' + (age >= 60 ? Math.round(age / 60) + ' 分钟' : Math.max(0, age) + ' 秒') + '）' : '';
    return '最近同步 ' + hms(observed) + ageText;
  }

  function codexHeartbeatText(hb) {
    if (!hb) return '心跳：未连接';
    if (!hb.enabled) return '心跳：未开启';
    if (hb.fusedReason) return '心跳：已熔断 · ' + hb.fusedReason;
    return '心跳：' + (hb.phaseText || hb.phase || '—') + ' · 今日 ' + (hb.todayCount || 0) + '/' + (hb.maxPerDay || '—')
      + (hb.dryRun ? ' · 演练' : '') + (hb.stale ? ' · 可能停摆' : '');
  }

  function codexCardHtml(now) {
    const usage = state.usage;
    const five = usage && usage.fiveHour ? usage.fiveHour : {};
    const weekly = usage && usage.weekly ? usage.weekly : {};
    const badge = state.mode === 'manual'
      ? { text: 'MANUAL', cls: 'badge-manual' }
      : usageBadge(usage, true, state.backendUp);
    const plan = usage && usage.plan && usage.plan.planType ? ' · ' + usage.plan.planType : '';
    const error = usage && usage.error && usage.error.message ? usage.error.message : '';
    const stale = Boolean(usage) && (!state.backendUp || usage.status === 'stale');
    return '<article class="ov-card">'
      + '<div class="ov-head"><div><div class="ov-title">Codex</div><div class="ov-sub">5H / 7D 额度' + escapeHtml(plan) + '</div></div>'
      + '<span class="ov-badge ' + badge.cls + '">' + escapeHtml(badge.text) + '</span></div>'
      + windowRowHtml('5H', '#6fe5cb', five)
      + windowRowHtml('7D', '#7dbaff', weekly)
      + scheduleLineHtml(currentSchedule(now))
      + '<div class="ov-foot"><span>' + escapeHtml(observedText(usage, stale)) + '</span>'
      + '<span class="ov-hb-inline">' + escapeHtml(codexHeartbeatText(state.hb)) + '</span>'
      + (error ? '<span class="err">' + escapeHtml(error) + '</span>' : '') + '</div></article>';
  }

  function agHeartbeatHtml(group, hb, providerEnabled) {
    if (!hb) {
      return '<div class="ov-hb"><div class="ov-hb-head"><span class="ov-hb-title">到期心跳</span></div><div class="ov-hb-state">心跳状态未知</div></div>';
    }
    const on = Boolean(hb.enabled);
    const fused = on && Boolean(hb.fusedReason);
    const stale = on && Boolean(hb.stale);
    let summary;
    if (fused) {
      summary = '已熔断 · ' + hb.fusedReason + (hb.fusedUntil ? '（' + whenText(new Date(hb.fusedUntil).getTime()) + ' 恢复）' : '');
    } else if (!on) {
      summary = hb.detail || '心跳未开启';
    } else {
      summary = (hb.phaseText || hb.phase || '—')
        + ' · 今日 ' + (hb.todayCount || 0) + '/' + (hb.maxPerDay || '—')
        + (hb.dryRun ? ' · 演练' : '')
        + (stale ? ' · 可能停摆' : '');
    }
    const disableToggle = !providerEnabled || hb.maxPerDay === 0;
    const recover = fused
      ? '<button class="ov-mini-btn" type="button" data-ag-recover="' + escapeHtml(group.id) + '">解除熔断</button>'
      : '';
    return '<div class="ov-hb' + (fused || stale ? ' is-alert' : '') + '">'
      + '<div class="ov-hb-head"><label class="switch ov-switch" title="到期自动 Ping 开关">'
      + '<input type="checkbox" data-ag-hb="' + escapeHtml(group.id) + '"' + (on ? ' checked' : '') + (disableToggle ? ' disabled' : '') + '>'
      + '<span class="track"></span></label><span class="ov-hb-title">到期心跳</span>' + recover + '</div>'
      + '<div class="ov-hb-state">' + escapeHtml(summary) + '</div></div>';
  }

  function agCardHtml(group, now) {
    const slot = agSlot(group.id);
    const usage = slot.usage;
    const providerEnabled = !(usage && usage.error && usage.error.code === 'disabled') && !(usage && usage.enabled === false);
    const title = usage && usage.groupLabel ? usage.groupLabel : group.label;
    const pref = agPref(group.id);
    const badge = pref.mode === 'manual'
      ? { text: 'MANUAL', cls: 'badge-manual' }
      : usageBadge(usage, providerEnabled, state.backendUp);
    const stale = Boolean(usage) && (!state.backendUp || usage.status === 'stale');
    const five = usage && usage.fiveHour ? usage.fiveHour : {};
    const weekly = usage && usage.weekly ? usage.weekly : {};
    const errorParts = [];
    if (usage && usage.error && usage.error.message) errorParts.push(usage.error.message);
    if (slot.error) errorParts.push(slot.error);
    return '<article class="ov-card">'
      + '<div class="ov-head"><div><div class="ov-title">' + escapeHtml(title) + '</div>'
      + '<div class="ov-sub">Antigravity · ' + escapeHtml(group.id) + '</div></div>'
      + '<span class="ov-badge ' + badge.cls + '">' + escapeHtml(badge.text) + '</span></div>'
      + windowRowHtml('5H', '#6fe5cb', five)
      + windowRowHtml('7D', '#7dbaff', weekly)
      + scheduleLineHtml(agScheduleNow(group.id, now))
      + agHeartbeatHtml(group, slot.hb, providerEnabled)
      + '<div class="ov-foot"><span>' + escapeHtml(observedText(usage, stale)) + '</span>'
      + (errorParts.length ? '<span class="err">' + escapeHtml(errorParts.join('；')) + '</span>' : '')
      + '</div></article>';
  }

  function overviewSignature() {
    const pickWindow = (w) => (w ? [w.usedPercent, w.remainingPercent, w.resetsAtMs, w.state, w.confidence, w.evidence || ''] : null);
    const pickHb = (hb) => (hb ? [
      hb.enabled, hb.phase, hb.phaseText, hb.todayCount, hb.maxPerDay, hb.fusedReason, hb.fusedUntil,
      hb.dryRun, hb.stale, hb.nextActionAt, hb.detail || '',
      hb.lastResult ? [hb.lastResult.ok, hb.lastResult.error] : null,
    ] : null);
    const codex = state.usage ? [
      state.usage.status, state.usage.observedAtMs, state.usage.enabled,
      state.usage.error ? [state.usage.error.code, state.usage.error.message] : null,
      state.usage.plan ? state.usage.plan.planType : null,
      pickWindow(state.usage.fiveHour), pickWindow(state.usage.weekly),
    ] : null;
    const ag = state.agOrder.map((group) => {
      const slot = agSlot(group.id);
      return [
        group.id,
        slot.usage ? [
          slot.usage.status, slot.usage.enabled, slot.usage.observedAtMs, slot.usage.groupLabel,
          slot.usage.error ? [slot.usage.error.code, slot.usage.error.message] : null,
          pickWindow(slot.usage.fiveHour), pickWindow(slot.usage.weekly),
        ] : null,
        slot.schedule ? [slot.schedule.status, (slot.schedule.nodes || []).map((n) => [n.atMs, n.kind])] : null,
        state.agPrefs[group.id] ? [state.agPrefs[group.id].mode, state.agPrefs[group.id].basis, state.agPrefs[group.id].anchorMs] : null,
        pickHb(slot.hb),
        slot.error || '',
      ];
    });
    return JSON.stringify([state.mode, state.manual, state.count, state.backendUp, codex, pickHb(state.hb), ag]);
  }

  function renderOverview(now, force) {
    const grid = $('overviewGrid');
    if (!grid) return;
    const key = overviewSignature();
    const badge = $('overviewBadge');
    if (badge) {
      const liveAg = state.agOrder.filter((group) => {
        const usage = agSlot(group.id).usage;
        return usage && usage.status === 'live';
      }).length;
      badge.textContent = 'Antigravity ' + liveAg + '/2 在线';
      badge.className = 'mode-badge ' + (liveAg > 0 ? 'badge-live' : 'badge-ghost');
    }
    if (!force && key === state.overviewKey) return;
    state.overviewKey = key;
    const parts = [codexCardHtml(now)];
    for (const group of state.agOrder) parts.push(agCardHtml(group, now));
    grid.innerHTML = parts.join('');
    syncForm();
  }

  /* ---------- 各订阅折叠面板 ---------- */
  function sourceView(src, now) {
    if (src.id === 'codex') {
      const usage = state.usage;
      const plan = usage && usage.plan && usage.plan.planType ? usage.plan.planType : null;
      return {
        id: 'codex',
        label: 'Codex',
        usage,
        schedule: currentSchedule(now),
        hb: state.hb,
        error: null,
        enabled: true,
        stale: Boolean(usage) && (!state.backendUp || usage.status === 'stale'),
        manual: state.mode === 'manual',
        planText: plan ? plan.charAt(0).toUpperCase() + plan.slice(1) : null,
      };
    }
    const slot = agSlot(src.id);
    const usage = slot.usage;
    const pref = agPref(src.id);
    const disabled = !usage || usage.enabled === false || Boolean(usage.error && usage.error.code === 'disabled');
    return {
      id: src.id,
      label: (usage && usage.groupLabel) || src.label,
      usage,
      schedule: agScheduleNow(src.id, now),
      hb: slot.hb,
      error: slot.error,
      enabled: !disabled,
      stale: Boolean(usage) && usage.status === 'stale',
      manual: pref.mode === 'manual',
      planText: null,
    };
  }

  function renderSourceSummary(root, view, now) {
    const badgeEl = q(root, 'badge');
    if (badgeEl) {
      const badge = view.manual
        ? { text: 'MANUAL', cls: 'badge-manual' }
        : usageBadge(view.usage, view.enabled, state.backendUp);
      badgeEl.textContent = badge.text;
      badgeEl.className = 'mode-badge source-badge ' + badge.cls;
    }
    const five = view.usage && view.usage.fiveHour ? view.usage.fiveHour : {};
    const remainEl = q(root, 'factRemain');
    if (remainEl) {
      remainEl.textContent = Number.isFinite(five.remainingPercent)
        ? '5H 剩余 ' + Math.round(five.remainingPercent) + '%'
        : '5H 剩余 —';
    }
    const nextEl = q(root, 'factNext');
    if (nextEl) {
      const next = view.manual ? view.schedule.baseMs : five.resetsAtMs;
      nextEl.textContent = (view.manual ? '手动预测 ' : '下次刷新 ') + (Number.isFinite(next) ? whenText(next) : '—');
    }
    const countEl = q(root, 'factCount');
    if (countEl) {
      const base = view.schedule.baseMs;
      let text = '--:--:--';
      if (view.schedule.status === 'expired') {
        text = '已到期';
      } else if (Number.isFinite(base)) {
        const remain = Math.max(0, Math.floor((base - now) / 1000));
        text = pad(Math.floor(remain / 3600)) + ':' + pad(Math.floor((remain % 3600) / 60)) + ':' + pad(remain % 60);
      }
      countEl.textContent = text;
    }
  }

  function renderSources(now) {
    for (const src of SOURCES) {
      const root = state.roots[src.id];
      if (!root) continue;
      const view = sourceView(src, now);
      renderSourceSummary(root, view, now);
      if (!root.open) continue;
      const nodes = view.schedule.nodes || [];
      const localTime = q(root, 'localTime');
      if (localTime) localTime.textContent = '现在 ' + hms(now);
      renderDial(root, now, nodes);
      renderCountdown(root, now, view.schedule, view);
      renderQuota(root, view);
      renderWeeklyCountdown(root, now, view.usage ? view.usage.weekly : null);
      renderClocks(root, src.id, nodes);
      if (src.id === 'codex') renderResetPanel(root);
    }
  }

  function render() {
    const now = Date.now();
    const sched = currentSchedule(now);

    $('timezone').textContent = '本地时区 · ' + (Intl.DateTimeFormat().resolvedOptions().timeZone || '浏览器默认');
    const manual = SUB_IDS.filter(id => (id === 'codex' ? state.mode : agPref(id).mode) === 'manual');
    $('subtitle').textContent = manual.length
      ? manual.map(subLabel).join('、') + ' 使用手动基准预测，剩余额度仍来自服务端。'
      : '自动读取 Codex 与 Antigravity 真实额度，并按每轮结束后立即 Ping 推算未来刷新点。';

    const badge = badgeInfo();
    $('sourceLabel').textContent = 'Codex · ' + badge.text;
    $('sourceLabel').className = 'mode-badge ' + badge.cls;

    const five = state.usage && state.mode === 'auto' ? state.usage.fiveHour || {} : {};
    const windowText = five.state ? WINDOW_STATE_TEXT[five.state] || '状态未知' : (state.mode === 'manual' ? '手动基准' : '窗口状态 —');
    $('windowBadge').textContent = 'Codex 5H ' + windowText;
    $('windowBadge').className = 'mode-badge ' + (five.state === 'active' && state.mode === 'auto' ? 'badge-ghost' : 'badge-stale');

    renderConnection();
    renderResetBadge();
    renderSources(now);
    renderOverview(now, false);
    checkNotifications(now, sched);
    checkResetCreditNotifications(resetCreditsData());
  }

  /* ---------- 通知 ---------- */
  function pushNotification(key, title, body, subId) {
    if (!notifyEnabledFor(subId || 'codex') || state.seenNotify.has(key)) return;
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    state.seenNotify.add(key);
    try { new Notification(title, { body, tag: key }); } catch (e) { /* 忽略通知失败 */ }
  }

  function isConfirmedWindow(usage, now) {
    const five = usage.fiveHour || {};
    return usage.status === 'live' && five.state === 'active' &&
      five.confidence !== 'low' && five.confidence !== 'none' &&
      Number.isFinite(five.resetsAtMs) && five.resetsAtMs > now;
  }

  function checkNotifications(now, sched) {
    if (notifyEnabledFor('codex')) {
      const base = sched.baseMs;
      if (Number.isFinite(base)) {
        const remain = base - now;
        const key = String(base);
        if (remain > 0 && remain <= 5 * 60 * 1000 && sched.status !== 'manual') {
          pushNotification('pre:' + key, 'Codex 5H 窗口即将刷新', '预计 ' + hm(base) + ' 刷新，剩余约 ' + Math.max(1, Math.round(remain / 60000)) + ' 分钟。', 'codex');
        }
        if (remain <= 0 && sched.status === 'expired') {
          pushNotification('exp:' + key, '预计刷新时间已到', '服务端尚未确认新窗口，等待校准。这不是已确认的重置。', 'codex');
        }
      }
      if (state.mode === 'auto' && state.usage) {
        const five = state.usage.fiveHour || {};
        const confirmed = Number.isFinite(five.resetsAtMs) ? five.resetsAtMs : null;
        if (isConfirmedWindow(state.usage, now)) {
          const prev = state.lastConfirmedReset;
          if (Number.isFinite(prev) && prev > 0 && confirmed !== prev && Math.abs(confirmed - prev) > 5 * 60 * 1000) {
            pushNotification('chg:' + confirmed, 'Codex 已确认新的 5H 窗口', '新的实际重置时间：' + rel(confirmed) + ' ' + hm(confirmed) + '。', 'codex');
          }
          state.lastConfirmedReset = confirmed;
        }
      }
    }
    for (const group of state.agOrder) {
      const gid = group.id;
      if (!notifyEnabledFor(gid)) continue;
      const slot = agSlot(gid);
      const usage = slot.usage;
      if (!usage || agPref(gid).mode !== 'auto') continue;
      const label = usage.groupLabel || group.label;
      const agSched = agScheduleNow(gid, now);
      const base = agSched.baseMs;
      if (Number.isFinite(base)) {
        const remain = base - now;
        const key = 'ag:' + gid + ':' + base;
        if (remain > 0 && remain <= 5 * 60 * 1000 && agSched.status !== 'manual') {
          pushNotification('pre:' + key, label + ' 5H 窗口即将刷新', '预计 ' + hm(base) + ' 刷新，剩余约 ' + Math.max(1, Math.round(remain / 60000)) + ' 分钟。', gid);
        }
        if (remain <= 0 && agSched.status === 'expired') {
          pushNotification('exp:' + key, label + ' 预计刷新时间已到', '服务端尚未确认新窗口，等待校准。这不是已确认的重置。', gid);
        }
      }
      const five = usage.fiveHour || {};
      const confirmed = Number.isFinite(five.resetsAtMs) ? five.resetsAtMs : null;
      if (isConfirmedWindow(usage, now)) {
        const previous = slot.lastConfirmedReset;
        if (Number.isFinite(previous) && previous > 0 && confirmed !== previous && Math.abs(confirmed - previous) > 5 * 60 * 1000) {
          pushNotification('chg:ag:' + gid + ':' + confirmed, label + ' 已确认新的 5H 窗口', '新的实际重置时间：' + rel(confirmed) + ' ' + hm(confirmed) + '。', gid);
        }
        slot.lastConfirmedReset = confirmed;
      }
    }
  }

  /* ---------- 网络 ---------- */
  async function fetchJson(url, options) {
    if (!session) throw new Error('Disconnected');
    const req = { cache: 'no-store', ...options, headers: { Authorization: 'Bearer ' + session } };
    if (req.method === 'POST') {
      req.headers['Content-Type'] = 'application/json';
      req.body = req.body || '{}';
    }
    const response = await fetch(url, req);
    if (response.status === 401) {
      session = '';
      location.reload();
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    return response.json();
  }

  async function loadSchedule() {
    const payload = await fetchJson('/api/schedule?count=' + state.count);
    applyServerSchedule(payload);
  }

  async function loadUsage(forceRefresh) {
    if (forceRefresh) await fetchJson('/api/refresh', { method: 'POST' });
    const usage = await fetchJson('/api/usage');
    state.usage = usage;
    state.backendUp = true;
    if (Number.isFinite(usage.pollIntervalSeconds) && usage.pollIntervalSeconds !== state.pollSec) {
      state.pollSec = usage.pollIntervalSeconds;
      $('poll').value = String(state.pollSec);
      startPolling();
    }
    await loadSchedule();
  }

  async function loadHeartbeat() {
    const hb = await fetchJson('/api/heartbeat');
    state.hb = hb;
    renderHb();
  }

  async function loadAntigravity(forceRefresh) {
    try {
      if (forceRefresh) await fetchJson('/api/refresh?provider=antigravity', { method: 'POST' });
    } catch (error) { /* 刷新失败时继续尝试读取缓存快照 */ }
    for (const group of state.agOrder) {
      const slot = agSlot(group.id);
      const query = 'provider=antigravity&group=' + encodeURIComponent(group.id);
      try {
        const usage = await fetchJson('/api/usage?' + query);
        slot.usage = usage;
        slot.error = null;
        if (Number.isFinite(usage.pollIntervalSeconds) && usage.pollIntervalSeconds !== state.agPollSec) {
          state.agPollSec = usage.pollIntervalSeconds;
          syncAgPollInputs(true);
          startPolling();
        }
      } catch (error) {
        slot.error = 'Antigravity 额度读取失败';
      }
      try {
        slot.schedule = await fetchJson('/api/schedule?count=' + state.count + '&' + query);
      } catch (error) { /* 保留旧日程 */ }
      try {
        slot.hb = await fetchJson('/api/heartbeat?' + query);
      } catch (error) { /* 保留旧心跳状态 */ }
    }
  }

  async function loadAntigravitySchedules() {
    for (const group of state.agOrder) {
      const query = 'provider=antigravity&group=' + encodeURIComponent(group.id);
      try {
        agSlot(group.id).schedule = await fetchJson('/api/schedule?count=' + state.count + '&' + query);
      } catch (error) { /* 保留旧日程 */ }
    }
  }

  function renderHbBanner(hb) {
    const banner = $('hbAlert');
    if (!banner) return;
    if (!hb) { banner.hidden = true; return; }
    const btn = $('hbRecover');
    if (hb.enabled && hb.fusedReason) {
      banner.hidden = false;
      banner.classList.remove('is-warn');
      $('hbAlertTitle').textContent = 'Codex 到期心跳已熔断';
      const parts = [hb.fusedReason];
      if (hb.fusedAt) parts.push('熔断于 ' + whenText(new Date(hb.fusedAt).getTime()));
      if (hb.fusedUntil) parts.push('预计 ' + whenText(new Date(hb.fusedUntil).getTime()) + ' 自动探测恢复');
      $('hbAlertDetail').textContent = parts.join(' · ') + '。';
      btn.hidden = false;
      return;
    }
    if (hb.enabled && hb.stale && hb.lastSuccessAt) {
      banner.hidden = false;
      banner.classList.add('is-warn');
      $('hbAlertTitle').textContent = 'Codex 到期心跳可能已停摆';
      $('hbAlertDetail').textContent = '上次成功心跳在 ' + whenText(new Date(hb.lastSuccessAt).getTime()) + '，已超过 11 小时没有成功记录。请检查 Codex 登录态。';
      btn.hidden = true;
      return;
    }
    banner.hidden = true;
  }

  function renderHb() {
    const hb = state.hb;
    const box = $('hbHint');
    renderHbBanner(hb);
    if (!hb) { box.textContent = '到期心跳：未连接本地服务。'; return; }
    $('heartbeat').checked = Boolean(hb.enabled);
    if (hb.enabled && hb.fusedReason) {
      const extra = hb.fusedUntil ? '，' + whenText(new Date(hb.fusedUntil).getTime()) + ' 自动探测恢复' : '';
      box.textContent = 'Codex 到期心跳：已熔断 — ' + hb.fusedReason + extra + '。检查后可点上方「解除熔断」立即重开。';
      pushNotification('hbfused:' + (hb.fusedAt || hb.fusedReason), 'Codex 到期心跳已熔断', hb.fusedReason + '。请检查 Codex 登录态。');
      return;
    }
    if (!hb.enabled) {
      box.textContent = 'Codex 到期心跳：未开启。开启后仅在「窗口已到期且重读确认仍未启动」时发一次最小请求（会消耗少量额度）。';
      return;
    }
    const parts = ['Codex 到期心跳：' + hb.phaseText];
    if (hb.nextActionAt) parts.push('下次动作 ' + hm(new Date(hb.nextActionAt).getTime()));
    parts.push('今日 ' + hb.todayCount + '/' + hb.maxPerDay + ' 次');
    if (hb.dryRun) parts.push('演练模式（不发真实请求）');
    if (hb.lastResult && hb.lastResult.ok === false) {
      parts.push('上次失败：' + (hb.lastResult.error || '未知'));
    }
    parts.push('· ' + hb.detail);
    box.textContent = parts.join(' ');
  }

  async function poll(forceRefresh) {
    if (state.mode === 'auto' || forceRefresh) {
      try {
        await loadUsage(Boolean(forceRefresh));
      } catch (error) {
        state.backendUp = false;
      }
    }
    try { await loadHeartbeat(); } catch { /* 保留上次心跳状态 */ }
    await loadAntigravity(Boolean(forceRefresh));
    render();
  }

  function pollDelaySec() {
    const values = [];
    if (state.mode === 'auto') values.push(state.pollSec);
    for (const group of state.agOrder) {
      if (agPref(group.id).mode === 'auto') values.push(state.agPollSec || 60);
    }
    return Math.max(5, values.length ? Math.min.apply(null, values) : state.pollSec);
  }

  function startPolling() {
    if (window.__clockPollTimer) clearInterval(window.__clockPollTimer);
    window.__clockPollTimer = setInterval(() => { poll(false); }, pollDelaySec() * 1000);
  }

  /* ---------- 表单 ---------- */
  function syncAgPollInputs(skipFocused) {
    const value = String(Math.round(state.agPollSec || 60));
    for (const el of document.querySelectorAll('input[data-sub-poll="gemini"], input[data-sub-poll="claude-gpt"]')) {
      if (skipFocused && document.activeElement === el) continue;
      el.value = value;
    }
  }

  function agHbHintText(gid) {
    const hb = agSlot(gid).hb;
    if (!hb) return '到期心跳：未连接本地服务。开启后仅在「窗口已到期且重读确认仍未启动」时发一次最小请求。';
    if (hb.enabled && hb.fusedReason) {
      const extra = hb.fusedUntil ? '，' + whenText(new Date(hb.fusedUntil).getTime()) + ' 自动探测恢复' : '';
      return '到期心跳：已熔断 — ' + hb.fusedReason + extra + '。检查后可在上方「全局额度卡片」点「解除熔断」。';
    }
    if (!hb.enabled) {
      return '到期心跳：未开启。开启后仅在「窗口已到期且重读确认仍未启动」时发一次最小请求（会消耗少量额度）。';
    }
    const parts = ['到期心跳：' + (hb.phaseText || hb.phase || '—')];
    if (hb.nextActionAt) parts.push('下次动作 ' + hm(new Date(hb.nextActionAt).getTime()));
    parts.push('今日 ' + (hb.todayCount || 0) + '/' + (hb.maxPerDay || '—') + ' 次');
    if (hb.dryRun) parts.push('演练模式（不发真实请求）');
    if (hb.stale) parts.push('可能停摆');
    return parts.join(' ');
  }

  function syncForm() {
    const active = document.activeElement;
    for (const subId of SUB_IDS) {
      const isCodex = subId === 'codex';
      const pref = isCodex
        ? { mode: state.mode, basis: state.manual.basis, anchorMs: state.manual.anchorMs, notify: state.notify }
        : agPref(subId);
      const manual = pref.mode === 'manual';
      const manualWrap = subField(subId, 'manual');
      if (manualWrap) manualWrap.hidden = !manual;

      const modeEl = subField(subId, 'mode');
      if (modeEl && active !== modeEl) modeEl.value = pref.mode;
      const basisEl = subField(subId, 'basis');
      if (basisEl && active !== basisEl) basisEl.value = pref.basis;
      const anchorEl = subField(subId, 'anchor');
      if (anchorEl) {
        if (Number.isFinite(pref.anchorMs) && active !== anchorEl) anchorEl.value = localField(pref.anchorMs);
        anchorEl.disabled = !manual;
        anchorEl.title = manual ? '' : '切换到手动模式后可编辑';
      }
      const applyEl = subField(subId, 'apply');
      if (applyEl) applyEl.disabled = !manual;
      const nowEl = subField(subId, 'now');
      if (nowEl) nowEl.disabled = !manual;
      const pollEl = subField(subId, 'poll');
      if (pollEl && active !== pollEl) {
        pollEl.value = String(Math.round(isCodex ? state.pollSec : (state.agPollSec || 60)));
      }
      const notifyEl = subField(subId, 'notify');
      if (notifyEl && active !== notifyEl) notifyEl.checked = Boolean(pref.notify);
      const tag = $('mode-tag-' + subId);
      if (tag) {
        tag.textContent = manual ? '手动基准' : '自动读取';
        tag.className = 'mode-badge ' + (manual ? 'badge-manual' : 'badge-ghost');
      }
    }

    const hbEl = $('heartbeat');
    if (hbEl && active !== hbEl) hbEl.checked = Boolean(state.hb && state.hb.enabled);

    for (const group of state.agOrder) {
      const gid = group.id;
      const slot = agSlot(gid);
      const hb = slot.hb;
      const usage = slot.usage;
      const providerEnabled = !(usage && usage.error && usage.error.code === 'disabled') && !(usage && usage.enabled === false);
      const hbBox = $('ag-hb-' + gid);
      if (hbBox) {
        if (active !== hbBox) hbBox.checked = Boolean(hb && hb.enabled);
        hbBox.disabled = !providerEnabled || Boolean(hb && hb.maxPerDay === 0);
      }
      const hint = $('hbHint-' + gid);
      if (hint) hint.textContent = agHbHintText(gid);
    }

    document.querySelectorAll('#countToggle button[data-count]').forEach((button) => {
      const value = Number(button.dataset.count);
      button.classList.toggle('active', value === state.count);
      button.setAttribute('aria-pressed', String(value === state.count));
    });
  }

  async function applyPollInterval() {
    const input = $('poll');
    const value = Number(input.value);
    if (!Number.isFinite(value)) return;
    try {
      const result = await fetchJson('/api/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pollIntervalSec: value }),
      });
      state.pollSec = result.pollIntervalSec;
      input.value = String(Math.round(state.pollSec));
      startPolling();
      $('helper').textContent = '已更新 Codex 自动读取间隔：每 ' + Math.round(state.pollSec) + ' 秒一次。';
    } catch (error) {
      $('helper').textContent = '无法保存读取间隔，已保留原值。';
      input.value = String(state.pollSec);
    }
    saveSettings();
  }

  async function applyAgPollInterval(input) {
    const field = input || subField('gemini', 'poll');
    const value = Number(field ? field.value : state.agPollSec);
    if (!Number.isFinite(value)) return;
    try {
      const result = await fetchJson('/api/config?provider=antigravity', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pollIntervalSec: value }),
      });
      state.agPollSec = result.pollIntervalSec;
      syncAgPollInputs(false);
      startPolling();
      $('helper').textContent = '已更新 Antigravity 自动读取间隔：每 ' + Math.round(state.agPollSec) + ' 秒一次（两组共用）。';
    } catch (error) {
      syncAgPollInputs(false);
      $('helper').textContent = '无法保存 Antigravity 读取间隔（本地服务不可用或 Antigravity 未启用）。';
    }
  }

  async function toggleNotify(enabled, subId) {
    const id = subId || 'codex';
    const isCodex = id === 'codex';
    const box = subField(id, 'notify');
    const apply = (value) => {
      if (isCodex) state.notify = value;
      else agPref(id).notify = value;
      if (box) box.checked = value;
      saveSettings();
    };
    if (!enabled) {
      apply(false);
      return;
    }
    if (!('Notification' in window)) {
      alert('当前浏览器不支持桌面通知。');
      apply(false);
      return;
    }
    let permission = Notification.permission;
    if (permission !== 'granted') permission = await Notification.requestPermission();
    if (permission !== 'granted') {
      alert('通知权限未授予，无法发送刷新提醒。');
      apply(false);
      return;
    }
    apply(true);
    $('helper').textContent = '已开启 ' + subLabel(id) + ' 浏览器通知；仅在本机浏览器授予通知权限时生效。';
  }

  async function onAgHbChange(input) {
    const gid = input.dataset.agHb;
    const enabled = input.checked;
    if (enabled && !window.confirm(gid + ' · ' + (agSlot(gid).hb?.modelLabel || '配置模型') +
      ' · 每日上限 ' + (agSlot(gid).hb?.maxPerDay ?? 6) +
      ' 次。提示词为 ' + (agSlot(gid).hb?.customPrompt ? '本地自定义内容，请先核对配置' : 'Reply with the single word: ok') +
      '。到期后会发送模型请求并消耗额度，可随时关闭。确认开启？')) {
      input.checked = false;
      return;
    }
    try {
      const hb = await fetchJson('/api/heartbeat?provider=antigravity&group=' + encodeURIComponent(gid), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }),
      });
      agSlot(gid).hb = hb;
      renderOverview(Date.now(), true);
      input.checked = Boolean(hb && hb.enabled);
      $('helper').textContent = '已' + (enabled ? '开启' : '关闭') + ' ' + subLabel(gid) + ' 到期心跳。';
    } catch (error) {
      input.checked = !enabled;
      $('helper').textContent = 'Antigravity 心跳保存失败（本地服务不可用或该组未启用）。';
    }
  }

  async function onAgRecoverClick(btn) {
    const gid = btn.dataset.agRecover;
    if (!window.confirm('确认恢复 ' + gid + ' 心跳？真实请求可能消耗额度。')) return;
    try {
      const hb = await fetchJson('/api/heartbeat?provider=antigravity&group=' + encodeURIComponent(gid), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: true }),
      });
      agSlot(gid).hb = hb;
      renderOverview(Date.now(), true);
    } catch (error) {
      $('helper').textContent = 'Antigravity 解除熔断失败，本地服务不可用。';
    }
  }

  async function copyScheduleFor(subId, button) {
    const now = Date.now();
    const isCodex = subId === 'codex';
    const label = subLabel(subId);
    const sched = isCodex ? currentSchedule(now) : agScheduleNow(subId, now);
    const originalText = button.textContent;
    const nodes = sched.nodes || [];
    if (!nodes.length) {
      button.textContent = '暂无可复制的时间表';
      setTimeout(() => { button.textContent = originalText; }, 1700);
      return;
    }
    const rows = nodes.map((node, index) => {
      const d = new Date(node.atMs);
      return '第' + (index + 1) + '次：' + d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
        + ' ' + hm(node.atMs) + '（' + (KIND_TEXT[node.kind] || '预测') + '）';
    }).join('\n');
    const manual = isCodex ? state.mode === 'manual' : agPref(subId).mode === 'manual';
    const header = manual
      ? label + ' 5H 刷新时间（手动基准预测）'
      : sched.status === 'unconfirmed'
        ? label + ' 5H 刷新时间（服务端时间尚未确认锚定）'
        : label + ' 5H 刷新时间（第1项来自服务端实际返回，其余为预测）';
    const text = header + '\n' + rows + '\n假设：每次窗口结束后立即发送有效请求启动下一轮窗口。预测值不代表服务端已确认的时间。';
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = '已复制';
    } catch (error) {
      const area = document.createElement('textarea');
      area.value = text;
      document.body.appendChild(area);
      area.select();
      try { document.execCommand('copy'); button.textContent = '已复制'; } catch (e) { window.prompt('复制下面的时间表', text); }
      area.remove();
    }
    setTimeout(() => { button.textContent = originalText; }, 1700);
  }

  function bindEvents() {
    $('syncBtn').addEventListener('click', async () => {
      if (state.busy) return;
      state.busy = true;
      $('syncBtn').disabled = true;
      $('syncBtn').textContent = '同步中…';
      await poll(true);
      $('syncBtn').disabled = false;
      $('syncBtn').textContent = '立即同步';
      state.busy = false;
      $('helper').textContent = state.backendUp
        ? '已重新读取 Codex 与 Antigravity 额度（仅调用只读接口，不发送模型请求）。'
        : '同步失败：本地服务或 Codex 不可用，已保留上次数据。';
    });

    const countToggle = $('countToggle');
    if (countToggle) {
      countToggle.addEventListener('click', async (event) => {
        const button = event.target.closest('button[data-count]');
        if (!button) return;
        const count = Number(button.dataset.count);
        if (count !== 4 && count !== 8) return;
        state.count = count;
        saveSettings();
        syncForm();
        resetClocks();
        if (state.mode === 'auto' && state.backendUp) {
          try { await loadSchedule(); } catch (error) { /* 保持旧数据 */ }
        }
        await loadAntigravitySchedules();
        render();
      });
    }

    for (const subId of SUB_IDS) {
      const isCodex = subId === 'codex';
      const label = subLabel(subId);
      const modeEl = subField(subId, 'mode');
      if (modeEl) {
        modeEl.addEventListener('change', () => {
          const mode = modeEl.value === 'manual' ? 'manual' : 'auto';
          if (isCodex) {
            state.mode = mode;
            if (mode === 'manual' && !Number.isFinite(state.manual.anchorMs)) {
              state.manual = { basis: 'start', anchorMs: Date.now() };
            }
          } else {
            const pref = agPref(subId);
            pref.mode = mode;
            if (mode === 'manual' && !Number.isFinite(pref.anchorMs)) pref.anchorMs = Date.now();
          }
          saveSettings();
          syncForm();
          resetClocks();
          render();
          startPolling();
          if (mode === 'auto') poll(false);
        });
      }
      const applyEl = subField(subId, 'apply');
      if (applyEl) {
        applyEl.addEventListener('click', () => {
          const anchorEl = subField(subId, 'anchor');
          const basisEl = subField(subId, 'basis');
          const when = readField(anchorEl ? anchorEl.value : '');
          if (!when) { alert('请输入有效的本地日期和时间。'); return; }
          const basis = basisEl && basisEl.value === 'reset' ? 'reset' : 'start';
          if (isCodex) {
            state.manual = { basis, anchorMs: when };
          } else {
            const pref = agPref(subId);
            pref.mode = 'manual';
            pref.basis = basis;
            pref.anchorMs = when;
          }
          saveSettings();
          resetClocks();
          $('helper').textContent = '已保存 ' + label + ' 手动时间基准；该模式下所有节点都是预测值。';
          syncForm();
          render();
        });
      }
      const nowEl = subField(subId, 'now');
      if (nowEl) {
        nowEl.addEventListener('click', () => {
          const now = Date.now();
          const anchorMs = now - (now % 60000);
          if (isCodex) {
            state.manual = { basis: 'start', anchorMs };
          } else {
            const pref = agPref(subId);
            pref.basis = 'start';
            pref.anchorMs = anchorMs;
          }
          saveSettings();
          syncForm();
          resetClocks();
          $('helper').textContent = '已按“此刻刚刚成功 Ping”为 ' + label + ' 模拟起点；这不是实际发送的请求。';
          render();
        });
      }
      const pollEl = subField(subId, 'poll');
      if (pollEl) {
        pollEl.addEventListener('change', () => {
          if (isCodex) applyPollInterval();
          else applyAgPollInterval(pollEl);
        });
      }
      const notifyEl = subField(subId, 'notify');
      if (notifyEl) notifyEl.addEventListener('change', (event) => toggleNotify(event.target.checked, subId));
      const copyEl = document.querySelector('button[data-copy-schedule="' + subId + '"]');
      if (copyEl) copyEl.addEventListener('click', () => copyScheduleFor(subId, copyEl));
    }

    $('heartbeat').addEventListener('change', async (event) => {
      const enabled = event.target.checked;
      if (enabled && !window.confirm('Codex · 默认模型 · 提示词 ok · 每日上限 ' + (state.hb?.maxPerDay ?? 12) + ' 次，可随时关闭。\n到期心跳会在 5H 窗口到期、且重读确认仍未启动时，发一次最小模型请求。\n\n这会消耗少量额度，并让 5H 窗口正式开始计时（如果你不用，等于白烧一轮）。\n\n确定开启？')) {
        event.target.checked = false;
        return;
      }
      try {
        state.hb = await fetchJson('/api/heartbeat', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }),
        });
        renderHb();
      } catch (error) {
        event.target.checked = !enabled;
        $('hbHint').textContent = 'Codex 到期心跳：保存失败，本地服务不可用。';
      }
    });

    $('hbRecover').addEventListener('click', async () => {
      if (!window.confirm('确认恢复 Codex 心跳？真实请求可能消耗额度。')) return;
      try {
        state.hb = await fetchJson('/api/heartbeat', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: true }),
        });
        renderHb();
      } catch (error) {
        $('hbHint').textContent = 'Codex 到期心跳：解除熔断失败，本地服务不可用。';
      }
    });

    for (const box of [$('overviewGrid'), $('settingsBody')]) {
      if (!box) continue;
      box.addEventListener('change', (event) => {
        const input = event.target.closest('input[data-ag-hb]');
        if (input) onAgHbChange(input);
      });
      box.addEventListener('click', (event) => {
        const btn = event.target.closest('button[data-ag-recover]');
        if (btn) onAgRecoverClick(btn);
      });
    }

    const settingsFold = $('settingsFold');
    const settingsSummary = $('settingsSummary');
    if (settingsFold && settingsSummary) {
      const syncFold = () => { settingsSummary.textContent = settingsFold.open ? '点击收起' : '点击展开'; };
      settingsFold.addEventListener('toggle', syncFold);
      syncFold();
    }

    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') poll(false);
    });
  }

  async function init() {
    loadSettings();
    loadOpenState();
    syncForm();
    buildSources();
    bindEvents();
    if (state.mode === 'auto') {
      await poll(false);
    } else {
      try {
        const usage = await fetchJson('/api/usage');
        state.usage = usage;
        state.backendUp = true;
      } catch (error) {
        state.backendUp = false;
      }
      await loadAntigravity(false);
    }
    if (state.mode === 'manual') {
      try { await loadHeartbeat(); } catch { /* 保留上次心跳状态 */ }
    }
    render();
    setInterval(render, 1000);
    startPolling();
  }

  let session = '';
  const box = $('pairBox');
  box.addEventListener('cancel', e => e.preventDefault());
  $('pairForm').addEventListener('submit', async e => {
    e.preventDefault();
    const button = e.target.querySelector('button');
    button.disabled = true;
    const code = $('pairCode').value;
    $('pairCode').value = '';
    try {
      const res = await fetch('/api/pair', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({code})
      });
      if (!res.ok) {
        $('pairError').textContent = res.status === 429 ? '尝试过多，请一分钟后重试。' : '配对码无效或已过期。';
        return;
      }
      session = (await res.json()).token;
      box.close();
      await init();
    } catch {
      $('pairError').textContent = '连接失败，请检查启动窗口。';
    } finally {
      button.disabled = false;
    }
  });
  $('logout').addEventListener('click', async () => {
    try { await fetchJson('/api/logout', {method:'POST'}); }
    finally { session = ''; location.reload(); }
  });
  box.showModal();
})();
