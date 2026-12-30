'use strict';
import { TrimApp } from './trim-sdk.js';

const $ = (s) => document.querySelector(s);
const API_BASE = location.pathname.startsWith('/app/mike-hyper') ? '/app/mike-hyper' : '';
// 普通用户也能做的写操作，跟后端 Handler._POST_USER_ALLOWED 保持一致
// 普通用户可以发的 POST。注意这里漏一个接口，前端会**直接返回**
// 「仅管理员可执行此操作」而不发请求（后端日志里什么都看不到，极难排查）——
// /api/fileshare/claim 就踩过这个坑：授权完回填被前端拦掉，看着像系统不让普通用户授权。
// 必须与后端 console.py 的 _POST_USER_ALLOWED 逐条对齐。
// 2026-12-27 教训：后端放行、这里漏一条 → 请求根本发不出去（服务器日志里什么都没有），
// 界面只能报「保存失败」，看着像权限/路径问题（互传接收目录就是这么被挡的）。
const USER_POST_ALLOWED = ['/api/backup/verify', '/api/ping',
                           // 2026-12-27：绑了自己小米账号的普通用户也能互传（后端按可见设备校验）
                           '/api/send', '/api/refresh',
                           '/api/account/qr', '/api/account/logout',   // 登录自己的小米账号
                           '/api/my-smb',        // 填自己的 Samba 密码（每个用户一份）
                           '/api/fileshare/claim',   // 授权完回填数据根
                           '/api/diag/client',       // 授权失败时回传宿主原文
                           // 以下设置按 fnOS 用户单独存，普通用户可改自己的那份
                           '/api/fileshare/revoke', '/api/backup/settings',
                           '/api/backup/schedule',   // 立即执行只动自己容器
                           '/api/backup/migrate',    // 迁移旧备份路径只动自己容器
                           '/api/cloud-registration',// 云端登记按自己小米账号
                           '/api/settings/receive-dir',
                           '/api/settings/delete-mode',
                           // 设备备份删除：后端按账号容器校验，只动自己的设备目录
                           '/api/backup/device/delete'];
const api = async (p, opt) => {
  const method = String((opt && opt.method) || 'GET').toUpperCase();
  if (method !== 'GET' && me.loaded && !me.admin &&
      !USER_POST_ALLOWED.some((x) => p.split('?')[0] === x)) {
    // 前端名单拦下（请求不会到服务器）：留一条痕迹，排障时能一眼看出不是后端 403
    reportClientError('api/blocked', p, 'v=' + APP_VERSION + ' uid=' + (me.uid || ''));
    return { ok: false, error: '仅管理员可执行此操作' };
  }
  try { const r = await fetch(API_BASE + p, opt); return await r.json(); }
  catch (e) { return {ok: false, error: String(e)}; }
};
let devices = [];
let sendTargets = new Set();   // 选中的设备 id：点卡片=单选，勾选框=多选
let audioDevices = [];
let audioSelected = [];
let me = { uid: '', name: '', admin: false, viaGateway: false, smbReady: false, interconnect: false, tail: '', loaded: false };
let trimApp = null;
let trimAppPromise = null;
let qrTimer = null;
let authAppliedPath = '';
// 后端真实的 account_scope；下拉只有 same/all 两档，off 由互传总开关表示。
// 保存接收目录时不能把后端 off 用下拉的假 same 覆盖掉。
let savedAccountScope = 'same';
let accountScopeDirty = false;

function toast(msg, bad) {
  const t = $('#toast');
  t.textContent = msg;
  t.classList.toggle('bad', !!bad);
  t.setAttribute('role', bad ? 'alert' : 'status');
  t.setAttribute('aria-live', bad ? 'assertive' : 'polite');
  t.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add('hidden'), 4200);
}
/* ── 设计小工具（2026-12-26 界面改造）──────────────────────────── */
// 应用内确认弹窗：替代原生 confirm()，风格统一、可写清影响范围
function uiConfirm(opt) {
  const o = typeof opt === 'string' ? { body: opt } : (opt || {});
  return new Promise((resolve) => {
    const wrap = document.createElement('div');
    wrap.className = 'confirm-backdrop';
    wrap.innerHTML =
      '<div class="confirm-card" role="dialog" aria-modal="true">' +
        '<h3>' + esc(o.title || '请确认') + '</h3>' +
        '<p>' + esc(o.body || '') + '</p>' +
        '<div class="actions">' +
          '<button type="button" class="ghost" data-act="no">取消</button>' +
          '<button type="button" class="' + (o.danger ? 'danger' : 'primary') + '" data-act="ok">' + esc(o.ok || '确定') + '</button>' +
        '</div>' +
      '</div>';
    const done = (v) => { wrap.remove(); document.removeEventListener('keydown', onKey); resolve(v); };
    const onKey = (e) => { if (e.key === 'Escape') done(false); };
    wrap.addEventListener('click', (e) => {
      const b = e.target.closest('[data-act]');
      if (b) done(b.dataset.act === 'ok');
      else if (e.target === wrap) done(false);
    });
    document.addEventListener('keydown', onKey);
    document.body.appendChild(wrap);
    const ok = wrap.querySelector('[data-act="ok"]');
    if (ok) ok.focus();
  });
}

// 空状态：图标 + 一句人话 + 可选的下一步（别只给一句"暂无数据"）
function emptyState(o) {
  const parts = ['<div class="empty rich"><div class="empty-ico">' + (o.icon || '◌') + '</div>'];
  if (o.text) parts.push('<div class="empty-t">' + esc(o.text) + '</div>');
  if (o.sub) parts.push('<div class="empty-s">' + esc(o.sub) + '</div>');
  if (o.cta) parts.push('<div class="actions"><a class="ghost" href="' + esc(o.href || '#') + '">' + esc(o.cta) + '</a></div>');
  parts.push('</div>');
  return parts.join('');
}

function fmtSize(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = Number(n) || 0;
  for (let i = 0; i < units.length; i++) {
    if (v < 1024 || i === units.length - 1) {
      return (i === 0 ? Math.round(v) + ' B' : v.toFixed(1) + ' ' + units[i]);
    }
    v /= 1024;
  }
  return '0 B';
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
// 侧边栏按功能开关显示；备份与文件管理同属文件共享服务，共用 fsBroadcast 开关
const navState = { transfer: true, mixplay: true, fileshare: true, backup: true, remote: false, camera: true, users: true };
// 侧边栏入口的显隐**只在这里决定**（统一用 hidden 属性）。
// 2026-12-27 排障教训：applyPermissions() 里还留着一份老的「非管理员藏互传/妙播」，
// 那份改的是 class="hidden"（CSS display:none），属性却是 false——
// 于是诊断打出 navHidden=false，用户却看不到入口，且 section#transfer 也带 hidden 类，
// 直接开 #transfer 就是白屏。两处规则必须合并成一处。
// 页面可见性规则（2026-12-27 用户拍板）：
//   · 和「连接设备」有关的（互传/妙播/远程控制）→ 看小米账号；
//       互传：绑了自己的小米账号就能进，设备列表只显示自己账号的；
//       妙播/远程控制：只给 fnOS 管理员（妙播特殊，按管理员算）。
//   · 和「系统/应用」有关的（用户管理）→ 看 fnOS 账号是不是管理员。
//   · 文件管理 / 备份信息 / 设置：每个 fnOS 账号各有一份自己的配置，**始终可见**，
//     不再被全局功能开关连页面一起藏掉（开关关了只在页面里提示）。
function navAllowed(p) {
  if (!me.loaded) return true;                       // 还没认人：先都显示，认完再收
  // 2026-12-27 用户要求：对应的功能开关关掉，入口就收起来（页面也进不去，防止空壳页）
  if (p === 'transfer') return !!me.interconnect && navState.transfer;   // 互传开关 + 绑了小米账号
  if (p === 'mixplay') return navState.mixplay;      // 妙播广播开关
  if (p === 'fileshare' || p === 'backup') return navState.fileshare;    // 文件共享开关（含备份）
  if (p === 'remote') return navState.remote;        // 设备控制开关
  if (p === 'users') return !!me.admin;              // 跨用户视图 → 管理员
  if (p === 'camera') return navState.camera;        // 监控管理：设置页的功能开关
  return true;                                       // 设置永远能进（开关都在那里）
}

// 当前能进的第一个页面：入口被开关收起来时兜底落点（不再硬编码 transfer/fileshare）
const NAV_ORDER = ['transfer', 'mixplay', 'fileshare', 'backup', 'remote', 'camera', 'users', 'settings'];
function firstAllowedPage() {
  return NAV_ORDER.find((p) => navAllowed(p)) || 'settings';
}
function applyNavVisibility() {
  document.querySelectorAll('.nav').forEach((a) => {
    const ok = navAllowed(a.dataset.page);
    a.hidden = !ok;
    a.classList.toggle('hidden', !ok);      // 顺手清掉历史遗留的 hidden 类
  });
}
function ensureVisiblePage() {
  const active = document.querySelector('.nav.active');
  if (active && active.hidden) showPage(firstAllowedPage());
}

function showPage(name) {
  if (!document.getElementById(name)) name = 'transfer';
  // 用户管理（跨用户视图）只给管理员，普通用户既看不到入口也进不来
  if (name === 'users' && me.loaded && !me.admin) name = me.interconnect ? 'transfer' : 'fileshare';
  // 多账号（2026-12-27）：互传给「绑了自己小米账号」的用户，妙播仍只给管理员。
  if (name === 'transfer' && me.loaded && !me.interconnect) name = 'fileshare';
  // 功能开关关掉后入口会消失，直接开 #fileshare 这类旧链接也不能进空壳页
  if (me.loaded && !navAllowed(name)) name = firstAllowedPage();
  // 妙播页所有用户都能进（只读），不再因为不是管理员被踢回文件管理
  document.querySelectorAll('.nav').forEach((x) => x.classList.toggle('active', x.dataset.page === name));
  document.querySelectorAll('.nav').forEach((x) => x.setAttribute('aria-current', x.dataset.page === name ? 'page' : 'false'));
  document.querySelectorAll('.page').forEach((x) => x.classList.toggle('active', x.id === name));
  if (name !== 'settings') stopQr();
  if (name !== 'fileshare') stopBkpQr();
  if (name === 'remote') ensureRemote();
  if (name === 'fileshare') {
    loadFileShare();
    loadDeleteMode().catch(() => {});
    loadMySmb().catch(() => {});   // SMB 凭据面板已并入「文件服务设置」
    // 先定下当前账号，云端注册那行才带得上「当前账号 尾号 xxxx」
    loadAccountList().then(() => loadCloudReg()).catch(() => {});
  }
  if (name === 'transfer' && me.loaded && !me.admin) {
    try { reportClientError('nav-transfer', 'enter', 'v=' + APP_VERSION + ' ic=' + !!me.interconnect); } catch (_) {}
  }
  if (name === 'mixplay' && me.loaded) { loadMiplayAccounts().catch(() => {}); }
  if (name === 'transfer' && me.loaded && me.interconnect) {
    // 互传页：进页面就拉设备与收发进度，不等轮询那 5 秒
    loadDevices().catch(() => {}); loadReceived().catch(() => {}); pollTransfer();
  }
  if (name === 'settings') {
    loadLogging(); loadAccount(); loadMcp(); loadDiscoveryTargets();
    loadProxySettings();
  }
  if (name === 'camera' && window.__mhCamera) window.__mhCamera.load();   // 监控配置：读服务端配置 + 录制状态
  if (name === 'backup') {
    loadBackupInfo().catch(() => {});
    loadBkpAccountFilter().catch(() => {});   // 备份页只留一个账号下拉框
  }
}
document.querySelectorAll('.nav').forEach((a) => a.addEventListener('click', (e) => {
  e.preventDefault();
  showPage(a.dataset.page);
  history.replaceState(null, '', '#' + a.dataset.page);
  closeMobileNav();
}));
window.addEventListener('hashchange', () => { showPage((location.hash || '#transfer').slice(1)); closeMobileNav(); });

// ---- 关于 ----
(function bindAbout() {
  const box = document.getElementById('aboutModal');
  if (!box) return;
  const triggers = ['aboutBtnSettings'].map((id) => document.getElementById(id)).filter(Boolean);
  if (!triggers.length) return;
  let lastFocus = null;
  const open = () => {
    lastFocus = document.activeElement;
    box.hidden = false;
    const ok = document.getElementById('aboutClose');
    if (ok) ok.focus();
  };
  const close = () => {
    box.hidden = true;
    if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
    lastFocus = null;
  };
  triggers.forEach((b) => b.addEventListener('click', (e) => { e.preventDefault(); open(); }));
  box.addEventListener('click', (e) => { if (e.target === box) close(); });
  const ok = document.getElementById('aboutClose');
  if (ok) ok.addEventListener('click', close);
  document.addEventListener('keydown', (e) => {
    if (box.hidden) return;
    if (e.key === 'Escape') { close(); return; }
    if (e.key !== 'Tab') return;
    const f = box.querySelectorAll('button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  });
})();
{
  const ga = document.getElementById('gotoAccount');
  if (ga) ga.addEventListener('click', () => {
    setTimeout(() => {
      const panel = document.getElementById('accountPanel');
      if (panel) panel.scrollIntoView({block: 'start'});
    }, 0);
  });
}

const MOBILE_MQ = window.matchMedia('(max-width:860px)');
function isMobile() { return MOBILE_MQ.matches; }
function sidebarCollapsed() { try { return localStorage.getItem('mh-sidebar-collapsed') === '1'; } catch (_) { return false; } }
function setMobileNav(open) {
  const app = document.querySelector('.app');
  const next = !!open;
  app.classList.toggle('mobile-nav-open', next);
  document.body.classList.toggle('nav-open', next);
  const overlay = $('#navOverlay');
  if (overlay) overlay.setAttribute('aria-hidden', String(!next));
  updateSidebarToggle();
  if (next) {
    const first = document.querySelector('#sideNav .nav');
    if (first) first.focus({preventScroll: true});
  }
}
function closeMobileNav() {
  const app = document.querySelector('.app');
  if (!app.classList.contains('mobile-nav-open')) return;
  setMobileNav(false);
  const b = $('#sidebarToggle');
  if (b) b.focus({preventScroll: true});
}
function updateSidebarToggle() {
  const b = $('#sidebarToggle');
  if (!b) return;
  const app = document.querySelector('.app');
  const open = isMobile() ? app.classList.contains('mobile-nav-open') : !app.classList.contains('sidebar-collapsed');
  b.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2.5"></rect><path d="M9 4v16"></path></svg>';
  b.title = open ? '收起导航' : (isMobile() ? '展开导航' : '展开侧边栏');
  b.setAttribute('aria-label', b.title);
  b.setAttribute('aria-expanded', String(open));
}
function applySidebarState() {
  const app = document.querySelector('.app');
  app.classList.toggle('sidebar-collapsed', !isMobile() && sidebarCollapsed());
  if (!isMobile() && app.classList.contains('mobile-nav-open')) setMobileNav(false);
  updateSidebarToggle();
}
function toggleSidebar() {
  const app = document.querySelector('.app');
  if (isMobile()) { setMobileNav(!app.classList.contains('mobile-nav-open')); return; }
  const next = !app.classList.contains('sidebar-collapsed');
  app.classList.toggle('sidebar-collapsed', next);
  try { localStorage.setItem('mh-sidebar-collapsed', next ? '1' : '0'); } catch (_) {}
  updateSidebarToggle();
}
$('#sidebarToggle').addEventListener('click', toggleSidebar);
$('#navOverlay').addEventListener('click', closeMobileNav);
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMobileNav(); });
if (MOBILE_MQ.addEventListener) MOBILE_MQ.addEventListener('change', applySidebarState);
else if (MOBILE_MQ.addListener) MOBILE_MQ.addListener(applySidebarState);

function withTimeout(promise, ms, label) {
  let timer;
  const t = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(label + '超时')), ms); });
  return Promise.race([promise, t]).finally(() => clearTimeout(timer));
}
async function getTrimApp() {
  if (trimApp) return trimApp;
  if (!trimAppPromise) {
    trimAppPromise = (async () => {
      const app = new TrimApp();
      await withTimeout(app.ready(), 15000, '飞牛宿主桥');
      if (!app.isWeb || app.isStandaloneWeb) throw new Error('当前不是飞牛桌面宿主环境');
      trimApp = app;
      return app;
    })().catch((e) => { trimAppPromise = null; throw e; });
  }
  return trimAppPromise;
}

let LAST_STATUS = null;      // 顶部状态条数据源
let FS_CHIP_ON = false;      // 文件共享（文件管理 + 备份）开关状态

// 四宫格用的图标：妙播 / 互传 / 控制 / 文件。stroke 跟随文字色，状态由格子底色表达。
const SVC_ICONS = {
  mix: '<path d="M11 5 6 9H3v6h3l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/>',
  hc: '<path d="M7 4 3 8l4 4"/><path d="M3 8h13"/><path d="M17 20l4-4-4-4"/><path d="M21 16H8"/>',
  remote: '<rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8"/><path d="M12 17v4"/>',
  fs: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  cam: '<rect x="2" y="7" width="13" height="10" rx="2"/><path d="M15 11l7-3v8l-7-3z"/>',
};

function renderChips() {
  const s = LAST_STATUS; if (!s) return;
  // 互传开关关掉时 HC 进程仍在跑（只是拒绝连接），状态要按 scope 显示，
  // 否则用户点了开关看不到任何变化。
  const hc = s.hyperconnect || {};
  const hcOn = !!hc.running && hc.scope !== 'off';
  // 状态块可点击：直达对应页面（主流做法：状态即入口）
  // 2026-12-27：顶部格子只用于查看状态，不再点击跳转（入口只在侧边栏）。
  const cell = (key, name, on, stateTxt) => {
    const txt = stateTxt || (on ? '运行中' : '未运行');
    return `<div class="svc ${on ? 'on' : 'off'}" title="${name} · ${txt}">` +
      `<span class="svc-ico"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" ` +
      `stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${SVC_ICONS[key]}</svg></span>` +
      `<span class="svc-name">${name}</span>` +
      `<span class="svc-state">${txt}</span>` +
    `</div>`;
  };
  // 顺序跟侧边栏一致：互传 → 妙播 → 文件 → 控制
  // 互传 / 妙播 / 控制 暂时只给管理员；普通用户只看到「文件」这一个入口
  const chips = [];
  if (me && (me.interconnect || me.admin)) chips.push(cell('hc', '互传', hcOn));
  // 妙播对所有用户可见（只读状态），是否可改由页面内的按钮权限决定
  chips.push(cell('mix', '妙播', !!(s.mixplay && s.mixplay.running)));
  chips.push(cell('fs', '文件', FS_CHIP_ON));
  chips.push(cell('remote', '控制', !!(s.remote && s.remote.running)));
  const cam = s.camera || {};
  const camOn = navState.camera && !!cam.running;
  const camTxt = !navState.camera ? '未启用' : (cam.recording > 0 ? '录制中' : (cam.running ? '运行中' : '未运行'));
  chips.push(cell('cam', '监控', camOn, camTxt));
  $('#serviceChips').innerHTML = chips.join('');
}

async function loadStatus() {
  const s = await api('/api/status');
  LAST_STATUS = s;
  renderChips();
  const aboutVer = document.getElementById('aboutVersion');
  if (aboutVer) aboutVer.textContent = 'v' + (s.version || '-');
  const m = s.mixplay || {};
  const a = s.audio || {};
  // 开关状态看配置 enabled，不看进程 running：进程意外挂了入口仍在，
  // 但用户主动关闭开关时，入口必须跟着隐藏。
  const mixOn = m.enabled !== false;
  $('#mixEnabled').checked = mixOn;
  $('#mixEnabledLabel').textContent = mixOn ? '启用' : '停用';
  navState.mixplay = mixOn;
  applyNavVisibility();
  ensureVisiblePage();
  $('#mixStatus').innerHTML =
    `<div><span>接收服务</span><b>${m.running ? '运行中' : '未运行'}</b></div>` +
    `<div><span>当前接收状态</span><b>${esc(m.receive_status || '未知')}</b></div>` +
    `<div class="admin-only"><span>内部 Web</span><b>127.0.0.1:${esc(m.port || 18820)}</b></div>` +
    `<div class="admin-only"><span>audio 组</span><b class="${a.group_ready ? 'ok' : 'warn'}">${a.group_ready ? '已加入' : '未加入（无法出声）'}</b></div>`;
  if (s.hyperconnect) $('#recvPathLabel').textContent = '接收目录：' + (s.hyperconnect.receive_dir || '-');
}

function deviceLabel(d) {
  return d.name || d.marketName || d.modelName || d.id || '设备';
}
function pickedDevices() {
  return devices.filter((d) => sendTargets.has(d.id));
}
// 发送区标题/副标题跟着选中数量走：1 台报名字，多台报台数并在 hint 里列出来
function syncSendArea() {
  const picked = pickedDevices();
  const nm = document.getElementById('sendTargetName');
  const hint = document.getElementById('sendTargetHint');
  if (nm) nm.textContent = !picked.length ? '发送文件'
    : (picked.length === 1 ? '发送到 ' + deviceLabel(picked[0])
      : '发送到 ' + picked.length + ' 台设备');
  if (hint) hint.textContent = picked.length < 2
    ? '点选设备后可勾选多台，一次发给多台'
    : picked.map(deviceLabel).join('、');
  const area = document.getElementById('sendArea');
  if (area) area.classList.toggle('hidden', picked.length === 0);
}

// 小米互联回的是英文状态/类型（connected / pad …），界面上换成中文
const DEV_STATE_CN = { connected: '已连接', disconnected: '未连接', offline: '离线',
                       online: '在线', paused: '已暂停', connecting: '连接中' };
const DEV_TYPE_CN = { phone: '手机', pad: '平板', tablet: '平板', pc: '电脑', laptop: '笔记本',
                      tv: '电视', watch: '手表', speaker: '音箱', car: '车机', device: '设备' };

