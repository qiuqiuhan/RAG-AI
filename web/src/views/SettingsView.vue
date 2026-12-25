<script setup>
/**
 * 检索与索引设置。版式与交互对照 Apple HIG（Settings / Layout / Controls / Tab view）：
 *   · 一次只看一页：顶部常驻索引概览，下面用等宽分段控件分成「检索 / 切片与重建 / 索引与健康 / 检索试跑」四页，
 *     URL 同步 ?tab=，←/→/Home/End 可切换；每页只放一到两张分组卡片，留白充足、行高宽松
 *   · 分组与层级：靠留白、发丝线和字号字重分层（行标题 15px、说明 13px、行高 1.6），不靠塞满信息
 *   · 修改即生效：滑块松手、下拉选定、单选点中即保存，不设「保存」按钮；发生改动的卡片右上角给保存状态
 *   · 控件分场合：≤5 个互斥选项用单选列表（带说明），>5 个用下拉菜单，连续量用滑块（带上下界）
 *   · 危险动作先确认：全量重建会清空向量集合，走页内 alertdialog（Esc / 点遮罩取消，红色确认键）
 *   · 状态完整：加载、空态、失败都有明确文案与下一步（重试 / 前往重建）
 *   · 动效只动 opacity / transform，沿用全站 --ease-move 和 prefers-reduced-motion 规则
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import { api } from '../api'
import { TYPE_META, activeKbName, loadOps, reloadDocs, state } from '../store'

const route = useRoute()
const router = useRouter()

/* ---------------------------------------------------------------- 分区（分段控件） */
const TABS = [
  { key: 'retrieval', label: '检索' },
  { key: 'index', label: '切片与重建' },
  { key: 'config', label: '索引与健康' },
  { key: 'trial', label: '检索试跑' },
]
const tab = ref(TABS.some((t) => t.key === route.query.tab) ? route.query.tab : 'retrieval')
const tabIndex = computed(() => Math.max(0, TABS.findIndex((t) => t.key === tab.value)))
const tabRefs = ref([])

function setTabRef(el, index) {
  if (el) tabRefs.value[index] = el
}

function selectTab(key) {
  if (tab.value !== key) tab.value = key
}

/** 方向键 / Home / End 切换分区（HIG 键盘可达） */
function onTabKeydown(event, index) {
  const last = TABS.length - 1
  let next = -1
  if (event.key === 'ArrowRight') next = index === last ? 0 : index + 1
  else if (event.key === 'ArrowLeft') next = index === 0 ? last : index - 1
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = last
  if (next < 0) return
  event.preventDefault()
  selectTab(TABS[next].key)
  nextTick(() => tabRefs.value[next]?.focus())
}

watch(tab, (value) => {
  router.replace({ query: value === 'retrieval' ? {} : { tab: value } })
})

// 浏览器前进 / 后退切换 ?tab= 时，分段控件跟着同步
watch(
  () => route.query.tab,
  (value) => {
    if (value && TABS.some((t) => t.key === value) && value !== tab.value) tab.value = value
  },
)

/* ---------------------------------------------------------------- 状态 */
const fp = ref(null)
const fpError = ref('')
const fpLoading = ref(false)
const copied = ref(false)
let copiedTimer = 0

const busy = ref('') // '' | 'inc' | 'full'
const rebuildResult = ref(null)
const lastFull = ref(false)
const incBtnRef = ref(null)

const cfg = ref(null)
const cfgError = ref('')
const refreshing = ref(false)

const query = ref('')
const searching = ref(false)
const searchResult = ref(null)
const searchError = ref('')
const showTrace = ref(false)
const expandedHits = ref({})

const form = reactive({
  top_k: 4, min_score: 0.15, mode: 'auto', chunk_strategy: 'paragraph',
  /* 三段长度：空串表示「按文档类型自动分档」 */
  chunk_size: '', chunk_overlap: '', chunk_max_size: '',
})

/* ---------------------------------------------------------------- 计算属性 */
const ops = computed(() => state.ops || {})
const counts = computed(() => ops.value.counts || {})
const health = computed(() => state.health || {})
const fields = computed(() => (fp.value && fp.value.fields) || {})
const modes = computed(() => (cfg.value && cfg.value.modes) || {})
const strategies = computed(() => (cfg.value && cfg.value.strategies) || {})
const defaults = computed(() => (cfg.value && cfg.value.defaults) || null)

const docCount = computed(() => counts.value.documents ?? health.value.documents ?? state.docs.length ?? 0)
const chunkCount = computed(() => health.value.chunks ?? (state.stats && state.stats.chunks) ?? 0)
const pendingCount = computed(() => counts.value.index_missing ?? 0)

const indexState = computed(() => {
  if (counts.value.index_empty) return { text: '索引为空', tone: 'warn' }
  if (pendingCount.value > 0) return { text: `${pendingCount.value} 篇待重建`, tone: 'warn' }
  return { text: '已就绪', tone: 'ok' }
})

/* 读取设置（表单与后端一致） */
function syncForm(data) {
  const r = (data && data.retrieval) || {}
  form.top_k = r.top_k ?? 4
  form.min_score = r.min_score ?? 0.15
  form.mode = r.mode || 'auto'
  form.chunk_strategy = (data && data.chunk_strategy) || 'paragraph'
  const sizes = (data && data.chunk_sizes) || {}
  // null → 空串：界面用「自动」占位，而不是显示 0
  form.chunk_size = sizes.size ?? ''
  form.chunk_overlap = sizes.overlap ?? ''
  form.chunk_max_size = sizes.max_size ?? ''
}

/** 空串 / 非法值统一按「自动」处理，交给后端按类型分档 */
function numOrNull(value, low, high) {
  const raw = String(value ?? '').trim()
  if (raw === '') return ''
  const n = Math.round(Number(raw))
  if (!Number.isFinite(n)) return ''
  return Math.max(low, Math.min(high, n))
}

function snapshot() {
  return {
    top_k: Math.max(1, Math.min(10, Math.round(Number(form.top_k) || 4))),
    min_score: Math.round(Math.max(0, Math.min(0.95, Number(form.min_score) || 0)) * 100) / 100,
    mode: form.mode,
    chunk_strategy: form.chunk_strategy,
    chunk_size: numOrNull(form.chunk_size, 80, 4000),
    chunk_overlap: numOrNull(form.chunk_overlap, 0, 1000),
    chunk_max_size: numOrNull(form.chunk_max_size, 0, 8000),
  }
}

function sameSnapshot(a, b) {
  return (
    a.top_k === b.top_k &&
    Math.abs(a.min_score - b.min_score) < 1e-6 &&
    a.mode === b.mode &&
    a.chunk_strategy === b.chunk_strategy &&
    String(a.chunk_size) === String(b.chunk_size) &&
    String(a.chunk_overlap) === String(b.chunk_overlap) &&
    String(a.chunk_max_size) === String(b.chunk_max_size)
  )
}

const minScoreText = computed(() => Number(form.min_score).toFixed(2))
const isDefault = computed(() => {
  const d = defaults.value
  if (!d) return true
  return (
    Number(form.top_k) === d.top_k &&
    Math.abs(Number(form.min_score) - d.min_score) < 1e-6 &&
    form.mode === d.mode
  )
})
const defaultText = computed(() => {
  const d = defaults.value
  if (!d) return ''
  return `默认值：召回 ${d.top_k} 条 · 阈值 ${Number(d.min_score).toFixed(2)} · 架构 ${modeLabel(d.mode)}`
})

function modeLabel(key) {
  if (!key) return '—'
  return modes.value[key] || String(key)
}

function frac(value, min, max) {
  return Math.max(0, Math.min(1, (Number(value) - min) / (max - min)))
}

/* ---------------------------------------------------------------- 自动保存 */
let savingNow = false
let again = false
let againScope = 'retrieval'
let savedTimer = 0
const saving = ref(false)
const saveState = ref('idle') // idle | saving | saved | error
const saveError = ref('')
const savedText = ref('已保存')
// 最近一次保存来自哪张卡片（'retrieval' | 'strategy'）：保存状态与错误条只显示在那张卡上
const saveScope = ref('retrieval')

async function commit(scope = 'retrieval') {
  if (!cfg.value) return
  if (savingNow) {
    again = true
    againScope = scope
    return
  }
  savingNow = true
  saving.value = true
  saveScope.value = scope
  saveState.value = 'saving'
  saveError.value = ''
  clearTimeout(savedTimer)
  const sent = snapshot()
  try {
    const res = await api.saveSettings({ ...sent })
    cfg.value = res
    state.settings = res
    // 响应回来前用户又改了：保留最新输入，交给队列里的下一次保存
    if (sameSnapshot(snapshot(), sent)) syncForm(res)
    const changed = Array.isArray(res.changed) ? res.changed : []
    let needsRebuild = Boolean(res.needs_rebuild)
    if (changed.includes('chunk_strategy')) {
      // 切片策略一变指纹就变：只需刷新运营报告、统计（侧栏「待重建」）与指纹，
      // 不必把整个工作区（知识库 / 文档 / 模型……）都重拉一遍
      const [stats] = await Promise.all([api.stats(7), loadOps(), loadFingerprint()])
      state.stats = stats
      // 以后端算出的「待重建 / 索引为空」为准：把策略改回原值时虽然刚改过策略，
      // 但索引与指纹已还原，实际无需重建，不应提示「重建后生效」
      needsRebuild = Boolean(counts.value.index_empty) || Number(counts.value.index_missing || 0) > 0
    }
    savedText.value = needsRebuild ? '已保存 · 重建后生效' : '已保存 · 立即生效'
    saveState.value = 'saved'
    savedTimer = setTimeout(() => {
      if (saveState.value === 'saved') saveState.value = 'idle'
    }, 2600)
  } catch (err) {
    saveState.value = 'error'
    saveError.value = err.message || '保存失败'
  } finally {
    savingNow = false
    saving.value = false
    if (again) {
      const nextScope = againScope
      again = false
      commit(nextScope)
    }
  }
}

function revertForm() {
  if (cfg.value) syncForm(cfg.value)
  saveState.value = 'idle'
  saveError.value = ''
}

function resetRetrieval() {
  const d = defaults.value
  if (!d) return
  form.top_k = d.top_k
  form.min_score = d.min_score
  form.mode = d.mode
  commit('retrieval')
}

