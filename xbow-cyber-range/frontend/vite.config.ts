import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    host: "0.0.0.0",
    // 严格端口：被占用时直接报错而不是静默漂移到 5174（否则外部端口预检与
    // 就绪检查都会被误导）。
    strictPort: true,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        ws: true,
      },
    },
  },
  // `vite preview` 用构建产物 dist 提供服务（无需 nginx 的生产入口）。
  // 与 dev 使用同一端口和 /api 代理（含 WebSocket 终端），保证前端地址不变。
  preview: {
    port: 5173,
    host: "0.0.0.0",
    strictPort: true,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        ws: true,
      },
    },
  },
});
