/* ── 监控管理（2026-12-28 重做）────────────────────────────────────────
   配置存服务端（设备级一份，仅管理员可改），go2rtc 拉流 + ffmpeg 分段录制由
   tools/lyra-camera-agent.py 执行；本页负责读写配置、展示状态与录像。
   存储根由宿主「选择目录并授权」写入，不再手填路径。
   ─ 模块作用域独立，DOM 工具与 app.js 里的同名函数互不干扰。 */
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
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
function toast(msg, bad) {
  const t = document.getElementById('toast');
  if (!t) return;
  t.textContent = msg;
  t.classList.toggle('bad', !!bad);
  t.setAttribute('role', bad ? 'alert' : 'status');
  t.setAttribute('aria-live', bad ? 'assertive' : 'polite');
  t.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add('hidden'), 4200);
}
function emptyState(o) {
  const parts = ['<div class="empty rich"><div class="empty-ico">' + (o.icon || '◌') + '</div>'];
  if (o.text) parts.push('<div class="empty-t">' + esc(o.text) + '</div>');
  if (o.sub) parts.push('<div class="empty-s">' + esc(o.sub) + '</div>');
  parts.push('</div>');
  return parts.join('');
}
function uiConfirm(opt) {
  if (window.__mh && typeof window.__mh.uiConfirm === 'function') return window.__mh.uiConfirm(opt);
  return Promise.resolve(false);
}

const CAM_MAX_CAMERAS = 24;
const CAM_MAX_LENSES = 4;   // 与后端 camera_store.MAX_LENSES 对齐
const CAM_QUALITY_MBPS = { original: 6, '1080p': 4, '720p': 2, '480p': 0.8 };

let cameraState = { storageRoot: '', cameras: [], xiaomiAccounts: [], status: {}, days: 7, quality: 'original', dayOptions: [1, 3, 5, 7, 30], qualities: [], canEdit: false };
const CAM_READONLY_TIP = '仅管理员可修改监控配置，当前为只读';

function camCanEdit() { return cameraState.canEdit === true; }
let camDraft = null;
let camEditingId = '';
let camLastFocus = null;
let camLoaded = false;
let camPollTimer = null;
let camPollTick = 0;
let camXiaomi = { accounts: [], homes: [], loaded: false, error: '' };
let camSaving = false;

// 统一网关挂在 /app/mike-hyper/ 下，接口与文件 URL 都要补前缀（与 app.js 的 API_BASE 同口径）
const CAM_API_BASE = location.pathname.startsWith('/app/mike-hyper') ? '/app/mike-hyper' : '';

async function camApi(path, opts) {
  const r = await fetch(CAM_API_BASE + path, Object.assign({ credentials: 'same-origin' }, opts || {}));
  let j = null;
  try { j = await r.json(); } catch (e) { j = null; }
  if (!j) throw new Error('服务端返回异常（HTTP ' + r.status + '）');
  return j;
}

function camApply(d) {
  if (!d) return;
  if (Array.isArray(d.cameras)) cameraState.cameras = d.cameras;
  if (d.storageRoot != null) cameraState.storageRoot = d.storageRoot;
  if (d.days != null) cameraState.days = d.days;
  if (d.quality != null) cameraState.quality = d.quality;
  if (Array.isArray(d.dayOptions) && d.dayOptions.length) cameraState.dayOptions = d.dayOptions;
  if (Array.isArray(d.qualities)) cameraState.qualities = d.qualities;
  if (Array.isArray(d.xiaomiAccounts)) cameraState.xiaomiAccounts = d.xiaomiAccounts;
  if (d.status) cameraState.status = d.status;
  if (d.canEdit != null) cameraState.canEdit = !!d.canEdit;
}

async function camLoad(force) {
  if (camSaving && !force) return;
  try {
    const d = await camApi('/api/camera');
    if (!d || !d.ok) { toast((d && d.error) || '读取监控配置失败', true); return; }
    camApply(d);
    camLoaded = true;
    camRender();
    camRenderSettings();
    camLoadRecordings();
  } catch (e) {
    toast('读取监控配置失败：' + e.message, true);
  }
}

function camLensList(c) { return (c && c.lenses) || []; }

function camDaysValue(c) { return c && c.days ? c.days : cameraState.days; }
function camQualityValue(c) { return (c && c.quality) || cameraState.quality || 'original'; }

function camLensBytes(l, c) {
  const days = (l && l.days) || (c && c.days) || cameraState.days || 7;
  const q = (l && l.quality) || (c && c.quality) || cameraState.quality || 'original';
  const mbps = CAM_QUALITY_MBPS[q] || 6;
  return mbps * 1e6 / 8 * 86400 * days;
}

function camCamBytes(c) {
  return camLensList(c).reduce((s, l) => s + (l.enabled === false ? 0 : camLensBytes(l, c)), 0);
}
function camTotalBytes(state) {
  return (state.cameras || []).reduce((s, c) => s + (c.enabled === false ? 0 : camCamBytes(c)), 0);
}
function camEstText(bytes) { return Number(bytes) > 0 ? '≈ ' + fmtSize(bytes) : '—'; }

function camLensStatusText(l) {
  if (l.status && l.status.recording) return '录制中';
  if (l.status && l.status.stopped) return '已达上限停录';
  if (l.status && l.status.error) return '异常';
  if (l.status && l.status.streamReady) return '已连流';
  return '等待中';
}

const CAM_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<rect x="2" y="7" width="13" height="10" rx="2"/><path d="M15 11l7-3v8l-7-3z"/></svg>';

