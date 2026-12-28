/* ── 监控配置（2026-12-28）─────────────────────────────────────────────
   真实后端：配置存服务端（按 fnOS 用户），go2rtc 拉流 + ffmpeg 分段录制由
   tools/lyra-camera-agent.py 执行；本页只负责读写配置、展示状态与录像。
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

const CAM_DAYS_MIN = 1;
const CAM_DAYS_MAX = 365;
const CAM_MAX_CAMERAS = 24;
const CAM_QUOTA_MAX_GB = 1000000;
const CAM_QUALITIES = {
  'smooth': { label: '流畅', mbps: 0.5 },
  'hd':     { label: '高清', mbps: 2 },
  'ultra':  { label: '超清', mbps: 4 },
  '2k':     { label: '2K',   mbps: 4 },
  '4k':     { label: '4K',   mbps: 8 },
};
const CAM_QUALITY_KEYS = Object.keys(CAM_QUALITIES);

let cameraState = { storageRoot: '', cameras: [], xiaomiAccounts: [], status: {} };
let camDraft = null;
let camEditingId = '';
let camLastFocus = null;
let camFilter = 'all';
let camLoaded = false;
let camPollTimer = null;

/* ── 接口 ─────────────────────────────────────────────────────────────── */
async function camApi(path, opts) {
  const init = Object.assign({ credentials: 'same-origin', headers: { 'Content-Type': 'application/json' } }, opts || {});
  const res = await fetch(path, init);
  let data = null;
  try { data = await res.json(); } catch (_) { data = null; }
  if (!res.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || ('请求失败（HTTP ' + res.status + '）'));
  }
  return data || {};
}

function camApply(d) {
  if (!d) return;
  cameraState = {
    storageRoot: d.storageRoot || '',
    cameras: d.cameras || [],
    xiaomiAccounts: d.xiaomiAccounts || [],
    status: d.status || {},
  };
  camLoaded = true;
}

async function camLoad(force) {
  try {
    camApply(await camApi('/api/camera'));
    camRender();
    camRenderAccount();
    camLoadRecordings();
  } catch (e) {
    if (force) toast('读取监控配置失败：' + e.message, true);
  }
}

/* ── 估算：Mbps × 1,000,000 × 86400 ÷ 8 × 天数（bytes）；仅计启用镜头 ── */
function camLensBytes(l) {
  const q = CAM_QUALITIES[l.quality];
  if (!q || !Number.isFinite(Number(l.days))) return 0;
  return q.mbps * 1000000 * 86400 / 8 * Number(l.days);
}
function camCamBytes(c) {
  if (!c || c.enabled === false) return 0;
  return c.lenses.reduce((s, l) => s + (l.enabled ? camLensBytes(l) : 0), 0);
}
function camTotalBytes(state) {
  const st = state || cameraState;
  return (st.cameras || []).reduce((s, c) => s + camCamBytes(c), 0);
}
function camEstText(bytes) { return Number(bytes) > 0 ? '≈ ' + fmtSize(bytes) : '—'; }

/* ── 状态文案 ─────────────────────────────────────────────────────────── */
function camLensStatusText(l) {
  if (!l.enabled) return '已关闭';
  const s = l.status || {};
  if (!l.source) return '未填视频源';
  if (s.recording) return '录制中';
  if (s.stopped) return '达上限停止';
  if (s.error) return '异常';
  if (s.streamReady) return '拉流中';
  return '等待中';
}
function camLensStatusTitle(l) {
  const s = l.status || {};
  return [l.source ? '' : '没有填视频源', s.error || '', s.streamReady ? 'go2rtc 已出流' : '']
    .filter(Boolean).join('；');
}

/* ── 卡片 ─────────────────────────────────────────────────────────────── */
const CAM_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<rect x="2.5" y="6.5" width="12.5" height="11" rx="2.5"></rect><path d="M15 10.4l5.2-2.7v8.6L15 13.6z"></path><circle cx="7.2" cy="12" r="1.5"></circle></svg>';

