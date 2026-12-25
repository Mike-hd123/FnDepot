import Fastify, { type FastifyReply, type FastifyRequest } from 'fastify';
import cookie from '@fastify/cookie';
import fstatic from '@fastify/static';
import httpProxy from 'http-proxy';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { readFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { BlockList, isIP } from 'node:net';
import http from 'node:http';
import type { ClientRequest, IncomingMessage } from 'node:http';
import type { Socket } from 'node:net';
import {
  initStore,
  findByUsername,
  findById,
  verifyPassword,
  publicUser,
  listUsers,
  createSub,
  ensureGatewayUser,
  setDisabled,
  resetPassword,
  renameUser,
  deleteUser,
  setUserInstances,
  listInstances,
  findInstance,
  setInstanceMemLimits,
  userInstances,
  userCanAccess,
  createInstance,
  removeInstance as removeInstanceRecord,
  renameInstance,
  setInstanceIcon,
  setInstanceUsers,
  setInstanceCreateError,
  publicInstance,
  getDesktopDark,
  setDesktopDark,
  getOrphanScanDirs,
  setOrphanScanDirs,
  setInstanceDataDir,
  APP_TYPES,
  type AppType,
  type User,
  type Instance,
} from './store.js';
import {
  ensureNetwork,
  checkInstanceNetworks,
  watchInstanceNetwork,
  waitForDocker,
  recoverInterruptedRestores,
  isFromInstanceNetwork,
  dockerProxySubnets,
  inspectSelf,
  ensureRunning,
  runInstance,
  stopInstance,
  upgradeInstance,
  latestInstanceImageId,
  instanceOutdated,
  pullImage,
  pruneDanglingImages,
  pruneOldWocImages,
  remoteInstanceImageNewer,
  resolveInstanceImage,
  describeProvisionError,
  imagePullProgress,
  removeInstance as removeInstanceContainer,
  instanceRuntime,
  instanceUptimeSec,
  instanceImageVersion,
  triggerWechat,
  wechatStatus,
  instanceTarget,
  uploadToInstance,
  listInstanceFiles,
  downloadFromInstance,
  deleteInstanceFile,
  instanceLogs,
  buildDiagnostics,
  typeInInstance,
  keyInInstance,
  pasteImageInInstance,
  PASTE_IMAGE_PNG_MAX,
  instanceAcceptsLargePng,
  PASTE_IMAGE_PNG_TOO_BIG,
  readClipboardImage,
  pasteTextInInstance,
  listOrphanVolumes,
  listOrphanBindings,
  removeOrphanBinding,
  removeVolume,
  listOrphanContainers,
  removeContainerById,
  instanceMemoryMB,
  instanceHttpHealthy,
  regenInstanceMachineId,
  listVolume,
  volMkdir,
  volMove,
  volDelete,
  volUploadFile,
  volExtractArchive,
  volCheckArchive,
  safeVolPath,
  volDownloadFile,
  volBackupStream,
  volRestoreArchive,
  listBackgrounds,
  uploadBackground,
  applyBackground,
  deleteBackground,
  getBackgroundImage,
  getCurrentBackground,
  clearBackground,
  listFonts,
  uploadFont,
  deleteFont,
  applyFont,
  getAppliedFont,
  getFontFamily,
} from './docker.js';
import { createSession, getSession, destroySession, destroyUserSessions, SESSION_TTL_MS } from './sessions.js';
import {
  parseHost,
  parseAllowedHosts,
  isRequestHostAllowed,
  isLoopbackHost,
} from './host-guard.js';
import { trimApiAvailable, getSharedAccessibleFolders, delSharedAccessibleFolder } from './trim-api.js';
import { CURRENT_VERSION, versionInfo, ensureChecked, checkForUpdate, startUpdateChecker } from './version.js';
import { triggerSelfUpdate } from './self-update.js';
import { agentEnabled } from './agent.js';
import { GiB, MiB, readBody, receiveFile, spoolUpload, cleanSpoolDir, type Spooled } from './upload.js';
import { appendInstanceLog, readInstanceLog, appendPanelLog, readPanelLog, pruneOldLogs, filterSince, rangeToMs, DIAG_RANGES } from './logs.js';

const __dirname = dirname(fileURLToPath(import.meta.url));

const PORT = Number(process.env.PORT || 8080);
const HOST = process.env.HOST || '0.0.0.0';
const STATIC_DIR = process.env.STATIC_DIR || join(__dirname, '../../web/dist');
const COOKIE = 'woc_sess';
// Public hostnames the panel will accept Host headers for, in addition to the
// always-on loopback + RFC1918 LAN allowlist. Required for HTTPS reverse-proxy
// deploys (Caddy/nginx/飞牛 内置反代) where the public hostname differs from
// the LAN IP. See .env.example.
const ALLOWED_HOSTS = parseAllowedHosts(process.env.PANEL_ALLOWED_HOSTS);

function basicAuth(inst: Instance) {
  return 'Basic ' + Buffer.from(`${inst.kasmUser}:${inst.kasmPassword}`).toString('base64');
}

initStore();
cleanSpoolDir(); // 上次异常退出时没收完 / 没处理完的上传暂存

// 方案 A 网关单入口：飞牛统一网关保留 /app/<appname> 前缀转发（不剥前缀），
// 面板路由却注册在无前缀路径（/api/*、/ 等）。这里用 rewriteUrl 把网关前缀剥掉，
// 使带前缀（经网关）和无前缀（直连/健康检查）两种请求都能命中同一套路由。
// 前缀与 ui/config 的 gatewayPrefix 一致：/app/<appname>。
const GATEWAY_PREFIX = process.env.GATEWAY_PREFIX || '/app/mike-woc';
const app = Fastify({
  logger: true,
  trustProxy: true,
  rewriteUrl: (req) => {
    const url = req.url || '/';
    if (url === GATEWAY_PREFIX) return '/';
    if (url.startsWith(GATEWAY_PREFIX + '/')) return url.slice(GATEWAY_PREFIX.length);
    return url;
  },
});

// 实例从不需要访问面板：来自实例专用网络的请求一律拒绝，被攻破的实例碰不到面板的登录与接口（见 docker.ts ensureNetwork）
app.addHook('onRequest', async (req, reply) => {
  if (isFromInstanceNetwork(req.socket.remoteAddress)) {
    reply.header('connection', 'close').code(403).send({ error: 'forbidden' });
    return reply;
  }
});

// DNS-rebinding gate: reject requests whose Host header is neither a loopback /
// RFC1918 LAN address nor in PANEL_ALLOWED_HOSTS. Runs before every route so
// /api/*, /desktop/* and static-file responses are all covered.
app.addHook('onRequest', async (req, reply) => {
  if (SOCK_PATH) return; // unix socket 直连：本机专用，无 DNS-rebinding 风险
  if (!isRequestHostAllowed(req.headers.host, req.headers['x-forwarded-host'], ALLOWED_HOSTS)) {
    // 把被拒的 Host / X-Forwarded-Host 一起回显，反代调试时可一眼看出"后端实际收到的是什么"
    // —— 决定是去白名单加这个 host，还是修反代让它透传 Host。不泄露敏感信息。
    reply.code(400).send({
      error: 'Host header not allowed',
      host: parseHost(req.headers.host) || null,
      forwardedHost: req.headers['x-forwarded-host'] || null,
      // 要加的是面板收到的 Host：反代原样转发时就是对外域名；反代把 Host 改写成 nas.lan 这类多段内部域名时是它，
      // 这时加对外域名没用（Host 是多段域名时不看 X-Forwarded-Host，见 host-guard.ts）
      hint: '反代部署请把上面 host 的值（通常就是对外域名）加入 PANEL_ALLOWED_HOSTS（.env 逗号分隔，支持 *.example.com），改完用 docker compose up -d 重建容器（不是 restart）使其生效',
    });
    return reply; // 显式终止后续生命周期（async 钩子里已 send 时的规范写法，防继续进入路由）
  }
});

await app.register(cookie);
// 文件上传走原始二进制（前端以 application/octet-stream 直传 File）。解析器不读取，把请求流原样交给路由，
// 由路由边收边处理（见 upload.ts）；注意这种解析器不受 bodyLimit 约束，各路由自己限长。
app.addContentTypeParser('application/octet-stream', (_req, payload, done) => done(null, payload));
// Heartbeat and other no-body POST routes send no Content-Type; fall through to this wildcard
// instead of being rejected with 415. Fastify's exact-match parsers above take priority.
app.addContentTypeParser('*', { parseAs: 'buffer' }, (_req, _body, done) => done(null, null));

// ---------- 鉴权辅助 ----------
function currentUser(req: FastifyRequest): User | null {
  // 方案 A 网关单入口：优先用飞牛统一网关注入的身份 Header（X-Trim-*）。
  // 已移除 8080 直连面，唯一访问路径是网关，网关转发前已校验飞牛登录态，
  // 故这些 Header 可信、不可被客户端伪造。按 NAS 身份自动建号 + 角色继承
  // （NAS 管理员→WOC admin，非→sub，见 store.ensureGatewayUser）。
  const gwName = req.headers['x-trim-username'];
  if (typeof gwName === 'string' && gwName.trim()) {
    const gwIsAdmin = req.headers['x-trim-isadmin'] === 'true';
    const u = ensureGatewayUser(gwName.trim(), gwIsAdmin);
    if (u.disabled) return null;
    return u;
  }
  // 回退：无网关 Header 时走 woc_sess cookie 会话（兼容边缘路径）
  const token = req.cookies?.[COOKIE];
  const s = getSession(token);
  if (!s) return null;
  const u = findById(s.userId);
  if (!u || u.disabled) return null;
  return u;
}

function requireAuth(req: FastifyRequest, reply: FastifyReply): User | null {
  const u = currentUser(req);
  if (!u) {
    reply.code(401).send({ error: '未登录' });
    return null;
  }
  // 会话滑动续期（见 sessions.ts）：服务端刚续过期时间的话，顺手把 cookie 的 maxAge 也刷新，
  // 浏览器侧同步续期——否则服务端会话还活着、cookie 却先过期，效果等于没续。
  const token = req.cookies?.[COOKIE];
  const s = token ? getSession(token) : null;
  if (s?.slid) {
    s.slid = false;
    reply.setCookie(COOKIE, token!, {
      httpOnly: true,
      sameSite: 'lax',
      path: '/',
      maxAge: Math.floor(SESSION_TTL_MS / 1000),
    });
  }
  return u;
}

// ---------- 上传 ----------
const UPLOAD_LIMIT_TRANSFER = 4 * GiB; // 桌面文件中转（有实例访问权限的人都能传）
const UPLOAD_LIMIT_VOL_FILE = 20 * GiB; // 数据卷里上传单个文件（管理员）
const UPLOAD_LIMIT_ARCHIVE = 100 * GiB; // 上传并解压 / 整卷恢复（管理员；先暂存到面板数据目录，受那里的剩余空间约束）

// 上传路由的响应一律带 connection: close：出错提前返回时，不必把客户端还在发的几个 GB 收完再回
function uploadRoute(reply: FastifyReply): void {
  reply.header('connection', 'close');
}
function sendUploadError(reply: FastifyReply, e: any, fallback: string) {
  const code = Number(e?.statusCode);
  return reply.code(code >= 400 && code < 600 ? code : 400).send({ error: e?.message || fallback });
}

function requireAdmin(req: FastifyRequest, reply: FastifyReply): User | null {
  const u = requireAuth(req, reply);
  if (!u) return null;
  if (u.role !== 'admin') {
    reply.code(403).send({ error: '需要管理员权限' });
    return null;
  }
  return u;
}

// ---------- 登录 / 会话 ----------
// 登录限速：NAS 面板常被直接暴露公网，无限速 = 可被无脑爆破。
// 双键计数：来源 IP+用户名（5 次/15 分钟）防单账号爆破；来源 IP（20 次/15 分钟）防换用户名轮询。
// 来源按 loginSource 判定（不用 Fastify 的 req.ip：trustProxy 开着，它取 XFF 最左段，客户端可随意伪造）。
// 成功登录清零。纯内存，重启即清。
const loginFails = new Map<string, { n: number; resetAt: number }>();

// 「来源」怎么认：直连面板时就是 socket 对端地址，不可伪造，XFF 一律不信。
// 经反代访问时对端是反代自己，按它计数会让所有外网用户共用一个计数——扫描器或某人输错几次，外网就整体
// 被锁 15 分钟，只能等或重启面板（「外网连不进去、重启容器才好」的一种可能）。
// 故对端是可信反代且带 X-Forwarded-For 时，按 XFF 最右一段计数：那是紧挨面板的反代追加的来源地址，
// 客户端伪造的只能排在它左边。另按对端地址做一道放宽的兜底（100 次 / 15 分钟），防止反代配置不当时有人
// 轮换伪造来源无限试。
// 可信反代 = 回环 + 本机 Docker 网络里的地址（宿主上的反代经网关进来，容器里的反代在某个 Docker 网络里；
// 实例专用网络除外）+ WOC_TRUSTED_PROXIES。此前是「任何私网地址」：局域网里随便一台设备都能伪造 XFF，
// 每次换个来源就绕过 20 次 / 15 分钟的限制，只剩 100 次的兜底。
const LOGIN_PROXY_BACKSTOP = 100;
const EXTRA_TRUSTED_PROXIES = (process.env.WOC_TRUSTED_PROXIES || '')
  .split(/[\s,]+/)
  .map((x) => x.trim())
  .filter(Boolean);
let trustedCache: { list: BlockList; at: number } | null = null;
async function trustedProxies(): Promise<BlockList> {
  if (trustedCache && Date.now() - trustedCache.at < 60_000) return trustedCache.list; // 网络会增减，一分钟刷新一次
  const list = new BlockList();
  for (const entry of [...(await dockerProxySubnets().catch(() => [] as string[])), ...EXTRA_TRUSTED_PROXIES]) {
    const [addr, bits] = entry.split('/');
    const type = isIP(addr) === 6 ? 'ipv6' : isIP(addr) === 4 ? 'ipv4' : null;
    if (!type) continue;
    try {
      if (bits === undefined) list.addAddress(addr, type);
      else list.addSubnet(addr, Number(bits), type);
    } catch {
      /* 写错的条目忽略 */
    }
  }
  trustedCache = { list, at: Date.now() };
  return list;
}
async function loginSource(req: FastifyRequest): Promise<{ key: string; peer: string; viaProxy: boolean }> {
  const peer = (req.raw.socket?.remoteAddress || '?').replace(/^::ffff:/, '');
  const type = isIP(peer) === 6 ? 'ipv6' : 'ipv4';
  const fromProxy = isLoopbackHost(peer) || (isIP(peer) > 0 && (await trustedProxies()).check(peer, type));
  const xff = req.headers['x-forwarded-for'];
  const hops = (Array.isArray(xff) ? xff.join(',') : xff || '').split(',').map((s) => s.trim()).filter(Boolean);
  const nearest = hops[hops.length - 1];
  if (fromProxy && nearest) return { key: nearest, peer, viaProxy: true };
  return { key: peer, peer, viaProxy: false };
}
const LOGIN_WINDOW_MS = 15 * 60 * 1000;
function loginFailCheck(key: string, max: number): boolean {
  const e = loginFails.get(key);
  if (!e || e.resetAt < Date.now()) return true;
  return e.n < max;
}
function loginFailBump(key: string): void {
  const e = loginFails.get(key);
  if (!e || e.resetAt < Date.now()) loginFails.set(key, { n: 1, resetAt: Date.now() + LOGIN_WINDOW_MS });
  else e.n++;
  // 防内存膨胀：过千条时清一次过期项
  if (loginFails.size > 1000) for (const [k, v] of loginFails) if (v.resetAt < Date.now()) loginFails.delete(k);
}
app.post('/api/auth/login', async (req, reply) => {
  const { username, password } = (req.body as any) ?? {};
  const src = await loginSource(req);
  const ip = src.viaProxy ? `${src.key}（经反代 ${src.peer}）` : src.key;
  const ipKey = `ip:${src.key}`;
  const userKey = `u:${src.key}|${String(username || '')}`;
  const peerKey = `peer:${src.peer}`;
  if (
    !loginFailCheck(ipKey, 20) ||
    !loginFailCheck(userKey, 5) ||
    (src.viaProxy && !loginFailCheck(peerKey, LOGIN_PROXY_BACKSTOP))
  ) {
    appendPanelLog('WARN', `登录限速触发：来源 ${ip} 尝试登录「${String(username || '')}」被暂时拒绝（15 分钟窗口内失败过多）`);
    return reply.code(429).send({ error: '登录失败次数过多，请 15 分钟后再试' });
  }
  const u = username ? findByUsername(username) : undefined;
  if (!u || u.disabled || !verifyPassword(u, password ?? '')) {
    loginFailBump(ipKey);
    loginFailBump(userKey);
    if (src.viaProxy) loginFailBump(peerKey);
    return reply.code(401).send({ error: '用户名或密码错误' });
  }
  loginFails.delete(ipKey);
  loginFails.delete(userKey);
  const token = createSession(u.id);
  reply.setCookie(COOKIE, token, {
    httpOnly: true,
    sameSite: 'lax',
    path: '/',
    maxAge: Math.floor(SESSION_TTL_MS / 1000), // 与服务端会话时长一致（WOC_SESSION_DAYS，默认 30 天）
  });
  return { user: publicUser(u) };
});

app.post('/api/auth/logout', async (req, reply) => {
  destroySession(req.cookies?.[COOKIE]);
  reply.clearCookie(COOKIE, { path: '/' });
  return { ok: true };
});

// 通过 NAS 登录（登录页「通过 NAS 登录」按钮用）：复用飞牛统一网关注入的可信身份 Header
// （X-Trim-Username/Isadmin，见 currentUser）确定性建面板会话并签 cookie，前端拿到即进面板。
// 与「刷新页面赌免登」不同——这里显式读 Header 建会话，退出后也能一键回到面板，不依赖缓存。
// 无 X-Trim-*（独立浏览器直连，已无此入口）时返回 401，前端提示走账号密码。
app.post('/api/auth/nas', async (req, reply) => {
  const u = currentUser(req);
  if (!u) {
    return reply.code(401).send({ error: '未检测到 NAS 登录态，请从飞牛桌面进入或在 fnOS 登录后重试' });
  }
  const token = createSession(u.id);
  reply.setCookie(COOKIE, token, {
    httpOnly: true,
    sameSite: 'lax',
    path: '/',
    maxAge: Math.floor(SESSION_TTL_MS / 1000),
  });
  return { user: publicUser(u) };
});

app.get('/api/auth/me', async (req, reply) => {
  const u = currentUser(req);
  if (!u) return reply.code(401).send({ error: '未登录' });
  return { user: publicUser(u) };
});

// ---------- 版本与更新检测 ----------
// 当前构建版本 + 缓存的「最新版」检测结果（后台每 6h 查一次 Docker Hub/GHCR）。任何登录用户可读。
app.get('/api/version', async (req, reply) => {
  if (!requireAuth(req, reply)) return;
  ensureChecked(); // 刚启动还没首检时，触发一次后台检查（不阻塞本次响应）
  return versionInfo();
});
// 立即重新检查（管理员，用于「检查更新」按钮）。
app.post('/api/admin/version/check', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return await checkForUpdate();
});