function camCardHtml(c) {
  const lenses = camLensList(c);
  const rec = lenses.some((l) => l.status && l.status.recording);
  const statusTxt = rec ? '录制中' : (c.enabled ? '未录制' : '已停用');
  const lensHtml = lenses.map((l) => {
    const st = camLensStatusText(l);
    const on = c.enabled && l.enabled !== false;
    const q = camQualityLabel((l.quality) || c.quality, c);
    const d = (l.days || c.days || cameraState.days);
    return '<div class="cam-lens' + (on ? '' : ' off') + '" data-lens-id="' + esc(l.id || '') + '">' +
      '<span class="cam-lens-k">' + esc(l.name || l.id) + '</span>' +
      '<span class="cam-lens-q">' + esc(q) + '</span>' +
      '<span class="cam-lens-d">' + esc(d + ' 天') + '</span>' +
      '<span class="cam-lens-s' + (st === '录制中' ? ' on' : '') + '">' + esc(st) + '</span>' +
    '</div>';
  }).join('');
  return '<button type="button" class="cam-card' + (c.enabled ? '' : ' is-off') + '" data-cam="' + esc(c.id) + '">' +
    '<span class="cam-thumb">' +
      '<span class="cam-rec' + (rec ? '' : ' off') + '">' + esc(statusTxt) + '</span>' +
      ((c.lenses || []).length > 1 ? '<span class="cam-chip">' + camLensCountLabel((c.lenses || []).length) + '</span>' : '') +
      CAM_ICON +
    '</span>' +
    '<span class="cam-body">' +
      '<span class="cam-name">' + esc(c.name) + '</span>' +
      '<span class="cam-model">' + esc(c.model || ((c.source || c.sourceMasked) ? '手动 RTSP' : '小米摄像头')) +
        (c.homeName ? ' · ' + esc(c.homeName) : '') + '</span>' +
      '<span class="cam-lens-list">' + lensHtml + '</span>' +
      '<span class="cam-sum">' + esc('预计占用 ' + camEstText(camCamBytes(c))) + '</span>' +
    '</span>' +
  '</button>';
}

function camQualityLabel(q) {
  const g = q || cameraState.quality || 'original';
  return (cameraState.qualities.find((x) => x.key === g) || {}).label || g;
}

function camRender() {
  const box = document.getElementById('camCards');
  if (!box) return;
  const cams = cameraState.cameras || [];
  const on = cams.filter((c) => c.enabled !== false).length;
  const dual = cams.filter((c) => c.dual).length;
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  set('camCount', String(cams.length));
  set('camStatCams', String(cams.length));
  set('camStatOn', String(on));
  set('camStatDual', String(dual));
  set('camStatEst', camEstText(camTotalBytes(cameraState)));
  const root = document.getElementById('camRootPath');
  if (root) root.textContent = cameraState.storageRoot || '未设置';
  box.innerHTML = cams.length
    ? cams.map(camCardHtml).join('')
    : emptyState({ icon: '◉', text: '还没有添加摄像头',
        sub: camCanEdit() ? '点「+ 添加摄像头」，从已登录的小米账号里选择家庭和摄像头。' : CAM_READONLY_TIP });
  const add = document.getElementById('camAdd');
  if (add) add.classList.toggle('hidden', !camCanEdit());
  const pick = document.getElementById('camPickRoot');
  if (pick) pick.classList.toggle('hidden', !camCanEdit());
  ['camDays', 'camQuality', 'camRootInput'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = !camCanEdit();
  });
  const rootSave = document.getElementById('camRootSave');
  if (rootSave) rootSave.classList.toggle('hidden', !camCanEdit());
  const tip = document.getElementById('camReadOnlyTip');
  if (tip) tip.classList.toggle('hidden', camCanEdit());
}

/* ── 存储与录像设置（天数 / 清晰度）────────────────────────────────── */
function camRenderSettings() {
  const daysSel = document.getElementById('camDays');
  const qSel = document.getElementById('camQuality');
  if (daysSel) {
    const opts = cameraState.dayOptions || [1, 3, 5, 7, 30];
    daysSel.innerHTML = opts.map((d) => '<option value="' + d + '">' + d + ' 天</option>').join('');
    daysSel.value = String(cameraState.days || 7);
  }
  if (qSel) {
    const qs = cameraState.qualities || [];
    qSel.innerHTML = qs.map((q) => '<option value="' + esc(q.key) + '">' + esc(q.label) + '</option>').join('');
    qSel.value = cameraState.quality || 'original';
  }
}

async function camSaveSettings(patch) {
  if (!camCanEdit()) { toast(CAM_READONLY_TIP, true); return; }
  camSaving = true;
  try {
    const d = await camApi('/api/camera/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch),
    });
    if (!d.ok) { toast(d.error || '保存设置失败', true); return; }
    camApply(d);
    camRender();
    camRenderSettings();
    toast('已保存');
  } catch (e) {
    toast('保存设置失败：' + e.message, true);
  } finally {
    camSaving = false;
  }
}

/* ── 存储根：选择目录并授权（授权成功即生效）───────────────────────── */
function camShowRootManual(msg) {
  const box = document.getElementById('camRootManual');
  const inp = document.getElementById('camRootInput');
  const hint = document.getElementById('camRootManualHint');
  if (box) box.hidden = false;
  if (inp && !inp.value) inp.value = cameraState.storageRoot || '';
  if (hint) hint.textContent = msg || '';
}

