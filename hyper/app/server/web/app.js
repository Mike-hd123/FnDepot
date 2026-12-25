'use strict';
import { TrimApp } from './trim-sdk.js';

const $ = (s) => document.querySelector(s);
const API_BASE = location.pathname.startsWith('/app/mike-hyper') ? '/app/mike-hyper' : '';
const api = async (p, opt) => {
  try { const r = await fetch(API_BASE + p, opt); return await r.json(); }
  catch (e) { return {ok: false, error: String(e)}; }
};
let devices = [];
let audioDevices = [];
let audioSelected = [];
let trimApp = null;
let trimAppPromise = null;
let qrTimer = null;
let authAppliedPath = '';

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
function showPage(name) {
  if (!document.getElementById(name)) name = 'transfer';
  document.querySelectorAll('.nav').forEach((x) => x.classList.toggle('active', x.dataset.page === name));
  document.querySelectorAll('.nav').forEach((x) => x.setAttribute('aria-current', x.dataset.page === name ? 'page' : 'false'));
  document.querySelectorAll('.page').forEach((x) => x.classList.toggle('active', x.id === name));
  if (name !== 'settings') stopQr();
  if (name !== 'backup') stopBkpQr();
  if (name === 'remote') ensureRemote();
  if (name === 'fileshare') { loadFileShare(); loadCloudReg(); }
  if (name === 'settings') { loadLogging(); loadAccount(); }
  if (name === 'backup') { loadBackupInfo().catch(() => {}); }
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
  const triggers = ['aboutBtn', 'aboutBtnSettings'].map((id) => document.getElementById(id)).filter(Boolean);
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

function renderChips() {
  const s = LAST_STATUS; if (!s) return;
  const chip = (label, on) => `<span class="chip"><span class="dot ${on?'on':''}"></span>${label} ${on?'运行中':'未运行'}</span>`;
  // 互传开关关掉时 HC 进程仍在跑（只是拒绝连接），状态要按 scope 显示，
  // 否则用户点了开关看不到任何变化。
  const hc = s.hyperconnect || {};
  const hcOn = !!hc.running && hc.scope !== 'off';
  $('#serviceChips').innerHTML = chip('互传', hcOn) +
    chip('妙播', s.mixplay && s.mixplay.running) +
    chip('文件共享', FS_CHIP_ON) +
    chip('设备控制', s.remote && s.remote.running);
}

async function loadStatus() {
  const s = await api('/api/status');
  LAST_STATUS = s;
  renderChips();
  $('#footVersion').textContent = 'v' + (s.version || '-');
  const aboutVer = document.getElementById('aboutVersion');
  if (aboutVer) aboutVer.textContent = 'v' + (s.version || '-');
  const m = s.mixplay || {};
  const a = s.audio || {};
  $('#mixEnabled').checked = !!m.running;
  $('#mixEnabledLabel').textContent = m.running ? '启用' : '停用';
  $('#mixStatus').innerHTML =
    `<div><span>接收服务</span><b>${m.running ? '运行中' : '未运行'}</b></div>` +
    `<div><span>当前接收状态</span><b>${esc(m.receive_status || '未知')}</b></div>` +
    `<div><span>当前声卡</span><b>${esc(m.device || 'default')}</b></div>` +
    `<div><span>内部 Web</span><b>127.0.0.1:${esc(m.port || 18820)}（不对外）</b></div>` +
    `<div><span>audio 组</span><b class="${a.group_ready ? 'ok' : 'warn'}">${a.group_ready ? '已加入' : '未加入（无法出声）'}</b></div>`;
  if (s.hyperconnect) $('#recvPathLabel').textContent = '接收目录：' + (s.hyperconnect.receive_dir || '-');
}

function renderDevices() {
  const box = $('#deviceCards');
  if (!devices.length) {
    box.innerHTML = '<div class="empty">未发现设备。请确认手机/电脑与 NAS 在同一局域网、同一小米账号，并已开启互联服务；可点「重新发现」。</div>';
    return;
  }
  box.innerHTML = devices.map((d, i) => {
    const name = d.name || d.marketName || d.modelName || ('设备 ' + i);
    const cap = d.capabilities || {};
    return `<div class="dev" data-i="${i}"><div class="ico">▣</div><h4>${esc(name)}</h4>
      <p>${esc(d.connectionState || '在线')} · ${esc(d.type || 'device')}</p>
      <p class="tag">${cap.fileTransfer ? '可传文件' : '互联'}</p></div>`;
  }).join('');
  box.querySelectorAll('.dev').forEach((el) => el.addEventListener('click', () => {
    const d = devices[+el.dataset.i] || {};
    $('#sendDevice').value = d.id || '';
    toast('已选择：' + (d.name || d.marketName || '设备'));
  }));
}
async function loadDevices() {
  const r = await api('/api/devices');
  devices = r.devices || [];
  renderDevices();
  const sel = $('#sendDevice');
  const cur = sel.value;
  sel.innerHTML = devices.length
    ? devices.map((d) => `<option value="${esc(d.id||'')}">${esc(d.name||d.marketName||d.id||'设备')}</option>`).join('')
    : '<option value="">（暂无设备，请先发现）</option>';
  if (cur && devices.some((d) => d.id === cur)) sel.value = cur;
}

async function sendCurrent() {
  const deviceId = $('#sendDevice').value;
  const filePaths = $('#sendPaths').value.split('\n').map((x) => x.trim()).filter(Boolean);
  if (!deviceId || !filePaths.length) { toast('请选择设备并填写至少一个文件路径', true); return false; }
  const r = await api('/api/send', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({deviceId, filePaths})});
  toast(r.ok ? '发送任务已提交' : ('发送失败：' + (r.error || JSON.stringify(r.result || ''))), !r.ok);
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
    if ($('#sendDevice').value) await sendCurrent();
    else toast('已选择文件，请先选择目标设备再发送');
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
    : '<div class="empty">接收目录暂无文件</div>';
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
    ah.textContent = w
      ? '枚举提示：' + w + '。若列表里没有声卡，请确认应用用户已加入 audio 组。'
      : '只列系统默认声卡和每张物理卡的推荐 plughw 设备；勾选本机后可多选声卡。';
  }
}