/* ---------------------------------------------------------------- 切片策略 */
const STRATEGY_DESC = {
  paragraph: '相邻段落拼到接近目标长度，优先在句子边界断开，不跨页、不跨章节。适合大多数文档。',
  heading: '按标题层级切分，每块带上章节路径，如「2 产品规格 > 2.1 SC-55」。适合手册、规范、SOP。',
  clause: '按「第X条 / 3.2.1 /（一）」条款编号切，一条一块不合并。适合合同、法规、制度。',
  sentence: '严格按句聚合，绝不切断一句话。适合问答、条款、法规。',
  semantic: '按句向量相似度断点切，话题变了就断开。适合长文、会议记录，需加载嵌入模型。',
  fixed: '固定字符窗口滑动，行为最可预测。适合表格密集、排版混乱的文档。',
  table: '表格整块保留，超长时按行切分并重复表头。适合参数表、报价单。',
  code: '按函数 / 类切分，保留符号名、文件路径与行号。适合源码文件。',
}

/**
 * 是否有待重建的文档：直接取运营报告的 index_missing / index_empty。
 * 切片策略或索引配置一变，指纹就变，旧文档立刻算「待重建」；
 * 改回原策略后指纹还原、计数归零，提示会自动消失，不需要另记本地状态。
 */
const strategyDirty = computed(() => Boolean(counts.value.index_empty) || pendingCount.value > 0)

const strategyList = computed(() =>
  Object.entries(strategies.value).map(([key, label]) => ({
    key,
    label,
    desc: STRATEGY_DESC[key] || '',
  })),
)

const radioRefs = ref([])
function setRadioRef(el, index) {
  if (el) radioRefs.value[index] = el
}

function chooseStrategy(key) {
  if (!cfg.value || form.chunk_strategy === key) return
  form.chunk_strategy = key
  commit('strategy')
}

/** 方向键 / Home / End 在单选组里移动并选中（ARIA radiogroup 键盘约定） */
function onRadioKeydown(event, index) {
  const list = strategyList.value
  if (!list.length) return
  let next = -1
  if (event.key === 'ArrowDown' || event.key === 'ArrowRight') next = (index + 1) % list.length
  else if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') next = (index - 1 + list.length) % list.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = list.length - 1
  if (next < 0) return
  event.preventDefault()
  const key = list[next].key
  if (form.chunk_strategy !== key) {
    form.chunk_strategy = key
    commit('strategy')
  }
  nextTick(() => {
    if (radioRefs.value[next]) radioRefs.value[next].focus()
  })
}

function prefersReduced() {
  return typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

/** 等某个元素出现在 DOM 里（切分区有 out-in 过渡，新面板约 120ms 后才挂载） */
function waitForEl(id, timeout = 800) {
  return new Promise((resolve) => {
    const start = Date.now()
    const tick = () => {
      const el = document.getElementById(id)
      if (el || Date.now() - start > timeout) resolve(el)
      else setTimeout(tick, 30)
    }
    tick()
  })
}

/** 「前往重建」：可能从别的分区（健康建议）点过来，先切到「切片与重建」再滚到重建卡片 */
async function goRebuild() {
  if (tab.value !== 'index') selectTab('index')
  const target = await waitForEl('sv-rebuild')
  if (!target) return
  target.scrollIntoView({ behavior: prefersReduced() ? 'auto' : 'smooth', block: 'start' })
  await nextTick()
  if (incBtnRef.value) incBtnRef.value.focus({ preventScroll: true })
}

/* ---------------------------------------------------------------- 索引配置（只读） */
function isOn(value) {
  const s = String(value).trim().toLowerCase()
  return s === 'on' || s === 'true' || s === '1' || value === true
}

function onOff(value) {
  if (value === undefined || value === null || value === '') return '未设置'
  return isOn(value) ? '开启' : '关闭'
}

function prettyOcr(value) {
  if (value === undefined || value === null || value === '') return '未设置'
  const s = String(value)
  if (s === 'off') return '关闭'
  const parts = s.split(':')
  if (parts.length !== 4) return s
  if (!isOn(parts[0])) return '关闭'
  const layout = isOn(parts[3]) ? ' · 版面分析' : ''
  return `开启 · ${parts[1]} DPI · 置信度 ${parts[2]}${layout}`
}

function prettyVision(value) {
  if (value === undefined || value === null || value === '') return '未设置'
  const s = String(value)
  if (s === 'off') return '关闭'
  const m = /^(?:on|true|1):(.*)$/i.exec(s)
  return m ? `开启 · ${m[1]}` : s
}

const FIELD_ROWS = [
  { key: 'embedding', label: '向量模型', hint: '换模型等于换整个索引空间，只能全量重建', format: (v) => v || '未设置' },
  { key: 'chunk_size', label: '切片长度', hint: '单个片段的目标字数（实际按文档类型分档）', format: (v) => (v ? `${v} 字` : '未设置') },
  { key: 'chunk_overlap', label: '切片重叠', hint: '相邻片段之间保留的重叠字数', format: (v) => (v ? `${v} 字` : '未设置') },
  { key: 'chunk_max_size', label: '片段上限', hint: '单块硬上限，超过必须再切', format: (v) => (v ? `${v} 字` : '未设置') },
  { key: 'strategy', label: '切分策略', hint: '入库时把长文切成分片的规则', format: (v) => strategies.value[v] || v || '未设置' },
  { key: 'pdf_table', label: 'PDF 表格', hint: '表格转为结构化文本后再切片', format: onOff },
  { key: 'pdf_figure_ocr', label: '图片 OCR', hint: '插图里的文字也提取进索引', format: onOff },
  { key: 'ocr', label: 'OCR 细节', hint: '格式：开关 : 分辨率 : 置信度 : 版面分析', format: prettyOcr },
  { key: 'vision', label: '视觉模型', hint: '关闭时图片只做 OCR，不做画面描述', format: prettyVision },
  { key: 'chunker_version', label: '切片器版本', hint: '版本变化时自动判定需要重建', format: (v) => (v ? `v${v}` : '未设置') },
]

const fieldRows = computed(() =>
  FIELD_ROWS.map((row) => ({
    key: row.key,
    label: row.label,
    hint: row.hint,
    raw: fields.value[row.key],
    value: row.format(fields.value[row.key]),
  })),
)

const collectionText = computed(() => {
  const list = (fp.value && fp.value.collections) || []
  return list.length ? list : []
})

async function copyFp() {
  const text = fp.value && fp.value.fingerprint
  if (!text) return
  let ok = false
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text)
      ok = true
    }
  } catch (err) {
    ok = false
  }
  if (!ok) {
    try {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.setAttribute('readonly', '')
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      ta.remove()
    } catch (err) {
      /* 复制失败不影响页面 */
    }
  }
  copied.value = true
  clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    copied.value = false
  }, 1600)
}

/* ---------------------------------------------------------------- 加载 */
async function loadSettings() {
  cfgError.value = ''
  try {
    const data = await api.settings()
    cfg.value = data
    state.settings = data
    if (!savingNow) syncForm(data)
  } catch (err) {
    cfgError.value = err.message || '读取设置失败'
  }
}

async function loadFingerprint() {
  fpError.value = ''
  fpLoading.value = true
  try {
    fp.value = await api.fingerprint()
  } catch (err) {
    fpError.value = err.message || '读取指纹失败'
  } finally {
    fpLoading.value = false
  }
}

async function refreshAll() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.all([loadOps(), loadSettings(), loadFingerprint()])
  } finally {
    refreshing.value = false
  }
}

/* ---------------------------------------------------------------- 重建索引 */
const confirmFull = ref(false)
const confirmBtn = ref(null)
let dialogOpener = null

function askFullRebuild(event) {
  if (busy.value) return
  // 关闭弹层后把焦点还给触发它的按钮；键盘触发时 activeElement 就是它
  dialogOpener = (event && event.currentTarget) || document.activeElement
  confirmFull.value = true
  nextTick(() => {
    if (confirmBtn.value) confirmBtn.value.focus()
  })
}

function closeConfirm() {
  confirmFull.value = false
  if (dialogOpener && typeof dialogOpener.focus === 'function') {
    dialogOpener.focus({ preventScroll: true })
  }
  dialogOpener = null
}

function confirmFullRebuild() {
  closeConfirm()
  runRebuild(true)
}

/** 弹层内：Esc 取消，Tab 在两个按钮之间循环 */
function onDialogKeydown(event) {
  if (event.key === 'Escape') {
    event.stopPropagation()
    closeConfirm()
    return
  }
  if (event.key !== 'Tab') return
  const root = event.currentTarget
  const nodes = Array.from(root.querySelectorAll('button:not(:disabled)'))
  if (!nodes.length) return
  const first = nodes[0]
  const last = nodes[nodes.length - 1]
  if (event.shiftKey && (document.activeElement === first || !root.contains(document.activeElement))) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && (document.activeElement === last || !root.contains(document.activeElement))) {
    event.preventDefault()
    first.focus()
  }
}

async function runRebuild(full) {
  if (busy.value) return
  lastFull.value = full
  busy.value = full ? 'full' : 'inc'
  rebuildResult.value = null
  try {
    const res = await api.rebuild(full)
    rebuildResult.value = res
    // 重建后文档的索引登记、待重建计数、健康分与指纹都会变，一起刷新
    await Promise.all([reloadDocs(), loadOps(), loadFingerprint()])
  } catch (err) {
    rebuildResult.value = { error: err.message || '重建失败' }
  } finally {
    busy.value = ''
  }
}

const rebuildFailed = computed(() => (rebuildResult.value && rebuildResult.value.failed) || [])

/* ---------------------------------------------------------------- 检索试跑 */
const STATUS_META = {
  ok: { text: '检索正常', tone: 'ok' },
  low_confidence: { text: '低置信度', tone: 'warn' },
  no_hit: { text: '无命中', tone: 'warn' },
  skipped: { text: '已跳过', tone: 'muted' },
  error: { text: '检索出错', tone: 'bad' },
}

const MODALITY_LABEL = {
  text: '正文',
  table: '表格',
  image: '图片',
  figure: '插图',
  audio: '音频',
  video: '视频',
}

const EVIDENCE_LABEL = {
  graph: '图谱证据',
  multimodal: '多模态证据',
  parent: '父窗口扩窗',
  web: '联网证据',
}

const hitList = computed(() => {
  const hits = searchResult.value && searchResult.value.hits
  return Array.isArray(hits) ? hits : []
})

const hitMax = computed(() => hitList.value.reduce((m, h) => Math.max(m, Number(h.score) || 0), 0) || 1)

