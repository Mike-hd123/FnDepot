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
  t.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add('hidden'), 4200);
}
function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1048576).toFixed(1) + ' MB';
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function showPage(name) {
  if (!document.getElementById(name)) name = 'transfer';
  document.querySelectorAll('.nav').forEach((x) => x.classList.toggle('active', x.dataset.page === name));
  document.querySelectorAll('.page').forEach((x) => x.classList.toggle('active', x.id === name));
  if (name === 'remote') ensureRemote();
  if (name === 'fileshare') { loadFileShare(); loadCloudReg(); }
  if (name === 'settings') loadLogging();
}
document.querySelectorAll('.nav').forEach((a) => a.addEventListener('click', (e) => {
  e.preventDefault();
  showPage(a.dataset.page);
  history.replaceState(null, '', '#' + a.dataset.page);
  closeMobileNav();
}));
window.addEventListener('hashchange', () => { showPage((location.hash || '#transfer').slice(1)); closeMobileNav(); });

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

async function loadStatus() {
  const s = await api('/api/status');
  const chip = (label, on) => `<span class="chip"><span class="dot ${on?'on':''}"></span>${label} ${on?'运行中':'未运行'}</span>`;
  // 互传开关关掉时 HC 进程仍在跑（只是拒绝连接），状态要按 scope 显示，
  // 否则用户点了开关看不到任何变化。
  const hc = s.hyperconnect || {};
  const hcOn = !!hc.running && hc.scope !== 'off';
  $('#serviceChips').innerHTML = chip('控制台', s.web && s.web.running) +
    chip('互传', hcOn) +
    chip('妙播', s.mixplay && s.mixplay.running) +
    chip('设备控制', s.remote && s.remote.running);
  $('#footVersion').textContent = 'v' + (s.version || '1.2.0-2');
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
      (d.appLoggedIn ? '澎湃互联已登录，但妙播播放引擎还未同步；请重新扫码一次' : '请先在小米账号页扫码登录');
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
  if ($('#transferEnabled')) {
    const on = (c.account_scope || 'same') !== 'off';
    $('#transferEnabled').checked = on;
    const lb = $('#transferEnabledLabel');
    if (lb) lb.textContent = on ? '启用' : '停用';
  }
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

async function saveAccountScope(scope) {
  const r = await api('/api/settings/account-scope', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({account_scope: scope})});
  toast(r.ok ? (r.message || '已保存') : ('失败：' + (r.error || '未知错误')), !r.ok);
  // 开关/下拉改完必须刷新状态栏与设备列表，否则顶部 chip 和互传状态还是旧值
  if (r.ok) { await loadStatus(); await loadDevices(); }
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
  const st = await api('/api/remote/status');
  renderRemote(st);
  if (st.running || remoteAutoStarted || !st.available || !(st.accounts || []).length) return;
  remoteAutoStarted = true;
  $('#remoteState').textContent = '正在启动…';
  const r = await api('/api/remote/start', {method: 'POST'});
  renderRemote(r.remote || st);
  if (!r.ok) toast('设备控制启动失败：' + (r.error || '未知错误'), true);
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

// ===== 文件管理（真实数据）=====
async function loadFileShare() {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const r = await api('/api/fileshare/info');
  const bc = r.broadcast || {};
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
  set('fsDirCount', dirs.length + ' 个授权目录');
  if (!dirs.length) {
    list.innerHTML = '<div class="empty">还没有授权目录，点上方「选择并授权目录」添加</div>';
    return;
  }
  list.innerHTML = dirs.map((d, i) =>
    '<div class="dir-row"><span class="dir-path">▤ ' + esc(d) + '</span>' +
    '<button class="ghost dir-del" data-path="' + esc(d) + '" style="padding:4px 10px;font-size:12px">取消授权</button></div>').join('');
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

// ===== 备份信息（真实数据，按设备切换）=====
let bkDevices = [];
let bkCurrent = '';

async function loadBackupInfo() {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const r = await api('/api/backup/info');
  bkDevices = r.devices || [];
  set('bkStatus', r.receiver_enabled === null ? '未知' : (r.receiver_enabled ? (r.receiver_paused ? '已暂停' : '运行中') : '已停用'));
  set('bkDevices', (r.device_count || 0) + ' 台');
  set('bkSize', r.total_size_human || '0 B');
  set('bkRetention', (r.retention == null ? '—' : r.retention + ' 份'));
  set('bkOverviewHint', r.available ? (r.path || '') : (r.reason || ''));
  const root = document.getElementById('bkRootDir');
  if (root && r.path && !root.value) root.value = r.path;

  const box = document.getElementById('bkDeviceList');
  if (!box) return;
  if (!r.available) {
    box.innerHTML = '<div class="empty">' + esc(r.reason || '读不到备份数据') +
      '<br><span style="font-size:12px">可在「文件管理」页点「选择并授权目录」把备份根目录授权给本应用</span></div>';
    set('bkDevHint', '无数据');
    return;
  }
  if (!bkDevices.length) {
    box.innerHTML = '<div class="empty">还没有设备备份过</div>';
    set('bkDevHint', '0 台');
    return;
  }
  set('bkDevHint', bkDevices.length + ' 台 · 点击切换');
  box.innerHTML = bkDevices.map((d) => {
    const parts = String(d.name).split('--');
    const model = parts[0] || d.name;
    const did = parts[1] || '';
    return '<div class="dev' + (d.name === bkCurrent ? ' active' : '') + '" data-name="' + esc(d.name) + '">' +
      '<div class="ico">📱</div><h4>' + esc(model) + '</h4>' +
      '<p>' + esc(d.size_human) + ' · ' + d.files + ' 个文件</p>' +
      (did ? '<span class="tag">' + esc(did.slice(0, 10)) + '</span>' : '') + '</div>';
  }).join('');
  box.querySelectorAll('.dev').forEach((el) => el.addEventListener('click', () => {
    bkCurrent = el.dataset.name;
    box.querySelectorAll('.dev').forEach((x) => x.classList.toggle('active', x === el));
    loadBackupDevice(bkCurrent);
  }));
  if (!bkCurrent && bkDevices.length) {
    bkCurrent = bkDevices[0].name;
    box.querySelector('.dev') && box.querySelector('.dev').classList.add('active');
    loadBackupDevice(bkCurrent);
  }
}

async function loadBackupDevice(name) {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  const box = document.getElementById('bkDeviceDetail');
  if (!box) return;
  const parts = String(name).split('--');
  set('bkDetailTitle', parts[0] || name);
  set('bkDetailHint', '读取中…');
  box.innerHTML = '<div class="empty">读取中…</div>';
  const r = await api('/api/backup/device?name=' + encodeURIComponent(name));
  if (!r.ok) { box.innerHTML = '<div class="empty">' + esc(r.error || '读取失败') + '</div>'; set('bkDetailHint', '读取失败'); return; }
  const batches = r.batches || [];
  set('bkDetailHint', r.size_human + ' · ' + batches.length + ' 个备份批次');
  let html = '<div class="dir-row"><span class="dir-path">总计 ' + esc(r.size_human) + ' · ' + r.files + ' 个文件</span>' +
    '<span class="dir-tag">' + batches.length + ' 个批次</span></div>';
  if (!batches.length) {
    html += '<div class="empty">该设备还没有备份批次</div>';
  } else {
    html += batches.map((b) =>
      '<div class="dir-row"><span class="dir-path">🗂 ' + esc(b.id) +
      '<br><span style="font-size:12px;color:var(--muted)">' + esc(b.mtime_human) + '</span></span>' +
      '<span class="dir-tag">' + esc(b.size_human) + ' · ' + b.files + ' 个文件</span></div>').join('');
  }
  if ((r.linked_dirs || []).length) {
    html += '<p class="note" style="margin-top:12px">已投影的授权目录：' +
      r.linked_dirs.map((l) => esc(l.name) + ' → ' + esc(l.target)).join('、') + '</p>';
  }
  box.innerHTML = html;
}

(async function init() {
  applySidebarState();
  showPage((location.hash || '#transfer').slice(1));
  await handleAuthCallback();
  await loadStatus();
  await Promise.all([loadDevices(), loadAudio(), loadReceived(), loadConfig(), pollTransfer(), loadAccount(), loadMiplayOutputs(), loadFileShare()]);
  setInterval(loadStatus, 15000);
  setInterval(pollTransfer, 3000);
})();