async function camPickRoot() {
  if (!camCanEdit()) { toast(CAM_READONLY_TIP, true); return; }
  const btn = document.getElementById('camPickRoot');
  if (!window.__mh || typeof window.__mh.pickDir !== 'function') {
    toast('当前环境不支持目录授权，请从飞牛桌面打开澎湃互联', true);
    camShowRootManual('当前环境拿不到宿主授权桥，可手动填写绝对路径后保存');
    return;
  }
  if (btn) btn.disabled = true;
  try {
    const path = await window.__mh.pickDir('选择监控存储目录并授权给澎湃互联');
    if (!path) { toast('已取消选择'); return; }
    const d = await camApi('/api/camera/storage', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ root: path }),
    });
    if (!d.ok) { toast(d.error || '保存存储目录失败', true); return; }
    camApply(d);
    camRender();
    toast('存储目录已授权并生效');
    const box = document.getElementById('camRootManual');
    if (box) box.hidden = true;
  } catch (e) {
    const msg = (e && e.message ? e.message : String(e));
    toast('选择目录失败：' + msg, true);
    camShowRootManual('宿主授权失败（' + msg + '）。可先手动填写绝对路径保存，等宿主授权恢复后再点一次授权。');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function camSaveRootManual() {
  if (!camCanEdit()) { toast(CAM_READONLY_TIP, true); return; }
  const inp = document.getElementById('camRootInput');
  const path = ((inp && inp.value) || '').trim();
  if (!path) { toast('请填写存储根目录的绝对路径', true); return; }
  try {
    const d = await camApi('/api/camera/storage', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ root: path }),
    });
    if (!d.ok) { toast(d.error || '保存存储目录失败', true); return; }
    camApply(d);
    camRender();
    toast('存储目录已保存并生效');
    const box = document.getElementById('camRootManual');
    if (box) box.hidden = true;
  } catch (e) {
    toast('保存存储目录失败：' + (e && e.message ? e.message : e), true);
  }
}

/* ── 小米账号 / 家庭 / 摄像头三级加载 ───────────────────────────────── */
async function camLoadXiaomi(accountId) {
  try {
    const d = await camApi('/api/camera/xiaomi' + (accountId ? '?account=' + encodeURIComponent(accountId) : ''));
    if (!d.ok) {
      camXiaomi = { accounts: (d.accounts || cameraState.xiaomiAccounts || []), homes: [], loaded: true, error: d.error || '加载失败' };
      return d;
    }
    camXiaomi = { accounts: d.accounts || [], homes: d.homes || [], loaded: true, error: '' };
    return d;
  } catch (e) {
    camXiaomi = { accounts: [], homes: [], loaded: true, error: e.message };
    return { ok: false, error: e.message };
  }
}

function camXiaomiAccounts() {
  return (camXiaomi.accounts && camXiaomi.accounts.length)
    ? camXiaomi.accounts
    : (cameraState.xiaomiAccounts || []);
}

/* ── 摄像头抽屉 ─────────────────────────────────────────────────────── */
function camNewDraft() {
  return {
    id: '', name: '', did: '', model: '', ip: '', accountId: '', region: 'cn',
    homeId: '', homeName: '', roomName: '', mac: '', source: '',
    enabled: true, dual: false, quality: '', days: 0,
    lenses: [{ name: '主摄', channel: '', enabled: true, quality: '', days: 0, quotaGB: 0, onLimit: 'overwrite' }],
    mode: 'xiaomi',
  };
}

function camOpenDrawer(id, opener) {
  if (!id && !camCanEdit()) { toast(CAM_READONLY_TIP, true); return; }
  const c = id ? cameraState.cameras.find((x) => x.id === id) : null;
  camEditingId = c ? c.id : '';
  camLastFocus = opener || null;
  if (c) {
    camDraft = {
      id: c.id, name: c.name || '', did: c.did || '', model: c.model || '', ip: c.ip || '',
      accountId: c.accountId || '', region: c.region || 'cn',
      homeId: c.homeId || '', homeName: c.homeName || '', roomName: c.roomName || '', mac: c.mac || '',
      source: c.source || '', enabled: c.enabled !== false, dual: !!c.dual,
      quality: c.quality || '', days: c.days || 0,
      lenses: camLensList(c).map((l) => ({
        name: l.name || '', channel: l.channel || '', enabled: l.enabled !== false,
        quality: l.quality || '', days: Number(l.days) || 0,
        quotaGB: Number(l.quotaGB) || 0, onLimit: l.onLimit || 'overwrite',
      })),
      mode: c.source ? 'rtsp' : 'xiaomi',
    };
  } else {
    camDraft = camNewDraft();
    if (cameraState.cameras.length >= CAM_MAX_CAMERAS) { toast('最多添加 ' + CAM_MAX_CAMERAS + ' 台摄像头', true); return; }
  }
  const bd = document.getElementById('camBackdrop');
  if (!bd) return;
  bd.hidden = false;
  bd.innerHTML = camDrawerHtml();
  bd.classList.add('open');
  camRenderLensBoxes();
  if (!camCanEdit()) {
    bd.querySelectorAll('input,select').forEach((el) => { el.disabled = true; });
    ['camSave', 'camCancel', 'camLensAdd', 'camDelete'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.add('hidden');
    });
    bd.querySelectorAll('[data-lens-del]').forEach((el) => el.classList.add('hidden'));
    const hint = document.getElementById('camProbeHint');
    if (hint) hint.textContent = CAM_READONLY_TIP;
  }
  const first = bd.querySelector('input,select,button');
  if (first) first.focus();
  if (camCanEdit() && !camEditingId && camDraft.mode === 'xiaomi') {
    if (!camXiaomi.loaded) camLoadXiaomi(camDraft.accountId || '').then(() => camRefreshXiaomiSelects());
    else camRefreshXiaomiSelects();
  }
}