function camCardHtml(c) {
  const dual = c.lenses.length > 1;
  const anyRec = c.lenses.some((l) => (l.status || {}).recording);
  const withSource = c.lenses.filter((l) => l.source).length;
  const lensRows = c.lenses.map((l) => {
    const live = c.enabled && l.enabled;
    const q = CAM_QUALITIES[l.quality] || CAM_QUALITIES.ultra;
    const st = camLensStatusText(l);
    const rec = (l.status || {}).recording;
    return '<span class="cam-lens' + (live ? '' : ' off') + '">' +
      '<span class="cam-lens-k">' + esc(l.name) + '</span>' +
      '<span class="cam-lens-q">' + esc(q.label) + '</span>' +
      '<span class="cam-lens-d">' + esc(l.days) + ' 天</span>' +
      '<span class="cam-lens-s' + (rec ? ' on' : '') + '" title="' + esc(camLensStatusTitle(l)) + '">' + esc(st) + '</span></span>';
  }).join('');
  const sum = c.enabled
    ? '<span class="cam-sum">合计 ' + esc(camEstText(camCamBytes(c))) + ' · 估算值</span>'
    : '<span class="cam-sum">已停用 · 不计入估算</span>';
  const typeText = dual ? '双摄' : '单摄';
  const recBadge = '<span class="cam-rec' + (anyRec ? '' : ' off') + '">' + (anyRec ? '录制中' : '未录制') + '</span>';
  return '<div class="cam-card' + (c.enabled ? '' : ' is-off') + '" role="button" tabindex="0" data-cam="' + esc(c.id) + '"' +
      ' aria-label="' + esc(c.name) + '，' + typeText + '，点开设置">' +
    '<span class="cam-thumb">' + CAM_ICON + recBadge +
      '<span class="cam-chip">' + typeText + '</span></span>' +
    '<span class="cam-body"><span class="cam-name">' + esc(c.name) + '</span>' +
      '<span class="cam-model">' + (c.enabled ? '已启用' : '已停用') + ' · 视频源 ' + withSource + '/' + c.lenses.length + '</span>' +
      '<span class="cam-lens-list">' + lensRows + '</span>' + sum + '</span></div>';
}

function camFilteredCameras() {
  if (camFilter === 'single') return cameraState.cameras.filter((c) => c.lenses.length === 1);
  if (camFilter === 'dual') return cameraState.cameras.filter((c) => c.lenses.length === 2);
  return cameraState.cameras;
}

function camRender() {
  const box = document.getElementById('camCards');
  if (!box) return;
  const all = cameraState.cameras;
  const list = camFilteredCameras();
  box.innerHTML = list.length
    ? list.map(camCardHtml).join('')
    : emptyState(all.length
        ? { icon: '◉', text: '没有匹配的摄像头', sub: '当前筛选下没有' + (camFilter === 'dual' ? '双摄' : '单摄') + '摄像头，可切到「全部」查看。' }
        : { icon: '◉', text: '还没有摄像头', sub: '点上方「+ 添加摄像头」新建一条配置；填好视频源并启用后，后台会开始拉流录制。' });
  const set = (id, txt) => { const el = document.getElementById(id); if (el) el.textContent = txt; };
  const on = all.filter((c) => c.enabled).length;
  const dual = all.filter((c) => c.lenses.length > 1).length;
  set('camCount', String(all.length));
  set('camStatCams', all.length + ' 台');
  set('camStatOn', on + ' 台');
  set('camStatDual', dual + ' 台（单摄 ' + (all.length - dual) + ' 台）');
  set('camStatEst', camEstText(camTotalBytes(cameraState)));
  const rootEl = document.getElementById('camStorageRoot');
  if (rootEl && document.activeElement !== rootEl) rootEl.value = cameraState.storageRoot || '';
  document.querySelectorAll('#camera .cam-filter [data-filter]').forEach((b) => {
    const f = b.dataset.filter;
    b.classList.toggle('active', f === camFilter);
    b.setAttribute('aria-selected', f === camFilter ? 'true' : 'false');
    const n = document.getElementById('camF' + f.charAt(0).toUpperCase() + f.slice(1));
    if (n) n.textContent = String(f === 'single' ? all.filter((c) => c.lenses.length === 1).length
      : f === 'dual' ? dual : all.length);
  });
  const st = cameraState.status || {};
  const hint = document.getElementById('camStorageHint');
  if (hint) {
    const disk = st.disk || {};
    hint.textContent = st.go2rtcRunning
      ? ('go2rtc 运行中 · 剩余 ' + fmtSize(disk.free || 0))
      : (camLoaded ? 'go2rtc 未运行（看 camera.log）' : '');
  }
}

function loadCameraPage() {
  camLoad(true);
  if (!camPollTimer) {
    camPollTimer = setInterval(() => {
      const sec = document.getElementById('camera');
      if (!sec || !sec.classList.contains('active')) return;
      if (document.querySelector('.cam-backdrop:not([hidden])')) return;
      camLoad(false);
    }, 10000);
  }
}