function renderLocalAudio() {
  const box = $('#localAudioList');
  if (!box) return;
  box.innerHTML = audioDevices.length
    ? audioDevices.map((d) => `<label class="audio-row"><input type="checkbox" class="audio-cb" value="${esc(d.value)}" ${audioSelected.includes(String(d.value)) ? 'checked' : ''}><span>${esc(d.label)}</span></label>`).join('')
    : '<div class="empty">没有可用声卡</div>';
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
  if (sel) sel.value = scope;
});

// ---- 妙播多输出设备 ----
let miplayOutputsData = null;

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
  const familySel = $('#familySelect');
  if (familySel) {
    const names = Array.from(groups.keys());
    familySel.innerHTML = names.length
      ? names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join('')
      : '<option value="">无家庭</option>';
    const selectedHome = speakers.find((s) => isSel(s.id != null ? s.id : s.did, s.selected))?.home_name || '';
    familySel.value = names.includes(selectedHome) ? selectedHome : (names[0] || '');
    familySel.disabled = !names.length;
    applyFamilyFilter();
  }
  syncLocalAudioVisibility();

  const loginText = $('#miplayLoginText');
  if (loginText) {
    loginText.textContent = d.loggedIn !== false ? '' :
      (d.appLoggedIn ? '澎湃互联已登录，但妙播播放引擎还未同步；请重新扫码一次' : '请先到「设置」页的小米账号里扫码登录');
  }
  $('#miplayLoginHint').classList.toggle('hidden', d.loggedIn !== false);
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
  const want = $('#familySelect').value;
  document.querySelectorAll('#miplayOutputs .out-home').forEach((group) => {
    if (group.dataset.homeName !== want) {
      group.querySelectorAll('.out-cb').forEach((el) => { el.checked = false; });
    }
  });
  applyFamilyFilter();
  syncLocalAudioVisibility();
  updateMultiHint(!!(miplayOutputsData && miplayOutputsData.multiOutputSupported));
});

function syncTransferSwitch(on) {
  const el = $('#transferEnabled');
  if (!el) return;
  el.checked = !!on;
  const lb = $('#transferEnabledLabel');
  if (lb) lb.textContent = on ? '启用' : '停用';
}