function renderDevices() {
  const box = $('#deviceCards');
  if (!devices.length) {
    // 排障要点（只在注释里）：设备要在线 = 用登录同一小米账号的手机打开「澎湃互联」
    // 且与 NAS 同一局域网；右上角「重新发现」可重试。
    const sub = me.interconnect
      ? ('账号已绑定' + (me.tail ? '（尾号 ' + me.tail + '）' : '') +
         '，但没有设备在线。用登录这个账号的手机打开「澎湃互联」并连到同一局域网。')
      : '请先在「设置」里扫码登录你的小米账号。';
    box.innerHTML = emptyState({ icon: '⇄', text: '未发现设备', sub: sub });
    sendTargets.clear();
    syncSendArea();
    return;
  }
  box.innerHTML = devices.map((d, i) => {
    const name = deviceLabel(d);
    const cap = d.capabilities || {};
    const on = sendTargets.has(d.id);
    return `<div class="dev is-clickable${on ? ' is-active' : ''}" data-i="${i}">` +
      `<span class="dev-pick" title="勾选可同时发给多台"><input type="checkbox" data-pick="${i}"` +
      `${on ? ' checked' : ''} aria-label="选择 ${esc(name)}"><i></i></span>` +
      `<div class="ico">▣</div><h4 title="${esc(name)}">${esc(name)}</h4>` +
      `<p>${esc(DEV_STATE_CN[d.connectionState] || d.connectionState || '在线')} · ` +
      `${esc(DEV_TYPE_CN[d.type] || d.type || '设备')}</p>` +
      `<p class="tag">${cap.fileTransfer ? '可传文件' : '互联'}</p></div>`;
  }).join('');

  // 勾选框：多选，只切换自己；stopPropagation 避免同时触发卡片的单选
  box.querySelectorAll('.dev-pick input').forEach((cb) => {
    cb.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const el = cb.closest('.dev');
      const d = devices[+el.dataset.i] || {};
      if (!d.id) return;
      if (sendTargets.has(d.id)) sendTargets.delete(d.id); else sendTargets.add(d.id);
      el.classList.toggle('is-active', sendTargets.has(d.id));
      syncSendArea();
    });
  });

  // 点卡片主体：沿用原来的单选逻辑，清掉其它只留这一台，勾选框跟着打勾
  box.querySelectorAll('.dev').forEach((el) => el.addEventListener('click', () => {
    const d = devices[+el.dataset.i] || {};
    if (!d.id) return;
    sendTargets.clear();
    sendTargets.add(d.id);
    box.querySelectorAll('.dev').forEach((x) => {
      const xd = devices[+x.dataset.i] || {};
      const xOn = !!xd.id && sendTargets.has(xd.id);
      x.classList.toggle('is-active', xOn);
      const xcb = x.querySelector('.dev-pick input');
      if (xcb) xcb.checked = xOn;
    });
    syncSendArea();
    const paths = document.getElementById('sendPaths');
    if (paths && paths.focus) paths.focus();
  }));

  // 设备列表刷新后，把已经消失的设备从选择里摘掉
  const alive = new Set(devices.map((d) => d.id));
  [...sendTargets].forEach((id) => { if (!alive.has(id)) sendTargets.delete(id); });
  syncSendArea();
}
async function loadDevices() {
  const r = await api('/api/devices');
  devices = r.devices || [];
  renderDevices();
}

async function sendCurrent() {
  const ids = [...sendTargets];
  const filePaths = $('#sendPaths').value.split('\n').map((x) => x.trim()).filter(Boolean);
  if (!ids.length) { toast('请先点选要发送的设备', true); return false; }
  if (!filePaths.length) { toast('请填写至少一个文件路径', true); return false; }
  const r = await api('/api/send', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({deviceIds: ids, filePaths})});
  const total = r.total || ids.length;
  const okN = typeof r.accepted === 'number' ? r.accepted : (r.ok ? total : 0);
  if (r.ok) toast(total === 1 ? '发送任务已提交' : ('已提交 ' + okN + ' 台设备'), false);
  else if (okN > 0) toast('部分成功：' + okN + '/' + total + ' 台已提交；' + (r.error || '其余失败'), true);
  else toast('发送失败：' + (r.error || JSON.stringify(r.result || '')), true);
  pollTransfer();
  return !!r.ok;
}
$('#sendForm').addEventListener('submit', async (e) => { e.preventDefault(); await sendCurrent(); });

$('#pickSendFiles').addEventListener('click', async () => {
  let app = null;
  const params = {
    directory: false,
    multiple: true,
    title: '选择要发送的文件',
    okText: '确认选择',
    sidebarGroup: ['myFiles', 'otherShare', 'favorites'],
  };
  try {
    app = await getTrimApp();
    if (app.isStandaloneWeb) {
      await startAppAuth('pickUserFile', params, 'send-files');
      return;
    }
    let resp;
    try {
      resp = await app.pickUserFile(params);
    } catch (e) {
      const msg = String((e && e.message) || e);
      if ((e && e.code === 'NotSupportedInExtensionHost') || /超时|timeout|宿主桥|Host bridge/i.test(msg)) {
        await startAppAuth('pickUserFile', params, 'send-files');
        return;
      }
      throw e;
    }
    const paths = Array.isArray(resp) ? resp : (resp && Array.isArray(resp.data) ? resp.data : []);
    if (resp && typeof resp.code === 'number' && resp.code !== 0) throw new Error(resp.msg || '选择失败');
    if (!paths.length) { toast('已取消或未选中文件'); return; }
    $('#sendPaths').value = paths.join('\n');
    if (sendTargets.size) await sendCurrent();
    else toast('已选好 ' + paths.length + ' 个文件，请先点选目标设备');
  } catch (e) {
    const msg = String((e && e.message) || e);
    if (!app || /超时|timeout|宿主桥|Host bridge|NotSupportedInExtensionHost|当前不是飞牛桌面宿主环境/i.test(msg)) {
      await startAppAuth('pickUserFile', params, 'send-files');
      return;
    }
    toast('选择文件失败：' + msg, true);
  }
});

$('#refreshBtn').addEventListener('click', async () => {
  const r = await api('/api/refresh', {method: 'POST'});
  await loadDevices();
  if (!r.ok) toast('发现失败：' + (r.error || '未知错误'), true);
  else toast(r.warning ? '已触发发现，正在重连互传服务' : '已重新发现设备');
});
async function pollTransfer() {
  const r = await api('/api/transfers');
  renderTransferStatus(r.transfer || {});
}
function renderTransferStatus(t) {
  const el = $('#transferStatus');
  if (!el) return;
  const running = !!t.running;
  let pct = Number(t.progress);
  if (!Number.isFinite(pct)) pct = 0;
  if (running && pct > 0 && pct <= 1) pct *= 100;
  pct = Math.max(0, Math.min(100, pct));
  const statusMap = {
    idle: '空闲', pending: '等待传输', running: '传输中',
    transferring: '传输中', completed: '已完成', done: '已完成',
    failed: '失败', error: '失败', cancelled: '已取消', canceled: '已取消',
  };
  const rawStatus = String(t.status || (running ? 'running' : 'idle')).toLowerCase();
  const label = statusMap[rawStatus] || String(t.status || '空闲');
  const name = t.fileName || t.filename || t.name || t.file || '';
  const direction = t.direction === 'send' ? '发送' : t.direction === 'receive' ? '接收' : '';
  const detail = [direction, name].filter(Boolean).join(' · ');
  const showBar = running || pct > 0;
  el.innerHTML =
    `<div class="transfer-line"><span class="transfer-dot ${running ? 'on' : ''}"></span>` +
    `<b>${esc(label)}</b>${showBar ? `<span class="transfer-pct">${pct.toFixed(0)}%</span>` : ''}</div>` +
    (detail ? `<div class="transfer-detail">${esc(detail)}</div>` : '') +
    (showBar ? `<div class="transfer-bar"><i style="width:${pct}%"></i></div>` : '') +
    (!running && !showBar ? '<div class="transfer-detail">等待发送或接收文件</div>' : '');
}
async function loadReceived() {
  const r = await api('/api/received');
  const files = r.files || [];
  $('#recvPathLabel').textContent = '接收目录：' + (r.receive_dir || '-') + ' · ' + files.length + ' 个文件';
  $('#receivedList').innerHTML = files.length
    ? files.map((f) => `<div class="file"><span class="nm">▤ ${esc(f.name)}</span><span class="meta">${fmtSize(f.size)} · ${new Date(f.mtime*1000).toLocaleString('zh-CN')}</span></div>`).join('')
    : emptyState({ icon: '↓', text: '接收目录暂无文件', sub: '手机发过来的文件会出现在这里。' });
}

async function loadAudio() {
  const r = await api('/api/audio/devices');
  audioDevices = r.devices || [];
  audioSelected = Array.isArray(r.current_devices) && r.current_devices.length
    ? r.current_devices.map(String)
    : (r.current ? [String(r.current)] : []);
  renderLocalAudio();
  const w = (r.warnings || []).join('；');
  const ah = $('#audioHint');
  if (ah) {
    // 正常情况不显示（「只列默认声卡 + 每张物理卡推荐 plughw」属于实现细节）；
    // 只有真的出问题时才给一句排障信息，并提示 audio 组这个根因。
    ah.textContent = w ? ('声卡枚举异常：' + w + '。请确认应用用户已加入 audio 组。') : '';
    ah.classList.toggle('hidden', !w);
  }
}

function renderLocalAudio() {
  const box = $('#localAudioList');
  if (!box) return;
  box.innerHTML = audioDevices.length
    ? audioDevices.map((d) => `<label class="audio-row"><input type="checkbox" class="audio-cb" value="${esc(d.value)}" ${audioSelected.includes(String(d.value)) ? 'checked' : ''}><span>${esc(d.label)}</span></label>`).join('')
    : '<div class="empty">没有可用声卡</div>';
  const mx = $('#mixEnabled');
  if (mx) mx.disabled = !audioDevices.length;
  syncLocalAudioVisibility();
}

function localSelected() {
  const cb = document.querySelector('#miplayOutputs .out-cb[value="local_speaker"]');
  return !!(cb && cb.checked);
}

function syncLocalAudioVisibility() {
  const box = $('#localAudioBox');
  if (!box) return;
  const on = localSelected();
  box.classList.toggle('disabled', !on);
  box.querySelectorAll('.audio-cb').forEach((el) => { el.disabled = !on; });
}
$('#refreshAudio').addEventListener('click', async () => { await loadAudio(); toast('已重新枚举声卡'); });
async function postAudio(enabled) {
  // 广播开关现在在「设置」页；若声卡列表尚未渲染出来，就不要提交空 devices，
  // 否则会把已保存的声卡选择清空——交给后端沿用当前配置。
  const boxes = document.querySelectorAll('#localAudioList .audio-cb');
  const payload = {enabled};
  if (boxes.length) {
    payload.devices = Array.from(boxes).filter((el) => el.checked).map((el) => el.value);
    payload.localEnabled = localSelected();
  }
  const r = await api('/api/audio/device', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)});
  if (!r.ok) {
    toast('失败：' + (r.error || '未知错误'), true);
    await loadAudio();
    return;
  }
  toast(r.message || '已保存');
  await Promise.all([loadStatus(), loadAudio()]);
}
$('#mixEnabled').addEventListener('change', (e) => postAudio(e.target.checked));

// ---- 统一广播名：妙播与文件共享共用一个值，默认取设备名 ----
async function saveDeviceName() {
  const box = $('#deviceName');
  const name = box ? box.value.trim() : '';
  if (!name) { toast('名称不能为空', true); return; }
  const r = await api('/api/device-name', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name})});
  if (!r.ok) { toast('保存失败：' + (r.error || '未知错误'), true); return; }
  if (box) { box.value = r.name || name; box.dataset.saved = box.value; }
  toast(r.message || '已保存');
  await Promise.all([loadStatus(), loadAudio()]);
}
if ($('#saveDeviceName')) $('#saveDeviceName').addEventListener('click', saveDeviceName);

/* ── 定向发现（broadcastTargets）：向额外 IP 发送 mDNS 公告 ─────────── */
const DISC_MAX = 32;
let discSaved = {targets: [], targetedDiscovery: true, assist: false, assistTargets: []};
function discRenderList(boxId, list, attr, delAttr, countId, emptyText) {
  const box = $(boxId);
  if (!box) return;
  const arr = Array.isArray(list) ? list : [];
  box.innerHTML = arr.length
    ? arr.map((t, i) => '<div class="discovery-row">' +
        '<input type="text" inputmode="decimal" maxlength="15" ' + attr + ' value="' + esc(t) + '" placeholder="192.168.1.10" aria-label="' + (attr === 'data-assist-target' ? 'NAS 对端' : '发现目标') + ' ' + (i + 1) + '">' +
        '<button class="ghost" type="button" ' + delAttr + '="' + i + '">删除</button></div>').join('')
    : (emptyText ? '<p class="note">' + emptyText + '</p>' : '');
  const cnt = $(countId);
  if (cnt) cnt.textContent = arr.length + '/' + DISC_MAX;
}
function discRender(targets, assistTargets) {
  discRenderList('#discoveryList', targets, 'data-broadcast-target', 'data-disc-del',
    '#discoveryCount', '');
  discRenderList('#assistList', assistTargets, 'data-assist-target', 'data-assist-del',
    '#assistCount', '尚未添加 NAS 对端');
  discUpdateAssistHint();
}
function discAssistRender(on) {
  const box = $('#assistBroadcast');
  if (box) box.checked = !!on;
  const label = $('#assistBroadcastLabel');
  if (label) label.textContent = on ? '已开启' : '已关闭';
  const cfg = $('#assistConfig');
  if (cfg) cfg.classList.toggle('hidden', !on);
  discUpdateAssistHint();
}
function discTargetedRender(on) {
  const box = $('#targetedDiscovery');
  if (box) box.checked = !!on;
  const label = $('#targetedDiscoveryLabel');
  if (label) label.textContent = on ? '已开启' : '已关闭';
  const cfg = $('#discoveryTargetsConfig');
  if (cfg) cfg.classList.toggle('hidden', !on);
}
function discUpdateAssistHint() {
  const hint = $('#assistEmptyHint');
  if (!hint) return;
  const on = !!($('#assistBroadcast') && $('#assistBroadcast').checked);
  const empty = !discValues('#assistList', 'data-assist-target').length;
  hint.classList.toggle('hidden', !(on && empty));
}
async function loadDiscoveryTargets() {
  if (!isAdmin()) return;
  try {
    const r = await api('/api/settings/broadcast-targets');
    if (r && r.ok) {
      discSaved = {targets: r.targets || [],
        targetedDiscovery: r.targetedDiscovery !== false,
        assist: !!r.assist, assistTargets: r.assistTargets || []};
      discRender(discSaved.targets, discSaved.assistTargets);
      discTargetedRender(discSaved.targetedDiscovery);
      discAssistRender(discSaved.assist);
    }
  } catch (e) { /* 读取失败不打断设置页 */ }
}
function discValues(boxId, attr) {
  const box = $(boxId);
  if (!box) return [];
  return [...box.querySelectorAll('[' + attr + ']')].map((i) => i.value.trim()).filter(Boolean);
}
if ($('#discoveryAdd')) $('#discoveryAdd').addEventListener('click', () => {
  const vals = discValues('#discoveryList', 'data-broadcast-target');
  if (vals.length >= DISC_MAX) { toast('定向发现最多添加 ' + DISC_MAX + ' 个目标 IP', true); return; }
  vals.push('');
  discRenderList('#discoveryList', vals, 'data-broadcast-target', 'data-disc-del',
    '#discoveryCount', '');
  const box = $('#discoveryList');
  const last = box && box.querySelector('[data-broadcast-target]:last-of-type');
  if (last) last.focus();
});
if ($('#discoveryList')) $('#discoveryList').addEventListener('click', (e) => {
  const b = e.target.closest ? e.target.closest('[data-disc-del]') : null;
  if (!b) return;
  const vals = discValues('#discoveryList', 'data-broadcast-target');
  vals.splice(Number(b.dataset.discDel), 1);
  discRenderList('#discoveryList', vals, 'data-broadcast-target', 'data-disc-del',
    '#discoveryCount', '');
});
if ($('#assistAdd')) $('#assistAdd').addEventListener('click', () => {
  const vals = discValues('#assistList', 'data-assist-target');
  if (vals.length >= DISC_MAX) { toast('协助广播最多添加 ' + DISC_MAX + ' 个 NAS 对端', true); return; }
  vals.push('');
  discRenderList('#assistList', vals, 'data-assist-target', 'data-assist-del',
    '#assistCount', '尚未添加 NAS 对端');
  discUpdateAssistHint();
  const box = $('#assistList');
  const last = box && box.querySelector('[data-assist-target]:last-of-type');
  if (last) last.focus();
});
if ($('#assistList')) $('#assistList').addEventListener('click', (e) => {
  const b = e.target.closest ? e.target.closest('[data-assist-del]') : null;
  if (!b) return;
  const vals = discValues('#assistList', 'data-assist-target');
  vals.splice(Number(b.dataset.assistDel), 1);
  discRenderList('#assistList', vals, 'data-assist-target', 'data-assist-del',
    '#assistCount', '尚未添加 NAS 对端');
  discUpdateAssistHint();
});
if ($('#assistBroadcast')) $('#assistBroadcast').addEventListener('change', (e) => {
  discAssistRender(e.target.checked);
});
if ($('#targetedDiscovery')) $('#targetedDiscovery').addEventListener('change', (e) => {
  discTargetedRender(e.target.checked);
});
async function saveDiscovery() {
  const vals = discValues('#discoveryList', 'data-broadcast-target');
  const assistVals = discValues('#assistList', 'data-assist-target');
  const re = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;
  const bad = vals.find((v) => !re.test(v)) || assistVals.find((v) => !re.test(v));
  if (bad) { toast('目标应为有效 IPv4 地址：' + bad, true); return; }
  const targeted = !!($('#targetedDiscovery') && $('#targetedDiscovery').checked);
  const assist = !!($('#assistBroadcast') && $('#assistBroadcast').checked);
  const btn = $('#discoverySave');
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/settings/broadcast-targets', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({targets: vals, targetedDiscovery: targeted,
        assist, assistTargets: assistVals})});
    if (!r || !r.ok) {
      discTargetedRender(discSaved.targetedDiscovery);
      discAssistRender(discSaved.assist);
      toast('保存失败：' + ((r && r.error) || '未知错误'), true);
      return;
    }
    discSaved = {targets: r.targets || [],
      targetedDiscovery: r.targetedDiscovery !== false,
      assist: !!r.assist, assistTargets: r.assistTargets || []};
    discRender(discSaved.targets, discSaved.assistTargets);
    discTargetedRender(discSaved.targetedDiscovery);
    discAssistRender(discSaved.assist);
    // 高级代理面板已隐藏：目标 NAS 取协助广播对端列表第一项，端口沿用现有/默认值。
    const proxyBody = Object.assign({}, proxySaved,
      {proxyTargetHost: assistVals[0] || ''});
    const pr = await api('/api/settings/proxy', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(proxyBody)});
    if (!pr || !pr.ok) {
      toast('定向发现已保存，但代理目标同步失败：' + ((pr && pr.error) || '未知错误'), true);
      return;
    }
    proxySaved = pr.settings || proxyBody;
    toast(r.warning || r.message || '已保存');
  } finally {
    if (btn) btn.disabled = false;
  }
}
if ($('#discoverySave')) $('#discoverySave').addEventListener('click', saveDiscovery);

/* ── 同网段代理：面板已隐藏，目标由协助广播 NAS 列表第一项自动同步 ── */
let proxySaved = {};
async function loadProxySettings() {
  if (!isAdmin()) return;
  try {
    const r = await api('/api/settings/proxy');
    if (!r || !r.ok) return;
    proxySaved = r.settings || {};
  } catch (e) { /* 读取失败不打断设置页 */ }
}
if ($('#resetDeviceName')) $('#resetDeviceName').addEventListener('click', async () => {
  const r = await api('/api/device-name');
  if (!r || !r.default) { toast('读取设备名失败', true); return; }
  if ($('#deviceName')) $('#deviceName').value = r.default;
  await saveDeviceName();
});
// 文件投送开关：开 = 沿用原下拉里选过的范围（默认仅同账号），关 = off
if ($('#transferEnabled')) $('#transferEnabled').addEventListener('change', async (e) => {
  const on = e.target.checked;
  const lb = $('#transferEnabledLabel');
  if (lb) lb.textContent = on ? '启用' : '停用';
  const sel = $('#accountScope');
  const scope = on ? ((sel && sel.value && sel.value !== 'off') ? sel.value : 'same') : 'off';
  await saveAccountScope(scope);
  // 下拉只有 same/all 两档；off 由设置页总开关控制，不要把下拉设成不存在的选项
  if (sel && Array.from(sel.options).some((o) => o.value === scope)) sel.value = scope;
  navState.transfer = on;
  applyNavVisibility();
  ensureVisiblePage();
});

// ---- 妙播多输出设备 ----
let miplayOutputsData = null;

async function loadMiplayAccounts() {
  const sel = $('#miplayAccountSelect');
  if (!sel) return;
  if (!isAdmin()) return;                       // 只有管理员能切换妙播加载的米家账号
  let r = null;
  try { r = await api('/api/miplay/accounts'); } catch (e) { r = null; }
  const list = (r && r.ok && Array.isArray(r.accounts)) ? r.accounts : [];
  sel.innerHTML = list.length
    ? list.map((a) => '<option value="' + esc(a.userId) + '">尾号 ' + esc(a.tail) +
        (a.current ? '（当前）' : '') + (a.hasCred ? '' : ' · 需先扫码') + '</option>').join('')
    : '<option value="">还没有可用的米家账号</option>';
  if (r && r.current) sel.value = r.current;
  sel.disabled = !list.length;
}