/* ── 抽屉：新增 / 编辑同一套表单 ───────────────────────────────────── */
function camFind(id) { return cameraState.cameras.find((c) => c.id === id); }
function camNewLens(slot) {
  return slot === 0
    ? { id: 'main', name: '镜头 1', quality: 'ultra', days: 30, path: '', enabled: true, quotaGB: 0, onLimit: 'overwrite', source: '' }
    : { id: 'wide', name: '广角', quality: '2k', days: 30, path: '', enabled: true, quotaGB: 0, onLimit: 'overwrite', source: '' };
}
function camNewDraft() {
  return { id: '', name: '新摄像头', enabled: true, dual: false, lenses: [camNewLens(0)] };
}
function camOpenDrawer(id, opener) {
  const c = id ? camFind(id) : null;
  if (id && !c) return;
  if (c) {
    camEditingId = id;
    camDraft = JSON.parse(JSON.stringify(c));
  } else {
    if (cameraState.cameras.length >= CAM_MAX_CAMERAS) { toast('最多添加 ' + CAM_MAX_CAMERAS + ' 台摄像头', true); return; }
    camEditingId = '';
    camDraft = camNewDraft();
  }
  const bd = document.getElementById('camBackdrop');
  if (!bd) return;
  camLastFocus = opener || document.activeElement;
  bd.innerHTML = camDrawerHtml();
  bd.hidden = false;
  const closeBtn = document.getElementById('camDrawerClose');
  if (closeBtn) closeBtn.focus();
}

function camDraftRootPreview() {
  const el = document.getElementById('camStorageRoot');
  const v = el && el.value ? el.value.trim() : '';
  return v || cameraState.storageRoot || '';
}

function camLensBoxHtml(l, i, count, camEnabled) {
  const on = camEnabled && l.enabled;
  const q = CAM_QUALITIES[l.quality] || CAM_QUALITIES.ultra;
  const lensKey = i === 0 ? 'main' : 'wide';
  return '<div class="cam-lens-box' + (on ? '' : ' is-off') + '" data-lens="' + lensKey + '" data-idx="' + i + '">' +
    '<div class="cam-lens-head"><b>' + esc(l.name) + '</b>' +
      '<span class="cam-tag">' + (count > 1 ? '镜头 ' + (i + 1) + ' · ' + (i === 0 ? '主摄' : '第二镜头') : '单摄') + '</span>' +
      '<label class="switch cam-lens-on"><input type="checkbox" data-field="enabled"' + (l.enabled ? ' checked' : '') +
        (camEnabled ? '' : ' disabled') + '><span></span><b class="cam-lens-state">' + (l.enabled ? '镜头已启用' : '镜头已关闭') + '</b></label>' +
    '</div>' +
    '<div class="cam-fields">' +
      '<label>镜头名称<input type="text" data-field="name" maxlength="30" value="' + esc(l.name) + '"' + (on ? '' : ' disabled') + ' autocomplete="off"></label>' +
      '<label>清晰度<select data-field="quality"' + (on ? '' : ' disabled') + '>' +
        CAM_QUALITY_KEYS.map((k) => '<option value="' + k + '"' + (k === l.quality ? ' selected' : '') + '>' + esc(CAM_QUALITIES[k].label) + '</option>').join('') +
      '</select></label>' +
      '<label>循环天数<div class="cam-days-wrap"><input type="number" data-field="days" min="' + CAM_DAYS_MIN + '" max="' + CAM_DAYS_MAX + '" step="1" value="' + esc(l.days) + '"' +
        (on ? '' : ' disabled') + ' aria-label="循环天数"><span class="cam-unit">天（' + CAM_DAYS_MIN + '–' + CAM_DAYS_MAX + '）</span></div></label>' +
      '<label class="cam-grow">存放子目录（可选）<input type="text" data-field="path" maxlength="160" value="' + esc(l.path) + '"' +
        ' placeholder="留空 = 直接存在存储根目录下" autocomplete="off" spellcheck="false"' + (on ? '' : ' disabled') + '></label>' +
    '</div>' +
    '<div class="cam-fields">' +
      '<label class="cam-grow">视频源<input type="text" data-field="source" maxlength="1024" value="' + esc(l.source || '') + '"' +
        ' placeholder="rtsp://用户名:密码@192.168.3.50:554/stream1 或 xiaomi://…" autocomplete="off" spellcheck="false"' +
        (on ? '' : ' disabled') + '></label>' +
    '</div>' +
    '<div class="cam-quota">' +
      '<label>占用上限（可选）<span class="cam-quota-in"><input type="number" data-field="quotaGB" min="1" max="' + CAM_QUOTA_MAX_GB + '" step="1" value="' + (l.quotaGB > 0 ? esc(l.quotaGB) : '') + '"' +
        ' placeholder="留空 = 不设上限" aria-label="占用上限 GB"' + (on ? '' : ' disabled') + '><span class="cam-unit">GB</span></span></label>' +
      '<label>达到上限时<select data-field="onLimit"' + (on ? '' : ' disabled') + '>' +
        '<option value="overwrite"' + (l.onLimit !== 'stop' ? ' selected' : '') + '>覆盖最早的旧录像</option>' +
        '<option value="stop"' + (l.onLimit === 'stop' ? ' selected' : '') + '>停止录像</option>' +
      '</select></label>' +
      '<span class="cam-quota-note">由后台录制子服务每 30 秒执行一次</span>' +
    '</div>' +
    '<p class="cam-est">预计占用 <b>' + (on ? esc(camEstText(camLensBytes(l))) : '—') + '</b> ' +
      '<span class="cam-est-sub">' + (on
        ? '（按 ' + esc(q.mbps) + ' Mbps、24 小时连续录像、循环 ' + esc(l.days) + ' 天估算；实际以录像码率为准）'
        : '（已关闭，不计入空间估算）') + '</span></p>' +
    '<p class="note cam-est">最终存储位置：<code class="cam-code cam-lens-full">' + esc(camFinalPath(camDraftRootPreview(), l.path)) + '</code></p>' +
  '</div>';
}

