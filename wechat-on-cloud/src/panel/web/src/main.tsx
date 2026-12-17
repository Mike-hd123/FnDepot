import React from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import App from './App';
import './styles.css';

// PWA 更新即时生效：vite-plugin-pwa 用 autoUpdate + skipWaiting + clientsClaim，新版本会立即接管，
// 但当前页仍显示已加载的旧资源，需再刷一次才生效——这正是"改了却还看旧界面"的根源。这里监听 SW 接管，
// 在"本来已有 SW 在控制"（即一次更新，而非首次安装）时自动重载一次，让更新一刷即生效。
if ('serviceWorker' in navigator) {
  const hadController = !!navigator.serviceWorker.controller;
  let reloaded = false;
  navigator.serviceWorker.addEventListener('controllerchange', () => {
    if (reloaded || !hadController) return;
    reloaded = true;
    window.location.reload();
  });
}

// React Router 的 basename 必须跟实际访问子路径一致，否则网关模式下路由全失效：
// 经飞牛统一网关时 URL 是 /app/mike-woc/i/<id>，但 BrowserRouter 默认以为 base 是 "/"，
// 于是路由 /i/:id 去匹配 /app/mike-woc/i/<id> 匹配不上 → 落到 path="*" → 点「进入」被弹回主页。
// 这里运行时从后端注入的 <base href> 读真实 base（网关=/app/mike-woc/、直连=/），规范化后传给 Router。
function routerBasename(): string {
  const b = document.querySelector('base')?.getAttribute('href') || '/';
  const p = '/' + b.replace(/\/+$/, '');
  return p === '/' ? '' : p; // 根路径时给空串（BrowserRouter 默认行为），子路径给 /app/mike-woc
}

createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <BrowserRouter basename={routerBasename()}>
      <App />
    </BrowserRouter>
  </React.StrictMode>,
);