$('#miplayAccountSelect') && $('#miplayAccountSelect').addEventListener('change', async (e) => {
  const userId = e.target.value;
  if (!userId) return;
  e.target.disabled = true;
  const r = await api('/api/miplay/account', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({userId})});
  e.target.disabled = false;
  toast(r && r.ok ? (r.message || '已切换米家账号') : ('切换失败：' + ((r && r.error) || '未知错误')), !(r && r.ok));
  await loadMiplayAccounts();
  await loadMiplayOutputs();
});

async function loadMiplayOutputs() {
  const d = await api('/api/miplay/outputs');
  if (!d || d.ok === false) {
    $('#miplayOutputs').innerHTML = '<div class="empty">加载失败：' + esc((d && d.error) || '未知错误') + '</div>';
    return;
  }
  miplayOutputsData = d;
  const selSet = Array.isArray(d.selected) ? new Set(d.selected.map(String)) : null;
  const isSel = (id, flag) => (selSet ? selSet.has(String(id)) : !!flag);

  const local = d.local || {};
  const localId = local.id != null ? local.id : 'local';
  const localName = local.name || '本机声卡';
  const deviceTxt = local.device || 'default';
  const localState = local.online ? '在线' : (local.enabled ? '已启用' : '未启用');
  let html = `<label class="out-row local" data-local="1">
    <input type="checkbox" class="out-cb" value="${esc(localId)}" ${isSel(localId, local.enabled) ? 'checked' : ''}>
    <span class="out-ico">▣</span>
    <span class="out-main">${esc(localName)} <span class="out-tag">本机</span></span>
    <span class="out-sub">${esc(deviceTxt)} · ${esc(localState)}</span>
  </label>`;

  const speakers = Array.isArray(d.speakers) ? d.speakers : [];
  const groups = new Map();
  if (speakers.length) {
    speakers.forEach((s) => {
      const key = s.home_name || '未识别家庭';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(s);
    });
    html += Array.from(groups.entries()).map(([home, rows]) => {
      const items = rows.map((s) => {
        const id = s.id != null ? s.id : s.did;
        const nm = s.name || s.did || String(id);
        const protocol = s.protocol || '未知协议';
        const online = !!s.online;
        const hw = s.hardware ? ' · ' + s.hardware : '';
        const room = s.room_name ? ' · ' + s.room_name : '';
        return `<label class="out-row" data-home="${esc(s.home_id || '')}">
          <input type="checkbox" class="out-cb" value="${esc(id)}" ${isSel(id, s.selected) ? 'checked' : ''}>
          <span class="out-ico">♫</span>
          <span class="out-main">${esc(nm)} <span class="out-tag">${esc(protocol)}</span></span>
          <span class="out-sub ${online ? 'ok' : 'warn'}">${online ? '在线' : '离线'}${esc(hw)}${esc(room)}</span>
        </label>`;
      }).join('');
      const homeId = rows.find((s) => s.home_id)?.home_id || '';
      return `<div class="out-home" data-home-name="${esc(home)}" data-home-id="${esc(homeId)}"><div class="out-home-title">${esc(home)}</div>${items}</div>`;
    }).join('');
  } else {
    html += `<div class="empty">${d.loggedIn === false ? '登录后显示米家音箱' : '未发现米家音箱'}</div>`;
  }
  $('#miplayOutputs').innerHTML = html;
  // 妙播页所有人可见，但只有管理员能改：非管理员的勾选框/家庭下拉全部锁死
  if (!isAdmin()) {
    document.querySelectorAll('#miplayOutputs .out-cb').forEach((cb) => { cb.disabled = true; });
    const box = $('#miplayOutputs');
    if (box) box.classList.add('readonly');
  }
  const familySel = $('#familySelect');
  if (familySel) {
    const names = Array.from(groups.keys());
    familySel.innerHTML = names.length
      ? names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join('')
      : '<option value="">无家庭</option>';
    const selectedHome = speakers.find((s) => isSel(s.id != null ? s.id : s.did, s.selected))?.home_name || '';
    familySel.value = names.includes(selectedHome) ? selectedHome : (names[0] || '');
    familySel.disabled = !names.length;   // 家庭筛选对所有人开放（只影响看哪一组，不改配置）
    applyFamilyFilter();
  }
  syncLocalAudioVisibility();

  const loginText = $('#miplayLoginText');
  if (loginText) {
    loginText.textContent = d.loggedIn !== false ? '' :
      (d.appLoggedIn ? '澎湃互联已登录，但妙播播放引擎还未同步；请重新扫码一次' : '请先到「设置」页的小米账号里扫码登录');
  }
  $('#miplayLoginHint').classList.toggle('hidden', d.loggedIn !== false);
  const admHint = $('#miplayAdminHint');
  if (admHint) admHint.classList.toggle('hidden', isAdmin());
  updateMultiHint(d.multiOutputSupported !== false);
}

function updateMultiHint(supported) {
  const count = document.querySelectorAll('#miplayOutputs .out-cb:checked').length;
  const show = !supported && count > 1;
  $('#miplayMultiHint').classList.toggle('hidden', !show);
  $('#miplayMultiReason').textContent = '当前引擎不支持多台同时播放；请只保留一个目标';
}

function applyFamilyFilter() {
  const sel = $('#familySelect');
  const want = sel ? sel.value : '';
  document.querySelectorAll('#miplayOutputs .out-home').forEach((el) => {
    el.classList.toggle('hidden', !want || el.dataset.homeName !== want);
  });
}

async function saveMiplayOutputs() {
  const outputs = Array.from(document.querySelectorAll('#miplayOutputs .out-cb:checked')).map((el) => el.value);
  const r = await api('/api/miplay/outputs', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({outputs})});
  if (!r || r.ok === false) { toast('保存失败：' + ((r && r.error) || '未知错误'), true); return; }
  if (r.warning) toast('已保存。' + r.warning);
  else if (r.multiOutputSupported === false) toast('已保存。当前引擎不支持多台同时播放');
  else toast(r.message || '输出设备已保存');
  await loadMiplayOutputs();
}

$('#refreshMiplayOutputs').addEventListener('click', async () => {
  const r = await api('/api/miplay/sync-devices', {method: 'POST'});
  await loadMiplayOutputs();
  if (!r.ok) toast('刷新设备失败：' + (r.error || '未知错误'), true);
  else toast(r.message || '已刷新输出设备');
});
$('#saveMiplayOutputs').addEventListener('click', saveMiplayOutputs);
$('#miplayOutputs').addEventListener('change', () => {
  const checked = Array.from(document.querySelectorAll('#miplayOutputs .out-cb:checked'));
  const chosenHomes = new Set(checked.map((el) => el.closest('.out-row').dataset.home || '').filter(Boolean));
  const familySel = $('#familySelect');
  if (familySel && chosenHomes.size === 1) familySel.value = checked.find((el) => el.closest('.out-row').dataset.home)?.closest('.out-home')?.dataset.homeName || familySel.value;
  if (chosenHomes.size > 1) {
    const first = chosenHomes.values().next().value;
    checked.forEach((el) => {
      const h = el.closest('.out-row').dataset.home || '';
      if (h && h !== first) el.checked = false;
    });
    toast('只能选择同一家庭的音箱，已保留一个家庭', true);
  }
  applyFamilyFilter();
  syncLocalAudioVisibility();
  updateMultiHint(!!(miplayOutputsData && miplayOutputsData.multiOutputSupported));
});
$('#familySelect').addEventListener('change', () => {
  // 家庭下拉只是「看哪个家庭」的筛选，**不改任何已选输出**（2026-12-27 用户要求：
  // 除了点「保存」，不要修改输出配置）。以前这里会把别的家庭的勾选框全取消，
  // 一保存就把已存好的配置清空了。
  applyFamilyFilter();
  syncLocalAudioVisibility();
  updateMultiHint(!!(miplayOutputsData && miplayOutputsData.multiOutputSupported));
  const hidden = Array.from(document.querySelectorAll('#miplayOutputs .out-cb:checked'))
    .filter((el) => el.closest('.out-home') && el.closest('.out-home').classList.contains('hidden')).length;
  if (hidden) toast('只切换查看的家庭，不改动已选的 ' + hidden + ' 个输出；要改请点「保存」');
});

function syncTransferSwitch(on) {
  const el = $('#transferEnabled');
  if (!el) return;
  el.checked = !!on;
  const lb = $('#transferEnabledLabel');
  if (lb) lb.textContent = on ? '启用' : '停用';
}

$('#remoteEnabled') && $('#remoteEnabled').addEventListener('change', async (e) => {
  const want = e.target.checked;
  const el = e.target;
  const lb = document.getElementById('remoteEnabledLabel');
  // 开启要等设备控制服务起来（实测 6 秒多），期间给个「启动中」并锁住开关，不然像没反应
  if (lb) lb.textContent = want ? '启动中…' : '关闭中…';
  el.disabled = true;
  const r = await api('/api/settings/remote-enabled', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({enabled: want})});
  el.disabled = false;
  if (!r.ok) {
    toast(r.error || '设置失败', true);
    el.checked = !want;
    if (lb) lb.textContent = !want ? '启用' : '停用';
    return;
  }
  toast(r.message || '已保存');
  if (lb) lb.textContent = want ? '启用' : '停用';
  navState.remote = want;
  applyNavVisibility();
  ensureVisiblePage();
});

$('#cameraEnabled') && $('#cameraEnabled').addEventListener('change', async (e) => {
  const want = e.target.checked;
  const el = e.target;
  const lb = document.getElementById('cameraEnabledLabel');
  if (lb) lb.textContent = want ? '启用中…' : '关闭中…';
  el.disabled = true;
  const r = await api('/api/settings/camera-enabled', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({enabled: want})});
  el.disabled = false;
  if (!r.ok) {
    toast(r.error || '设置失败', true);
    el.checked = !want;
    if (lb) lb.textContent = !want ? '启用' : '停用';
    return;
  }
  toast(r.message || '已保存');
  if (lb) lb.textContent = want ? '启用' : '停用';
  navState.camera = want;
  applyNavVisibility();
  ensureVisiblePage();
});

/* ── AI 接口（MCP）─────────────────────────────────────────────────
   开关打开才监听 127.0.0.1:18083；秘钥 = 管理员全部权限，界面只给管理员看。 */
let mcpInfo = null;
async function loadMcp() {
  const panel = document.getElementById('mcpPanel');
  // 认人之前不拉（isAdmin 还是 false），面板本来就是 admin-only
  if (!panel || !me.loaded || !me.admin) return;
  let r = null;
  try { r = await api('/api/mcp'); } catch (e) { r = null; }
  const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  if (!r || !r.ok) { setTxt('mcpState', '读取失败'); return; }
  mcpInfo = r;
  const cb = document.getElementById('mcpEnabled');
  if (cb) cb.checked = !!r.enabled;
  setTxt('mcpEnabledLabel', r.enabled ? '启用' : '停用');
  const keyBox = document.getElementById('mcpKey');
  if (keyBox) keyBox.value = r.key || '';
  setTxt('mcpState', r.running ? '运行中' : (r.enabled ? '已启用但未监听' : '未启用'));
  setTxt('mcpHint', '接入地址：' + (r.url || '') + (r.key ? '' : '（开启后自动生成秘钥）'));
}
$('#mcpEnabled') && $('#mcpEnabled').addEventListener('change', async (e) => {
  const want = e.target.checked;
  const el = e.target;
  const lb = document.getElementById('mcpEnabledLabel');
  if (lb) lb.textContent = want ? '启动中…' : '关闭中…';
  el.disabled = true;
  const r = await api('/api/settings/mcp-enabled', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({enabled: want})});
  el.disabled = false;
  if (!r.ok) {
    toast(r.error || '设置失败', true);
    el.checked = !want;
    if (lb) lb.textContent = !want ? '启用' : '停用';
    await loadMcp();
    return;
  }
  toast(r.message || '已保存');
  await loadMcp();
});
$('#mcpRegen') && $('#mcpRegen').addEventListener('click', async () => {
  const ok = await uiConfirm({ title: '重新生成秘钥',
    body: '旧秘钥立即失效，已经接入的 AI 客户端要改成新秘钥。',
    ok: '重新生成', danger: true });
  if (!ok) return;
  const r = await api('/api/mcp', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action: 'regenerate'})});
  if (!r.ok) { toast(r.error || '生成失败', true); return; }
  toast('已生成新秘钥，旧的已失效');
  await loadMcp();
});
$('#mcpCopy') && $('#mcpCopy').addEventListener('click', async () => {
  const box = document.getElementById('mcpKey');
  if (!box || !box.value) { toast('还没有秘钥，先开启接口', true); return; }
  try { await navigator.clipboard.writeText(box.value); toast('已复制'); }
  catch (e) { box.select(); toast('请手动复制（Ctrl+C）'); }
});

async function loadConfig() {
  const c = await api('/api/config');
  // 授权回调已回填的路径优先，别被配置读取覆盖（尤其是保存失败时用户还要手填兜底）。
  const dirBox = $('#receiveDir');
  if (dirBox) {
    dirBox.placeholder = c.default_receive_dir || '';
    if (!authAppliedPath && !dirBox.value.trim()) dirBox.value = c.receive_dir || c.default_receive_dir || '';
  }
  if ($('#accountScope')) {
    const scope = c.account_scope || 'same';
    savedAccountScope = scope;
    accountScopeDirty = false;
    $('#accountScope').value = scope === 'off' ? 'same' : scope;
  }
  if ($('#deviceName')) {
    $('#deviceName').value = c.device_name || '';
    $('#deviceName').placeholder = c.device_name_default || '';
    $('#deviceName').dataset.saved = $('#deviceName').value;
  }
  syncTransferSwitch((c.account_scope || 'same') !== 'off');
  const remCb = document.getElementById('remoteEnabled');
  if (remCb) remCb.checked = !!c.remote_enabled;
  const remLb = document.getElementById('remoteEnabledLabel');
  if (remLb) remLb.textContent = c.remote_enabled ? '启用' : '停用';
  const camCb = document.getElementById('cameraEnabled');
  if (camCb) camCb.checked = c.camera_enabled !== false;
  const camLb = document.getElementById('cameraEnabledLabel');
  if (camLb) camLb.textContent = c.camera_enabled !== false ? '启用' : '停用';
  navState.transfer = (c.account_scope || 'same') !== 'off';
  navState.fileshare = !!c.fs_broadcast_enabled;
  navState.backup = !!c.fs_broadcast_enabled;
  navState.remote = !!c.remote_enabled;
  navState.camera = c.camera_enabled !== false;
  applyNavVisibility();

}
let recvSaveErr = '';
async function saveReceiveDir(v) {
  recvSaveErr = '';
  if (!v.startsWith('/')) { recvSaveErr = '接收目录必须是绝对路径'; toast(recvSaveErr, true); return false; }
  const r = await api('/api/settings/receive-dir', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({receive_dir: v})});
  if (!r || !r.ok) recvSaveErr = String((r && r.error) || '未知错误');
  toast(r && r.ok ? (r.message || '已保存') : ('失败：' + recvSaveErr), !(r && r.ok));
  if (r.ok) { await loadStatus(); await loadReceived(); }
  return !!r.ok;
}

// ---- 应用日志设置 ----
async function loadLogging() {
  const lv = document.getElementById('logLevel');
  const kp = document.getElementById('logKeep');
  if (!lv || !kp) return;
  // 日志设置仅管理员可读：普通用户不发这个请求，免得每次进设置页都刷一条 403
  if (!isAdmin()) return;
  try {
    const r = await api('/api/settings/logging');
    if (r && r.ok) { lv.value = r.level || 'info'; kp.value = String(r.keep_days || 3); }
  } catch (e) { /* 保持默认 */ }
}
async function saveLogging() {
  const lv = document.getElementById('logLevel');
  const kp = document.getElementById('logKeep');
  const r = await api('/api/settings/logging', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({level: lv.value, keep_days: Number(kp.value)})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
}
async function viewLogs() {
  const box = document.getElementById('logView');
  if (!box) return;
  box.classList.remove('hidden');
  box.textContent = '读取中…';
  try {
    const r = await api('/api/logs?lines=300');
    if (r && r.ok) {
      box.textContent = r.text || '(空)';
      box.scrollTop = box.scrollHeight;
    } else {
      box.textContent = '读取失败：' + ((r && r.error) || '未知错误');
    }
  } catch (e) { box.textContent = '读取失败：' + String((e && e.message) || e); }
}
{
  const btn = document.getElementById('saveLogging');
  if (btn) btn.addEventListener('click', saveLogging);
  const v = document.getElementById('viewLogs');
  if (v) v.addEventListener('click', viewLogs);
  const dl = document.getElementById('dlLogs');
  if (dl) dl.href = API_BASE + '/api/logs/download';
}

// ---- 云端注册管理（等价澎湃备份的「管理注册 NAS」）----
async function loadCloudReg() {
  const el = document.getElementById('regStatus');
  if (!el) return;
  el.textContent = '读取中…';
  try {
    const r = await api('/api/cloud-registration/status' + regQs());
    if (r.ok) {
      // 右上角只要一个数：该账号云端目录里登记了几台。DID/账号尾号这些细节不显示。
      el.textContent = r.registered ? ((r.type20_total || 0) + ' 台') : '未登记';
    } else {
      el.textContent = '查询失败：' + (r.error || '未知错误');
    }
  } catch (e) { el.textContent = '查询失败：' + String((e && e.message) || e); }
  await loadCloudRegList();
}

async function loadCloudRegList() {
  const box = document.getElementById('regList');
  if (!box) return;
  box.innerHTML = '<div class="empty">读取云端目录…</div>';
  let r = null;
  try { r = await api('/api/cloud-registration/devices' + regQs()); } catch (e) { r = null; }
  const list = (r && r.ok && Array.isArray(r.devices)) ? r.devices : null;
  if (!list) {
    box.innerHTML = '<div class="empty">云端目录读取失败' + (r && r.error ? '：' + esc(r.error) : '') + '</div>';
    return;
  }
  if (!list.length) {
    box.innerHTML = '<div class="empty">云端目录里还没有登记任何存储设备</div>';
    return;
  }
  // 2026-12-27 口径：文件管理页不显示账号信息，但要把登记的设备列出来，
  // 每台可以单独注销（只对当前账号的云端目录生效）。
  const fmt = (t) => {
    if (!t) return '—';
    const ms = Number(t) > 1e12 ? Number(t) : Number(t) * 1000;
    const d = new Date(ms);
    return isNaN(d.getTime()) ? '—' : d.toLocaleString('zh-CN', {hour12: false});
  };
  // 不再显示「已注册设备 N 台（在线 N 台）」统计行，直接列设备
  box.innerHTML = list.map((d) => {
      const name = d.label ? esc(d.label) : ('未命名 · ' + esc(String(d.did || '').slice(0, 8)) + '…');
      const op = d.current
        ? '<span class="tag">本机</span>'
        : '<button class="ghost reg-retire" data-did="' + esc(d.did) + '" data-name="' + name + '">注销</button>';
      return '<div class="dir-row" style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)">' +
        '<span class="dir-path" style="flex:1;min-width:0">▤ ' + name + '</span>' +
        '<span style="font-size:12px;color:var(--muted)">' + (d.state === 'active' ? '在线' : esc(d.state || '—')) + '</span>' +
        '<span style="font-size:12px;color:var(--muted)">' + fmt(d.updateTime) + '</span>' + op + '</div>';
    }).join('');
}
async function cloudRegAction(action) {
  const el = document.getElementById('regStatus');
  if (action === 'retire' && !(await uiConfirm({ title: '注销云端登记', body: '注销后手机文件管理器将不再列出本机。', ok: '注销', danger: true }))) return;
  if (el) el.textContent = action === 'retire' ? '正在注销…' : '正在登记…';
  const r = await api('/api/cloud-registration', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: action, accountKey: bkFilterAccountKey || ''})});
  toast(r.ok ? (action === 'retire' ? '已注销云端登记' : '已重新登记') : ('失败：' + (r.error || '未知错误')), !r.ok);
  await loadCloudReg();
}
document.addEventListener('click', async (e) => {
  const btn = (e.target && e.target.closest) ? e.target.closest('.reg-retire') : null;
  if (!btn || btn.disabled) return;
  e.preventDefault();
  const did = btn.dataset.did || '';
  const name = btn.dataset.name || '这台设备';
  if (!did) return;
  if (!(await uiConfirm({ title: '注销云端登记', body: '注销后手机文件管理器里不再显示「' + name + '」。', ok: '注销', danger: true }))) return;
  btn.disabled = true;
  const r = await api('/api/cloud-registration', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'retire', did: did, accountKey: bkFilterAccountKey || ''})});
  toast(r.ok ? '已注销该设备' : ('注销失败：' + (r.error || '未知错误')), !r.ok);
  await loadCloudReg();
});
{
  const pub = document.getElementById('regPublish');
  if (pub) pub.addEventListener('click', () => cloudRegAction('publish'));
  const ret = document.getElementById('regRetire');
  if (ret) ret.addEventListener('click', () => cloudRegAction('retire'));
}