function camDrawerHtml() {
  const c = camDraft;
  const dual = c.lenses.length > 1;
  return '<div class="bkp-drawer cam-drawer" role="dialog" aria-modal="true" aria-labelledby="camDrawerTitle">' +
    '<header class="bkp-drawer-head">' +
      '<div><h3 id="camDrawerTitle">' + (camEditingId ? esc(c.name) : '添加摄像头') + '</h3>' +
        '<span class="hint">配置保存后由后台子服务拉流录制</span></div>' +
      '<button class="ghost" id="camDrawerClose" type="button">关闭</button>' +
    '</header>' +
    '<div class="bkp-drawer-body">' +
      '<div class="cam-fields cam-drawer-fields">' +
        '<label>摄像头名称<input type="text" id="camName" maxlength="30" value="' + esc(c.name) + '" autocomplete="off"></label>' +
      '</div>' +
      '<div class="switch-line">' +
        '<label class="switch"><input type="checkbox" id="camEnable"' + (c.enabled ? ' checked' : '') + '><span></span><b id="camEnableLabel">' + (c.enabled ? '已启用' : '已停用') + '</b></label>' +
        '<span class="switch-tip">停用后这台摄像头不拉流、不录像，也不计入估算</span>' +
      '</div>' +
      '<div class="switch-line">' +
        '<label class="switch"><input type="checkbox" id="camDual"' + (dual ? ' checked' : '') + '><span></span><b id="camDualLabel">' + (dual ? '双摄（两个镜头分别设置）' : '单摄') + '</b></label>' +
        '<span class="switch-tip">双摄会多出第二套镜头字段，两套清晰度 / 循环天数 / 子目录 / 视频源各自独立</span>' +
      '</div>' +
      '<h4 class="cam-sub-h">各镜头设置<span class="cam-hint-inline">' + (dual ? '主摄与第二镜头互不影响' : '单摄只用一套设置') + '</span></h4>' +
      '<div id="camLensBoxes">' + c.lenses.map((l, i) => camLensBoxHtml(l, i, c.lenses.length, c.enabled)).join('') + '</div>' +
      '<div class="cam-drawer-foot"><div class="actions">' +
        '<button id="camSave" class="primary" type="button">保存设置</button>' +
        '<button id="camCancel" class="ghost" type="button">取消</button>' +
        (camEditingId ? '<button id="camDelete" class="danger" type="button">删除摄像头</button>' : '') +
        '<span class="hint">保存后立即生效</span></div></div>' +
    '</div></div>';
}

function camRenderLensBoxes() {
  const box = document.getElementById('camLensBoxes');
  if (!box || !camDraft) return;
  box.innerHTML = camDraft.lenses.map((l, i) => camLensBoxHtml(l, i, camDraft.lenses.length, camDraft.enabled)).join('');
  camRefreshDerived();
}

