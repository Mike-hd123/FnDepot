import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { VitePWA } from 'vite-plugin-pwa';

// 开发时把 /api 与 /desktop 代理到本地后端（npm run dev 时用）
const BACKEND = process.env.BACKEND || 'http://localhost:8080';

export default defineConfig({
  // base 用相对路径：面板经飞牛统一网关部署在子路径 /app/<appname> 下，绝对路径 /assets/...
  // 会被浏览器解析成 http://host/assets/...（丢网关前缀）→ 网关 404 → React 资源加载不到 → 白屏。
  // 相对路径 + 后端注入的 <base href="/app/<appname>/">（见 index.ts onSend 钩子）共同把资源
  // 锚定到网关前缀；8080 直连（根路径）下 <base> 为 "/"，相对路径同样成立，两种模式通吃。
  base: './',
  plugins: [
    react(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.svg', 'icon-180.png'],
      manifest: {
        name: '云微',
        short_name: '云微',
        description: '在浏览器访问 NAS 上的微信',
        lang: 'zh-CN',
        theme_color: '#07C160',
        background_color: '#ffffff',
        display: 'standalone',
        // start_url 相对 manifest 所在目录（经网关时= /app/<appname>/），不再写死根路径
        start_url: './',
        icons: [
          { src: 'icon-192.png', sizes: '192x192', type: 'image/png' },
          { src: 'icon-512.png', sizes: '512x512', type: 'image/png' },
          { src: 'icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
        ],
      },
      workbox: {
        // 桌面反代与 API 不能被 SW 拦截
        // 注意不能锚定行首：经飞牛网关时真实路径是 /app/<appname>/desktop/...（带前缀）。
        // 旧写法 /^\/desktop/ 匹配不上网关前缀路径 → SW 的 NavigationRoute 把 VNC 页
        // （.../desktop/<id>/vnc/index.html）当 SPA 导航、返回缓存的面板 index.html，
        // 导致 iframe 里套面板首页、noVNC 加载不到、点进入连不上桌面。改成匹配路径中任意
        // 位置的 /desktop/（不带 ^），同时覆盖网关前缀和 8080 直连两种部署。
        navigateFallbackDenylist: [/\/desktop\//, /^\/api/],
        // 新版本立即接管 + 清理旧缓存，避免更新后仍跑旧代码（硬刷新绕不过 SW）
        clientsClaim: true,
        skipWaiting: true,
        cleanupOutdatedCaches: true,
      },
    }),
  ],
  server: {
    proxy: {
      '/api': BACKEND,
      '/desktop': { target: BACKEND, ws: true },
    },
  },
  build: { outDir: 'dist' },
});