// ---- 文件共享广播开关（本应用自管，不再由澎湃备份控制）----
async function saveFsBroadcast(enabled) {
  const r = await api('/api/settings/fs-broadcast', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({enabled: enabled})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  if (r.ok) { await loadStatus(); await loadFileShare(); }
  return !!r.ok;
}
{
  const cb = document.getElementById('fsBroadcast');
  if (cb) cb.addEventListener('change', async () => {
    const want = cb.checked;
    const ok = await saveFsBroadcast(want);
    if (!ok) { cb.checked = !want; return; }
    navState.fileshare = want;
    navState.backup = want;
    applyNavVisibility();
    ensureVisiblePage();
  });
}

// ---- 备份根目录：保存后影子目录（guicang-devices）跟着走 ----
async function saveBackupRoot(v) {
  if (!v.startsWith('/')) { toast('备份根目录必须是绝对路径', true); return false; }
  // 备份根按 fnOS 用户各存一份：统一走 /api/backup/settings 的 path 字段。
  // （2026-12-27 去掉「管理员走另一个接口」的双写：同一份数据只留一个写入口）
  const url = '/api/backup/settings';
  const r = await api(url, {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path: v})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  if (r.ok) { await loadBackupInfo(); }
  return !!r.ok;
}
const _pickBk = document.getElementById('pickBkRootDir');
if (_pickBk) _pickBk.addEventListener('click', async () => {
  try {
    const path = await pickAndAuthorizeSharedDir('选择备份根目录并授权给澎湃互联');
    if (!path) { toast('已取消或未选中目录，可手填路径'); return; }
    document.getElementById('bkRootDir').value = path;
    await saveBackupRoot(path);
  } catch (e) { toast('选择失败：' + String((e && e.message) || e), true); }
});

// ---- 删除文件方式（回收站 / 直接删除）----
async function loadDeleteMode() {
  const sel = document.getElementById('deleteMode');
  if (!sel) return;
  try {
    const r = await api('/api/settings/delete-mode');
    sel.value = (r && r.delete_mode) || 'system';
  } catch (e) { /* 读失败保持默认 */ }
}

// 删除方式保存（2026-12-30 起 SMB 密码由应用生成，不再从这里提交）
async function saveFsSettings() {
  const sel = document.getElementById('deleteMode');
  const btn = document.getElementById('fsSettingsSave');
  const label = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  const msgs = [];
  let bad = false;
  const r1 = await api('/api/settings/delete-mode', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({delete_mode: sel ? sel.value : 'system'})});
  if (r1 && r1.ok) msgs.push('删除方式已保存');
  else { bad = true; msgs.push('删除方式失败：' + ((r1 && r1.error) || '未知错误')); }
  if (btn) { btn.disabled = false; btn.textContent = label || '保存'; }
  toast(msgs.join('；'), bad);
}

async function saveAccountScope(scope) {
  const r = await api('/api/settings/account-scope', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({account_scope: scope})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  // 开关/下拉改完必须刷新状态栏与设备列表，否则顶部 chip 和互传状态还是旧值
  if (r.ok) {
    savedAccountScope = scope;
    accountScopeDirty = false;
    await loadStatus();
    await loadDevices();
    syncTransferSwitch(scope !== 'off');
  }
  return !!r.ok;
}
$('#accountScope') && $('#accountScope').addEventListener('change', () => {
  accountScopeDirty = true;
});
// 互传设置只有一个保存按钮：范围 + 接收目录一起提交
$('#saveTransferSettings') && $('#saveTransferSettings').addEventListener('click', async () => {
  const scopeEl = $('#accountScope');
  const scope = scopeEl ? scopeEl.value : 'same';
  // 后端已是 off 且用户没有动过下拉时，保持 off，只保存接收目录。
  const preserveOff = !!(me && me.admin && scopeEl
    && savedAccountScope === 'off' && !accountScopeDirty);
  const dir = ($('#receiveDir').value || '').trim();
  if (!dir || !dir.startsWith('/')) {
    toast('接收目录必须是绝对路径', true);
    return;
  }
  // 账号范围是全局设置（仅管理员）；只有下拉存在时才提交，避免管理员保存接收目录
  // 把已选的「任何人的」重置回默认 same。接收目录按 fnOS 用户各存一份，普通用户只提交目录。
  if (me && me.admin && scopeEl && !preserveOff) {
    const r1 = await api('/api/settings/account-scope', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({account_scope: scope})});
    if (!r1.ok) { toast('范围保存失败：' + (r1.error || '未知错误'), true); return; }
    savedAccountScope = scope;
    accountScopeDirty = false;
  }
  const r2 = await api('/api/settings/receive-dir', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({receive_dir: dir})});
  if (!r2.ok) { toast('目录保存失败：' + (r2.error || '未知错误'), true); return; }
  toast(r2.message || '已保存');
  await loadStatus(); await loadDevices(); await loadReceived();
  if (me && me.admin && scopeEl) syncTransferSwitch(preserveOff ? false : scope !== 'off');
});

// ---- 设备控制（HyperClix 远程控制）----
let remoteAutoStarted = false;
function renderRemote(r) {
  const state = $('#remoteState');
  if (!state) return;
  r = r || {};
  const accounts = r.accounts || [];
  const parts = [r.available ? (r.running ? '运行中' : '未启动') : '运行时缺失'];
  if (r.port) parts.push('127.0.0.1:' + r.port);
  if (!accounts.length) parts.push('无手机登录态');
  state.textContent = parts.join(' · ');
  $('#remoteReload').disabled = !r.running;
  const ph = $('#remotePlaceholder');
  if (ph && !r.running) {
    ph.innerHTML = isAdmin()
      ? '设备控制未开启：到「设置 → 广播与发现 → 广播开关」打开「设备控制」，服务会自动启动，这里显示手机画面。<a class="link-btn" href="#settings">前往设置</a>'
      : '设备控制未开启，请管理员到「设置 → 广播与发现 → 广播开关」打开「设备控制」。';
  }
  const acctHint = $('#remoteAcctHint');
  if (acctHint) {
    const noAcct = r.running && r.accountReady === false;
    acctHint.classList.toggle('hidden', !noAcct);
    if (noAcct) acctHint.textContent = '设备控制里还没有你绑定的小米账号（尾号 ' +
      ((me && me.tail) || '----') + '）的登录态，需要先用这个账号在设备控制里登录一次；'
      + '在那之前只会显示你自己的设备、无法建立镜像。';
  }
  if (r.running && $('#remoteFrame').hidden) attachRemoteFrame();
  if (!r.running && !$('#remoteFrame').hidden) detachRemoteFrame();
}
function attachRemoteFrame() {
  const frame = $('#remoteFrame');
  $('#remotePlaceholder').hidden = true;
  frame.hidden = false;
  // API_BASE 兼顾端口入口（/）与统一网关（/app/mike-hyper/）。
  frame.src = API_BASE + '/control/?t=' + Date.now();
}
function detachRemoteFrame() {
  const frame = $('#remoteFrame');
  frame.hidden = true;
  frame.src = 'about:blank';
  const ph = $('#remotePlaceholder');
  ph.hidden = false;
  ph.textContent = '设备控制未运行，请到「设置」页开启开关';
}
async function ensureRemote() {
  // 进入页面只读状态：启停由「设置」页的设备控制开关负责
  const st = await api('/api/remote/status');
  renderRemote(st);
}
$('#remoteReload').addEventListener('click', () => { attachRemoteFrame(); toast('已重新加载画面'); });

const AUTH_STATE_KEY = 'mh-app-auth-state';
const AUTH_MODE_KEY = 'mh-app-auth-mode';
function setAuthStatus(msg, bad, hide) {
  const el = $('#authStatus');
  if (!el) return;
  if (hide || !msg) { el.textContent = ''; el.classList.add('hidden'); return; }
  el.textContent = msg;
  el.classList.toggle('bad', !!bad);
  el.classList.remove('hidden');
}
function authBaseOrigin() {
  // 与 SDK getAppAuthBaseUrl 一致：iframe 优先用宿主（referrer）origin。
  try { if (document.referrer) return new URL(document.referrer).origin; } catch (_) {}
  return location.origin;
}
async function startAppAuth(method, params, mode) {
  if (window.parent === window && !window.trimDesktop) {
    setAuthStatus('当前不是飞牛桌面宿主；请从飞牛桌面打开“澎湃互联”后再选择目录/文件。', true);
    toast('请从飞牛桌面打开应用后再授权', true);
    return;
  }
  let state = 'mh-auth';
  try {
    state = 'mh-pick-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
    sessionStorage.setItem(AUTH_STATE_KEY, state);
    sessionStorage.setItem(AUTH_MODE_KEY, mode);
  } catch (_) {}
  const redirectUri = location.href.split('?')[0].split('#')[0];
  setAuthStatus(mode === 'send-files' ? '正在打开飞牛文件选择器…' : '正在打开飞牛目录选择器…');
  try {
    const app = await getTrimApp();
    if (app && typeof app.openAppAuth === 'function') {
      await app.openAppAuth(method, {
        appName: 'mike-hyper',
        redirectUri,
        state,
        ...params,
      }, {target: '_self'});
      return;
    }
  } catch (_) {}
  // SDK 不可用时的兜底：仍按官方路由拼 URL（method 决定 pick-user-file / pick-shared-file）。
  const route = {
    pickUserFile: '/app-auth/pick-user-file',
    pickSharedFile: '/app-auth/pick-shared-file',
    authorizeUserFile: '/app-auth/authorize-user-file',
  }[method];
  if (!route) throw new Error('不支持的授权方法：' + method);
  const u = new URL(route, authBaseOrigin());
  u.searchParams.set('appName', 'mike-hyper');
  u.searchParams.set('redirectUri', redirectUri);
  u.searchParams.set('state', state);
  if (method === 'pickUserFile') {
    u.searchParams.set('directory', params.directory ? 'true' : 'false');
    if (params.multiple) u.searchParams.set('multiple', 'true');
    if (Array.isArray(params.accept) && params.accept.length) u.searchParams.set('accept', params.accept.join(','));
  }
  if (params.title) u.searchParams.set('title', params.title);
  if (params.okText) u.searchParams.set('okText', params.okText);
  u.searchParams.set('sidebarGroup', 'myFiles,otherShare,favorites');
  location.assign(u.toString());
}
function normalizeAuthPaths(resp) {
  if (Array.isArray(resp)) return resp.filter((x) => typeof x === 'string' && x);
  if (resp && Array.isArray(resp.data)) return resp.data.filter((x) => typeof x === 'string' && x);
  if (resp && typeof resp.data === 'string' && resp.data) return [resp.data];
  return [];
}
async function applyPickedDir(path) {
  if (!path || !path.startsWith('/')) {
    setAuthStatus('授权返回的路径无效（' + (path || '空') + '），可在输入框手填绝对路径。', true);
    toast('目录授权失败：返回路径无效', true);
    return false;
  }
  $('#receiveDir').value = path;
  authAppliedPath = path;
  setAuthStatus('已选择 ' + path + '，正在保存…');
  const ok = await saveReceiveDir(path);
  setAuthStatus(ok ? '目录已授权并保存：' + path
    : ('目录已选择但保存失败：' + (recvSaveErr || '未知错误')
       + '。可手填另一个绝对路径，或点「保存」重试。'), !ok);
  return ok;
}

// 授权/选择器失败时把宿主返回的原文回传后端写日志 —— 这类失败后端收不到请求，
// 不落一条日志的话事后完全无法判断卡在哪一层。
const APP_VERSION = '20261229ui4';   // 与 index.html 的 ?v= 保持一致，排障时核对前端版本
function reportClientError(tag, msg, extra) {
  try {
    api('/api/diag/client', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tag: String(tag || ''), msg: String(msg || ''), extra: String(extra || '') }),
    }).catch(() => {});
  } catch (_) {}
}

// 授权目录。飞牛宿主的「授权」有两套语义（2026-12-26 查宿主前端核实，
// /usr/trim/www/assets/index-ChoLSUiy.js）：
//   pickSharedFile / authorizeSharedFile → addAppAuthorizationFolder（应用级）
//       宿主先判 isAdmin，非管理员直接返回 common.adminOnlyOperation
//       （文案「仅管理员可进行此操作」）—— 这是**系统**的限制，不是我们的
//   pickUserFile  / authorizeUserFile   → addUserAuthorizationPath（该用户 + 该应用）
//       不判 isAdmin，而且 pickUserFile 内部就把授权写好了，不用再调一次
// 所以：管理员走应用级（沿用现有链路，手机/多端都能用）；
//      普通用户走用户级，一步完成「选择 + 授权」，且只作用于他自己。
async function pickAndAuthorizeSharedDir(title) {
  const app = await getTrimApp();
  if (app.isStandaloneWeb) {
    throw new Error('请从飞牛桌面打开澎湃互联后再选择接收目录');
  }
  const opts = {
    directory: true,
    creatable: true,
    title: title || '选择接收目录并授权给澎湃互联',
  };
  const isAdmin = !!(me && me.admin);
  // 排障打点：这条链失败时后端收不到请求，只能靠前端把每一层的返回值送回来。
  reportClientError('pick/enter', 'admin=' + isAdmin,
    'v=' + APP_VERSION + ' pickUserFile=' + (typeof app.pickUserFile) +
    ' pickFile=' + (typeof app.pickFile) + ' authorizeSharedFile=' + (typeof app.authorizeSharedFile));
  if (!isAdmin && typeof app.pickUserFile === 'function') {
    let mine;
    try {
      mine = await app.pickUserFile(opts);          // 宿主内部已完成授权
    } catch (e) {
      reportClientError('pickUserFile/throw', String((e && e.message) || e), 'v=' + APP_VERSION);
      throw e;
    }
    reportClientError('pickUserFile/ret', JSON.stringify(mine == null ? null : mine).slice(0, 300),
      'v=' + APP_VERSION);
    const minePaths = normalizeAuthPaths(mine);
    if (!minePaths.length) reportClientError('pickUserFile/empty', '返回里没有路径', 'v=' + APP_VERSION);
    return minePaths.length ? minePaths[0] : null;
  }
  try {
    const picked = await app.pickFile(opts);
    reportClientError('pickFile/ret', JSON.stringify(picked == null ? null : picked).slice(0, 300),
      'v=' + APP_VERSION);
    const paths = normalizeAuthPaths(picked);
    if (!paths.length) return null;
    const path = paths[0];
    const resp = await app.authorizeSharedFile(path);
    reportClientError('authorizeSharedFile/ret', JSON.stringify(resp == null ? null : resp).slice(0, 300),
      'path=' + path + ' v=' + APP_VERSION);
    if (resp && typeof resp.code === 'number' && resp.code !== 0) {
      throw new Error(resp.msg || ('授权失败，宿主返回错误码 ' + resp.code));
    }
    return path;
  } catch (e) {
    // 应用级授权被宿主拒（例如「应用鉴权异常」）时，退回用户级授权：
    // pickUserFile 走的是「该用户 + 该应用」的授权路径，不判 isAdmin，内部就会写好授权。
    const err = String((e && e.message) || e);
    reportClientError('appAuth/fallback', err, 'v=' + APP_VERSION);
    if (typeof app.pickUserFile === 'function') {
      const mine = await app.pickUserFile(opts);
      reportClientError('pickUserFile/ret', JSON.stringify(mine == null ? null : mine).slice(0, 300),
        'v=' + APP_VERSION);
      const minePaths = normalizeAuthPaths(mine);
      if (minePaths.length) return minePaths[0];
    }
    throw e;
  }
}

$('#pickReceiveDir').addEventListener('click', async () => {
  try {
    setAuthStatus('正在打开飞牛目录选择器…');
    const path = await pickAndAuthorizeSharedDir();
    if (!path) {
      setAuthStatus('已取消或未选中目录；可手填绝对路径后保存。');
      toast('已取消或未选中目录，可手填路径');
      return;
    }
    await applyPickedDir(path);
  } catch (e) {
    const msg = String((e && e.message) || e);
    reportClientError('pickReceiveDir', msg, 'v=' + APP_VERSION);
    setAuthStatus('目录选择失败：' + msg + '。可手填绝对路径作为兜底。', true);
    toast('目录选择失败：' + msg, true);
  }
});

// 解析 /app-auth/* 回调：method / status / path / state / error。
// 与 SDK parseAppAuthCallback 同口径：path 是 JSON 字符串数组，status 为 success/cancel/error。
function parseAuthCallback() {
  const p = new URLSearchParams(location.search);
  if (!p.has('method')) return null;
  const method = p.get('method') || '';
  if (!['pickUserFile', 'pickSharedFile', 'authorizeUserFile', 'pickFile'].includes(method)) return null;
  let paths = [];
  const raw = p.get('path') || p.get('data');
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) paths = parsed.filter((x) => typeof x === 'string' && x);
      else if (typeof parsed === 'string' && parsed) paths = [parsed];
    } catch (_) {
      if (raw.startsWith('/')) paths = [raw];
    }
  }
  return {
    method,
    status: (p.get('status') || '').toLowerCase(),
    error: p.get('error') || '',
    state: p.get('state') || '',
    appName: p.get('appName') || '',
    paths,
  };
}
async function handleAuthCallback() {
  const cb = parseAuthCallback();
  if (!cb) return;
  history.replaceState(null, '', location.pathname + location.hash);
  let expected = '';
  let mode = 'receive-dir';
  try {
    expected = sessionStorage.getItem(AUTH_STATE_KEY) || '';
    mode = sessionStorage.getItem(AUTH_MODE_KEY) || 'receive-dir';
    sessionStorage.removeItem(AUTH_STATE_KEY);
    sessionStorage.removeItem(AUTH_MODE_KEY);
  } catch (_) {}
  if (expected && cb.state && cb.state !== expected) {
    setAuthStatus('授权回调 state 不匹配，已忽略本次结果；请重新发起选择。', true);
    toast('授权回调校验失败，请重试', true);
    return;
  }
  const isFiles = mode === 'send-files';
  if (cb.status === 'success') {
    if (!cb.paths.length) {
      setAuthStatus('授权成功但未返回路径，请重试。', true);
      toast('授权成功但未返回路径，请重试', true);
      return;
    }
    if (isFiles) {
      $('#sendPaths').value = cb.paths.join('\n');
      toast('已选择 ' + cb.paths.length + ' 个文件');
      if (sendTargets.size) await sendCurrent();
      else toast('已选好 ' + cb.paths.length + ' 个文件，请先点选目标设备');
    } else {
      await applyPickedDir(cb.paths[0]);
    }
    return;
  }
  if (cb.status === 'cancel') {
    setAuthStatus(isFiles ? '已取消文件选择。' : '已取消目录选择；可手填绝对路径后保存。');
    toast(isFiles ? '已取消文件选择' : '已取消目录选择');
    return;
  }
  const why = cb.error === 'access_denied' ? '访问被拒绝' : (cb.error || cb.status || '未知错误');
  setAuthStatus((isFiles ? '文件授权失败：' : '目录授权失败：') + why + '。', true);
  toast((isFiles ? '文件授权失败：' : '目录授权失败：') + why, true);
}

// 登录区是 if/else：扫码中只显示二维码；已登录只显示账号信息；都没就提示点登录
let qrActive = false;
let lastAccount = {};
function renderAccountUI(a) {
  const logged = !!(a && a.loggedIn);
  const scanning = qrActive;
  $('#accountStatus').classList.toggle('hidden', !logged || scanning);
  $('#qrPanel').classList.toggle('hidden', !scanning);
  $('#qrIdle').classList.toggle('hidden', logged || scanning);
  $('#accountLogin').classList.toggle('hidden', scanning);
  $('#accountLogout').classList.toggle('hidden', !logged || scanning);
  const hint = $('#accountHint');
  if (hint) hint.textContent = scanning ? '扫码中' : (logged ? '已登录' : '未登录');
}

async function loadAccount() {
  const r = await api('/api/account/status');
  const a = r || {};
  lastAccount = a;
  // 界面只显示尾号（跟妙播的「尾号 3853」一致），完整 ID 放 title 里备查
  const rawAcct = String(a.displayName || a.userId || '-');
  // 后端有时把 userId 当 displayName 返回，所以按「是不是纯数字 ID」判断，不只看有没有 displayName
  const acctLabel = /^\d{6,}$/.test(rawAcct) ? '尾号 ' + rawAcct.slice(-4) : rawAcct;
  $('#accountStatus').innerHTML =
    `<div><span>登录状态</span><b class="${a.loggedIn ? 'ok' : 'warn'}">${a.loggedIn ? '已登录' : '未登录'}</b></div>` +
    `<div><span>账号</span><b title="${esc(a.displayName || a.userId || '')}">${esc(acctLabel)}</b></div>` +
    `<div><span>证书</span><b class="${a.tokenAvailable ? 'ok' : 'warn'}">${a.tokenAvailable ? '已就绪' : '生成中/未就绪'}</b></div>` +
    `<div><span>本地会话</span><b>${a.localSession ? '有' : '无'}</b></div>`;
  // 本机同一时间只有一个活动小米会话：不属于本人时只说清楚归属，
  // 不显示别人的 userId / 昵称（2026-12-27 账号归属隔离）。
  if (a.activeIsOther) {
    $('#accountStatus').innerHTML +=
      `<div><span>归属</span><b class="warn">本机当前登录的是另一个小米账号` +
      (a.boundTail ? `；你绑定的是尾号 ${esc(a.boundTail)}` : '；你还没有绑定自己的小米账号') +
      `，退出/换绑要管理员操作</b></div>`;
  } else if (a.activeUnbound) {
    $('#accountStatus').innerHTML +=
      `<div><span>归属</span><b class="warn">本机当前登录的账号还没绑定到你的 fnOS 用户</b></div>`;
  }
  // 2026-12-27 口径：设置页只显示「你自己那个账号」，不再列主/副账号明细
  // （副账号由本机所有者在别处维护，普通用户与这里无关）。
  const owner = !!(me && me.admin);
  $('#accountLogin').textContent = a.loggedIn ? (owner ? '扫码登录/添加账号' : '扫码登录') : '扫码登录';
  // 互传不可用时给明确引导，而不是让入口直接消失
  if (!me.interconnect) {
    const why = me.interconnectReason || '';
    const tip = why === 'no-binding'
      ? '你还没绑定小米账号：点「扫码登录」用要绑定的那个小米账号扫码，登录后自动绑定到当前飞牛账号'
      : (why === 'account-offline'
        ? '你绑定了小米账号但当前不在线：确认手机「澎湃互联」已登录后稍等刷新'
        : (why === 'profile-unreadable' ? '你的用户档案读不出来（权限问题），请联系管理员' : ''));
    if (tip) $('#accountStatus').innerHTML += `<div><span>互传</span><b class="warn">${esc(tip)}</b></div>`;
  }
  if (a.error) $('#accountStatus').innerHTML += `<div><span>错误</span><b class="warn">${esc(a.error)}</b></div>`;
  renderAccountUI(a);
}
function stopQr() {
  if (qrTimer) { clearTimeout(qrTimer); qrTimer = null; }
  qrActive = false;
  renderAccountUI(lastAccount);
}
async function pollQr(sid) {
  const r = await api('/api/account/qr-poll?sid=' + encodeURIComponent(sid));
  if (r.state === 'confirmed') {
    stopQr();
    toast(r.accepted === false ? ('登录已确认，但同步失败：' + (r.error || '未知错误')) : '小米账号登录成功', r.accepted === false);
    await loadAccount(); await loadDevices();
  } else if (r.state === 'expired' || r.state === 'failed' || !r.ok) {
    stopQr();
    toast('二维码已过期或登录失败，请重新获取', true);
  } else {
    qrTimer = setTimeout(() => pollQr(sid), 1600);
  }
}
$('#accountLogin').addEventListener('click', async () => {
  // 单活语义：本机同一时间只服务一个小米账号，登录会切走当前账号，先说清楚再动手
  if (lastAccount && lastAccount.loggedIn) {
    const who = lastAccount.displayName || lastAccount.userId || '当前账号';
    const ok = await uiConfirm({
      title: '扫码登录小米账号',
      body: '扫的如果是当前账号「' + who + '」，会刷新它的登录；'
          + '如果是另一个小米账号，会作为副账号加入互传（副账号只做互传，妙播/音箱/备份仍归主账号）。继续？',
      ok: '继续扫码登录',
    });
    if (!ok) return;
  }
  if (qrTimer) { clearTimeout(qrTimer); qrTimer = null; }
  qrActive = true;
  renderAccountUI(lastAccount);
  const r = await api('/api/account/qr', {method: 'POST'});
  if (!r.ok) {
    toast('获取二维码失败：' + (r.error || '未知错误'), true);
    qrActive = false;
    renderAccountUI(lastAccount);
    return;
  }
  // qr_url 是服务器根路径（/api/account/qr-image?...），经飞牛网关访问时页面
  // 实际在 /app/mike-hyper/ 下，必须补 API_BASE，否则 <img> 404 显示不出二维码。
  $('#accountQr').src = API_BASE + r.qr_url + '&t=' + Date.now();
  $('#qrHint').textContent = '用小米手机扫码并在手机上确认登录';
  renderAccountUI(lastAccount);
  qrTimer = setTimeout(() => pollQr(r.sid), 1200);
});
$('#cancelQr').addEventListener('click', stopQr);
$('#accountLogout').addEventListener('click', async () => {
  if (!(await uiConfirm({ title: '退出小米账号', body: '会清除本应用的登录会话和证书，手机将不再能发现本机。', ok: '退出登录', danger: true }))) return;
  const r = await api('/api/account/logout', {method: 'POST'});
  toast(r.ok ? '已退出登录' : ('退出失败：' + (r.error || '未知错误')), !r.ok);
  await loadAccount(); await loadDevices();
});