/* 只更新派生文案 / 禁用态，不重建 DOM（避免输入时丢焦点） */
function camRefreshDerived() {
  if (!camDraft) return;
  const c = camDraft;
  const title = document.getElementById('camDrawerTitle');
  if (title) title.textContent = camEditingId ? c.name : '添加摄像头';
  const lab = document.getElementById('camEnableLabel');
  if (lab) lab.textContent = c.enabled ? '已启用' : '已停用';
  const dualEl = document.getElementById('camDual');
  if (dualEl) {
    const on = c.lenses.length > 1;
    dualEl.checked = on;
    const dlab = document.getElementById('camDualLabel');
    if (dlab) dlab.textContent = on ? '双摄（两个镜头分别设置）' : '单摄';
  }
  document.querySelectorAll('#camBackdrop .cam-lens-box').forEach((box) => {
    const i = Number(box.dataset.idx);
    const l = c.lenses[i];
    if (!l) return;
    const on = c.enabled && l.enabled;
    box.classList.toggle('is-off', !on);
    box.querySelectorAll('[data-field]').forEach((el) => {
      if (el.dataset.field === 'enabled') el.disabled = !c.enabled;
      else el.disabled = !on;
    });
    const st = box.querySelector('.cam-lens-state');
    if (st) st.textContent = l.enabled ? '镜头已启用' : '镜头已关闭';
    const headB = box.querySelector('.cam-lens-head > b');
    if (headB) headB.textContent = l.name;
    const q = CAM_QUALITIES[l.quality] || CAM_QUALITIES.ultra;
    const estB = box.querySelector('.cam-est b');
    const estSub = box.querySelector('.cam-est-sub');
    if (estB) estB.textContent = on ? camEstText(camLensBytes(l)) : '—';
    if (estSub) estSub.textContent = on
      ? '（按 ' + q.mbps + ' Mbps、24 小时连续录像、循环 ' + l.days + ' 天估算；实际以录像码率为准）'
      : '（已关闭，不计入空间估算）';
    const full = box.querySelector('.cam-lens-full');
    if (full) full.textContent = camFinalPath(camDraftRootPreview(), l.path);
  });
}

function camCloseDrawer(restoreFocus) {
  const bd = document.getElementById('camBackdrop');
  if (!bd || bd.hidden) return;
  bd.hidden = true;
  bd.innerHTML = '';
  camDraft = null;
  camEditingId = '';
  const back = camLastFocus;
  camLastFocus = null;
  if (restoreFocus !== false && back && back.isConnected && typeof back.focus === 'function') back.focus();
}

function camReadDraftFields() {
  if (!camDraft) return;
  const name = document.getElementById('camName');
  const en = document.getElementById('camEnable');
  if (name) camDraft.name = name.value;
  if (en) camDraft.enabled = en.checked;
  document.querySelectorAll('#camBackdrop .cam-lens-box').forEach((box) => {
    const i = Number(box.dataset.idx);
    const l = camDraft.lenses[i];
    if (!l) return;
    l.id = i === 0 ? 'main' : 'wide';
    const nm = box.querySelector('[data-field="name"]');
    const q = box.querySelector('[data-field="quality"]');
    const d = box.querySelector('[data-field="days"]');
    const p = box.querySelector('[data-field="path"]');
    const e2 = box.querySelector('[data-field="enabled"]');
    const qb = box.querySelector('[data-field="quotaGB"]');
    const ol = box.querySelector('[data-field="onLimit"]');
    const src = box.querySelector('[data-field="source"]');
    if (nm) l.name = nm.value;
    if (q && CAM_QUALITIES[q.value]) l.quality = q.value;
    if (d) { const raw = String(d.value).trim(); const n = Number(raw); l.days = (raw !== '' && Number.isInteger(n)) ? n : NaN; }
    if (p) l.path = p.value.trim();
    if (e2) l.enabled = e2.checked;
    if (qb) { const raw = String(qb.value).trim(); l.quotaGB = raw === '' ? 0 : Number(raw); }
    if (ol) l.onLimit = ol.value === 'stop' ? 'stop' : 'overwrite';
    if (src) l.source = src.value.trim();
  });
}

