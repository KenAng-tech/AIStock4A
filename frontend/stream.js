/* SSE 实时通道客户端。
 *
 * 订阅 /api/stream（EventSource 原生自动重连），把 event: market 的
 * payload 分发给订阅者。页面用法：
 *   ASTREAM.connect();
 *   ASTREAM.onMarket(d => { ... });   // d 与 GET /api/market/live 同构
 *
 * 降级：SSE 连不上（旧后端 / 代理不支持）时自动退回每 60s 轮询
 * /api/market/live——轮询也走后端 ttlcache，不会造成上游放大。
 * 独立成文件是为了把 SSE 的时序问题与 index.html 主逻辑隔离，便于排查。
 */
(function () {
  const ASTREAM = {
    es: null,
    ok: false,        // SSE 当前是否在线
    mode: 'idle',     // idle | sse | poll
    _subs: [],
    _pollTimer: null,
  };

  function notify(d) {
    ASTREAM._subs.forEach(cb => { try { cb(d); } catch (e) { /* 订阅者异常不拖累他人 */ } });
  }

  async function pollOnce() {
    try {
      const r = await fetch('/api/market/live');
      const j = await r.json();
      if (j && j.code === 0) notify(j.data);
    } catch (e) { /* 轮询失败静默，下轮再试 */ }
  }

  function startPolling() {
    if (ASTREAM._pollTimer) return;
    ASTREAM.mode = 'poll';
    pollOnce();
    ASTREAM._pollTimer = setInterval(pollOnce, 60000);
  }

  function stopPolling() {
    if (ASTREAM._pollTimer) clearInterval(ASTREAM._pollTimer);
    ASTREAM._pollTimer = null;
  }

  function connect() {
    if (ASTREAM.es || !window.EventSource) {
      if (!window.EventSource) startPolling();
      return;
    }
    ASTREAM.mode = 'sse';
    try {
      ASTREAM.es = new EventSource('/api/stream');
    } catch (e) {
      ASTREAM.es = null;
      startPolling();
      return;
    }
    ASTREAM.es.onopen = () => { ASTREAM.ok = true; stopPolling(); };
    ASTREAM.es.onerror = () => {
      ASTREAM.ok = false;
      // EventSource 会按服务端 retry: 自动重连；连续失败则补一路轮询兜底
      if (!ASTREAM._pollTimer) setTimeout(startPolling, 15000);
    };
    ASTREAM.es.addEventListener('market', ev => {
      let d;
      try { d = JSON.parse(ev.data); } catch (e) { return; }
      if (d && !d.error) { ASTREAM.ok = true; stopPolling(); }
      notify(d);
    });
  }

  window.ASTREAM = {
    connect,
    onMarket(cb) { ASTREAM._subs.push(cb); },
    get mode() { return ASTREAM.mode; },
    get ok() { return ASTREAM.ok; },
  };
})();