// ===== 备份账号登记与同时在线 =====
let bkpQrTimer = null;
function stopBkpQr() {
  if (bkpQrTimer) { clearTimeout(bkpQrTimer); bkpQrTimer = null; }
  const panel = document.getElementById('acctQrPanel');
  if (panel) panel.classList.add('hidden');
}
// 账号卡上显示「这个账号下有几台设备有备份」
function acctDeviceCount(folder) {
  const mine = (bkDevices || []).filter((d) => (d.account_folder || '') === (folder || ''));
  const backed = mine.filter((d) => d.has_backup).length;
  if (!mine.length) return '暂无设备';
  return mine.length + ' 台' + (backed ? ' · ' + backed + ' 有备份' : '');
}

// 2026-12-26：多账号切换停用后，这个面板只显示「当前 fnOS 账号绑定的那一个小米账号」。
// 数据来源 = /api/whoami 的 mapped.xiaomi（映射表）+ /api/account/status（当前登录态）。
async function loadAcctCurrent() {
  const box = document.getElementById('acctCurrent');
  if (!box) return;
  const [w, r] = await Promise.all([api('/api/whoami'), api('/api/account/status')]);
  const a = r || {};
  const xi = (w && w.mapped && w.mapped.xiaomi) || null;
  const me = (w && w.user) || {};
  const who = me.name ? (me.name + (me.uid ? '（uid ' + me.uid + '）' : '')) : '未识别（本机直连）';
  let bound = '<b class="warn">未绑定小米账号</b>';
  if (xi) {
    let at = '';
    if (xi.boundAt) {
      const d = new Date(Number(xi.boundAt) * 1000);
      at = isNaN(d.getTime()) ? '' : (' · ' + d.toLocaleString('zh-CN', {hour12: false}));
    }
    bound = '已绑定 · 尾号 <b>' + esc(xi.tail || '?') + '</b>' + esc(at);
  }
  box.innerHTML =
    `<div><span>fnOS 账号</span><b>${esc(who)}</b></div>` +
    `<div><span>绑定的小米账号</span>${bound}</div>` +
    `<div><span>登录状态</span><b class="${a.loggedIn ? 'ok' : 'warn'}">${a.loggedIn ? '已登录' : '未登录'}</b></div>` +
    `<div><span>当前会话</span><b>${esc(a.displayName || a.userId || '-')}</b></div>`;
}

// 文件管理页：账号列表（登录态 / 同时在线 / 删除）—— 已停用，保留代码供回滚
async function loadAccountList() {
  // 2026-12-26 多账号切换停用：index.html 里 #acctList 已注释掉。
  // 但 bkActiveFolder / bkDevices 是备份页和回收站筛账号的依据，必须照样备好，
  // 所以不能在这里直接 return —— 渲染那一步才判 box。
  const box = document.getElementById('acctList');
  let r = null;
  try { r = await api('/api/backup/accounts'); } catch (e) { r = null; }
  // 文件管理页不跑 loadBackupInfo，设备数得自己保证 bkDevices 有值
  if (!(bkDevices || []).length) {
    try { const bi = await api('/api/backup/info'); bkDevices = (bi && bi.devices) || []; } catch (e) { /* 忽略 */ }
  }
  const prevActive = bkActiveFolder;
  bkActiveFolder = (r && r.activeFolder) || "";
  const items = (r && r.accounts) || [];
  if (bkActiveFolder && bkActiveFolder !== prevActive && document.getElementById('bkpTrashList')) {
    bkpLoadTrash().catch(() => {});
  }
  const tagOf = (x) => x.uidLast4 || (String(x.folder || '').replace(/^小米账号-/, '').split('-')[0] || '----');
  if (!items.length) {
    if (box) box.innerHTML = '<div class="empty">还没有登记过账号' +
      (r && r.loggedIn ? '（当前已登录，可点「登记当前账号」）' : '') + '</div>';
    return;
  }
  bkAccountsCache = items;
  // 没手动选过就默认落在当前生效账号，卡片与云端注册区都跟它走
  // 2026-12-26 多用户改造：账号下拉已注释，筛选器必须恒为空，否则设备
  // （平铺布局 account_folder 为 ''）会被筛成 0，出现「存储空间 2 台、设备区说没有」的矛盾。
  bkFilterAccount = '';
  setActiveAccount('');
  if (!box) return;      // 多账号卡片已停用，数据备好就走
  box.innerHTML = items.map((x) => {
    const tag = tagOf(x);
    const multi = x.multiEnabled && x.subservice;
    const bad = multi && !(x.subservice.kcp && x.subservice.mdns);
    // 三种状态要分清，别把「副账号同时在线」写成「未登录」：
    //   current = 当前主账号登录的那个；multiEnabled = 开了同时在线的副账号；其余才是没启用
    const state = x.current ? '<span class="bkp-online">● 当前登录</span>'
      : (bad ? '<span class="warn">● 同时在线异常</span>'
             : (multi ? '<span class="bkp-online">● 同时在线</span>'
                      : '<span class="bkp-offline">● 未启用</span>'));
    const tip = [x.folder || '', '首次 ' + (x.firstAt || '—'),
      multi ? ('同时在线 · 端口 ' + (x.kcpPort || '—')) : ''].filter(Boolean).join('\n');
    const picked = (x.folder || '') === bkFilterAccount;
    return '<div class="bkp-acct is-clickable' + (picked ? ' is-active' : '') +
      '" data-filter="' + esc(x.folder || '') + '" title="' + esc(tip) + '">' +
      '<div class="bkp-acct-head"><b>' + esc(x.displayName || ('尾号 ' + tag)) + '</b>' +
      '<span class="bkp-tag">尾号 ' + esc(tag) + '</span>' + state +
      (x.active ? '<span class="bkp-tag">主账号</span>' : '') +
      '<span class="acct-count">' + acctDeviceCount(x.folder) + '</span></div>' +
      '<p>最近 ' + esc(x.lastAt || '—') + ' · 登录 ' + (x.count || 0) + ' 次' +
      (bad ? ' · KCP ' + (x.subservice.kcp ? '运行中' : '未运行') +
             ' · 广播 ' + (x.subservice.mdns ? '运行中' : '未运行') : '') + '</p>' +
      '<div class="bkp-acct-actions">' +
      (x.active ? '' :
        '<button class="ghost admin-only" data-multi="' + esc(x.accountKey) + '" data-on="' + (x.multiEnabled ? '0' : '1') + '">' +
          (x.multiEnabled ? '关闭同时在线' : '开启同时在线') + '</button>' +
        '<button class="ghost admin-only" data-rm="' + esc(x.accountKey) + '">删除记录</button>') +
      '</div></div>';
  }).join('');
  box.querySelectorAll('[data-filter]').forEach((el) => el.addEventListener('click', (ev) => {
    if (ev.target.closest('button')) return;   // 卡里的按钮自己处理
    acctSelect(el.dataset.filter || '');
  }));
  box.querySelectorAll('[data-multi]').forEach((b) => b.addEventListener('click', async () => {
    const on = b.dataset.on === '1';
    b.disabled = true;
    const rr = await api('/api/backup/accounts', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: on ? 'enable_multi' : 'disable_multi', accountKey: b.dataset.multi})});
    toast(rr.ok ? (rr.message || '已处理') : ('失败：' + (rr.error || '未知错误')), !rr.ok);
    b.disabled = false;
    loadAccountList();
    loadBkpAccountFilter();
  }));
  box.querySelectorAll('[data-rm]').forEach((b) => b.addEventListener('click', async () => {
    if (!(await uiConfirm({ title: '删除账号记录', body: '只删除这条记录，不影响当前登录状态。', ok: '删除', danger: true }))) return;
    const rr = await api('/api/backup/accounts', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: 'remove', accountKey: b.dataset.rm})});
    toast(rr.ok ? '已删除记录' : ('删除失败：' + (rr.error || '未知错误')), !rr.ok);
    loadAccountList();
    loadBkpAccountFilter();
  }));
}

// 云端注册接口的账号参数：空串表示主账号
function regQs() {
  return bkFilterAccountKey ? ('?accountKey=' + encodeURIComponent(bkFilterAccountKey)) : '';
}

// 记下当前选中账号的 accountKey（云端注册要靠它定位到该账号那份登记）
function setActiveAccount(folder) {
  bkFilterAccount = folder || '';
  const hit = (bkAccountsCache || []).find((x) => (x.folder || '') === bkFilterAccount);
  bkFilterAccountKey = hit ? String(hit.accountKey || '') : '';
}

// 点账号卡 = 切到该账号。云端登记本身是本机一条、对所有账号生效，
// 所以这里至少把「当前账号」标出来，免得切完以为没反应。
function acctSelect(folder) {
  setActiveAccount(folder);
  document.querySelectorAll('#acctList .bkp-acct').forEach((el) => {
    el.classList.toggle('is-active', (el.dataset.filter || '') === bkFilterAccount);
  });
  loadCloudReg().catch(() => {});
}

// 备份页：只留一个单选下拉框，用来筛「已备份的设备」和回收站
async function loadBkpAccountFilter() {
  const sel = document.getElementById('bkpAccountSelect');
  if (!sel) return;
  let r = null;
  try { r = await api('/api/backup/accounts'); } catch (e) { r = null; }
  bkActiveFolder = (r && r.activeFolder) || "";
  const items = (r && r.accounts) || [];
  const tagOf = (x) => x.uidLast4 || (String(x.folder || '').replace(/^小米账号-/, '').split('-')[0] || '----');
  if (!items.length) {
    sel.innerHTML = '<option value="">还没有登记过账号</option>';
    sel.disabled = true;
    bkFilterAccount = '';
    return;
  }
  sel.disabled = false;
  // 不设「全部账号」这一项：下拉框始终锁定在某个具体账号上，默认落在当前生效账号。
  sel.innerHTML = items.map((x) => '<option value="' + esc(x.folder || '') + '">' +
    esc(x.displayName || ('尾号 ' + tagOf(x))) + (x.current ? '（当前登录）' : '') +
    ' · ' + acctDeviceCount(x.folder) + '</option>').join('');
  bkAccountsCache = items;
  const want = bkFilterAccount || bkActiveFolder || (items[0].folder || '');
  const hit = items.find((x) => (x.folder || '') === want) || items[0];
  sel.value = hit.folder || '';
  setActiveAccount(sel.value);
}
if (document.getElementById('bkpAccountSelect')) {
  document.getElementById('bkpAccountSelect').addEventListener('change', (e) => {
    setActiveAccount(e.target.value || '');
    bkpRenderGrid();
    bkpLoadTrash();
    const grid = document.getElementById('bkpDeviceGrid');
    if (grid && bkFilterAccount) grid.scrollIntoView({ block: 'nearest' });
  });
}

async function syncBackupAccount() {
  const r = await api('/api/backup/accounts', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'sync'})});
  toast(r.ok ? (r.message || '已登记') : ('登记失败：' + (r.error || '未知错误')), !r.ok);
  if (r.ok) { loadAccountList(); loadBkpAccountFilter(); }
}
async function pollBkpQr(sid) {
  const r = await api('/api/account/qr-poll?sid=' + encodeURIComponent(sid));
  if (r.state === 'confirmed') {
    stopBkpQr();
    toast(r.accepted === false ? ('登录已确认，但同步失败：' + (r.error || '未知错误')) : '小米账号登录成功', r.accepted === false);
    await loadAccount();
    await loadDevices();
    if (r.accepted !== false) await syncBackupAccount();
  } else if (r.state === 'expired' || r.state === 'failed' || !r.ok) {
    stopBkpQr();
    toast('二维码已过期或登录失败，请重新获取', true);
  } else {
    bkpQrTimer = setTimeout(() => pollBkpQr(sid), 1600);
  }
}
const acctLogin = document.getElementById('acctLogin');
if (acctLogin) acctLogin.addEventListener('click', async () => {
  stopBkpQr();
  const r = await api('/api/account/qr', {method: 'POST'});
  if (!r.ok) { toast('获取二维码失败：' + (r.error || '未知错误'), true); return; }
  const img = document.getElementById('acctQrImg');
  if (img) img.src = API_BASE + r.qr_url + '&t=' + Date.now();
  const panel = document.getElementById('acctQrPanel');
  if (panel) panel.classList.remove('hidden');
  bkpQrTimer = setTimeout(() => pollBkpQr(r.sid), 1200);
});
// 分裂按钮的右侧箭头：主按钮照常干活，箭头只负责把次一级操作展开
function bindSplitCaret(caretId, boxId) {
  const btn = document.getElementById(caretId);
  if (!btn) return;
  btn.addEventListener('click', () => {
    const box = document.getElementById(boxId);
    const open = btn.getAttribute('aria-expanded') === 'true';
    btn.setAttribute('aria-expanded', String(!open));
    if (box) box.classList.toggle('hidden', open);
    // 展开时把外层圆角切成「上圆下方」，让次级按钮和主按钮拼成一整块
    const wrap = btn.closest('.split-wrap');
    if (wrap) wrap.classList.toggle('is-open', !open);
  });
}
bindSplitCaret('acctMore', 'acctMoreBox');   // 用小米账号登录 → 登记当前账号
bindSplitCaret('regMore', 'regMoreBox');     // 重新登记本机 → 注销云端登记
bindSplitCaret('logsMore', 'logsMoreBox');   // 查看最近日志 → 下载日志
const acctSync = document.getElementById('acctSync');
if (acctSync) acctSync.addEventListener('click', syncBackupAccount);
const acctQrCancel = document.getElementById('acctQrCancel');
if (acctQrCancel) acctQrCancel.addEventListener('click', stopBkpQr);

// ===== 文件管理（真实数据）=====
async function loadFileShare() {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const r = await api('/api/fileshare/info');
  const bc = r.broadcast || {};
  FS_CHIP_ON = !!r.available && (bc.ours !== undefined ? !!bc.ours : !!bc.running);
  renderChips();
  set('fsBroadcastState', bc.running ? '运行中' : '未运行');
  set('fsBroadcastName', bc.name || '—');
  set('fsSvcHint', bc.running ? 'SMB 广播中' : '未广播');
  // 设置页开关/名称回填
  const cb = document.getElementById('fsBroadcast');
  if (cb) {
    const on = (bc.ours !== undefined) ? !!bc.ours : !!bc.running;
    cb.checked = on;
    const lb = document.getElementById('fsBroadcastLabel');
    if (lb) lb.textContent = on ? '启用' : '停用';
  }
  // 文件共享不再有独立名称输入框：与妙播共用「设置」页的统一广播名（bc.name）

  const list = document.getElementById('fsDirList');
  if (!list) return;
  if (!r.available) {
    set('fsDirCount', '不可用');
    list.innerHTML = '<div class="empty">' + esc(r.reason || '读取软链接列表失败') + '</div>';
    return;
  }
  const rows = Array.isArray(r.rows) && r.rows.length
    ? r.rows
    : (r.folders || []).map((d) => ({ path: d, exists: true, readable: true, projection: '' }));
  // 互传保存目录常驻列表第一位：它是应用自己的接收目录，不能在这里取消授权
  const recv = String(r.receive_dir || '').trim();
  const others = rows.filter((x) => x.path !== recv);
  const total = (recv ? 1 : 0) + others.length;
  set('fsDirCount', total + ' 个软链接目录');
  if (!total) {
    list.innerHTML = emptyState({ icon: '▤', text: '还没有软链接目录', sub: '点上方「＋ 添加」选一个自己的文件夹（只授权给你自己），可加多个、互相独立。' });
    return;
  }
  let dirHtml = recv
    ? '<div class="dir-row"><span class="dir-path">▤ ' + esc(recv) +
      '<small class="dir-fixed">互传保存目录 · 不可取消，如需修改请到「设备互传 → 互传设置」调整</small></span></div>'
    : '';
  dirHtml += others.map((x) => {
    const state = x.exists === false ? '目录不存在' : (x.readable === false ? '应用读不进去' : '可读');
    const meta = x.projection ? (state + ' · 投影到 ' + x.projection) : state;
    return '<div class="dir-row"><span class="dir-path">▤ ' + esc(x.path) +
      '<small class="dir-fixed">' + esc(meta) + '</small></span>' +
      '<button class="ghost dir-del" data-path="' + esc(x.path) + '" style="padding:4px 10px;font-size:12px">删除</button></div>';
  }).join('');
  list.innerHTML = dirHtml;
  list.querySelectorAll('.dir-del').forEach((b) => b.addEventListener('click', async () => {
    if (!(await uiConfirm({ title: '不再共享此目录', body: '手机将无法再浏览这个目录，可再添加恢复：\n' + b.dataset.path, ok: '不再共享', danger: true }))) return;
    const rr = await api('/api/fileshare/revoke', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({path: b.dataset.path}),
    });
    toast(rr.ok ? '已从列表删除并取消授权' : ('取消失败：' + (rr.error || '未知')), !rr.ok);
    if (rr.ok) loadFileShare();
  }));
}