/* 校验 + 规范化草稿（前端先挡一遍，服务端还会再校验一次） */
function camValidateDraft() {
  const c = camDraft;
  const fail = (msg, el) => { if (el && el.focus) el.focus(); toast(msg, true); return null; };
  c.name = String(c.name || '').trim();
  if (!c.name) return fail('请填写摄像头名称', document.getElementById('camName'));
  if (c.name.length > 30) return fail('摄像头名称最长 30 个字', document.getElementById('camName'));
  if (cameraState.cameras.some((x) => x.id !== camEditingId && x.name.trim().toLowerCase() === c.name.toLowerCase()))
    return fail('已有同名摄像头「' + c.name + '」，请换个名称', document.getElementById('camName'));
  for (let i = 0; i < c.lenses.length; i++) {
    const l = c.lenses[i];
    l.name = String(l.name || '').trim();
    l.path = String(l.path || '').trim();
    l.source = String(l.source || '').trim();
    const box = document.querySelector('#camBackdrop .cam-lens-box[data-idx="' + i + '"]');
    const el = (field) => box && box.querySelector('[data-field="' + field + '"]');
    if (!l.name) return fail('请填写第 ' + (i + 1) + ' 个镜头的名称', el('name'));
    if (l.name.length > 30) return fail('第 ' + (i + 1) + ' 个镜头名称最长 30 个字', el('name'));
    if (!CAM_QUALITIES[l.quality]) return fail('第 ' + (i + 1) + ' 个镜头的清晰度不在支持列表里', el('quality'));
    if (!Number.isInteger(l.days) || l.days < CAM_DAYS_MIN || l.days > CAM_DAYS_MAX)
      return fail('循环天数要填 ' + CAM_DAYS_MIN + '–' + CAM_DAYS_MAX + ' 的整数（第 ' + (i + 1) + ' 个镜头）', el('days'));
    if (l.path && !camValidSubdir(l.path))
      return fail('第 ' + (i + 1) + ' 个镜头的存放子目录必须是存储根内的相对路径：不能以 / 开头、不能含 ..、盘符、反斜杠、编码空字符或 : * ? " < > |', el('path'));
    const qn = Number(l.quotaGB);
    if (l.quotaGB !== 0 && l.quotaGB !== '' && (!Number.isFinite(qn) || !Number.isInteger(qn) || qn < 1 || qn > CAM_QUOTA_MAX_GB))
      return fail('第 ' + (i + 1) + ' 个镜头的占用上限要填 1–' + CAM_QUOTA_MAX_GB + ' 的整数 GB，或留空不设上限', el('quotaGB'));
    l.quotaGB = l.quotaGB ? qn : 0;
    if (l.onLimit !== 'stop' && l.onLimit !== 'overwrite') l.onLimit = 'overwrite';
    if (l.source && !/^(rtsp|rtsps|rtmp|https?|xiaomi):\/\//i.test(l.source))
      return fail('第 ' + (i + 1) + ' 个镜头的视频源要以 rtsp:// rtmp:// http(s):// 或 xiaomi:// 开头', el('source'));
    if (c.lenses.length > 1 && c.lenses.some((x, j) => j < i && x.name.trim() === l.name))
      return fail('双摄的两个镜头名称不要相同，方便区分', el('name'));
    if (c.enabled && l.enabled) {
      const eff = camFinalPath(cameraState.storageRoot, l.path).toLowerCase();
      const clash = [];
      cameraState.cameras.forEach((x) => {
        if (x.id === camEditingId || !x.enabled) return;
        x.lenses.forEach((y) => { if (y.enabled && camFinalPath(cameraState.storageRoot, y.path).toLowerCase() === eff) clash.push(x.name); });
      });
      if (clash.length) return fail('子目录「' + (l.path || '（存储根目录）') + '」和「' + clash[0] + '」的镜头最终存储位置重复，请换一个', el('path'));
      if (c.lenses.some((x, j) => j !== i && x.enabled && camFinalPath(cameraState.storageRoot, x.path).toLowerCase() === eff))
        return fail('两个镜头会用同一个最终存储位置（' + eff + '），请给至少一个镜头填写不同的子目录', el('path'));
    }
  }
  c.dual = c.lenses.length > 1;
  return JSON.parse(JSON.stringify(c));
}

async function camSaveDraft() {
  if (!camDraft) return;
  camReadDraftFields();
  const ok = camValidateDraft();
  if (!ok) return;
  try {
    const payload = { camera: ok };
    if (camEditingId) payload.camera.id = camEditingId;
    const d = await camApi('/api/camera/camera', { method: 'POST', body: JSON.stringify(payload) });
    camApply(d);
    const added = !!d.added;
    camCloseDrawer(false);
    camRender();
    toast((added ? '已添加「' : '已保存「') + ok.name + '」');
  } catch (e) {
    toast(e.message, true);
  }
}

async function camDeleteCurrent() {
  const c = camDraft;
  if (!c || !camEditingId) return;
  const won = await uiConfirm({
    title: '删除摄像头',
    body: '删除「' + c.name + '」的监控配置？已录制的文件不会删除，仍留在存储目录里。',
    ok: '删除', danger: true,
  });
  if (!won) return;
  try {
    const d = await camApi('/api/camera/delete', { method: 'POST', body: JSON.stringify({ id: camEditingId }) });
    camApply(d);
    camCloseDrawer(false);
    camRender();
    toast('已删除「' + c.name + '」');
  } catch (e) {
    toast(e.message, true);
  }
}

async function camSaveRoot() {
  const el = document.getElementById('camStorageRoot');
  if (!el) return;
  const v = el.value.trim();
  if (!camValidRoot(v)) {
    el.focus();
    toast('存储根目录要填绝对路径（以 / 开头），不能含 ..、空段、反斜杠、盘符或编码空字符；示例 /vol2/1000/hyper/camera', true);
    return;
  }
  try {
    const d = await camApi('/api/camera/storage', { method: 'POST', body: JSON.stringify({ root: v }) });
    camApply(d);
    camRender();
    const notes = [];
    if (!d.exists) notes.push('目录还不存在（录制时自动创建）');
    else if (!d.writable) notes.push('目录当前不可写，请检查权限');
    toast('已保存存储根目录' + (notes.length ? '：' + notes.join('；') : ''));
  } catch (e) {
    toast(e.message, true);
  }
}

/* ── 录像列表 / 播放 ─────────────────────────────────────────────────── */
async function camLoadRecordings() {
  const box = document.getElementById('camRecList');
  const hint = document.getElementById('camRecHint');
  if (!box) return;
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
      : emptyState({ icon: '▶', text: '还没有录像文件', sub: '摄像头启用并填好视频源后，后台会分段写入录像。' });
  } catch (e) {
    if (hint) hint.textContent = '读取失败：' + e.message;
    box.innerHTML = '';
  }
}