// 一键更新面板自身（管理员）：拉新镜像 → 派生 helper 容器重建 woc-panel（带健康检查 + 失败回滚）。
// 返回后面板会在十几秒内被 helper 重启，前端提示用户稍候刷新。
app.post('/api/admin/version/self-update', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  try {
    const self = await inspectSelf().catch(() => null);
    const { target } = await triggerSelfUpdate(self?.Id);
    return { ok: true, target, message: '已开始更新：面板将在十几秒内重启为新版本，请稍候刷新页面' };
  } catch (e: any) {
    appendPanelLog('ERROR', `面板自更新失败：${e?.message || e}`);
    return reply.code(500).send({ error: '更新失败：' + (e?.message || e) });
  }
});

// ---------- 实例桌面深色（与面板主题统一的那个开关）----------
// 读取当前实例深色状态（任何登录用户可读，用于前端同步主题开关与实例的一致性）。
app.get('/api/desktop-theme', async (req, reply) => {
  if (!requireAuth(req, reply)) return;
  return { dark: getDesktopDark() };
});
// 设置实例深色（管理员）。面板顶栏主题开关切到 深/浅 时调用：持久化即可。它作为浏览器(Chromium)实例
// 启动时的明暗（经 envList → WOC_DARK 下发，autostart 据此加 --force-dark-mode），故**重启实例后生效**，
// 不做在线切换（极简容器内无稳定的桌面 portal，微信也不跟随，详见 docker/autostart 注释）。
app.post('/api/admin/desktop-theme', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const dark = !!(req.body as any)?.dark;
  setDesktopDark(dark);
  appendPanelLog('INFO', `实例深色设为 ${dark ? '深色' : '浅色'}（浏览器实例重启后生效）`);
  return { ok: true, dark };
});

// ---------- 自助改密 ----------
app.post('/api/account/password', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const { oldPassword, newPassword } = (req.body as any) ?? {};
  if (!verifyPassword(u, oldPassword ?? '')) return reply.code(400).send({ error: '原密码错误' });
  if (!newPassword || String(newPassword).length < 6) return reply.code(400).send({ error: '新密码至少 6 位' });
  resetPassword(u.id, newPassword);
  // 改密码多半是怀疑泄露：其他设备上已登录的会话一并作废（会话滑动续期，不踢掉的话一直用着就永不过期），当前这个保留
  destroyUserSessions(u.id, req.cookies?.[COOKIE]);
  return { ok: true };
});

// ---------- 管理员：子账号管理 ----------
app.get('/api/admin/users', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return { users: listUsers() };
});

app.post('/api/admin/users', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { username, password } = (req.body as any) ?? {};
  if (!username || !/^[a-zA-Z0-9_]{3,20}$/.test(username)) {
    return reply.code(400).send({ error: '用户名为 3-20 位字母、数字或下划线' });
  }
  if (!password || String(password).length < 6) return reply.code(400).send({ error: '密码至少 6 位' });
  const allowedInstances = Array.isArray((req.body as any)?.allowedInstances) ? (req.body as any).allowedInstances : [];
  try {
    return { user: createSub(username, password, allowedInstances) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// 账户侧：设置某账户可访问的实例
app.post('/api/admin/users/:id/instances', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const instanceIds = Array.isArray((req.body as any)?.instanceIds) ? (req.body as any).instanceIds : [];
  try {
    return { user: setUserInstances(id, instanceIds) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

app.post('/api/admin/users/:id/disable', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { disabled } = (req.body as any) ?? {};
  const id = (req.params as any).id;
  try {
    const user = setDisabled(id, !!disabled);
    if (disabled) destroyUserSessions(id);
    return { user };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

app.post('/api/admin/users/:id/reset', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { newPassword } = (req.body as any) ?? {};
  const id = (req.params as any).id;
  if (!newPassword || String(newPassword).length < 6) return reply.code(400).send({ error: '密码至少 6 位' });
  try {
    const user = resetPassword(id, newPassword);
    destroyUserSessions(id);
    return { user };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// 改用户名（登录名）。会话以 userId 为准，改名后保持登录、下次用新名登录即可。
app.post('/api/admin/users/:id/rename', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { username } = (req.body as any) ?? {};
  const id = (req.params as any).id;
  if (!username || !/^[a-zA-Z0-9_]{3,20}$/.test(username)) {
    return reply.code(400).send({ error: '用户名为 3-20 位字母、数字或下划线' });
  }
  try {
    return { user: renameUser(id, username) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

app.delete('/api/admin/users/:id', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  try {
    deleteUser(id);
    destroyUserSessions(id);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// ---------- 微信实例管理 ----------
// 列出当前用户可见实例（含运行态 + 微信安装状态）
app.get('/api/instances', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const visible = userInstances(u);
  const out = await Promise.all(
    visible.map(async (inst) => {
      const [runtime, wx, imageVersion] = await Promise.all([
        instanceRuntime(inst),
        wechatStatus(inst),
        instanceImageVersion(inst), // 实例镜像版本（CI label；自构建为短 id）——让用户能自查"到底跑的哪版"
      ]);
      // 只下发 publicInstance：此前直接展开整条记录，连 kasm 凭据（store 里注明「永不下发前端」）和创建失败的原始报错也带给了浏览器
      const provision = provisionView(inst, runtime, u.role === 'admin');
      return { ...publicInstance(inst), runtime, wechat: wx, imageVersion, ...(provision ? { provision } : {}) };
    }),
  );
  return { instances: out };
});

// ---------- 创建实例（后台进行，#129） ----------
// 创建要先确保实例镜像在本地：没有就拉（1~2GB，受限网络下几分钟，卡住时要等到停滞超时）。此前创建接口同步等全程：
// 反代 ~60s 就掐断，前端报个莫名其妙的错；期间卡片只显示「未创建」，实例日志只有「实例创建」加一个 404，
// 失败原因只进了面板全局日志，用户无从下手（#129）。现在按 R4：登记后立即返回，后台建容器；
// 卡片经 provision 字段显示「创建中（拉取镜像 已下载 N MB）」，失败则显示原因、怎么办和「重试创建」，原因同时写进该实例的持久日志。
const provisioning = new Map<string, number>(); // 实例 id → 本次创建开始时间
const PENDING_CREATE = {
  summary: '上次创建没有完成（创建途中面板重启了）',
  advice: '点卡片上的「重试创建」即可，数据不受影响。',
};
function startProvision(inst: Instance, what: '创建' | '重试创建'): void {
  if (provisioning.has(inst.id)) return; // 已在创建中：重复点击不再叠一次
  provisioning.set(inst.id, Date.now());
  // 先落一个「未完成」占位：面板若在创建途中重启，重启后卡片能说清这次创建没完成，启动时也不会自动重拉镜像拖住面板
  setInstanceCreateError(inst.id, PENDING_CREATE);
  appendInstanceLog(inst.id, `开始${what}容器（本地没有实例镜像时会先拉取，首次可能要几分钟）`);
  void (async () => {
    try {
      await runInstance(inst);
      setInstanceCreateError(inst.id, null);
      appendPanelLog('INFO', `${what}实例「${inst.name}」(id=${inst.id}) 成功`);
    } catch (e: any) {
      const d = describeProvisionError(e);
      setInstanceCreateError(inst.id, d);
      appendInstanceLog(inst.id, `${what}失败：${d.summary}\n  怎么办：${d.advice}\n  原始错误：${d.raw}`);
      appendPanelLog('ERROR', `${what}实例「${inst.name}」(id=${inst.id}) 失败：${d.summary}：${d.raw}`);
    } finally {
      provisioning.delete(inst.id);
    }
  })();
}
function provisionView(inst: Instance, runtime: string, admin: boolean) {
  const since = provisioning.get(inst.id);
  if (since) {
    const pull = imagePullProgress(); // 拉取是全局的一份：创建期间有拉取在跑，就是这次创建在等它
    return pull
      ? { state: 'creating' as const, since, step: 'pulling' as const, downloadedMB: pull.downloadedMB, totalMB: pull.totalMB }
      : { state: 'creating' as const, since, step: 'container' as const };
  }
  // 容器其实在（比如创建途中面板重启、但容器已经建好）就不算失败
  if (!inst.createError || runtime !== 'missing') return null;
  // 原因里可能带镜像源地址、宿主路径等部署细节：只给管理员看，子账号只知道「创建失败、请联系管理员」
  return { state: 'failed' as const, at: inst.createErrorAt, ...(admin ? { error: inst.createError, hint: inst.createErrorHint } : {}) };
}

// 用户自助「卡死自愈」：当客户端检测到 VNC 多次干净重连仍连不上（多半是实例 KasmVNC 的 ws 接收器卡死——
// nginx 仍能serve 静态页让 noVNC 显示"正在连接"，但新 ws 永远 accept 不了，刷新/重启面板都无效、只能重启容器），
// 客户端调用本接口重启该实例（数据卷保留，约十几秒恢复）。需对该实例有访问权；每实例 3 分钟限一次防重启风暴。
const lastHealAt = new Map<string, number>();
app.post('/api/instances/:id/heal', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const now = Date.now();
  if (now - (lastHealAt.get(id) || 0) < 180000) {
    return { ok: true, restarted: false, message: '近期已尝试恢复，请稍候重连' };
  }
  lastHealAt.set(id, now);
  appendPanelLog('WARN', `实例「${inst.name}」(id=${id}) 由 ${u.username} 触发卡死自愈（VNC 连不上 → 重启容器，数据保留）`);
  try {
    await runInstance(inst, { keepImage: true }); // 自愈=重启，幂等：沿用当前镜像，绝不隐式换版
    return { ok: true, restarted: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `实例「${inst.name}」(id=${id}) 卡死自愈重启失败：${e?.message || e}`);
    return reply.code(500).send({ error: '恢复失败：' + (e?.message || e) });
  }
});

// 客户端连接日志：前端把 VNC 连接态/动作回传，记进实例持久日志（[client] 前缀），与 [vnc] 服务端日志对齐排查。
app.post('/api/instances/:id/clientlog', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const msg = String((req.body as any)?.msg ?? '')
    .replace(/[\r\n]+/g, ' ')
    .slice(0, 200);
  if (msg) appendInstanceLog(id, `[client] ${msg}（${u.username}）`);
  return { ok: true };
});

// 新建实例（仅管理员）：生成凭据 + docker run + 分配访问账户
app.post('/api/admin/instances', async (req, reply) => {
  const admin = requireAdmin(req, reply);
  if (!admin) return;
  const { name, reuseVolume, appType, dataDir } = (req.body as any) ?? {};
  const allowedUserIds = Array.isArray((req.body as any)?.allowedUserIds) ? (req.body as any).allowedUserIds : [];
  // 名称可留空（自动命名为「微信 1」这类，见 store.ts）；新建弹窗的占位文字一直写着「留空自动命名」，此前却必填
  const instName = typeof name === 'string' ? name.trim() : '';
  if (instName.length > 30) return reply.code(400).send({ error: '实例名称最多 30 个字符' });
  const type: AppType = APP_TYPES.includes(appType) ? appType : 'wechat';
  // 可选「数据父目录」：非空 → 数据 bind 挂载到 <dataDir>/woc-data-<id>（绝对路径）。
  // 校验：必须是绝对路径，且不含 .. 等穿越成分，避免任意路径写入。
  let dataDirPath: string | undefined;
  if (dataDir !== undefined && dataDir !== null && String(dataDir).trim() !== '') {
    const d = String(dataDir).trim();
    if (!d.startsWith('/') || /(^|\/)\.\.(\/|$)/.test(d) || d.includes('\0')) {
      return reply.code(400).send({ error: '数据目录需为绝对路径（不含 ..）' });
    }
    dataDirPath = d;
  }
  // 复用卷：必须以 woc-data- 开头，且不能被现存实例占用。后端先校验，避免坏名穿透到 docker run。
  let reuseVolumeName: string | undefined;
  if (reuseVolume) {
    if (typeof reuseVolume !== 'string' || !/^woc-data-[0-9a-zA-Z._-]{1,64}$/.test(reuseVolume)) {
      return reply.code(400).send({ error: '复用卷名不合法' });
    }
    if (listInstances().some((i) => i.volumeName === reuseVolume)) {
      return reply.code(409).send({ error: '该数据卷已被另一个实例占用' });
    }
    reuseVolumeName = reuseVolume;
  }
  const inst = createInstance(instName, admin.id, allowedUserIds, reuseVolumeName, type, dataDirPath);
  appendPanelLog(
    'INFO',
    `创建实例「${inst.name}」(${type}, id=${inst.id}) by ${admin.username}${reuseVolumeName ? ` · 复用卷 ${reuseVolumeName}` : ''}${dataDirPath ? ` · 数据目录 ${dataDirPath}` : ''} → 开始创建容器（镜像缺失会自动拉取，首次较慢）`,
  );
  appendInstanceLog(inst.id, `实例创建（${type}）by ${admin.username}`);
  // 不再同步等容器建好、失败也不再回滚登记（#129）：后台创建，失败时卡片显示原因 + 重试，见 startProvision
  startProvision(inst, '创建');
  return { instance: publicInstance(inst), started: true };
});

// 列出"未被任何实例引用的 woc-data-* 数据卷"。删除实例时默认保留卷（聊天记录），但 panel 里
// 看不到这些孤儿卷；本接口让管理员在新建实例时复用旧卷（同微信号扫码可继承聊天记录），
// 或在不需要时彻底删除。
app.get('/api/admin/orphan-volumes', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const referenced = new Set(listInstances().map((i) => i.volumeName));
  try {
    const volumes = await listOrphanVolumes(referenced);
    return { volumes };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '读取数据卷失败' });
  }
});

// 列出"残留的 woc-wx-* 容器"：docker 里存在但 store 没登记。多为 runInstance 启动失败遗留
// 的 Created 容器，会占着 woc-data-<id> 卷名让删卷报 409。提供给管理员一键清理。
app.get('/api/admin/orphan-containers', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const known = new Set(listInstances().map((i) => i.containerName));
  try {
    const containers = await listOrphanContainers(known);
    return { containers };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '读取容器失败' });
  }
});

// 强制删除一个残留容器。仅当它不在 store 的已知容器集中（防误删正在用的实例）。
app.delete('/api/admin/orphan-containers/:idOrName', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const idOrName = (req.params as any).idOrName;
  if (!idOrName || typeof idOrName !== 'string') return reply.code(400).send({ error: '参数不合法' });
  if (listInstances().some((i) => i.containerName === idOrName)) {
    return reply.code(409).send({ error: '该容器属于现存实例，不能在此删除' });
  }
  try {
    await removeContainerById(idOrName);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '删除容器失败' });
  }
});

// 显式删除一个未使用的数据卷。被现存实例占用时拒绝（避免误删聊天记录）。
app.delete('/api/admin/orphan-volumes/:name', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const name = (req.params as any).name;
  if (!name || typeof name !== 'string' || !name.startsWith('woc-data-')) {
    return reply.code(400).send({ error: '卷名不合法' });
  }
  if (listInstances().some((i) => i.volumeName === name)) {
    return reply.code(409).send({ error: '该数据卷正被某个实例使用，不能删除' });
  }
  try {
    await removeVolume(name);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '删除数据卷失败' });
  }
});

