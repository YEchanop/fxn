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
    'tplStudio.music.playlists',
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

  // ---------- 账号数据隔离 ----------
  // 同一浏览器切换账号时，把本地同步数据按账号暂存/恢复，避免上一个账号的
  // 音乐库、收藏、歌单等出现在另一个账号下。
  var SCOPE_KEY = 'tplStudio.scope.active';

  function readScopeSnapshot(scope) {
    try { return JSON.parse(localGet(SCOPE_KEY + '.' + scope) || 'null'); } catch (e) { return null; }
  }
  function saveScopeSnapshot(scope) {
    var values = {};
    SYNC_KEYS.forEach(function (k) {
      var v = localGet(k);
      if (v !== null) values[k] = v;
    });
    try {
      origSet.call(localStorage, SCOPE_KEY + '.' + scope, JSON.stringify({ values: values, meta: getMeta() }));
    } catch (e) {}
  }
  // 返回值：0=无需切换，1=已恢复该账号本地快照，2=已切换但无快照
  // adopt=false 时若目标数据域没有快照，会清空当前本地数据，避免把其他账号的数据带过去
  function switchScope(next, adopt) {
    next = String(next || 'guest');
    var active = localGet(SCOPE_KEY);
    if (!active) {
      try { origSet.call(localStorage, SCOPE_KEY, 'guest'); } catch (e) {}
      active = 'guest';
    }
    if (active === next) return 0;
    saveScopeSnapshot(active);
    try { origSet.call(localStorage, SCOPE_KEY, next); } catch (e) {}
    var snap = readScopeSnapshot(next);
    if (!snap || !snap.values) {
      setMeta({});
      if (!adopt) {
        SYNC_KEYS.forEach(function (k) {
          try { origRemove.call(localStorage, k); } catch (e) {}
        });
      }
      return 2;
    }
    SYNC_KEYS.forEach(function (k) {
      try { origRemove.call(localStorage, k); } catch (e) {}
    });
    Object.keys(snap.values).forEach(function (k) {
      if (SYNC_KEYS.indexOf(k) >= 0 && typeof snap.values[k] === 'string') {
        try { origSet.call(localStorage, k, snap.values[k]); } catch (e) {}
      }
    });
    setMeta(snap.meta && typeof snap.meta === 'object' ? snap.meta : {});
    return 1;
  }

  // ---------- 同步 ----------
  // 进行中的请求计数：刷新页面前先等它们结束，避免 ERR_ABORTED
  var inflight = 0;
  function request(url, opts) {
    opts = opts || {};
    // GET 请求允许在页面卸载后继续完成，避免切后台/刷新时被浏览器中断
    if (!opts.body) {
      opts.keepalive = true;
    } else {
      // 小于 60KB 的推送同样设置 keepalive（超出浏览器 keepalive 上限会失败）
      try {
        if (new TextEncoder().encode(opts.body).length <= 60000) opts.keepalive = true;
      } catch (e) {}
    }
    inflight++;
    return fetch(url, opts).then(function (r) { return r.json(); }).then(function (json) {
      inflight--;
      return json;
    }, function (err) {
      inflight--;
      throw err;
    });
  }
  function reloadWhenIdle() {
    var waited = 0;
    function tick() {
      if (inflight <= 0 || waited >= 6000) { location.reload(); return; }
      waited += 300;
      setTimeout(tick, 300);
    }
    tick();
  }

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
    return request('/api/sync', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: items })
    }).then(function (res) {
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
    var previousPermissions = permissionSignature(state.user);
    state.syncing = true;
    render();
    return request('/api/sync', { credentials: 'same-origin' })
      .then(function (res) {
        if (!res || !res.ok) throw new Error((res && res.message) || '同步失败');
        state.access = res.access || state.access;
        if (res.user) state.user = res.user;
        if (permissionSignature(state.user) !== previousPermissions) publishAccount();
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
          // 取消待发的推送，避免刷新页面时把进行中的请求中断（ERR_ABORTED）
          if (state.timer) { clearTimeout(state.timer); state.timer = 0; }
          // 立刻刷新，避免页面用内存里的旧数据覆盖刚写入的云端数据
          try { sessionStorage.setItem('fxacc.justSynced', '1'); } catch (e) {}
          reloadWhenIdle();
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
    return request(path, {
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
    });
  }

  function can(action) {
    if (!state.user) return ['tool.use', 'tool.favorite', 'comment.create'].indexOf(action) >= 0;
    var actions = state.user.actions || [];
    return state.user.is_admin || actions.indexOf('*') >= 0 || actions.indexOf(action) >= 0;
  }

  function canMenu(menu) {
    if (!state.user) return menu !== 'admin';
    var menus = state.user.menus || [];
    return state.user.is_admin || menus.indexOf('*') >= 0 || menus.indexOf(menu) >= 0;
  }

  function permissionSignature(user) {
    if (!user) return '';
    return JSON.stringify([user.role_id || '', user.is_admin ? 1 : 0, user.menus || [], user.actions || []]);
  }

  // 对外暴露账号状态与统一权限判断，页面不自行推断管理员身份
  function publishAccount() {
    try {
      window.FxAccount = {
        getUser: function () { return state.user; },
        isAdmin: function () { return !!(state.user && state.user.is_admin); },
        can: can,
        canMenu: canMenu,
        getRole: function () {
          return state.user ? { id: state.user.role_id || '', name: state.user.role_name || '' } : null;
        },
        getPermissions: function () {
          return state.user ? { menus: (state.user.menus || []).slice(), actions: (state.user.actions || []).slice() }
            : { menus: [], actions: [] };
        },
        refresh: refreshMe,
        openPanel: function () { togglePanel(true); }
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
          var prevOwner = localGet(OWNER_KEY);
          var adopt = !prevOwner || prevOwner === state.user.email;
          origSet.call(localStorage, OWNER_KEY, state.user.email);
          if (switchScope(state.user.id || state.user.email, adopt)) {
            publishAccount();
            location.reload();
            return;
          }
          fullSync();
        } else if (switchScope('guest', false)) {
          publishAccount();
          location.reload();
          return;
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
    '.fxacc-profile{display:flex;gap:10px;align-items:flex-start;margin:2px 0 10px}',
    '.fxacc-avatar{position:relative;width:52px;height:52px;flex:none;border:none;border-radius:14px;overflow:hidden;cursor:pointer;padding:0;',
    'display:grid;place-items:center;color:#fff;font-size:20px;font-weight:700;background:linear-gradient(135deg,var(--accent,#6366f1),var(--accent-2,#8b5cf6))}',
    '.fxacc-avatar img{width:100%;height:100%;object-fit:cover;display:block}',
    '.fxacc-avatar-tip{position:absolute;left:0;right:0;bottom:0;font-size:10px;font-weight:600;text-align:center;padding:2px 0;',
    'background:rgba(17,24,39,.62);color:#fff}',
    '.fxacc-pinfo{flex:1;min-width:0}',
    '.fxacc-file{display:none}',
    '.fxacc-btn img{width:100%;height:100%;object-fit:cover;border-radius:50%}',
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
    if (root) {
      root.className = 'fxacc-btn' + (state.user ? ' on' : '');
      root.title = state.user ? ('已登录 ' + (state.user.name || '') + ' ' + state.user.email) : '账号与同步';
      root.innerHTML = (state.user
        ? (state.user.avatar ? '<img src="' + esc(state.user.avatar) + '" alt="">' : ICON_USER) + '<span class="fxacc-dot"></span>'
        : ICON_USER);
    }
    if (!panel) return;

    var access = state.access || {};
    var html = '';
    html += '<div class="fxacc-head"><strong>账号与同步</strong><button class="fxacc-x" data-act="close">×</button></div>';

    if (!HTTP_OK) {
      html += '<div class="fxacc-hint">当前是以本地文件方式打开，账号同步需要启动 serve.py 后通过 http://127.0.0.1:30461 访问。</div>';
    } else if (state.user) {
      var nameText = state.user.name || state.user.email.split('@')[0];
      var avHtml = state.user.avatar
        ? '<img src="' + esc(state.user.avatar) + '" alt="">'
        : esc(String(nameText).charAt(0).toUpperCase());
      html += '<div class="fxacc-profile">'
        + '<button type="button" class="fxacc-avatar" data-act="pickAvatar" title="上传 / 更换头像">' + avHtml
        + '<span class="fxacc-avatar-tip">更换</span></button>'
        + '<div class="fxacc-pinfo">'
        + '<div class="fxacc-row" style="padding:0"><span>用户名（所有访客可见）</span></div>'
        + '<div class="fxacc-field" style="margin:4px 0 0">'
        + '<input class="fxacc-input" data-field="name" maxlength="24" placeholder="设置用户名" value="' + esc(state.user.name || '') + '">'
        + '<button class="fxacc-btn2 primary" data-act="saveName">保存</button>'
        + '</div></div>'
        + '<input type="file" accept="image/*" data-field="avatarFile" class="fxacc-file">'
        + '</div>';
      html += '<div class="fxacc-row"><span>账号</span><b>' + esc(state.user.email) + (state.user.is_admin ? ' · 管理员' : '') + '</b></div>';
      html += '<div class="fxacc-row"><span>用户ID</span><b>#' + esc(state.user.seq || state.user.id || '-') + '</b></div>';
      html += '<div class="fxacc-row"><span>角色</span><b>' + esc(state.user.role_name || '普通用户') + '</b></div>';
      html += '<div class="fxacc-row"><span>状态</span><b data-dyn="status">' + (state.syncing ? '同步中…' : (state.err ? '待重试' : '已同步')) + '</b></div>';
      html += '<div class="fxacc-row"><span>上次同步</span><b data-dyn="last">' + timeText(state.lastSync) + '</b></div>';
      html += '<div class="fxacc-field" style="margin-top:10px">';
      html += '<button class="fxacc-btn2 primary" style="flex:1" data-act="sync">立即同步</button>';
      html += '<button class="fxacc-btn2" data-act="logout">退出登录</button></div>';
      if (canMenu('admin') && (can('sync.manage') || can('permission.manage'))) {
        html += '<a class="fxacc-btn2 block" href="/admin.html" data-act="admin" style="margin-top:8px;display:block;text-align:center;text-decoration:none">管理中心（权限 / 同步）</a>';
      }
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

    // 结构没变就只更新状态文字，避免重写 DOM 把二维码图片销毁重建（会产生 ERR_ABORTED）
    var sig = [HTTP_OK, state.user ? state.user.email : '', state.user ? (state.user.name || '') : '',
      state.user ? (state.user.avatar || '') : '', !!(state.user && state.user.is_admin),
      state.user ? (state.user.role_name || '') : '', permissionSignature(state.user),
      access.lan || '', access.public || ''].join('|');
    msgBox = panel.querySelector('.fxacc-msg');
    if (panel.__sig === sig) {
      var st = panel.querySelector('[data-dyn="status"]');
      if (st) st.textContent = state.syncing ? '同步中…' : (state.err ? '待重试' : '已同步');
      var lt = panel.querySelector('[data-dyn="last"]');
      if (lt) lt.textContent = timeText(state.lastSync);
      setMsg(state.msg || '', state.msgKind || '');
      return;
    }
    panel.__sig = sig;
    panel.innerHTML = html;
    msgBox = panel.querySelector('.fxacc-msg');

    var fileInput = panel.querySelector('[data-field="avatarFile"]');
    if (fileInput) {
      fileInput.addEventListener('change', function () { pickAvatarFile(fileInput); });
    }

    panel.querySelectorAll('[data-act]').forEach(function (b) {
      b.addEventListener('click', function (e) {
        var act = b.getAttribute('data-act');
        if (act === 'close') togglePanel(false);
        else if (act === 'sync') { setMsg(''); state.err = ''; fullSync(); }
        else if (act === 'logout') doLogout();
        else if (act === 'copy') copyText(b.getAttribute('data-url'));
        else if (act === 'code') sendCode(b);
        else if (act === 'login') doLogin();
        else if (act === 'saveName') saveName();
        else if (act === 'pickAvatar') { if (fileInput) fileInput.click(); }
        else if (act === 'admin') {
          // 主页内嵌同步管理视图；其他页面（音乐等）仍打开独立管理页
          if (document.getElementById('adminView')) {
            e.preventDefault();
            togglePanel(false);
            document.dispatchEvent(new CustomEvent('fx-open-admin'));
          }
        }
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
      var prev = localGet(OWNER_KEY);
      origSet.call(localStorage, EMAIL_KEY, state.user.email);
      origSet.call(localStorage, OWNER_KEY, state.user.email);
      var adoptLocal = !prev || prev === state.user.email;
      if (switchScope(state.user.id || state.user.email, adoptLocal)) {
        publishAccount();
        render();
        location.reload();
        return;
      }
      setMeta({});
      publishAccount();
      render();
      toast('登录成功：' + state.user.email);
      fullSync();
    }).catch(function (err) {
      setMsg(err.message, 'err');
    });
  }

  function saveName() {
    var name = valueOf('name');
    if (!name) { setMsg('请先输入用户名', 'err'); return; }
    setMsg('正在保存…');
    api('/api/account/profile', { name: name }).then(function (res) {
      if (!res.ok) throw new Error(res.message || '保存失败');
      state.user = res.user;
      publishAccount();
      render();
      setMsg('用户名已保存，所有访客都能看到', 'ok');
      toast('用户名已更新');
    }).catch(function (err) {
      setMsg(err.message, 'err');
    });
  }

  // 头像上传：本地裁剪压缩为 160×160 的 JPEG 再保存，避免账号数据过大
  function pickAvatarFile(input) {
    var f = input.files && input.files[0];
    input.value = '';
    if (!f) return;
    if (!/^image\//.test(f.type || '')) { setMsg('请选择图片文件', 'err'); return; }
    var reader = new FileReader();
    reader.onload = function () {
      var img = new Image();
      img.onload = function () {
        var size = 160;
        var canvas = document.createElement('canvas');
        canvas.width = size;
        canvas.height = size;
        var ctx = canvas.getContext('2d');
        var s = Math.min(img.width, img.height);
        ctx.drawImage(img, (img.width - s) / 2, (img.height - s) / 2, s, s, 0, 0, size, size);
        saveAvatar(canvas.toDataURL('image/jpeg', 0.85));
      };
      img.onerror = function () { setMsg('图片读取失败，请换一张', 'err'); };
      img.src = reader.result;
    };
    reader.onerror = function () { setMsg('图片读取失败，请换一张', 'err'); };
    reader.readAsDataURL(f);
  }

  function saveAvatar(dataUrl) {
    setMsg('正在保存头像…');
    api('/api/account/profile', { avatar: dataUrl }).then(function (res) {
      if (!res.ok) throw new Error(res.message || '保存失败');
      state.user = res.user;
      publishAccount();
      render();
      setMsg('头像已更新，所有访客都能看到', 'ok');
      toast('头像已更新');
    }).catch(function (err) {
      setMsg(err.message, 'err');
    });
  }

  function doLogout() {
    api('/api/auth/logout', {}).then(function () {
      state.user = null;
      state.err = '';
      state.lastSync = 0;
      switchScope('guest');
      publishAccount();
      render();
      toast('已退出登录');
      setTimeout(function () { location.reload(); }, 250);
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

    // 页面若已有侧栏账号卡（#userBtn），不再额外显示右下角悬浮按钮
    var hasSidebarCard = !!document.getElementById('userBtn');
    if (!hasSidebarCard) {
      root = el('<button class="fxacc-btn" type="button">' + ICON_USER + '</button>');
      document.body.appendChild(root);
      root.addEventListener('click', function () { togglePanel(); });
    }
    panel = el('<div class="fxacc-panel" role="dialog" aria-label="账号与同步"></div>');
    document.body.appendChild(panel);

    document.addEventListener('click', function (e) {
      if (!state.open) return;
      if (panel.contains(e.target)) return;
      if (root && root.contains(e.target)) return;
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

    // 页面从后台回到前台时补一次同步（延迟触发，避免频繁切换窗口时请求被中断）
    var visibleTimer = 0;
    document.addEventListener('visibilitychange', function () {
      if (visibleTimer) { clearTimeout(visibleTimer); visibleTimer = 0; }
      if (document.hidden || !state.user) return;
      visibleTimer = setTimeout(function () {
        visibleTimer = 0;
        if (!document.hidden && state.user) fullSync();
      }, 1200);
    });
    // 页面卸载前取消待发的同步，避免新请求在刚发出时就被取消
    window.addEventListener('pagehide', function () {
      if (visibleTimer) { clearTimeout(visibleTimer); visibleTimer = 0; }
      if (state.timer) { clearTimeout(state.timer); state.timer = 0; }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount);
  } else {
    mount();
  }
})();