function camPlayRecording(cam, lens, rel) {
  const player = document.getElementById('camRecPlayer');
  if (!player) return;
  const url = '/api/camera/file?cam=' + encodeURIComponent(cam) + '&lens=' + encodeURIComponent(lens) + '&rel=' + encodeURIComponent(rel);
  player.innerHTML = '<div class="cam-rec-head"><span>' + esc(rel) + '</span>' +
    '<button class="ghost" id="camRecClose" type="button">关闭</button></div>' +
    '<video controls autoplay playsinline preload="metadata" src="' + esc(url) + '"></video>';
  player.hidden = false;
}

/* ── 小米账号令牌 ─────────────────────────────────────────────────────── */
function camRenderAccount() {
  const box = document.getElementById('camAccountList');
  if (!box) return;
  const accts = cameraState.xiaomiAccounts || [];
  box.innerHTML = accts.length
    ? '已保存的账号：' + accts.map((id) => '<code class="cam-code">' + esc(id) + '</code>').join(' ')
    : '还没有保存过小米账号令牌（只有 xiaomi:// 视频源才需要）。';
}

async function camSaveAccount() {
  const el = document.getElementById('camAccountLine');
  if (!el) return;
  const line = el.value.trim();
  if (!line) { toast('请填写「账号数字ID: 令牌」', true); el.focus(); return; }
  try {
    const d = await camApi('/api/camera/account', { method: 'POST', body: JSON.stringify({ line }) });
    cameraState.xiaomiAccounts = d.accounts || [];
    el.value = '';
    camRenderAccount();
    toast('已保存小米账号令牌（不会回显）');
  } catch (e) {
    toast(e.message, true);
  }
}

