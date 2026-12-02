/* 排行榜前端 —— 只调用后端真实接口，不做任何本地假数据。
 * 节点前缀：/api/a → 节点 A，/api/b → 节点 B（nginx 反代，见 web/nginx.conf）。 */

const NODES = {
  a: { label: '节点 A', base: '/api/a' },
  b: { label: '节点 B', base: '/api/b' },
};

const $ = (id) => document.getElementById(id);
const state = {
  last: null,          // 上一次提交的请求体，用于“重试”
  timer: null,
  loading: false,
};

/* ---------------------------------------------------------------- 请求 */
async function call(base, path, options = {}) {
  const res = await fetch(base + path, {
    cache: 'no-store',
    headers: options.body ? { 'Content-Type': 'application/json' } : undefined,
    ...options,
  });
  let payload = null;
  try {
    payload = await res.json();
  } catch (err) {
    payload = null;
  }
  if (!res.ok) {
    const detail = payload && payload.error ? payload.error : {};
    const err = new Error(detail.message || `HTTP ${res.status}`);
    err.status = res.status;
    err.code = detail.code || 'http_error';
    err.issues = detail.issues || [];
    throw err;
  }
  return payload;
}

function errorText(err) {
  if (err.status === undefined) return `无法连接（${err.message}）`;
  const extra = err.issues.length ? `；${err.issues[0].location.join('.')}: ${err.issues[0].message}` : '';
  return `${err.status} ${err.code}${extra}`;
}

/* ---------------------------------------------------------------- 渲染 */
function setBadge(el, kind, text) {
  el.className = `badge ${kind}`;
  el.textContent = text;
}

function renderBoard(key, entries) {
  const tbody = $(`board-${key}`);
  tbody.textContent = '';
  if (!entries.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 3;
    td.className = 'empty';
    td.textContent = '暂无成绩，先在左侧提交一条';
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const item of entries) {
    const tr = document.createElement('tr');
    const rank = document.createElement('td');
    rank.className = 'rank';
    rank.textContent = item.rank;
    const pid = document.createElement('td');
    pid.className = 'pid';
    pid.textContent = item.player_id;
    const score = document.createElement('td');
    score.className = 'num';
    score.textContent = Number(item.best_score).toLocaleString('zh-CN');
    tr.append(rank, pid, score);
    tbody.appendChild(tr);
  }
}

async function loadNode(key) {
  const { base } = NODES[key];
  let healthOk = false;
  try {
    const health = await call(base, '/health');
    healthOk = health && health.status === 'ok';
    setBadge($(`health-${key}`), 'ok', '正常 · database ok');
  } catch (err) {
    setBadge($(`health-${key}`), err.status === 503 ? 'warn' : 'bad',
      err.status === 503 ? '数据库不可用 (503)' : '离线');
    $(`count-${key}`).textContent = '-';
    renderBoard(key, []);
    return { online: false };
  }

  try {
    const board = await call(base, '/leaderboard');
    $(`count-${key}`).textContent = board.entries.length;
    renderBoard(key, board.entries);
    return { online: healthOk, entries: board.entries };
  } catch (err) {
    setBadge($(`health-${key}`), 'warn', errorText(err));
    return { online: false };
  }
}

async function refreshAll() {
  if (state.loading) return;
  state.loading = true;
  $('refresh').disabled = true;
  try {
    await Promise.all([loadNode('a'), loadNode('b')]);
    $('stamp').textContent = `已刷新 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
  } finally {
    state.loading = false;
    $('refresh').disabled = false;
  }
}

/* ---------------------------------------------------------------- 提交 */
function newRequestId() {
  const rnd = Math.random().toString(16).slice(2, 8);
  return `req-${Date.now()}-${rnd}`;
}

function showResult(kind, html) {
  const box = $('result');
  box.hidden = false;
  box.className = `result ${kind}`;
  box.innerHTML = html;
}

function esc(text) {
  return String(text).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/* 提交后观察节点 B：真正等复制模块把事件推过去，不伪造 */
async function watchReplication(playerId, score) {
  const started = performance.now();
  const deadline = started + 12000;
  while (performance.now() < deadline) {
    await new Promise((r) => setTimeout(r, 400));
    try {
      const item = await call('/api/b', `/scores/${encodeURIComponent(playerId)}`);
      if (item.best_score >= score) {
        return Math.round(performance.now() - started);
      }
    } catch (err) {
      if (err.status === 404) continue;  // 还没复制过来
    }
  }
  return null;
}

async function submit(payload, isRetry) {
  $('submit').disabled = true;
  $('retry').disabled = true;
  showResult('pending', isRetry
    ? `正在用原 request_id 重试：<code>${esc(payload.request_id)}</code>（后端应重放首次响应）`
    : `正在提交：<code>${esc(payload.player_id)}</code> = ${payload.score}`);

  try {
    const res = await call('/api/a', '/scores', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    state.last = payload;
    $('retry').disabled = false;

    const parts = [
      `<b>节点 A 已受理</b>`,
      `request_id <code>${esc(res.request_id)}</code>`,
      `本次分数 <b>${res.score}</b>`,
      `最高分 <b>${res.best_score}</b>`,
      res.improved ? '已刷新最高分' : '未超过历史最高分（仍记录请求）',
    ];
    showResult('ok', parts.join(' ｜ ') + '<div class="sync" id="sync">正在等待节点 B 同步…</div>');

    refreshAll();

    const ms = await watchReplication(res.player_id, res.score);
    const syncEl = $('sync');
    if (!syncEl) return;
    syncEl.textContent = ms === null
      ? '节点 B 12 秒内未同步（检查复制模块或网络）'
      : `节点 B 已同步 · 耗时约 ${(ms / 1000).toFixed(1)} s`;
    syncEl.className = `sync ${ms === null ? 'bad' : 'good'}`;
    if (ms !== null) refreshAll();
  } catch (err) {
    showResult('bad', `<b>提交失败</b>：${esc(errorText(err))}`);
  } finally {
    $('submit').disabled = false;
  }
}

$('form').addEventListener('submit', (event) => {
  event.preventDefault();
  const playerId = $('player').value.trim();
  const raw = $('score').value.trim();
  if (!playerId) return showResult('bad', '玩家 ID 不能为空');
  if (!/^\d+$/.test(raw)) return showResult('bad', '分数必须是非负整数');
  submit({ request_id: newRequestId(), player_id: playerId, score: Number(raw) }, false);
});

$('retry').addEventListener('click', () => {
  if (!state.last) return;
  submit(state.last, true);
});

/* ---------------------------------------------------------------- 刷新控制 */
$('refresh').addEventListener('click', refreshAll);

function applyAutoRefresh() {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
  if ($('auto').checked) {
    state.timer = setInterval(refreshAll, 3000);
  }
}
$('auto').addEventListener('change', applyAutoRefresh);

$('url-a').textContent = NODES.a.base;
$('url-b').textContent = NODES.b.base;
refreshAll();
applyAutoRefresh();
