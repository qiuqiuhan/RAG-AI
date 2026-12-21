import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import LibraryView from './views/LibraryView.vue'
import StatsView from './views/StatsView.vue'
import GraphView from './views/GraphView.vue'
import ManageView from './views/ManageView.vue'
import SettingsView from './views/SettingsView.vue'
import SystemView from './views/SystemView.vue'
import { reportClientError } from './api'
import './styles.css'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'library', component: LibraryView },
    { path: '/stats', name: 'stats', component: StatsView },
    // 星云图谱在旧版里是整窗画布，右侧助手让位（meta.full）
    { path: '/graph', name: 'graph', component: GraphView, meta: { full: true } },
    { path: '/manage', name: 'manage', component: ManageView },
    { path: '/settings', name: 'settings', component: SettingsView },
    { path: '/system', name: 'system', component: SystemView },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

const app = createApp(App)

/* 前端异常统一上报到后端 error.log，在「系统设置 → 运行日志」里和接口报错一起看 */
const reported = new Map()
function reportError(source, err) {
  const message =
    (err && (err.message || String(err))) ||
    '未知前端错误'
  const key = `${source}|${message}`
  const now = Date.now()
  if (reported.has(key) && now - reported.get(key) < 3000) return
  if (reported.size > 30) reported.clear()
  reported.set(key, now)
  reportClientError({
    source,
    message: String(message).slice(0, 500),
    stack: err && err.stack ? String(err.stack) : '',
    route: `${location.pathname}${location.search}`,
  })
}

app.config.errorHandler = (err, _instance, info) => {
  console.error(err)
  reportError(`vue:${info || 'error'}`, err)
}

window.addEventListener('error', (event) => {
  reportError('window.error', event.error || { message: event.message, stack: event.filename ? `${event.filename}:${event.lineno}:${event.colno}` : '' })
})

window.addEventListener('unhandledrejection', (event) => {
  reportError('unhandledrejection', event.reason)
})

app.use(router).mount('#app')