$('#fsAddDir') && $('#fsAddDir').addEventListener('click', async () => {
  try {
    const path = await pickAndAuthorizeSharedDir();
    if (!path) { toast('已取消或未选中目录'); return; }
    // 回填后端：把这次授权追加进该用户的文件管理列表（不再改写备份根）
    const r = await api('/api/fileshare/claim', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    if (!r || !r.ok) {
      const why = (r && r.error) || '未知原因';
      reportClientError('claim 被拒', why, 'path=' + path);
      toast('授权被拒绝：' + why, true); await loadFileShare(); return;
    }
    toast('已加入文件管理列表：' + path);
    await loadFileShare();
    await loadBackupInfo();
    loadMySmb().catch(() => {});
  } catch (e) {
    const msg = String((e && e.message) || e);
    reportClientError('授权目录', msg, 'admin=' + !!(me && me.admin) + ' uid=' + ((me && me.uid) || ''));
    toast('授权失败：' + msg, true);
  }
});
$('#fsRefreshDirs') && $('#fsRefreshDirs').addEventListener('click', () => loadFileShare());

// ===== 备份信息页（澎湃备份应用风格：容量卡 + 设备卡 + 居中抽屉）=====
let bkDevices = [];
let bkCurrent = '';

// 手机线框视觉：按设备名散列挑一个澎湃系配色，避免单调
function bkpPhoneHtml(name) {
  const palette = ['#5b8def', '#27ae60', '#e8724c', '#8e6fe8', '#2aa7a0'];
  let h = 0;
  const s = String(name || '?');
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  const initial = (s.split('--')[0].replace(/[^\w]/g, '')[0] || '?').toUpperCase();
  return '<div class="bkp-phone" style="--pc:' + palette[h % palette.length] + '"><span>' + esc(initial) + '</span></div>';
}

// 首页容量占比条（参考澎湃 backup-capacity：备份 / 其他文件 / 可用 三段）
function bkpPaintCapacity(r) {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const total = Number(r.disk_total) || 0;
  const free = Number(r.disk_free) || 0;
  const backup = Number(r.total_size) || 0;
  const used = Math.max(0, total - free);
  const other = Math.max(0, used - backup);
  const pct = (n) => (total > 0 ? (n / total) * 100 : 0);
  const segBackup = document.getElementById('bkpSegBackup');
  const segOther = document.getElementById('bkpSegOther');
  if (segBackup) segBackup.style.width = Math.min(100, pct(backup)).toFixed(2) + '%';
  if (segOther) segOther.style.width = Math.min(100, pct(other)).toFixed(2) + '%';
  set('bkpLegendBackup', bytesLabel(backup));
  set('bkpLegendOther', bytesLabel(other));
  set('bkpLegendFree', bytesLabel(free));
  set('bkpDiskFree', total > 0 ? '可用 ' + bytesLabel(free) : '可用 —');
  set('bkpDiskTotal', total > 0 ? '/ ' + bytesLabel(total) : '/ —');
  const bar = document.getElementById('bkpBar');
  if (bar) {
    bar.setAttribute('aria-label',
      '手机备份约 ' + bytesLabel(backup) + '，其他文件约 ' + bytesLabel(other) +
      '，可用约 ' + bytesLabel(free) + '，总量 ' + (total > 0 ? bytesLabel(total) : '未知'));
  }
}

// 定时维护的控件挂在「备份设置」里：开关自己生效（见上面的 change 监听），
// 这里只负责回填当前值 + 渲染下次/上次执行时间。
async function loadBackupSchedule() {
  const box = document.getElementById('bkpSchedEnabled');
  const time = document.getElementById('bkpSchedTime');
  const label = document.getElementById('bkpSchedLabel');
  const meta = document.getElementById('bkpMaintMeta');
  let r = null;
  try { r = await api('/api/backup/schedule'); } catch (e) { r = null; }
  if (box) box.checked = !!(r && r.enabled);
  if (time && r && r.time) time.value = r.time;
  if (label) label.textContent = (r && r.enabled) ? '已开启' : '已关闭';
  if (meta && r) {
    const row = (dt, dd) => '<div><dt>' + dt + '</dt><dd>' + dd + '</dd></div>';
    meta.innerHTML =
      row('下次执行', r.enabled ? esc(r.next_run || '—') : '<span class="muted">—（未开启）</span>') +
      row('上次执行', esc(r.last_run_human || '—')) +
      row('上次结果', esc(r.last_result || '—'));
  }
}

async function loadBackupInfo() {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const r = await api('/api/backup/info');
  bkDevices = r.devices || [];
  // 账号卡里要列「这个账号下的设备」，设备列表晚到时补渲染一次
  if (document.getElementById('bkpAccountSelect')) loadBkpAccountFilter();
  set('bkpRecvHint', r.receiver_enabled === null ? '接收服务状态未知'
    : (r.receiver_enabled ? (r.receiver_paused ? '接收服务已暂停' : '接收服务运行中') : '接收服务已停用'));
  set('bkpTotalSize', r.total_size_human || '0 B');
  set('bkpDevCount', ((r.devices || []).filter((d) => d.has_backup).length) + ' 台设备有备份');
  // 保留份数改成可编辑：用户正在输入时别被定时刷新覆盖
  const retIn = document.getElementById('bkpRetentionInput');
  if (retIn && document.activeElement !== retIn) retIn.value = (r.retention == null ? 0 : r.retention);
  set('bkpSchedule', r.schedule_enabled ? ('已开启' + (r.schedule_time ? ' · ' + r.schedule_time : '') + '（全局，按用户逐个）') : '未开启（全局）');
  bkpPaintCapacity(r);
  loadBackupSchedule().catch(() => {});

  const notice = document.getElementById('bkpNotice');
  const box = document.getElementById('bkpDeviceGrid');
  if (notice) {
    let text = '';
    // 路径已经设好、只是还没备份过（设备目录还没建）→ 不报错，交给下面的空态说明
    const noDataDir = !r.available;
    const hasPath = !!(r.path_configured || r.path_exists);
    if (noDataDir) text = hasPath ? '' : (r.reason || '读不到备份数据');
    else if (r.state_available === false) {
      text = '澎湃备份的状态文件读不到（应用可能已停用或退役），保留份数 / 接收状态 / 定时维护显示为未知，备份数据照常可看';
    }
    if (r.legacy && r.legacy.path) {
      const lg = '当前备份根还没有备份数据；旧备份在 ' + r.legacy.path +
        '（' + (r.legacy.size_human || '') + ' · ' + (r.legacy.files || 0) + ' 个文件）。' +
        '要看旧数据请在下方「备份根目录」把路径切回去。';
      text = text ? (text + '；' + lg) : lg;
    }
    notice.hidden = !text;
    if (text) notice.textContent = text;
  }
  // 旧备份路径检测：备份页打开时提示「需要迁移数据」，给迁移按钮；
  // 不属于当前绑定账号的数据不动，提示去建对应子账号后重新备份。
  const migBox = document.getElementById('bkpMigrateBanner');
  if (migBox) {
    const mv = (r && r.migration) || {};
    const items = Array.isArray(mv.items) ? mv.items : [];
    if (mv.needed && items.length) {
      const migratable = items.filter((x) => x.isCurrentAccount);
      const others = items.filter((x) => !x.isCurrentAccount);
      const line = (x) => ('<b>' + esc(x.name) + '</b>（' + (x.devices || 0) + ' 台设备 · ' +
        esc(x.sizeHuman || '') + '）');
      let html = '<b>检测到旧版备份路径，需要迁移数据</b><br>';
      if (migratable.length) {
        html += '当前账号的旧数据：' + migratable.map(line).join('、') +
          '，新版本里看不到。迁到新路径 ' + esc(mv.target || '') +
          '（旧位置 ' + esc(mv.root || '') + '）。';
        html += ' <button class="primary" id="bkpMigrateBtn" style="padding:4px 12px;font-size:12px">迁移数据</button>';
      }
      if (others.length) {
        html += (migratable.length ? '<br>' : '') +
          '另有 ' + others.length + ' 份旧数据不属于当前绑定的小米账号：' + others.map(line).join('、') +
          '。这些不会迁到当前账号——请为那个小米账号新建对应的 fnOS 子账号，绑定后重新备份。';
      }
      migBox.innerHTML = html;
      migBox.classList.remove('hidden');
    } else {
      migBox.innerHTML = '';
      migBox.classList.add('hidden');
    }
  }
  const root = document.getElementById('bkRootDir');
  if (root && r.path && !root.value) root.value = r.path;
  if (!box) return;
  if (!r.available) {
    if (!(r.path_configured || r.path_exists)) {
      box.innerHTML = emptyState({ icon: '⇩', text: '还没设定你的备份目录', sub: '在下方「备份设置」里填一个你自己的目录后点保存；手机备份会落到那里。', cta: '去设定', href: '#backup' });
    } else {
      // 路径设好了、只是还没备份过（设备目录还没建）：不能显示成「还没设定」
      box.innerHTML = emptyState({ icon: '⇩', text: '还没有设备备份过', sub: '备份目录已设定（' + (r.path || '') + '）；手机发起一次备份后，这里会列出设备与批次。' });
    }
    return;
  }
  bkpRenderGrid();
}

// 账号过滤：点上面的账号卡只筛下面的设备列表，不动备份根/存储配置。
let bkFilterAccount = "";
let bkFilterAccountKey = "";   // 云端注册按账号查，需要 accountKey
let bkAccountsCache = [];
let bkReception = [];
function bkpRenderGrid() {
  const box = document.getElementById('bkpDeviceGrid');
  if (!box) return;
  // 筛选完全交给上方的账号下拉框，这里不再需要「只看 xxx / 显示全部」的横幅
  const list = bkFilterAccount
    ? bkDevices.filter((d) => (d.account_folder || '') === bkFilterAccount)
    : bkDevices;
  if (!bkDevices.length) {
    box.innerHTML = emptyState({ icon: '⇩', text: '还没有设备备份过', sub: '手机发起一次备份后，这里会列出设备与批次。' });
    return;
  }
  if (!list.length) {
    box.innerHTML = emptyState({ icon: '⇩', text: '没有匹配的设备', sub: '筛选条件没有命中任何设备。' });
    return;
  }
  box.innerHTML = list.map((d) => {
    const parts = String(d.name).split('--');
    const model = parts[0] || d.name;
    const did = parts[1] || '';
    // 状态链：传输中 > 在线 > 离线；传输进度来自 /api/backup/reception
    const rec = bkReception.find((r) => r.device === d.name && r.phase === 'receiving'
      && (r.account || '') === (d.account_folder || ''));
    let status;
    if (rec) {
      const pct = rec.expected_bytes ? Math.min(100, Math.round((rec.bytes || 0) * 100 / rec.expected_bytes)) : null;
      status = '<span class="bkp-transfer">● 传输中' + (pct !== null ? ' ' + pct + '%' : '') + '</span>';
    } else if (d.online) {
      status = '<span class="bkp-online">● 已连接</span>';
    } else {
      status = '<span class="bkp-offline">● 未连接' + (d.last_seen_human ? ' · 最后在线 ' + esc(d.last_seen_human) : '') + '</span>';
    }
    const usage = d.has_backup
      ? ('已备份 ' + esc(d.size_human) + ' · ' + d.files + ' 个文件' + (d.last_backup_human ? ' · 最近 ' + esc(d.last_backup_human) : ''))
      : (d.online ? '已连接，还没有备份数据' : '未连接，还没有备份数据');
    return '<button type="button" class="bkp-dev" data-name="' + esc(d.name) +
      '" data-account="' + esc(d.account_folder || '') + '">' +
      bkpPhoneHtml(d.name) +
      '<span class="bkp-dev-meta"><h4>' + esc(model) + '</h4>' +
      '<p>' + usage + '</p>' +
      '<span class="bkp-dev-status">' + status +
      (did ? '<span class="bkp-tag">' + esc(did.slice(0, 10)) + '</span>' : '') +
      (d.account_folder ? '<span class="bkp-tag" title="' + esc(d.account_folder) + '">' + esc('尾号 ' + (d.account_folder.replace(/^小米账号-/, '').split('-')[0] || '----')) + '</span>' : '') + '</span>' +
      '</span><span class="bkp-dev-arrow">›</span></button>';
  }).join('');
  box.querySelectorAll('.bkp-dev').forEach((el) => el.addEventListener('click', async () => {
    // 切账号只是「看哪个账号的数据」，不动备份根/存储配置。
    bkpOpenDrawer(el.dataset.name, el.dataset.account || '');
  }));
}

let bkActiveFolder = "";
let bkCurrentAccount = "";
let bkpLastFocus = null;

function bkpCloseDrawer() {
  const backdrop = document.getElementById('bkpBackdrop');
  if (backdrop) backdrop.hidden = true;
  bkCurrent = '';
  bkCurrentAccount = '';
  const back = (bkpLastFocus && bkpLastFocus.isConnected) ? bkpLastFocus
    : document.querySelector('.bkp-dev');
  if (back && typeof back.focus === 'function') back.focus();
  bkpLastFocus = null;
}
function bkpOpenDrawer(name, account="") {
  // 打开任意一台设备都先清空选中批次，避免沿用上一台设备的批次去「移入回收站」
  bkpSel = { name: '', batch: '', account: '' };
  bkCurrent = name;
  bkCurrentAccount = account;
  const backdrop = document.getElementById('bkpBackdrop');
  const mount = document.getElementById('bkpPhoneMount');
  const meta = document.getElementById('bkpDrawerMeta');
  const batches = document.getElementById('bkpBatches');
  if (!backdrop || !mount || !meta || !batches) return;
  const model = String(name).split('--')[0] || name;
  document.getElementById('bkpDrawerTitle').textContent = model;
  mount.innerHTML = bkpPhoneHtml(name);
  meta.innerHTML = '';
  batches.innerHTML = '<div class="empty">读取中…</div>';
  const detail0 = document.getElementById('bkpBatchDetail');
  if (detail0) detail0.innerHTML = '<div class="empty">读取中…</div>';
  document.getElementById('bkpDetailHint').textContent = '';
  document.getElementById('bkpBatchHint').textContent = '';
  document.getElementById('bkpLinks').hidden = true;
  const cHead = document.getElementById('bkpCrossHead');
  if (cHead) cHead.hidden = true;
  const cList = document.getElementById('bkpCrossList');
  if (cList) cList.hidden = true;
  bkpLastFocus = document.activeElement;
  const foreign = !!(account && bkActiveFolder && account !== bkActiveFolder);
  const acctNotice = document.getElementById('bkpAcctNotice');
  if (acctNotice) {
    acctNotice.hidden = !foreign;
    acctNotice.textContent = foreign
      ? '这台设备属于另一个账号（' + '尾号 ' + (String(account).replace(/^小米账号-/, '').split('-')[0] || '----') +
        '）。这里的批次与回收站都按这个账号定位，与当前生效账号互不影响；跨账号复制会被拒绝。'
      : '';
  }
  backdrop.hidden = false;
  const bkpCloseBtn = document.getElementById('bkpDrawerClose');
  if (bkpCloseBtn) bkpCloseBtn.focus();
  loadBackupDevice(name, account);
}

async function loadBackupDevice(name, account="") {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const batches = document.getElementById('bkpBatches');
  const meta = document.getElementById('bkpDrawerMeta');
  if (!batches || !meta) return;
  const r = await api('/api/backup/device?name=' + encodeURIComponent(name) + (account ? '&account=' + encodeURIComponent(account) : ''));
  if (!r.ok) {
    batches.innerHTML = '<div class="empty">' + esc(r.error || '读取失败') + '</div>';
    return;
  }
  const rows = r.batches || [];
  const statusLabel = r.online ? '<span class="bkp-online">● 在线</span>'
    : '<span class="bkp-offline">● 离线' + (r.last_seen_human ? ' · ' + esc(r.last_seen_human) : '') + '</span>';
  const row = (dt, dd) => '<div><dt>' + dt + '</dt><dd>' + dd + '</dd></div>';
  meta.innerHTML =
    row('在线状态', statusLabel) +
    (account ? row('所属账号', '尾号 ' + esc(String(account).replace(/^小米账号-/, '').split('-')[0] || '----')) : '') +
    row('设备目录', esc(r.name)) +
    row('总占用', esc(r.size_human) + ' · ' + r.files + ' 个文件') +
    row('备份批次', rows.length + ' 份');
  set('bkpBatchHint', rows.length ? '共 ' + rows.length + ' 份，由新到旧' : '');
  if (!rows.length) {
    batches.innerHTML = '<div class="empty">该设备还没有备份批次</div>';
    const detail = document.getElementById('bkpBatchDetail');
    if (detail) detail.innerHTML = '<div class="empty">无备份详情</div>';
  } else {
    const recMap = await bkpLoadRecords();
    batches.innerHTML = rows.map((b) => {
      const rec = recMap[(account || '') + '|' + name + '|' + b.id];
      const badge = rec
        ? (rec.ok ? '<span class="bkp-vok" title="已校验 ' + esc(rec.verified_at_human || '') + '">✓ 已校验</span>'
                  : '<span class="bkp-vbad" title="' + esc((rec.issues || []).join('；')) + '">⚠ 校验异常</span>')
        : '';
      return '<button type="button" class="bkp-record" data-batch="' + esc(b.id) + '">' +
        '<span><span class="bkp-rec-id">' + esc(b.id) + '</span>' +
        '<time>' + esc(b.mtime_human || '') + '</time>' + badge + '</span>' +
        '<span class="bkp-rec-stat">' + esc(b.size_human) + ' · ' + b.files + ' 个文件</span></button>';
    }).join('');
    // 默认选中最新一份；点击其它版本切换详情
    const pick = (batchId) => {
      bkpSel = { name, batch: batchId, account: account || '' };
      const th = document.getElementById('bkpTrashHint');
      if (th) th.textContent = '';
      batches.querySelectorAll('.bkp-record').forEach((el) =>
        el.classList.toggle('selected', el.dataset.batch === batchId));
      bkpLoadBatchDetail(name, batchId, account);
    };
    batches.querySelectorAll('.bkp-record').forEach((el) =>
      el.addEventListener('click', () => pick(el.dataset.batch)));
    pick(rows[0].id);
  }
  bkpLoadCrossSources(name).catch(() => {});
  const links = document.getElementById('bkpLinks');
  if (links) {
    const l = r.linked_dirs || [];
    links.hidden = !l.length;
    if (l.length) links.textContent = '已投影的软链接：' + l.map((x) => x.name + ' → ' + x.target).join('、');
  }
}

let bkpSel = { name: '', batch: '', account: '' };

let bkpSettings = { crossDeviceRestore: false };

async function bkpLoadSettings() {
  try {
    bkpSettings = await api('/api/backup/settings');
  } catch (e) {
    bkpSettings = { crossDeviceRestore: false };
  }
  const cb = document.getElementById('bkpCrossToggle');
  if (cb) cb.checked = !!bkpSettings.crossDeviceRestore;
  const lb = document.getElementById('bkpCrossLabel');
  if (lb) lb.textContent = bkpSettings.crossDeviceRestore ? '已开启' : '已关闭';
  // 备份存放路径回显自己的那份；没设定过时提示去设定（空状态在设备网格里）
  const root = document.getElementById('bkRootDir');
  if (root && bkpSettings.path && document.activeElement !== root) root.value = bkpSettings.path;
  const hint = document.getElementById('bkRootHint');
  if (hint) {
    hint.hidden = !!bkpSettings.pathConfigured;
    const sug = bkpSettings.suggestedPath || bkpSettings.path || '';
    hint.textContent = bkpSettings.pathConfigured ? ''
      : ('还没设定你的备份目录。默认位置：' + (sug || '—') +
         (bkpSettings.pathExists ? '' : '（尚未创建）') +
         '；在上方填一个你自己的目录后点保存。');
  }
  return bkpSettings;
}

async function bkpLoadCrossSources(name) {
  const head = document.getElementById('bkpCrossHead');
  const box = document.getElementById('bkpCrossList');
  if (!head || !box) return;
  if (!bkpSettings.crossDeviceRestore) {
    head.hidden = true;
    box.hidden = true;
    return;
  }
  const r = await api('/api/backup/restore-sources?name=' + encodeURIComponent(name) + (bkCurrentAccount ? '&account=' + encodeURIComponent(bkCurrentAccount) : ''));
  const items = (r.items || []);
  head.hidden = false;
  box.hidden = false;
  document.getElementById('bkpCrossHint').textContent = items.length ? '共 ' + items.length + ' 份' : '';
  if (!items.length) {
    box.innerHTML = '<div class="empty">其它设备没有可恢复的批次</div>';
    return;
  }
  box.innerHTML = items.map((x) =>
    '<div class="bkp-trash-row">' +
    '<span class="bkp-trash-main"><b>' + esc(x.device) + '</b><time>' + esc(x.batch) + '</time></span>' +
    '<span class="bkp-rec-stat">' + esc(x.size_human) + ' · ' + x.files + ' 个文件</span>' +
    '<span class="actions" style="margin:0"><button class="ghost admin-only" type="button" data-cross="' + esc(x.batch) + '" data-src="' + esc(x.device) + '">恢复到本机</button></span>' +
    '</div>').join('');
  box.querySelectorAll('[data-cross]').forEach((el) => el.addEventListener('click', async () => {
    if (!(await uiConfirm({ title: '从其它设备恢复', body: '把 ' + el.dataset.src + ' 的批次 ' + el.dataset.cross + ' 复制到本设备（源数据保留）。', ok: '开始复制' }))) return;
    const res = await api('/api/backup/restore-cross', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target: name, source: el.dataset.src, batch: el.dataset.cross,
                             account: bkCurrentAccount || '' }),
    });
    if (!res.ok) toast(res.error || '恢复失败', true);
    else toast('已恢复到本机：' + (res.size_human || '') + ' / ' + res.files + ' 个文件');
    await Promise.all([loadBackupDevice(name, bkCurrentAccount), bkpLoadTrash(), bkpLoadMaint()]);
  }));
}

// 接收状态不再单独成块：只取数据，交给设备卡显示「传输中」
async function bkpLoadReception() {
  try {
    const r = await api('/api/backup/reception');
    bkReception = r.items || [];
  } catch (e) {
    bkReception = [];
  }
  bkpRenderGrid();
}

async function bkpLoadRecords() {
  const map = {};
  const r = await api('/api/backup/records');
  (r.items || []).forEach((x) => { map[(x.account || '') + '|' + x.device + '|' + x.batch] = x; });
  return map;
}

async function bkpLoadMaint() {
  const box = document.getElementById('bkpLog');
  if (!box) return;
  // 维护日志仅管理员可读：普通用户不发这个请求，免得 403 刷日志
  if (!isAdmin()) { box.innerHTML = '<div class="empty">维护日志仅管理员可查看</div>'; return; }
  const log = await api('/api/backup/log?limit=20');
  const items = log.items || [];
  document.getElementById('bkpLogHint').textContent = items.length ? '最近 ' + items.length + ' 条' : '';
  box.innerHTML = items.length ? items.map((x) =>
    '<div class="bkp-log-row"><time>' + esc(x.at_human) + '</time><b>' + esc(x.action) + '</b><span>' + esc(x.detail || '') + '</span></div>').join('')
    : '<div class="empty">暂无操作记录</div>';
}