// ---------- 孤儿 bind 数据目录（E2.5） ----------
// bind 形态下删实例永不动数据目录（防误删聊天记录），代价是目录成孤儿。本组路由把
// 孤儿目录显性化：扫描展示（docker.ts 30s 缓存）→ 向导式挂回（attach）→ 确认删除。
app.get('/api/admin/orphan-bindings', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  try {
    return { bindings: await listOrphanBindings() };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '扫描孤儿目录失败' });
  }
});

// 扫描目录设置（设置弹窗用）：GET 读、PUT 全量替换（后端规整去重）。
app.get('/api/admin/orphan-scan-dirs', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return { dirs: getOrphanScanDirs() };
});
app.put('/api/admin/orphan-scan-dirs', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const dirs = (req.body as any)?.dirs;
  if (!Array.isArray(dirs)) return reply.code(400).send({ error: 'dirs 需为字符串数组' });
  for (const d of dirs) {
    if (typeof d !== 'string' || !d.trim().startsWith('/') || d.includes('..')) {
      return reply.code(400).send({ error: `目录不合法（需绝对路径且不含 ..）：${d}` });
    }
  }
  setOrphanScanDirs(dirs.map(String));
  return { ok: true, dirs: getOrphanScanDirs() };
});

// 把孤儿 bind 目录挂给一个现存实例（向导第一步）：绑定 dataDir + volumeName 基名，
// 立即强制重扫让该目录从孤儿列表消失。数据本体零拷贝——只改实例记录指过去。
// 实例当前若有数据（bind 或命名卷），是否迁移由前端提示用户先停实例并自行确认。
app.post('/api/admin/instances/:id/attach-data', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const path = String((req.body as any)?.path ?? '').trim().replace(/\/+$/, '');
  if (!path.startsWith('/') || path.includes('..')) {
    return reply.code(400).send({ error: '目录路径不合法' });
  }
  const base = path.split('/').pop() || '';
  if (!base.startsWith('woc-data-')) {
    return reply.code(400).send({ error: '只能挂 woc-data- 前缀的数据目录' });
  }
  // 该目录不能正被别的现存实例占用
  if (listInstances().some((i) => i.id !== id && (i.volumeName === base || (i.dataDir || '').split('/').pop() === base))) {
    return reply.code(409).send({ error: '该数据目录已挂在其它实例上' });
  }
  const parentDir = path.slice(0, path.length - base.length).replace(/\/+$/, '') || '/';
  inst.volumeName = base; // bindBase() 语义：卷基名钉死为目录名（须在 persist 前改）
  try {
    setInstanceDataDir(id, parentDir);
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '绑定失败' });
  }
  await listOrphanBindings(true).catch(() => undefined); // 强制重扫刷新缓存
  appendPanelLog('INFO', `实例「${inst.name}」(id=${id}) 已绑定数据目录 ${path}`);
  return {
    ok: true,
    instance: publicInstance(inst),
    note: '已绑定。数据挂载在容器重建时生效 —— 请「重启实例」（或停止后再启动）后生效。',
  };
});

// 解除实例的数据目录绑定（回到默认 WOC_DATA_DIR 形态；不删任何数据）。
app.post('/api/admin/instances/:id/detach-data', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  setInstanceDataDir(inst.id, null);
  await listOrphanBindings(true).catch(() => undefined);
  appendPanelLog('INFO', `实例「${inst.name}」(id=${inst.id}) 已解除数据目录绑定（数据未删除）`);
  return { ok: true, instance: publicInstance(inst) };
});

// 显式删除一个孤儿 bind 目录：二次确认（name 必须与目录基名完全一致）+ 占用校验。
app.post('/api/admin/orphan-bindings/delete', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const path = String((req.body as any)?.path ?? '').trim().replace(/\/+$/, '');
  const name = String((req.body as any)?.name ?? '').trim();
  const base = path.split('/').pop() || '';
  if (!path.startsWith('/') || path.includes('..') || !base.startsWith('woc-data-')) {
    return reply.code(400).send({ error: '目录路径不合法' });
  }
  if (name !== base) {
    return reply.code(400).send({ error: '二次确认失败：输入的名称与目录名不一致' });
  }
  const baseDir = path.slice(0, path.length - base.length).replace(/\/+$/, '') || '/';
  try {
    await removeOrphanBinding(base, baseDir);
    await listOrphanBindings(true).catch(() => undefined);
    appendPanelLog('INFO', `已删除孤儿数据目录 ${path}（管理员二次确认）`);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '删除目录失败' });
  }
});

// ---------- 飞牛共享授权目录（fnOS 应用开放 API）----------
// 面板在 fnOS 桌面 iframe 内时，前端可用 @trimjs/web-app 的 pickSharedFile 让管理员
// 直接选目录授权给本应用；授权结果由系统持久化，后端经 Unix socket 查询列表作为
// 实例「数据父目录」候选。旧的手动授权（fnOS 应用设置）继续可用 —— 这里只是新增入口，
// 环境不满足（非 fnOS 宿主 / 未注入 token / 未补组）时接口降级为 available:false，不报错。
app.get('/api/admin/fnos-shared-folders', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  if (!trimApiAvailable()) {
    return { available: false, folders: [], reason: '未检测到 TRIM_API_TOKEN：请确认已通过 fnOS 应用中心启动面板（升级后需重启一次应用）' };
  }
  try {
    const folders = await getSharedAccessibleFolders();
    return { available: true, folders };
  } catch (e: any) {
    // 组权限/scope 不足时系统回 200003；此处不抛 500 打断面板，只报告原因
    appendPanelLog('WARN', `读取飞牛共享授权目录失败：${e?.message || e}`);
    return { available: false, folders: [], reason: String(e?.message || e) };
  }
});

// 取消一条共享授权（管理员）。目录内若仍有实例数据不会被删除，仅解除对应用的访问授权。
app.delete('/api/admin/fnos-shared-folders', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const p = (req.query as any)?.path;
  if (!p || typeof p !== 'string' || !p.startsWith('/') || /(^|\/)\.\.(\/|$)/.test(p)) {
    return reply.code(400).send({ error: 'path 需为绝对路径' });
  }
  if (!trimApiAvailable()) return reply.code(503).send({ error: '飞牛开放 API 不可用（缺少 TRIM_API_TOKEN）' });
  try {
    await delSharedAccessibleFolder(p);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '取消授权失败' });
  }
});

// 查/改单实例的内存安全阀（soft / hard）。前端"实例卡片 → 安全"弹窗用。
// GET 返回 per-instance 当前覆盖值 + 全局默认 + 实时内存（用于弹窗里展示）。
// PUT 接受 {soft, hard}，每项可为正整数 / null（null = 恢复默认）。
app.get('/api/admin/instances/:id/mem-limits', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  let currentMB = 0;
  try {
    if ((await instanceRuntime(inst)) === 'running') currentMB = await instanceMemoryMB(inst);
  } catch {
    /* ignore：未运行时为 0 */
  }
  return {
    soft: inst.memSoftLimitMB ?? null,
    hard: inst.memHardLimitMB ?? null,
    defaultSoft: DEFAULT_SOFT_MB,
    defaultHard: DEFAULT_HARD_MB,
    currentMB,
    watchdogEnabled: WATCHDOG_ENABLED,
    intervalSec: WATCHDOG_INTERVAL_SEC,
  };
});
app.put('/api/admin/instances/:id/mem-limits', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const body = (req.body as any) ?? {};
  // 允许 number / null；其它类型都视为"未提供"（保持原值）
  const norm = (v: any): number | null | undefined =>
    v === null ? null : typeof v === 'number' && Number.isFinite(v) ? Math.round(v) : undefined;
  const s = norm(body.soft);
  const h = norm(body.hard);
  // 取最终生效值（写入前校验）
  const finalSoft = s === undefined ? inst.memSoftLimitMB ?? null : s;
  const finalHard = h === undefined ? inst.memHardLimitMB ?? null : h;
  try {
    const pub = setInstanceMemLimits(
      id,
      finalSoft,
      finalHard,
    );
    return { instance: pub };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '阈值不合法' });
  }
});

// 重置实例的设备 machine-id（仅管理员）：滚一个全新的唯一设备身份并重启实例。
// 用于某微信账号被腾讯按"设备风险"标记、登录即被踢时，像"换台新设备"一样恢复。会触发重新扫码登录。
app.post('/api/admin/instances/:id/regen-machine-id', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await regenInstanceMachineId(inst);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '重置设备 ID 失败' });
  }
});

// 删除实例（仅管理员）：默认保留数据卷，?purge=1 才永久删聊天记录
app.delete('/api/admin/instances/:id', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const purge = (req.query as any)?.purge === '1' || (req.query as any)?.purge === 'true';
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  // 后台创建还在跑时删掉登记，它稍后照样会建出一个没人管的容器：等创建结束（成功或失败）再删
  if (provisioning.has(id)) {
    return reply.code(409).send({ error: '实例正在创建，请等它结束后再删除（拉取卡住时几分钟内会自动判定失败）' });
  }
  appendPanelLog('INFO', `删除实例「${inst.name}」(id=${id})${purge ? ' · 同时清除数据卷' : ' · 保留数据卷'}`);
  const wasDataDir = inst.dataDir || '';
  await removeInstanceContainer(inst, purge);
  removeInstanceRecord(id);
  controlHolders.delete(id);
  currentViewers.delete(id);
  supersededViewers.delete(id);
  // 删完立刻强制重扫孤儿目录（带上被删实例的父目录——它已不在现存实例列表里，
  // 不追加的话若它是该父目录下最后一个引用，扫描集合会漏掉这个父目录）。
  await listOrphanBindings(true, wasDataDir ? [wasDataDir] : undefined).catch(() => undefined);
  return { ok: true };
});

// 重命名实例（仅管理员）：只改显示名，不动容器/卷。
app.post('/api/admin/instances/:id/rename', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { name } = (req.body as any) ?? {};
  try {
    return { instance: renameInstance((req.params as any).id, String(name ?? '')) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// 设置实例自定义图标（仅管理员）：icon = builtin:<key> / data:image 图片 / 空串(恢复默认)。
app.post('/api/admin/instances/:id/icon', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { icon } = (req.body as any) ?? {};
  try {
    return { instance: setInstanceIcon((req.params as any).id, typeof icon === 'string' ? icon : null) };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '设置图标失败' });
  }
});

// 启动实例容器（仅管理员）：容器停止或被删后，一键拉起（不重建数据卷）。
app.post('/api/admin/instances/:id/start', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  // 容器不存在（创建失败后点「重试创建」/ 容器被手动删了）= 重新创建，可能要拉镜像：和新建一样后台进行、立即返回
  if (provisioning.has(inst.id)) return { ok: true, started: true }; // 已在创建中：重复点击不再叠一次
  if ((await instanceRuntime(inst)) === 'missing') {
    appendPanelLog('INFO', `重新创建实例「${inst.name}」(id=${inst.id}) 的容器`);
    startProvision(inst, '重试创建');
    return { ok: true, started: true };
  }
  try {
    await ensureRunning(inst);
    appendPanelLog('INFO', `启动实例「${inst.name}」(id=${inst.id})`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `启动实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '启动失败：' + (e?.message || e) });
  }
});

// 停止实例容器（仅管理员）：保留容器与数据卷。
app.post('/api/admin/instances/:id/stop', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await stopInstance(inst);
    appendPanelLog('INFO', `停止实例「${inst.name}」(id=${inst.id})`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `停止实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '停止失败：' + (e?.message || e) });
  }
});

// 重启实例容器（仅管理员）：按当前本地镜像重建（保留数据卷 → 登录态不丢；快速，不联网拉取）。
app.post('/api/admin/instances/:id/restart', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    appendPanelLog('INFO', `重启实例「${inst.name}」(id=${inst.id})`);
    await runInstance(inst, { keepImage: true }); // 重启必须幂等：沿用当前镜像，换镜像只走显式「升级」
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `重启实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '重启失败：' + (e?.message || e) });
  }
});

// 升级实例（仅管理员）：拉取最新微信镜像后重建（保留数据卷）。
// 异步化：拉取在受限网络下可达数分钟（要等到停滞超时），同步等待会被反代在 ~60s 掐断——
// 前端误报「升级失败」而后台其实还在跑，用户再点一次就撞出并发重建。改为：登记 → 立即返回，
// 前端轮询 upgrade-status 的 upgradingIds 直到该实例移出。
const upgradingIds = new Set<string>();
app.post('/api/admin/instances/:id/upgrade', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  if (upgradeAllState.running) return reply.code(409).send({ error: '「一键升级全部实例」进行中，请等它完成' });
  if (upgradingIds.has(inst.id)) return reply.code(409).send({ error: '该实例已在升级中' });
  upgradingIds.add(inst.id);
  void (async () => {
    try {
      appendPanelLog('INFO', `升级实例「${inst.name}」(id=${inst.id})：拉取最新镜像后重建`);
      await upgradeInstance(inst);
      appendPanelLog('INFO', `升级实例「${inst.name}」(id=${inst.id}) 完成`);
    } catch (e: any) {
      appendPanelLog('ERROR', `升级实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    } finally {
      upgradingIds.delete(inst.id);
      // 没有其他升级在跑时顺手回收旧版本镜像（含带 tag 的历史版本，非仅悬空）
      if (!upgradingIds.size && !upgradeAllState.running) void pruneOldWocImages();
    }
  })();
  return { ok: true, started: true };
});

// 实例镜像升级状态：哪些实例的镜像落后于本地最新镜像（用于面板"实例可升级"红点 + 一键升级）。
// 面板与实例是两套镜像/容器：更新面板不会动实例，故用户常"更新了面板、实例还是旧镜像"（例：设壁纸报 127）。
app.get('/api/admin/instances/upgrade-status', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const latestId = await latestInstanceImageId();
  const list = listInstances();
  const results = await Promise.all(
    list.map(async (inst) => ({ id: inst.id, name: inst.name, outdated: await instanceOutdated(inst, latestId) })),
  );
  const outdated = results.filter((r) => r.outdated);
  return {
    known: !!latestId,
    outdatedCount: outdated.length,
    outdatedIds: outdated.map((r) => r.id),
    instances: results,
    // 远端 registry 是否有比本地更新的实例镜像（null=未知/离线）。补 instanceOutdated 的盲区：
    // 用户更新面板后本地实例镜像还是旧的，仅比本地会误报"无可升级"。
    remoteNewer: remoteInstanceImageNewer(),
    upgradeAll: upgradeAllState, // 一键升级进行中的进度（running=false 表示空闲/已完成）
    upgradingIds: [...upgradingIds], // 单实例升级中的实例（前端轮询用）
  };
});