function snippetOf(text) {
  return String(text || '')
    .replace(/\|\s*:?-{3,}:?\s*/g, ' ')
    .replace(/\|/g, ' ')
    .replace(/\*\*/g, '')
    .replace(/`/g, '')
    .replace(/(^|\s)#{1,6}\s+/g, '$1')
    .replace(/\s+/g, ' ')
    .trim()
}

const hitsView = computed(() =>
  hitList.value.map((h, i) => {
    const key = h.id || `hit-${i}`
    const score = Number(h.score) || 0
    const clean = snippetOf(h.text)
    const rawType = h.doc_type || ''
    const docType = (TYPE_META[rawType] && TYPE_META[rawType].label) || rawType
    const modality = MODALITY_LABEL[h.modality] || h.modality || ''
    return {
      key,
      rank: i + 1,
      source: h.source || '未知来源',
      scoreText: score.toFixed(3),
      bar: Math.max(5, Math.min(100, (score / hitMax.value) * 100)),
      section: h.section || '',
      page: Number(h.page) > 0 ? h.page : 0,
      docType,
      // 文档类型与模态标签相同时（如表格类文档的「表格」）只显示一枚，避免「表格 表格」
      modality: modality && modality !== docType ? modality : '',
      evidence: h.evidence_type && h.evidence_type !== 'text' ? EVIDENCE_LABEL[h.evidence_type] || h.evidence_type : '',
      text: clean,
      long: clean.length > 90,
      expanded: !!expandedHits.value[key],
    }
  }),
)

const traceSteps = computed(() => {
  const r = searchResult.value
  if (!r) return []
  if (Array.isArray(r.trace) && r.trace.length) return r.trace
  if (Array.isArray(r.plan) && r.plan.length) return r.plan.map((step) => ({ step, label: String(step) }))
  return []
})

const traceMs = computed(() => traceSteps.value.reduce((sum, t) => sum + (Number(t.ms) || 0), 0))

const statusInfo = computed(() => {
  const s = searchResult.value && searchResult.value.status
  if (!s) return null
  return STATUS_META[s] || { text: String(s), tone: 'muted' }
})

const searchModeLabel = computed(() => {
  const m = searchResult.value && searchResult.value.mode
  if (!m) return ''
  return m === 'auto' ? '自动路由' : modeLabel(m)
})

const trialParamText = computed(
  () => `按当前参数试跑：召回 ${form.top_k} 条 · 阈值 ${minScoreText.value} · ${modeLabel(form.mode)}`,
)

const suggestions = computed(() => {
  const list = ['这个知识库里有哪些文档？']
  const named = (state.docs || [])
    .map((doc) => ({ name: String(doc.name || '').replace(/\.[^.]+$/, '') }))
    .filter((doc) => doc.name && doc.name.length <= 14)
    .sort((a, b) => a.name.length - b.name.length)
  for (const doc of named.slice(0, 2)) {
    list.push(`「${doc.name}」里面写了什么？`)
  }
  return list
})

function toggleHit(key) {
  expandedHits.value = { ...expandedHits.value, [key]: !expandedHits.value[key] }
}

function clearSearch() {
  query.value = ''
  searchResult.value = null
  searchError.value = ''
  showTrace.value = false
  expandedHits.value = {}
}

async function runSearch(preset) {
  const q = (typeof preset === 'string' ? preset : query.value).trim()
  if (!q || searching.value) return
  if (typeof preset === 'string') query.value = preset
  searching.value = true
  searchError.value = ''
  searchResult.value = null
  showTrace.value = false
  expandedHits.value = {}
  try {
    // 试跑直接用表单里当前的值：保存失败时也能先验证效果
    const p = snapshot()
    searchResult.value = await api.search(q, { top_k: p.top_k, min_score: p.min_score, mode: p.mode })
  } catch (err) {
    searchError.value = err.message || '检索失败'
  } finally {
    searching.value = false
  }
}

/* ---------------------------------------------------------------- 健康建议 */
const PRIORITY_LABEL = { 1: '优先', 2: '建议', 3: '可选' }
const todos = computed(() => (ops.value.actions || []).slice(0, 3))

function priorityText(p) {
  return PRIORITY_LABEL[p] || PRIORITY_LABEL[3]
}

/* ---------------------------------------------------------------- 生命周期 */
onMounted(async () => {
  if (state.settings) {
    cfg.value = state.settings
    syncForm(state.settings)
  }
  await Promise.all([loadOps(), loadSettings(), loadFingerprint()])
})

watch(
  () => state.activeKb,
  async (value, old) => {
    if (!old) return
    rebuildResult.value = null
    clearSearch()
    await Promise.all([loadOps(), loadSettings(), loadFingerprint()])
  },
)

onBeforeUnmount(() => {
  clearTimeout(savedTimer)
  clearTimeout(copiedTimer)
})
</script>

<template>
  <div class="view doc-view">
    <header class="page-head">
      <div class="page-title">
        <span class="eyebrow">知识库 · {{ activeKbName || '未选择' }}</span>
        <h1>检索与索引设置</h1>
        <p>调整检索参数与切片策略，查看索引配置，重建索引并试跑验证</p>
      </div>
      <div class="topbar-actions">
        <button class="btn ghost" type="button" :disabled="refreshing" @click="refreshAll">
          <Icon name="refresh" :size="14" :class="{ 'sv-spin': refreshing }" />
          <span>{{ refreshing ? '刷新中…' : '刷新状态' }}</span>
        </button>
      </div>
    </header>

    <div class="content sv-content">
      <!-- ============================== 索引概览 ============================== -->
      <section class="stat-grid sv-stats" aria-label="索引概览">
        <article class="stat-card sv-stat">
          <div class="stat-head"><i class="stat-dot" aria-hidden="true" />文档</div>
          <div class="stat-value">{{ docCount }}</div>
          <div class="stat-sub">
            {{ counts.duplicate_documents ? `${counts.duplicate_documents} 篇重复文档` : '已纳入知识库' }}
          </div>
        </article>
        <article class="stat-card sv-stat">
          <div class="stat-head">
            <i class="stat-dot" :class="pendingCount > 0 ? 'warn' : 'ok'" aria-hidden="true" />待重建
          </div>
          <div class="stat-value">{{ pendingCount }}</div>
          <div class="stat-sub">{{ pendingCount > 0 ? '尚未进入索引' : '与当前索引一致' }}</div>
        </article>
        <article class="stat-card sv-stat">
          <div class="stat-head"><i class="stat-dot" aria-hidden="true" />索引片段</div>
          <div class="stat-value">{{ chunkCount }}</div>
          <div class="stat-sub">已向量化片段</div>
        </article>
        <article class="stat-card sv-stat">
          <div class="stat-head">
            <i class="stat-dot" :class="indexState.tone === 'ok' ? 'ok' : 'warn'" aria-hidden="true" />索引状态
          </div>
          <div class="stat-value is-text" :class="'tone-' + indexState.tone">{{ indexState.text }}</div>
          <div class="stat-sub">健康分 {{ ops.health ?? '—' }} · {{ ops.grade ?? '—' }} 级</div>
        </article>
      </section>

      <!-- 等宽分段控件（HIG Segmented control / Tab view）：白色滑块用 transform 滑到选中段 -->
      <div class="sv-tabbar" role="tablist" aria-label="设置分区">
        <span
          class="sv-tabbar-ink"
          :style="{ transform: `translate3d(${tabIndex * 100}%, 0, 0)` }"
          aria-hidden="true"
        />
        <button
          v-for="(t, i) in TABS"
          :id="`sv-tab-${t.key}`"
          :key="t.key"
          :ref="(el) => setTabRef(el, i)"
          class="sv-tabbar-seg"
          :class="{ 'is-on': tab === t.key }"
          type="button"
          role="tab"
          :aria-selected="tab === t.key"
          :aria-controls="`sv-panel-${t.key}`"
          :tabindex="tab === t.key ? 0 : -1"
          @click="selectTab(t.key)"
          @keydown="onTabKeydown($event, i)"
        >
          {{ t.label }}
        </button>
      </div>

      <Transition name="tabpanel" mode="out-in">
        <section
          :id="`sv-panel-${tab}`"
          :key="tab"
          class="sv-tabpanel"
          role="tabpanel"
          :aria-labelledby="`sv-tab-${tab}`"
          tabindex="-1"
        >
          <!-- 检索：改完立刻生效的问答参数 -->
          <template v-if="tab === 'retrieval'">
          <!-- ============================== 检索参数 ============================== -->
          <section class="panel sv-panel" aria-labelledby="sv-h-retrieval">
            <header class="sv-head">
              <div class="sv-head-text">
                <h3 id="sv-h-retrieval">检索参数</h3>
                <p>调整后马上用于问答与检索试跑</p>
              </div>
              <div class="sv-head-side sv-meta" role="status" aria-live="polite">
                <Transition name="swap" mode="out-in">
                  <span v-if="saveScope === 'retrieval' && saveState === 'saving'" key="saving" class="sv-meta-item">
                    <i class="sv-spinner" aria-hidden="true" />正在保存…
                  </span>
                  <span v-else-if="saveScope === 'retrieval' && saveState === 'saved'" key="saved" class="sv-meta-item ok">
                    <Icon name="check" :size="14" />{{ savedText }}
                  </span>
                  <span v-else-if="saveScope === 'retrieval' && saveState === 'error'" key="error" class="sv-meta-item bad">
                    <Icon name="alert" :size="15" />保存失败
                  </span>
                  <span v-else key="idle" class="sv-meta-item">修改即生效，无需重启</span>
                </Transition>
              </div>
            </header>

            <div v-if="!cfg && !cfgError" class="sv-loading" role="status">
              <i class="sv-spinner" aria-hidden="true" />正在读取检索设置…
            </div>

            <div v-else-if="cfgError" class="sv-banner bad" role="alert">
              <Icon name="alert" :size="15" />
              <span class="sv-banner-text">读取设置失败：{{ cfgError }}（后端需为带 /settings 的版本并已重启）</span>
              <button class="btn-mini" type="button" @click="loadSettings">重试</button>
            </div>

            <template v-else>
              <div class="sv-rows">
                <!-- 检索架构：>5 个选项 → 下拉菜单 -->
                <div class="sv-row sv-row-inline">
                  <div class="row-text">
                    <label class="row-title" for="sv-mode">检索架构</label>
                    <p class="row-desc">自动会按问题类型挑链路；固定成某一种后，每次提问和试跑都走这一条</p>
                  </div>
                  <div class="row-ctrl">
                    <select id="sv-mode" v-model="form.mode" class="popup" @change="commit('retrieval')">
                      <option v-for="(label, key) in modes" :key="key" :value="key">{{ label }}</option>
                    </select>
                  </div>
                </div>

                <!-- 召回片段数：1–10 连续整数 → 滑块 -->
                <div class="sv-row">
                  <div class="sr-head">
                    <label class="row-title" for="sv-topk">召回片段数</label>
                    <output class="sr-val" for="sv-topk">{{ form.top_k }}<small>条</small></output>
                  </div>
                  <p class="row-desc">每次最多取回多少条片段当依据；越大上下文越全，生成也更慢</p>
                  <input
                    id="sv-topk"
                    v-model.number="form.top_k"
                    class="range"
                    type="range"
                    min="1"
                    max="10"
                    step="1"
                    :style="{ '--frac': frac(form.top_k, 1, 10) }"
                    @change="commit('retrieval')"
                  />
                  <div class="sr-scale" aria-hidden="true"><span>1</span><span>10</span></div>
                </div>

                <!-- 相关度阈值：0–0.95 步长 0.05 → 滑块 -->
                <div class="sv-row">
                  <div class="sr-head">
                    <label class="row-title" for="sv-minscore">相关度阈值</label>
                    <output class="sr-val" for="sv-minscore">{{ minScoreText }}</output>
                  </div>
                  <p class="row-desc">低于阈值的片段会被丢弃；调高更严格，调低更宽松</p>
                  <input
                    id="sv-minscore"
                    v-model.number="form.min_score"
                    class="range"
                    type="range"
                    min="0"
                    max="0.95"
                    step="0.05"
                    :style="{ '--frac': frac(form.min_score, 0, 0.95) }"
                    @change="commit('retrieval')"
                  />
                  <div class="sr-scale" aria-hidden="true"><span>0</span><span>0.95</span></div>
                </div>
              </div>

              <div v-if="saveScope === 'retrieval' && saveState === 'error'" class="sv-banner bad sv-banner-gap" role="alert">
                <Icon name="alert" :size="15" />
                <span class="sv-banner-text">保存失败：{{ saveError }}</span>
                <button class="btn-mini" type="button" :disabled="saving" @click="commit('retrieval')">重试</button>
                <button class="btn-mini" type="button" :disabled="saving" @click="revertForm">还原</button>
              </div>

              <div class="sv-foot">
                <span class="sv-defaults">{{ defaultText }}</span>
                <button
                  class="btn-mini"
                  type="button"
                  :disabled="isDefault || saving"
                  :title="isDefault ? '当前已是默认值' : '恢复为默认的召回数、阈值与架构'"
                  @click="resetRetrieval"
                >
                  恢复默认值
                </button>
              </div>
            </template>
          </section>
          </template>

          <!-- 切片与重建：切片策略只影响重建后的新片段 -->
          <template v-else-if="tab === 'index'">
          <!-- ============================== 切片策略 ============================== -->
          <section class="panel sv-panel" aria-labelledby="sv-h-strategy">
            <header class="sv-head">
              <div class="sv-head-text">
                <h3 id="sv-h-strategy">切片策略</h3>
                <p>决定入库文档怎么切成分片；只影响重建后的新片段</p>
              </div>
              <div class="sv-head-side sv-meta" role="status" aria-live="polite">
                <Transition name="swap" mode="out-in">
                  <span v-if="saveScope === 'strategy' && saveState === 'saving'" key="saving" class="sv-meta-item">
                    <i class="sv-spinner" aria-hidden="true" />正在保存…
                  </span>
                  <span v-else-if="saveScope === 'strategy' && saveState === 'saved'" key="saved" class="sv-meta-item ok">
                    <Icon name="check" :size="14" />{{ savedText }}
                  </span>
                  <span v-else-if="saveScope === 'strategy' && saveState === 'error'" key="error" class="sv-meta-item bad">
                    <Icon name="alert" :size="15" />保存失败
                  </span>
                  <span v-else key="idle" class="sv-meta-item">点选即保存</span>
                </Transition>
              </div>
            </header>

            <div v-if="!cfg && !cfgError" class="sv-loading" role="status">
              <i class="sv-spinner" aria-hidden="true" />正在读取可选策略…
            </div>
            <div v-else-if="cfgError" class="sv-banner bad" role="alert">
              <Icon name="alert" :size="15" />
              <span class="sv-banner-text">读取设置失败：{{ cfgError }}</span>
              <button class="btn-mini" type="button" @click="loadSettings">重试</button>
            </div>
            <div v-else class="sv-radios" role="radiogroup" aria-label="切片策略">
              <button
                v-for="(s, i) in strategyList"
                :key="s.key"
                :ref="(el) => setRadioRef(el, i)"
                class="sv-radio"
                :class="{ 'is-on': form.chunk_strategy === s.key }"
                type="button"
                role="radio"
                :aria-checked="form.chunk_strategy === s.key"
                :tabindex="form.chunk_strategy === s.key ? 0 : -1"
                @click="chooseStrategy(s.key)"
                @keydown="onRadioKeydown($event, i)"
              >
                <span class="sv-radio-dot" aria-hidden="true"><i /></span>
                <span class="sv-radio-text">
                  <span class="sv-radio-title">{{ s.label }}</span>
                  <span v-if="s.desc" class="sv-radio-desc">{{ s.desc }}</span>
                </span>
              </button>
            </div>

            <!-- 三段长度：目标 / 重叠 / 硬上限。留空 = 按文档类型自动分档 -->
            <div class="sv-sizes" role="group" aria-label="切片长度设置">
              <div class="sv-sizes-head">
                <span class="sv-sizes-title">切片长度</span>
                <span class="sv-sizes-hint">留空即按文档类型自动分档（PDF 420 · 表格 600 · 代码 500）</span>
              </div>
              <div class="sv-sizes-grid">
                <label class="sv-size-field">
                  <span class="sv-size-label">目标长度</span>
                  <span class="sv-size-input">
                    <input
                      v-model="form.chunk_size"
                      type="number" min="80" max="4000" step="10"
                      inputmode="numeric" placeholder="自动"
                      @change="commit('strategy')"
                    />
                    <i>字</i>
                  </span>
                  <span class="sv-size-desc">一块尽量不超过多少字</span>
                </label>
                <label class="sv-size-field">
                  <span class="sv-size-label">重叠长度</span>
                  <span class="sv-size-input">
                    <input
                      v-model="form.chunk_overlap"
                      type="number" min="0" max="1000" step="10"
                      inputmode="numeric" placeholder="自动"
                      @change="commit('strategy')"
                    />
                    <i>字</i>
                  </span>
                  <span class="sv-size-desc">相邻片段保留的上下文</span>
                </label>
                <label class="sv-size-field">
                  <span class="sv-size-label">片段上限</span>
                  <span class="sv-size-input">
                    <input
                      v-model="form.chunk_max_size"
                      type="number" min="0" max="8000" step="50"
                      inputmode="numeric" placeholder="自动"
                      @change="commit('strategy')"
                    />
                    <i>字</i>
                  </span>
                  <span class="sv-size-desc">硬上限，超过必须再切</span>
                </label>
              </div>
            </div>

            <div v-if="saveScope === 'strategy' && saveState === 'error'" class="sv-banner bad sv-banner-gap" role="alert">
              <Icon name="alert" :size="15" />
              <span class="sv-banner-text">保存失败：{{ saveError }}</span>
              <button class="btn-mini" type="button" :disabled="saving" @click="commit('strategy')">重试</button>
              <button class="btn-mini" type="button" :disabled="saving" @click="revertForm">还原</button>
            </div>

            <Transition name="notice">
              <div v-if="strategyDirty" class="sv-notice warn" role="status">
                <Icon name="alert" :size="15" />
                <p v-if="counts.index_empty">
                  当前切片策略「{{ strategies[form.chunk_strategy] || form.chunk_strategy }}」的索引还是空的，<b>重建索引</b>后新片段才会生效。
                </p>
                <p v-else>
                  有 {{ pendingCount }} 篇文档还没按当前策略「{{ strategies[form.chunk_strategy] || form.chunk_strategy }}」进入索引。已有片段不会自动更新，<b>重建索引</b>后才会生效。
                </p>
                <button class="btn-mini accent" type="button" @click="goRebuild">前往重建</button>
              </div>
            </Transition>
          </section>

          <!-- ============================== 重建索引 ============================== -->
          <section id="sv-rebuild" class="panel sv-panel" aria-labelledby="sv-h-rebuild">
            <header class="sv-head">
              <div class="sv-head-text">
                <h3 id="sv-h-rebuild">重建索引</h3>
                <p>让分片与向量和当前配置保持一致</p>
              </div>
              <div class="sv-head-side sv-meta">
                <span class="sv-meta-item">当前 {{ docCount }} 篇文档 · {{ chunkCount }} 个片段</span>
              </div>
            </header>

            <div class="sv-rows">
              <div class="sv-row sv-row-inline">
                <div class="row-text">
                  <span class="row-title">
                    增量重建
                    <span v-if="strategyDirty" class="sv-tag warn">
                      {{ counts.index_empty ? '索引为空' : `${pendingCount} 篇待重建` }}
                    </span>
                  </span>
                  <p class="row-desc">只为新增、变更或待重建的文档重新切片并生成向量，其余保持不动；通常几秒完成</p>
                </div>
                <div class="row-ctrl">
                  <button
                    ref="incBtnRef"
                    class="btn primary sv-btn"
                    type="button"
                    :disabled="!!busy"
                    @click="runRebuild(false)"
                  >
                    <Icon name="refresh" :size="15" :class="{ 'sv-spin': busy === 'inc' }" />
                    <span>{{ busy === 'inc' ? '重建中…' : '增量重建' }}</span>
                  </button>
                </div>
              </div>

              <div class="sv-row sv-row-inline">
                <div class="row-text">
                  <span class="row-title">全量重建</span>
                  <p class="row-desc">清空当前知识库的向量集合，再把全部 {{ docCount }} 篇文档重新切片并生成向量；较慢，但能彻底清掉旧索引残留</p>
                </div>
                <div class="row-ctrl">
                  <button class="btn sv-btn" type="button" :disabled="!!busy" @click="askFullRebuild">
                    <span>{{ busy === 'full' ? '重建中…' : '全量重建…' }}</span>
                  </button>
                </div>
              </div>
            </div>

            <div v-if="busy" class="sv-progress" role="status" aria-live="polite">
              <div class="sv-progress-head">
                <i class="sv-spinner" aria-hidden="true" />
                <span>{{ busy === 'full' ? '正在全量重建索引，文档较多时需要一会儿…' : '正在增量重建索引…' }}</span>
              </div>
              <div class="sv-progress-track" aria-hidden="true"><i /></div>
            </div>

            <Transition name="notice">
              <div v-if="rebuildResult" class="sv-result" :class="rebuildResult.error ? 'bad' : 'ok'" role="status" aria-live="polite">
                <template v-if="rebuildResult.error">
                  <span class="sv-result-ico" aria-hidden="true"><Icon name="alert" :size="15" /></span>
                  <div class="sv-result-body">
                    <b>重建失败</b>
                    <p>{{ rebuildResult.error }}</p>
                  </div>
                  <button class="btn-mini" type="button" :disabled="!!busy" @click="runRebuild(lastFull)">重试</button>
                </template>
                <template v-else>
                  <span class="sv-result-ico" aria-hidden="true"><Icon name="check" :size="15" /></span>
                  <div class="sv-result-body">
                    <b>{{ rebuildResult.rebuilt === 0 && rebuildResult.skipped > 0 ? '无需重建，索引已是最新' : '重建完成' }}</b>
                    <div class="sv-result-stats">
                      <span><i>重建</i><em>{{ rebuildResult.rebuilt }}</em></span>
                      <span><i>跳过</i><em>{{ rebuildResult.skipped }}</em></span>
                      <span><i>片段</i><em>{{ rebuildResult.chunks }}</em></span>
                      <span :class="{ 'is-bad': rebuildFailed.length > 0 }"><i>失败</i><em>{{ rebuildFailed.length }}</em></span>
                    </div>
                    <ul v-if="rebuildFailed.length" class="sv-fails">
                      <li v-for="(f, i) in rebuildFailed" :key="i">{{ f.name }}：{{ f.reason }}</li>
                    </ul>
                  </div>
                </template>
              </div>
            </Transition>
          </section>
          </template>

          <!-- 索引与健康：只读配置 + 来自运营报告的建议 -->
          <template v-else-if="tab === 'config'">
          <!-- ============================== 索引配置（只读） ============================== -->
          <section class="panel sv-panel" aria-labelledby="sv-h-config">
            <header class="sv-head">
              <div class="sv-head-text">
                <h3 id="sv-h-config">索引配置</h3>
                <p>决定当前索引指纹的输入项，只读</p>
              </div>
              <div class="sv-head-side">
                <button
                  v-if="fp"
                  class="sv-fp"
                  type="button"
                  :title="copied ? '已复制到剪贴板' : '点击复制索引指纹'"
                  :aria-label="`索引指纹 ${fp.fingerprint}，点击复制`"
                  @click="copyFp"
                >
                  <span class="sv-fp-k">指纹</span>
                  <code>{{ fp.fingerprint }}</code>
                  <Icon :name="copied ? 'check' : 'copy'" :size="12" />
                </button>
              </div>
            </header>

            <div v-if="fpLoading && !fp" class="sv-skel-list" role="status" aria-label="正在读取索引配置">
              <div v-for="n in 6" :key="n" class="sv-skel-row">
                <span class="sv-skel" style="width: 92px" />
                <span class="sv-skel" style="width: 116px" />
              </div>
            </div>
            <div v-else-if="fpError && !fp" class="sv-banner bad" role="alert">
              <Icon name="alert" :size="15" />
              <span class="sv-banner-text">读取索引配置失败：{{ fpError }}</span>
              <button class="btn-mini" type="button" @click="loadFingerprint">重试</button>
            </div>

            <template v-else-if="fp">
              <div class="sv-rows">
                <div v-for="row in fieldRows" :key="row.key" class="sv-row kv-row">
                  <div class="kv-text">
                    <span class="kv-label">{{ row.label }}</span>
                    <span class="kv-hint">{{ row.hint }}</span>
                  </div>
                  <span class="kv-value" :title="row.value">{{ row.value }}</span>
                </div>
              </div>

              <div class="sv-note">
                <Icon name="info" :size="16" class="sv-note-ico" />
                <div class="sv-note-body">
                  <p>
                    这些配置来自 <code>.env</code> 与代码默认值，修改需要编辑文件并重启 <code>api.py</code>；索引指纹会随之变化，届时需要重建索引。
                  </p>
                  <p v-if="collectionText.length" class="sv-collections">
                    当前集合：
                    <code v-for="c in collectionText" :key="c">{{ c }}</code>
                  </p>
                </div>
              </div>
            </template>
          </section>

          <!-- ============================== 健康建议 ============================== -->
          <section v-if="todos.length" class="panel sv-panel" aria-labelledby="sv-h-advice">
            <header class="sv-head">
              <div class="sv-head-text">
                <h3 id="sv-h-advice">健康建议</h3>
                <p>来自知识运营报告，按优先级排序</p>
              </div>
              <div class="sv-head-side sv-meta">
                <span class="sv-meta-item">健康分 {{ ops.health ?? '—' }} · 等级 {{ ops.grade ?? '—' }}</span>
              </div>
            </header>

            <div class="sv-rows">
              <div v-for="(a, i) in todos" :key="i" class="sv-row sv-advice">
                <span class="sv-prio" :class="'p' + (a.priority || 3)">{{ priorityText(a.priority) }}</span>
                <div class="sv-advice-text">
                  <b>{{ a.title }}</b>
                  <span v-if="a.detail">{{ a.detail }}</span>
                </div>
                <button v-if="a.kind === 'index'" class="btn-mini accent" type="button" @click="goRebuild">前往重建</button>
              </div>
            </div>

            <p v-if="ops.generated_at" class="sv-foot sv-foot-plain">报告生成于 {{ ops.generated_at }}</p>
          </section>
          </template>

          <!-- 检索试跑：只召回不生成，用来验证参数 -->
          <template v-else>
          <!-- ============================== 检索试跑 ============================== -->
          <section class="panel sv-panel" aria-labelledby="sv-h-trial">
            <header class="sv-head">
              <div class="sv-head-text">
                <h3 id="sv-h-trial">检索试跑</h3>
                <p>只召回片段、不生成答案；用来确认问法、阈值和链路是否合理</p>
              </div>
              <div class="sv-head-side sv-meta">
                <span class="sv-meta-item">{{ trialParamText }}</span>
              </div>
            </header>

            <div class="sv-search-row">
              <div class="sv-search" :class="{ 'is-busy': searching }">
                <Icon name="search" :size="16" class="sv-search-ico" />
                <input
                  v-model="query"
                  type="text"
                  placeholder="输入一个问题，看看会召回哪些片段"
                  aria-label="试跑检索问题"
                  autocomplete="off"
                  spellcheck="false"
                  @keydown.enter.prevent="runSearch()"
                />
                <button v-if="query" class="sv-search-clear" type="button" aria-label="清空问题" @click="clearSearch">
                  <Icon name="close" :size="12" />
                </button>
              </div>
              <button class="btn primary sv-btn sv-search-btn" type="button" :disabled="searching || !query.trim()" @click="runSearch()">
                <Icon name="search" :size="15" />
                <span>{{ searching ? '检索中…' : '检索' }}</span>
              </button>
            </div>

            <!-- 试跑前的引导 -->
            <div v-if="!searchResult && !searching && !searchError" class="sv-suggest">
              <span class="sv-suggest-label">试试</span>
              <button
                v-for="s in suggestions"
                :key="s"
                class="chip sv-chip"
                type="button"
                @click="runSearch(s)"
              >
                {{ s }}
              </button>
            </div>

            <!-- 检索中 -->
            <div v-if="searching" class="sv-loading sv-loading-gap" role="status">
              <i class="sv-spinner" aria-hidden="true" />正在检索，按当前架构选择链路…
            </div>

            <!-- 检索失败 -->
            <div v-if="searchError" class="sv-banner bad sv-banner-gap" role="alert">
              <Icon name="alert" :size="15" />
              <span class="sv-banner-text">检索失败：{{ searchError }}</span>
              <button class="btn-mini" type="button" :disabled="searching || !query.trim()" @click="runSearch()">重试</button>
            </div>

            <!-- 检索结果 -->
            <template v-if="searchResult && !searching">
              <div class="sv-trial-meta">
                <span class="sv-mode-pill">{{ searchModeLabel }}</span>
                <span class="sv-meta-count"><b>{{ hitsView.length }}</b> 条命中</span>
                <span v-if="statusInfo" class="sv-status" :class="'s-' + statusInfo.tone">
                  <i aria-hidden="true" />{{ statusInfo.text }}
                </span>
                <span v-if="traceMs > 0" class="sv-dur">耗时 {{ Math.round(traceMs) }} ms</span>
                <button
                  v-if="traceSteps.length"
                  class="sv-trace-btn"
                  type="button"
                  :aria-expanded="showTrace"
                  aria-controls="sv-trace-panel"
                  @click="showTrace = !showTrace"
                >
                  <span>检索链路</span>
                  <Icon name="chevron-down" :size="13" :class="{ 'is-open': showTrace }" />
                </button>
              </div>

              <Transition name="notice">
                <ol v-if="showTrace && traceSteps.length" id="sv-trace-panel" class="sv-trace">
                  <li v-for="(t, i) in traceSteps" :key="i">
                    <i class="sv-trace-dot" aria-hidden="true" />
                    <div class="sv-trace-body">
                      <div class="sv-trace-top">
                        <b>{{ t.label || t.step }}</b>
                        <span v-if="t.ms !== undefined && t.ms !== null">{{ Number(t.ms).toFixed(1) }} ms</span>
                      </div>
                      <p v-if="t.detail">{{ t.detail }}</p>
                    </div>
                  </li>
                </ol>
              </Transition>

              <div v-if="hitsView.length" class="sv-hits">
                <article
                  v-for="h in hitsView"
                  :key="h.key"
                  class="sv-hit"
                  :style="{ '--i': Math.min(h.rank - 1, 8) }"
                >
                  <div class="sv-hit-head">
                    <span class="sv-hit-rank" aria-hidden="true">{{ h.rank }}</span>
                    <span class="sv-hit-src" :title="h.source">{{ h.source }}</span>
                    <span class="sv-hit-score" :title="'原始相关度分数'">{{ h.scoreText }}</span>
                  </div>
                  <div class="sv-hit-bar" aria-hidden="true"><i :style="{ width: h.bar.toFixed(1) + '%' }" /></div>
                  <div v-if="h.section || h.page || h.docType || h.modality || h.evidence" class="sv-hit-meta">
                    <span v-if="h.section">§ {{ h.section }}</span>
                    <span v-if="h.page">第 {{ h.page }} 页</span>
                    <span v-if="h.docType">{{ h.docType }}</span>
                    <span v-if="h.modality">{{ h.modality }}</span>
                    <span v-if="h.evidence" class="is-evidence">{{ h.evidence }}</span>
                  </div>
                  <div v-if="h.text" class="sv-hit-text" :class="{ 'is-open': h.expanded }">{{ h.text }}</div>
                  <button
                    v-if="h.long"
                    class="sv-hit-more"
                    type="button"
                    :aria-expanded="h.expanded"
                    @click="toggleHit(h.key)"
                  >
                    <span>{{ h.expanded ? '收起原文' : '展开原文' }}</span>
                    <Icon name="chevron-down" :size="12" :class="{ 'is-open': h.expanded }" />
                  </button>
                </article>
              </div>

              <div v-else class="empty sv-empty">
                <Icon name="search" :size="24" />
                <b>没有命中</b>
                <span>没有片段达到当前阈值 {{ minScoreText }}。可以降低相关度阈值、提高召回片段数，或换一种问法再试。</span>
              </div>
            </template>
          </section>
          </template>
        </section>
      </Transition>
    </div>

    <!-- 全量重建确认弹层：危险动作，Esc / 点遮罩取消，红色确认键 -->
    <Teleport to="body">
      <Transition name="dlg">
        <div v-if="confirmFull" class="dlg-mask" @click.self="closeConfirm">
          <div
            class="dlg"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="sv-dlg-title"
            aria-describedby="sv-dlg-desc"
            @keydown="onDialogKeydown"
          >
            <span class="dlg-ico danger" aria-hidden="true"><Icon name="alert" :size="22" /></span>
            <h2 id="sv-dlg-title">全量重建索引？</h2>
            <p id="sv-dlg-desc">
              会清空当前知识库的向量集合，再对全部 {{ docCount }} 篇文档重新切片并生成向量。文档本身不会被删除，但重建期间检索结果可能不完整，文档较多时需要较长时间。
            </p>
            <div class="dlg-actions">
              <button class="btn" type="button" @click="closeConfirm">取消</button>
              <button ref="confirmBtn" class="btn primary danger" type="button" @click="confirmFullRebuild">全量重建</button>
            </div>
          </div>
        </div>
      </Transition>
    </Teleport>
  </div>
</template>

<style scoped>
.view {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
}

/* 底部贴齐左右两栏白卡：内容不满一屏时整列撑满，滚到底时最后一张卡直接贴主区底边 */
.view > .content {
  flex: 1 0 auto;
  padding-bottom: 0;
}

/* 主栏宽度随侧栏 / 助手收展变化，用容器查询而不是视口断点 */
.sv-content {
  gap: 26px;
  container-type: inline-size;
}

/* ---------------------------------------------------------------- 分段控件（分区切换） */
.sv-tabbar {
  position: relative;
  align-self: center;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  width: min(100%, 460px);
  padding: 3px;
  border-radius: 999px;
  background: rgba(118, 118, 128, 0.14);
  box-shadow: inset 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  isolation: isolate;
}

.sv-tabbar-ink {
  position: absolute;
  top: 3px;
  bottom: 3px;
  left: 3px;
  width: calc((100% - 6px) / 4);
  border-radius: 999px;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.12), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  transition: transform 380ms var(--ease-move);
  pointer-events: none;
  z-index: 0;
  will-change: transform;
}

.sv-tabbar-seg {
  position: relative;
  z-index: 1;
  height: 36px;
  border-radius: 999px;
  font-size: 13.5px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: #48484d;
  white-space: nowrap;
  user-select: none;
  transition: color 220ms var(--ease-emphasis);
}

.sv-tabbar-seg:hover:not(.is-on) {
  color: var(--label);
}

.sv-tabbar-seg.is-on {
  color: var(--label);
  font-weight: 600;
}

.sv-tabbar-seg:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 1px;
}

/* 分区内容：卡片之间留足呼吸，一次只看一页 */
.sv-tabpanel {
  display: flex;
  flex-direction: column;
  flex: 1 0 auto;
  gap: 24px;
  outline: none;
}

/* 当前分区最后一张卡吃满剩余高度，底边和左右两栏白卡齐平 */
.sv-tabpanel > :last-child {
  flex: 1 0 auto;
}

/* 切页：旧内容 120ms 淡出，新内容 300ms 上浮淡入（只动 opacity / transform） */
.tabpanel-enter-active {
  transition: opacity 200ms var(--ease-emphasis), transform 300ms var(--ease-move);
}

.tabpanel-leave-active {
  transition: opacity 120ms var(--ease-emphasis);
}

.tabpanel-enter-from {
  opacity: 0;
  transform: translate3d(0, 8px, 0);
}

.tabpanel-leave-to {
  opacity: 0;
}

/* ---------------------------------------------------------------- 概览统计卡 */
.sv-stat {
  display: flex;
  flex-direction: column;
  padding: 18px 20px 20px;
  border-radius: 14px;
  transition: none;
}

.sv-stat:hover {
  transform: none;
  box-shadow: var(--shadow-1);
}

.sv-stat .stat-head {
  font-size: 13px;
  font-weight: 500;
  color: var(--label-2);
}

.sv-stat .stat-value {
  margin-top: 8px;
  font-size: 30px;
  line-height: 1.08;
}

.sv-stat .stat-value.is-text {
  font-size: 17px;
  line-height: 32px;
  letter-spacing: -0.01em;
}

.sv-stat .stat-sub {
  margin-top: 6px;
  white-space: normal;
  overflow: visible;
  text-overflow: clip;
  line-height: 1.45;
  font-size: 12.5px;
  color: var(--label-2);
}

.tone-warn {
  color: var(--warn);
}

.tone-ok {
  color: var(--ok);
}

/* ---------------------------------------------------------------- 面板与组头 */
.sv-panel {
  padding: 28px 30px;
}

.sv-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 16px;
  margin-bottom: 22px;
}

.sv-head-text {
  min-width: 0;
}

.sv-head h3 {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: var(--label);
}

.sv-head p {
  margin: 6px 0 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--label-2);
}

.sv-head-side {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-height: 26px;
}

.sv-meta {
  font-size: 12.5px;
  line-height: 1.5;
}

.sv-meta-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--label-2);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.sv-meta-item.ok {
  color: #157f3c;
}

.sv-meta-item.bad {
  color: var(--danger);
}

/* 保存状态切换：只淡入淡出，不挤动布局 */
.swap-enter-active,
.swap-leave-active {
  transition: opacity 140ms var(--ease-emphasis);
}

.swap-enter-from,
.swap-leave-to {
  opacity: 0;
}

/* ---------------------------------------------------------------- 设置行 */
.sv-rows {
  display: flex;
  flex-direction: column;
}

.sv-row {
  padding: 18px 0;
}

.sv-row + .sv-row {
  border-top: 0.5px solid var(--line);
}

.sv-row:first-child {
  padding-top: 0;
}

.sv-row:last-child {
  padding-bottom: 0;
}

.sv-row-inline {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.row-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.row-title {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 15px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: var(--label);
}

.row-desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
}

.row-ctrl {
  flex: none;
  display: flex;
  align-items: center;
}

/* 下拉菜单（macOS 弹窗按钮样式）：白底 + 细描边 + 蓝色焦点环 */
.popup {
  appearance: none;
  -webkit-appearance: none;
  height: 38px;
  min-width: 220px;
  max-width: 100%;
  padding: 0 38px 0 14px;
  border: 1px solid rgba(0, 0, 0, 0.1);
  border-radius: 10px;
  background-color: #fff;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%236e6e73' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 14px center;
  font-size: 14px;
  font-weight: 500;
  color: var(--label);
  cursor: pointer;
  box-shadow: 0 0.5px 1.5px rgba(0, 0, 0, 0.05);
  transition: border-color 200ms var(--ease-emphasis), box-shadow 200ms var(--ease-emphasis),
    background-color 200ms var(--ease-emphasis);
}

.popup:hover {
  background-color: #fbfbfd;
  border-color: rgba(0, 0, 0, 0.18);
}

.popup:focus-visible {
  outline: none;
  border-color: rgba(0, 113, 227, 0.72);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.16);
}

.popup:active {
  background-color: var(--apple-grey);
}

.popup:disabled {
  opacity: 0.5;
  cursor: default;
}

/* ---------------------------------------------------------------- 滑块 */
.sr-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 4px;
}

.sr-val {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

.sr-val small {
  margin-left: 4px;
  font-size: 12px;
  font-weight: 400;
  color: var(--label-2);
}

.range {
  -webkit-appearance: none;
  appearance: none;
  display: block;
  width: 100%;
  height: 34px;
  margin: 8px 0 0;
  padding: 0;
  border-radius: 999px;
  background-color: transparent;
  /* 填充条终点对准滑块圆心：11px + (宽 - 22px) × 比例 */
  background-image: linear-gradient(
    to right,
    var(--system-blue) 0,
    var(--system-blue) calc(11px + (100% - 22px) * var(--frac, 0)),
    #e4e5e9 calc(11px + (100% - 22px) * var(--frac, 0)),
    #e4e5e9 100%
  );
  background-size: 100% 4px;
  background-position: center;
  background-repeat: no-repeat;
  cursor: pointer;
}

.range::-webkit-slider-runnable-track {
  height: 4px;
  background: transparent;
}

.range::-webkit-slider-thumb {
  -webkit-appearance: none;
  width: 22px;
  height: 22px;
  margin-top: -9px;
  border-radius: 50%;
  background: #fff;
  border: 0.5px solid rgba(0, 0, 0, 0.12);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.22), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  transition: transform 160ms var(--ease-move), box-shadow 160ms var(--ease-emphasis);
}

.range:hover::-webkit-slider-thumb {
  transform: scale(1.05);
}

.range:active::-webkit-slider-thumb {
  transform: scale(1.14);
}

.range:focus-visible {
  outline: none;
}

.range:focus-visible::-webkit-slider-thumb {
  box-shadow: 0 0 0 4px rgba(0, 113, 227, 0.22), 0 1px 4px rgba(0, 0, 0, 0.22);
}

/* Firefox：各自绘制进度条和滑块 */
.range::-moz-range-track {
  height: 4px;
  border-radius: 999px;
  background: #e4e5e9;
}

.range::-moz-range-progress {
  height: 4px;
  border-radius: 999px;
  background: var(--system-blue);
}

.range::-moz-range-thumb {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: #fff;
  border: 0.5px solid rgba(0, 0, 0, 0.12);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.22);
}

.range:focus-visible::-moz-range-thumb {
  box-shadow: 0 0 0 4px rgba(0, 113, 227, 0.22), 0 1px 4px rgba(0, 0, 0, 0.22);
}

@supports (-moz-appearance: none) {
  .range {
    background-image: none;
  }
}

.sr-scale {
  display: flex;
  justify-content: space-between;
  margin-top: 2px;
  padding: 0 2px;
  font-size: 12px;
  line-height: 1.4;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

/* ---------------------------------------------------------------- 面板脚注 */
.sv-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  margin-top: 22px;
  padding-top: 18px;
  border-top: 0.5px solid var(--line);
  font-size: 13px;
  line-height: 1.55;
  color: var(--label-2);
}

.sv-foot-plain {
  display: block;
}

.sv-defaults {
  min-width: 0;
  font-variant-numeric: tabular-nums;
}

/* ---------------------------------------------------------------- 小按钮 / 标签 */
.btn-mini {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  gap: 6px;
  height: 32px;
  padding: 0 14px;
  border-radius: 999px;
  border: 0.5px solid rgba(0, 0, 0, 0.14);
  background: #fff;
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
  white-space: nowrap;
  transition: background-color 200ms var(--ease-emphasis), transform 140ms var(--ease-emphasis),
    opacity 200ms var(--ease-emphasis), color 200ms var(--ease-emphasis);
}

.btn-mini:hover:not(:disabled) {
  background: var(--apple-grey);
}

.btn-mini:active:not(:disabled) {
  transform: scale(0.96);
}

.btn-mini:disabled {
  opacity: 0.4;
  cursor: default;
}

.btn-mini.accent {
  color: var(--system-blue);
  border-color: rgba(0, 113, 227, 0.34);
}

.btn-mini.accent:hover:not(:disabled) {
  background: var(--blue-soft);
}

.sv-tag {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 500;
  letter-spacing: 0;
}

.sv-tag.warn {
  background: rgba(255, 149, 0, 0.14);
  color: var(--warn);
}

/* ---------------------------------------------------------------- 切片策略单选列表 */
.sv-radios {
  display: flex;
  flex-direction: column;
}

.sv-radio {
  display: flex;
  align-items: flex-start;
  gap: 14px;
  width: 100%;
  padding: 16px 0;
  text-align: left;
  cursor: pointer;
}

.sv-radio + .sv-radio {
  border-top: 0.5px solid var(--line);
}

.sv-radio:first-child {
  padding-top: 2px;
}

.sv-radio:last-child {
  padding-bottom: 0;
}

.sv-radio-dot {
  position: relative;
  flex: none;
  width: 20px;
  height: 20px;
  margin-top: 0;
  border-radius: 50%;
  border: 1.5px solid rgba(0, 0, 0, 0.24);
  background: transparent;
  transition: border-color 200ms var(--ease-emphasis), background-color 200ms var(--ease-emphasis),
    transform 150ms var(--ease-emphasis);
}

.sv-radio-dot i {
  position: absolute;
  inset: 0;
  width: 9px;
  height: 9px;
  margin: auto;
  border-radius: 50%;
  background: #fff;
  transform: scale(0);
  transition: transform 260ms var(--ease-move);
}

.sv-radio:hover .sv-radio-dot {
  border-color: rgba(0, 0, 0, 0.42);
}

.sv-radio:active .sv-radio-dot {
  transform: scale(0.9);
}

.sv-radio.is-on .sv-radio-dot {
  border-color: var(--system-blue);
  background: var(--system-blue);
}

.sv-radio.is-on .sv-radio-dot i {
  transform: scale(1);
}

.sv-radio:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 2px;
  border-radius: 8px;
}

.sv-radio-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.sv-radio-title {
  font-size: 15px;
  font-weight: 500;
  color: var(--label);
  letter-spacing: -0.005em;
}

.sv-radio.is-on .sv-radio-title {
  font-weight: 600;
}

.sv-radio-desc {
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
}

/* ---------------------------------------------------------------- 三段长度 */
.sv-sizes {
  margin-top: 18px;
  padding-top: 18px;
  border-top: 1px solid var(--line);
}

.sv-sizes-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.sv-sizes-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--label-1);
}

.sv-sizes-hint {
  font-size: 12px;
  color: var(--label-3);
}

.sv-sizes-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.sv-size-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.sv-size-label {
  font-size: 12px;
  color: var(--label-2);
}

.sv-size-input {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 10px;
  border: 1px solid var(--line);
  border-radius: 9px;
  background: var(--fill-1);
  transition: border-color 0.16s ease, background 0.16s ease;
}

.sv-size-input:focus-within {
  border-color: var(--accent);
  background: var(--bg-1);
}

.sv-size-input input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  font: inherit;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  color: var(--label-1);
}

.sv-size-input input::placeholder {
  color: var(--label-3);
}

.sv-size-input i {
  font-style: normal;
  font-size: 12px;
  color: var(--label-3);
}

.sv-size-desc {
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--label-3);
}

@media (max-width: 720px) {
  .sv-sizes-grid {
    grid-template-columns: 1fr;
  }
}

/* ---------------------------------------------------------------- 提示条 / 错误条 */
.sv-notice {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 20px;
  padding: 13px 16px;
  border-radius: 12px;
  font-size: 13.5px;
  line-height: 1.55;
}

.sv-notice p {
  flex: 1;
  min-width: 0;
  margin: 0;
}

.sv-notice b {
  font-weight: 600;
}

.sv-notice.warn {
  background: #fff7e8;
  border: 0.5px solid #f0dcb4;
  color: #8a5a00;
}

.notice-enter-active {
  transition: opacity 200ms var(--ease-emphasis), transform 280ms var(--ease-move);
}

.notice-leave-active {
  transition: opacity 120ms var(--ease-emphasis);
}

.notice-enter-from {
  opacity: 0;
  transform: translate3d(0, -4px, 0);
}

.notice-leave-to {
  opacity: 0;
}

.sv-banner {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 12px;
  font-size: 13.5px;
  line-height: 1.5;
}

.sv-banner.bad {
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
}

.sv-banner-text {
  flex: 1;
  min-width: 0;
}

.sv-banner-gap {
  margin-top: 16px;
}

.sv-loading {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 0 4px;
  font-size: 13.5px;
  color: var(--label-2);
}

.sv-loading-gap {
  margin-top: 18px;
}

.sv-spinner {
  flex: none;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  border: 1.5px solid rgba(0, 0, 0, 0.12);
  border-top-color: var(--label-2);
  animation: sv-spin 800ms linear infinite;
}

.sv-spin {
  animation: sv-spin 800ms linear infinite;
}

@keyframes sv-spin {
  to {
    transform: rotate(360deg);
  }
}

/* ---------------------------------------------------------------- 指纹与只读配置 */
.sv-fp {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 32px;
  padding: 0 13px;
  border-radius: 999px;
  background: var(--tint-soft);
  color: var(--tint);
  font-size: 12.5px;
  transition: background-color 200ms var(--ease-emphasis), transform 140ms var(--ease-emphasis);
}

.sv-fp:hover {
  background: rgba(0, 113, 227, 0.13);
}

.sv-fp:active {
  transform: scale(0.96);
}

.sv-fp-k {
  color: var(--label-2);
}

.sv-fp code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12.5px;
  letter-spacing: 0.02em;
}

.kv-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 16px;
}

.kv-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.kv-label {
  font-size: 15px;
  font-weight: 500;
  color: var(--label);
}

.kv-hint {
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
}

.kv-value {
  flex: 0 1 auto;
  max-width: 58%;
  text-align: right;
  font-size: 14px;
  font-weight: 500;
  color: var(--label);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sv-note {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-top: 20px;
  padding: 14px 16px;
  border-radius: 12px;
  background: var(--fill-2);
  border: 0.5px solid var(--line);
}

.sv-note-ico {
  flex: none;
  margin-top: 1px;
  color: var(--label-2);
}

.sv-note-body {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--label-2);
}

.sv-note-body p {
  margin: 0;
}

.sv-note-body p + p {
  margin-top: 6px;
}

.sv-note-body code,
.sv-collections code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  padding: 1px 6px;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.05);
  color: #3c424b;
  word-break: break-all;
}

.sv-collections {
  font-variant-numeric: tabular-nums;
}

/* 骨架屏：只动透明度 */
.sv-skel-list {
  display: flex;
  flex-direction: column;
  gap: 24px;
  padding: 6px 0 4px;
}

.sv-skel-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.sv-skel {
  display: block;
  height: 14px;
  border-radius: 7px;
  background: var(--apple-grey);
  animation: sv-pulse 1.4s ease-in-out infinite;
}

@keyframes sv-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.45;
  }
}

/* ---------------------------------------------------------------- 重建索引 */
.sv-btn {
  height: 38px;
  padding: 0 20px;
  font-size: 14px;
}

.sv-btn.primary:hover:not(:disabled) {
  transform: translateY(-1px);
  box-shadow: 0 6px 16px rgba(0, 113, 227, 0.34);
}

.sv-progress {
  margin-top: 20px;
  padding: 14px 16px;
  border-radius: 12px;
  background: var(--fill-2);
  border: 0.5px solid var(--line);
}

.sv-progress-head {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 13.5px;
  color: var(--label-2);
}

.sv-progress-track {
  position: relative;
  height: 4px;
  margin-top: 10px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.06);
  overflow: hidden;
}

.sv-progress-track i {
  position: absolute;
  top: 0;
  bottom: 0;
  left: 0;
  width: 36%;
  border-radius: 999px;
  background: var(--system-blue);
  animation: sv-indeterminate 1.25s var(--ease-emphasis) infinite;
  will-change: transform;
}

@keyframes sv-indeterminate {
  from {
    transform: translate3d(-110%, 0, 0);
  }
  to {
    transform: translate3d(310%, 0, 0);
  }
}

@media (prefers-reduced-motion: reduce) {
  .sv-progress-track i {
    animation: none;
    left: 32%;
    width: 36%;
  }

  .sv-spinner,
  .sv-spin {
    animation: none;
  }
}

.sv-result {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  margin-top: 20px;
  padding: 14px 16px;
  border-radius: 12px;
  font-size: 13.5px;
  line-height: 1.55;
}

.sv-result.ok {
  background: #f0f9f2;
  border: 0.5px solid #cfe9d6;
  color: #1b6b3a;
}

.sv-result.bad {
  background: #fdf1f0;
  border: 0.5px solid #f3d3d0;
  color: #97342c;
}

.sv-result-ico {
  flex: none;
  margin-top: 1px;
}

.sv-result-body {
  flex: 1;
  min-width: 0;
}

.sv-result-body b {
  display: block;
  font-size: 14.5px;
  font-weight: 600;
}

.sv-result-body p {
  margin: 2px 0 0;
}

.sv-result-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 18px;
  margin-top: 6px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.sv-result-stats i {
  font-style: normal;
  margin-right: 5px;
}

.sv-result-stats em {
  font-style: normal;
  font-weight: 600;
  color: var(--label);
}

.sv-result-stats .is-bad em {
  color: #97342c;
}

.sv-fails {
  margin: 8px 0 0;
  padding-left: 16px;
  color: #97342c;
  font-size: 13px;
  line-height: 1.6;
}

/* ---------------------------------------------------------------- 检索试跑 */
.sv-search-row {
  display: flex;
  align-items: center;
  gap: 10px;
}

.sv-search {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 10px;
  height: 46px;
  padding: 0 12px 0 15px;
  border-radius: 12px;
  background: rgba(118, 118, 128, 0.12);
  border: 1px solid transparent;
  color: var(--label-2);
  transition: background-color 200ms var(--ease-emphasis), border-color 200ms var(--ease-emphasis),
    box-shadow 200ms var(--ease-emphasis), color 200ms var(--ease-emphasis);
}

.sv-search:focus-within {
  background: #fff;
  border-color: rgba(0, 113, 227, 0.6);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.14);
  color: var(--system-blue);
}

.sv-search-ico {
  flex: none;
}

.sv-search input {
  flex: 1;
  min-width: 0;
  height: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  outline: none;
  font-size: 15px;
  color: var(--label);
}

.sv-search input::placeholder {
  color: var(--label-2);
}

.sv-search-clear {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.16);
  color: #fff;
  transition: background-color 160ms var(--ease-emphasis), transform 140ms var(--ease-emphasis);
}

.sv-search-clear:hover {
  background: rgba(0, 0, 0, 0.32);
}

.sv-search-clear:active {
  transform: scale(0.9);
}

.sv-search-btn {
  height: 46px;
  padding: 0 24px;
}

.sv-suggest {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 18px;
}

.sv-suggest-label {
  font-size: 13px;
  color: var(--label-2);
}

.sv-chip {
  height: 34px;
  padding: 0 15px;
  font-size: 13px;
  background: var(--apple-grey);
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sv-chip:active {
  transform: scale(0.96);
}

/* 结果头 */
.sv-trial-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 14px;
  margin-top: 24px;
  padding-top: 20px;
  border-top: 0.5px solid var(--line);
  font-size: 13px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.sv-mode-pill {
  display: inline-flex;
  align-items: center;
  height: 26px;
  padding: 0 12px;
  border-radius: 999px;
  background: var(--tint-soft);
  color: var(--tint);
  font-weight: 500;
  font-size: 12.5px;
}

.sv-meta-count b {
  font-weight: 600;
  color: var(--label);
}

.sv-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
}

.sv-status i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--label-2);
}

.sv-status.s-ok {
  color: #157f3c;
}

.sv-status.s-ok i {
  background: var(--success-green);
}

.sv-status.s-warn {
  color: var(--warn);
}

.sv-status.s-warn i {
  background: #ff9500;
}

.sv-status.s-bad {
  color: var(--danger);
}

.sv-status.s-bad i {
  background: var(--alert-red);
}

.sv-dur {
  color: var(--label-2);
}

.sv-trace-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 30px;
  margin-left: auto;
  padding: 0 10px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 500;
  color: var(--system-blue);
  transition: background-color 200ms var(--ease-emphasis), transform 140ms var(--ease-emphasis);
}

.sv-trace-btn:hover {
  background: var(--blue-soft);
}

.sv-trace-btn:active {
  transform: scale(0.96);
}

.sv-trace-btn svg,
.sv-hit-more svg {
  transition: transform 260ms var(--ease-move);
}

.sv-trace-btn svg.is-open,
.sv-hit-more svg.is-open {
  transform: rotate(180deg);
}

/* 检索链路 */
.sv-trace {
  list-style: none;
  margin: 14px 0 0;
  padding: 14px 16px;
  border-radius: 12px;
  background: var(--fill-2);
  border: 0.5px solid var(--line);
}

.sv-trace li {
  position: relative;
  display: grid;
  grid-template-columns: 8px minmax(0, 1fr);
  column-gap: 12px;
  padding: 8px 0;
}

.sv-trace li:not(:last-child)::before {
  content: "";
  position: absolute;
  left: 3.5px;
  top: 17px;
  bottom: -17px;
  width: 1px;
  background: rgba(0, 0, 0, 0.1);
}

.sv-trace-dot {
  width: 8px;
  height: 8px;
  margin-top: 5px;
  border-radius: 50%;
  background: var(--system-blue);
}

.sv-trace-top {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  font-size: 14px;
}

.sv-trace-top b {
  font-weight: 500;
  color: var(--label);
}

.sv-trace-top span {
  flex: none;
  font-size: 12px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.sv-trace-body p {
  margin: 4px 0 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
  overflow-wrap: anywhere;
}

/* 命中列表 */
.sv-hits {
  display: flex;
  flex-direction: column;
  margin-top: 8px;
}

.sv-hit {
  padding: 20px 0;
  border-top: 0.5px solid var(--line);
  animation: sv-rise 360ms var(--ease-move) both;
  animation-delay: calc(var(--i, 0) * 28ms);
}

.sv-hit:first-child {
  border-top: 0;
}

.sv-hit:last-child {
  padding-bottom: 0;
}

@keyframes sv-rise {
  from {
    opacity: 0;
    transform: translate3d(0, 6px, 0);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

.sv-hit-head {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 14.5px;
}

.sv-hit-rank {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--apple-grey);
  font-size: 12px;
  font-weight: 600;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.sv-hit-src {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
  color: var(--label);
}

.sv-hit-score {
  flex: none;
  margin-left: auto;
  font-size: 13px;
  font-weight: 500;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.sv-hit-bar {
  height: 4px;
  margin: 10px 0 0 34px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.06);
  overflow: hidden;
}

.sv-hit-bar i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--system-blue);
  opacity: 0.72;
  transition: width 500ms var(--ease-move);
}

.sv-hit-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
  margin: 10px 0 0 34px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--label-2);
}

.sv-hit-meta .is-evidence {
  color: var(--tint);
}

.sv-hit-text {
  margin: 10px 0 0 34px;
  font-size: 13.5px;
  line-height: 1.7;
  color: var(--label-2);
  overflow-wrap: anywhere;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  line-clamp: 2;
  overflow: hidden;
}

.sv-hit-text.is-open {
  display: block;
  -webkit-line-clamp: unset;
  line-clamp: none;
  overflow: visible;
}

.sv-hit-more {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin: 8px 0 0 27px;
  height: 30px;
  padding: 0 7px;
  border-radius: 7px;
  font-size: 13px;
  font-weight: 500;
  color: var(--system-blue);
  transition: background-color 200ms var(--ease-emphasis);
}

.sv-hit-more:hover {
  background: var(--blue-soft);
}

.sv-empty {
  padding: 40px 0 18px;
  text-align: center;
}

.sv-empty span {
  max-width: 380px;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--label-2);
}

/* ---------------------------------------------------------------- 健康建议 */
.sv-advice {
  display: flex;
  align-items: flex-start;
  gap: 14px;
}

.sv-prio {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 24px;
  margin-top: 0;
  padding: 0 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  background: var(--apple-grey);
  color: var(--label-2);
}

.sv-prio.p1 {
  background: rgba(255, 59, 48, 0.1);
  color: #b3261e;
}

.sv-prio.p2 {
  background: var(--blue-soft);
  color: var(--tint);
}

.sv-advice-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.sv-advice-text b {
  font-size: 15px;
  font-weight: 500;
  color: var(--label);
  overflow-wrap: anywhere;
}

.sv-advice-text span {
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
  overflow-wrap: anywhere;
}

/* ---------------------------------------------------------------- 确认弹层 */
.dlg-mask {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: grid;
  place-items: center;
  padding: 24px;
  background: rgba(0, 0, 0, 0.28);
  backdrop-filter: saturate(180%) blur(6px);
}

.dlg {
  width: min(100%, 364px);
  padding: 28px 24px 22px;
  border-radius: 18px;
  background: rgba(255, 255, 255, 0.97);
  box-shadow: var(--shadow-2);
  text-align: center;
}

.dlg-ico {
  width: 48px;
  height: 48px;
  margin: 0 auto 14px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
}

.dlg-ico.danger {
  background: rgba(255, 59, 48, 0.1);
  color: var(--danger);
}

.dlg h2 {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.dlg p {
  margin: 8px 0 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--label-2);
}

.dlg-actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin-top: 24px;
}

.dlg-actions .btn {
  height: 40px;
  padding: 0 12px;
  font-size: 14px;
}

.dlg-actions .btn.primary {
  box-shadow: none;
}

.dlg-actions .btn.primary:hover {
  transform: none;
  box-shadow: none;
}

.dlg-actions .btn.primary.danger {
  background: var(--danger);
}

.dlg-actions .btn.primary.danger:hover {
  background: #c5000f;
}

.dlg-enter-active,
.dlg-leave-active {
  transition: opacity 200ms var(--ease-emphasis);
}

.dlg-enter-active .dlg,
.dlg-leave-active .dlg {
  transition: transform 260ms var(--ease-move), opacity 180ms var(--ease-emphasis);
}

.dlg-enter-from,
.dlg-leave-to {
  opacity: 0;
}

.dlg-enter-from .dlg,
.dlg-leave-to .dlg {
  opacity: 0;
  transform: scale(0.96) translateY(6px);
}

/* ---------------------------------------------------------------- 自适应（按主栏宽度） */
@container (max-width: 560px) {
  .sv-stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@container (max-width: 560px) {
  .sv-row-inline {
    flex-direction: column;
    align-items: stretch;
    gap: 10px;
  }

  .popup {
    width: 100%;
  }

  .row-ctrl {
    justify-content: flex-start;
  }

  .kv-row {
    flex-direction: column;
    gap: 3px;
  }

  .kv-value {
    max-width: 100%;
    text-align: left;
    white-space: normal;
    overflow-wrap: anywhere;
  }
}

@container (max-width: 440px) {
  .sv-search-row {
    flex-direction: column;
    align-items: stretch;
  }

  .sv-search-btn {
    width: 100%;
  }

  .sv-trace-btn {
    margin-left: 0;
  }
}
</style>