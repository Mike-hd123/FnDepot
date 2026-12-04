import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';
import { api, type PanelUser } from './api';

interface AuthCtx {
  user: PanelUser | null;
  loading: boolean;
  refresh: () => Promise<void>;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const Ctx = createContext<AuthCtx>(null!);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<PanelUser | null>(null);
  const [loading, setLoading] = useState(true);

  const refresh = async () => {
    try {
      const { user } = await api.me();
      setUser(user);
    } catch {
      setUser(null);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    refresh();
  }, []);

  const login = async (username: string, password: string) => {
    const { user } = await api.login(username, password);
    setUser(user);
  };

  const logout = async () => {
    // 退出前记住用户名，下次进登录页预填（见 pages/Login.tsx readLastUser）
    if (user?.username) {
      try {
        localStorage.setItem('woc_last_username', user.username);
      } catch {
        /* 隐私模式：忽略 */
      }
    }
    await api.logout().catch(() => {});
    setUser(null);
  };

  return <Ctx.Provider value={{ user, loading, refresh, login, logout }}>{children}</Ctx.Provider>;
}

export const useAuth = () => useContext(Ctx);
