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

/** 这次是不是 F5 / 刷新进来的。刷新要回到用户当时看的那一页，不能把内容区收掉 */
function isReloading() {
  try {
    const nav = performance.getEntriesByType('navigation')[0]
    return Boolean(nav && nav.type === 'reload')
  } catch (err) {
    return false
  }
}

/** 中间内容区是否收起（收起后把整块宽度让给 AI 助手）：
    不落地到 localStorage —— 每次打开应用都先给「AI 助手首页」，
    点侧栏任意菜单再把内容区放回来。 */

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
  /**
   * 中间内容区收起：主区宽度滑到 0，助手面板接管整块内容区。
   * 只是一个布局开关，页面状态、滚动位置都还在，展开即回原样。
   * 启动即 true：打开应用第一屏就是助手的大输入页面。
   * 例外一：如果助手自己也收成了小条（上次手动收过），两边同时收就是整页空白，
   *   所以这种情况启动直接把内容区放出来。
   * 例外二：F5 / 刷新时同样直接把内容区放出来 —— 刷新本该回到「你正看的这一页」，
   *   而不是把内容区收掉、只剩助手，那看起来就像整页空白。
   */
  stageCollapsed: !readAssistantCollapsed() && !isReloading(),
  /** 命令面板里点某份文档后，首页据此直接打开预览 */
  focusDoc: '',
  /** 「查看文档」分栏里正在看的文档；null 表示没有分栏 */
  viewerDoc: null,
  /** 入库任务：小文件同步跑完不产生任务，大文件/批量才有 */
  ingestJobs: [],
  ingestStats: null,
  ingestLoading: false,
})

let toastTimer = 0
/* 打开分栏时如果左侧菜单本来是展开的，记一笔，关闭分栏后帮他还原 */
let railAutoCollapsed = false
/* 打开分栏时如果 AI 助手本是收起的小条，也自动展开，关掉分栏再还原 */
let assistantAutoExpanded = false

export function notify(text) {
  state.toast = text
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => (state.toast = ''), 2400)
}

/**
 * 打开文档查看分栏：页面变成 [页面1 | 查看文档 | AI 助手]。
 * 左侧菜单如果没收起，自动收成图标轨，把宽度让给文档正文。
 */
export function openViewer(doc) {
  if (!doc || !doc.id) return
  if (state.viewerDoc && state.viewerDoc.id === doc.id) return
  state.viewerDoc = { ...doc }
  // 要看文档，内容区必须回来，否则分栏没地方落
  if (state.stageCollapsed) state.stageCollapsed = false
  if (!state.rail) {
    railAutoCollapsed = true
    state.rail = true
  }
  if (state.assistantCollapsed) {
    assistantAutoExpanded = true
    state.assistantCollapsed = false
  }
}

/** 关闭文档查看分栏，主区回到原来的宽度 */
export function closeViewer() {
  state.viewerDoc = null
  if (railAutoCollapsed) {
    state.rail = false
    railAutoCollapsed = false
  }
  if (assistantAutoExpanded) {
    state.assistantCollapsed = true
    assistantAutoExpanded = false
  }
}

/** 用户自己点过侧栏收展后，关分栏时就不再替他改回去 */
export function noteManualRailToggle() {
  railAutoCollapsed = false
}

/** 用户自己点过 AI 助手收展后，关分栏时也不再替他改回去 */
export function noteManualAssistantToggle() {
  assistantAutoExpanded = false
}

/**
 * 收起 / 展开中间内容区（分栏把手那个按钮）。
 * 收起时把整块宽度让给 AI 助手，助手也顺手从窄条展开——否则点完看不到变化。
 */
export function toggleStage(force) {
  const next = typeof force === 'boolean' ? force : !state.stageCollapsed
  if (next === state.stageCollapsed) return
  state.stageCollapsed = next
  if (next) {
    // 内容区都收起来了，文档分栏没有存在的地方
    if (state.viewerDoc) closeViewer()
    if (state.assistantCollapsed) {
      state.assistantCollapsed = false
      try {
        localStorage.setItem('myrag_assistant_collapsed', '0')
      } catch (err) {
        /* 同上 */
      }
    }
  }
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
    // 正在查看的本机文档被删掉了就把分栏关掉，别停在空文档上；
    // 远程文档不在本机文档列表里，复制到本机后刷新时不能误关查看分栏
    if (state.viewerDoc && !state.viewerDoc.remote && !state.docs.some((doc) => doc.id === state.viewerDoc.id)) closeViewer()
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
    if (state.viewerDoc && state.viewerDoc.id === doc.id) closeViewer()
    await reloadDocs()
    notify(`已删除「${doc.name}」`)
  })
}

export async function uploadFiles(fileList) {
  const files = Array.from(fileList || [])
  if (!files.length) return
  state.loading = true
  await guard(async () => {
    if (files.length > 1) {
      // 多选 → 批量接口，一次请求丢给后台队列。同步逐个解析会让用户
      // 盯着一个不动的进度条等好几分钟，中途还看不到任何阶段。
      const job = await api.uploadBatch(files)
      // 用后端给的文案：它会把「跳过 N 个空文件」这类情况一起说清楚
      notify(job.message || `已提交 ${job.total || files.length} 个文件到后台入库`)
    } else {
      const result = await api.upload(files[0])
      if (result && result.mode === 'async') {
        notify(`「${files[0].name}」较大，已转后台入库`)
      } else {
        notify(`已导入「${files[0].name}」`)
      }
    }
    await Promise.all([reloadDocs(), loadIngestJobs()])
  })
  state.loading = false
}

/**
 * 拉取入库任务（只取 ingest_batch），任务条靠它显示阶段与失败原因。
 *
 * 这是轮询接口，失败必须静默：撞上限流（429）时如果走 guard，会把整页的
 * 错误条点着，用户会以为应用坏了。返回 false 让调用方自己退避。
 */
export async function loadIngestJobs() {
  try {
    const data = await api.jobs('ingest')
    state.ingestJobs = data.jobs || []
    state.ingestStats = data.stats || null
    return true
  } catch (err) {
    return false
  }
}

/** 人工重试：失败/转人工的任务把载荷重新投进队列 */
export async function retryIngestJob(job) {
  await guard(async () => {
    await api.retryJob(job.id)
    notify(`已重新排队：${job.title || job.id}`)
    await loadIngestJobs()
  })
}

/** 死信结案：坏文件在别处处理完了，把任务关掉，不再挂着 */
export async function resolveIngestJob(job) {
  await guard(async () => {
    await api.resolveJob(job.id, '前端任务条结案')
    notify(`已标记人工处理：${job.title || job.id}`)
    await loadIngestJobs()
  })
}

export const TYPE_META = {
  pdf: { label: 'PDF', tone: 'pdf' },
  word: { label: 'Word', tone: 'word' },
  ppt: { label: 'PPT', tone: 'ppt' },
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
  { key: 'ppt', label: 'PPT' },
  { key: 'text', label: '文本' },
  { key: 'sheet', label: '表格' },
  { key: 'image', label: '图片' },
]

export const typeCounts = computed(() => {
  const counts = { all: state.docs.length, pdf: 0, word: 0, ppt: 0, text: 0, sheet: 0, image: 0 }
  for (const doc of state.docs) {
    const type = doc.type || 'text'
    if (type in counts && type !== 'all') counts[type] += 1
    else if (['video', 'audio'].includes(type)) counts.image += 1
    else counts.text += 1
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