function camLensBoxHtml(l, i, total) {
  const multi = total > 1;
  const fallback = i === 0 ? '主摄' : (i === 1 ? '广角' : '镜头' + (i + 1));
  const del = multi && i > 0
    ? '<button class="ghost cam-lens-del" type="button" data-lens-del="' + i + '">移除</button>' : '';
  const curQ = l.quality || '';
  const curD = Number(l.days) || 0;
  const qOpts = '<option value=""' + (curQ ? '' : ' selected') + '>跟随全局（' + esc(camQualityLabel(cameraState.quality)) + '）</option>' +
    (cameraState.qualities || []).map((q) => '<option value="' + esc(q.key) + '"' + (q.key === curQ ? ' selected' : '') + '>' + esc(q.label) + '</option>').join('');
  const dOpts = '<option value=""' + (curD ? '' : ' selected') + '>跟随全局（' + esc(cameraState.days) + ' 天）</option>' +
    (cameraState.dayOptions || []).map((d) => '<option value="' + d + '"' + (d === curD ? ' selected' : '') + '>' + d + ' 天</option>').join('');
  const onLimit = l.onLimit === 'stop' ? 'stop' : 'overwrite';
  return '<div class="cam-lens-box' + (l.enabled === false ? ' is-off' : '') + '" data-lens-box="' + i + '">' +
    '<div class="cam-lens-head"><b>镜头 ' + (i + 1) + '</b>' +
      '<span class="cam-tag">' + (i === 0 ? '主摄' : '副摄') + '</span>' +
      '<label class="switch cam-lens-on"><input type="checkbox" data-lens-enabled="' + i + '"' + (l.enabled !== false ? ' checked' : '') + '><span></span><b class="cam-lens-state">' + (l.enabled !== false ? '启用' : '停用') + '</b></label>' +
      del + '</div>' +
    '<div class="cam-fields">' +
      '<label>镜头名称<input type="text" data-lens-name="' + i + '" maxlength="30" value="' + esc(l.name || '') + '" placeholder="' + fallback + '"></label>' +
      '<label>通道号（可留空）<input type="text" data-lens-channel="' + i + '" maxlength="8" value="' + esc(l.channel || '') + '" placeholder="' + (i === 0 ? '0' : String(i)) + '"></label>' +
    '</div>' +
    '<div class="cam-fields">' +
      '<label>清晰度<select data-lens-quality="' + i + '">' + qOpts + '</select></label>' +
      '<label>循环天数<select data-lens-days="' + i + '">' + dOpts + '</select></label>' +
      '<label>占用上限（GB，可留空）<input type="number" min="1" step="1" data-lens-quota="' + i + '" value="' + esc(l.quotaGB ? String(l.quotaGB) : '') + '" placeholder="不设上限"></label>' +
      '<label>达到上限<select data-lens-onlimit="' + i + '">' +
        '<option value="overwrite"' + (onLimit === 'overwrite' ? ' selected' : '') + '>覆盖最早录像</option>' +
        '<option value="stop"' + (onLimit === 'stop' ? ' selected' : '') + '>停止录像</option>' +
      '</select></label>' +
    '</div></div>';
}

function camDrawerHtml() {
  const c = camDraft;
  const editing = !!camEditingId;
  const accts = camXiaomiAccounts();
  const acctOpts = accts.length
    ? accts.map((a) => '<option value="' + esc(a.userId) + '">尾号 ' + esc(a.tail || String(a.userId).slice(-4)) + '</option>').join('')
    : '<option value="">没有已登录的小米账号</option>';
  const curQ = c.quality || '';
  const curD = Number(c.days) || 0;
  const qOpts = '<option value=""' + (curQ ? '' : ' selected') + '>跟随全局（' + esc(camQualityLabel(cameraState.quality)) + '）</option>' +
    (cameraState.qualities || []).map((q) => '<option value="' + esc(q.key) + '"' + (q.key === curQ ? ' selected' : '') + '>' + esc(q.label) + '</option>').join('');
  const dOpts = '<option value=""' + (curD ? '' : ' selected') + '>跟随全局（' + esc(cameraState.days) + ' 天）</option>' +
    (cameraState.dayOptions || []).map((d) => '<option value="' + d + '"' + (d === curD ? ' selected' : '') + '>' + d + ' 天</option>').join('');
  const info = editing
    ? '<p class="note">' + esc((c.accountId ? '小米账号尾号 ' + String(c.accountId).slice(-4) + ' · ' : '') +
        (c.homeName ? c.homeName + ' · ' : '') + (c.mac ? 'MAC ' + c.mac + ' · ' : '') +
        (c.did ? 'did ' + c.did : '手动 RTSP')) + '</p>'
    : '';
  const pickers = editing ? info :
    '<div class="cam-fields">' +
      '<label>来源<select id="camMode">' +
        '<option value="xiaomi">小米账号摄像头</option>' +
        '<option value="rtsp">手动 RTSP</option>' +
      '</select></label>' +
    '</div>' +
    '<div id="camXiaomiFields">' +
      '<div class="cam-fields">' +
        '<label>小米账号<select id="camAccount">' + acctOpts + '</select></label>' +
        '<label>家庭<select id="camHome"><option value="">—</option></select></label>' +
        '<label class="cam-grow">摄像头<select id="camDevice"><option value="">—</option></select></label>' +
      '</div>' +
      '<p class="note" id="camXiaomiHint"></p>' +
      '<p class="note" id="camProbeHint"></p>' +
    '</div>' +
    '<div id="camRtspFields" hidden>' +
      '<div class="cam-fields">' +
        '<label class="cam-grow">视频源<input id="camSource" type="text" maxlength="512" placeholder="rtsp://用户名:密码@IP:554/stream1" autocomplete="off" spellcheck="false"></label>' +
      '</div>' +
      '<p class="note">手动 RTSP 摄像头没有摄像头 ID，目录名用自动生成的编号（如 cam-1）。</p>' +
    '</div>';
  return '<div class="bkp-drawer cam-drawer" role="dialog" aria-modal="true" aria-labelledby="camDrawerTitle">' +
    '<header class="bkp-drawer-head">' +
      '<div><h3 id="camDrawerTitle">' + (editing ? esc(c.name) : '添加摄像头') + '</h3>' +
        '<span class="hint">配置保存后由后台子服务拉流录制</span></div>' +
      '<button class="ghost" id="camDrawerClose" type="button">关闭</button>' +
    '</header>' +
    '<div class="bkp-drawer-body">' +
      pickers +
      '<div class="cam-fields cam-drawer-fields">' +
        '<label class="cam-grow">摄像头名称<input type="text" id="camName" maxlength="30" value="' + esc(c.name) + '" autocomplete="off"></label>' +
      '</div>' +
      '<div class="switch-line">' +
        '<label class="switch"><input type="checkbox" id="camEnable"' + (c.enabled ? ' checked' : '') + '><span></span><b id="camEnableLabel">' + (c.enabled ? '已启用' : '已停用') + '</b></label>' +
        '<span class="switch-tip">停用后这台摄像头不拉流、不录像</span>' +
      '</div>' +
      '<div class="cam-lens-bar">' +
        '<span class="cam-hint-inline" id="camLensCount"></span>' +
        '<button class="ghost" id="camLensAdd" type="button">+ 添加镜头</button>' +
      '</div>' +
      '<div id="camLensBoxes">' + camDraft.lenses.map((l, i) => camLensBoxHtml(l, i, camDraft.lenses.length)).join('') + '</div>' +
      '<h4 class="cam-sub-h">清晰度与保留<span class="cam-hint-inline">不填就跟随全局设置</span></h4>' +
      '<div class="cam-fields">' +
        '<label>清晰度<select id="camDrawerQuality">' + qOpts + '</select></label>' +
        '<label>循环天数<select id="camDrawerDays">' + dOpts + '</select></label>' +
      '</div>' +
      '<p class="note">清晰度高于摄像头能力时，按摄像头最高清晰度获取（不会放大画面）。</p>' +
      '<div class="cam-drawer-foot"><div class="actions">' +
        '<button id="camSave" class="primary" type="button">保存</button>' +
        '<button id="camCancel" class="ghost" type="button">取消</button>' +
        (editing ? '<button id="camDelete" class="danger" type="button">删除摄像头</button>' : '') +
        '<span class="hint">保存后立即生效</span></div></div>' +
    '</div></div>';
}

