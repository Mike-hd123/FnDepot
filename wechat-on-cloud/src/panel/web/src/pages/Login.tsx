import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../auth';
import { api } from '../api';
import { PasswordInput } from '../ui';

// 记住上次登录用户名：退出时由 auth.tsx 写入，下次进登录页预填。
// 用 localStorage 而非 woc_sess cookie——退出已清会话 cookie，这里只留「是谁」这个非敏感提示。
export const LAST_USER_KEY = 'woc_last_username';
export function rememberLastUser(name: string) {
  try {
    if (name) localStorage.setItem(LAST_USER_KEY, name);
  } catch {
    /* 隐私模式：忽略 */
  }
}
function readLastUser(): string {
  try {
    return localStorage.getItem(LAST_USER_KEY) || '';
  } catch {
    return '';
  }
}

export default function Login() {
  const { login, refresh } = useAuth();
  const nav = useNavigate();
  const [username, setUsername] = useState(() => readLastUser());
  const [password, setPassword] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const [nasBusy, setNasBusy] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr('');
    setBusy(true);
    try {
      await login(username.trim(), password);
      nav('/', { replace: true });
    } catch (e: any) {
      setErr(e.message || '登录失败');
    } finally {
      setBusy(false);
    }
  };

  // 通过 NAS 登录：调后端 /api/auth/nas，后端读飞牛统一网关注入的可信身份 Header
  // （X-Trim-Username/Isadmin）确定性建面板会话并签 cookie，成功即进面板。这是「复用 NAS
  // 登录态」的正规用法——不靠刷新页面赌缓存。经网关访问时一键回面板；无 NAS 登录态（如
  // 独立浏览器直连，已无此入口）时后端返 401，这里提示改走账号密码。
  const nasLogin = async () => {
    setErr('');
    setNasBusy(true);
    try {
      await api.nas();
      // 关键：/api/auth/nas 已签 woc_sess cookie，但 useAuth 的 user 仍是退出时的 null。
      // 必须显式 refresh() 重读会话更新 context，否则 nav('/') 后 RequireAuth 见 user=null 又弹回登录页。
      await refresh();
      nav('/', { replace: true });
    } catch (e: any) {
      setErr(e.message || 'NAS 登录失败');
    } finally {
      setNasBusy(false);
    }
  };

  return (
    <div className="center-screen login-screen">
      <div className="login-wrap">
        <form className="card login-card" onSubmit={submit}>
          <div className="brand">
            <div className="brand-logo">
              <img src="favicon.svg" alt="" />
            </div>
            <h1>云微</h1>
            <p className="muted">登录以访问 NAS 上的微信</p>
          </div>
          <input
            className="input"
            placeholder="用户名"
            aria-label="用户名"
            autoCapitalize="off"
            autoCorrect="off"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
          <PasswordInput placeholder="密码" autoComplete="current-password" value={password} onChange={setPassword} />
          {err && <div className="error">{err}</div>}
          <button className="btn btn-primary" disabled={busy || !username || !password}>
            {busy ? '登录中…' : '登录'}
          </button>
          <button type="button" className="btn btn-ghost nas-login-btn" onClick={nasLogin} disabled={nasBusy || busy}>
            {nasBusy ? '正在通过 NAS 登录…' : '通过 NAS 登录'}
          </button>
        </form>
        <div className="login-foot">服务端微信 · 多端共享 · 建议仅在内网 / 可信网络访问</div>
      </div>
    </div>
  );
}