async function loadConfig() {
  const c = await api('/api/config');
  // 授权回调已回填的路径优先，别被配置读取覆盖（尤其是保存失败时用户还要手填兜底）。
  const dirBox = $('#receiveDir');
  if (dirBox) {
    dirBox.placeholder = c.default_receive_dir || '';
    if (!authAppliedPath && !dirBox.value.trim()) dirBox.value = c.receive_dir || c.default_receive_dir || '';
  }
  if ($('#accountScope')) $('#accountScope').value = c.account_scope || 'same';
  if ($('#deviceName')) {
    $('#deviceName').value = c.device_name || '';
    $('#deviceName').placeholder = c.device_name_default || '';
    $('#deviceName').dataset.saved = $('#deviceName').value;
  }
  syncTransferSwitch((c.account_scope || 'same') !== 'off');
  $('#configPanel').innerHTML =
    `<div><span>版本</span><b>${esc(c.version || '-')}</b></div>` +
    `<div><span>控制台监听</span><b>0.0.0.0:${esc(c.port || '-')}（单入口）</b></div>` +
    `<div><span>妙播内部 Web</span><b>${esc(c.mixplay_bind || '127.0.0.1')}（不对外）</b></div>` +
    `<div><span>文件互传</span><b>设备发现 · 发送文件 · 接收文件/目录</b></div>`;
}
async function saveReceiveDir(v) {
  if (!v.startsWith('/')) { toast('接收目录必须是绝对路径', true); return false; }
  const r = await api('/api/settings/receive-dir', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({receive_dir: v})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  if (r.ok) { await loadStatus(); await loadReceived(); }
  return !!r.ok;
}
$('#saveReceiveDir').addEventListener('click', async () => { await saveReceiveDir($('#receiveDir').value.trim()); });

// ---- 应用日志设置 ----
async function loadLogging() {
  const lv = document.getElementById('logLevel');
  const kp = document.getElementById('logKeep');
  if (!lv || !kp) return;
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
    const r = await api('/api/cloud-registration/status');
    if (r.ok) {
      el.textContent = (r.registered ? '已登记在小米账号云端目录' : '尚未登记（手机不会列出本机）') +
        ' · DID ' + String(r.did || '').slice(0, 12) + '… · 目录内 type20 共 ' + (r.type20_total || 0) + ' 台';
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
  try { r = await api('/api/cloud-registration/devices'); } catch (e) { r = null; }
  const list = (r && r.ok && Array.isArray(r.devices)) ? r.devices : null;
  if (!list) {
    box.innerHTML = '<div class="empty">云端目录读取失败' + (r && r.error ? '：' + esc(r.error) : '') + '</div>';
    return;
  }
  if (!list.length) {
    box.innerHTML = '<div class="empty">云端目录里还没有登记任何存储设备</div>';
    return;
  }
  const fmt = (t) => {
    if (!t) return '—';
    const ms = Number(t) > 1e12 ? Number(t) : Number(t) * 1000;
    const d = new Date(ms);
    return isNaN(d.getTime()) ? '—' : d.toLocaleString('zh-CN', {hour12: false});
  };
  box.innerHTML = list.map((d) => {
    const name = d.label ? esc(d.label) : ('未命名 · ' + esc(String(d.did || '').slice(0, 8)) + '…');
    return '<div class="dir-row' + (d.current ? ' active' : '') + '" style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)">' +
      '<span class="dir-path" style="flex:1;min-width:0">▤ ' + name +
      (d.current ? ' <span class="tag" style="margin-left:6px">当前</span>' : '') + '</span>' +
      '<span style="font-size:12px;color:var(--muted)">' + (d.state === 'active' ? '在线' : esc(d.state || '—')) + '</span>' +
      '<span style="font-size:12px;color:var(--muted)">' + fmt(d.updateTime) + '</span></div>';
  }).join('');
}
async function cloudRegAction(action) {
  const el = document.getElementById('regStatus');
  if (action === 'retire' && !confirm('注销后手机文件管理器将不再列出本机，确定？')) return;
  if (el) el.textContent = action === 'retire' ? '正在注销…' : '正在登记…';
  const r = await api('/api/cloud-registration', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action: action})});
  toast(r.ok ? (action === 'retire' ? '已注销云端登记' : '已重新登记') : ('失败：' + (r.error || '未知错误')), !r.ok);
  await loadCloudReg();
}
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
    if (!ok) cb.checked = !want;
  });
}

// ---- 备份根目录：保存后影子目录（guicang-devices）跟着走 ----
async function saveBackupRoot(v) {
  if (!v.startsWith('/')) { toast('备份根目录必须是绝对路径', true); return false; }
  const r = await api('/api/settings/backup-root', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path: v})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  if (r.ok) { await loadBackupInfo(); }
  return !!r.ok;
}
const _saveBk = document.getElementById('saveBkRootDir');
if (_saveBk) _saveBk.addEventListener('click', async () => { await saveBackupRoot(document.getElementById('bkRootDir').value.trim()); });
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
    sel.value = (r && r.delete_mode) || 'trash';
  } catch (e) { /* 读失败保持默认 */ }
}

