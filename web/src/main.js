import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import LibraryView from './views/LibraryView.vue'
import StatsView from './views/StatsView.vue'
import GraphView from './views/GraphView.vue'
import ManageView from './views/ManageView.vue'
import BrowseView from './views/BrowseView.vue'
import SettingsView from './views/SettingsView.vue'
import SystemView from './views/SystemView.vue'
import RemoteView from './views/RemoteView.vue'
import { reportClientError } from './api'
import { state } from './store'
import './styles.css'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'library', component: LibraryView },
    { path: '/remote', name: 'remote', component: RemoteView },
    { path: '/stats', name: 'stats', component: StatsView },
    // 星云图谱在旧版里是整窗画布，右侧助手让位（meta.full）
    { path: '/graph', name: 'graph', component: GraphView, meta: { full: true } },
    { path: '/manage', name: 'manage', component: ManageView },
    // 数据源配置已经并进「系统设置 → 数据源」标签页，旧链接直接转过去
    { path: '/sources', redirect: { path: '/system', query: { tab: 'sources' } } },
    // 数据浏览：左边选源、右边看内容，单条 / 整页把内容同步进知识库
    { path: '/browse', name: 'browse', component: BrowseView },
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
  /* 渲染函数一抛错，Vue 会把整棵子树卸掉，界面看上去就是「一片空白、什么都不显示」。
     必须把这句写进页面顶部的错误条，用户才有东西可看、可重试，而不是对着白屏猜。 */
  state.error = `界面渲染出错（${info || 'error'}）：${(err && err.message) || '未知错误'}`
}

window.addEventListener('error', (event) => {
  reportError('window.error', event.error || { message: event.message, stack: event.filename ? `${event.filename}:${event.lineno}:${event.colno}` : '' })
})

window.addEventListener('unhandledrejection', (event) => {
  reportError('unhandledrejection', event.reason)
  const reason = event.reason
  const message = (reason && (reason.message || String(reason))) || ''
  /* 接口层漏 catch 的失败同样别静默：没人处理就顶到页面上，避免「数据没来所以整块空着」 */
  if (message && !/AbortError|aborted/i.test(message) && !state.error) {
    state.error = `请求出错：${message}`
  }
})

app.use(router).mount('#app')
