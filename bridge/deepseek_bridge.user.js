// ==UserScript==
// @name         DeepSeek Web → OpenAI 桥（浏览器端）
// @namespace    http://dsweb.local/bridge
// @version      1.4.1
// @description  把当前 chat.deepseek.com 对话变成 127.0.0.1 上的 OpenAI 兼容接口；拦截网页流式回复并回传给本地服务
// @match        https://chat.deepseek.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        unsafeWindow
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-start
// ==/UserScript==

(() => {
  'use strict';

  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;

  // ---------------------------------------------------------------- 配置
  const store = {
    get(k, d) {
      try { return typeof GM_getValue === 'function' ? GM_getValue(k, d) : JSON.parse(localStorage.getItem('dsbridge_' + k) ?? 'null') ?? d; }
      catch (e) { return d; }
    },
    set(k, v) {
      try { typeof GM_setValue === 'function' ? GM_setValue(k, v) : localStorage.setItem('dsbridge_' + k, JSON.stringify(v)); }
      catch (e) { /* ignore */ }
    }
  };

  const cfg = {
    port: store.get('port', 8788),
    key: store.get('key', 'sk-webds'),
    running: false
  };

  const BASE = () => `http://127.0.0.1:${cfg.port}`;

  let ACTIVE = { id: null, stream: null };   // 当前正在执行的网页任务
  let canceledJob = null;                    // 已取消的任务 id，收尾时不再上报
  let pollGen = 0;                           // 切换端口时作废旧的长轮询回调
  let chain = Promise.resolve();             // 上报串行链，保证 chunk 顺序
  let sendQueue = [];                        // 待上报的增量
  let sendTimer = null;
  let sendJob = null;                        // 队列属于哪个任务，避免串到下一轮
  const ROUND_TIMEOUT = 330000;              // 单轮上限（服务端 300s + 余量）：超时按失败收尾，避免桥停摆

  // ---------------------------------------------------------------- 页面主世界的 XHR 拦截
  (function hookXHR() {
    const XHR = W.XMLHttpRequest;
    if (!XHR || !XHR.prototype || XHR.prototype.__dsBridgeHooked) return;
    XHR.prototype.__dsBridgeHooked = true;

    const origOpen = XHR.prototype.open;
    const origSend = XHR.prototype.send;

    XHR.prototype.open = function (method, url) {
      try { this.__dsUrl = String(url); } catch (e) { /* ignore */ }
      return origOpen.apply(this, arguments);
    };

    XHR.prototype.send = function () {
      try {
        if (ACTIVE.id && (this.__dsUrl || '').includes('/api/v0/chat/completion')) {
          trackStream(this);
        }
      } catch (e) { /* ignore */ }
      return origSend.apply(this, arguments);
    };
  })();

  // ---------------------------------------------------------------- 页面主世界的 fetch 拦截
  (function hookFetch() {
    const orig = W.fetch;
    if (typeof orig !== 'function') return;

    const wrapped = function (input, init) {
      const url = typeof input === 'string' ? input : ((input && input.url) || '');
      const jobId = ACTIVE.id;
      let opts = init;
      if (jobId && url.includes('/api/v0/chat/completion')) {
        try {                                  // 记下控制器，取消时直接 abort 这条流
          const ctl = new W.AbortController();
          const old = init && init.signal;
          if (old) {
            if (old.aborted) ctl.abort();
            else old.addEventListener('abort', () => ctl.abort(), { once: true });
          }
          opts = Object.assign({}, init || {}, { signal: ctl.signal });
          ACTIVE.abort = ctl;
        } catch (e) { opts = init; }
      }
      const p = orig.call(this, input, opts);
      if (jobId && url.includes('/api/v0/chat/completion')) {
        try {
          p.then(r => {
            if (!r || !r.body || ACTIVE.id !== jobId) return;
            logLine('走 fetch 流');
            trackFetch(r.clone ? r.clone() : r);
          }).catch(() => {});
        } catch (e) { /* ignore */ }
      }
      return p;
    };

    try { W.fetch = wrapped; } catch (e) { /* ignore */ }
  })();

  // ---------------------------------------------------------------- SSE 解析
  function newState(job) {
    return { job, round: ACTIVE.round, pos: 0, buf: '', frags: {}, dsFrags: [], lastPath: null,
             contentBuf: null, usage: null, done: false };
  }

  function feedLines(st, text) {
    if (!text) return;
    if (ACTIVE.stream && ACTIVE.stream !== st) return;   // 迟到的旧流数据：本轮归新流管
    st.buf += text;
    const lines = st.buf.split('\n');
    st.buf = lines.pop();
    for (const raw of lines) {
      const line = raw.trim();
      if (!line.startsWith('data:')) continue;
      const payload = line.slice(5).trim();
      if (!payload || payload === '[DONE]') continue;
      let obj;
      try { obj = JSON.parse(payload); } catch (e) { continue; }
      if (st.seen === undefined) st.seen = 0;
      if (st.seen < 12) {
        st.seen++;
        logLine('帧' + st.seen + ' ' + payload.slice(0, 240));
      }
      handlePayload(st, obj);
    }
    flushChunks();
  }

  function trackStream(xhr) {
    const st = newState(ACTIVE.id);
    ACTIVE.stream = st;
    ACTIVE.abortXhr = xhr;

    const drain = () => {
      let text;
      try { text = xhr.responseText; } catch (e) {
        if (!st.errLogged) { st.errLogged = true; logLine('读不到 responseText，type=' + xhr.responseType); }
        return;
      }
      if (!text) return;
      const delta = text.slice(st.pos);
      st.pos = text.length;
      if (!st.rawLogged && delta) {
        st.rawLogged = true;
        logLine('原始响应样本: ' + delta.slice(0, 300).replace(/\n/g, '⏎'));
      }
      feedLines(st, delta);
    };

    xhr.addEventListener('progress', drain);
    xhr.addEventListener('loadend', () => {
      if (st.done) return;
      st.done = true;
      drain();
      if (!st.rawLogged) logLine('网页响应为空（pos=0），status=' + xhr.status);
      const ok = xhr.status >= 200 && xhr.status < 300;

      // 新版网页里 XHR 只拿得到 event: ready，正文走另一条 fetch 流
      const gotBody = Object.keys(st.frags).length > 0 || st.dsFrags.length > 0 || !!st.contentBuf;
      if (ok && !gotBody && !ACTIVE.fetchActive) {
        logLine('XHR 只有 ready，等 fetch 流（4 秒）');
        setTimeout(() => {
          if (ACTIVE.id === st.job && ACTIVE.round === st.round
              && !ACTIVE.fetchActive && !ACTIVE.finishedRound) {
            finishJob(st, true, null);
          }
        }, 4000);
        return;
      }
      if (!gotBody && ACTIVE.fetchActive) return;   // 交给 fetch 流收尾

      finishJob(st, ok, ok ? null : `网页接口返回 HTTP ${xhr.status}`);
    });
  }

  // 新版网页改用 fetch 流式，内容不在 XHR 里，这里补一条读取路径
  function trackFetch(resp) {
    if (ACTIVE.fetchActive) return;      // 同一轮只读一条流
    ACTIVE.fetchActive = true;
    const st = newState(ACTIVE.id);
    ACTIVE.stream = st;
    const reader = resp.body.getReader();
    const dec = new W.TextDecoder();
    (async () => {
      try {
        while (true) {
          const r = await reader.read();
          if (r.done) break;
          feedLines(st, dec.decode(r.value, { stream: true }));
        }
        feedLines(st, dec.decode());
      } catch (e) {
        logLine('fetch 读取失败: ' + (e && e.message));
      }
      if (st.done) return;
      st.done = true;
      if (!st.rawLogged) logLine('fetch 流里没有 data 帧');
      const ok = resp.ok;
      finishJob(st, ok, ok ? null : `网页接口返回 HTTP ${resp.status}`);
    })();
  }

  function emitPiece(type, piece) {
    if (!piece) return;
    if (ACTIVE.midRound) { emit('turn0', piece); return; }   // 上传设定那一轮单独回传
    const t = String(type || '').toUpperCase();
    if (t.includes('THINK') || t.includes('REASON')) emit('reasoning', piece);
    else emit('content', piece);
  }

  /** 新版网页的增量补丁：{"p":"response/fragments/-1/content","o":"APPEND","v":"字"} */
  function applyPatch(st, obj) {
    let path = obj.p;
    if (typeof path === 'string') st.lastPath = path;
    else path = st.lastPath;

    if (!path || obj.v === undefined) return;

    // 整段 response 快照：{"p":"response","v":{"response":{...}}}
    if (typeof obj.v === 'object' && obj.v && obj.v.response) {
      const r = obj.v.response;
      if (r.accumulated_token_usage != null) st.usage = r.accumulated_token_usage;
      if (Array.isArray(r.fragments)) {
        st.dsFrags = r.fragments.map(f => ({ type: String(f.type || ''), content: String(f.content || '') }));
      }
      return;
    }

    // 新增片段数组：{"p":"response/fragments","o":"APPEND","v":[{type,content}]}
    if (path === 'response/fragments' && Array.isArray(obj.v)) {
      obj.v.forEach(f => {
        if (!f || typeof f !== 'object') return;
        st.dsFrags.push({ type: String(f.type || ''), content: String(f.content || '') });
        emitPiece(f.type, String(f.content || ''));
      });
      return;
    }

    // 某个片段的内容：{"p":"response/fragments/0/content"|".../-1/content","v":"字"}
    const m = path.match(/response\/fragments\/(\d+|-1)\/content/);
    if (m && typeof obj.v === 'string') {
      const idx = m[1] === '-1' ? st.dsFrags.length - 1 : parseInt(m[1], 10);
      let frag = st.dsFrags[idx];
      if (!frag) { frag = { type: '', content: '' }; st.dsFrags[idx] = frag; }
      const op = String(obj.o || '').toUpperCase();
      if (op === 'SET' || op === 'REPLACE') {
        const old = frag.content;
        frag.content = obj.v;
        emitPiece(frag.type, obj.v.startsWith(old) ? obj.v.slice(old.length) : obj.v);
      } else {
        frag.content += obj.v;
        emitPiece(frag.type, obj.v);
      }
      return;
    }

    // 其它字段（status、message_id 等）直接忽略
  }

  function handlePayload(st, obj) {
    if (!obj || typeof obj !== 'object') return;

    // 新版补丁协议
    if (typeof obj.p === 'string' && obj.v !== undefined) {
      applyPatch(st, obj);
      return;
    }
    if (obj.p === undefined && typeof obj.v === 'string') {
      applyPatch(st, { p: st.lastPath, o: obj.o || 'APPEND', v: obj.v });
      return;
    }

    const root = obj.v !== undefined ? obj.v : obj;
    if (!root || typeof root !== 'object') return;
    const resp = root.response || root;
    if (resp.accumulated_token_usage != null) st.usage = resp.accumulated_token_usage;

    const frags = resp.fragments;
    if (Array.isArray(frags)) {
      st.dsFrags = frags.map(f => ({ type: String((f && f.type) || ''), content: String((f && f.content) || '') }));
      frags.forEach((f, i) => {
        if (!f || typeof f !== 'object') return;
        const id = f.id !== undefined ? f.id : 'i' + i;
        const prev = st.frags[id] || '';
        const cur = typeof f.content === 'string' ? f.content : '';
        if (cur === prev) return;

        // 网页有两种下发方式：累计快照（变长）和逐段增量（每段长度可能一样）
        let piece;
        if (cur.startsWith(prev)) piece = cur.slice(prev.length);
        else if (cur.length > prev.length) piece = cur.slice(prev.length);
        else piece = cur;                 // 增量片段：整段都要发，否则只留第一个字
        st.frags[id] = cur;
        emitPiece(f.type, piece);
      });
      return;
    }

    // 老版/兜底格式：response.content 直接给全量
    if (typeof resp.content === 'string') {
      const prev = st.contentBuf || '';
      if (resp.content === prev) return;
      let piece;
      if (resp.content.startsWith(prev)) piece = resp.content.slice(prev.length);
      else if (resp.content.length > prev.length) piece = resp.content.slice(prev.length);
      else piece = resp.content;
      st.contentBuf = resp.content;
      if (piece) emitPiece('CONTENT', piece);
    }
  }

  function emit(kind, text) {
    if (!text || !ACTIVE.id) return;
    if (!sendQueue.length) sendJob = ACTIVE.id;
    sendQueue.push({ kind, text, round: ACTIVE.round });
    ACTIVE.emitted += text.length;
    if (!sendTimer) sendTimer = setTimeout(flushChunks, 120);
  }

  function flushChunks() {
    sendTimer = null;
    if (!sendQueue.length || !sendJob) { sendQueue = []; sendJob = null; return; }
    const id = sendJob;
    const events = sendQueue.splice(0, sendQueue.length);
    sendJob = null;
    chain = chain.then(() => post('/bridge/chunk', { id, events }, false));
  }

  // DOM 兜底：流拦截失效（网页改版、协议变化）时，直接读页面上最后一条助手回复
  function domLastReply() {
    const sels = ['.ds-markdown--block', '[class*="ds-markdown"]', '.markdown-body'];
    for (const sel of sels) {
      let nodes;
      try { nodes = document.querySelectorAll(sel); } catch (e) { continue; }
      for (let i = nodes.length - 1; i >= 0; i--) {
        const el = nodes[i];
        const b = el.getBoundingClientRect();
        if (b.width <= 0 && b.height <= 0) continue;
        const t = (el.innerText || '').trim();
        if (t.length > 1) return t;
      }
    }
    return '';
  }

  function finishJob(st, ok, error) {
    if (canceledJob === st.job) return;      // 已取消：不再上报结束
    if (ACTIVE.id !== st.job || ACTIVE.round !== st.round) return;   // 任务/轮次已翻页，旧流收尾作废
    if (ACTIVE.finishedRound) return;        // 本轮已由另一条流收尾过，不重复放行
    if (ACTIVE.stream && ACTIVE.stream !== st) return;   // 本轮正文归新流管，旧流不收尾
    ACTIVE.ended = true;
    ACTIVE.finishedRound = true;
    if (ACTIVE.roundTimer) { clearTimeout(ACTIVE.roundTimer); ACTIVE.roundTimer = null; }

    // 流里一个字都没拿到（网页改版等）：兜底读页面上的最后一条回复
    if (ok && !ACTIVE.swallow && !ACTIVE.emitted) {
      const t = domLastReply();
      if (t) {
        logLine('流里没有正文，改读页面文本兜底',
                { action: 'job.dom_fallback', tags: ['bridge', 'job'],
                  level: 'WARN', attrs: { job: st.job.slice(0, 8), chars: t.length } });
        emit('content', t);
      }
    }
    flushChunks();
    const id = st.job;
    const waiter = ACTIVE.onRound;
    ACTIVE.onRound = null;
    if (waiter) waiter(); else ACTIVE.roundDone = true;

    if (ACTIVE.swallow) {          // 多段输入中的中间轮，不结束整个任务
      if (!ok) failJob(id, error || '网页生成失败');
      return;
    }

    const payload = { id, ok };
    if (error) payload.error = error;
    if (st.usage != null) payload.usage = st.usage;
    logLine('任务结束 ' + id.slice(0, 8) + (ok ? ' 成功' : ' 失败'),
            { action: 'job.done', tags: ['bridge', 'job'],
              level: ok ? 'INFO' : 'ERROR',
              attrs: { job: id.slice(0, 8), ok, error: error || null,
                       usage: st.usage != null ? st.usage : null } });
    chain = chain.then(() => post('/bridge/done', payload, false)).then(() => {
      if (ACTIVE.id === id) {
        ACTIVE = { id: null, stream: null };
        setStatus(ok ? '空闲，等待请求…' : '本轮失败：' + error);
      }
    });
  }

  function failJob(id, error) {
    if (canceledJob === id) return;
    flushChunks();
    const waiter = ACTIVE.onRound;
    ACTIVE.onRound = null;
    if (waiter) waiter();
    if (ACTIVE.id === id) {
      if (ACTIVE.roundTimer) { clearTimeout(ACTIVE.roundTimer); }
      ACTIVE = { id: null, stream: null };
    }
    logLine('任务失败：' + error,
            { action: 'job.fail', tags: ['bridge', 'job', 'error'],
              level: 'ERROR', attrs: { job: String(id).slice(0, 8), error } });
    chain = chain.then(() => post('/bridge/done', { id, ok: false, error }, false));
    setStatus('失败：' + error);
  }

  // ---------------------------------------------------------------- 取消任务
  function findStopButton() {
    const hits = [];
    const nodes = document.querySelectorAll('[role="button"], button');
    for (const n of nodes) {
      if (!visible(n)) continue;
      const text = ((n.getAttribute('aria-label') || '') + ' ' +
                    (n.getAttribute('title') || '') + ' ' +
                    (n.textContent || '')).toLowerCase();
      const cls = String(n.className || '').toLowerCase();
      if (text.includes('停止') || text.includes('stop') || cls.includes('stop')) hits.push(n);
    }
    if (!hits.length) return null;
    // 优先选离输入框最近的那个，避免误点页面上别的含 stop 的按钮
    const ta = findInput();
    if (!ta) return hits[0];
    const tr = ta.getBoundingClientRect();
    const tx = tr.left + tr.width / 2, ty = tr.top + tr.height / 2;
    let best = hits[0], bestD = Infinity;
    for (const n of hits) {
      const b = n.getBoundingClientRect();
      const d = Math.hypot(b.left + b.width / 2 - tx, b.top + b.height / 2 - ty);
      if (d < bestD) { bestD = d; best = n; }
    }
    return best;
  }

  /** 先 abort 拦到的请求，再点网页自带的“停止生成”，两条腿一起停。 */
  function stopWebAnswer() {
    const marks = [];
    try { if (ACTIVE.abort) { ACTIVE.abort.abort(); marks.push('abort'); } } catch (e) { /* ignore */ }
    try { if (ACTIVE.abortXhr) { ACTIVE.abortXhr.abort(); marks.push('abort-xhr'); } } catch (e) { /* ignore */ }
    const btn = findStopButton();
    if (btn) {
      try { btn.click(); marks.push('click-stop'); } catch (e) { /* ignore */ }
    } else if (!marks.length) {
      // 取消发生在“刚点发送、流还没建立”的瞬间：稍后再找一次停止按钮
      setTimeout(() => {
        const b = findStopButton();
        if (b) { try { b.click(); } catch (e) { /* ignore */ } }
      }, 600);
    }
    return marks.join('+') || 'none';
  }

  function cancelActive(jobId) {
    if (ACTIVE.id !== jobId) return;
    canceledJob = jobId;
    // 释放 waitRound()，否则取消发生在中间轮时 runJob 会一直挂住
    const waiter = ACTIVE.onRound;
    ACTIVE.onRound = null;
    if (waiter) waiter(); else ACTIVE.roundDone = true;
    if (sendTimer) { clearTimeout(sendTimer); sendTimer = null; }
    if (ACTIVE.roundTimer) { clearTimeout(ACTIVE.roundTimer); ACTIVE.roundTimer = null; }
    sendQueue = [];
    sendJob = null;
    const how = stopWebAnswer();
    ACTIVE = { id: null, stream: null };
    logLine('已取消任务 ' + jobId.slice(0, 8) + '（' + how + '）',
            { action: 'job.cancel', tags: ['bridge', 'job', 'cancel'], level: 'WARN',
              attrs: { job: jobId.slice(0, 8), strategy: how } });
    chain = chain.then(() => post('/bridge/done',
      { id: jobId, ok: false, error: '已取消', canceled: true }, false));
    setStatus('已取消');
  }

  /** 任务执行期间挂一个长轮询，服务端一取消就立刻停网页生成。 */
  function watchCancel(jobId) {
    if (!cfg.running) return;
    const gen = pollGen;
    const alive = () => cfg.running && gen === pollGen && ACTIVE.id === jobId;
    try {
      GM_xmlhttpRequest({
        method: 'GET',
        url: BASE() + '/bridge/cancel?job=' + encodeURIComponent(jobId),
        headers: { 'X-Bridge-Key': cfg.key },
        timeout: 12000,
        onload: r => {
          if (!alive()) return;
          if (r.status === 200) {
            let d = null;
            try { d = JSON.parse(r.responseText); } catch (e) { /* ignore */ }
            if (d && d.cancel) { cancelActive(jobId); return; }
          }
          setTimeout(() => { if (alive()) watchCancel(jobId); }, 300);
        },
        onerror: () => {
          if (alive()) setTimeout(() => { if (alive()) watchCancel(jobId); }, 1000);
        },
        ontimeout: () => { if (alive()) watchCancel(jobId); }
      });
    } catch (e) { /* ignore */ }
  }

  // ---------------------------------------------------------------- 与本地服务通信
  function post(path, body, needReply) {
    return new Promise(resolve => {
      const req = {
        method: 'POST',
        url: BASE() + path,
        headers: { 'Content-Type': 'application/json', 'X-Bridge-Key': cfg.key },
        data: JSON.stringify(body),
        timeout: 15000,
        onload: r => resolve(needReply ? r : true),
        onerror: () => resolve(needReply ? null : false),
        ontimeout: () => resolve(needReply ? null : false)
      };
      try { GM_xmlhttpRequest(req); } catch (e) { resolve(null); }
    });
  }

  async function resetTurn() {
    await new Promise(resolve => {
      try {
        GM_xmlhttpRequest({
          method: 'POST',
          url: BASE() + '/bridge/reset',
          headers: { 'Content-Type': 'application/json', 'X-Bridge-Key': cfg.key },
          data: '{}',
          timeout: 8000,
          onload: resolve, onerror: resolve, ontimeout: resolve
        });
      } catch (e) { resolve(); }
    });
  }

  function poll() {
    if (!cfg.running) return;
    const gen = pollGen;
    const alive = () => cfg.running && gen === pollGen;
    if (ACTIVE.id) { setTimeout(() => { if (alive()) poll(); }, 500); return; }

    try {
      GM_xmlhttpRequest({
        method: 'GET',
        url: BASE() + '/bridge/next',
        headers: { 'X-Bridge-Key': cfg.key },
        timeout: 25000,
        onload: r => {
          if (!alive()) return;
          if (r.status === 401) {
            setStatus('Key 不一致：面板里的 Key 与服务端不同');
            setTimeout(() => { if (alive()) poll(); }, 2000);
            return;
          }
          if (r.status === 204) { setTimeout(poll, 300); return; }
          let job = null;
          try { job = JSON.parse(r.responseText); } catch (e) { /* ignore */ }
          if (!job || !job.id) { setTimeout(poll, 300); return; }
          runJob(job).finally(() => { if (alive()) setTimeout(poll, 200); });
        },
        onerror: () => {
          if (!alive()) return;
          setStatus('本地服务未连接（检查服务是否在跑、端口是否一致）');
          setTimeout(() => { if (alive()) poll(); }, 1500);
        },
        ontimeout: () => { if (alive()) setTimeout(poll, 200); }
      });
    } catch (e) {
      setStatus('请求本地服务失败：' + e.message);
      setTimeout(() => { if (alive()) poll(); }, 1500);
    }
  }

  // ---------------------------------------------------------------- 执行一轮
  async function runJob(job) {
    const prompts = job.prompts || [];
    sendQueue = [];
    sendJob = null;
    if (sendTimer) { clearTimeout(sendTimer); sendTimer = null; }
    canceledJob = null;
    ACTIVE = { id: job.id, stream: null, onRound: null, roundDone: false, round: 0,
               swallow: false, midRound: false, seq: 0, fetchActive: false, ended: false,
               finishedRound: false, emitted: 0, roundTimer: null, abort: null, abortXhr: null };
    setStatus('执行中…');
    watchCancel(job.id);
    logLine('任务 ' + job.id.slice(0, 8),
            { action: 'job.start', tags: ['bridge', 'job'],
              attrs: { job: job.id.slice(0, 8), prompts: prompts.length,
                       files: (job.files || []).length,
                       new_chat: !!job.new_chat } });

    try {
      if (job.new_chat) {            // 上下文压缩：网关要求先换一个全新的网页对话
        setStatus('正在开启新对话…');
        await openNewChat();
        setStatus('执行中…');
      }
      for (let i = 0; i < prompts.length; i++) {
        if (ACTIVE.id !== job.id) {  // 上一轮失败时不再继续往网页里注入后续内容
          logLine('任务已结束，停止后续轮次',
                  { action: 'job.abort', tags: ['bridge', 'job'], level: 'WARN' });
          return;
        }
        const last = i === prompts.length - 1;
        ACTIVE.round = i;
        ACTIVE.swallow = !last;      // 中间轮不结束整个任务
        ACTIVE.midRound = !last;     // 中间轮（上传设定）的内容以 turn0 回传
        ACTIVE.stream = null;
        ACTIVE.fetchActive = false;  // 每轮各自接管一条流
        ACTIVE.ended = false;
        ACTIVE.finishedRound = false;   // 本轮尚未收尾：旧流的迟到收尾会被拦下
        ACTIVE.emitted = 0;             // 本轮流里已吐出的字数（0 时收尾走 DOM 兜底）
        ACTIVE.onRound = null;
        ACTIVE.roundDone = false;
        if (ACTIVE.roundTimer) clearTimeout(ACTIVE.roundTimer);
        // 轮次看门狗：流挂起/页面卡死导致这一轮永远不结束时，按失败收尾，
        // 释放 waitRound 并让 poll() 恢复领任务，桥不会永久停摆
        ACTIVE.roundTimer = setTimeout(() => {
          if (ACTIVE.id === job.id && !ACTIVE.finishedRound) {
            failJob(job.id, '这一轮超过 330 秒没有结束（网页卡住或流挂起）');
          }
        }, ROUND_TIMEOUT);
        if (i === 0 && job.files && job.files.length) {
          await attachFiles(job.files);
          logLine('附件已附加 ' + job.files.length + ' 个',
                  { action: 'job.attach', tags: ['bridge', 'job'],
                    attrs: { job: job.id.slice(0, 8), files: job.files.length } });
        }
        armWatchdog(job.id, (job.files && job.files.length) ? 60000 : 20000);
        logLine('第 ' + (i + 1) + '/' + prompts.length + ' 轮注入 ' + prompts[i].length + ' 字',
                { action: 'job.round', tags: ['bridge', 'job'],
                  attrs: { job: job.id.slice(0, 8), round: i + 1,
                           total: prompts.length, chars: prompts[i].length } });
        await injectPrompt(prompts[i]);
        if (!last) {
          await waitRound();
          logLine('第 ' + (i + 1) + ' 轮完成',
                  { action: 'job.round_done', tags: ['bridge', 'job'],
                    attrs: { job: job.id.slice(0, 8), round: i + 1 } });
          if (ACTIVE.id !== job.id) return;
        }
      }
    } catch (e) {
      logLine('异常：' + (e && e.message ? e.message : e),
              { action: 'job.error', tags: ['bridge', 'job', 'error'],
                level: 'ERROR', attrs: { job: job.id.slice(0, 8),
                                         error: String(e && e.message ? e.message : e) } });
      if (ACTIVE.id === job.id) failJob(job.id, String(e && e.message ? e.message : e));
    }
  }

  function armWatchdog(id, timeout) {
    const my = ++ACTIVE.seq;
    setTimeout(() => {
      if (ACTIVE.id === id && ACTIVE.seq === my && !ACTIVE.stream) {
        failJob(id, '页面没有发出请求，可能是输入框/发送按钮定位失败');
      }
    }, timeout || 20000);
  }

  function waitRound() {
    return new Promise(resolve => {
      if (ACTIVE.roundDone) { ACTIVE.roundDone = false; resolve(); return; }
      ACTIVE.onRound = resolve;
    });
  }

  const sleep = ms => new Promise(r => setTimeout(r, ms));

  async function waitFor(cond, timeout, step) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      try { if (cond()) return true; } catch (e) { /* ignore */ }
      await sleep(step || 150);
    }
    return false;
  }

  // ---------------------------------------------------------------- 开启新对话（上下文压缩用）
  const NEW_CHAT_LABELS = ['开启新对话', '新对话', 'New chat', 'New Chat'];

  function visible(el) {
    const b = el.getBoundingClientRect();
    return b.width > 0 && b.height > 0;
  }

  function findNewChatButton() {
    const nodes = Array.from(document.querySelectorAll('[role="button"], button, a, div, span'));
    const hits = nodes.filter(n => {
      const t = (n.textContent || '').trim();
      return NEW_CHAT_LABELS.includes(t) && visible(n);
    });
    // 外层包装的文字和内层一样：只留最里面的那个，点击会冒泡到真正的按钮
    const inner = hits.filter(n => !hits.some(m => m !== n && n.contains(m)));
    if (inner.length) return inner[0];
    const byLabel = document.querySelector('[aria-label*="新对话"], [aria-label*="New chat"]');
    return byLabel && visible(byLabel) ? byLabel : null;
  }

  async function openNewChat() {
    const before = W.location.href;
    const btn = findNewChatButton();
    if (!btn) {
      throw new Error('找不到“开启新对话”按钮（侧边栏可能被折叠，或网页改版了）');
    }
    logLine('点击“开启新对话”');
    btn.click();
    // 已有对话的地址形如 /a/chat/s/<id>；点击成功后地址会变化
    const wasInChat = /\/a\/chat\/s\//.test(before);
    if (wasInChat) {
      const ok = await waitFor(() => W.location.href !== before, 8000);
      if (!ok) throw new Error('点了“开启新对话”但页面没有切换');
    } else {
      await sleep(1200);
    }
    const ready = await waitFor(() => !!findInput() && !!document.querySelector('input[type="file"]'), 6000);
    if (!ready) throw new Error('新对话页面没有加载出输入框');
    await sleep(600);
    logLine('新对话已就绪 ' + W.location.pathname);
  }

  function findInput() {
    const sels = [
      'textarea[placeholder*="发送消息"]',
      '#root textarea',
      'textarea[autocomplete="off"]',
      'textarea'
    ];
    for (const s of sels) {
      const el = document.querySelector(s);
      if (el && el.getBoundingClientRect().width > 0) return el;
    }
    return null;
  }

  async function injectPrompt(text) {
    const ta = findInput();
    if (!ta) throw new Error('找不到输入框');

    ta.focus();
    const desc = Object.getOwnPropertyDescriptor(W.HTMLTextAreaElement.prototype, 'value');
    if (desc && desc.set) {
      desc.set.call(ta, '');
      ta.dispatchEvent(new W.Event('input', { bubbles: true }));
      desc.set.call(ta, text);
    } else {
      ta.value = text;
    }
    ta.dispatchEvent(new W.Event('input', { bubbles: true, composed: true }));
    ta.dispatchEvent(new W.Event('change', { bubbles: true }));

    await sleep(90);
    const btn = findSendButton();
    if (btn) {
      btn.click();
    } else {
      for (const type of ['keydown', 'keypress', 'keyup']) {
        ta.dispatchEvent(new W.KeyboardEvent(type, {
          key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true
        }));
      }
    }
  }

  function findSendButton() {
    const nodes = document.querySelectorAll('[role="button"]');
    for (const n of nodes) {
      const cls = String(n.className || '');
      if (!cls.includes('ds-button--circle') || !cls.includes('ds-button--primary')) continue;
      if (cls.includes('ds-button--disabled')) continue;
      const box = n.getBoundingClientRect();
      if (box.width > 0 && box.height > 0) return n;
    }
    return null;
  }

  async function attachFiles(files) {
    const input = document.querySelector('input[type="file"][multiple]')
      || document.querySelector('#root input[type="file"]')
      || document.querySelector('input[type="file"]');
    if (!input) throw new Error('找不到文件上传控件（无法附加图片）');

    const dt = new W.DataTransfer();
    for (const f of files) {
      if (!f || !f.b64) continue;
      const blob = base64ToBlob(f.b64, f.mime || 'application/octet-stream');
      dt.items.add(new W.File([blob], f.name || 'file.bin', { type: f.mime || 'application/octet-stream' }));
    }
    input.files = dt.files;
    input.dispatchEvent(new W.Event('change', { bubbles: true }));
    logLine(`已附加 ${files.length} 个文件，等待上传…`);
    await sleep(1500 + 800 * Math.max(0, files.length - 1));   // 给网页留出上传时间
  }

  function base64ToBlob(b64, mime) {
    const bin = W.atob(b64);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return new W.Blob([arr], { type: mime });
  }

  // ---------------------------------------------------------------- 悬浮面板
  let statusEl, logEl, startBtn, portInput;

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text;
  }

  function logLine(text, extra) {
    if (logEl) logEl.textContent = `${new Date().toLocaleTimeString()}  ${text}`;
    const x = extra || {};
    const attrs = Object.assign({
      page: location.pathname,
      job: ACTIVE.id ? ACTIVE.id.slice(0, 8) : null,
    }, x.attrs || {});
    try {
      post('/bridge/log', {
        msg: text,
        level: x.level || 'INFO',
        action: x.action || 'bridge.log',
        tags: x.tags || ['bridge'],
        attrs,
      }, false);
    } catch (e) { /* ignore */ }
  }

  function buildUI() {
    if (document.getElementById('ds-bridge-panel')) return;

    const panel = document.createElement('div');
    panel.id = 'ds-bridge-panel';
    panel.style.cssText = [
      'position:fixed', 'right:18px', 'bottom:18px', 'z-index:2147483647',
      'width:236px', 'padding:12px', 'border-radius:12px',
      'background:rgba(24,26,32,.94)', 'color:#e6e6e6',
      'font:12px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif',
      'box-shadow:0 8px 28px rgba(0,0,0,.45)', 'backdrop-filter:blur(8px)',
      'border:1px solid rgba(255,255,255,.12)'
    ].join(';');

    panel.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
        <b style="font-size:13px">DS Web 桥</b>
        <span data-role="dot" style="width:8px;height:8px;border-radius:50%;background:#888;display:inline-block"></span>
      </div>
      <div style="display:flex;gap:6px;margin-bottom:6px">
        <label style="flex:0 0 auto;opacity:.7;align-self:center">端口</label>
        <input data-role="port" type="number" style="flex:1;min-width:0;background:#111;color:#eee;border:1px solid #333;border-radius:6px;padding:3px 6px" />
      </div>
      <div style="display:flex;gap:6px;margin-bottom:8px">
        <label style="flex:0 0 auto;opacity:.7;align-self:center">Key</label>
        <input data-role="key" type="text" style="flex:1;min-width:0;background:#111;color:#eee;border:1px solid #333;border-radius:6px;padding:3px 6px" />
      </div>
      <button data-role="toggle" style="width:100%;padding:6px 0;border:0;border-radius:8px;background:#4d6bfe;color:#fff;font-weight:600;cursor:pointer">启动</button>
      <div data-role="status" style="margin-top:8px;opacity:.85">未启动</div>
      <div data-role="log" style="margin-top:4px;opacity:.55;font-size:11px;min-height:16px"></div>
    `;
    document.documentElement.appendChild(panel);

    const q = s => panel.querySelector(s);
    portInput = q('[data-role="port"]');
    const keyInput = q('[data-role="key"]');
    const dot = q('[data-role="dot"]');
    statusEl = q('[data-role="status"]');
    logEl = q('[data-role="log"]');
    startBtn = q('[data-role="toggle"]');

    portInput.value = cfg.port;
    keyInput.value = cfg.key;

    portInput.addEventListener('change', () => {
      cfg.port = parseInt(portInput.value, 10) || 8788;
      store.set('port', cfg.port);
    });
    keyInput.addEventListener('change', () => {
      cfg.key = keyInput.value.trim() || 'sk-webds';
      store.set('key', cfg.key);
    });

    startBtn.addEventListener('click', async () => {
      if (cfg.running) {
        cfg.running = false;
        ACTIVE = { id: null, stream: null };
        startBtn.textContent = '启动';
        dot.style.background = '#888';
        setStatus('已停止');
        logLine('已停止');
        return;
      }

      cfg.port = parseInt(portInput.value, 10) || 8788;
      cfg.key = keyInput.value.trim() || 'sk-webds';
      store.set('port', cfg.port);
      store.set('key', cfg.key);

      await resetTurn();
      cfg.running = true;
      pollGen++;
      startBtn.textContent = '停止';
      dot.style.background = '#3ddc84';
      setStatus('已启动，等待请求…');
      logLine('已启动，服务端 = ' + BASE());
      poll();
    });

    setStatus('未启动（先手动开一个新对话，再点启动）');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', buildUI, { once: true });
  } else {
    buildUI();
  }
})();