function camRefreshXiaomiSelects() {
  const acctSel = document.getElementById('camAccount');
  const homeSel = document.getElementById('camHome');
  const devSel = document.getElementById('camDevice');
  const hint = document.getElementById('camXiaomiHint');
  if (!acctSel || !homeSel || !devSel) return;
  const accts = camXiaomiAccounts();
  if (!accts.length) {
    if (hint) hint.textContent = '还没有已登录的小米账号：请先在「设置」里扫码登录小米账号。';
    return;
  }
  acctSel.value = camDraft.accountId || accts[0].userId;
  camDraft.accountId = acctSel.value;
  const homes = camXiaomi.homes || [];
  homeSel.innerHTML = homes.length
    ? '<option value="">请选择家庭</option>' + homes.map((h) => '<option value="' + esc(h.home_id || h.home_name) + '">' + esc(h.home_name) + '（' + h.cameras.length + '）</option>').join('')
    : '<option value="">' + (camXiaomi.error ? '加载失败' : '没有家庭') + '</option>';
  let chosenHome = homes.find((h) => (h.home_id || h.home_name) === camDraft.homeId);
  if (!chosenHome && homes.length) chosenHome = homes[0];
  homeSel.value = chosenHome ? (chosenHome.home_id || chosenHome.home_name) : '';
  camDraft.homeId = homeSel.value || '';
  const devs = chosenHome ? chosenHome.cameras : [];
  devSel.innerHTML = devs.length
    ? devs.map((dv) => '<option value="' + esc(dv.did) + '">' + esc(dv.name) + (dv.room_name ? ' · ' + esc(dv.room_name) : '') + '</option>').join('')
    : '<option value="">' + (chosenHome ? '该家庭没有摄像头' : '先选家庭') + '</option>';
  if (devs.length) {
    const cur = devs.find((dv) => dv.did === camDraft.did) || devs[0];
    devSel.value = cur.did;
    camApplyDevice(cur);
  }
  if (hint) hint.textContent = camXiaomi.error ? camXiaomi.error : '';
}

function camApplyDevice(dv) {
  if (!dv) return;
  camDraft.did = dv.did;
  camDraft.mac = dv.mac || '';
  camDraft.model = dv.model || '';
  camDraft.ip = dv.ip || '';
  camDraft.accountId = dv.accountId || camDraft.accountId;
  camDraft.region = dv.region || 'cn';
  camDraft.homeId = dv.home_id || '';
  camDraft.homeName = dv.home_name || '';
  camDraft.roomName = dv.room_name || '';
  const nameEl = document.getElementById('camName');
  if (nameEl && !nameEl.value.trim()) nameEl.value = dv.name || '';
  if (camDraft.name === '') camDraft.name = dv.name || '';
  camProbe(dv);
}

/* 自动识别镜头数量与镜头名（探测实际视频流，失败则退回一个镜头） */
function camLensCountLabel(n) {
  return ({ 1: '单摄', 2: '双摄', 3: '三摄', 4: '四摄' }[n] || (n + ' 摄'));
}

async function camProbe(raw) {
  const hint = document.getElementById('camProbeHint');
  if (hint) hint.textContent = '正在识别镜头（需要几秒）…';
  try {
    const d = await camApi('/api/camera/probe', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ camera: raw }),
    });
    if (!camDraft) return;
    if (!d.ok) {
      if (hint) hint.textContent = '未能自动识别（' + (d.error || '探测失败') + '），先按一个镜头保存，可手动添加镜头';
      return;
    }
    let got = (d.lenses || []).slice(0, CAM_MAX_LENSES).map((l, i) => {
      const obj = typeof l === 'string' ? { name: l } : (l || {});
      return {
        name: obj.name || (i === 0 ? '主摄' : '镜头' + (i + 1)),
        channel: obj.channel || (i === 0 ? '' : String(i)),
        enabled: true, quality: '', days: 0, quotaGB: 0, onLimit: 'overwrite',
      };
    });
    // 手动 RTSP 只支持单镜头
    if (camDraft.mode === 'rtsp') got = got.slice(0, 1);
    camDraft.lenses = got.length ? got : [{ name: '主摄', channel: '', enabled: true, quality: '', days: 0, quotaGB: 0, onLimit: 'overwrite' }];
    camDraft.dual = camDraft.lenses.length > 1;
    camRenderLensBoxes();
    if (hint) hint.textContent = '已识别：' + camLensCountLabel(camDraft.lenses.length) + ' · ' +
      camDraft.lenses.map((l) => l.name).join(' / ');
  } catch (e) {
    if (hint) hint.textContent = '识别失败：' + e.message;
  }
}