async function bkpLoadTrash() {
  const box = document.getElementById('bkpTrashList');
  if (!box) return;
  // 回收站严格按账号过滤：抽屉打开时以抽屉账号为准（否则从「未筛选」状态
  // 打开非当前账号的设备、把批次移进回收站后，这里拉的是另一个账号 → 批次「不见了」），
  // 其次是备份页选中的账号，最后才是当前生效账号。
  const acct = bkCurrentAccount || bkFilterAccount || bkActiveFolder || '';
  const r = await api('/api/backup/trash' + (acct ? '?account=' + encodeURIComponent(acct) : ''));
  const scope = document.getElementById('bkpTrashScope');
  if (scope) scope.textContent = r.account
    ? ('尾号 ' + (String(r.account).replace(/^小米账号-/, '').split('-')[0] || '----'))
    : '';
  if (!r.available) {
    box.innerHTML = '<div class="empty">' + esc(r.reason || '备份目录不可读') + '</div>';
    return;
  }
  const items = r.items || [];
  if (!items.length) {
    box.innerHTML = emptyState({ icon: '♻', text: '回收站是空的', sub: '删除的批次会先放到这里，默认保留 7 天，过期自动清理。' });
    return;
  }
  box.innerHTML = items.map((x) =>
    '<div class="bkp-trash-row">' +
    '<span class="bkp-trash-main"><b>' + esc(x.device) + '</b>' +
    '<time>' + esc(x.batch_id) + ' · ' + esc(x.deleted_at_human) + '</time></span>' +
    '<span class="bkp-rec-stat">' + esc(x.size_human) + ' · ' + x.files + ' 个文件</span>' +
    '<span class="actions" style="margin:0">' +
    '<button class="ghost admin-only" type="button" data-restore="' + esc(x.trash_id) + '" data-dev="' + esc(x.device) +
    '" data-acct="' + esc(x.account_folder || acct) + '">恢复</button>' +
    '<button class="danger admin-only" type="button" data-purge="' + esc(x.trash_id) + '" data-dev="' + esc(x.device) +
    '" data-acct="' + esc(x.account_folder || acct) + '">彻底删除</button>' +
    '</span></div>').join('');
  box.querySelectorAll('[data-restore]').forEach((el) => el.addEventListener('click', async () => {
    const res = await api('/api/backup/restore', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: el.dataset.dev, trash_id: el.dataset.restore, account: el.dataset.acct || '' }),
    });
    if (!res.ok) toast(res.error || '恢复失败', true);
    else toast('已恢复到设备：' + el.dataset.dev);
    await bkpLoadTrash();
    if (bkpSel.name === el.dataset.dev) loadBackupDevice(bkpSel.name, el.dataset.acct || bkCurrentAccount).catch(() => {});
  }));
  box.querySelectorAll('[data-purge]').forEach((el) => el.addEventListener('click', async () => {
    if (!(await uiConfirm({ title: '彻底删除批次', body: '删除后不可恢复，回收站里也不会有。', ok: '彻底删除', danger: true }))) return;
    const res = await api('/api/backup/purge', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: el.dataset.dev, trash_id: el.dataset.purge, account: el.dataset.acct || '' }),
    });
    if (!res.ok) toast(res.error || '删除失败', true);
    else toast('已彻底删除');
    bkpLoadTrash();
  }));
}

// 内联 SVG：不依赖系统字体（headless / 精简字体环境下 emoji 会渲染成豆腐块）
const BKP_CAT_ICONS = {
  images: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5"/><path d="M1.5 10.5l3.5-3 3 2.5 2.5-2 4 3.5"/><circle cx="5.5" cy="5.5" r="1"/></svg>',
  communications: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="1.5" y="3.5" width="13" height="9" rx="1.5"/><path d="M1.5 4.5L8 9l6.5-4.5"/></svg>',
  files: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 1.5h6l3 3v10h-9z"/><path d="M9.5 1.5v3h3"/><path d="M5.5 8h5M5.5 10.5h5"/></svg>',
  system: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.5v1.8M8 12.7v1.8M1.5 8h1.8M12.7 8h1.8M3.4 3.4l1.3 1.3M11.3 11.3l1.3 1.3M12.6 3.4l-1.3 1.3M4.7 11.3l-1.3 1.3"/></svg>',
  chats: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M2 3.5h8.5v6H6L3.5 12v-2.5H2z"/><path d="M6.5 9.5h7v-5"/></svg>',
  apps: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/><rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/></svg>',
};

async function bkpLoadBatchDetail(name, batchId, account="") {
  const detail = document.getElementById('bkpBatchDetail');
  const hint = document.getElementById('bkpDetailHint');
  if (!detail) return;
  hint.textContent = batchId;
  detail.innerHTML = '<div class="empty">读取中…</div>';
  const r = await api('/api/backup/batch?name=' + encodeURIComponent(name) + '&id=' + encodeURIComponent(batchId) +
    (account ? '&account=' + encodeURIComponent(account) : ''));
  if (!r.ok) {
    detail.innerHTML = '<div class="empty">' + esc(r.error || '读取失败') + '</div>';
    return;
  }
  const approx = r.truncated ? '<p class="note">大目录扫描超时，带 ≈ 的数值为下限。</p>' : '';
  const verified = r.verified === true ? '<span class="bkp-badge-ok">校验通过</span>'
    : r.verified === false ? '<span class="bkp-badge-warn">未通过校验</span>' : '';
  const recheck = '<button type="button" class="ghost bkp-recheck" data-name="' + esc(name) +
    '" data-batch="' + esc(batchId) + '" data-acct="' + esc(account || '') + '">重新校验</button>';
  const cats = r.content_categories || [];
  const totalBytes = cats.reduce((n, c) => n + (c.bytes || 0), 0);
  let html = '<div class="bkp-detail-summary"><span>' + r.apps_count + ' 个应用 · ' +
    esc(r.apps_bytes_human) + '</span><span>' + (r.categories || []).length + ' 个数据目录 · ' +
    esc(r.data_bytes_human) + '</span><span>合计 ' + esc(bytesLabel(totalBytes)) + '</span>' + verified +
    recheck + '</div>' + approx;
  if (!cats.length) {
    detail.innerHTML = html + '<div class="empty">此批次没有扫到应用或数据目录</div>';
    return;
  }
  // 六分类方块（对齐澎湃 .miuy-category-grid：三列方格、图标 + 名称 + 统计）
  html += '<div class="bkp-cats">' + cats.map((c) => {
    const stat = c.count ? c.count + ' 项 · ' + c.bytes_human : '暂无统计';
    return '<div class="bkp-cat' + (c.count ? '' : ' empty') + '">' +
      '<span class="bkp-cat-icon">' + (BKP_CAT_ICONS[c.key] || '▢') + '</span>' +
      '<span class="bkp-cat-body"><strong>' + esc(c.label) + '</strong>' +
      '<small>' + esc(stat) + '</small></span></div>';
  }).join('') + '</div>';
  detail.innerHTML = html;
}

function bytesLabel(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = Number(n) || 0;
  for (let i = 0; i < units.length; i++) {
    if (v < 1024 || i === units.length - 1) {
      return (i === 0 ? Math.round(v) + ' B' : v.toFixed(1) + ' ' + units[i]);
    }
    v /= 1024;
  }
  return '0 B';
}

// 备份页交互：抽屉关闭（按钮/背景/Esc）、刷新按钮、页内 20s 轮询
$('#bkpDrawerClose') && $('#bkpDrawerClose').addEventListener('click', bkpCloseDrawer);
$('#bkpDeleteDevice') && $('#bkpDeleteDevice').addEventListener('click', async () => {
  if (!bkCurrent) return;
  const label = (document.getElementById('bkpDrawerTitle') || {}).textContent || bkCurrent;
  if (!(await uiConfirm({
    title: '删除设备',
    body: '将删除“' + label + '”的全部备份数据和回收站内容，不可恢复。' +
          '如果手机仍在线，删除后会重新出现在列表里，但备份数据为空。',
    ok: '删除设备', danger: true,
  }))) return;
  const btn = document.getElementById('bkpDeleteDevice');
  if (btn) btn.disabled = true;
  const r = await api('/api/backup/device/delete', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: bkCurrent, account: bkCurrentAccount || '', confirm: true }),
  });
  if (btn) btn.disabled = false;
  if (!r.ok) { toast(r.error || '删除设备失败', true); return; }
  toast('已删除设备：' + (r.freed_human || ''));
  bkpCloseDrawer();
  loadBackupInfo().catch(() => {});
  bkpLoadTrash();
});
$('#bkpBackdrop') && $('#bkpBackdrop').addEventListener('click', (e) => {
  if (e.target === e.currentTarget) bkpCloseDrawer();
});
document.addEventListener('keydown', (e) => {
  const bp = document.getElementById('bkpBackdrop');
  if (!bp || bp.hidden) return;
  if (e.key === 'Escape') { bkpCloseDrawer(); return; }
  if (e.key === 'Tab') {
    const f = bp.querySelectorAll('button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
});
$('#bkpRefresh') && $('#bkpRefresh').addEventListener('click', () => {
  loadBackupInfo().catch(() => {});
  bkpLoadTrash();
});
$('#bkpTrashRefresh') && $('#bkpTrashRefresh').addEventListener('click', () => bkpLoadTrash());
bkpLoadMaint();
bkpLoadSettings();
loadDeleteMode();
$('#fsSettingsSave') && $('#fsSettingsSave').addEventListener('click', saveFsSettings);
$('#mySmbCopy') && $('#mySmbCopy').addEventListener('click', copyMySmbPassword);
$('#mySmbRegen') && $('#mySmbRegen').addEventListener('click', regenerateMySmb);
$('#mySmbRootSave') && $('#mySmbRootSave').addEventListener('click', saveMySmbRoot);
bkpLoadReception();
$('#bkpCrossToggle') && $('#bkpCrossToggle').addEventListener('change', async (e) => {
  const next = !!e.target.checked;
  const r = await api('/api/backup/settings', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ crossDeviceRestore: next }),
  });
  if (!r.ok) { toast(r.error || '设置失败', true); e.target.checked = !next; return; }
  await bkpLoadSettings();
  bkpLoadMaint();
});
// 定时维护开关：点一下立即生效（跟跨设备恢复一样），不再等「保存」。
// 只提交 scheduleEnabled：时间仍是输入框里的值，要改时间走下面的「保存」。
const bkpSchedToggle = document.getElementById('bkpSchedEnabled');
if (bkpSchedToggle) bkpSchedToggle.addEventListener('change', async () => {
  const want = bkpSchedToggle.checked;
  const lb = document.getElementById('bkpSchedLabel');
  if (lb) lb.textContent = want ? '开启中…' : '关闭中…';
  bkpSchedToggle.disabled = true;
  const r = await api('/api/backup/settings', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ scheduleEnabled: want }),
  });
  bkpSchedToggle.disabled = false;
  if (!r.ok) {
    toast(r.error || '设置失败', true);
    bkpSchedToggle.checked = !want;
    if (lb) lb.textContent = !want ? '已开启' : '已关闭';
    return;
  }
  toast(want ? '定时维护已开启' : '定时维护已关闭');
  await Promise.all([loadBackupInfo().catch(() => {}), bkpLoadMaint()]);
});
$('#bkpMaintRefresh') && $('#bkpMaintRefresh').addEventListener('click', () => bkpLoadMaint());
$('#bkpCleanup') && $('#bkpCleanup').addEventListener('click', async () => {
  if (!(await uiConfirm({ title: '立即清理', body: '按「保留份数」把多出的批次移入回收站，可在回收站恢复。', ok: '立即清理' }))) return;
  const r = await api('/api/backup/cleanup', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  if (!r.ok) toast(r.error || '清理失败', true);
  else if (!r.removed) toast('没有需要清理的批次（当前保留 ' + (r.keep || 0) + ' 份）');
  else toast('已将 ' + r.removed + ' 个批次移入回收站');
  await Promise.all([bkpLoadMaint(), bkpLoadTrash()]);
  loadBackupInfo().catch(() => {});
});
// 备份设置只有一个保存按钮：保留份数 + 存放路径（跨设备恢复是开关，自己生效）
$('#saveBkpSettings') && $('#saveBkpSettings').addEventListener('click', async () => {
  const inp = document.getElementById('bkpRetentionInput');
  const root = document.getElementById('bkRootDir');
  const n = inp ? parseInt(inp.value, 10) : NaN;
  if (!Number.isFinite(n) || n < 0 || n > 99) {
    toast('保留份数需为 0–99 的整数（0 = 不自动清理）', true);
    return;
  }
  const path = root ? root.value.trim() : '';
  if (path && !path.startsWith('/')) { toast('备份存放路径必须是绝对路径', true); return; }
  // 保留份数 + 定时维护一次写完；存放路径走另一条接口（要授权 + 迁移）
  const schedOn = !!(document.getElementById('bkpSchedEnabled') || {}).checked;
  const schedAt = (document.getElementById('bkpSchedTime') || {}).value || '03:00';
  const payload = {retention: n};
  // 定时维护是全局设置：只有管理员能改；普通用户提交时不带这两个字段
  if (isAdmin()) { payload.scheduleEnabled = schedOn; payload.scheduleTime = schedAt; }
  if (path) payload.path = path;
  const r1 = await api('/api/backup/settings', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)});
  if (!r1.ok) { toast('设置保存失败：' + (r1.error || '未知错误'), true); return; }
  const keepText = n > 0 ? ('每台设备保留 ' + n + ' 份') : '不自动清理';
  const schedText = !isAdmin() ? ''
    : (schedOn ? (' · 每天 ' + schedAt + ' 定时维护（全局，按用户逐个）') : ' · 定时维护关闭');
  toast('已保存：' + keepText + schedText);
  loadBackupInfo().catch(() => {});
  bkpLoadMaint();
});

// 批次详情的「重新校验」：详情区会被多次重绘，所以用事件委托绑定
document.addEventListener('click', async (e) => {
  const btn = (e.target && e.target.closest) ? e.target.closest('.bkp-recheck') : null;
  if (!btn || btn.disabled) return;
  e.preventDefault();
  const nm = btn.dataset.name, bd = btn.dataset.batch, ac = btn.dataset.acct || '';
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = '校验中…';
  const r = await api('/api/backup/verify', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name: nm, batch: bd, account: ac})});
  btn.disabled = false;
  btn.textContent = label;
  if (!r.ok) { toast(r.error || '校验失败', true); return; }
  const rec = r.record || {};
  toast(rec.ok ? ('校验通过：' + (rec.files || 0) + ' 个文件 · ' + (rec.size_human || ''))
               : ('校验异常：' + (rec.bad || 0) + ' 个文件不可读'), !rec.ok);
  bkpLoadBatchDetail(nm, bd, ac).catch(() => {});
});

$('#bkpTrashBatch') && $('#bkpTrashBatch').addEventListener('click', async () => {
  const hint = document.getElementById('bkpTrashHint');
  if (!bkpSel.name || !bkpSel.batch) {
    toast('请先在设备列表打开一台设备并选中一个备份批次', true);
    return;
  }
  if (!(await uiConfirm({ title: '移入回收站', body: '批次 ' + bkpSel.batch + ' 会移到回收站，7 天内可恢复。', ok: '移入回收站' }))) return;
  const r = await api('/api/backup/trash', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: bkpSel.name, batch: bkpSel.batch, account: bkpSel.account || '' }),
  });
  if (!r.ok) {
    toast(r.error || '移入回收站失败', true);
    if (hint) hint.textContent = r.error || '移入回收站失败';
    return;
  }
  if (hint) hint.textContent = '';
  toast('已移入回收站：' + (r.size_human || ''));
  await bkpLoadTrash();
  loadBackupInfo().catch(() => {});
  loadBackupDevice(bkpSel.name, bkpSel.account || '').catch(() => {});
});
bkpLoadTrash();


/* ── 多用户：网关身份、权限显隐、用户映射 ─────────────────────────────
   身份只认网关注入的 X-Trim-* 头（后端 _gateway_user 负责解析），
   前端只按结果显隐；真正的拦截在后端，这里只是别让人点一圈才看到「仅管理员」。 */

// 只有管理员能用的操作按钮：直接隐藏
const ADMIN_HIDE = [
  // 小米账号登录/退出不在名单里：每个 fnOS 用户都能登录自己的账号（后端已放行）
  // 互传接收目录：2026-12-27 起按 fnOS 用户各存一份，普通用户也能改自己那份
  // 备份设置 / 删除方式 2026-12-26 起按 fnOS 用户单独存，普通用户可改自己那份
  'bkpCleanup',
  'saveDeviceName', 'resetDeviceName', 'saveLogging', 'dlLogs',
  'discoveryAdd', 'discoverySave', 'assistAdd',
  'saveMiplayOutputs', 'miplayAccountBox', 'miplayAccountSelect',
  'acctLogin', 'regPublish', 'regRetire',
  // 2026-12-26 补漏：设置类下拉、危险操作、日志入口都不该给普通用户
  'accountScope', 'regMore',
  'bkpAccountSelect', 'bkpTrashBatch', 'viewLogs', 'logsMore',
  'logLevel', 'logKeep',
];
// 开关类保留可见（要看得到当前状态），只禁操作
const ADMIN_DISABLE = ['transferEnabled', 'mixEnabled', 'fsBroadcast', 'remoteEnabled', 'cameraEnabled',
  'targetedDiscovery', 'assistBroadcast',
                       // 广播名是全局设置：普通用户只读（接收目录已改为按用户各一份）
                       'deviceName',
                       // 定时维护是全局设置：普通用户只读（执行时按用户逐个跑）
                       'bkpSchedEnabled', 'bkpSchedTime'];

/* ── 设备级 / 全局配置：只有本机所有者（uid 1000 的管理员）能改 ──────────
   全机只有一份配置（保留份数、定时维护、删除模式、广播名、日志、账号登录…），
   其他管理员只能管自己那份数据，所以这些入口对他们隐藏；
   开关类保留可见（要看得到当前状态），只禁操作。 */
const OWNER_HIDE = [
  'deviceName', 'resetDeviceName', 'saveDeviceName',           // 广播名称
  'logLevel', 'logKeep', 'saveLogging', 'viewLogs', 'logsMore', 'dlLogs',
  // 云端登记按钮不在这里：绑了自己小米账号的用户也能登记/注销自己那份（下面按 interconnect 控）
  'bkpCleanup',                                                // 立即清理
  'saveMiplayOutputs', 'refreshMiplayOutputs',   // 妙播输出设备（含「刷新设备」要写 HC）
  // 家庭下拉是「看哪个家庭的音箱」的筛选，不是写操作 → 所有人都能用（2026-12-27）
];
const OWNER_DISABLE = ['transferEnabled', 'mixEnabled', 'fsBroadcast',
                       'remoteEnabled', 'cameraEnabled'];

function isAdmin() {
  // fnOS 管理员（设备级功能与跨用户管理视图都归他，2026-12-27 起不再区分 uid 1000）
  return !!(me && me.admin);
}
function isOwner() { return isAdmin(); }   // 兼容旧调用

function applyPermissions() {
  const admin = !!me.admin;
  document.body.dataset.role = admin ? 'admin' : 'user';
  ADMIN_HIDE.forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    // 用 body[data-role] + .admin-only 兜底：后续渲染里 classList.toggle('hidden')
    // 会把 hidden 摘掉（例如扫码状态刷新），CSS 规则不受影响。
    el.classList.add('admin-only');
    el.classList.toggle('hidden', !admin);
  });
  ADMIN_DISABLE.forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.disabled = !admin;
    const line = el.closest ? el.closest('.switch-line') : null;
    if (line) line.classList.toggle('readonly', !admin);
  });
  // 2026-12-27 口径统一：设备级功能与跨用户管理视图都归 **fnOS 管理员**（不再区分 uid 1000）；
  // 普通用户只看得见自己那份数据。
  const owner = admin;
  // 用户管理页：小米账号绑定（已合并用户映射）只有管理员能看
  const accPanel = document.getElementById('accountsPanel');
  if (accPanel) accPanel.classList.toggle('hidden', !owner);
  document.body.dataset.owner = owner ? '1' : '0';
  OWNER_HIDE.forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('hidden', !owner);
  });
  const fixedNote = document.getElementById('recvDirFixedNote');
  if (fixedNote) fixedNote.classList.remove('hidden');   // 现在是「每人一份」的说明，给所有人看
  // 云端登记：绑了自己小米账号的人就能用（后端按账号隔离），没账号的隐藏
  ['regPublish', 'regMore', 'regRetire'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('hidden', !me.interconnect);   // 云端登记只跟小米账号有关
  });
  OWNER_DISABLE.forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.disabled = !owner;
    const line = el.closest ? el.closest('.switch-line') : null;
    if (line) line.classList.toggle('owner-only', !owner);
  });
  // 只读提示以前塞在 CSS 的 content 里，措辞过时又没法统一 → 改成脚本写，且只对只读行加
  document.querySelectorAll('.switch-line.readonly, .switch-line.owner-only').forEach((line) => {
    const tip = line.querySelector('.switch-tip');
    if (!tip || tip.querySelector('.ro-note')) return;
    const note = document.createElement('span');
    note.className = 'ro-note';
    note.textContent = '· 仅管理员可改';
    tip.appendChild(note);
  });
  // 页面整段显隐：规则与 navAllowed() 完全一致（入口 + 整页一起收，hash 也进不去）
  ['transfer', 'mixplay', 'remote', 'users'].forEach((pg) => {
    const sec = document.getElementById(pg);
    if (sec) sec.classList.toggle('hidden', !navAllowed(pg));
  });
  applyNavVisibility();          // 入口按同一套规则重算，顺手清掉遗留的 hidden 类
  // 当前停在一个已经没权限的页面上就挪走（普通用户落到文件管理）
  const cur = currentPage();
  if (cur && !navAllowed(cur)) showPage(firstAllowedPage());
}

async function loadWhoami() {
  const r = await api('/api/whoami');
  if (r && r.ok && r.user) {
    me = { uid: r.user.uid || '', name: r.user.name || '', admin: !!r.user.admin,
           viaGateway: !!r.user.viaGateway, smbReady: !!r.smbReady,
           interconnectReason: r.interconnectReason || '',
           // 多账号：绑了自己小米账号的普通用户也能用互传（只看自己账号的设备）
           interconnect: !!r.interconnect || !!r.user.admin,
           // 自己绑的那个小米账号尾号：设备列表空时用来解释「哪个账号还没上线」
           tail: String((r.mapped && r.mapped.xiaomi && r.mapped.xiaomi.tail) || ''), loaded: true };
  } else {
    me.loaded = true;   // 读不到就当普通用户，宁可少给权限
  }
  applyPermissions();
  if (me.interconnect) {
    loadDevices().catch(() => {}); loadReceived().catch(() => {}); pollTransfer();
  }
  const scopeUser = document.getElementById('settingsScopeUser');
  if (scopeUser) scopeUser.textContent = me.name || ('uid ' + (me.uid || '—'));
  try {
    const nav = document.querySelector('.nav[data-page="transfer"]');
    const act = document.querySelector('section.page.active');
    const side = document.getElementById('sideNav');
    const navText = side ? String(side.innerText || '').replace(/\s+/g, ' ').slice(0, 120) : '?';
    reportClientError('page-load', 'v=' + APP_VERSION,
      'admin=' + !!me.admin + ' uid=' + (me.uid || '') + ' ic=' + !!me.interconnect +
      ' navHidden=' + (nav ? !!nav.hidden : '?') + ' page=' + (act ? act.id : '?') +
      ' devs=' + devices.length + ' hash=' + (location.hash || '-') +
      ' nav=[' + navText + '] path=' + location.pathname);
  } catch (_) {}
  return me;
}

