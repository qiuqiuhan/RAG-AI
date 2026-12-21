import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 前端只做界面，所有数据都走仓库根目录的 api.py（默认 127.0.0.1:8600）。
// 开发时用代理绕开跨域；打包后可以交给 nginx 或 FastAPI 静态目录托管。
export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.VITE_API_TARGET || 'http://127.0.0.1:8600',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
  },
})