function camRenderLensBoxes() {
  if (!camDraft) return;
  const n = camDraft.lenses.length;
  camDraft.dual = n > 1;
  const boxes = document.getElementById('camLensBoxes');
  if (boxes) boxes.innerHTML = camDraft.lenses.map((l, i) => camLensBoxHtml(l, i, n)).join('');
  const cnt = document.getElementById('camLensCount');
  if (cnt) {
    cnt.textContent = '共 ' + n + ' 个镜头' + (n > 1 ? '（存储路径会多一层镜头名）' : '（单镜头，路径不带镜头名）');
  }
  const add = document.getElementById('camLensAdd');
  if (add) {
    const rtsp = camDraft.mode === 'rtsp';
    add.disabled = n >= CAM_MAX_LENSES || rtsp;
    add.title = rtsp ? '手动 RTSP 只支持单镜头' : (n >= CAM_MAX_LENSES ? '最多 ' + CAM_MAX_LENSES + ' 个镜头' : '');
  }
}

function camReadDraftFields() {
  if (!camDraft) return;
  const name = document.getElementById('camName');
  if (name) camDraft.name = name.value.trim();
  const en = document.getElementById('camEnable');
  if (en) camDraft.enabled = en.checked;
  const q = document.getElementById('camDrawerQuality');
  if (q) camDraft.quality = q.value;
  const d = document.getElementById('camDrawerDays');
  if (d) camDraft.days = Number(d.value) || 0;
  const src = document.getElementById('camSource');
  if (src) camDraft.source = src.value.trim();
  const mode = document.getElementById('camMode');
  if (mode) camDraft.mode = mode.value;
  const boxes = document.getElementById('camLensBoxes');
  if (boxes) {
    boxes.querySelectorAll('[data-lens-name]').forEach((el) => {
      const i = Number(el.dataset.lensName);
      if (camDraft.lenses[i]) camDraft.lenses[i].name = el.value.trim();
    });
    boxes.querySelectorAll('[data-lens-channel]').forEach((el) => {
      const i = Number(el.dataset.lensChannel);
      if (camDraft.lenses[i]) camDraft.lenses[i].channel = el.value.trim();
    });
    boxes.querySelectorAll('[data-lens-enabled]').forEach((el) => {
      const i = Number(el.dataset.lensEnabled);
      if (camDraft.lenses[i]) camDraft.lenses[i].enabled = el.checked;
    });
    boxes.querySelectorAll('[data-lens-quality]').forEach((el) => {
      const i = Number(el.dataset.lensQuality);
      if (camDraft.lenses[i]) camDraft.lenses[i].quality = el.value;
    });
    boxes.querySelectorAll('[data-lens-days]').forEach((el) => {
      const i = Number(el.dataset.lensDays);
      if (camDraft.lenses[i]) camDraft.lenses[i].days = Number(el.value) || 0;
    });
    boxes.querySelectorAll('[data-lens-quota]').forEach((el) => {
      const i = Number(el.dataset.lensQuota);
      if (camDraft.lenses[i]) camDraft.lenses[i].quotaGB = Number(el.value) || 0;
    });
    boxes.querySelectorAll('[data-lens-onlimit]').forEach((el) => {
      const i = Number(el.dataset.lensOnlimit);
      if (camDraft.lenses[i]) camDraft.lenses[i].onLimit = el.value === 'stop' ? 'stop' : 'overwrite';
    });
  }
}

async function camSaveDraft() {
  if (!camCanEdit()) { toast(CAM_READONLY_TIP, true); return; }
  if (!camDraft || camSaving) return;
  camReadDraftFields();
  const c = camDraft;
  if (!c.name) { toast('请填写摄像头名称', true); const el = document.getElementById('camName'); if (el) el.focus(); return; }
  const lenses = c.lenses.slice(0, CAM_MAX_LENSES).map((l, i) => ({
    name: (l.name || '').trim() || (i === 0 ? '主摄' : '镜头' + (i + 1)),
    channel: (l.channel || '').trim(),
    enabled: l.enabled !== false,
    quality: l.quality || '',
    days: Number(l.days) || 0,
    quotaGB: Number(l.quotaGB) || 0,
    onLimit: l.onLimit === 'stop' ? 'stop' : 'overwrite',
  }));
  const payload = {
    id: c.id || undefined,
    name: c.name,
    did: c.did || '',
    mac: c.mac || '',
    model: c.model || '',
    ip: c.ip || '',
    accountId: c.accountId || '',
    region: c.region || 'cn',
    homeId: c.homeId || '',
    homeName: c.homeName || '',
    roomName: c.roomName || '',
    source: c.mode === 'rtsp' ? (c.source || '') : '',
    enabled: !!c.enabled,
    dual: lenses.length > 1,
    quality: c.quality || '',
    days: Number(c.days) || 0,
    lenses,
  };
  camSaving = true;
  try {
    const d = await camApi('/api/camera/camera', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ camera: payload }),
    });
    if (!d.ok) { toast(d.error || '保存失败', true); return; }
    camApply(d);
    camCloseDrawer(true);
    camRender();
    toast(d.added ? '已添加「' + payload.name + '」' : '已保存');
  } catch (e) {
    toast('保存失败：' + e.message, true);
  } finally {
    camSaving = false;
  }
}