/* ── 我的 SMB 凭据（2026-12-30：密码由应用随机生成，界面不再填写）─────
   Samba 密码和 fnOS 登录密码是两套，应用自己生成并维护；
   用户只需要把这里显示的账号/密码照着输到手机端。 */
let mySmbCred = {user: '', password: ''};

async function loadMySmb() {
  const box = document.getElementById('mySmbStatus');
  const hint = document.getElementById('mySmbHint');
  if (!box) return;
  const r = await api('/api/my-smb?verify=1');   // 带 verify：真连一次 SMB，确认密码没失效
  const copyBtn = document.getElementById('mySmbCopy');
  const regenBtn = document.getElementById('mySmbRegen');
  if (!r.ok) {
    box.innerHTML = '<div><span>状态</span><b class="warn">' + esc(r.error || '读取失败') + '</b></div>';
    if (hint) hint.textContent = '—';
    const u0 = document.getElementById('mySmbUser');
    if (u0) u0.textContent = '—';
    if (copyBtn) copyBtn.disabled = true;
    if (regenBtn) regenBtn.disabled = true;
    return;
  }
  // 2026-12-27：只显示 SMB 账号（手机连本机用它），不再显示 fnOS 账号与共享名
  const smbUser = r.smbUser || '（未设置）';
  const userEl = document.getElementById('mySmbUser');
  if (userEl) userEl.textContent = smbUser;
  mySmbCred = {user: r.smbUser || '', password: r.smbPassword || ''};
  if (hint) hint.textContent = !r.smbReady ? '未配置' : (r.verified ? '已验证 · 可以连' : '连不上');
  const rows = [];
  if (r.smbReady) {
    rows.push('<div><span>账号</span><b>' + esc(r.smbUser) + '</b></div>');
    // 密码用等宽字体显示，方便逐字符核对（手机号抄到手机上时不容易看错）
    rows.push('<div><span>密码</span><b style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.06em">'
      + esc(r.smbPassword) + '</b></div>');
    if (r.smbRoot) rows.push('<div><span>共享根</span><b>' + esc(r.smbRoot) + '</b></div>');
  }
  if (r.reason) rows.push('<div><span>原因</span><b class="warn">' + esc(r.reason) + '</b></div>');
  box.innerHTML = rows.join('');
  if (copyBtn) copyBtn.disabled = !r.smbReady;
  if (regenBtn) regenBtn.disabled = !r.smbReady;
  const rootBtn = document.getElementById('mySmbRootSave');
  if (rootBtn) rootBtn.disabled = !r.smbReady;
  // 共享根输入框：显示当前生效值；用户可改成自己的实际路径
  const rootInput = document.getElementById('mySmbRoot');
  if (rootInput && r.smbReady) rootInput.value = r.smbRoot || '';
}

async function saveMySmbRoot() {
  const inp = document.getElementById('mySmbRoot');
  if (!inp) return;
  const root = inp.value.trim();
  if (root && !root.startsWith('/')) { toast('共享根必须是绝对路径', true); return; }
  const r = await api('/api/my-smb', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({root})});
  if (r && r.ok) {
    toast('共享根已保存' + (r.warning ? '（' + r.warning + '）' : ''));
  } else {
    toast('保存失败：' + ((r && r.error) || '未知错误'), true);
  }
  await loadMySmb();
}

async function regenerateMySmb() {
  if (!confirm('重新生成密码？\n\n手机端要立刻用新密码重连，正在用的设备会断开。')) return;
  const r = await api('/api/my-smb', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({regenerate: true})});
  if (r && r.ok) {
    toast(r.verified ? '新密码已生成并验证通过' : '新密码已生成（验证：' + (r.reason || '未通过') + '）', !r.verified);
  } else {
    toast('生成失败：' + ((r && r.error) || '未知错误'), true);
  }
  await loadMySmb();
}

async function copyMySmbPassword() {
  if (!mySmbCred.password) { toast('还没有密码', true); return; }
  try {
    await navigator.clipboard.writeText(mySmbCred.password);
    toast('密码已复制');
  } catch (e) {
    // 剪贴板 API 在非安全上下文（http）下可能不可用，退回到选中文本
    toast('复制失败，请手动选中密码', true);
  }
}

/* ── 用户映射（管理员）────────────────────────────────────────── */
let umEditing = '';
let umAppUser = '';
let umRows = [];

/* ── 小米账号绑定（管理员）──────────────────────────────────────
   数据来自 backup-accounts.json（扫过码的账号）+ 映射表里的绑定关系。
   绑到哪个 fnOS 用户，决定它的备份数据落在哪个用户目录（SMB 的 path 用 %Y 按 uid 分）。
   解绑只解除关系、不删数据，所以必须先让管理员确认数据已妥善处理。 */
function accBindConfirmText(name) {
  return '⚠ 解绑「' + name + '」会做三件事\n\n'
    + '1. 退出该小米账号在本机的登录状态（互传/妙播/云端登记都会跟着失效）；\n'
    + '2. 注销本机在这个小米账号云端的登记（手机文件管理器里不再列出本机）；\n'
    + '3. 解除它和飞牛账号的绑定，之后可以由用户重新扫码绑给任意飞牛账号。\n\n'
    + '备份数据不会随解绑删除，仍留在原飞牛用户的目录里。\n\n'
    + '确定要解绑吗？';
}

async function loadAccountsBind() {
  if (!isOwner()) return;          // 跨用户管理视图只给管理员
  const box = document.getElementById('accountsList');
  if (!box) return;
  const r = await api('/api/accounts-bind');
  if (!r || !r.ok) {
    box.innerHTML = '<div class="empty">' + esc((r && r.error) || '读取失败') + '</div>';
    return;
  }
  const users = r.users || [];
  const unbound = r.unbound || [];
  umRows = users;
  const rows = users.map((u) => {
    const who = '<b>' + esc(u.username || ('uid ' + u.uid)) + '</b>'
      + '<small class="dir-fixed">uid ' + esc(u.uid) + '</small>';
    const bind = u.bound
      ? ('小米账号尾号 ' + esc(u.tail || '?')
         + (u.boundAt ? ' · 绑定于 ' + esc(u.boundAt) : '')
         + (u.isCurrent ? ' · 当前登录' : ''))
      : '<b class="warn">未绑定小米账号</b>';
    const ops = u.bound
      ? '<button class="ghost acc-unbind" data-key="' + esc(u.accountKey) + '"'
        + ' data-name="' + esc(u.username || u.uid) + '"'
        + ' style="padding:4px 10px;font-size:12px">解绑</button>'
      : '<span class="dir-fixed">由用户自己扫码绑定</span>';
    return '<div class="dir-row"><span class="dir-path">▤ ' + who
      + '<small class="dir-fixed">' + bind + '</small></span>'
      + '<span class="actions" style="margin:0">' + ops + '</span></div>';
  }).join('')
    + unbound.map((a) => '<div class="dir-row"><span class="dir-path">◎ <b>小米账号尾号 '
      + esc(a.tail) + '</b><small class="dir-fixed">未绑定任何飞牛账号'
      + (a.isCurrent ? ' · 当前登录' : '') + (a.count ? ' · 备份 ' + esc(a.count) + ' 份' : '')
      + '</small></span><span class="actions" style="margin:0"></span></div>').join('');
  box.innerHTML = rows || '<div class="empty">还没有飞牛用户。</div>';

  box.querySelectorAll('.acc-unbind').forEach((b) => {
    b.addEventListener('click', async () => {
      if (!(await uiConfirm({ title: '解绑小米账号', body: accBindConfirmText(b.dataset.name || '该账号'), ok: '确定解绑', danger: true }))) return;
      b.disabled = true;
      const r2 = await api('/api/accounts-bind', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ accountKey: b.dataset.key, unbind: true, confirm: true }),
      });
      b.disabled = false;
      if (!r2 || !r2.ok) { toast((r2 && r2.error) || '解绑失败', true); return; }
      toast(r2.warning ? ('已解绑（' + r2.warning + '）') : (r2.note || '已解绑'), !!r2.warning);
      await loadAccountsBind();
      loadAccount().catch(() => {});
      loadStatus().catch(() => {});
    });
  });
}

// 2026-12-27：用户映射已并入「小米账号绑定」一张表，保留旧名字做别名
async function loadUsersMap() { return loadAccountsBind(); }

/* 给管理员的系统指令：应用不写 Samba 配置，只把要执行的命令拼出来让他复制。
   这样 run-as 保持 package，上架资格不受影响。

   2026-12-26 精简：去掉了 `smbpasswd -a <user>`。fnOS 建用户时已经在 tdbsam 里
   建好 Samba 账号（pdbedit -L 能看到），密码由用户自己在「我的 SMB 密码」里填，
   不需要管理员设。这段的唯一作用就是往 <uid>.share.conf 里补 [XiaomiStorage]。 */
function umSnippet(u) {
  const user = u.username || ('uid' + u.uid);
  const path = u.dataRoot || '';
  if (!path) return '# 先在上面的「数据根目录」里填好并保存，再来生成指令';
  const force = umAppUser || 'mike-hyper';
  return [
    '# 为 ' + user + '（uid ' + u.uid + '）配置澎湃互联共享',
    '# ⚠ 手工段会被 share_service 重建抹掉（实测 1→0），正解是在 fnOS 共享设置里开。',
    '# 否则同名 section 会冲突（samba 取第一个）。',
    "sudo tee -a /etc/samba/users/" + u.uid + ".share.conf >/dev/null <<'EOF'",
    '',
    '[XiaomiStorage]',
    '\tpath = ' + path,
    '\tbrowseable = yes',
    '\tavailable = yes',
    '\twriteable = yes',
    '\thide special files = yes',
    '\thide unreadable = yes',
    '\toplocks = yes',
    '\tvalid users = ' + user,
    '\tforce user = ' + force,
    '\tcreate mask = 0660',
    '\tdirectory mask = 0770',
    '\tvfs objects = full_audit trim recycle',
    '\trecycle:repository = .recycle/%U',
    '\trecycle:keeptree = yes',
    '\trecycle:versions = yes',
    '\trecycle:touch = no',
    '\trecycle:maxsize = 0',
    '\trecycle:exclude = *.tmp,*.temp',
    '\tveto files = /.pengpai-backup-managed/.guicang-managed/.guicang-restore/.guicang-trash/.recycle/',
    'EOF',
    '',
    '# 密码不在这里设：fnOS 建用户时已经在 tdbsam 里建好了 Samba 账号，',
    '# 由用户自己在「我的 SMB 密码」里填（和登录密码可以不同）。',
    '# 这段必须手工跑：实测系统 share-management 不会为应用数据目录自动生成',
    '# <uid>.share.conf（share.db 是空的），所以没有别的自动途径。',
    '# 好消息：追加的段不会被系统冲掉（实测 mtime/md5 均不变）。',
    '',
    '# 让 smbd 立刻重读配置，不用重启服务',
    'sudo smbcontrol smbd reload-config',
    '',
    '# 验证：应能列出 XiaomiStorage',
    'smbclient -L 127.0.0.1 -U ' + user,
  ].join('\n');
}

/* 2026-12-26 停用：共享配置全部交给系统（fnOS 共享文件夹 → share-management 写
   <uid>.share.conf），界面不再生成系统指令。下面两个函数保留，方便需要时回滚。 */
function showUsersMapSnippet(u) {
  const box = document.getElementById('umSnippet');
  const pre = document.getElementById('umSnippetText');
  if (!box || !pre) return;
  pre.textContent = umSnippet(u);
  box.classList.remove('hidden');
  box.scrollIntoView({ block: 'nearest' });
}

document.getElementById('umSnippetClose') && document.getElementById('umSnippetClose').addEventListener('click', () => {
  const box = document.getElementById('umSnippet');
  if (box) box.classList.add('hidden');
});
document.getElementById('umSnippetCopy') && document.getElementById('umSnippetCopy').addEventListener('click', async () => {
  const pre = document.getElementById('umSnippetText');
  if (!pre) return;
  const text = pre.textContent || '';
  try {
    await navigator.clipboard.writeText(text);
    toast('指令已复制，粘到 NAS 终端执行');
  } catch (_) {
    // 剪贴板被拒（非 HTTPS / 权限不足）时退回选中文本
    const r = document.createRange();
    r.selectNodeContents(pre);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(r);
    toast('已选中文本，按 Ctrl+C 复制');
  }
});

function editUsersMap(u) {
  umEditing = u.uid;
  const box = document.getElementById('usersMapEdit');
  if (!box) return;
  document.getElementById('umUserTitle').textContent = (u.username || u.uid) + '（uid ' + u.uid + '）';
  document.getElementById('umRoot').value = u.dataRoot || '';
  // 2026-12-26 停用：SMB 凭据不再由管理员填（手机端凭据由服务端自动下发）。
  document.getElementById('umMigrate').checked = false;
  document.getElementById('umMigrateLabel').textContent = '不迁移';
  const ub = document.getElementById('umUnbind');
  if (ub) ub.classList.toggle('hidden', !u.bound);   // 没绑定就没什么可解
  box.classList.remove('hidden');
  box.scrollIntoView({ block: 'nearest' });
}

function closeUsersMapEdit() {
  umEditing = '';
  const box = document.getElementById('usersMapEdit');
  if (box) box.classList.add('hidden');
}

document.getElementById('umMigrate') && document.getElementById('umMigrate').addEventListener('change', (e) => {
  document.getElementById('umMigrateLabel').textContent = e.target.checked ? '迁移' : '不迁移';
});
document.getElementById('umCancel') && document.getElementById('umCancel').addEventListener('click', closeUsersMapEdit);
document.getElementById('umUnbind') && document.getElementById('umUnbind').addEventListener('click', async () => {
  if (!umEditing) return;
  if (!(await uiConfirm({ title: '解绑小米账号', body: '解绑后该用户下次登录可以绑另一个小米账号。\n已备份的数据不受影响。', ok: '解绑', danger: true }))) return;
  const r = await api('/api/users-map', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ uid: umEditing, unbind: true }),
  });
  toast(r.ok ? '已解绑，该用户下次登录会重新绑定' : (r.error || '解绑失败'), !r.ok);
  if (r.ok) { closeUsersMapEdit(); await loadUsersMap(); }
});
document.getElementById('umSave') && document.getElementById('umSave').addEventListener('click', async () => {
  if (!umEditing) return;
  const body = {
    uid: umEditing,
    dataRoot: document.getElementById('umRoot').value.trim(),
    migrate: document.getElementById('umMigrate').checked,
  };
  // 2026-12-26 停用：不再提交 smbUser/smbPassword（应用沿用已有凭据）
  const r = await api('/api/users-map', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!r.ok) { toast(r.error || '保存失败', true); return; }
  toast(r.migrated ? ('已保存，' + r.migrated) : '已保存');
  if (r.warning) toast('存储配置未跟上：' + r.warning, true);
  closeUsersMapEdit();
  await loadUsersMap();
  loadFileShare().catch(() => {});
});

document.addEventListener('click', async (e) => {
  const btn = (e.target && e.target.closest) ? e.target.closest('#bkpMigrateBtn') : null;
  if (!btn || btn.disabled) return;
  e.preventDefault();
  if (!(await uiConfirm({ title: '迁移旧备份数据',
    body: '把旧路径里的备份数据挪到新路径（同一磁盘内移动，不复制、不删除内容）。迁移后新版本就能看到这些备份。',
    ok: '开始迁移' }))) return;
  btn.disabled = true;
  const r = await api('/api/backup/migrate', { method: 'POST' });
  if (!r || !r.ok) { toast((r && r.error) || '迁移失败', true); btn.disabled = false; return; }
  const moved = (r.moved || []).length;
  toast(moved ? ('已迁移 ' + moved + ' 台设备的数据') : (r.note || '没有需要迁移的数据'));
  await loadBackupInfo();
});

/* 原「开始使用」引导卡（登录账号 / 授权目录 / 手机连上本机 三步）已按用户要求移除：
   能装 NAS 的人不需要上手步骤。要恢复：把 index.html 的 onboardPanel 块、
   loadOnboard() 与这段末尾的定时调用一起加回来即可（历史版本见 git）。 */

/* ── 自动刷新：不设「刷新」按钮，前端自己转起来 ──────────────────────
   1 秒一跳，每个任务各有自己的间隔；只在「当前页 + 页面可见 + 焦点不在
   输入控件上」时才拉，避免打断正在填表或扫码确认的人。
   失败一律静默（下一跳会再试），不弹 toast 轰炸。 */
const AUTO_REFRESH = [
  { every: 3000,  ic: true, fn: () => pollTransfer() },             // 互传收发进度
  { every: 5000,  fn: () => loadStatus() },                        // 顶部状态胶囊
  // 互传相关：绑了自己小米账号的用户也要轮询（只看得到自己账号的设备）
  { every: 5000,  pages: ['transfer'],  ic: true, fn: () => loadDevices() },
  { every: 5000,  pages: ['transfer'],  ic: true, fn: () => loadReceived() },
  { every: 10000, pages: ['fileshare'], fn: () => loadFileShare() },
  { every: 10000, pages: ['backup'],    fn: () => loadBackupInfo() },
  { every: 10000, pages: ['settings'],  fn: () => loadAccount() },
  { every: 20000, pages: ['users'],     fn: () => { loadMySmb(); if (isOwner()) loadUsersMap(); } },
];
const AUTO_NEXT = AUTO_REFRESH.map(() => 0);

function currentPage() {
  const s = document.querySelector('section.page.active');
  return s ? s.id : '';
}
function focusBusy(page) {
  // 有确认弹窗开着就别刷，不然用户刚点开的面板会被重绘掉
  if (document.querySelector('.confirm-backdrop')) return true;
  const sec = document.getElementById(page);
  const ae = document.activeElement;
  if (!sec || !ae || !sec.contains(ae)) return false;
  return /^(INPUT|SELECT|TEXTAREA)$/.test(ae.tagName) || ae.isContentEditable === true;
}
function autoRefreshTick() {
  if (document.hidden) return;
  const page = currentPage();
  const now = Date.now();
  AUTO_REFRESH.forEach((task, i) => {
    if (task.pages && task.pages.indexOf(page) < 0) return;
    if (task.adminOnly && me.loaded && !me.admin) return;   // 妙播/控制等仅管理员
    if (task.ic && me.loaded && !me.interconnect) return;    // 互传：要绑了自己的小米账号
    if (now - AUTO_NEXT[i] < task.every) return;
    if (focusBusy(page)) return;
    AUTO_NEXT[i] = now;
    try {
      const r = task.fn();
      if (r && r.catch) r.catch(() => {});
    } catch (e) { /* 单次失败不影响下一跳 */ }
  });
}
setInterval(autoRefreshTick, 1000);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  AUTO_NEXT.forEach((_, i) => { AUTO_NEXT[i] = 0; });   // 回到前台立刻补一轮
  autoRefreshTick();
});

// 排障钩子：模块作用域的 me / applyPermissions / umSnippet 在控制台里直接取不到
// simulate：排障用，假装自己是某个身份看界面（改的只是内存里的 me，不发请求）。
// dumpNav：把侧边栏每一项的「隐藏标记 / 计算样式 / 实际是否渲染」都列出来——
// 只看 innerText 分不清「元素不在 DOM」「hidden」「CSS display:none」这三种情况。
function dumpNav() {
  const out = [];
  document.querySelectorAll('#sideNav .nav').forEach((a) => {
    const cs = getComputedStyle(a);
    out.push({ page: a.dataset.page, text: (a.innerText || '').replace(/\s+/g, ' ').trim(),
               cls: a.className, hiddenAttr: !!a.hidden, display: cs.display,
               visibility: cs.visibility, rendered: a.getClientRects().length > 0 });
  });
  return { role: document.body.dataset.role, count: out.length, items: out,
           collapsed: document.querySelector('.app').classList.contains('sidebar-collapsed'),
           mobile: isMobile(), navState: JSON.parse(JSON.stringify(navState)) };
}
window.__mh = { get me() { return me; }, applyPermissions, umSnippet, loadUsersMap,
                 loadAccountsBind, accBindConfirmText, isOwner, uiConfirm, emptyState,
                 dumpNav, pickDir: pickAndAuthorizeSharedDir,
                 simulate(o) { me = Object.assign({}, me, o || {}, { loaded: true });
                                applyPermissions(); applyNavVisibility(); return dumpNav(); } };

(async function init() {
  applySidebarState();
  showPage((location.hash || '#transfer').slice(1));
  await handleAuthCallback();
  await loadWhoami();          // 先认人，再决定哪些按钮出现
  await loadStatus();
  await Promise.all([loadDevices(), loadAudio(), loadReceived(), loadConfig(), pollTransfer(), loadAccount(), loadMiplayOutputs(), loadMiplayAccounts(), loadFileShare(), loadUsersMap(), loadAccountsBind(), loadMySmb(), loadDiscoveryTargets(), loadProxySettings()]);
  applyPermissions();   // 上面几个 load 会重设按钮的 class，这里再压一次
  loadMcp();            // 认完人再拉 AI 接口状态（面板 admin-only）
  // 页面在后台时不轮询，回到前台立刻补一次（省电、省日志）

})();