async function saveDeleteMode() {
  const sel = document.getElementById('deleteMode');
  if (!sel) return;
  const r = await api('/api/settings/delete-mode', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({delete_mode: sel.value})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
}

async function saveAccountScope(scope) {
  const r = await api('/api/settings/account-scope', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({account_scope: scope})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  // 开关/下拉改完必须刷新状态栏与设备列表，否则顶部 chip 和互传状态还是旧值
  if (r.ok) { await loadStatus(); await loadDevices(); }
  if (r.ok) syncTransferSwitch(scope !== 'off');
  return !!r.ok;
}
$('#saveAccountScope').addEventListener('click', async () => {
  await saveAccountScope($('#accountScope').value);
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
  $('#remoteStart').disabled = !!r.running || !r.available || !accounts.length;
  $('#remoteStop').disabled = !r.running;
  $('#remoteReload').disabled = !r.running;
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
  ph.textContent = '服务已停止，点「启动」重新连接';
}
async function ensureRemote() {
  // 进入页面只读状态，不再自动拉起设备控制（要连点「启动」）
  const st = await api('/api/remote/status');
  renderRemote(st);
}
$('#remoteStart').addEventListener('click', async () => {
  $('#remoteStart').disabled = true;
  $('#remoteState').textContent = '正在启动…';
  const r = await api('/api/remote/start', {method: 'POST'});
  renderRemote(r.remote || (await api('/api/remote/status')));
  toast(r.ok ? '设备控制已启动' : ('启动失败：' + (r.error || '未知错误')), !r.ok);
});
$('#remoteStop').addEventListener('click', async () => {
  const r = await api('/api/remote/stop', {method: 'POST'});
  renderRemote(r.remote || (await api('/api/remote/status')));
  toast(r.ok ? '设备控制已停止' : ('停止失败：' + (r.error || '未知错误')), !r.ok);
});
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
    : '目录已选择但保存失败：请检查路径权限后点「保存并重启」，或手填另一个绝对路径。', !ok);
  return ok;
}

// 与云微一致：pickFile 只选目录，再 authorizeSharedFile 把目录原子授权给本应用。
// 不用 pickUserFile：它走的是用户级授权，目录不会进入共享授权列表，后端读不到。
async function pickAndAuthorizeSharedDir(title) {
  const app = await getTrimApp();
  if (app.isStandaloneWeb) {
    throw new Error('请从飞牛桌面打开澎湃互联后再选择接收目录');
  }
  const picked = await app.pickFile({
    directory: true,
    creatable: true,
    title: title || '选择接收目录并授权给澎湃互联',
  });
  const paths = normalizeAuthPaths(picked);
  if (!paths.length) return null;
  const path = paths[0];
  const resp = await app.authorizeSharedFile(path);
  if (resp && typeof resp.code === 'number' && resp.code !== 0) {
    throw new Error(resp.msg || ('授权失败，宿主返回错误码 ' + resp.code));
  }
  return path;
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
      if ($('#sendDevice').value) await sendCurrent();
      else toast('已选择文件，请先选择目标设备再发送');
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

async function loadAccount() {
  const r = await api('/api/account/status');
  const a = r || {};
  $('#accountStatus').innerHTML =
    `<div><span>登录状态</span><b class="${a.loggedIn ? 'ok' : 'warn'}">${a.loggedIn ? '已登录' : '未登录'}</b></div>` +
    `<div><span>账号</span><b>${esc(a.displayName || a.userId || '-')}</b></div>` +
    `<div><span>证书</span><b class="${a.tokenAvailable ? 'ok' : 'warn'}">${a.tokenAvailable ? '已就绪' : '生成中/未就绪'}</b></div>` +
    `<div><span>本地会话</span><b>${a.localSession ? '有' : '无'}</b></div>`;
  $('#accountLogin').textContent = a.loggedIn ? '重新扫码' : '扫码登录';
  $('#accountLogout').disabled = !a.loggedIn;
  if (a.error) $('#accountStatus').innerHTML += `<div><span>错误</span><b class="warn">${esc(a.error)}</b></div>`;
}
function stopQr() {
  if (qrTimer) { clearTimeout(qrTimer); qrTimer = null; }
  $('#qrPanel').classList.add('hidden');
  $('#qrIdle').classList.remove('hidden');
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
  stopQr();
  const r = await api('/api/account/qr', {method: 'POST'});
  if (!r.ok) { toast('获取二维码失败：' + (r.error || '未知错误'), true); return; }
  // qr_url 是服务器根路径（/api/account/qr-image?...），经飞牛网关访问时页面
  // 实际在 /app/mike-hyper/ 下，必须补 API_BASE，否则 <img> 404 显示不出二维码。
  $('#accountQr').src = API_BASE + r.qr_url + '&t=' + Date.now();
  $('#qrHint').textContent = '用小米手机扫码并在手机上确认登录';
  $('#qrPanel').classList.remove('hidden');
  $('#qrIdle').classList.add('hidden');
  qrTimer = setTimeout(() => pollQr(r.sid), 1200);
});
$('#cancelQr').addEventListener('click', stopQr);
$('#accountLogout').addEventListener('click', async () => {
  if (!confirm('确认退出小米账号？会清除本应用的登录会话和证书。')) return;
  const r = await api('/api/account/logout', {method: 'POST'});
  toast(r.ok ? '已退出登录' : ('退出失败：' + (r.error || '未知错误')), !r.ok);
  await loadAccount(); await loadDevices();
});

// ===== 备份账号登记与同时在线 =====
let bkpQrTimer = null;
function stopBkpQr() {
  if (bkpQrTimer) { clearTimeout(bkpQrTimer); bkpQrTimer = null; }
  const panel = document.getElementById('bkpQrPanel');
  if (panel) panel.classList.add('hidden');
}
// 账号卡上显示「这个账号下有几台设备有备份」
function acctDeviceCount(folder) {
  const mine = (bkDevices || []).filter((d) => (d.account_folder || '') === (folder || ''));
  const backed = mine.filter((d) => d.has_backup).length;
  if (!mine.length) return '这个账号下还没有备份设备';
  return '这个账号下 ' + mine.length + ' 台设备' + (backed ? ' · ' + backed + ' 台有备份' : '');
}

async function loadBackupAccounts() {
  const box = document.getElementById('bkpAccounts');
  if (!box) return;
  let r = null;
  try { r = await api('/api/backup/accounts'); } catch (e) { r = null; }
  const prevActive = bkActiveFolder;
  bkActiveFolder = (r && r.activeFolder) || "";
  const items = (r && r.accounts) || [];
  // 首次 bkpLoadTrash() 在模块加载时就跑了，那时 bkActiveFolder 还没填上，
  // 会拿到「无法判定当前生效账号」；这里补拉一次。
  if (bkActiveFolder && bkActiveFolder !== prevActive && document.getElementById('bkpTrashList')) {
    bkpLoadTrash().catch(() => {});
  }
  if (!items.length) {
    box.innerHTML = '<div class="empty">还没有登记过账号' +
      (r && r.loggedIn ? '（当前已登录，可点「登记当前账号」）' : '') + '</div>';
    return;
  }
  box.innerHTML = items.map((x) =>
    '<div class="bkp-acct is-clickable' + (bkFilterAccount && bkFilterAccount === x.folder ? ' is-active' : '') +
    '" data-filter="' + esc(x.folder || '') + '" title="' + esc(x.folder || '') + '"><b>' + esc(x.displayName || ('尾号 ' + (x.uidLast4 || '----'))) + '</b>' +
    '<span class="bkp-tag" title="' + esc(x.folder || '') + '">' + esc('尾号 ' + (x.uidLast4 || (String(x.folder || '').replace(/^小米账号-/, '').split('-')[0] || '----'))) + '</span>' +
    (x.current ? '<span class="bkp-online">● 当前登录</span>' : '') +
    '<p>首次 ' + esc(x.firstAt || '—') + ' · 最近 ' + esc(x.lastAt || '—') +
    ' · 登录 ' + (x.count || 0) + ' 次</p>' +
    '<span class="acct-count">' + acctDeviceCount(x.folder) + '</span>' +
    '<button type="button" class="ghost bkp-acct-filter" data-filterbtn="' + esc(x.folder || '') + '" aria-pressed="' + (bkFilterAccount === x.folder ? 'true' : 'false') + '">' + (bkFilterAccount === x.folder ? '取消只看该账号' : '只看该账号设备') + '</button>' +
    (x.active ? '<p class="ok">● 主账号（主实例，DFS 根 /XiaomiStorage/backups）</p>' : '') +
    (x.multiEnabled && x.subservice ?
      '<p class="' + (x.subservice.kcp && x.subservice.mdns ? 'ok' : 'warn') + '">' +
        '● 同时在线' + (x.kcpPort ? '（端口 ' + x.kcpPort + '）' : '') +
        ' · KCP ' + (x.subservice.kcp ? '运行中' : '未运行') +
        ' · 广播 ' + (x.subservice.mdns ? '运行中' : '未运行') + '</p>' : '') +
    (x.active ? '' :
      '<button class="ghost" data-multi="' + esc(x.accountKey) + '" data-on="' + (x.multiEnabled ? '0' : '1') + '">' +
        (x.multiEnabled ? '停用同时在线' : '启用同时在线') + '</button>') +
    '<button class="ghost" data-rm="' + esc(x.accountKey) + '">删除记录</button></div>').join('');
  box.querySelectorAll('[data-multi]').forEach((b) => b.addEventListener('click', async () => {
    const on = b.dataset.on === '1';
    b.disabled = true;
    const rr = await api('/api/backup/accounts', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: on ? 'enable_multi' : 'disable_multi', accountKey: b.dataset.multi})});
    toast(rr.ok ? (rr.message || '已处理') : ('失败：' + (rr.error || '未知错误')), !rr.ok);
    loadBackupAccounts();
  }));
  box.querySelectorAll('[data-rm]').forEach((b) => b.addEventListener('click', async () => {
    if (!confirm('删除这条账号记录？（不影响当前登录状态）')) return;
    const rr = await api('/api/backup/accounts', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: 'remove', accountKey: b.dataset.rm})});
    toast(rr.ok ? '已删除记录' : ('删除失败：' + (rr.error || '未知错误')), !rr.ok);
    loadBackupAccounts();
  }));
  // 点账号卡 = 只看这个账号的设备（纯前端过滤，不切备份根、不动登录状态）
  const applyFilter = (folder) => {
    bkFilterAccount = (bkFilterAccount === folder) ? '' : folder;   // 再点一次取消
    bkpRenderGrid();
    loadBackupAccounts();
    bkpLoadTrash();          // 回收站跟着账号走，不显示别的账号的条目
    const grid = document.getElementById('bkpDeviceGrid');
    if (grid && bkFilterAccount) grid.scrollIntoView({block: 'nearest'});
  };
  box.querySelectorAll('[data-filter]').forEach((el) => el.addEventListener('click', (ev) => {
    if (ev.target.closest('button')) return;   // 卡里的按钮自己处理
    applyFilter(el.dataset.filter || '');
  }));
  box.querySelectorAll('[data-filterbtn]').forEach((b) => b.addEventListener('click', () => {
    applyFilter(b.dataset.filterbtn || '');
  }));
}
async function syncBackupAccount() {
  const r = await api('/api/backup/accounts', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'sync'})});
  toast(r.ok ? (r.message || '已登记') : ('登记失败：' + (r.error || '未知错误')), !r.ok);
  if (r.ok) loadBackupAccounts();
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
const bkpAccountLogin = document.getElementById('bkpAccountLogin');
if (bkpAccountLogin) bkpAccountLogin.addEventListener('click', async () => {
  stopBkpQr();
  const r = await api('/api/account/qr', {method: 'POST'});
  if (!r.ok) { toast('获取二维码失败：' + (r.error || '未知错误'), true); return; }
  const img = document.getElementById('bkpQrImg');
  if (img) img.src = API_BASE + r.qr_url + '&t=' + Date.now();
  const panel = document.getElementById('bkpQrPanel');
  if (panel) panel.classList.remove('hidden');
  bkpQrTimer = setTimeout(() => pollBkpQr(r.sid), 1200);
});
const bkpAccountSync = document.getElementById('bkpAccountSync');
if (bkpAccountSync) bkpAccountSync.addEventListener('click', syncBackupAccount);
const bkpQrCancel = document.getElementById('bkpQrCancel');
if (bkpQrCancel) bkpQrCancel.addEventListener('click', stopBkpQr);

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
    list.innerHTML = '<div class="empty">' + esc(r.reason || '读取授权目录失败') + '</div>';
    return;
  }
  const dirs = r.folders || [];
  // 互传保存目录常驻列表第一位：它是应用自己的接收目录，不能在这里取消授权
  const recv = String(r.receive_dir || '').trim();
  const others = dirs.filter((d) => d !== recv);
  const total = (recv ? 1 : 0) + others.length;
  set('fsDirCount', total + ' 个授权目录');
  if (!total) {
    list.innerHTML = '<div class="empty">还没有授权目录，点上方「选择并授权目录」添加</div>';
    return;
  }
  let dirHtml = recv
    ? '<div class="dir-row"><span class="dir-path">▤ ' + esc(recv) +
      '<small class="dir-fixed">互传保存目录 · 不可取消，如需修改请改「设置 → 文件共享存放目录」</small></span></div>'
    : '';
  dirHtml += others.map((d) =>
    '<div class="dir-row"><span class="dir-path">▤ ' + esc(d) + '</span>' +
    '<button class="ghost dir-del" data-path="' + esc(d) + '" style="padding:4px 10px;font-size:12px">取消授权</button></div>').join('');
  list.innerHTML = dirHtml;
  list.querySelectorAll('.dir-del').forEach((b) => b.addEventListener('click', async () => {
    if (!confirm('取消对该目录的授权？手机将无法再浏览它。\n' + b.dataset.path)) return;
    const rr = await api('/api/fileshare/revoke', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({path: b.dataset.path}),
    });
    toast(rr.ok ? '已取消授权' : ('取消失败：' + (rr.error || '未知')), !rr.ok);
    if (rr.ok) loadFileShare();
  }));
}