async function camDeleteCurrent() {
  if (!camCanEdit()) { toast(CAM_READONLY_TIP, true); return; }
  const id = camEditingId;
  if (!id) return;
  const c = cameraState.cameras.find((x) => x.id === id);
  const ok = await uiConfirm({
    title: '删除摄像头',
    body: '删除「' + (c ? c.name : id) + '」的监控配置？已录下的文件不会被删除。',
    ok: '删除', danger: true,
  });
  if (!ok) return;
  camSaving = true;
  try {
    const d = await camApi('/api/camera/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id }),
    });
    if (!d.ok) { toast(d.error || '删除失败', true); return; }
    camApply(d);
    camCloseDrawer(true);
    camRender();
    toast('已删除');
  } catch (e) {
    toast('删除失败：' + e.message, true);
  } finally {
    camSaving = false;
  }
}

function camCloseDrawer(restoreFocus) {
  const bd = document.getElementById('camBackdrop');
  if (!bd) return;
  bd.hidden = true;
  bd.classList.remove('open');
  bd.innerHTML = '';
  camDraft = null;
  camEditingId = '';
  if (restoreFocus && camLastFocus && typeof camLastFocus.focus === 'function') {
    try { camLastFocus.focus(); } catch (e) { /* ignore */ }
  }
}

/* ── 录像列表 / 播放 ─────────────────────────────────────────────────── */
async function camLoadRecordings(force) {
  const box = document.getElementById('camRecList');
  const hint = document.getElementById('camRecHint');
  if (!box) return;
  const player = document.getElementById('camRecPlayer');
  // 正在播放时不自动刷新列表，免得打断播放
  if (!force && player && !player.hidden) return;
  const keepScroll = box.scrollTop;
  try {
    const d = await camApi('/api/camera/recordings');
    const items = d.items || [];
    if (hint) hint.textContent = items.length ? (items.length + ' 个文件') : '还没有录像';
    box.innerHTML = items.length
      ? items.map((it) => '<div class="cam-rec-row">' +
          '<span class="cam-rec-name">' + esc(it.cameraName || it.camera) + ' · ' + esc(it.lensName || it.lens) + ' · ' + esc(it.name) + '</span>' +
          '<span class="cam-rec-size">' + esc(fmtSize(it.size)) + '</span>' +
          '<span class="cam-rec-time">' + esc(new Date(it.mtime * 1000).toLocaleString()) + '</span>' +
          '<button class="ghost cam-rec-play" type="button" data-cam="' + esc(it.camera) + '" data-lens="' + esc(it.lens) + '" data-rel="' + esc(it.path) + '">播放</button>' +
        '</div>').join('')
      : emptyState({ icon: '▶', text: '还没有录像文件', sub: '摄像头启用后，后台会分段写入录像。' });
    box.scrollTop = keepScroll;
  } catch (e) {
    if (hint) hint.textContent = '读取失败：' + e.message;
    box.innerHTML = '';
  }
}

function camPlayRecording(cam, lens, rel) {
  const player = document.getElementById('camRecPlayer');
  if (!player) return;
  const url = CAM_API_BASE + '/api/camera/file?cam=' + encodeURIComponent(cam) + '&lens=' + encodeURIComponent(lens) + '&rel=' + encodeURIComponent(rel);
  player.innerHTML = '<div class="cam-rec-head"><span>' + esc(rel) + '</span>' +
    '<button class="ghost" id="camRecClose" type="button">关闭</button></div>' +
    '<video controls autoplay playsinline preload="metadata" src="' + esc(url) + '"></video>';
  player.hidden = false;
}

/* ── 页面加载 / 轮询 ─────────────────────────────────────────────────── */
function camApplyStatus(d) {
  if (!d || !d.cameras) return;
  if (d.status) cameraState.status = d.status;
  const byCam = {};
  d.cameras.forEach((c) => { byCam[c.id] = c; });
  document.querySelectorAll('#camCards .cam-card').forEach((card) => {
    const c = byCam[card.dataset.cam];
    if (!c) return;
    const lenses = c.lenses || [];
    const rec = lenses.some((l) => l.status && l.status.recording);
    const recEl = card.querySelector('.cam-rec');
    if (recEl) {
      recEl.textContent = rec ? '录制中' : (c.enabled ? '未录制' : '已停用');
      recEl.classList.toggle('off', !rec);
    }
    card.classList.toggle('is-off', c.enabled === false);
    card.querySelectorAll('.cam-lens').forEach((row) => {
      const lid = row.dataset.lensId;
      const l = lenses.find((x) => x.id === lid);
      if (!l) return;
      const st = camLensStatusText(l);
      const sEl = row.querySelector('.cam-lens-s');
      if (sEl) { sEl.textContent = st; sEl.classList.toggle('on', st === '录制中'); }
      row.classList.toggle('off', !(c.enabled && l.enabled !== false));
    });
  });
}

async function camLoadStatus() {
  try {
    const d = await camApi('/api/camera');
    if (!d || !d.ok) return;
    camApplyStatus(d);
  } catch (e) { /* 轮询失败静默，下一轮再试 */ }
}

function loadCameraPage() {
  camLoad();
  if (camPollTimer) clearInterval(camPollTimer);
  camPollTick = 0;
  camPollTimer = setInterval(() => {
    if (!document.getElementById('camera') || !document.getElementById('camera').classList.contains('active')) return;
    if (document.hidden || camSaving) return;
    camPollTick += 1;
    camLoadStatus();               // 5 秒只刷新状态，不重建 DOM（焦点/滚动不丢）
    if (camPollTick % 6 === 0) camLoadRecordings();  // 录像列表 30 秒刷一次
  }, 5000);
}

