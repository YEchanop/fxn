/* 账号与云同步：QQ 邮箱验证码登录 + 按账号同步页面数据
 * 由 index.html / music.html / payment.html 共同引用。
 */
(function () {
  'use strict';

  var SYNC_KEYS = [
    'tplStudio.templates.v1',
    'tplStudio.categories.v1',
    'tplStudio.profile',
    'tplStudio.widgetStack.v1',
    'tplStudio.widgetStackName',
    'tplStudio.music.sources',
    'tplStudio.music.library',
    'tplStudio.music.settings',
    'tplStudio.music.favorites',
    'tplStudio.music.favMeta',
    'tplStudio.music.onlineConfig',
    'tplStudio.pay.accounts',
    'tplStudio.pay.records',
    'tplStudio.theme',
    'tplStudio.weatherCity'
  ];
  var META_KEY = 'tplStudio.sync.meta';
  var OWNER_KEY = 'tplStudio.sync.owner';
  var EMAIL_KEY = 'tplStudio.sync.email';
  var HTTP_OK = location.protocol === 'http:' || location.protocol === 'https:';

  var state = { user: null, access: null, open: false, syncing: false, lastSync: 0, countdown: 0, timer: 0 };
  var origSet = Storage.prototype.setItem;
  var origRemove = Storage.prototype.removeItem;

  // ---------- 本地时间戳 ----------
  function getMeta() {
    try { return JSON.parse(localStorage.getItem(META_KEY) || '{}') || {}; } catch (e) { return {}; }
  }
  function setMeta(m) {
    try { origSet.call(localStorage, META_KEY, JSON.stringify(m)); } catch (e) {}
  }
  function markDirty(key) {
    var m = getMeta();
    m[key] = Date.now();
    setMeta(m);
    if (state.user) schedulePush();
  }

  Storage.prototype.setItem = function (k, v) {
    origSet.call(this, k, v);
    try {
      if (this === window.localStorage && SYNC_KEYS.indexOf(k) >= 0) markDirty(k);
    } catch (e) {}
  };
  Storage.prototype.removeItem = function (k) {
    origRemove.call(this, k);
    try {
      if (this === window.localStorage && SYNC_KEYS.indexOf(k) >= 0) markDirty(k);
    } catch (e) {}
  };

  function applyRemote(key, value) {
    origSet.call(localStorage, key, value);
  }
  function localGet(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
  }

  // ---------- 同步 ----------
  function schedulePush() {
    if (state.timer) clearTimeout(state.timer);
    state.timer = setTimeout(function () { state.timer = 0; push(); }, 1200);
  }

  function push() {
    if (!state.user) return Promise.resolve();
    var meta = getMeta();
    var items = {};
    SYNC_KEYS.forEach(function (k) {
      var ts = Number(meta[k] || 0);
      if (!ts) return;
      items[k] = { v: localGet(k), ts: ts };
    });
    if (!Object.keys(items).length) return Promise.resolve();
    return fetch('/api/sync', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: items })
    }).then(function (r) { return r.json(); }).then(function (res) {
      if (!res || !res.ok) throw new Error((res && res.message) || '同步失败');
      state.lastSync = Date.now();
      render();
    }).catch(function (err) {
      state.err = err.message || '同步失败';
      render();
      setTimeout(function () { if (state.user && !state.syncing) push(); }, 10000);
    });
  }

  function fullSync() {
    if (!state.user || state.syncing) return Promise.resolve();
    state.syncing = true;
    render();
    return fetch('/api/sync', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || !res.ok) throw new Error((res && res.message) || '同步失败');
        state.access = res.access || state.access;
        var items = res.items || {};
        var meta = getMeta();
        var applied = 0;
        SYNC_KEYS.forEach(function (k) {
          var row = items[k];
          var local = localGet(k);
          if (row && typeof row.v === 'string') {
            if (Number(row.ts || 0) > Number(meta[k] || 0)) {
              applyRemote(k, row.v);
              meta[k] = Number(row.ts || 0);
              applied++;
            }
          } else if (local !== null && !meta[k]) {
            // 服务端还没有这条：把本机已有数据带上
            meta[k] = Date.now();
          }
        });
        setMeta(meta);
        state.syncing = false;
        if (applied > 0) {
          // 立刻刷新，避免页面用内存里的旧数据覆盖刚写入的云端数据
          try { sessionStorage.setItem('fxacc.justSynced', '1'); } catch (e) {}
          location.reload();
          return;
        }
        return push().then(function () {
          state.lastSync = Date.now();
          render();
        });
      })
      .catch(function (err) {
        state.syncing = false;
        state.err = err.message || '同步失败';
        render();
      });
  }

  // ---------- 接口 ----------
  function api(path, body) {
    return fetch(path, {
      method: body ? 'POST' : 'GET',
      credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined
    }).catch(function (err) {
      var m = String((err && err.message) || '');
      if (/Failed to fetch|NetworkError|Load failed/i.test(m) || err instanceof TypeError) {
        throw new Error('无法连接本地服务，请确认 serve.py 已启动并访问 http://127.0.0.1:30461');
      }
      throw err;
    }).then(function (r) { return r.json(); });
  }

  // 对外暴露账号状态，供页面判断管理员权限
  function publishAccount() {
    try {
      window.FxAccount = {
        getUser: function () { return state.user; },
        isAdmin: function () { return !!(state.user && state.user.is_admin); },
        refresh: refreshMe
      };
      document.dispatchEvent(new CustomEvent('fx-account-change', { detail: { user: state.user } }));
    } catch (e) {}
  }

  function refreshMe() {
    if (!HTTP_OK) { render(); return; }
    api('/api/auth/me').then(function (res) {
      if (res && res.ok) {
        state.user = res.user || null;
        state.access = res.access || null;
        if (state.user) {
          var owner = localGet(OWNER_KEY);
          if (owner !== state.user.email) {
            origSet.call(localStorage, OWNER_KEY, state.user.email);
            setMeta({});
          }
          fullSync();
        }
      }
      publishAccount();
      render();
    }).catch(function () { publishAccount(); render(); });
  }

  // ---------- 界面 ----------
  function el(html) {
    var d = document.createElement('div');
    d.innerHTML = html.trim();
    return d.firstChild;
  }

  var CSS = [
    '.fxacc-btn{position:fixed;right:18px;bottom:18px;z-index:32000;width:44px;height:44px;border-radius:50%;',
    'border:1px solid var(--border,#e4e7ef);background:var(--surface,#fff);color:var(--text,#111827);',
    'box-shadow:0 6px 20px -8px rgba(17,24,39,.45);cursor:pointer;display:grid;place-items:center;transition:.18s}',
    '.fxacc-btn:hover{transform:translateY(-2px);border-color:var(--accent-border,rgba(99,102,241,.35))}',
    '.fxacc-btn svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}',
    '.fxacc-btn.on{background:linear-gradient(135deg,var(--accent,#6366f1),var(--accent-2,#8b5cf6));color:#fff;border-color:transparent}',
    '.fxacc-dot{position:absolute;right:2px;bottom:2px;width:11px;height:11px;border-radius:50%;background:#22c55e;border:2px solid var(--surface,#fff)}',
    '.fxacc-panel{position:fixed;right:18px;bottom:74px;z-index:32001;width:340px;max-width:calc(100vw - 28px);',
    'background:var(--surface,#fff);color:var(--text,#111827);border:1px solid var(--border,#e4e7ef);border-radius:16px;',
    'box-shadow:0 24px 60px -24px rgba(17,24,39,.55);padding:16px;font-size:13px;line-height:1.55;display:none}',
    '.fxacc-panel.show{display:block}',
    '.fxacc-head{display:flex;align-items:center;gap:8px;margin-bottom:10px}',
    '.fxacc-head strong{font-size:14px}',
    '.fxacc-head .fxacc-x{margin-left:auto;border:none;background:transparent;color:var(--muted,#6b7280);cursor:pointer;font-size:16px;line-height:1}',
    '.fxacc-field{display:flex;gap:6px;margin-bottom:8px}',
    '.fxacc-input{flex:1;min-width:0;padding:8px 10px;border:1px solid var(--border,#e4e7ef);border-radius:9px;',
    'background:var(--surface-2,#f7f8fc);color:var(--text,#111827);font:inherit;font-size:13px;outline:none}',
    '.fxacc-input:focus{border-color:var(--accent,#6366f1)}',
    '.fxacc-btn2{padding:8px 12px;border-radius:9px;border:1px solid var(--border,#e4e7ef);background:var(--surface-2,#f7f8fc);',
    'color:var(--text,#111827);font:inherit;font-size:12.5px;font-weight:600;cursor:pointer;white-space:nowrap}',
    '.fxacc-btn2:hover{border-color:var(--accent-border,rgba(99,102,241,.35))}',
    '.fxacc-btn2:disabled{opacity:.55;cursor:not-allowed}',
    '.fxacc-btn2.primary{background:linear-gradient(135deg,var(--accent,#6366f1),var(--accent-2,#8b5cf6));color:#fff;border-color:transparent}',
    '.fxacc-btn2.block{width:100%}',
    '.fxacc-hint{color:var(--muted,#6b7280);font-size:11.5px;margin:6px 0 10px}',
    '.fxacc-msg{font-size:12px;margin:8px 0 0;min-height:16px}',
    '.fxacc-msg.err{color:var(--danger,#e5484d)}',
    '.fxacc-msg.ok{color:#16a34a}',
    '.fxacc-row{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 0;font-size:12.5px}',
    '.fxacc-row span{color:var(--muted,#6b7280)}',
    '.fxacc-qr{margin:10px auto 6px;width:132px;height:132px;background:#fff;border-radius:10px;padding:6px;border:1px solid var(--border,#e4e7ef)}',
    '.fxacc-qr img{width:100%;height:100%;display:block}',
    '.fxacc-link{word-break:break-all;font-size:11.5px;color:var(--text,#111827);background:var(--surface-2,#f7f8fc);',
    'border:1px solid var(--border,#e4e7ef);border-radius:8px;padding:6px 8px;margin-top:6px}',
    '.fxacc-sep{height:1px;background:var(--border,#e4e7ef);margin:12px 0}',
    '.fxacc-toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);z-index:32002;',
    'background:rgba(17,24,39,.92);color:#fff;padding:9px 16px;border-radius:10px;font-size:12.5px;',
    'opacity:0;transition:opacity .2s;pointer-events:none;max-width:80vw;text-align:center}',
    '.fxacc-toast.show{opacity:1}'
  ].join('');

  var ICON_USER = '<svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.6-6.5 8-6.5s8 2.5 8 6.5"/></svg>';

  var root, panel, msgBox, toastEl;

  function toast(text) {
    if (!toastEl) {
      toastEl = el('<div class="fxacc-toast"></div>');
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = text;
    toastEl.classList.add('show');
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { toastEl.classList.remove('show'); }, 2400);
  }

  function setMsg(text, kind) {
    state.msg = text || '';
    state.msgKind = kind || '';
    if (!msgBox) return;
    msgBox.textContent = state.msg;
    msgBox.className = 'fxacc-msg' + (kind ? ' ' + kind : '');
  }

  function timeText(ts) {
    if (!ts) return '尚未同步';
    var d = new Date(ts);
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function render() {
    if (!root) return;
    root.className = 'fxacc-btn' + (state.user ? ' on' : '');
    root.title = state.user ? ('已登录 ' + state.user.email) : '账号与同步';
    root.innerHTML = (state.user ? ICON_USER + '<span class="fxacc-dot"></span>' : ICON_USER);
    if (!panel) return;

    var access = state.access || {};
    var html = '';
    html += '<div class="fxacc-head"><strong>账号与同步</strong><button class="fxacc-x" data-act="close">×</button></div>';

    if (!HTTP_OK) {
      html += '<div class="fxacc-hint">当前是以本地文件方式打开，账号同步需要启动 serve.py 后通过 http://127.0.0.1:30461 访问。</div>';
    } else if (state.user) {
      html += '<div class="fxacc-row"><span>账号</span><b>' + esc(state.user.email) + (state.user.is_admin ? ' · 管理员' : '') + '</b></div>';
      html += '<div class="fxacc-row"><span>状态</span><b>' + (state.syncing ? '同步中…' : (state.err ? '待重试' : '已同步')) + '</b></div>';
      html += '<div class="fxacc-row"><span>上次同步</span><b>' + timeText(state.lastSync) + '</b></div>';
      html += '<div class="fxacc-field" style="margin-top:10px">';
      html += '<button class="fxacc-btn2 primary" style="flex:1" data-act="sync">立即同步</button>';
      html += '<button class="fxacc-btn2" data-act="logout">退出登录</button></div>';
      if (access.lan) {
        html += '<div class="fxacc-sep"></div><div class="fxacc-hint" style="margin:0">手机访问（同一 WiFi 扫码）</div>';
        html += '<div class="fxacc-qr"><img alt="二维码" src="/api/qr?text=' + encodeURIComponent(access.lan + '/index.html') + '"></div>';
        html += '<div class="fxacc-link">' + esc(access.lan) + '/index.html</div>';
        html += '<button class="fxacc-btn2 block" style="margin-top:6px" data-act="copy" data-url="' + esc(access.lan) + '">复制手机访问地址</button>';
        if (access.public) {
          html += '<div class="fxacc-link" style="margin-top:6px">公网：' + esc(access.public) + '</div>';
        }
      }
      html += '<div class="fxacc-hint" style="margin-top:10px">同一账号在手机登录后即可看到这里的数据；本地音乐文件本身不会上传。</div>';
      html += '<div class="fxacc-msg' + (state.msgKind ? ' ' + state.msgKind : '') + '">' + esc(state.msg || '') + '</div>';
    } else {
      html += '<div class="fxacc-hint">使用 QQ 邮箱接收 6 位验证码登录，同一账号可在手机端同步。</div>';
      html += '<div class="fxacc-field"><input class="fxacc-input" data-field="email" type="email" placeholder="QQ 邮箱，如 123456@qq.com" value="' + esc(localGet(EMAIL_KEY) || '') + '"></div>';
      html += '<div class="fxacc-field"><input class="fxacc-input" data-field="code" type="text" inputmode="numeric" maxlength="6" placeholder="6 位验证码">';
      html += '<button class="fxacc-btn2" data-act="code">发送验证码</button></div>';
      html += '<button class="fxacc-btn2 primary block" data-act="login">登录 / 注册</button>';
      html += '<div class="fxacc-msg' + (state.msgKind ? ' ' + state.msgKind : '') + '">' + esc(state.msg || '') + '</div>';
    }

    panel.innerHTML = html;
    msgBox = panel.querySelector('.fxacc-msg');

    panel.querySelectorAll('[data-act]').forEach(function (b) {
      b.addEventListener('click', function () {
        var act = b.getAttribute('data-act');
        if (act === 'close') togglePanel(false);
        else if (act === 'sync') { setMsg(''); state.err = ''; fullSync(); }
        else if (act === 'logout') doLogout();
        else if (act === 'copy') copyText(b.getAttribute('data-url'));
        else if (act === 'code') sendCode(b);
        else if (act === 'login') doLogin();
      });
    });
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function valueOf(name) {
    var n = panel.querySelector('[data-field="' + name + '"]');
    return n ? String(n.value || '').trim() : '';
  }

  function setField(name, v) {
    var n = panel.querySelector('[data-field="' + name + '"]');
    if (n) n.value = v;
  }

  function copyText(text) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { toast('已复制：' + text); });
    } else {
      toast(text);
    }
  }

  function sendCode(btn) {
    var email = valueOf('email');
    if (!email) { setMsg('请先填写 QQ 邮箱', 'err'); return; }
    btn.disabled = true;
    setMsg('正在发送…');
    api('/api/auth/code', { email: email }).then(function (res) {
      if (!res.ok) throw new Error(res.message || '发送失败');
      setMsg('验证码已发送到 ' + email + '，10 分钟内有效', 'ok');
      var left = 60;
      btn.textContent = left + ' 秒';
      var t = setInterval(function () {
        left--;
        if (left <= 0) {
          clearInterval(t);
          btn.disabled = false;
          btn.textContent = '重新发送';
        } else {
          btn.textContent = left + ' 秒';
        }
      }, 1000);
    }).catch(function (err) {
      btn.disabled = false;
      setMsg(err.message, 'err');
    });
  }

  function doLogin() {
    var email = valueOf('email');
    var code = valueOf('code');
    if (!email) { setMsg('请先填写 QQ 邮箱', 'err'); return; }
    if (!code) { setMsg('请填写验证码', 'err'); return; }
    setMsg('正在登录…');
    api('/api/auth/login', { email: email, code: code }).then(function (res) {
      if (!res.ok) throw new Error(res.message || '登录失败');
      state.user = res.user;
      state.access = res.access || state.access;
      state.msg = '';
      state.msgKind = '';
      state.err = '';
      origSet.call(localStorage, EMAIL_KEY, state.user.email);
      origSet.call(localStorage, OWNER_KEY, state.user.email);
      setMeta({});
      publishAccount();
      render();
      toast('登录成功：' + state.user.email);
      fullSync();
    }).catch(function (err) {
      setMsg(err.message, 'err');
    });
  }

  function doLogout() {
    api('/api/auth/logout', {}).then(function () {
      state.user = null;
      state.err = '';
      state.lastSync = 0;
      publishAccount();
      render();
      toast('已退出登录');
    });
  }

  function togglePanel(force) {
    state.open = typeof force === 'boolean' ? force : !state.open;
    if (panel) panel.classList.toggle('show', state.open);
    if (state.open) render();
  }

  function mount() {
    var style = document.createElement('style');
    style.textContent = CSS;
    document.head.appendChild(style);

    root = el('<button class="fxacc-btn" type="button">' + ICON_USER + '</button>');
    panel = el('<div class="fxacc-panel" role="dialog" aria-label="账号与同步"></div>');
    document.body.appendChild(root);
    document.body.appendChild(panel);

    root.addEventListener('click', function () { togglePanel(); });
    document.addEventListener('click', function (e) {
      if (!state.open) return;
      if (panel.contains(e.target) || root.contains(e.target)) return;
      togglePanel(false);
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && state.open) togglePanel(false);
    });

    render();
    refreshMe();

    try {
      if (sessionStorage.getItem('fxacc.justSynced')) {
        sessionStorage.removeItem('fxacc.justSynced');
        toast('已同步云端数据');
      }
    } catch (e) {}

    // 页面从后台回到前台时补一次同步
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden && state.user) fullSync();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount);
  } else {
    mount();
  }
})();