$('#fsAddDir') && $('#fsAddDir').addEventListener('click', async () => {
  try {
    const path = await pickAndAuthorizeSharedDir();
    if (!path) { toast('已取消或未选中目录'); return; }
    toast('已授权：' + path);
    await loadFileShare();
    await loadBackupInfo();
  } catch (e) {
    toast('授权失败：' + String((e && e.message) || e), true);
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

async function loadBackupSchedule() {
  const box = document.getElementById('bkpSchedEnabled');
  const time = document.getElementById('bkpSchedTime');
  const meta = document.getElementById('bkpMaintMeta');
  let r = null;
  try { r = await api('/api/backup/schedule'); } catch (e) { r = null; }
  if (box) box.checked = !!(r && r.enabled);
  if (time && r && r.time) time.value = r.time;
  if (meta && r) {
    meta.innerHTML =
      '<div><dt>定时备份</dt><dd>' + (r.enabled ? '已开启' : '未开启') + (r.time ? ' · ' + esc(r.time) : '') + '</dd></div>' +
      '<div><dt>下次执行</dt><dd>' + esc(r.next_run || '—') + '</dd></div>' +
      '<div><dt>上次执行</dt><dd>' + esc(r.last_run_human || '—') + '</dd></div>' +
      '<div><dt>上次结果</dt><dd>' + esc(r.last_result || '—') + '</dd></div>';
  }
}
const bkpSchedSave = document.getElementById('bkpSchedSave');
if (bkpSchedSave) bkpSchedSave.addEventListener('click', async () => {
  const enabled = !!(document.getElementById('bkpSchedEnabled') || {}).checked;
  const when = (document.getElementById('bkpSchedTime') || {}).value || '03:00';
  const r = await api('/api/backup/settings', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({scheduleEnabled: enabled, scheduleTime: when})});
  toast(r.ok ? '定时备份设置已保存' : ('保存失败：' + (r.error || '未知错误')), !r.ok);
  loadBackupSchedule();
});

async function loadBackupInfo() {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const r = await api('/api/backup/info');
  bkDevices = r.devices || [];
  // 账号卡里要列「这个账号下的设备」，设备列表晚到时补渲染一次
  if (document.getElementById('bkpAccounts')) loadBackupAccounts();
  set('bkpRecvHint', r.receiver_enabled === null ? '接收服务状态未知'
    : (r.receiver_enabled ? (r.receiver_paused ? '接收服务已暂停' : '接收服务运行中') : '接收服务已停用'));
  set('bkpTotalSize', r.total_size_human || '0 B');
  set('bkpDevCount', ((r.devices || []).filter((d) => d.has_backup).length) + ' 台设备有备份');
  set('bkpPath', r.path || '—');
  // 保留份数改成可编辑：用户正在输入时别被定时刷新覆盖
  const retIn = document.getElementById('bkpRetentionInput');
  if (retIn && document.activeElement !== retIn) retIn.value = (r.retention == null ? 0 : r.retention);
  set('bkpSchedule', r.schedule_enabled ? ('已开启' + (r.schedule_time ? ' · ' + r.schedule_time : '')) : '未开启');
  set('bkpReceiver', r.receiver_enabled === null ? '—' : (r.receiver_enabled ? (r.receiver_paused ? '已暂停' : '运行中') : '已停用'));
  bkpPaintCapacity(r);
  loadBackupSchedule().catch(() => {});

  const notice = document.getElementById('bkpNotice');
  const box = document.getElementById('bkpDeviceGrid');
  if (notice) {
    let text = '';
    if (!r.available) text = r.reason || '读不到备份数据';
    else if (r.state_available === false) {
      text = '澎湃备份的状态文件读不到（应用可能已停用或退役），保留份数 / 接收状态 / 定时备份显示为未知，备份数据照常可看';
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
  const root = document.getElementById('bkRootDir');
  if (root && r.path && !root.value) root.value = r.path;
  if (!box) return;
  if (!r.available) {
    box.innerHTML = '<div class="empty">暂无数据<br><span style="font-size:12px">可在「文件管理」页点「选择并授权目录」把备份根目录授权给本应用</span></div>';
    return;
  }
  bkpRenderGrid();
}

// 账号过滤：点上面的账号卡只筛下面的设备列表，不动备份根/存储配置。
let bkFilterAccount = "";
function bkpRenderGrid() {
  const box = document.getElementById('bkpDeviceGrid');
  if (!box) return;
  const bar = document.getElementById('bkpFilterBar');
  const list = bkFilterAccount
    ? bkDevices.filter((d) => (d.account_folder || '') === bkFilterAccount)
    : bkDevices;
  if (bar) {
    if (bkFilterAccount) {
      const n = list.filter((d) => d.has_backup).length;
      bar.hidden = false;
      bar.innerHTML = '<span>只看 <b>' + esc('尾号 ' + (bkFilterAccount.replace(/^小米账号-/, '').split('-')[0] || '----')) +
        '</b> · ' + n + ' 台设备</span><button type="button" class="ghost" id="bkpFilterClear">显示全部账号</button>';
      const c = document.getElementById('bkpFilterClear');
      if (c) c.addEventListener('click', () => { bkFilterAccount = ""; bkpRenderGrid(); bkpLoadTrash(); });
    } else {
      bar.hidden = true;
      bar.innerHTML = '';
    }
  }
  if (!bkDevices.length) {
    box.innerHTML = '<div class="empty">还没有设备备份过</div>';
    return;
  }
  if (!list.length) {
    box.innerHTML = '<div class="empty">这个账号下还没有备份过的设备</div>';
    return;
  }
  box.innerHTML = list.map((d) => {
    const parts = String(d.name).split('--');
    const model = parts[0] || d.name;
    const did = parts[1] || '';
    const status = d.online
      ? '<span class="bkp-online">● 已连接</span>'
      : '<span class="bkp-offline">● 未连接' + (d.last_seen_human ? ' · 最后在线 ' + esc(d.last_seen_human) : '') + '</span>';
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
    if (l.length) links.textContent = '已投影的授权目录：' + l.map((x) => x.name + ' → ' + x.target).join('、');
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
  const btn = document.getElementById('bkpCrossToggle');
  if (btn) {
    btn.textContent = bkpSettings.crossDeviceRestore ? '已开启' : '已关闭';
    btn.setAttribute('aria-pressed', bkpSettings.crossDeviceRestore ? 'true' : 'false');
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
    '<span class="actions" style="margin:0"><button class="ghost" type="button" data-cross="' + esc(x.batch) + '" data-src="' + esc(x.device) + '">恢复到本机</button></span>' +
    '</div>').join('');
  box.querySelectorAll('[data-cross]').forEach((el) => el.addEventListener('click', async () => {
    if (!confirm('把 ' + el.dataset.src + ' 的批次 ' + el.dataset.cross + ' 复制到本设备？')) return;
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

async function bkpLoadReception() {
  const box = document.getElementById('bkpRecvBody');
  if (!box) return;
  const r = await api('/api/backup/reception');
  const items = r.items || [];
  if (!items.length) {
    box.innerHTML = '<div class="empty">还没有接收记录</div>';
    return;
  }
  const cnt = document.getElementById('bkpRecvCount');
  if (cnt) cnt.textContent = '共 ' + (r.count != null ? r.count : items.length) + ' 条';
  const phaseText = { receiving: '接收中', completed: '已完成', partial: '不完整', failed: '已中断' };
  box.innerHTML = items.slice(0, 4).map((x) => {
    const cls = x.phase === 'completed' ? 'bkp-vok' : (x.phase === 'receiving' ? '' : 'bkp-vbad');
    const pct = x.expected_bytes ? Math.min(100, Math.round(x.bytes * 100 / x.expected_bytes)) : null;
    const extra = x.phase === 'receiving'
      ? (pct !== null ? ' · ' + pct + '%' : '') + (x.idle_seconds != null ? ' · ' + x.idle_seconds + 's 前有写入' : '')
      : (x.finished_at ? ' · ' + new Date(x.finished_at * 1000).toLocaleString() : '');
    return '<div class="bkp-trash-row">' +
      '<span class="bkp-trash-main"><b>' + esc(x.device) +
        (x.account ? '<small class="bkp-recv-acct">尾号 ' + esc(String(x.account).replace(/^小米账号-/, '').split('-')[0] || '----') + '</small>' : '') +
        '</b><time>' + esc(x.batch) + extra + '</time></span>' +
      '<span class="bkp-rec-stat">' + esc(x.bytes_human) + ' · ' + x.files + ' 个文件</span>' +
      '<span class="' + cls + '">' + esc(phaseText[x.phase] || x.phase) + '</span></div>';
  }).join('') +
    (items.length > 4 ? '<div class="empty">仅显示最近 4 条，共 ' + items.length + ' 条</div>' : '');
}

async function bkpLoadRecords() {
  const map = {};
  const r = await api('/api/backup/records');
  (r.items || []).forEach((x) => { map[(x.account || '') + '|' + x.device + '|' + x.batch] = x; });
  return map;
}

async function bkpLoadMaint() {
  const meta = document.getElementById('bkpMaintMeta');
  const box = document.getElementById('bkpLog');
  if (!meta || !box) return;
  const [sched, log] = await Promise.all([api('/api/backup/schedule'), api('/api/backup/log?limit=20')]);
  const row = (dt, dd) => '<div><dt>' + dt + '</dt><dd>' + dd + '</dd></div>';
  meta.innerHTML =
    row('定时备份', sched.enabled ? esc(sched.time) + ' 每天' : '<span class="muted">未开启</span>') +
    row('下次执行', esc(sched.next_run || '—')) +
    row('上次执行', esc(sched.last_run_human || '—')) +
    row('上次结果', esc(sched.last_result || '—'));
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
    box.innerHTML = '<div class="empty">回收站是空的</div>';
    return;
  }
  box.innerHTML = items.map((x) =>
    '<div class="bkp-trash-row">' +
    '<span class="bkp-trash-main"><b>' + esc(x.device) + '</b>' +
    '<time>' + esc(x.batch_id) + ' · ' + esc(x.deleted_at_human) + '</time></span>' +
    '<span class="bkp-rec-stat">' + esc(x.size_human) + ' · ' + x.files + ' 个文件</span>' +
    '<span class="actions" style="margin:0">' +
    '<button class="ghost" type="button" data-restore="' + esc(x.trash_id) + '" data-dev="' + esc(x.device) +
    '" data-acct="' + esc(x.account_folder || acct) + '">恢复</button>' +
    '<button class="danger" type="button" data-purge="' + esc(x.trash_id) + '" data-dev="' + esc(x.device) +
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
    if (!confirm('彻底删除后不可恢复，确定？')) return;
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
$('#saveDeleteMode') && $('#saveDeleteMode').addEventListener('click', saveDeleteMode);
bkpLoadReception();
$('#bkpRecvRefresh') && $('#bkpRecvRefresh').addEventListener('click', () => bkpLoadReception());
$('#bkpCrossToggle') && $('#bkpCrossToggle').addEventListener('click', async () => {
  const next = !bkpSettings.crossDeviceRestore;
  const r = await api('/api/backup/settings', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ crossDeviceRestore: next }),
  });
  if (!r.ok) toast(r.error || '设置失败', true);
  await bkpLoadSettings();
  bkpLoadMaint();
});
$('#bkpMaintRefresh') && $('#bkpMaintRefresh').addEventListener('click', () => bkpLoadMaint());
$('#bkpCleanup') && $('#bkpCleanup').addEventListener('click', async () => {
  if (!confirm('按「保留份数」把多出的批次移入回收站？')) return;
  const r = await api('/api/backup/cleanup', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  if (!r.ok) toast(r.error || '清理失败', true);
  else if (!r.removed) toast('没有需要清理的批次（当前保留 ' + (r.keep || 0) + ' 份）');
  else toast('已将 ' + r.removed + ' 个批次移入回收站');
  await Promise.all([bkpLoadMaint(), bkpLoadTrash()]);
  loadBackupInfo().catch(() => {});
});
$('#bkpSaveRetention') && $('#bkpSaveRetention').addEventListener('click', async () => {
  const inp = document.getElementById('bkpRetentionInput');
  if (!inp) return;
  const n = parseInt(inp.value, 10);
  if (!Number.isFinite(n) || n < 0 || n > 99) {
    toast('保留份数需为 0–99 的整数（0 = 不自动清理）', true);
    return;
  }
  const r = await api('/api/backup/settings', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({retention: n})});
  if (!r.ok) { toast(r.error || '保存失败', true); return; }
  toast(n > 0 ? ('已保存：每台设备保留 ' + n + ' 份') : '已保存：不自动清理');
  loadBackupInfo().catch(() => {});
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
  if (!confirm('把批次 ' + bkpSel.batch + ' 移入回收站？')) return;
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
setInterval(() => {
  const section = document.getElementById('backup');
  if (section && section.classList.contains('active') && !document.hidden) {
    const ae = document.activeElement;
    if (ae && section.contains(ae) && /^(BUTTON|INPUT|SELECT|TEXTAREA|SUMMARY|A)$/.test(ae.tagName)) return;
    loadBackupInfo().catch(() => {});
  }
}, 20000);

(async function init() {
  applySidebarState();
  showPage((location.hash || '#transfer').slice(1));
  await handleAuthCallback();
  await loadStatus();
  await Promise.all([loadDevices(), loadAudio(), loadReceived(), loadConfig(), pollTransfer(), loadAccount(), loadMiplayOutputs(), loadFileShare()]);
  setInterval(loadStatus, 15000);
  setInterval(pollTransfer, 3000);
})();