/* ── 事件绑定 ─────────────────────────────────────────────────────────── */
(function () {
  const bd = document.getElementById('camBackdrop');
  if (!bd) return;
  bd.addEventListener('click', (e) => {
    if (e.target === bd) { camCloseDrawer(true); return; }
    if (e.target.closest && e.target.closest('#camDrawerClose, #camCancel')) { camCloseDrawer(true); return; }
    if (e.target.closest && e.target.closest('#camSave')) { camSaveDraft(); return; }
    if (e.target.closest && e.target.closest('#camDelete')) { camDeleteCurrent(); return; }
    if (e.target.closest && e.target.closest('#camLensAdd')) {
      camReadDraftFields();
      if (!camDraft || camDraft.lenses.length >= CAM_MAX_LENSES) return;
      const i = camDraft.lenses.length;
      camDraft.lenses.push({ name: i === 1 ? '广角' : '镜头' + (i + 1), channel: String(i), enabled: true, quality: '', days: 0, quotaGB: 0, onLimit: 'overwrite' });
      camRenderLensBoxes();
      return;
    }
    if (e.target.closest && e.target.closest('[data-lens-del]')) {
      camReadDraftFields();
      const i = Number(e.target.closest('[data-lens-del]').dataset.lensDel);
      if (camDraft && i > 0 && i < camDraft.lenses.length) {
        camDraft.lenses.splice(i, 1);
        camRenderLensBoxes();
      }
      return;
    }
  });
  bd.addEventListener('change', (e) => {
    const t = e.target;
    if (t.id === 'camMode') {
      camDraft.mode = t.value;
      const xf = document.getElementById('camXiaomiFields');
      const rf = document.getElementById('camRtspFields');
      if (xf) xf.hidden = t.value !== 'xiaomi';
      if (rf) rf.hidden = t.value !== 'rtsp';
      if (t.value === 'rtsp' && camDraft.lenses.length > 1) {
        camDraft.lenses = camDraft.lenses.slice(0, 1);
        camRenderLensBoxes();
      } else {
        camRenderLensBoxes();
      }
      if (t.value === 'xiaomi' && !camXiaomi.loaded) {
        camLoadXiaomi(camDraft.accountId || '').then(() => camRefreshXiaomiSelects());
      }
      return;
    }
    if (t.id === 'camAccount') {
      camReadDraftFields();
      camDraft.accountId = t.value;
      camDraft.homeId = '';
      camLoadXiaomi(camDraft.accountId).then(() => camRefreshXiaomiSelects());
      return;
    }
    if (t.id === 'camHome') {
      camDraft.homeId = t.value;
      camDraft.did = '';
      camRefreshXiaomiSelects();
      return;
    }
    if (t.id === 'camSource') {
      camReadDraftFields();
      if (camDraft && camDraft.source) camProbe({ source: camDraft.source });
      return;
    }
    if (t.id === 'camDevice') {
      const h = (camXiaomi.homes || []).find((x) => (x.home_id || x.home_name) === camDraft.homeId);
      const dv = h && h.cameras.find((x) => x.did === t.value);
      camApplyDevice(dv);
      const nameEl = document.getElementById('camName');
      if (nameEl && dv) nameEl.value = dv.name || '';
      return;
    }
    if (t.id === 'camEnable') {
      const lb = document.getElementById('camEnableLabel');
      if (lb) lb.textContent = t.checked ? '已启用' : '已停用';
      return;
    }
    if (t.id === 'camDrawerDays' || t.id === 'camDrawerQuality') { camReadDraftFields(); return; }
    if (t.dataset && (t.dataset.lensEnabled !== undefined || t.dataset.lensQuality !== undefined ||
        t.dataset.lensDays !== undefined || t.dataset.lensQuota !== undefined ||
        t.dataset.lensOnlimit !== undefined)) {
      camReadDraftFields();
      const box = t.closest ? t.closest('.cam-lens-box') : null;
      if (box && t.dataset.lensEnabled !== undefined) {
        box.classList.toggle('is-off', !t.checked);
        const st = box.querySelector('.cam-lens-state');
        if (st) st.textContent = t.checked ? '启用' : '停用';
      }
      return;
    }
  });
  bd.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); camCloseDrawer(true); }
    if (e.key === 'Tab') {
      const f = [...bd.querySelectorAll('input,select,button,textarea')].filter((el) => !el.disabled && el.offsetParent !== null);
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  });

  const cards = document.getElementById('camCards');
  if (cards) {
    cards.addEventListener('click', (e) => {
      const card = e.target.closest ? e.target.closest('.cam-card') : null;
      if (card) camOpenDrawer(card.dataset.cam, card);
    });
    cards.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
      const card = e.target.closest ? e.target.closest('.cam-card') : null;
      if (!card || !cards.contains(card)) return;
      e.preventDefault();
      camOpenDrawer(card.dataset.cam, card);
    });
  }
  const add = document.getElementById('camAdd');
  if (add) add.addEventListener('click', () => camOpenDrawer('', add));
  const reset = document.getElementById('camReset');
  if (reset) reset.addEventListener('click', () => camLoad(true));
  const pick = document.getElementById('camPickRoot');
  if (pick) pick.addEventListener('click', camPickRoot);
  const rootSave = document.getElementById('camRootSave');
  if (rootSave) rootSave.addEventListener('click', camSaveRootManual);
  const daysSel = document.getElementById('camDays');
  if (daysSel) daysSel.addEventListener('change', () => camSaveSettings({ days: Number(daysSel.value) }));
  const qSel = document.getElementById('camQuality');
  if (qSel) qSel.addEventListener('change', () => camSaveSettings({ quality: qSel.value }));
  const recReload = document.getElementById('camRecReload');
  if (recReload) recReload.addEventListener('click', () => camLoadRecordings(true));
  const recList = document.getElementById('camRecList');
  if (recList) {
    recList.addEventListener('click', (e) => {
      const b = e.target.closest ? e.target.closest('.cam-rec-play') : null;
      if (b) camPlayRecording(b.dataset.cam, b.dataset.lens, b.dataset.rel);
    });
  }
  const player = document.getElementById('camRecPlayer');
  if (player) {
    player.addEventListener('click', (e) => {
      if (e.target.closest('#camRecClose')) { player.hidden = true; player.innerHTML = ''; }
    });
  }
  if (location.hash === '#camera') setTimeout(() => { if (!camLoaded) loadCameraPage(); }, 0);
})();

window.__mhCamera = { load: loadCameraPage };
