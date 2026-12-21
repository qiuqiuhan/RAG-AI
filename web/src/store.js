import { computed, reactive, readonly } from 'vue'
import { api } from './api'

/** 首帧就带着上次的收展状态，避免刷新时侧栏先展开再滑回去 */
function readRail() {
  try {
    return localStorage.getItem('myrag_rail') === '1'
  } catch (err) {
    return false
  }
}

/** 右侧 AI 助手是否收起成小条；默认展开 */
function readAssistantCollapsed() {
  try {
    return localStorage.getItem('myrag_assistant_collapsed') === '1'
  } catch (err) {
    return false
  }
}

/**
 * 全局工作区状态：健康状态、知识库、文档、统计。
 * 页面只读 state + 调 loadXxx()，不各自 fetch，避免三栏数据不一致。
 */
const state = reactive({
  booted: false,
  loading: false,
  error: '',
  health: null,
  kbs: [],
  activeKb: '',
  docs: [],
  stats: null,
  graph: null,
  ops: null,
  /** 后端运行时设置：检索参数（top_k / min_score / mode）、切片策略等 */
  settings: null,
  /** 个人资料：侧栏左上角头像（data URI）与名称 */
  profile: { name: 'MyRAG AI', avatar: '' },
  graphLoading: false,
  filter: 'all',
  statusFilter: 'all',
  query: '',
  toast: '',
  /** 侧栏收起成图标轨道（旧版那个「收起侧栏」按钮就是干这个的） */
  rail: readRail(),
  /** 右侧 AI 助手收起成一条窄栏，点一下再展开 */
  assistantCollapsed: readAssistantCollapsed(),
  /** 命令面板里点某份文档后，首页据此直接打开预览 */
  focusDoc: '',
})

let toastTimer = 0

export function notify(text) {
  state.toast = text
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => (state.toast = ''), 2400)
}

async function guard(fn) {
  try {
    state.error = ''
    await fn()
  } catch (err) {
    state.error = err.message || String(err)
  }
}

export async function loadWorkspace() {
  state.loading = true
  await guard(async () => {
    const [health, kb, cfg, profile] = await Promise.all([
      api.health(),
      api.knowledgeBases(),
      // 旧后端没有 /settings 时不影响整个工作区加载
      api.settings().catch(() => null),
      api.profile().catch(() => null),
    ])
    state.health = health
    state.kbs = kb.knowledge_bases || []
    state.activeKb = kb.active || (state.kbs[0] && state.kbs[0].id) || ''
    state.settings = cfg
    if (profile) state.profile = profile
    const [docs, stats] = await Promise.all([api.documents(), api.stats(7)])
    state.docs = docs.documents || []
    state.stats = stats
  })
  state.loading = false
  state.booted = true
}

/** 只刷新健康状态（切换模型后更新「生成模型」显示，不必重拉文档） */
export async function refreshHealth() {
  try {
    state.health = await api.health()
  } catch (err) {
    /* 静默失败：下次进页面还会重新拉 */
  }
}

/** 刷新个人资料（上传 / 恢复默认头像后更新侧栏） */
export async function refreshProfile() {
  try {
    state.profile = await api.profile()
  } catch (err) {
    /* 静默失败：下次刷新页面还会重新拉 */
  }
}

export async function reloadDocs() {
  await guard(async () => {
    const [docs, stats] = await Promise.all([api.documents(), api.stats(7)])
    state.docs = docs.documents || []
    state.stats = stats
  })
}

/** 知识图谱：一次拉全量（实体 + 关系），布局和筛选在页面里做。 */
export async function loadGraph() {
  state.graphLoading = true
  await guard(async () => {
    state.graph = await api.graph()
  })
  state.graphLoading = false
}

/** 索引健康度：文档数、待重建数量、索引是否为空。 */
export async function loadOps() {
  await guard(async () => {
    state.ops = await api.ops()
  })
}

export async function switchKb(id) {  if (id === state.activeKb) return
  await guard(async () => {
    await api.activateKb(id)
    await loadWorkspace()
  })
}

export async function removeDoc(doc) {
  await guard(async () => {
    await api.deleteDoc(doc.id)
    await reloadDocs()
    notify(`已删除「${doc.name}」`)
  })
}

export async function uploadFiles(fileList) {
  const files = Array.from(fileList || [])
  if (!files.length) return
  state.loading = true
  await guard(async () => {
    for (const file of files) {
      await api.upload(file)
      notify(`已导入「${file.name}」`)
    }
    await reloadDocs()
  })
  state.loading = false
}

export const TYPE_META = {
  pdf: { label: 'PDF', tone: 'pdf' },
  word: { label: 'Word', tone: 'word' },
  text: { label: '文本', tone: 'text' },
  sheet: { label: '表格', tone: 'sheet' },
  image: { label: '图片', tone: 'image' },
  video: { label: '视频', tone: 'image' },
  audio: { label: '音频', tone: 'image' },
}

export const FILTERS = [
  { key: 'all', label: '全部文档' },
  { key: 'pdf', label: 'PDF' },
  { key: 'word', label: 'Word' },
  { key: 'text', label: '文本' },
  { key: 'sheet', label: '表格' },
  { key: 'image', label: '图片' },
]

export const typeCounts = computed(() => {
  const counts = { all: state.docs.length, pdf: 0, word: 0, text: 0, sheet: 0, image: 0 }
  for (const doc of state.docs) {
    const type = doc.type || 'text'
    if (type === 'pdf' || type === 'word' || type === 'text' || type === 'sheet') counts[type] += 1
    else counts.image += 1
  }
  return counts
})

export const visibleDocs = computed(() => {
  const keyword = state.query.trim().toLowerCase()
  return state.docs.filter((doc) => {
    const type = doc.type || 'text'
    if (state.filter !== 'all') {
      if (state.filter === 'image') {
        if (!['image', 'video', 'audio'].includes(type)) return false
      } else if (type !== state.filter) {
        return false
      }
    }
    if (!keyword) return true
    return (
      (doc.name || '').toLowerCase().includes(keyword) ||
      (type || '').toLowerCase().includes(keyword)
    )
  })
})

export const metrics = computed(() => {
  const docs = state.docs
  const totalBytes = docs.reduce((sum, doc) => sum + (doc.size_bytes || 0), 0)
  const stale = state.stats && typeof state.stats.stale === 'number'
    ? state.stats.stale
    : docs.filter((doc) => !doc.index).length
  return {
    total: docs.length,
    indexed: Math.max(docs.length - stale, 0),
    stale,
    bytes: totalBytes,
    chunks: state.stats ? state.stats.chunks || 0 : 0,
  }
})

/**
 * 逐文档判断是否待重建。
 * 后端只返回库级 stale 数量（按索引指纹比对），拿不到逐条指纹，
 * 所以：全部待重建时整表标记；否则退化为"没有 index 记录的算待重建"。
 */
export function isStale(doc) {
  const stats = state.stats
  if (!stats) return !doc.index
  if (stats.stale >= state.docs.length && stats.stale > 0) return true
  return !doc.index
}

export const activeKbName = computed(() => {
  const kb = state.kbs.find((item) => item.id === state.activeKb)
  return kb ? kb.name : state.health?.knowledge_base?.name || ''
})

export { state }
export const workspace = readonly(state)