/* ── 路径校验（与后端 camera_store.py 同口径）────────────────────────── */
const CAM_SEG_RE = /^[A-Za-z0-9._\-\u4e00-\u9fff]+$/;
function camSafeSegments(s) {
  if (typeof s !== 'string' || !s || s.length > 240) return null;
  if (/[\u0000-\u001f\u007f\\]/.test(s)) return null;
  if (/%00/i.test(s)) return null;
  if (s.startsWith('/') || s.endsWith('/') || s.includes('//')) return null;
  const segs = s.split('/');
  for (const seg of segs) {
    if (!seg || seg === '.' || seg === '..' || seg.includes('..')) return null;
    if (/^[A-Za-z]:/.test(seg)) return null;
    if (/[:*?"<>|]/.test(seg)) return null;
    if (!CAM_SEG_RE.test(seg)) return null;
  }
  return segs;
}
function camValidRoot(s) {
  if (typeof s !== 'string' || s.length < 2 || s.length > 240 || s !== s.trim()) return false;
  if (s[0] !== '/') return false;
  return !!camSafeSegments(s.slice(1));
}
function camValidSubdir(s) {
  if (typeof s !== 'string' || s.length === 0 || s.length > 160 || s !== s.trim()) return false;
  return !!camSafeSegments(s);
}
function camFinalPath(root, sub) {
  const r = String(root || '').replace(/\/+$/, '');
  return sub ? r + '/' + sub : r;
}

function camSetFilter(f) {
  camFilter = (f === 'single' || f === 'dual') ? f : 'all';
  camRender();
}

/* ── 事件：全部委托在 #camBackdrop，只绑一次 ───────────────────────── */
(function bindCamera() {
  const bd = document.getElementById('camBackdrop');
  if (!bd) return;

  bd.addEventListener('click', (e) => {
    if (!camDraft) return;
    if (e.target === bd) { camCloseDrawer(); return; }
    if (e.target.closest('#camDrawerClose') || e.target.closest('#camCancel')) { camCloseDrawer(); return; }
    if (e.target.closest('#camSave')) { camSaveDraft(); return; }
    if (e.target.closest('#camDelete')) { camDeleteCurrent().catch(() => {}); }
  });

  bd.addEventListener('change', (e) => {
    const t = e.target;
    if (!camDraft) return;
    if (t.id === 'camEnable') { camDraft.enabled = t.checked; camRefreshDerived(); return; }
    if (t.id === 'camDual') {
      if (t.checked) {
        if (camDraft.lenses.length < 2) {
          if (camDraft.lenses[0] && !camDraft.lenses[0].path) camDraft.lenses[0].path = 'main';
          const second = camNewLens(1);
          second.path = 'wide';
          camDraft.lenses.push(second);
        }
      } else {
        camDraft.lenses = camDraft.lenses.slice(0, 1);
      }
      camRenderLensBoxes();
      return;
    }
    const box = t.closest ? t.closest('.cam-lens-box') : null;
    if (!box) return;
    const i = Number(box.dataset.idx);
    const l = camDraft.lenses[i];
    if (!l) return;
    const f = t.dataset.field;
    if (f === 'enabled') { l.enabled = t.checked; camRefreshDerived(); return; }
    if (f === 'days') {
      const raw = String(t.value).trim();
      const n = Number(raw);
      if (raw !== '' && Number.isInteger(n)) {
        const c = Math.max(CAM_DAYS_MIN, Math.min(CAM_DAYS_MAX, n));
        l.days = c;
        t.value = String(c);
      }
      camRefreshDerived();
      return;
    }
    if (f === 'quality') { if (CAM_QUALITIES[t.value]) l.quality = t.value; camRefreshDerived(); return; }
    if (f === 'onLimit') { l.onLimit = t.value === 'stop' ? 'stop' : 'overwrite'; return; }
  });

  bd.addEventListener('input', (e) => {
    if (!camDraft) return;
    const t = e.target;
    if (t.id === 'camName') { camDraft.name = t.value; camRefreshDerived(); return; }
    const box = t.closest ? t.closest('.cam-lens-box') : null;
    if (!box) return;
    const i = Number(box.dataset.idx);
    const l = camDraft.lenses[i];
    if (!l) return;
    const f = t.dataset.field;
    if (f === 'name') { l.name = t.value; camRefreshDerived(); }
    else if (f === 'path') { l.path = t.value.trim(); camRefreshDerived(); }
    else if (f === 'days') { const raw = String(t.value).trim(); const n = Number(raw); l.days = (raw !== '' && Number.isInteger(n)) ? n : NaN; camRefreshDerived(); }
    else if (f === 'quotaGB') { const raw = String(t.value).trim(); l.quotaGB = raw === '' ? 0 : Number(raw); }
  });

  document.addEventListener('keydown', (e) => {
    if (bd.hidden || !camDraft) return;
    if (document.querySelector('.confirm-backdrop')) return;
    if (e.key === 'Escape') { camCloseDrawer(); return; }
    if (e.key !== 'Tab') return;
    const f = bd.querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])');
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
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
  const saveRoot = document.getElementById('camSaveStorage');
  if (saveRoot) saveRoot.addEventListener('click', camSaveRoot);
  const rootInput = document.getElementById('camStorageRoot');
  if (rootInput) rootInput.addEventListener('input', () => { if (camDraft) camRefreshDerived(); });
  const saveAcct = document.getElementById('camSaveAccount');
  if (saveAcct) saveAcct.addEventListener('click', camSaveAccount);
  const recReload = document.getElementById('camRecReload');
  if (recReload) recReload.addEventListener('click', camLoadRecordings);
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
      if (e.target.closest('#camRecClose')) {
        player.hidden = true;
        player.innerHTML = '';
      }
    });
  }
  document.querySelectorAll('#camera .cam-filter [data-filter]').forEach((b) => b.addEventListener('click', () => camSetFilter(b.dataset.filter)));

  // 直接带 #camera 打开时 app.js 会先于本模块执行 showPage()，这里补一次加载
  if (location.hash === '#camera') {
    setTimeout(() => { if (!camLoaded) loadCameraPage(); }, 0);
  }
})();

window.__mhCamera = { load: loadCameraPage };