// 一键升级全部"镜像落后"的实例。
// 异步化：拉镜像 + 逐个重建可能耗时数分钟到更久（受限网络下拉取要等到停滞超时），同步等待会让
// 前端请求悬死、代理超时——用户反馈"一键升级一直卡死"。改为：立即返回，后台顺序执行，
// 前端轮询 upgrade-status 里的 upgradeAll 进度。
// 顺序很关键：先拉镜像、再判定谁落后。反过来会把"本来等于旧最新版"的实例漏掉——拉取带来
// 更新后它们才变落后，用户点完"全部升级"却发现横幅还在。
let upgradeAllState = { running: false, total: 0, done: 0, failed: 0, phase: '' };
app.post('/api/admin/instances/upgrade-all', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  if (upgradeAllState.running) return reply.code(409).send({ error: '一键升级正在进行中，请等待完成' });
  if (upgradingIds.size) return reply.code(409).send({ error: '有实例正在单独升级，请等它完成' });
  upgradeAllState = { running: true, total: 0, done: 0, failed: 0, phase: '拉取最新实例镜像…' };
  void (async () => {
    try {
      // ① 统一拉取一次（失败不阻断：用本地已有镜像重建）
      try {
        await pullImage();
      } catch (e: any) {
        appendPanelLog('WARN', `一键升级：拉取镜像失败（${e?.message || e}），改用本地镜像重建`);
      }
      // ② 拉取后再判定落后清单
      const latestId = await latestInstanceImageId();
      if (!latestId) {
        appendPanelLog('ERROR', '一键升级：本地尚无实例镜像且拉取失败，无法继续');
        return;
      }
      const outdated: ReturnType<typeof listInstances> = [];
      for (const inst of listInstances()) if (await instanceOutdated(inst, latestId)) outdated.push(inst);
      upgradeAllState.total = outdated.length;
      if (!outdated.length) {
        appendPanelLog('INFO', '一键升级：所有实例已是最新镜像');
        return;
      }
      // ③ 逐个重建（跳过重复拉取）
      for (const inst of outdated) {
        upgradeAllState.phase = `升级「${inst.name}」…`;
        upgradingIds.add(inst.id);
        try {
          appendPanelLog('INFO', `一键升级实例「${inst.name}」(id=${inst.id})…`);
          await upgradeInstance(inst, { skipPull: true });
        } catch (e: any) {
          upgradeAllState.failed++;
          appendPanelLog('ERROR', `一键升级实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
        } finally {
          upgradingIds.delete(inst.id);
        }
        upgradeAllState.done++;
      }
      appendPanelLog('INFO', `一键升级全部实例完成：成功 ${upgradeAllState.done - upgradeAllState.failed}、失败 ${upgradeAllState.failed}`);
      // ④ 升级后清理旧版本镜像（含带 tag 的历史版本）防磁盘堆积
      await pruneOldWocImages();
    } finally {
      upgradeAllState = { ...upgradeAllState, running: false, phase: '' };
    }
  })();
  return { ok: true, started: true };
});

// 实例侧：设置该实例可被哪些账户访问
app.post('/api/admin/instances/:id/users', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const userIds = Array.isArray((req.body as any)?.userIds) ? (req.body as any).userIds : [];
  try {
    setInstanceUsers(id, userIds);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// ---------- 文件中转（有访问权限即可用；走面板鉴权，不额外暴露） ----------
// 上传：原始二进制直传，落到实例 ~/Desktop，微信文件选择器可直接选到。
// 流式：边收边写进实例，面板内存不随文件大小增长；收完整了才出现在桌面上（见 docker.ts putFileStream）。
app.post('/api/instances/:id/upload', async (req, reply) => {
  uploadRoute(reply);
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const name = String((req.query as any)?.name || '').trim();
  try {
    await receiveFile(req, UPLOAD_LIMIT_TRANSFER, (size, body) => uploadToInstance(inst, name, size, body));
    return { ok: true };
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
});

// 列出可下载的中转文件
app.get('/api/instances/:id/files', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  try {
    return { files: await listInstanceFiles(findInstance(id)!) };
  } catch {
    return { files: [] };
  }
});

// 删除某个中转文件（有访问权限即可）
app.delete('/api/instances/:id/files', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const name = String((req.query as any)?.name || '').trim();
  try {
    await deleteInstanceFile(findInstance(id)!, name);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '删除失败' });
  }
});

// 下载某个中转文件
app.get('/api/instances/:id/download', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const name = String((req.query as any)?.name || '').trim();
  try {
    const { size, stream } = await downloadFromInstance(findInstance(id)!, name);
    reply.header('content-type', 'application/octet-stream');
    reply.header('content-length', String(size));
    reply.header('content-disposition', `attachment; filename*=UTF-8''${encodeURIComponent(name)}`);
    return reply.send(stream);
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '下载失败' });
  }
});

// ---------- 多端协作：操作控制权（心跳软锁，避免多人同时操作打架） ----------
// 同一实例被多个浏览器连的是同一会话，键鼠会互相打架。这里用"心跳持锁"：
// 当前操作者每隔几秒 beat 续约；TTL 内他人只读（前端盖只读遮罩）。空闲超 TTL 自动释放。
const CONTROL_TTL = 10_000; // ms：超过则视为已空闲，可被接管
const controlHolders = new Map<string, { userId: string; username: string; at: number }>();

// 续约/认领：无人持有、已超时、或本来就是我 → 我成为操作者；否则返回当前操作者。
app.post('/api/instances/:id/control/beat', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const sup = supersededBy(id, viewerOf(req));
  if (sup) return reply.code(409).send(supersededBusy(sup));
  const now = Date.now();
  const h = controlHolders.get(id);
  if (!h || now - h.at > CONTROL_TTL || h.userId === u.id) {
    controlHolders.set(id, { userId: u.id, username: u.username, at: now });
    return { mine: true, holder: u.username };
  }
  return { mine: false, holder: h.username };
});

// 只读查询当前操作者（前端轮询；不认领）。超 TTL 视为空闲。
app.get('/api/instances/:id/control', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  // 顺带告诉前端：这个页面是否已被别处打开的页面接管（见下方「单连接」）
  const superseded = supersededBy(id, viewerOf(req));
  const h = controlHolders.get(id);
  if (!h || Date.now() - h.at > CONTROL_TTL) return { free: true, mine: false, holder: null, superseded };
  return { free: false, mine: h.userId === u.id, holder: h.username, superseded };
});

// 主动接管（"申请控制"）：强制把操作权抢过来。
app.post('/api/instances/:id/control/take', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const sup = supersededBy(id, viewerOf(req));
  if (sup) return reply.code(409).send(supersededBusy(sup));
  controlHolders.set(id, { userId: u.id, username: u.username, at: Date.now() });
  return { mine: true, holder: u.username };
});

// ---------- 单连接：同一实例同一时间只在一处显示（新打开的接管） ----------
// KasmVNC 的编码缓存（EncCache）只在 ≥2 条连接同时在线时启用，而它会泄漏内存（kasmtech/KasmVNC#371：两条连接、
// 画面滚动 1 分钟 88→260 MiB；修复截至 1.5.2 还没进正式版）；历史上「新旧两条 ws 并存把 Xvnc 卡死」也出在多连接。
// 故每个实例同一时间只保留一条桌面连接：实例镜像里 Xvnc 带 -NeverShared（新连接一到就断开旧的），面板这里再按
// 「查看者」（每次整页加载生成的 VIEWER_ID，随 ws 地址和输入请求带上）把被接管的页面挡在外面——否则它的 noVNC
// 2 秒后自动重连，又把新页面踢掉，两边无限互踢。被接管的页面经控制权轮询得知后盖上「在这里继续使用」，点了才整页
// 重载、换个新查看者抢回来，绝不自动抢。面板这层对旧实例镜像（Xvnc 还是 -AlwaysShared）同样生效：接管时直接断开旧连接。
type Viewer = { id: string; userId: string; username: string; sockets: Set<Socket> };
type Superseded = { by: string; at: number };
const currentViewers = new Map<string, Viewer>(); // 实例 id → 当前显示桌面的页面
const supersededViewers = new Map<string, Map<string, Superseded>>(); // 实例 id → 被接管的页面 → 被谁、何时接管
const VIEWER_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
const SUPERSEDED_KEEP = 32; // 每个实例最多记这么多被接管的页面；忘掉最旧的也只是让它能再连一次、把人踢一次

function viewerOf(req: FastifyRequest): string | null {
  const v = req.headers['x-woc-viewer'] ?? (req.query as any)?.v;
  const s = Array.isArray(v) ? v[0] : v;
  return typeof s === 'string' && VIEWER_ID_RE.test(s) ? s : null;
}
function supersededBy(instId: string, viewer: string | null): Superseded | null {
  return (viewer && supersededViewers.get(instId)?.get(viewer)) || null;
}
const supersededBusy = (s: Superseded) => ({
  error: `「${s.by}」已在别处打开这个实例，这个页面不能再操作；要在这里用，请点「在这里继续使用」`,
  code: 'superseded',
});

// 只用来在提示里说清是哪台设备，不做任何判断
function deviceLabel(ua: string | undefined): string {
  const s = ua || '';
  const os = /iPhone/.test(s) ? 'iPhone' : /iPad/.test(s) ? 'iPad' : /Android/.test(s) ? 'Android'
    : /Macintosh|Mac OS X/.test(s) ? 'Mac' : /Windows/.test(s) ? 'Windows' : /Linux/.test(s) ? 'Linux' : '';
  const br = /Edg\//.test(s) ? 'Edge' : /Firefox\//.test(s) ? 'Firefox' : /Chrome\//.test(s) ? 'Chrome' : /Safari\//.test(s) ? 'Safari' : '';
  return [os, br].filter(Boolean).join(' · ') || '另一台设备';
}

// 新的桌面连接（已过鉴权）：换了页面就把之前那个页面记为「被接管」并断开它的连接；同一页面断线重连照常放行。
function attachViewer(instId: string, viewer: string, u: User, device: string, socket: Socket): void {
  let cur = currentViewers.get(instId);
  if (!cur || cur.id !== viewer) {
    if (cur) {
      let m = supersededViewers.get(instId);
      if (!m) supersededViewers.set(instId, (m = new Map()));
      m.set(cur.id, { by: `${u.username}（${device}）`, at: Date.now() });
      if (m.size > SUPERSEDED_KEEP) m.delete(m.keys().next().value!);
      for (const s of cur.sockets) s.destroy();
      appendInstanceLog(instId, `[vnc] ${u.username}（${device}）打开了桌面，接管了 ${cur.username} 的页面（同一实例同一时间只在一处显示）`);
    }
    cur = { id: viewer, userId: u.id, username: u.username, sockets: new Set() };
    currentViewers.set(instId, cur);
    // 操作权跟着显示走：否则新页面要等旧页面的心跳过期（CONTROL_TTL）才能操作
    controlHolders.set(instId, { userId: u.id, username: u.username, at: Date.now() });
  }
  const c = cur;
  c.sockets.add(socket);
  socket.once('close', () => c.sockets.delete(socket));
}

// 输入类接口（/type、/key、/paste-text、/paste-image）同样受控制权约束：此前只在前端盖只读遮罩，只读的一方
// 仍能用底部输入条、功能键、粘贴把字送进去，和正在操作的人打架。别人持有（TTL 内）就拒绝；否则视同一次操作，
// 认领 / 续约——转发输入条打字不经过桌面画面，此前不续约，连着打一会儿字控制权就被别人拿走了。
// 这是协作上的防打架，不是用户之间的安全边界（有访问权限的人本就能直接操作桌面）。
// 已被别处接管的页面（见「单连接」）一律拒绝：同一账号在两处打开时控制权同属一人，挡不住它。
// 返回拒绝的响应体，null = 可以操作。
function claimControl(u: User, id: string, req: FastifyRequest): object | null {
  const sup = supersededBy(id, viewerOf(req));
  if (sup) return supersededBusy(sup);
  const now = Date.now();
  const h = controlHolders.get(id);
  if (h && h.userId !== u.id && now - h.at <= CONTROL_TTL) return controlBusy(h.username);
  controlHolders.set(id, { userId: u.id, username: u.username, at: now });
  return null;
}
const controlBusy = (holder: string) => ({ error: `「${holder}」正在操作，你当前为只读；要操作请先点「申请控制」`, holder });

// 通过 xdotool 在实例容器内输入文字（绕过 VNC XKB keysym 容量限制，修复中文 IME 吞字）
app.post('/api/instances/:id/type', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const { text, requireFocus } = (req.body as any) ?? {};
  if (!text || typeof text !== 'string' || text.length > 500) return reply.code(400).send({ error: '文字为空或过长' });
  const busy = claimControl(u, id, req);
  if (busy) return reply.code(409).send(busy);
  try {
    // consumed：应用有没有来取这段文字（仅实例内输入代理能判断；false = 应用里没选中输入框，文字没进去，#201）
    const { consumed } = await typeInInstance(findInstance(id)!, text, { requireFocus: requireFocus === true });
    return { ok: true, consumed };
  } catch (e: any) {
    if (e?.code === 'no_focus') return reply.code(422).send({ error: e.message, code: 'no_focus' });
    return reply.code(500).send({ error: e?.message || '输入失败' });
  }
});

// 模拟单个按键（无感输入模式下按序送出被截下的回车/退格，保证与中文转发的顺序）
// 本机剪贴板图片直接粘进应用（issue #91）：前端在 paste 事件里拿到图片后上传到这里
app.post('/api/instances/:id/paste-image', async (req, reply) => {
  uploadRoute(reply);
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const busy = claimControl(u, id, req);
  if (busy) return reply.code(409).send(busy);
  const mime = String((req.query as any)?.type || '').toLowerCase();
  // PNG 超过 1MB 会卡死【旧】实例的容器剪贴板（见 docker.ts PASTE_IMAGE_PNG_MAX）。已修复的实例（新镜像）放行原图；
  // 旧实例照声明长度当场拒收（不必把整张图收进内存），并回 code=png_too_big，前端据此压缩后重试
  // 实例内输入代理（woc-agent）能用时任何实例都放行原图（它不会卡死剪贴板）；万一临时退回旧路径而图又太大，
  // pasteImageInInstance 照旧拒绝并回 png_too_big，前端压缩后重试
  const isPng = mime === 'image/png';
  const legacyLargeOk = isPng && (await instanceAcceptsLargePng(inst));
  const largeOk = isPng && (legacyLargeOk || agentEnabled());
  const limit = isPng && !largeOk ? PASTE_IMAGE_PNG_MAX : 64 * MiB;
  try {
    const body = await readBody(req, limit);
    if (!body.length) return reply.code(400).send({ error: '空图片' });
    await pasteImageInInstance(inst, mime, body, legacyLargeOk);
    return { ok: true };
  } catch (e: any) {
    if (isPng && ((!largeOk && Number(e?.statusCode) === 413) || e?.message === PASTE_IMAGE_PNG_TOO_BIG)) {
      return reply.code(413).send({ error: PASTE_IMAGE_PNG_TOO_BIG, code: 'png_too_big' });
    }
    // 粘贴前确认剪贴板读不出这张图（仍会卡住）：同样让前端压缩重试
    if (/容器剪贴板没有响应/.test(e?.message || '')) return reply.code(503).send({ error: e.message, code: 'clipboard_stuck' });
    return sendUploadError(reply, e, '粘贴图片失败');
  }
});

// 应用里复制的图片 → 本机（粘贴图片的反方向）：只读容器剪贴板、不往应用里送任何输入，故不占控制权，
// 只读的一方也能把图片取走（与能看到桌面画面一致）。
app.get('/api/instances/:id/clipboard-image', async (req, reply) => {
  reply.header('Cache-Control', 'no-store');
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    const png = await readClipboardImage(inst);
    return reply.type('image/png').send(png);
  } catch (e: any) {
    const msg = String(e?.message || '');
    return reply.code(/没有图片/.test(msg) ? 422 : 500).send({ error: msg || '读取应用剪贴板图片失败' });
  }
});

// 本机剪贴板文字粘进应用：粘贴桥判断本机剪贴板比容器的新时走这里（在别处复制后回来直接 Ctrl+V、局域网 http 下
// 浏览器不同步剪贴板）。与 /type 不同，贴完文字留在容器剪贴板里；长度上限按一次粘贴的合理大小给。
app.post('/api/instances/:id/paste-text', { bodyLimit: 2 * 1024 * 1024 }, async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const { text } = (req.body as any) ?? {};
  if (!text || typeof text !== 'string' || text.length > 200_000) return reply.code(400).send({ error: '文字为空或过长' });
  const busy = claimControl(u, id, req);
  if (busy) return reply.code(409).send(busy);
  try {
    await pasteTextInInstance(findInstance(id)!, text);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '粘贴失败' });
  }
});

app.post('/api/instances/:id/key', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const { key } = (req.body as any) ?? {};
  if (!key || typeof key !== 'string') return reply.code(400).send({ error: '按键名为空' });
  const busy = claimControl(u, id, req);
  if (busy) return reply.code(409).send(busy);
  try {
    await keyInInstance(findInstance(id)!, key);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '按键失败' });
  }
});

// 查看实例容器日志（仅管理员）：排查"无法进入/未安装/卡死"等。inline 文本，浏览器可直接看/另存。
app.get('/api/admin/instances/:id/logs', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  reply.header('content-type', 'text/plain; charset=utf-8');
  // 持久化历史（重启原因 + 上一容器日志快照，跨重建保留）+ 本次容器实时日志。
  const history = readInstanceLog(inst.id).trimEnd();
  let live = '';
  try {
    live = (await instanceLogs(inst)).trimEnd();
  } catch (e: any) {
    live = '获取本次容器日志失败：' + (e?.message || e);
  }
  if (!history && !live) return reply.send('（暂无日志）');
  if (!history) return reply.send(live);
  return reply.send(
    `═══ 历史日志（持久化 · 跨重启保留）═══\n${history}\n\n═══ 本次容器日志（实时）═══\n${live || '（本次容器暂无日志）'}`,
  );
});

// ---------- 全局日志 / 诊断包（仅管理员）----------
// 面板全局运维日志（创建/删除/升级/启停/镜像拉取/错误等跨实例事件），可按时间范围裁剪。
app.get('/api/admin/panel-log', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  reply.header('content-type', 'text/plain; charset=utf-8');
  const since = Date.now() - rangeToMs((req.query as any)?.range);
  const text = filterSince(readPanelLog(), since).trimEnd();
  return reply.send(text || '（暂无面板日志）');
});

// 一键导出诊断包（tar.gz）：系统信息 + 面板日志 + 各实例容器状态/持久日志/实时日志 + 全部容器清单。
// 单实例日志只记录"实例内单次日志"，这里把全局 + 全部实例 + 容器层面的信息打包，便于排查
// 首个实例创建卡死 / 打开实例黑屏不可用 / 升级失败等问题。range：24h（默认）/7d/30d/1y。
app.get('/api/admin/diagnostics', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const range = ((req.query as any)?.range as string) || '24h';
  if (!DIAG_RANGES[range]) return reply.code(400).send({ error: '时间范围非法（24h/7d/30d/1y）' });
  const since = Date.now() - rangeToMs(range);
  try {
    const buf = await buildDiagnostics(listInstances(), since, { range, 面板版本: CURRENT_VERSION });
    const stamp = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 19);
    reply.header('content-type', 'application/gzip');
    reply.header('content-disposition', `attachment; filename="woc-diag-${range}-${stamp}.tar.gz"`);
    appendPanelLog('INFO', `导出诊断包（范围 ${range}，${buf.length} 字节）`);
    return reply.send(buf);
  } catch (e: any) {
    appendPanelLog('ERROR', `导出诊断包失败：${e?.message || e}`);
    return reply.code(500).send({ error: '生成诊断包失败：' + (e?.message || e) });
  }
});

// ---------- 数据卷管理（仅管理员）：浏览/上传/解压/下载/改名/移动/删除 + 整卷备份/恢复 ----------
// 数据卷 = 容器 /config，含微信完整会话与加密聊天库 → 仅 admin 可见可用（admin 本就有 docker.sock=宿主 root，
// 不新增风险；子账号永不可达）。
// 全程在「运行中」的实例上操作：浏览/改名/移动/删除靠 docker exec（需容器运行），上传/解压/下载/备份靠
// getArchive/putArchive。不强制停止实例（exec 在停止容器无法运行）。整卷恢复会覆盖全部数据，前端强提示
// 并建议恢复后重启实例以加载数据。

// 浏览目录（一层）
app.get('/api/admin/instances/:id/volume', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    return await listVolume(inst, String((req.query as any)?.path || ''));
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '读取目录失败' });
  }
});

// 新建文件夹
app.post('/api/admin/instances/:id/volume/mkdir', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await volMkdir(inst, String((req.body as any)?.path || ''));
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '新建失败' });
  }
});

// 重命名 / 移动
app.post('/api/admin/instances/:id/volume/move', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const { from, to } = (req.body as any) ?? {};
  try {
    await volMove(inst, String(from || ''), String(to || ''));
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '移动失败' });
  }
});

// 删除文件 / 目录
app.delete('/api/admin/instances/:id/volume', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await volDelete(inst, String((req.query as any)?.path || ''));
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '删除失败' });
  }
});

// 下载单个文件
app.get('/api/admin/instances/:id/volume/download', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const path = String((req.query as any)?.path || '');
  const name = path.split('/').filter(Boolean).pop() || 'file';
  try {
    const { size, stream } = await volDownloadFile(inst, path);
    reply.header('content-type', 'application/octet-stream');
    reply.header('content-length', String(size));
    reply.header('content-disposition', `attachment; filename*=UTF-8''${encodeURIComponent(name)}`);
    return reply.send(stream);
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '下载失败' });
  }
});

// 上传单个文件到当前目录（原始二进制；落地为 abc 属主）
app.post('/api/admin/instances/:id/volume/upload', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const path = String((req.query as any)?.path || '');
  const name = String((req.query as any)?.name || '').trim();
  try {
    await receiveFile(req, UPLOAD_LIMIT_VOL_FILE, (size, body) => volUploadFile(inst, path, name, size, body));
    return { ok: true };
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
});

// ---------- 数据卷：上传并解压 / 整卷恢复（后台任务） ----------
// 压缩包先完整收下、暂存到面板数据目录，校验通过后再写进实例：直接边收边解的话，上传中途断开会留下解了一半的
// 数据（整卷恢复时就是一个半新半旧、微信打不开的卷），包本身坏了也要写到一半才发现。
// 收完之后的校验和写入在后台做，接口立即返回任务号，前端轮询进度：几十 GB 的包要写好几分钟，同步等的话
// 反代的读超时（nginx 默认 60 秒）会先把请求掐掉，前端报失败、实际却还在写。
interface VolJob {
  id: string;
  instId: string;
  kind: 'extract' | 'restore';
  state: 'running' | 'done' | 'error';
  stage: string;
  error?: string;
  endedAt?: number;
}
const volJobs = new Map<string, VolJob>();
// 正在接收压缩包、或其后台任务还没结束的实例：同一实例同时只做一件（恢复会停掉实例，另一边的解压就会失败）
const volBusy = new Set<string>();
function startVolJob(instId: string, kind: VolJob['kind'], work: (stage: (s: string) => void) => Promise<void>): VolJob {
  const now = Date.now();
  for (const [k, j] of volJobs) if (j.endedAt && now - j.endedAt > 60 * 60 * 1000) volJobs.delete(k);
  const job: VolJob = { id: randomUUID(), instId, kind, state: 'running', stage: '校验压缩包' };
  volJobs.set(job.id, job);
  work((s) => {
    job.stage = s;
  })
    .then(
      () => {
        job.state = 'done';
      },
      (e: any) => {
        job.state = 'error';
        job.error = e?.message || String(e);
      },
    )
    .finally(() => {
      job.endedAt = Date.now();
      volBusy.delete(instId);
    });
  return job;
}
// 收压缩包（暂存到面板数据目录）；期间把实例标为忙，收失败就撤销
async function receiveVolArchive(instId: string, req: FastifyRequest): Promise<Spooled> {
  if (volBusy.has(instId)) throw Object.assign(new Error('该实例还有一个解压 / 恢复在进行，请等它完成再试'), { statusCode: 409 });
  volBusy.add(instId);
  try {
    return await spoolUpload(req, UPLOAD_LIMIT_ARCHIVE);
  } catch (e) {
    volBusy.delete(instId);
    throw e;
  }
}

app.get('/api/admin/instances/:id/volume/jobs/:job', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const job = volJobs.get((req.params as any).job);
  if (!job || job.instId !== (req.params as any).id) return reply.code(404).send({ error: '任务不存在（面板可能重启过）' });
  return { state: job.state, stage: job.stage, error: job.error || null };
});

// 上传压缩包并解压到当前目录（.tar / .tar.gz；PC 微信数据迁移用）
app.post('/api/admin/instances/:id/volume/extract', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const rel = String((req.query as any)?.path || '');
  let spool: Spooled;
  try {
    safeVolPath(rel);
    if ((await instanceRuntime(inst)) !== 'running') return reply.code(409).send({ error: '实例未运行，请先启动实例' });
    spool = await receiveVolArchive(inst.id, req);
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
  const job = startVolJob(inst.id, 'extract', async (stage) => {
    try {
      const info = await volCheckArchive(spool.path, 'extract');
      stage('写入数据');
      await volExtractArchive(inst, rel, spool.path, info);
    } finally {
      spool.dispose();
    }
  });
  return { ok: true, job: job.id };
});

// 整卷备份：流式下载 /config 为 .tar.gz
app.get('/api/admin/instances/:id/volume/backup', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    const stream = await volBackupStream(inst);
    reply.header('content-type', 'application/gzip');
    reply.header('content-disposition', `attachment; filename*=UTF-8''${encodeURIComponent(`woc-${inst.name}-backup.tar.gz`)}`);
    return reply.send(stream);
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '备份失败' });
  }
});

// 整卷恢复：上传本系统导出的 .tar.gz 备份。写入前自动停止实例、写完自动启动（原本在运行的话）。
app.post('/api/admin/instances/:id/volume/restore', async (req, reply) => {
  uploadRoute(reply);
  const admin = requireAdmin(req, reply);
  if (!admin) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  let spool: Spooled;
  try {
    if ((await instanceRuntime(inst)) === 'missing') return reply.code(409).send({ error: '实例容器不存在：请先在卡片上启动一次实例，再恢复' });
    spool = await receiveVolArchive(inst.id, req);
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
  const job = startVolJob(inst.id, 'restore', async (stage) => {
    try {
      const info = await volCheckArchive(spool.path, 'restore');
      appendPanelLog('INFO', `实例「${inst.name}」(id=${inst.id}) 由 ${admin.username} 整卷恢复（备份校验通过）`);
      await volRestoreArchive(inst, spool.path, info, stage);
    } catch (e: any) {
      appendPanelLog('ERROR', `实例「${inst.name}」(id=${inst.id}) 整卷恢复失败：${e?.message || e}`);
      throw e;
    } finally {
      spool.dispose();
    }
  });
  return { ok: true, job: job.id };
});

// 该实例的微信安装状态（有访问权限即可看）
app.get('/api/instances/:id/wechat/status', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  return { status: await wechatStatus(findInstance(id)!) };
});

// 触发该实例微信下载/更新（仅管理员）
async function triggerInstanceWechat(id: string, cmd: 'install' | 'update', reply: FastifyReply) {
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await triggerWechat(inst, cmd);
    appendPanelLog('INFO', `实例「${inst.name}」(id=${id}) 触发${cmd === 'install' ? '下载安装' : '更新'}应用`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `实例「${inst.name}」(id=${id}) 触发${cmd === 'install' ? '安装' : '更新'}失败：${e?.message || e}`);
    return reply.code(500).send({ error: '无法触发安装：' + (e?.message || e) });
  }
}

app.post('/api/admin/instances/:id/wechat/install', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return triggerInstanceWechat((req.params as any).id, 'install', reply);
});

app.post('/api/admin/instances/:id/wechat/update', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return triggerInstanceWechat((req.params as any).id, 'update', reply);
});

// ---------- 桌面壁纸管理 ----------
const bgHandler = (id: string, reply: FastifyReply): Instance | null => {
  const inst = findInstance(id);
  if (!inst) {
    reply.code(404).send({ error: '实例不存在' });
    return null; // 关键：reply 是 truthy，不能 return 它，否则调用方 `if (!inst)` 拦不住
  }
  return inst;
};

app.get('/api/admin/instances/:id/backgrounds', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { backgrounds: await listBackgrounds(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '列出壁纸失败' }); }
});

app.post('/api/admin/instances/:id/backgrounds', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  const name = String((req.query as any)?.name || '').trim();
  try {
    const body = await readBody(req, 50 * MiB);
    if (!body.length) return reply.code(400).send({ error: '空文件' });
    await uploadBackground(inst, name, body);
    return { ok: true };
  } catch (e: any) { return sendUploadError(reply, e, '上传失败'); }
});

app.get('/api/admin/instances/:id/backgrounds/current', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { background: await getCurrentBackground(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '获取当前壁纸失败' }); }
});

app.get('/api/admin/instances/:id/backgrounds/:name/image', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    const buf = await getBackgroundImage(inst, (req.params as any).name, true);
    const name = (req.params as any).name as string;
    const ext = name.includes('.') ? name.split('.').pop()!.toLowerCase() : 'png';
    const mime: Record<string, string> = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', bmp: 'image/bmp' };
    reply.header('Content-Type', mime[ext] || 'application/octet-stream');
    reply.header('Cache-Control', 'public, max-age=86400');
    return reply.send(buf);
  } catch (e: any) { return reply.code(404).send({ error: '图片不存在' }); }
});

app.post('/api/admin/instances/:id/backgrounds/:name/apply', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await applyBackground(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '应用壁纸失败' }); }
});

app.post('/api/admin/instances/:id/backgrounds/clear', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await clearBackground(inst);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '清除壁纸失败' }); }
});

app.delete('/api/admin/instances/:id/backgrounds/:name', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await deleteBackground(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '删除失败' }); }
});

// ---------- 字体管理 ----------
app.get('/api/admin/instances/:id/fonts', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { fonts: await listFonts(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '列出字体失败' }); }
});

app.post('/api/admin/instances/:id/fonts', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  const name = String((req.query as any)?.name || '').trim();
  try {
    const body = await readBody(req, 50 * MiB);
    if (!body.length) return reply.code(400).send({ error: '空文件' });
    await uploadFont(inst, name, body);
    return { ok: true };
  } catch (e: any) { return sendUploadError(reply, e, '上传失败'); }
});

app.delete('/api/admin/instances/:id/fonts/:name', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await deleteFont(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '删除失败' }); }
});

app.get('/api/admin/instances/:id/fonts/current', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { fontFile: await getAppliedFont(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '获取当前字体失败' }); }
});

app.post('/api/admin/instances/:id/fonts/:name/apply', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await applyFont(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '应用字体失败' }); }
});

app.post('/api/admin/instances/:id/fonts/default', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await applyFont(inst, 'default');
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '重置字体失败' }); }
});

// ---------- 反向代理到内网 KasmVNC（按实例注入 Basic auth，会话 + 权限把守） ----------
// 单个 proxy 实例，target 与凭据逐请求指定：凭据暂存在 req 上，proxyReq 时注入。
const proxy = httpProxy.createProxyServer({ changeOrigin: true, ws: true });

// 手动 WebSocket 升级管道（websockify 专用）。
// 为什么不用 http-proxy 的 proxy.ws()：node-http-proxy 转发 ws 升级时会丢 Sec-WebSocket-Protocol 头，
// 上游 KasmVNC 校验失败返回 404（「missing Sec-WebSocket-Protocol header」），noVNC 停在蓝屏连不上。
// 在 proxyReqWs 里 setHeader 也无效（http-proxy 构造上游 upgrade 请求时未应用）。
// 故这里用原始 socket 自己发 upgrade 请求、完整控制所有头（含 Sec-WebSocket-Protocol），再双向 pipe。
// 返回 true=已接管该 socket（101 建立或已失败销毁）；false=未接管（如上游回非 101，调用方可兜底）。
async function manualWsPipe(
  target: string,
  clientReq: IncomingMessage,
  clientSocket: Socket,
  head: Buffer,
  extraHeaders: Record<string, string>,
  instId: string,
): Promise<void> {
  const u = new URL(target);
  // 规范化转发路径：noVNC 拿到的 ws path 带前导斜杠（gwBase()=/app/mike-woc + /desktop/...），
  // KasmVNC websockify 客户端相对解析时又补一个前导斜杠 → 变成 //app/mike-woc/desktop/.../websockify（双斜杠）。
  // 上游 nginx 的 location /websockify 匹配不上 //websockify → 返回 404「上游拒绝 ws 升级」。
  // 这里把多个连续斜杠压成一个（保留开头一个），使 //app/... 归一成 /app/...，命中上游 location。
  const rawPath = (clientReq.url || '/').startsWith('/') ? clientReq.url || '/' : '/' + (clientReq.url || '');
  const path = rawPath.replace(/\/{2,}/g, '/');
  // 透传对 VNC 有意义的头。关键是所有 Sec-WebSocket-* 头（KasmVNC 1.5.2 依次校验 Protocol/Origin/...，
  // 缺任一即返回 404「missing Sec-WebSocket-xxx header」），故整组透传；host 改成上游；逐跳头交给 http 模块生成。
  const fwd: Record<string, string> = {};
  for (const [h, v] of Object.entries(clientReq.headers)) {
    const hl = h.toLowerCase();
    if (hl.startsWith('sec-')) { if (typeof v === 'string') fwd[hl] = v; continue; }
    if (['cookie', 'user-agent', 'origin', 'x-forwarded-for', 'accept', 'accept-language'].includes(hl)) {
      if (typeof v === 'string') fwd[hl] = v;
    }
  }
  const reqOpts: http.RequestOptions = {
    hostname: u.hostname,
    port: Number(u.port) || 80,
    path,
    method: 'GET',
    headers: { ...fwd, ...extraHeaders, host: u.host, connection: 'Upgrade', upgrade: 'websocket' },
    setHost: false,
  };
  await new Promise<void>((resolve) => {
    const upReq = http.request(reqOpts);
    upReq.on('upgrade', (upRes, upSocket) => {
      // 上游回 101：把它的握手响应原样回给客户端，再双向 pipe
      let head1 = `HTTP/1.1 ${upRes.statusCode} ${upRes.statusMessage || 'Switching Protocols'}\r\n`;
      for (const [k, v] of Object.entries(upRes.headers)) head1 += `${k}: ${v}\r\n`;
      head1 += '\r\n';
      clientSocket.write(head1);
      if (head.length) upSocket.write(head);
      upSocket.pipe(clientSocket);
      clientSocket.pipe(upSocket);
      appendInstanceLog(instId, '[vnc] 上游已接受(101) · 桌面连接建立（手动管道）');
      const closeBoth = () => { try { clientSocket.destroy(); } catch { /* */ } try { upSocket.destroy(); } catch { /* */ } };
      clientSocket.on('close', closeBoth);
      upSocket.on('close', closeBoth);
      resolve();
    });
    upReq.on('response', (res) => {
      // 上游拒绝升级（如 401/404）：把状态回给客户端并销毁
      let head1 = `HTTP/1.1 ${res.statusCode} ${res.statusMessage || ''}\r\n`;
      for (const [k, v] of Object.entries(res.headers)) head1 += `${k}: ${v}\r\n`;
      head1 += '\r\n';
      try { clientSocket.write(head1); } catch { /* */ }
      appendInstanceLog(instId, `[vnc] 上游拒绝 ws 升级：${res.statusCode}`);
      try { clientSocket.destroy(); } catch { /* */ }
      resolve();
    });
    upReq.on('error', (e: NodeJS.ErrnoException) => {
      appendInstanceLog(instId, `[vnc] 连接失败：${e.message}`);
      if (e.code === 'ECONNREFUSED') void onUpstreamDown(instId, '拒绝连接');
      try { clientSocket.destroy(); } catch { /* */ }
      resolve();
    });
    upReq.end();
  });
}
// 控制权心跳只代表最近有键鼠操作，不能代表桌面是否仍在观看。Chrome 标签页进入后台后
// 不再产生键鼠事件，但 VNC WebSocket 通常仍保持连接；soft watchdog 应把它视为活跃会话。
const activeVncSockets = new Map<string, Set<Socket>>();

function trackActiveVncSocket(instId: string, socket: Socket) {
  let sockets = activeVncSockets.get(instId);
  if (!sockets) {
    sockets = new Set<Socket>();
    activeVncSockets.set(instId, sockets);
  }
  if (sockets.has(socket)) return;
  sockets.add(socket);
  socket.once('close', () => {
    const current = activeVncSockets.get(instId);
    if (!current) return;
    current.delete(socket);
    if (current.size === 0) activeVncSockets.delete(instId);
  });
}

function activeVncViewerCount(instId: string): number {
  return activeVncSockets.get(instId)?.size ?? 0;
}

// ---------- 实例「卡死」识别 + 自愈（稳定性设计：已知单点） ----------
// KasmVNC 偶发卡死：静态页照常能出，但 websocket 升级永远等不到 101，noVNC 一直停在「连接中」；或容器
// I/O/服务 stall，连 noVNC 页面都返回不了（#114「桌面无响应」）。刷新、重启面板都没用，只能等管理员手动
// 重启实例容器（群里「外网连不进去、要重启容器才能连上」）。原来可选的 HTTP 响应性探测看的是 kclient 出的
// 静态页，前一种卡死它根本看不到，且周期探测在宿主 CPU/IO 争用时会误判，故默认关着。
// 这里改用真实用户的请求来判定：上游 UPSTREAM_HANG_MS 内既没回 101、也没回任何响应，就断开这次请求
// （页面请求回「自动重连」页，别让用户无限转圈），记一次「无应答」；STUCK_WINDOW_MS 内累计 STUCK_HANGS 次、
// 容器已过预热期、近期没自愈过，才沿用当前镜像重启实例（R10 keepImage）。
// 不会在预热期误判：实例刚起时 KasmVNC / nginx 还没监听，上游是立刻拒绝（502 / ECONNREFUSED）——那是快速
// 失败，不是无应答，不计数；健康实例的 101 通常在 100ms 内返回。WOC_STUCK_HEAL=0 可只断开记日志、不自动重启。
const UPSTREAM_HANG_MS = 25_000;
const STUCK_HANGS = 2;
const STUCK_WINDOW_MS = 10 * 60_000;
const STUCK_MIN_UPTIME_SEC = 180;
const STUCK_HEAL_COOLDOWN_MS = 15 * 60_000;
const STUCK_HEAL = process.env.WOC_STUCK_HEAL !== '0';
const upstreamHangs = new Map<string, number[]>(); // 实例 id → 近期无应答时间戳
const stuckHealAt = new Map<string, number>();
const stuckHealing = new Set<string>();

async function onUpstreamHang(instId: string, what: string): Promise<void> {
  if (!findInstance(instId)) return;
  const now = Date.now();
  const hangs = (upstreamHangs.get(instId) || []).filter((t) => now - t < STUCK_WINDOW_MS);
  hangs.push(now);
  upstreamHangs.set(instId, hangs);
  appendInstanceLog(instId, `[vnc] 实例 ${UPSTREAM_HANG_MS / 1000}s 未应答${what}，已断开本次请求（近 10 分钟第 ${hangs.length} 次）`);
  if (hangs.length < STUCK_HANGS) return;
  if (await healStuck(instId, `桌面连接 10 分钟内 ${hangs.length} 次无应答（KasmVNC 卡死），自动重启实例（数据保留）`)) {
    upstreamHangs.delete(instId);
  }
}

// 桌面服务没在跑：容器和 nginx 都在，KasmVNC 却没监听，/websockify 立刻回 502。预热期里这是正常的（见上），过了预热期
// 还接连如此，就是 Xvnc 起不来了：实测宿主断电 / Docker 被强杀后容器原样再起，残留的 X 显示锁可能让它一直起不来
// （新镜像启动时会清，老镜像不会），noVNC 只会停在「连接中」，原来要等管理员手动重启。按卡死一样重建容器。
const UPSTREAM_DOWN_FAILS = 4;
const UPSTREAM_DOWN_WINDOW_MS = 3 * 60_000;
const upstreamDowns = new Map<string, number[]>(); // 实例 id → 近期快速失败时间戳

async function onUpstreamDown(instId: string, why: string): Promise<void> {
  if (!findInstance(instId)) return;
  const now = Date.now();
  const fails = (upstreamDowns.get(instId) || []).filter((t) => now - t < UPSTREAM_DOWN_WINDOW_MS);
  fails.push(now);
  upstreamDowns.set(instId, fails);
  if (fails.length < UPSTREAM_DOWN_FAILS) return;
  if (await healStuck(instId, `桌面服务 3 分钟内 ${fails.length} 次连不上（${why}，KasmVNC 没在运行），自动重启实例（数据保留）`)) {
    upstreamDowns.delete(instId);
  }
}

// 卡死 / 起不来时沿用当前镜像重建实例。开关、冷却、预热期、升级中都在这里把关；真的开始重建返回 true。
async function healStuck(instId: string, detail: string): Promise<boolean> {
  const inst = findInstance(instId);
  if (!inst || !STUCK_HEAL || stuckHealing.has(instId) || upgradingIds.has(instId)) return false;
  const now = Date.now();
  if (now - (stuckHealAt.get(instId) || 0) < STUCK_HEAL_COOLDOWN_MS) return false;
  const up = await instanceUptimeSec(inst);
  if (up === null || up < STUCK_MIN_UPTIME_SEC) return false; // 没在跑，或刚启动还在预热
  if (stuckHealing.has(instId)) return false; // 等容器信息期间另一路已经开始重建
  stuckHealing.add(instId);
  stuckHealAt.set(instId, now);
  appendInstanceLog(instId, `[vnc] ${detail}`);
  appendPanelLog('WARN', `实例「${inst.name}」(id=${instId}) ${detail}`);
  try {
    await runInstance(inst, { keepImage: true }); // 自愈=重启，幂等：沿用当前镜像，绝不隐式换版
  } catch (e: any) {
    appendPanelLog('ERROR', `实例「${inst.name}」(id=${instId}) 卡死自愈重启失败：${e?.message || e}`);
  } finally {
    stuckHealing.delete(instId);
  }
  return true;
}

// 盯住一次转发到实例的请求：超时仍无任何响应 → 断开并记一次无应答。closeClient 用于 ws（让客户端别干等）。
function watchUpstream(proxyReq: ClientRequest, instId: string, what: string, done: NodeJS.EventEmitter, closeClient?: () => void) {
  const timer = setTimeout(() => {
    proxyReq.destroy(); // → http-proxy 的 error：页面请求回「自动重连」页
    closeClient?.();
    void onUpstreamHang(instId, what);
  }, UPSTREAM_HANG_MS);
  const clear = () => clearTimeout(timer);
  proxyReq.once('response', clear);
  proxyReq.once('upgrade', clear);
  proxyReq.once('error', clear);
  done.once('close', clear); // 客户端先走了（关页 / 自行放弃）
}

// 转发给实例前去掉浏览器带来的 Cookie：实例里的 nginx / KasmVNC 不认任何 cookie（凭据是上面注入的 Basic auth），
// 原样转发有两个问题——
// 1. Cookie 不按端口隔离：同一个 IP / 域名下别的服务（飞牛自己的界面、其它 NAS 应用）种的 cookie 都会发到面板来。
//    面板（Node，请求头总长上限 16KB）收得下，实例 nginx 单个请求头上限 8KB，超了直接回
//    「400 Request Header Or Cookie Too Large」，桌面打不开（#179 飞牛手机 App）。
// 2. 面板的登录会话 cookie 没必要交给实例容器。
function scrubUpstreamHeaders(proxyReq: ClientRequest) {
  proxyReq.removeHeader('cookie');
}

proxy.on('proxyReq', (proxyReq, req, res) => {
  scrubUpstreamHeaders(proxyReq);
  const auth = (req as any)._wocAuth;
  if (auth) proxyReq.setHeader('authorization', auth);
  // 只盯 noVNC 页面本身：它出不来 = 实例服务卡住。其余资源 / 音频长轮询不计。
  const instId = (req as any)._wocInstId;
  if (instId && (req.url || '').startsWith('/vnc/index.html')) watchUpstream(proxyReq, instId, '桌面页面', res);
});
proxy.on('proxyReqWs', (proxyReq, req, socket) => {
  scrubUpstreamHeaders(proxyReq);
  const auth = (req as any)._wocAuth;
  if (auth) proxyReq.setHeader('authorization', auth);
  // 透传 Sec-WebSocket-Protocol：noVNC 发起连接时带子协议协商头（KasmVNC 校验必需），
  // 但 node-http-proxy 转发 ws 升级时会丢这个头 → 上游 KasmVNC 报
  // 「missing Sec-WebSocket-Protocol header」并返回 404，桌面连不上（noVNC 停在蓝屏/连接中）。
  // 这里显式把客户端的子协议头原样透传给上游。
  const wsp = req.headers['sec-websocket-protocol'];
  if (typeof wsp === 'string' && wsp.trim()) proxyReq.setHeader('sec-websocket-protocol', wsp.trim());
  // 上游（实例 nginx → KasmVNC websockify）回 101 = ws 接收器接受了连接，桌面真正连上。
  // 卡死时这条不会出现（接收器停止 accept），即可定位"卡在面板→实例之间还是实例内部"。
  const instId = (req as any)._wocInstId;
  if (instId) {
    // 只盯 VNC 连接本身（/websockify）；音频桥等其它 ws 不计
    const isVnc = (req.url || '').startsWith('/websockify');
    proxyReq.on('upgrade', (_res: IncomingMessage, proxySocket: Socket) => {
      trackActiveVncSocket(instId, req.socket as Socket);
      appendInstanceLog(instId, '[vnc] 上游已接受(101) · 桌面连接建立');
      // 客户端这侧一断，上游这侧跟着断。http-proxy 只在客户端「正常结束 / 出错」时才关上游，客户端套接字被
      // destroy（keepalive 判死、单连接接管时面板主动断开）时上游原样留着——实例里的 Xvnc 照旧当它在线：
      // 旧镜像（-AlwaysShared）上就是两条连接并存，正是要避免的泄漏 / 卡死条件
      (req.socket as Socket).once('close', () => proxySocket.destroy());
      if (isVnc) watchGreeting(proxySocket, socket as Socket, instId);
    });
    if (isVnc) {
      watchUpstream(proxyReq, instId, '桌面连接（websocket 升级）', socket, () => socket.destroy());
      proxyReq.once('response', (res: IncomingMessage) => {
        if ((res.statusCode || 0) >= 500) void onUpstreamDown(instId, `HTTP ${res.statusCode}`);
      });
    }
  }
});

// 升级成功后 KasmVNC 会立刻发来 RFB 版本号（健康实例几毫秒内就到）。websocket 握手由它单独的线程完成，
// 主循环卡住时照样回 101，接着就再没有任何数据，noVNC 一直停在「连接中」——这种卡死上面的升级超时看不到，
// 也按无应答处理（断开、计数、够数后自愈）。
function watchGreeting(proxySocket: Socket, clientSocket: Socket, instId: string) {
  const timer = setTimeout(() => {
    proxySocket.destroy();
    clientSocket.destroy();
    void onUpstreamHang(instId, '桌面连接（升级后没有任何数据）');
  }, UPSTREAM_HANG_MS);
  const clear = () => clearTimeout(timer);
  proxySocket.once('data', clear);
  proxySocket.once('close', clear);
  clientSocket.once('close', clear);
}

// 上游（面板→实例）套接字 TCP keepalive：客户端断网/切网（WiFi→4G、NAS 休眠）时 TCP 不会主动通知，
// 半开死连接可挂数小时——对 KasmVNC 表现为"幽灵会话"占坑，与新连接并存是历史上 Xvnc 卡死的诱因之一。
// 30s 探测让死连接分钟级被回收，而不是小时级。
proxy.on('open', (proxySocket) => {
  try {
    proxySocket.setKeepAlive(true, 30_000);
  } catch {
    /* ignore */
  }
});
// 兜底：剥掉 KasmVNC 401 的 WWW-Authenticate 头，避免浏览器弹出原生 Basic Auth 登录框。
// 正常路径下我们已注入正确凭据（不会 401）；万一凭据失配，宁可桌面加载失败也绝不把登录弹窗暴露给用户。
proxy.on('proxyRes', (proxyRes) => {
  delete proxyRes.headers['www-authenticate'];
});
// 上游（实例 Web）暂时连不上时，给浏览器导航请求回一个「自动重连」的友好页面，而不是死的纯文本。
// 实例在 创建初始化 / 升级 / 重启 / 内存自愈软重启，以及面板自更新（代理短暂中断）时都会短暂 502，
// 几秒后即恢复；旧版回纯文本"桌面服务暂时不可用"且 iframe 一旦载入它就判 frameLoaded=true、不再重试，
// 用户就卡在黑屏死页（用户反馈的"新版黑屏 桌面服务暂不可用"）。此页每 3s 自动重载，实例一就绪即自动连上；
// 连续约 30s 仍不行才转手动重试，并按 20s 间隔重置计数（区分新一轮故障）。
const UPSTREAM_DOWN_HTML =
  `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">` +
  `<meta name="viewport" content="width=device-width,initial-scale=1"><title>桌面连接中…</title><style>` +
  `html,body{height:100%;margin:0}body{display:flex;align-items:center;justify-content:center;background:#14161c;` +
  `color:#e7eaef;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}.box{text-align:center;` +
  `max-width:340px;padding:24px}.sp{width:34px;height:34px;border:3px solid rgba(255,255,255,.16);border-top-color:#07C160;` +
  `border-radius:50%;margin:0 auto 16px;animation:r 1s linear infinite}@keyframes r{to{transform:rotate(360deg)}}` +
  `.t{font-size:15px;font-weight:600}.s{font-size:13px;color:#969ca6;margin-top:8px;line-height:1.6}.b{margin-top:18px;` +
  `display:none}button{background:#07C160;color:#fff;border:0;border-radius:999px;padding:9px 22px;font-size:14px;cursor:pointer}` +
  `</style></head><body><div class="box"><div class="sp" id="sp"></div><div class="t" id="t">桌面正在启动 / 重连中…</div>` +
  `<div class="s" id="s">实例重启或初始化时会短暂不可用，将自动重连，请稍候。</div>` +
  `<div class="b" id="b"><button onclick="location.reload()">重试</button></div></div><script>(function(){` +
  `function rl(){location.reload()}try{var K='woc_up_retry',now=Date.now(),o={};try{o=JSON.parse(sessionStorage.getItem(K)||'{}')}catch(e){}` +
  `var n=(now-(o.t||0)>20000)?1:((o.n||0)+1);sessionStorage.setItem(K,JSON.stringify({n:n,t:now}));` +
  `if(n<=10){setTimeout(rl,3000)}else{document.getElementById('sp').style.display='none';document.getElementById('b').style.display='block';` +
  `document.getElementById('t').textContent='桌面长时间未就绪';document.getElementById('s').textContent='实例可能在重启或未运行。可继续重试，或用左上角菜单返回主页让管理员检查。'}` +
  `}catch(e){setTimeout(rl,3000)}})();</script></body></html>`;
proxy.on('error', (_err, req, res) => {
  try {
    const r = res as any;
    if (r && typeof r.writeHead === 'function') {
      // 仅对浏览器导航（接受 text/html）回友好自动重连页；JS/CSS/XHR 等子资源回纯文本，避免把 HTML 喂给非页面请求。
      const accept = String((req as any)?.headers?.accept || '');
      if (accept.includes('text/html')) {
        r.writeHead(502, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
        r.end(UPSTREAM_DOWN_HTML);
      } else {
        r.writeHead(502, { 'content-type': 'text/plain; charset=utf-8' });
        r.end('桌面服务暂时不可用');
      }
    } else if (r && typeof r.destroy === 'function') {
      r.destroy();
    }
  } catch {
    /* ignore */
  }
});

// /desktop/:id/rest → rest（剥掉前缀与实例段）。返回 null 表示 url 非法。
function parseDesktopUrl(rawUrl: string): { id: string; rest: string } | null {
  // WebSocket 升级走 raw 'upgrade' 事件，Fastify 的 rewriteUrl 不作用于它，
  // 故经网关的 ws 升级 URL 仍带网关前缀（/app/mike-woc/desktop/<id>/...）。
  // 这里先剥掉网关前缀再匹配，使带前缀（经网关 ws）和无前缀（直连）都能解析。
  // 见 issue：静态页经 rewriteUrl 剥前缀能加载，但 ws 升级被拒「URL 不是合法的实例桌面地址」。
  let url = rawUrl || '';
  if (GATEWAY_PREFIX && url.startsWith(GATEWAY_PREFIX + '/')) url = url.slice(GATEWAY_PREFIX.length);
  else if (GATEWAY_PREFIX && url === GATEWAY_PREFIX) url = '/';
  const m = url.match(/^\/desktop\/([0-9a-f]{6,})(\/.*|\?.*|)?$/);
  if (!m) return null;
  const id = m[1];
  let rest = m[2] || '/';
  if (rest.startsWith('?')) rest = '/' + rest;
  if (rest === '') rest = '/';
  return { id, rest };
}

const desktopHandler = async (req: FastifyRequest, reply: FastifyReply) => {
  const u = currentUser(req);
  if (!u) {
    reply.code(302).header('location', '/login').send();
    return;
  }
  const parsed = parseDesktopUrl(req.raw.url || '');
  if (!parsed || !userCanAccess(u, parsed.id)) {
    reply.code(403).send({ error: '无权访问该实例' });
    return;
  }
  const inst = findInstance(parsed.id)!;
  reply.hijack();
  req.raw.url = parsed.rest;
  (req.raw as any)._wocAuth = basicAuth(inst);
  (req.raw as any)._wocInstId = inst.id;
  const target = await instanceTarget(inst);
  proxy.web(req.raw, reply.raw, { target });
};

app.all('/desktop/:id', desktopHandler);
app.all('/desktop/:id/*', desktopHandler);

// ---------- 静态 SPA + 前端路由回退 ----------
await app.register(fstatic, { root: STATIC_DIR, wildcard: false, index: ['index.html'] });
app.setNotFoundHandler((req, reply) => {
  const url = req.raw.url || '';
  if (url.startsWith('/api') || url.startsWith('/desktop')) {
    return reply.code(404).send({ error: 'not found' });
  }
  // 网关子路径部署：不直接 sendFile（流式绕过 onSend，无法注入），改为读入 index.html、
  // 注入 <base href> 后以字符串 send。前端资源用相对路径（Vite base:'./'），浏览器本会基于
  // 「当前文档 URL」解析——经网关时文档在 /app/<appname>/ 下，但 BrowserRouter 子路由
  // （如 /app/<appname>/settings）会把相对基准带偏。注入绝对 <base href="/app/<appname>/">
  // 把所有相对 URL（资源 + fetch API）锚定到网关前缀，与子路由无关。
  // 8080 直连时 GATEWAY_PREFIX 为空 → base 为 "/"，等于浏览器默认行为，不改直连语义。
  const idxPath = join(STATIC_DIR, 'index.html');
  let html = readFileSync(idxPath, 'utf8');
  const baseHref = GATEWAY_PREFIX ? `${GATEWAY_PREFIX.replace(/\/+$/, '')}/` : '/';
  if (!html.includes('<base ')) {
    const headIdx = html.indexOf('<head>');
    if (headIdx !== -1) {
      html = html.slice(0, headIdx + 6) + `\n    <base href="${baseHref}">` + html.slice(headIdx + 6);
    }
  }
  reply.type('text/html; charset=utf-8').send(html);
});

// <base href> 注入兜底（覆盖所有 HTML 响应）。上面的 notFound handler 只兜 SPA 回退路由；
// 但访问 /（网关把 /app/<appname> 剥成 / 转发进来）时，@fastify/static 的 index:['index.html']
// 直接命中静态文件、不经过 notFound → base 注入被跳过（实测 DOM base=NO_BASE，资源全 404 白屏）。
// 这里用 onSend 兜住所有出口：@fastify/static 的 sendFile 走流式（payload 是 stream 不是 string），
// 故先缓冲、按 content-type 认出 HTML、注入 <base> 再放行。已注入过（notFound 路径）则跳过。
const BASE_HREF = GATEWAY_PREFIX ? `${GATEWAY_PREFIX.replace(/\/+$/, '')}/` : '/';
function injectBase(html) {
  if (html.includes('<base ')) return html;
  const headIdx = html.indexOf('<head>');
  if (headIdx === -1) return html;
  return html.slice(0, headIdx + 6) + `\n    <base href="${BASE_HREF}">` + html.slice(headIdx + 6);
}
app.addHook('onSend', async (req, reply, payload) => {
  const ctype = String(reply.getHeader('content-type') || '');
  if (!ctype.includes('text/html')) return payload;
  let html;
  if (typeof payload === 'string') {
    html = payload;
  } else if (payload && typeof payload.pipe === 'function') {
    // @fastify/static 流式响应：缓冲成字符串才能改写
    const chunks = [];
    for await (const c of payload) chunks.push(Buffer.from(c));
    html = Buffer.concat(chunks).toString('utf8');
  } else {
    return payload;
  }
  if (!html.includes('<div id="root">')) return payload; // 非 SPA 入口页不碰
  const injected = injectBase(html);
  reply.header('content-length', Buffer.byteLength(injected));
  return injected;
});

// ---------- 启动 + WebSocket 升级（同样校验会话） ----------
function parseCookies(header?: string): Record<string, string> {
  const out: Record<string, string> = {};
  if (!header) return out;
  for (const part of header.split(';')) {
    const idx = part.indexOf('=');
    if (idx === -1) continue;
    out[part.slice(0, idx).trim()] = decodeURIComponent(part.slice(idx + 1).trim());
  }
  return out;
}

// ws 拒绝日志限流：key=实例id+原因，60s 内重复的不再落盘。返回 true 表示"本次应被抑制"。
// 目的是既保住可诊断性（每种原因至少留一条），又不让 2s 一次的重连把日志刷爆。
const wsRejectSeen = new Map<string, number>();
function wsRejectThrottled(id: string, reason: string): boolean {
  const key = `${id}|${reason}`;
  const now = Date.now();
  const last = wsRejectSeen.get(key) || 0;
  if (now - last < 60_000) return true;
  wsRejectSeen.set(key, now);
  if (wsRejectSeen.size > 200) {
    for (const [k, t] of wsRejectSeen) if (now - t > 60_000) wsRejectSeen.delete(k);
  }
  return false;
}

await app.ready();

// ⚠️ 监听必须尽早完成：下面的 Docker 启动步骤可能拉 3GB 实例镜像、耗时几分钟。
// 2026-12-24 事故：升级到 1.8.0 后本地没有 1.8.0 实例镜像，启动时 await ensureRunning()
// 触发拉取，listen 被拖到循环之后 → app.sock 一直不存在 → 网关连不上 → 整个应用打不开。
// 顺序改为：路由就绪 → 立刻 listen → 其余全部后台。
const SOCK_PATH = process.env.SOCK_PATH || '';
const listeners = [];
if (SOCK_PATH) {
  const { unlinkSync, existsSync } = await import('node:fs');
  const { createConnection } = await import('node:net');
  // A5 启动自检「bind 失败必须死」：旧版无条件 unlink 再 bind → 与活体面板并发启动时
  // 后起者抢走路径、先起者留僵尸 LISTEN inode（盘上同路径多 inode + 网关连到旧 inode）。
  // 现在：sock 能 connect 上 = 已有活体面板 → 直接退出（fnOS keepalive 之后会拉起
  // 干净实例，收敛比"带病共存"快）；connect 失败 = 陈旧 sock 文件 → unlink 重建。
  const probeLive = await new Promise<boolean>((resolve) => {
    if (!existsSync(SOCK_PATH)) return resolve(false);
    const s = createConnection({ path: SOCK_PATH });
    const done = (r: boolean) => { s.destroy(); resolve(r); };
    s.setTimeout(1000);
    s.on('connect', () => done(true));
    s.on('error', () => done(false));
    s.on('timeout', () => done(false));
  });
  if (probeLive) {
    console.error(`[panel] ${SOCK_PATH} 已有活体面板在监听，拒绝双起，退出`);
    appendPanelLog('ERROR', `启动自检：${SOCK_PATH} 已有活体面板监听 → 本进程退出（防僵尸 LISTEN inode）`);
    process.exit(1);
  }
  if (existsSync(SOCK_PATH)) unlinkSync(SOCK_PATH);
  await app.listen({ path: SOCK_PATH });
  console.log(`[panel] 监听 unix:${SOCK_PATH}`);
  appendPanelLog('INFO', `面板启动 · 监听 unix:${SOCK_PATH}`);
}


app.server.on('upgrade', (req: IncomingMessage, socket: Socket, head: Buffer) => {
  // ⚠️ 这三道闸门此前一律「静默 socket.destroy()」，于是用户侧只看到桌面永远「重连中…」，
  // 而面板/实例日志里一个字都没有 —— issue #124 的诊断包就是这样：iframe 反复加载、
  // 容器里 KasmVNC 连一次 websocket 都没收到，却查不出被谁拦下。故每条拒绝路径都必须留痕。
  const parsed = req.url ? parseDesktopUrl(req.url) : null; // 先解析，好把原因写进对应实例日志
  const reject = (reason: string) => {
    // 客户端 2~4s 重试一次，不限流会把日志刷爆（24h 可达数万行）→ 同实例同类原因 60s 内只记一次
    if (!wsRejectThrottled(parsed?.id || '-', reason)) {
      if (parsed) appendInstanceLog(parsed.id, `[vnc] 连接被拒：${reason}`);
      appendPanelLog('WARN', `远程桌面 ws 被拒：${reason}（url=${req.url || '?'}）`);
    }
    socket.destroy();
  };
  if (isFromInstanceNetwork(req.socket.remoteAddress)) {
    reject(`来自实例专用网络的连接（${req.socket.remoteAddress}），实例不允许访问面板`);
    return;
  }
  // DNS-rebinding gate for WebSocket upgrades (Fastify's onRequest hook does
  // not run on raw upgrades). KasmVNC proxying goes through this path.
  if (SOCK_PATH) {
    // unix socket 直连：本机专用，无 DNS-rebinding 风险，与 HTTP onRequest 短路一致
    // （fnOS 网关经 socket 反代时 Host=server.local 不在白名单，须放行）
  } else if (!isRequestHostAllowed(req.headers.host, req.headers['x-forwarded-host'], ALLOWED_HOSTS)) {
    const xfh = req.headers['x-forwarded-host'];
    reject(
      `Host 不在白名单（host=${parseHost(req.headers.host) || '(空)'}、x-forwarded-host=${
        (Array.isArray(xfh) ? xfh[0] : xfh) || '(无)'
      }）。反代/公网域名部署请把该域名加入 PANEL_ALLOWED_HOSTS 后用 docker compose up -d 重建面板`,
    );
    return;
  }
  if (!parsed) {
    reject(`URL 不是合法的实例桌面地址（${req.url || '(空)'}）`);
    return;
  }
  // ws 升级认证（方案 A 网关单入口）：与 HTTP 的 currentUser 一致，优先认飞牛网关注入的
  // X-Trim-* 身份 Header（官方文档：通过网关建立的 WebSocket 连接也会获得同样身份上下文）。
  // 之前这里只认 woc_sess cookie，但经网关时 cookie 未必随 ws 升级透传 → 一直「会话无效」被拒、VNC 连不上。
  // 回退分支用 parseCookies 手动解析（此处 req 是原生 IncomingMessage，没有 Fastify 的 req.cookies）。
  const wsGwName = req.headers['x-trim-username'];
  let u: User | null = null;
  if (typeof wsGwName === 'string' && wsGwName.trim()) {
    const gw = ensureGatewayUser(wsGwName.trim(), req.headers['x-trim-isadmin'] === 'true');
    if (!gw.disabled) u = gw;
  } else {
    const cookies = parseCookies(req.headers.cookie);
    const s = getSession(cookies[COOKIE]);
    if (s) {
      const cu = findById(s.userId);
      if (cu && !cu.disabled) u = cu;
    }
  }
  if (!u || !userCanAccess(u, parsed.id)) {
    // 分清三种：没网关身份也没带 cookie（多为反代吞了 Cookie 头）/ 会话过期 / 有登录但无该实例权限
    const hasSess = typeof wsGwName === 'string' && wsGwName.trim()
      ? '网关身份'
      : (req.headers.cookie || '').includes(COOKIE) ? '有 woc_sess' : '无 woc_sess';
    const why = u
      ? `用户「${(u as any).username}」无权访问该实例`
      : hasSess === '网关身份'
        ? '网关身份对应的用户已被禁用'
        : hasSess === '无 woc_sess'
          ? '请求未携带会话 cookie（若用了反代，请确认它透传 Cookie 头且未改写路径）'
          : '会话已过期或无效，请重新登录';
    reject(why);
    return;
  }
  const inst = findInstance(parsed.id)!;
  // 桌面连接（/websockify）带着页面的查看者标识（woc_viewer，见「单连接」）：取出来、从转发地址里去掉。
  // 已被别处接管的页面（它的 noVNC 在自动重连）直接拒绝，免得把正在用的那一处踢掉；音频桥等其它 ws 不参与。
  let viewer: string | null = null;
  const isVnc = parsed.rest.startsWith('/websockify');
  if (isVnc) {
    const q = new URL(parsed.rest, 'http://x');
    const v = q.searchParams.get('woc_viewer');
    q.searchParams.delete('woc_viewer');
    parsed.rest = q.pathname + q.search;
    viewer = v && VIEWER_ID_RE.test(v) ? v : null;
    if (supersededBy(inst.id, viewer)) {
      if (!wsRejectThrottled(inst.id, 'superseded')) {
        appendInstanceLog(inst.id, '[vnc] 已被别处接管的页面在自动重连，已拒绝（该页面会提示「在这里继续使用」）');
      }
      socket.end('HTTP/1.1 409 Conflict\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
      return;
    }
  }
  req.url = parsed.rest;
  (req as any)._wocAuth = basicAuth(inst);
  (req as any)._wocInstId = inst.id;
  // 远程桌面连接日志：记录每次 ws 连接尝试 / 上游接受(在 proxyReqWs 里) / 失败 / 关闭时长。
  // 与实例容器内 KasmVNC 的 "got client connection" 按时间对齐，即可看出卡在哪一段。
  const ip = (req.socket && req.socket.remoteAddress) || '?';
  const uname = (u as any).username || '?';
  // 没带标识的（面板升级前打开、还没刷新的旧页面）每条连接当一个新页面：能接管，但挡不住它重连
  if (isVnc) attachViewer(inst.id, viewer || `anon-${randomUUID()}`, u, deviceLabel(req.headers['user-agent']), socket);
  appendInstanceLog(inst.id, `[vnc] 连接尝试 user=${uname} ip=${ip}`);
  // 客户端侧 TCP keepalive（与上游侧成对，见 proxy.on('open')）：及时回收断网客户端留下的半开死连接
  try {
    socket.setKeepAlive(true, 30_000);
  } catch {
    /* ignore */
  }
  const t0 = Date.now();
  socket.on('close', () => appendInstanceLog(inst.id, `[vnc] 连接关闭（持续 ${Math.round((Date.now() - t0) / 1000)}s）`));
  // 方案 A（本地定制，ipvlan 单网卡必需）：反代目标实时查 docker.sock 拿 woc-lan 容器 IP（2s 缓存），upgrade 回调同步 → 异步解析 target；
  // 上游 v1.7.1 改为同步容器名直连（单 bridge 假设），与 ipvlan 不兼容，故保留异步方案，并合入上游 ECONNREFUSED→onUpstreamDown 自愈计数。
  instanceTarget(inst).then(async (target) => {
    // 手动管道：完整控制上游 upgrade 请求的头（含 Sec-WebSocket-Protocol / authorization / cookie），
    // 绕开 http-proxy proxy.ws() 丢 Sec-WebSocket-Protocol 头导致 KasmVNC 404 的问题。
    const extra: Record<string, string> = {};
    const auth = (req as any)._wocAuth;
    if (auth) extra['authorization'] = auth;
    const wsp = req.headers['sec-websocket-protocol'];
    if (typeof wsp === 'string' && wsp.trim()) extra['sec-websocket-protocol'] = wsp.trim();
    const ua = req.headers['user-agent'];
    if (typeof ua === 'string') extra['user-agent'] = ua;
    const ck = req.headers['cookie'];
    if (typeof ck === 'string') extra['cookie'] = ck;
    await manualWsPipe(target, req, socket, head, extra, inst.id);
  }).catch((e: any) => {
    appendInstanceLog(inst.id, `[vnc] 解析目标失败：${e?.message || e}`);
    socket.destroy();
  });
});

// 监听已在上面完成，这里全部后台执行：任何一步卡住（最典型是拉实例镜像）都不再影响面板可用性。
void (async () => {
  // 下面的启动步骤都要连 Docker：socket-proxy 加固部署下代理可能比面板晚几秒就绪，先等它
  await waitForDocker();
  // 上次整卷恢复被面板重启打断的，先收尾再拉起实例
  await recoverInterruptedRestores(listInstances());
  // 版本兜底：若面板偏好的「同版本实例镜像 tag」不可达则回退 :latest（见 docker.ts）。
  // 须在实例检测/升级/启动之前解析好，否则升级指示器会因指向不存在的 tag 而恒空。
  await resolveInstanceImage().catch(() => {});
  // 探测面板网络 + 重启后把已登记实例的容器拉起来
  await ensureNetwork().catch(() => {});
  for (const pub of listInstances()) {
    const inst = findInstance(pub.id)!;
    // 上次创建没成功的实例不在这里自动重试：重试多半又要拉镜像，会把面板开始监听拖上好几分钟（期间整个面板打不开）。
    // 卡片会显示「创建失败」，等管理员点重试；容器其实已经建好了（创建途中面板重启）就清掉标记照常拉起。
    if (inst.createError) {
      if ((await instanceRuntime(inst)) === 'missing') {
        appendPanelLog('WARN', `实例「${inst.name}」(id=${inst.id}) 上次创建没成功（${inst.createError}），启动时不自动重试，等管理员在卡片上点「重试创建」`);
        if (inst.createError === PENDING_CREATE.summary) appendInstanceLog(inst.id, `${PENDING_CREATE.summary}，等管理员点「重试创建」`);
        continue;
      }
      setInstanceCreateError(inst.id, null);
    }
    try {
      await ensureRunning(inst);
    } catch (e: any) {
      app.log.warn(`[instance] 启动实例 ${pub.id} 失败: ${e?.message || e}`);
    }
  }
})().catch((e: any) => app.log.warn(`[boot] 实例自启失败: ${e?.message || e}`));
// 体检：和面板不在同一网络的实例（旧版探测失败时建到 bridge 的，#103）在面板日志里点名，只提示不动实例
void checkInstanceNetworks(listInstances()).catch(() => {});
watchInstanceNetwork();

// 启动时清一次旧版本 woc 镜像：面板自更新会留下旧的 woc-panel 镜像（helper 用新镜像重建面板后，
// 旧镜像不再被任何容器引用，但带 tag 不是 dangling，清不掉）——在这里回收，也作为周期性兜底。
// 延迟 30s 执行，避开启动高峰（拉实例镜像 / 起容器）。
setTimeout(() => void pruneOldWocImages(), 30_000).unref();

// Watchdog：KasmVNC/Xvnc 长跑会泄漏（实测 24h 可达 ~9 GiB），小内存机器会被拖垮。
// 两档阈值，按"是否有人在用"决定时机：
//   soft：mem >= soft 且当前无活跃会话 → 主动重启（柔和自愈，不打扰）
//   hard：mem >= hard → 无视会话强制重启（防止 OOM）
// 优先级 hard > soft。两档阈值可在面板"管理 → 实例卡片 → 安全"按钮里单实例覆盖；缺省走 env。
//
// env 默认（可被 per-instance 覆盖）：
//   WOC_INSTANCE_MEM_SOFT_MB    soft 阈值；默认 1500
//   WOC_INSTANCE_MEM_HARD_MB    hard 阈值；默认 2500（也兼容旧名 WOC_INSTANCE_MEM_LIMIT_MB）
//   WOC_WATCHDOG_INTERVAL_SEC   巡检间隔秒；默认 300（5 分钟），最小 60；0 关闭整个 watchdog
//   WOC_WATCHDOG_HEALTH_FAILS   VNC 响应性探测：连续无响应几次才重启；默认 0=关闭该探测（仅保留内存自愈）
const DEFAULT_SOFT_MB = Math.max(0, Number(process.env.WOC_INSTANCE_MEM_SOFT_MB ?? 1500));
const DEFAULT_HARD_MB = Math.max(
  0,
  Number(process.env.WOC_INSTANCE_MEM_HARD_MB ?? process.env.WOC_INSTANCE_MEM_LIMIT_MB ?? 2500),
);
const WATCHDOG_INTERVAL_SEC = Math.max(60, Number(process.env.WOC_WATCHDOG_INTERVAL_SEC ?? 300));
// VNC 响应性探测默认关闭（=0）。实测健康实例 ~1ms 响应，但偶发宿主级 CPU/IO 争用（如同机重 docker build）
// 会让探测超时被误判为 stall 而重启正常实例，故默认不启用；需要时设为正整数 N（连续 N 次无响应才重启）开启。
const HEALTH_FAIL_LIMIT = Math.max(0, Number(process.env.WOC_WATCHDOG_HEALTH_FAILS ?? 0));
const WATCHDOG_ENABLED = WATCHDOG_INTERVAL_SEC > 0 && (DEFAULT_SOFT_MB > 0 || DEFAULT_HARD_MB > 0);

// 单实例生效阈值：per-instance 覆盖优先；为 undefined 则用 env 默认。
function effectiveLimits(inst: Instance): { soft: number; hard: number } {
  return {
    soft: inst.memSoftLimitMB ?? DEFAULT_SOFT_MB,
    hard: inst.memHardLimitMB ?? DEFAULT_HARD_MB,
  };
}

// “当前有人在远程会话”同时看两类信号：VNC WebSocket 表示仍在观看，控制权心跳表示最近
// 有键鼠操作。Chrome 后台标签页会停止交互心跳，但只要桌面连接仍在，就不能做 soft 重启。
function hasActiveSession(id: string): boolean {
  if (activeVncViewerCount(id) > 0) return true;
  const h = controlHolders.get(id);
  return !!h && Date.now() - h.at <= CONTROL_TTL;
}

if (WATCHDOG_ENABLED) {
  const recovering = new Set<string>(); // 防重入：自愈期间跳过本实例
  const healthFails = new Map<string, number>(); // id → 连续无响应次数（仅 HEALTH_FAIL_LIMIT>0 时启用）

  const recover = async (inst: Instance, reason: string, detail: string) => {
    recovering.add(inst.id);
    app.log.warn(`[watchdog] ${inst.containerName} ${detail}`);
    appendInstanceLog(inst.id, `[看门狗] 自愈重启（${reason}）：${detail}`);
    appendPanelLog('WARN', `[看门狗] 实例「${inst.name}」(id=${inst.id}) 自愈重启（${reason}）：${detail}`);
    try {
      await stopInstance(inst);
      await runInstance(inst, { keepImage: true }); // 自愈幂等：沿用当前镜像，绝不因本地 :latest 变了就隐式升级
      healthFails.delete(inst.id);
      app.log.info(`[watchdog] ${inst.containerName} 自愈完成（${reason}）`);
    } catch (e: any) {
      appendPanelLog('ERROR', `[看门狗] 实例「${inst.name}」(id=${inst.id}) 自愈失败（${reason}）：${e?.message || e}`);
      app.log.error(`[watchdog] ${inst.containerName} 自愈失败（${reason}）: ${e?.message || e}`);
    } finally {
      recovering.delete(inst.id);
    }
  };

  const tick = async () => {
    for (const pub of listInstances()) {
      const inst = findInstance(pub.id);
      if (!inst || recovering.has(inst.id)) continue;
      try {
        if ((await instanceRuntime(inst)) !== 'running') {
          healthFails.delete(inst.id);
          continue;
        }
        // 1) 内存阈值自愈（既有）：hard 强制 / soft 仅在无人会话时
        const mb = await instanceMemoryMB(inst);
        if (mb > 0) {
          const { soft, hard } = effectiveLimits(inst);
          const active = hasActiveSession(inst.id);
          const viewers = activeVncViewerCount(inst.id);
          if (hard > 0 && mb >= hard) {
            await recover(inst, 'hard', `mem=${mb}MiB ≥ hard=${hard}MiB，强制重启（active=${active}, viewers=${viewers}）`);
            continue;
          }
          if (soft > 0 && mb >= soft && !active) {
            await recover(inst, 'soft', `mem=${mb}MiB ≥ soft=${soft}MiB 且无活跃会话，柔和重启`);
            continue;
          }
          if (soft > 0 && mb >= soft && active) {
            app.log.info(`[watchdog] ${inst.containerName} mem=${mb}MiB ≥ soft=${soft}MiB 但用户在使用，延后（viewers=${viewers}）`);
          }
        }
        // 2) 响应性自愈：探测 VNC 是否还能提供页面；连续 N 次无响应 → 重启。
        //    应对"进程没死、显示在线，但 I/O/服务 stall 读不出 VNC 文件、永远卡在正在连接桌面"。
        //    默认关闭（HEALTH_FAIL_LIMIT=0）：偶发宿主级争用会误判健康实例为 stall；需要时用 env 开启。
        if (HEALTH_FAIL_LIMIT > 0) {
          const healthy = await instanceHttpHealthy(inst);
          if (healthy) {
            healthFails.delete(inst.id);
            continue;
          }
          const fails = (healthFails.get(inst.id) || 0) + 1;
          healthFails.set(inst.id, fails);
          app.log.warn(`[watchdog] ${inst.containerName} VNC 无响应（连续 ${fails}/${HEALTH_FAIL_LIMIT}）`);
          if (fails >= HEALTH_FAIL_LIMIT) {
            await recover(inst, 'unresponsive', `VNC 连续 ${fails} 次无响应（疑似 I/O/服务 stall），自愈重启`);
          }
        }
      } catch (e: any) {
        app.log.warn(`[watchdog] ${pub.id} 检查异常: ${e?.message || e}`);
      }
    }
  };
  setInterval(() => void tick(), WATCHDOG_INTERVAL_SEC * 1000).unref();
  console.log(
    `[watchdog] 已启用 · soft=${DEFAULT_SOFT_MB} MiB · hard=${DEFAULT_HARD_MB} MiB · 间隔=${WATCHDOG_INTERVAL_SEC}s · VNC响应性探测=${HEALTH_FAIL_LIMIT > 0 ? `连续${HEALTH_FAIL_LIMIT}次` : '关闭'}`,
  );
}

// 方案 A 网关单入口：TCP 8080 直连转发器已移除。面板唯一监听面 = unix socket（app.sock），
// 外部访问一律经飞牛统一网关（见 ui/config 的 gatewaySocket/gatewayPrefix）。不再暴露 TCP 端口，
// 身份一律由网关注入的 X-Trim-* Header 提供（见 currentUser）。端口常量 PORT/HOST 保留仅作兼容，
// 不再用于监听（cmd/main 仍 export 但面板不 bind）。撤兜底后 8080 直连 IP:8080 与手机反代老入口失效，
// 桌面图标经 ui/config 的 gatewayPrefix=/app/mike-woc 走网关，登录页另有「通过 NAS 登录」按钮重新触发免登。
startUpdateChecker(); // 后台检测新版（best-effort，失败静默）
// 日志保留期清理：启动后跑一次 + 每 24h 一次，删除超过一年的日志行（unref 不阻止退出）。
pruneOldLogs();
setInterval(() => pruneOldLogs(), 24 * 60 * 60 * 1000).unref();
