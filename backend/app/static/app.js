/* Dependency-free UI. All API strings are rendered strictly via text nodes. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);

  const VIEWS = {
    positions: '持仓监控',
    logs: '提醒记录',
    settings: '系统设置',
  };

  const ICONS = {
    refresh: ['M20 10a8 8 0 0 0-14-4L3 9m0-6v6h6M4 14a8 8 0 0 0 14 4l3-3m0 6v-6h-6'],
    sync: ['M21 12a9 9 0 0 0-15.4-6.4L3 8m0-5v5h5', 'M3 12a9 9 0 0 0 15.4 6.4L21 16m0 5v-5h-5'],
    plus: ['M12 5v14M5 12h14'],
    close: ['m6 6 12 12M6 18 18 6'],
    search: ['M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Z', 'm20 20-3.5-3.5'],
    check: ['m5 12 4.5 4.5L19 7'],
    alert: ['M12 8v5M12 16.5v.5', 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z'],
  };

  const state = {
    view: null,
    universe: new Map(),
    universeLoaded: false,
    universeFallback: false,
    positions: null,
    positionsUpdatedAt: null,
    posFilter: 'all',
    posSearch: '',
    posSort: 'default',
    logs: null,
    logStatus: 'all',
    logType: 'all',
    logSearch: '',
    config: null,
    configDirty: false,
    syncing: false,
    editing: null,
    positionSaving: false,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    for (const [k, v] of Object.entries({
      viewBox: '0 0 24 24',
      fill: 'none',
      stroke: 'currentColor',
      'stroke-width': '1.75',
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
      'aria-hidden': 'true',
      class: 'icon',
    })) {
      svg.setAttribute(k, v);
    }
    for (const d of ICONS[name] || ICONS.alert) {
      const path = document.createElementNS(svg.namespaceURI, 'path');
      path.setAttribute('d', d);
      svg.append(path);
    }
    return svg;
  }

  document.querySelectorAll('[data-icon]').forEach((slot) => {
    slot.replaceChildren(icon(slot.dataset.icon));
  });

  function makeBtn(label, handler, className = 'btn', iconName) {
    const b = el('button', className);
    b.type = 'button';
    if (iconName) b.append(icon(iconName));
    if (label) b.append(document.createTextNode(label));
    b.addEventListener('click', () => {
      Promise.resolve()
        .then(() => handler(b))
        .catch((err) => toast(errorText(err), 'error'));
    });
    return b;
  }

  function tag(text, tone = 'neutral') {
    return el('span', `tag tag-${tone}`, text);
  }

  function list(v) {
    return Array.isArray(v) ? v : [];
  }

  function str(v, fallback = '—') {
    return typeof v === 'string' && v.trim() ? v.trim() : fallback;
  }

  function num(v) {
    if (v === '' || v === null || v === undefined || typeof v === 'boolean') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function fmt(v, digits = 2) {
    const n = num(v);
    if (n === null) return '—';
    return n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function fmtQty(v) {
    const n = num(v);
    if (n === null) return '—';
    const maxDigits = Math.abs(n) >= 100 ? 4 : 6;
    return n.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: maxDigits });
  }

  function fmtSigned(v, digits = 2) {
    const n = num(v);
    if (n === null) return '—';
    return `${n > 0 ? '+' : ''}${fmt(n, digits)}`;
  }

  function fmtPct(v) {
    const n = num(v);
    if (n === null) return '—';
    return `${n > 0 ? '+' : ''}${fmt(n, 2)}%`;
  }

  function toneClass(v) {
    const n = num(v);
    if (n === null || n === 0) return '';
    return n > 0 ? 'is-gain' : 'is-loss';
  }

  function isEquity(p) {
    return p?.asset_type === 'equity' || String(p?.symbol || '').startsWith('EQ_');
  }

  function quoteCurrency(p) {
    return p?.quote_currency || (isEquity(p) ? 'USD' : 'USDT');
  }

  function costCurrency(p) {
    return p?.cost_currency || quoteCurrency(p);
  }

  function knownCost(p) {
    return p?.cost_status !== 'unknown' && num(p?.buy_price) > 0;
  }

  function currencyMismatch(p) {
    return (
      p?.pnl_status === 'currency_mismatch' ||
      p?.monitor_status === 'currency_mismatch' ||
      (knownCost(p) && costCurrency(p) !== quoteCurrency(p))
    );
  }

  function needsAttention(p) {
    return !knownCost(p) || currencyMismatch(p) || num(p?.current_price) === null;
  }

  function underlyingOf(symbol) {
    if (!symbol) return '';
    if (state.universe.has(symbol)) return state.universe.get(symbol);
    if (symbol.startsWith('EQ_')) return symbol.slice(3);
    return symbol.replace(/BUSDT$/, '').replace(/USDT$/, '');
  }

  function ladderArray(value) {
    let parsed = value;
    if (typeof parsed === 'string') {
      try {
        parsed = JSON.parse(parsed);
      } catch {
        return [];
      }
    }
    return list(parsed).map(num).filter((n) => n !== null && n > 0);
  }

  function formatTimestamp(value) {
    if (!value || typeof value !== 'string') return '—';
    if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
    const normalized = /(Z|[+-]\d{2}:?\d{2})$/i.test(value)
      ? value
      : /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value)
        ? `${value.replace(' ', 'T')}Z`
        : value;
    const d = new Date(normalized);
    if (Number.isNaN(d.getTime())) return value;
    return d.toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
  }

  function formatShortTime(d) {
    if (!d) return '';
    return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  }

  function errorText(err) {
    return err instanceof Error ? err.message : '操作失败，请稍后重试';
  }

  function apiDetail(data, fallback) {
    if (typeof data?.detail === 'string') return data.detail;
    if (Array.isArray(data?.detail)) {
      return data.detail.map((item) => (typeof item?.msg === 'string' ? item.msg : '')).filter(Boolean).join('；') || fallback;
    }
    return typeof data?.message === 'string' ? data.message : fallback;
  }

  async function api(path, options = {}) {
    const { method = 'GET', body, timeout = 30000 } = options;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const response = await fetch(`/api${path}`, {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
        headers: body === undefined
          ? { Accept: 'application/json' }
          : { Accept: 'application/json', 'Content-Type': 'application/json' },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
      const contentType = response.headers.get('content-type') || '';
      let data = null;
      if (contentType.includes('application/json')) {
        try {
          data = await response.json();
        } catch {
          throw new Error('响应数据解析失败，请刷新重试');
        }
      }
      if (!response.ok) {
        const defaults = {
          401: '需要控制台认证，请重新登录',
          403: '当前操作未获授权',
          503: '行情或后端服务暂不可用',
        };
        const err = new Error(apiDetail(data, defaults[response.status] || `请求失败（HTTP ${response.status}）`));
        err.status = response.status;
        throw err;
      }
      if (data?.success === false) throw new Error(apiDetail(data, '操作未成功'));
      if (data === null && response.status !== 204) throw new Error('接口未返回 JSON 数据');
      return data;
    } catch (err) {
      if (err.name === 'AbortError') throw new Error('请求超时，请稍后刷新查看状态');
      if (err instanceof TypeError) throw new Error('无法连接后端服务');
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  async function apiList(path) {
    const data = await api(path);
    if (!Array.isArray(data)) throw new Error('返回列表格式异常');
    return data;
  }

  async function busy(btn, label, action) {
    if (!btn || btn.disabled) return;
    const oldChildren = [...btn.childNodes];
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
    if (label !== null) btn.replaceChildren(document.createTextNode(label));
    try {
      return await action();
    } finally {
      btn.replaceChildren(...oldChildren);
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
    }
  }

  function toast(text, kind = 'success') {
    const node = el('div', `toast${kind === 'error' ? ' is-error' : ''}`);
    node.append(icon(kind === 'error' ? 'alert' : 'check'), el('p', '', text));
    const closeBtn = makeBtn('', () => node.remove(), 'icon-btn', 'close');
    closeBtn.setAttribute('aria-label', '关闭提示');
    node.append(closeBtn);
    const stack = $('toast-stack');
    stack.append(node);
    while (stack.children.length > 4) stack.firstElementChild.remove();
    const duration = kind === 'error' ? 7500 : 4500;
    setTimeout(() => {
      if (node.isConnected && !node.matches(':hover')) node.remove();
    }, duration);
  }

  function showBanner(id, text, kind = 'error', retryHandler) {
    const node = $(id);
    node.replaceChildren();
    node.className = `banner banner-${kind}`;
    node.hidden = !text;
    if (!text) return;
    node.append(el('span', '', text));
    if (retryHandler) {
      node.append(makeBtn('重试', (b) => busy(b, '重试中…', retryHandler), 'btn btn-sm'));
    }
  }

  function renderEmpty(containerId, title, desc = '', { loading = false, actions = [] } = {}) {
    const box = el('div', 'empty-box');
    if (loading) box.append(el('span', 'spinner'));
    box.append(el('p', 'empty-title', title));
    if (desc) box.append(el('p', 'empty-desc', desc));
    if (actions.length) {
      const wrap = el('div', 'empty-actions');
      actions.forEach((btn) => wrap.append(btn));
      box.append(wrap);
    }
    $(containerId).replaceChildren(box);
  }

  function confirmAction(title, desc, acceptLabel = '确认', danger = true) {
    return new Promise((resolve) => {
      const dialog = $('confirm-dialog');
      $('confirm-title').textContent = title;
      $('confirm-message').textContent = desc;
      const acceptBtn = $('confirm-accept');
      const cancelBtn = $('confirm-cancel');
      acceptBtn.textContent = acceptLabel;
      acceptBtn.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`;

      let settled = false;
      function finish(result) {
        if (settled) return;
        settled = true;
        dialog.close();
        acceptBtn.removeEventListener('click', onAccept);
        cancelBtn.removeEventListener('click', onCancel);
        dialog.removeEventListener('cancel', onDialogCancel);
        resolve(result);
      }
      const onAccept = () => finish(true);
      const onCancel = () => finish(false);
      const onDialogCancel = (e) => {
        e.preventDefault();
        finish(false);
      };
      acceptBtn.addEventListener('click', onAccept);
      cancelBtn.addEventListener('click', onCancel);
      dialog.addEventListener('cancel', onDialogCancel);
      dialog.showModal();
      cancelBtn.focus();
    });
  }

  // ── Health & Universe ──────────────────────────────────────
  async function checkHealth() {
    const pill = $('connection-pill');
    const label = $('connection-label');
    try {
      await api('/health', { timeout: 10000 });
      pill.className = 'status-pill is-online';
      label.textContent = '已连接';
    } catch {
      pill.className = 'status-pill is-offline';
      label.textContent = '服务离线';
    }
  }

  async function loadUniverse() {
    try {
      const data = await api('/bstocks/symbols', { timeout: 20000 });
      const rows = list(data?.symbols).filter((r) => r && typeof r.symbol === 'string');
      state.universe = new Map(rows.map((r) => [r.symbol, str(r.underlying_symbol, r.symbol.replace(/BUSDT$/, ''))]));
      state.universeFallback = data?.fallback === true;
      state.universeLoaded = true;
      showBanner('universe-note', state.universeFallback ? '标的池读取失败，暂用内置列表。' : '', 'warning');
    } catch (err) {
      state.universeLoaded = false;
      showBanner('universe-note', `标的池读取失败：${errorText(err)}`, 'warning', loadUniverse);
    }
    if (state.positions) renderPositions();
  }

  // ── Navigation ─────────────────────────────────────────────
  function route() {
    const hash = location.hash.slice(1);
    if (hash === 'main') {
      $('main').focus();
      return;
    }
    const nextView = Object.hasOwn(VIEWS, hash) ? hash : 'positions';
    const changed = state.view !== nextView;
    state.view = nextView;

    Object.keys(VIEWS).forEach((key) => {
      $(`view-${key}`).hidden = key !== nextView;
    });
    document.querySelectorAll('.top-nav a[data-view]').forEach((a) => {
      if (a.dataset.view === nextView) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
    document.title = `${VIEWS[nextView]} · 八角`;

    if (changed) {
      window.scrollTo(0, 0);
      loadCurrentView();
    }
  }

  async function loadCurrentView(force = false) {
    if (state.view === 'positions') await loadPositions();
    else if (state.view === 'logs') await loadLogs();
    else if (state.view === 'settings') {
      if (!state.config || force) await loadConfig();
      else {
        $('settings-loading').hidden = true;
        $('settings-content').hidden = false;
      }
    }
  }

  // ── Positions View ─────────────────────────────────────────
  async function loadPositions() {
    showBanner('positions-error', '');
    if (state.positions === null) {
      renderEmpty('positions-content', '正在读取持仓与实时报价…', '', { loading: true });
    }
    try {
      const data = await apiList('/positions');
      state.positions = data.filter((p) => p && p.is_active !== false && p.is_active !== 0);
      state.positionsUpdatedAt = new Date();
      renderPositions();
    } catch (err) {
      showBanner(
        'positions-error',
        `持仓读取失败：${errorText(err)}${state.positions !== null ? '（下方保留上次缓存）' : ''}`,
        'error',
        loadPositions
      );
      if (state.positions === null) {
        renderEmpty('positions-content', '无法获取持仓数据', '请检查后端服务和网络连接后重试。', {
          actions: [makeBtn('重新加载', (b) => busy(b, '加载中…', loadPositions), 'btn btn-sm')],
        });
      }
    }
  }

  function calcMetrics(p) {
    const unit = quoteCurrency(p);
    const costUnit = costCurrency(p);
    const hasCost = knownCost(p);
    const mismatch = currencyMismatch(p);
    const current = num(p.current_price);
    const buy = hasCost ? num(p.buy_price) : null;
    const qty = num(p.quantity);
    const marketValue = current !== null && qty !== null ? current * qty : null;
    const costValue = buy !== null && qty !== null ? buy * qty : null;
    const pnl = !mismatch && current !== null && buy !== null && qty !== null ? (current - buy) * qty : null;
    const pnlPct = !mismatch && current !== null && buy !== null ? ((current - buy) / buy) * 100 : null;
    return { unit, costUnit, hasCost, mismatch, current, buy, qty, marketValue, costValue, pnl, pnlPct };
  }

  function renderSummary(positions) {
    const navCount = $('nav-position-count');
    navCount.textContent = String(positions.length);
    navCount.hidden = positions.length === 0;

    $('positions-updated').textContent = state.positionsUpdatedAt
      ? `更新于 ${formatShortTime(state.positionsUpdatedAt)}`
      : '等待读取';

    const tokenCount = positions.filter((p) => !isEquity(p)).length;
    const equityCount = positions.length - tokenCount;
    const attentionCount = positions.filter(needsAttention).length;

    $('summary-count').textContent = String(positions.length);
    if (!positions.length) {
      $('summary-count-sub').textContent = '暂无活跃持仓';
    } else {
      const parts = [];
      if (tokenCount) parts.push(`${tokenCount} 代币`);
      if (equityCount) parts.push(`${equityCount} 股票`);
      if (attentionCount) parts.push(`${attentionCount} 待处理`);
      $('summary-count-sub').textContent = parts.join(' · ');
    }

    // Group market value & PnL strictly by quote currency (never sum USD + USDT together).
    const valByCurrency = new Map();
    const pnlByCurrency = new Map();
    let missingQuoteCount = 0;
    let excludedPnlCount = 0;

    positions.forEach((p) => {
      const m = calcMetrics(p);
      if (m.marketValue !== null) {
        valByCurrency.set(m.unit, (valByCurrency.get(m.unit) || 0) + m.marketValue);
      } else {
        missingQuoteCount += 1;
      }

      if (m.pnl !== null && m.costValue !== null) {
        const entry = pnlByCurrency.get(m.unit) || { pnl: 0, cost: 0 };
        entry.pnl += m.pnl;
        entry.cost += m.costValue;
        pnlByCurrency.set(m.unit, entry);
      } else {
        excludedPnlCount += 1;
      }
    });

    const valBox = $('summary-value');
    valBox.replaceChildren();
    valBox.className = `ledger-stack${valByCurrency.size > 1 ? ' is-multi' : ''}`;
    if (!valByCurrency.size) {
      valBox.append(el('strong', 'ledger-value numeric', '—'));
      $('summary-value-sub').textContent = positions.length ? '报价暂缺' : '同步币安或手动添加后显示';
    } else {
      for (const [unit, total] of valByCurrency.entries()) {
        const line = el('div', 'ledger-row-line');
        line.append(el('strong', 'ledger-value numeric', fmt(total)), el('span', 'ledger-unit numeric', unit));
        valBox.append(line);
      }
      $('summary-value-sub').textContent = missingQuoteCount
        ? `不含 ${missingQuoteCount} 笔报价暂缺持仓`
        : valByCurrency.size > 1
          ? '按币种分别汇总'
          : '按最新报价估算';
    }

    const pnlBox = $('summary-pnl');
    pnlBox.replaceChildren();
    pnlBox.className = `ledger-stack${pnlByCurrency.size > 1 ? ' is-multi' : ''}`;
    if (!pnlByCurrency.size) {
      pnlBox.append(el('strong', 'ledger-value numeric', '—'));
      $('summary-pnl-sub').textContent = positions.length ? '待补填同币种成本后计算' : '等待持仓数据';
    } else {
      for (const [unit, { pnl, cost }] of pnlByCurrency.entries()) {
        const pctVal = cost > 0 ? (pnl / cost) * 100 : null;
        const cls = toneClass(pnl);
        const line = el('div', 'ledger-row-line');
        line.append(
          el('strong', `ledger-value numeric ${cls}`, fmtSigned(pnl)),
          el('span', 'ledger-unit numeric', unit)
        );
        if (pctVal !== null) {
          line.append(el('span', `ledger-pct numeric ${cls}`, fmtPct(pctVal)));
        }
        pnlBox.append(line);
      }
      $('summary-pnl-sub').textContent = excludedPnlCount
        ? `另有 ${excludedPnlCount} 笔未计入（待补成本/跨币种/无报价）`
        : '按当前持仓成本计算';
    }

    const guarded = positions.filter(
      (p) => num(p.take_profit_price) !== null || num(p.stop_loss_price) !== null || ladderArray(p.ladder_alerts).length > 0
    ).length;
    $('summary-guarded').textContent = positions.length ? `${guarded} / ${positions.length}` : '—';
    $('summary-guarded-sub').textContent = !positions.length
      ? '止盈 / 止损 / 阶梯'
      : guarded === positions.length
        ? '全部已设风控提醒'
        : `${positions.length - guarded} 笔未设价格阈值`;

    // Update filter tab counts
    document.querySelector('[data-count="all"]').textContent = String(positions.length);
    document.querySelector('[data-count="token"]').textContent = String(tokenCount);
    document.querySelector('[data-count="equity"]').textContent = String(equityCount);
    document.querySelector('[data-count="attention"]').textContent = String(attentionCount);
  }

  function buildGuardCell(p, m) {
    const wrap = el('div', 'guard-cell');
    const tp = num(p.take_profit_price);
    const sl = num(p.stop_loss_price);
    const ladders = ladderArray(p.ladder_alerts);
    const interval = num(p.check_interval_hours);

    const levels = el('div', 'guard-levels numeric');
    if (sl === null && tp === null) {
      levels.append(el('span', 'guard-none', '未设止盈止损'));
    } else {
      levels.append(
        el('span', sl !== null ? 'guard-sl' : 'guard-none', sl !== null ? `止损 ${fmt(sl)}` : '止损 —'),
        el('span', tp !== null ? 'guard-tp' : 'guard-none', tp !== null ? `止盈 ${fmt(tp)}` : '止盈 —')
      );
    }
    wrap.append(levels);

    // Visual Price Range Bar when at least one threshold and live price exist
    if (m.current !== null && (sl !== null || tp !== null)) {
      const points = [m.current];
      if (sl !== null) points.push(sl);
      if (tp !== null) points.push(tp);
      if (m.buy !== null && !m.mismatch) points.push(m.buy);

      const rawMin = Math.min(...points);
      const rawMax = Math.max(...points);
      const span = Math.max(rawMax - rawMin, m.current * 0.02, 0.01);
      const minBound = rawMin - span * 0.1;
      const maxBound = rawMax + span * 0.1;
      const toPct = (v) => Math.max(3, Math.min(97, ((v - minBound) / (maxBound - minBound)) * 100));

      const track = el('div', 'range-track');
      const tips = [];
      if (sl !== null) tips.push(`距止损 ${fmtPct(((sl - m.current) / m.current) * 100)}`);
      if (tp !== null) tips.push(`距止盈 ${fmtPct(((tp - m.current) / m.current) * 100)}`);
      track.title = tips.join(' · ');

      const currPos = toPct(m.current);
      if (m.buy !== null && !m.mismatch) {
        const costPos = toPct(m.buy);
        const fill = el('span', `range-fill ${toneClass(m.pnl)}`);
        fill.style.left = `${Math.min(costPos, currPos)}%`;
        fill.style.width = `${Math.max(1.5, Math.abs(currPos - costPos))}%`;
        track.append(fill);

        const tick = el('span', 'range-cost-tick');
        tick.style.left = `${costPos}%`;
        tick.title = `买入成本 ${fmt(m.buy)} ${m.costUnit}`;
        track.append(tick);
      }

      const dotClasses = ['range-price-dot', toneClass(m.pnl)];
      if (sl !== null && m.current <= sl) dotClasses.push('is-breach');
      else if (tp !== null && m.current >= tp) dotClasses.push('is-target-hit');
      const dot = el('span', dotClasses.filter(Boolean).join(' '));
      dot.style.left = `${currPos}%`;
      track.append(dot);
      wrap.append(track);
    }

    const meta = el('div', 'guard-meta');
    meta.append(
      el('span', '', interval === 0 ? '关闭定时' : interval === null ? '周期未设' : `每 ${interval}h`)
    );
    if (ladders.length) {
      meta.append(el('span', 'numeric', `阶梯 ${ladders.map((v) => `+${v}%`).join(' / ')}`));
    }
    wrap.append(meta);
    return wrap;
  }

  function filterAndSortPositions(positions) {
    const query = state.posSearch.trim().toLowerCase();
    const filtered = positions.filter((p) => {
      if (state.posFilter === 'token' && isEquity(p)) return false;
      if (state.posFilter === 'equity' && !isEquity(p)) return false;
      if (state.posFilter === 'attention' && !needsAttention(p)) return false;
      if (query) {
        const sym = String(p.symbol || '').toLowerCase();
        const und = underlyingOf(p.symbol).toLowerCase();
        if (!sym.includes(query) && !und.includes(query)) return false;
      }
      return true;
    });

    const sortKey = state.posSort;
    if (sortKey === 'default') return filtered;

    return [...filtered].sort((a, b) => {
      const ma = calcMetrics(a);
      const mb = calcMetrics(b);
      if (sortKey === 'pnl_desc') return (mb.pnlPct ?? -Infinity) - (ma.pnlPct ?? -Infinity);
      if (sortKey === 'pnl_asc') return (ma.pnlPct ?? Infinity) - (mb.pnlPct ?? Infinity);
      if (sortKey === 'value_desc') return (mb.marketValue ?? -Infinity) - (ma.marketValue ?? -Infinity);
      if (sortKey === 'symbol_asc') return String(a.symbol || '').localeCompare(String(b.symbol || ''));
      return 0;
    });
  }

  function renderPositions() {
    const all = state.positions || [];
    renderSummary(all);

    if (!all.length) {
      renderEmpty('positions-content', '当前没有监控中的持仓', '从币安账户同步持仓，或手动录入第一笔标的。', {
        actions: [
          makeBtn('同步币安', syncBinancePositions, 'btn btn-sm', 'sync'),
          makeBtn('添加持仓', () => openDrawer(), 'btn btn-sm btn-primary', 'plus'),
        ],
      });
      return;
    }

    const rows = filterAndSortPositions(all);
    if (!rows.length) {
      renderEmpty('positions-content', '没有匹配的持仓记录', '调整筛选条件或清空搜索关键词后查看全部持仓。', {
        actions: [
          makeBtn(
            '重置筛选',
            () => {
              state.posFilter = 'all';
              state.posSearch = '';
              $('positions-search').value = '';
              syncSegmented('positions-filter', 'filter', 'all');
              renderPositions();
            },
            'btn btn-sm'
          ),
        ],
      });
      return;
    }

    const wrap = el('div', 'table-scroll');
    const table = el('table', 'data-table holdings-table');
    const thead = el('thead');
    const hrow = el('tr');
    [
      ['标的', ''],
      ['数量', 'col-num'],
      ['买入成本', 'col-num'],
      ['最新价', 'col-num'],
      ['未实现盈亏', 'col-num'],
      ['风控线与巡检', ''],
      ['操作', 'col-actions'],
    ].forEach(([text, cls]) => {
      const th = el('th', cls, text);
      th.scope = 'col';
      hrow.append(th);
    });
    thead.append(hrow);

    const tbody = el('tbody');
    rows.forEach((p) => {
      const m = calcMetrics(p);
      const tr = el('tr');

      // 1. Asset
      const assetCell = el('td');
      const assetWrap = el('div', 'asset-cell');
      const head = el('div', 'asset-head');
      head.append(el('span', 'asset-symbol', str(p.symbol)));
      if (!m.hasCost) head.append(tag('待补成本', 'warn'));
      else if (m.mismatch) head.append(tag('跨币种', 'warn'));
      const und = underlyingOf(p.symbol);
      const typeLabel = isEquity(p) ? '股票' : '代币';
      const subParts = [typeLabel];
      if (und && und !== p.symbol) subParts.push(und);
      subParts.push(m.unit);
      assetWrap.append(head, el('span', 'asset-sub', subParts.join(' · ')));
      assetCell.append(assetWrap);
      tr.append(assetCell);

      // 2. Quantity
      tr.append(el('td', 'col-num numeric', fmtQty(m.qty)));

      // 3. Cost
      const costTd = el('td', 'col-num');
      const costBox = el('div', 'price-cell');
      if (m.buy === null) {
        const fillBtn = makeBtn('补填成本', () => openDrawer(p, 'cost'), 'link-action is-accent');
        costBox.append(fillBtn, el('span', 'price-unit numeric', m.costUnit));
      } else {
        costBox.append(el('span', 'price-main numeric', fmt(m.buy)), el('span', 'price-unit numeric', m.costUnit));
        if (p.cost_source === 'token_conversion_history') {
          costTd.title = '成本来源：原代币买入 → 官方赎回记录';
        }
      }
      costTd.append(costBox);
      tr.append(costTd);

      // 4. Current price
      const currTd = el('td', 'col-num');
      const currBox = el('div', 'price-cell');
      if (m.current === null) {
        currBox.append(el('span', 'is-muted', '暂缺'), el('span', 'price-unit numeric', m.unit));
      } else {
        currBox.append(el('span', 'price-main numeric', fmt(m.current)), el('span', 'price-unit numeric', m.unit));
      }
      currTd.append(currBox);
      tr.append(currTd);

      // 5. PnL
      const pnlTd = el('td', 'col-num');
      const pnlBox = el('div', 'pnl-cell');
      if (m.mismatch) {
        pnlBox.append(el('span', 'is-warn', '未换算'), el('span', 'price-unit', `${m.costUnit} / ${m.unit}`));
        pnlTd.title = `成本为 ${m.costUnit}，报价为 ${m.unit}，未做汇率换算`;
      } else if (!m.hasCost) {
        pnlBox.append(el('span', 'is-muted', '—'), el('span', 'price-unit', '缺少成本'));
      } else if (m.pnl === null) {
        pnlBox.append(el('span', 'is-muted', '—'), el('span', 'price-unit', '报价暂缺'));
      } else {
        const cls = toneClass(m.pnl);
        pnlBox.append(
          el('span', `pnl-amount numeric ${cls}`, `${fmtSigned(m.pnl)} ${m.unit}`),
          el('span', `pnl-pct numeric ${cls}`, fmtPct(m.pnlPct))
        );
      }
      pnlTd.append(pnlBox);
      tr.append(pnlTd);

      // 6. Guard rail & range bar
      const guardTd = el('td');
      guardTd.append(buildGuardCell(p, m));
      tr.append(guardTd);

      // 7. Actions
      const actTd = el('td', 'col-actions');
      const actWrap = el('div', 'row-actions');
      const editBtn = makeBtn('编辑', () => openDrawer(p), 'link-action');
      const testBtn = makeBtn(
        '测试',
        (b) =>
          busy(b, '发送中', async () => {
            const res = await api(`/positions/${encodeURIComponent(p.id)}/test-alert`, { method: 'POST', timeout: 60000 });
            toast(res.message || `已发送 ${p.symbol} 测试提醒`);
          }),
        'link-action'
      );
      testBtn.disabled = !m.hasCost || m.mismatch;
      testBtn.title = m.mismatch
        ? `成本（${m.costUnit}）与报价（${m.unit}）币种不同，无法发送盈亏测试`
        : m.hasCost
          ? '向已配置的飞书/企微渠道发送测试提醒'
          : '请先补填买入成本后再测试提醒';

      const stopBtn = makeBtn('停用', (b) => stopPosition(p, b), 'link-action is-danger');
      actWrap.append(editBtn, testBtn, stopBtn);
      actTd.append(actWrap);
      tr.append(actTd);

      tbody.append(tr);
    });

    table.append(thead, tbody);
    wrap.append(table);
    $('positions-content').replaceChildren(wrap);
  }

  async function syncBinancePositions() {
    if (state.syncing) return;
    const ok = await confirmAction(
      '同步币安账户持仓？',
      '将读取币安现货、资金及股票钱包余额并更新监控列表，已清仓的标的会自动停止监控。',
      '开始同步',
      false
    );
    if (!ok) return;

    state.syncing = true;
    const btn = $('btn-sync-binance');
    btn.disabled = true;
    try {
      const r = await api('/positions/sync-binance', { method: 'POST', timeout: 120000 });
      const count = num(r.count) ?? 0;
      const deactivated = Array.isArray(r.deactivated) ? r.deactivated.length : num(r.deactivated) ?? 0;
      const skipped = list(r.skipped);
      const warnings = list(r.warnings);
      const summary = `已同步 ${count} 笔持仓${deactivated ? `，停用 ${deactivated} 笔` : ''}${warnings.length ? `，${warnings.length} 条提示` : ''}`;
      toast(summary);
      await loadPositions();

      if (skipped.length || warnings.length) {
        const body = $('sync-dialog-body');
        body.replaceChildren(el('p', '', r.message || summary));
        for (const [heading, items] of [
          ['同步提示', warnings],
          ['跳过的资产', skipped],
        ]) {
          if (!items.length) continue;
          body.append(el('h3', 'sync-section-title', heading));
          const ul = el('ul', 'sync-list');
          items.forEach((item) => {
            ul.append(el('li', '', `${str(item?.asset, '未知资产')}：${str(item?.reason, '无说明')}`));
          });
          body.append(ul);
        }
        $('sync-dialog').showModal();
      }
    } catch (err) {
      showBanner('positions-error', `同步失败：${errorText(err)}`, 'error');
    } finally {
      state.syncing = false;
      btn.disabled = false;
    }
  }

  async function stopPosition(p, btn) {
    const ok = await confirmAction(
      `停用 ${str(p.symbol)} 监控？`,
      '停用后将不再推送该标的的价格提醒；不会改动币安账户资产。',
      '确认停用',
      true
    );
    if (!ok) return;
    await busy(btn, '处理中', async () => {
      await api(`/positions/${encodeURIComponent(p.id)}`, { method: 'DELETE' });
      toast(`已停用 ${str(p.symbol)} 监控`);
      await loadPositions();
    });
  }

  // ── Position Slide-over Drawer ─────────────────────────────
  function updateThresholdPreviews() {
    const cost = num($('position-cost').value);
    const tp = num($('position-target').value);
    const sl = num($('position-stop').value);
    const mismatch = state.editing && $('position-cost-currency').value !== quoteCurrency(state.editing);

    const tpNode = $('position-target-pct');
    const slNode = $('position-stop-pct');

    if (cost && cost > 0 && !mismatch && tp !== null) {
      const delta = ((tp - cost) / cost) * 100;
      tpNode.textContent = fmtPct(delta);
      tpNode.className = `delta-preview numeric ${toneClass(delta)}`;
    } else {
      tpNode.textContent = '';
    }

    if (cost && cost > 0 && !mismatch && sl !== null) {
      const delta = ((sl - cost) / cost) * 100;
      slNode.textContent = fmtPct(delta);
      slNode.className = `delta-preview numeric ${toneClass(delta)}`;
    } else {
      slNode.textContent = '';
    }
  }

  function updateCostNote() {
    const pos = state.editing;
    const unit = $('position-cost-currency').value;
    const cost = num($('position-cost').value);
    const hasCost = pos && knownCost(pos);
    const changedCurrency = pos && unit !== costCurrency(pos);

    $('position-cost-label').textContent = `买入成本（${unit}${pos ? '，留空保留' : ''}）`;
    const notes = [];
    if (hasCost) {
      notes.push(`当前已记录 ${fmt(pos.buy_price)} ${costCurrency(pos)}，留空则保持不变。`);
    } else if (pos) {
      notes.push(`当前成本未知，填入真实 ${unit} 成本后将启用盈亏与阶梯提醒。`);
    }
    if (changedCurrency) {
      notes.push(cost === null ? '仅切换币种但未填成本时，本次币种变更不会保存。' : `切换币种不会自动换算，请确认填入的是 ${unit} 实际成本。`);
    }
    if (pos && ((cost !== null && unit !== quoteCurrency(pos)) || (cost === null && currencyMismatch(pos)))) {
      notes.push(`成本（${unit}）与行情（${quoteCurrency(pos)}）币种不同，盈亏提醒将暂停。`);
    }
    $('position-cost-note').textContent = notes.join(' ');
    updateThresholdPreviews();
  }

  function syncPresetChips(inputId) {
    const group = document.querySelector(`[data-preset-for="${inputId}"]`);
    if (!group) return;
    const val = $(inputId).value.trim();
    group.querySelectorAll('.chip').forEach((chip) => {
      chip.classList.toggle('is-active', val !== '' && Number(val) === Number(chip.dataset.value));
    });
  }

  async function openDrawer(position = null, focusField = '') {
    if (state.positionSaving) return;
    state.editing = position;
    const form = $('position-form');
    form.reset();
    showBanner('position-save-error', '');

    $('position-drawer-title').textContent = position ? `编辑持仓 · ${str(position.symbol)}` : '添加持仓';
    $('position-drawer-sub').textContent = position
      ? `${isEquity(position) ? '美股' : '现货代币'} · 报价币种 ${quoteCurrency(position)}`
      : '从币安美股代币池中选择标的并设置提醒规则';

    if (!state.universeLoaded) await loadUniverse();
    const select = $('position-symbol');
    select.replaceChildren();
    state.universe.forEach((und, sym) => {
      const opt = el('option', '', `${sym}（${und}）`);
      opt.value = sym;
      select.append(opt);
    });

    if (!position && !state.universe.size) {
      toast('标的池暂不可用，无法手动添加', 'error');
      return;
    }
    if (position && !state.universe.has(position.symbol)) {
      const opt = el('option', '', `${position.symbol}（${isEquity(position) ? '美股' : '已同步'}）`);
      opt.value = position.symbol;
      select.append(opt);
    }

    select.value = position ? position.symbol : [...state.universe.keys()][0];
    select.disabled = Boolean(position);
    $('position-symbol-note').textContent = position
      ? '标的代码创建后不可更改。'
      : state.universeFallback
        ? '当前使用内置标的列表。'
        : '';

    const unit = position ? quoteCurrency(position) : 'USDT';
    const currSelect = $('position-cost-currency');
    currSelect.replaceChildren();
    (isEquity(position) ? ['USD', 'USDT', 'USDC'] : ['USDT']).forEach((c) => {
      const opt = el('option', '', c);
      opt.value = c;
      currSelect.append(opt);
    });
    currSelect.value = isEquity(position) ? costCurrency(position) : 'USDT';
    currSelect.disabled = !isEquity(position);

    $('position-cost').required = !position;
    $('position-cost').value = position && knownCost(position) ? position.buy_price : '';
    $('position-quantity').value = position?.quantity ?? '';
    $('position-target-label').textContent = `止盈价（${unit}，可选）`;
    $('position-stop-label').textContent = `止损价（${unit}，可选）`;
    $('position-target').value = position?.take_profit_price ?? '';
    $('position-stop').value = position?.stop_loss_price ?? '';
    $('position-ladder').value = position ? ladderArray(position.ladder_alerts).join(', ') : '';
    $('position-interval').value = position?.check_interval_hours ?? state.config?.default_check_interval_hours ?? 4;

    for (const input of form.querySelectorAll('input')) input.setCustomValidity('');
    updateCostNote();
    syncPresetChips('position-interval');

    $('position-drawer').showModal();
    if (focusField === 'cost' || position) $('position-cost').focus();
    else select.focus();
  }

  async function savePosition(e) {
    e.preventDefault();
    if (state.positionSaving) return;

    const form = $('position-form');
    for (const id of ['position-cost', 'position-quantity', 'position-target', 'position-stop']) {
      const field = $(id);
      field.setCustomValidity(field.value && !(num(field.value) > 0) ? '请输入大于 0 的有效数值' : '');
    }
    const rawLadder = $('position-ladder').value.trim();
    const parts = rawLadder ? rawLadder.split(/[,，]/).map((x) => x.trim()) : [];
    const ladders = parts.map(num);
    $('position-ladder').setCustomValidity(
      parts.some((x) => !x) || ladders.some((n) => n === null || n <= 0 || n > 1000)
        ? '请输入逗号分隔的涨幅数字（大于 0 且不超过 1000），如 3, 5, 10'
        : ''
    );

    if (!form.reportValidity()) return;

    const editing = state.editing;
    const payload = {
      quantity: num($('position-quantity').value),
      take_profit_price: num($('position-target').value),
      stop_loss_price: num($('position-stop').value),
      check_interval_hours: num($('position-interval').value),
      ladder_alerts: [...new Set(ladders)],
    };
    const cost = num($('position-cost').value);
    const costUnit = isEquity(editing) ? $('position-cost-currency').value : 'USDT';
    if (cost !== null && (!editing || !knownCost(editing) || cost !== num(editing.buy_price) || costUnit !== costCurrency(editing))) {
      payload.buy_price = cost;
      payload.cost_currency = costUnit;
    }
    if (!editing) {
      payload.symbol = $('position-symbol').value;
      if (!state.universe.has(payload.symbol)) {
        showBanner('position-save-error', '请选择标的池中的有效代码');
        return;
      }
    }

    state.positionSaving = true;
    showBanner('position-save-error', '');
    const controls = [...form.querySelectorAll('input, select, button')];
    const prevDisabled = controls.map((c) => c.disabled);
    controls.forEach((c) => {
      c.disabled = true;
    });
    const saveBtn = $('save-position');
    saveBtn.textContent = '保存中…';

    try {
      await api(editing ? `/positions/${encodeURIComponent(editing.id)}` : '/positions', {
        method: editing ? 'PUT' : 'POST',
        body: payload,
      });
      $('position-drawer').close();
      state.editing = null;
      toast(editing ? '持仓设置已更新' : '持仓已添加');
      await loadPositions();
    } catch (err) {
      showBanner('position-save-error', errorText(err));
    } finally {
      state.positionSaving = false;
      controls.forEach((c, idx) => {
        c.disabled = prevDisabled[idx];
      });
      saveBtn.textContent = '保存持仓';
    }
  }

  // ── Alert Logs View ────────────────────────────────────────
  const ALERT_TYPES = {
    take_profit: ['止盈提醒', 'gain'],
    stop_loss: ['止损提醒', 'loss'],
    ladder: ['阶梯提醒', 'info'],
    periodic: ['定时汇报', 'neutral'],
    test: ['测试提醒', 'neutral'],
  };

  async function loadLogs() {
    showBanner('logs-error', '');
    if (state.logs === null) {
      renderEmpty('logs-content', '正在读取提醒记录…', '', { loading: true });
    }
    try {
      state.logs = await apiList('/alerts/logs');
      renderLogs();
    } catch (err) {
      showBanner('logs-error', `提醒记录读取失败：${errorText(err)}`, 'error', loadLogs);
      if (state.logs === null) {
        renderEmpty('logs-content', '记录暂不可用', '请稍后重试。', {
          actions: [makeBtn('重试', (b) => busy(b, '加载中…', loadLogs), 'btn btn-sm')],
        });
      }
    }
  }

  function renderLogs() {
    const all = list(state.logs);
    const successCount = all.filter((l) => l.status === 'success').length;
    const failedCount = all.filter((l) => l.status === 'failed').length;

    document.querySelector('[data-log-count="all"]').textContent = String(all.length);
    document.querySelector('[data-log-count="success"]').textContent = String(successCount);
    document.querySelector('[data-log-count="failed"]').textContent = String(failedCount);
    $('logs-count-meta').textContent = `共 ${all.length} 条记录`;

    const query = state.logSearch.trim().toLowerCase();
    const filtered = all.filter((l) => {
      if (state.logStatus !== 'all' && l.status !== state.logStatus) return false;
      if (state.logType !== 'all' && l.alert_type !== state.logType) return false;
      if (query) {
        const hay = `${l.symbol || ''} ${l.message || ''}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });

    if (!all.length) {
      renderEmpty('logs-content', '暂无提醒记录', '持仓触发止盈、止损、阶梯或定时汇报后，投递记录会显示在这里。');
      return;
    }

    if (!filtered.length) {
      renderEmpty('logs-content', '没有符合条件的记录', '切换筛选状态或清空关键词查看全部记录。');
      return;
    }

    const wrap = el('div', 'table-scroll');
    const table = el('table', 'data-table logs-table');
    const thead = el('thead');
    const hrow = el('tr');
    ['时间', '标的 / 类型', '消息内容', '状态'].forEach((label) => {
      const th = el('th', '', label);
      th.scope = 'col';
      hrow.append(th);
    });
    thead.append(hrow);

    const tbody = el('tbody');
    filtered.forEach((l) => {
      const tr = el('tr');
      const timeEl = el('time', 'numeric is-muted', formatTimestamp(l.created_at));
      if (typeof l.created_at === 'string') timeEl.dateTime = l.created_at;
      const tdTime = el('td');
      tdTime.append(timeEl);
      tr.append(tdTime);

      const [typeLabel, typeTone] = ALERT_TYPES[l.alert_type] || [str(l.alert_type, '其他'), 'neutral'];
      const tdAsset = el('td');
      const assetBox = el('div', 'log-asset');
      assetBox.append(el('span', 'asset-symbol', str(l.symbol)), tag(typeLabel, typeTone));
      tdAsset.append(assetBox);
      tr.append(tdAsset);

      const tdMsg = el('td');
      tdMsg.append(el('div', 'log-msg', str(l.message, '—')));
      tr.append(tdMsg);

      const tdStatus = el('td');
      const statusTag =
        l.status === 'success'
          ? tag('已送达', 'gain')
          : l.status === 'failed'
            ? tag('失败', 'loss')
            : tag('未知', 'neutral');
      tdStatus.append(statusTag);
      tr.append(tdStatus);

      tbody.append(tr);
    });

    table.append(thead, tbody);
    wrap.append(table);
    $('logs-content').replaceChildren(wrap);
  }

  // ── Settings View ──────────────────────────────────────────
  const masked = (v) => typeof v === 'string' && /\*{3,}|•{3,}/.test(v);

  function sanitizeConfig(data) {
    return {
      binance_api_key: str(data?.binance_api_key, ''),
      has_binance_key: Boolean(data?.has_binance_key),
      has_binance_secret: Boolean(data?.has_binance_secret),
      binance_mcp_url: str(data?.binance_mcp_url, 'https://agent.binance.com/mcp/agentic'),
      feishu_webhook_url: str(data?.feishu_webhook_url, ''),
      wecom_webhook_url: str(data?.wecom_webhook_url, ''),
      feishu_app_id: str(data?.feishu_app_id, ''),
      has_feishu_app_secret: Boolean(data?.has_feishu_app_secret),
      feishu_bot_connected: Boolean(data?.feishu_bot_connected),
      default_check_interval_hours: num(data?.default_check_interval_hours) ?? 4,
    };
  }

  function applyConfig(cfg) {
    const binanceOk = cfg.has_binance_key && cfg.has_binance_secret;
    const statusBadge = $('binance-status');
    statusBadge.textContent = binanceOk ? '已配置' : '未配置';
    statusBadge.className = `tag tag-${binanceOk ? 'gain' : 'warn'}`;
    $('binance-key-masked').textContent = binanceOk ? cfg.binance_api_key || '已保存（已隐藏）' : '未配置';

    $('feishu_webhook_url').value = masked(cfg.feishu_webhook_url) ? '' : cfg.feishu_webhook_url;
    $('wecom_webhook_url').value = masked(cfg.wecom_webhook_url) ? '' : cfg.wecom_webhook_url;
    $('feishu_app_id').value = cfg.feishu_app_id;
    $('feishu_app_secret').value = '';
    $('default_check_interval_hours').value = cfg.default_check_interval_hours;
    $('binance_mcp_url').value = cfg.binance_mcp_url;

    const botBadge = $('feishu-bot-badge');
    if (cfg.feishu_bot_connected) {
      botBadge.textContent = '长连接在线';
      botBadge.className = 'tag tag-gain';
    } else if (cfg.feishu_app_id && cfg.has_feishu_app_secret) {
      botBadge.textContent = '已配置';
      botBadge.className = 'tag tag-info';
    } else {
      botBadge.textContent = '未配置';
      botBadge.className = 'tag tag-neutral';
    }

    syncPresetChips('default_check_interval_hours');
    setSettingsDirty(false);
  }

  function setSettingsDirty(dirty) {
    state.configDirty = dirty;
    $('settings-dirty-bar').hidden = !dirty;
    if (dirty) $('save-status').textContent = '有未保存的更改';
  }

  function checkSettingsDirty() {
    const cfg = state.config;
    if (!cfg) return;
    const dirty =
      $('feishu_webhook_url').value.trim() !== (masked(cfg.feishu_webhook_url) ? '' : cfg.feishu_webhook_url) ||
      $('wecom_webhook_url').value.trim() !== (masked(cfg.wecom_webhook_url) ? '' : cfg.wecom_webhook_url) ||
      $('feishu_app_id').value.trim() !== cfg.feishu_app_id ||
      $('feishu_app_secret').value.trim() !== '' ||
      num($('default_check_interval_hours').value) !== cfg.default_check_interval_hours ||
      $('binance_mcp_url').value.trim() !== cfg.binance_mcp_url;
    setSettingsDirty(dirty);
  }

  async function loadConfig() {
    showBanner('settings-error', '');
    $('settings-loading').hidden = Boolean(state.config);
    try {
      const data = await api('/config');
      if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('配置格式异常');
      state.config = sanitizeConfig(data);
      applyConfig(state.config);
      $('settings-content').hidden = false;
    } catch (err) {
      showBanner('settings-error', `配置读取失败：${errorText(err)}`, 'error', loadConfig);
    } finally {
      $('settings-loading').hidden = true;
    }
  }

  async function saveConfig(e) {
    e.preventDefault();
    const form = $('settings-form');
    if (!form.reportValidity()) return;

    const payload = {
      feishu_webhook_url: $('feishu_webhook_url').value.trim(),
      wecom_webhook_url: $('wecom_webhook_url').value.trim(),
      feishu_app_id: $('feishu_app_id').value.trim(),
      default_check_interval_hours: num($('default_check_interval_hours').value),
      binance_mcp_url: $('binance_mcp_url').value.trim(),
    };
    const appSecret = $('feishu_app_secret').value.trim();
    if (appSecret && !masked(appSecret)) payload.feishu_app_secret = appSecret;

    const btn = $('save-settings');
    showBanner('settings-error', '');
    await busy(btn, '保存中…', async () => {
      try {
        const res = await api('/config', { method: 'POST', body: payload });
        toast(res.message || '配置已保存');
        const fresh = await api('/config');
        state.config = sanitizeConfig(fresh);
        applyConfig(state.config);
      } catch (err) {
        showBanner('settings-error', `保存失败：${errorText(err)}`, 'error');
      }
    });
  }

  async function saveBinanceCredentials(e) {
    e.preventDefault();
    const form = $('binance-form');
    if (!form.reportValidity()) return;
    showBanner('binance-save-error', '');

    const payload = {
      api_key: $('new-binance-key').value.trim(),
      api_secret: $('new-binance-secret').value.trim(),
      current_api_secret: $('current-binance-secret').value.trim(),
    };

    const btn = $('save-binance');
    await busy(btn, '验证中…', async () => {
      try {
        const res = await api('/config/binance-credentials', { method: 'POST', body: payload, timeout: 60000 });
        form.reset();
        $('binance-edit-panel').hidden = true;
        $('toggle-binance-edit').setAttribute('aria-expanded', 'false');
        toast(res.message || '币安凭据已更新');
        await loadConfig();
      } catch (err) {
        showBanner('binance-save-error', errorText(err), 'error');
      }
    });
  }

  async function testService(service, btn) {
    const feedback = $(`test-${service}`);
    feedback.className = 'inline-feedback';
    feedback.textContent = '正在测试…';

    await busy(btn, '测试中…', async () => {
      const payload = { service };
      const add = (k, val) => {
        if (val && !masked(val)) payload[k] = val;
      };
      if (service === 'feishu' || service === 'wecom') {
        add('webhook_url', $(`${service}_webhook_url`).value.trim());
      }
      if (service === 'feishu_bot') {
        add('app_id', $('feishu_app_id').value.trim());
        add('app_secret', $('feishu_app_secret').value.trim());
      }

      try {
        const res = await api('/config/test', { method: 'POST', body: payload, timeout: 60000 });
        feedback.className = 'inline-feedback is-gain';
        feedback.textContent = res.message || '连接正常';
      } catch (err) {
        feedback.className = 'inline-feedback is-loss';
        feedback.textContent = errorText(err);
      }
    });
  }

  // ── Helper for Segmented Controls ──────────────────────────
  function syncSegmented(containerId, attr, activeValue) {
    $(containerId).querySelectorAll('.seg-btn').forEach((btn) => {
      btn.setAttribute('aria-selected', String(btn.dataset[attr] === activeValue));
    });
  }

  // ── Event Bindings ─────────────────────────────────────────
  $('connection-pill').addEventListener('click', () => checkHealth());

  $('refresh-view').addEventListener('click', async () => {
    if (state.view === 'settings' && state.configDirty) {
      const ok = await confirmAction('放弃未保存的更改？', '刷新将丢弃当前表单中的未保存修改。', '放弃并刷新', true);
      if (!ok) return;
    }
    const btn = $('refresh-view');
    btn.classList.add('is-spinning');
    btn.disabled = true;
    try {
      await Promise.all([checkHealth(), loadCurrentView(true)]);
    } finally {
      btn.classList.remove('is-spinning');
      btn.disabled = false;
    }
  });

  $('btn-sync-binance').addEventListener('click', () => syncBinancePositions());
  $('btn-add-position').addEventListener('click', () => openDrawer());
  $('btn-refresh-logs').addEventListener('click', (e) => busy(e.currentTarget, '刷新中…', loadLogs));

  // Positions filter, search, sort
  $('positions-filter').addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn');
    if (!btn) return;
    state.posFilter = btn.dataset.filter;
    syncSegmented('positions-filter', 'filter', state.posFilter);
    renderPositions();
  });
  $('positions-search').addEventListener('input', (e) => {
    state.posSearch = e.target.value;
    renderPositions();
  });
  $('positions-sort').addEventListener('change', (e) => {
    state.posSort = e.target.value;
    renderPositions();
  });

  // Logs filter & search
  $('logs-status-filter').addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn');
    if (!btn) return;
    state.logStatus = btn.dataset.status;
    syncSegmented('logs-status-filter', 'status', state.logStatus);
    renderLogs();
  });
  $('logs-type-filter').addEventListener('change', (e) => {
    state.logType = e.target.value;
    renderLogs();
  });
  $('logs-search').addEventListener('input', (e) => {
    state.logSearch = e.target.value;
    renderLogs();
  });

  // Position drawer events
  $('position-form').addEventListener('submit', savePosition);
  $('position-form').querySelectorAll('input').forEach((input) => {
    input.addEventListener('input', () => input.setCustomValidity(''));
  });
  $('position-cost-currency').addEventListener('change', updateCostNote);
  $('position-cost').addEventListener('input', updateCostNote);
  $('position-target').addEventListener('input', updateThresholdPreviews);
  $('position-stop').addEventListener('input', updateThresholdPreviews);
  $('position-interval').addEventListener('input', () => syncPresetChips('position-interval'));

  $('ladder-presets').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    $('position-ladder').value = chip.dataset.ladder;
    $('position-ladder').setCustomValidity('');
  });

  document.querySelectorAll('[data-preset-for]').forEach((group) => {
    group.addEventListener('click', (e) => {
      const chip = e.target.closest('.chip');
      if (!chip) return;
      const targetId = group.dataset.presetFor;
      const input = $(targetId);
      input.value = chip.dataset.value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  });

  $('position-drawer').addEventListener('cancel', (e) => {
    if (state.positionSaving) e.preventDefault();
  });

  document.querySelectorAll('[data-close-dialog]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const dlg = btn.closest('dialog');
      if (dlg?.id === 'position-drawer' && state.positionSaving) return;
      dlg?.close();
    });
  });

  // Settings events
  document.querySelectorAll('.settings-anchor').forEach((link) => {
    link.addEventListener('click', (e) => {
      e.preventDefault();
      const target = $(link.dataset.anchor);
      if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
      document.querySelectorAll('.settings-anchor').forEach((a) => a.classList.toggle('is-active', a === link));
    });
  });

  $('toggle-binance-edit').addEventListener('click', () => {
    const panel = $('binance-edit-panel');
    const opening = panel.hidden;
    panel.hidden = !opening;
    $('toggle-binance-edit').setAttribute('aria-expanded', String(opening));
    if (opening) $('new-binance-key').focus();
  });

  $('cancel-binance-edit').addEventListener('click', () => {
    $('binance-form').reset();
    showBanner('binance-save-error', '');
    $('binance-edit-panel').hidden = true;
    $('toggle-binance-edit').setAttribute('aria-expanded', 'false');
  });

  $('binance-form').addEventListener('submit', saveBinanceCredentials);
  $('settings-form').addEventListener('submit', saveConfig);
  $('settings-form').addEventListener('input', () => {
    syncPresetChips('default_check_interval_hours');
    checkSettingsDirty();
  });
  $('reset-settings').addEventListener('click', () => {
    if (state.config) applyConfig(state.config);
  });

  document.querySelectorAll('[data-test]').forEach((btn) => {
    btn.addEventListener('click', () => {
      testService(btn.dataset.test, btn).catch((err) => toast(errorText(err), 'error'));
    });
  });

  // Lifecycle & polling
  window.addEventListener('hashchange', route);
  window.addEventListener('beforeunload', (e) => {
    if (state.configDirty) {
      e.preventDefault();
      e.returnValue = '';
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      checkHealth();
      if (state.view === 'positions' && !$('position-drawer').open) loadPositions();
    }
  });

  // Boot
  route();
  checkHealth();
  loadUniverse();
  // Pre-load default interval quietly for new-position drawer defaults.
  if (state.view !== 'settings') {
    api('/config')
      .then((data) => {
        if (!state.config && !state.configDirty) {
          state.config = sanitizeConfig(data);
          applyConfig(state.config);
        }
      })
      .catch(() => {});
  }

  setInterval(() => {
    if (document.hidden) return;
    checkHealth();
    if (
      state.view === 'positions' &&
      !$('position-drawer').open &&
      !state.syncing &&
      !$('positions-content').contains(document.activeElement)
    ) {
      loadPositions();
    }
  }, 60000);
})();
