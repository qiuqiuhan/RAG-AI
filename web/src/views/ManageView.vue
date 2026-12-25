<script setup>
/**
 * 知识管理：概览 / 版本 / 摘要 / 图谱 / 权限。
 * 版式对照 Apple HIG：
 *   · 换页用等宽分段控件（白色滑块滑过去），带 tablist / tab 语义与方向键切换
 *   · 分组靠留白 + 发丝线，层级靠字号、字重与灰度，不靠底色堆叠
 *   · 加载 / 空态 / 错误都有明确反馈；回滚、清空等动作统一走确认弹层
 *   · 动效只做 transform / opacity，沿用全站 --ease-move 缓动
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import GraphSourcePanel from '../components/GraphSourcePanel.vue'
import RichText from '../components/RichText.vue'
import WorkflowStudio from '../components/WorkflowStudio.vue'
import { api, humanSize } from '../api'
import { TYPE_META, activeKbName, loadGraph, loadWorkspace, metrics, notify, state } from '../store'

const route = useRoute()
const router = useRouter()

const TABS = [
  { key: 'overview', label: '概览' },
  { key: 'versions', label: '版本' },
  { key: 'summaries', label: '摘要' },
  { key: 'graph', label: '图谱' },
  { key: 'workflows', label: '工作流' },
  { key: 'access', label: '权限' },
]
const tab = ref(TABS.some((t) => t.key === route.query.tab) ? route.query.tab : 'overview')
const tabIndex = computed(() => Math.max(0, TABS.findIndex((t) => t.key === tab.value)))
const tabRefs = ref([])

function setTabRef(el, index) {
  if (el) tabRefs.value[index] = el
}

function selectTab(key) {
  if (tab.value !== key) tab.value = key
}

/** 方向键 / Home / End 切换分段（HIG 键盘可达） */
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

/* ---------------------------------------------------------------- 下拉刷新 */
const refreshing = ref(false)

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.all([loadWorkspace(), loadGraph()])
    if (tab.value === 'summaries') await loadSummaries()
    if (tab.value === 'access') await loadPerm()
    if (tab.value === 'versions') {
      versionIndexLoaded.value = false
      await enterVersions()
    }
    notify('已刷新')
  } finally {
    refreshing.value = false
  }
}

/* ---------------------------------------------------------------- 概览 */
const stats = computed(() => state.stats || {})
const know = computed(() => stats.value.knowledge || {})
const usage = computed(() => stats.value.usage || {})

const typeRows = computed(() => {
  const raw = stats.value.types || {}
  const total = Object.values(raw).reduce((sum, n) => sum + (Number(n) || 0), 0) || 1
  return Object.entries(raw)
    .map(([key, count]) => ({
      key,
      label: (TYPE_META[key] || {}).label || key,
      count,
      pct: Math.max(4, Math.round((count / total) * 100)),
    }))
    .sort((a, b) => b.count - a.count)
})

const MODALITY_LABEL = { text: '文本', table: '表格', image: '图像', audio: '音频', video: '视频', formula: '公式' }
const modalityRows = computed(() =>
  Object.entries(know.value.modalities || {})
    .map(([key, count]) => ({ key, label: MODALITY_LABEL[key] || key, count }))
    .sort((a, b) => b.count - a.count),
)
const tagRows = computed(() =>
  Object.entries(know.value.tags || {})
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count)
    .slice(0, 12),
)

const largest = computed(() => (know.value.largest || []).slice(0, 6))
const largestMax = computed(() => Math.max(1, ...largest.value.map((d) => d.size_bytes || 0)))
const largestPct = (doc) => Math.max(4, Math.round(((doc.size_bytes || 0) / largestMax.value) * 100))

const dailyRows = computed(() => {
  const raw = usage.value.daily || {}
  const rows = Object.entries(raw).sort(([a], [b]) => a.localeCompare(b)).slice(-7)
  const max = Math.max(1, ...rows.map(([, item]) => item.questions || 0))
  return rows.map(([day, item]) => ({
    day: day.slice(5),
    full: day,
    value: item.questions || 0,
    height: Math.max(4, Math.round(((item.questions || 0) / max) * 88)),
  }))
})
const dailyTotal = computed(() => dailyRows.value.reduce((sum, row) => sum + row.value, 0))

const summaryDone = computed(() => know.value.summaries?.summarized || 0)
const summaryDocs = computed(() => know.value.summaries?.documents || metrics.value.total || 0)
const summaryRate = computed(() => (summaryDocs.value ? Math.round((summaryDone.value / summaryDocs.value) * 100) : 0))

/* ---------------------------------------------------------------- 确认弹层 */
const dialog = ref(null)
const dialogConfirmEl = ref(null)

function closeDialog() {
  dialog.value = null
}

async function confirmDialog() {
  const run = dialog.value?.run
  dialog.value = null
  if (run) await run()
}

function onGlobalKey(event) {
  if (event.key === 'Escape' && dialog.value) {
    event.preventDefault()
    closeDialog()
  }
}

watch(dialog, async (value) => {
  if (!value) return
  await nextTick()
  dialogConfirmEl.value?.focus()
})

/* ---------------------------------------------------------------- 版本 */
const docs = computed(() => state.docs || [])
const pickedDoc = ref('')
const versions = ref([])
const versionsLoading = ref(false)
const acting = ref('')
const versionIndexLoaded = ref(false)
/** 文档名 → 快照数量；有快照的文档带蓝色计数，列表据此排序与筛选 */
const versionDocCounts = ref(new Map())
const versionDocNames = computed(() => new Set(versionDocCounts.value.keys()))
const versionSnapshotTotal = computed(() => {
  let total = 0
  for (const count of versionDocCounts.value.values()) total += count
  return total
})
const snapshotCount = (doc) => versionDocCounts.value.get(doc.name) || 0

/** 有快照的文档排前面；其余按最近索引时间排 */
const versionDocs = computed(() => {
  const names = versionDocNames.value
  return [...docs.value].sort((a, b) => {
    const diff = Number(names.has(b.name)) - Number(names.has(a.name))
    if (diff) return diff
    return String(a.indexed_at || '').localeCompare(String(b.indexed_at || '')) ||
      String(a.name || '').localeCompare(String(b.name || ''), 'zh')
  })
})
const currentDoc = computed(
  () => docs.value.find((d) => d.id === pickedDoc.value) || versionDocs.value[0] || null,
)

async function loadVersionIndex() {
  try {
    const data = await api.get('/versions')
    const counts = new Map()
    for (const item of data.versions || []) {
      if (item.name) counts.set(item.name, (counts.get(item.name) || 0) + 1)
    }
    versionDocCounts.value = counts
  } catch (err) {
    versionDocCounts.value = new Map()
  }
  versionIndexLoaded.value = true
}

async function loadVersions() {
  const doc = currentDoc.value
  if (!doc) {
    versions.value = []
    versionsLoading.value = false
    return
  }
  versionsLoading.value = true
  try {
    const q = new URLSearchParams({ doc_key: doc.doc_key || '', name: doc.name || '' })
    const data = await api.get(`/versions?${q.toString()}`)
    versions.value = data.versions || []
  } catch (err) {
    versions.value = []
    notify(`读取版本失败：${err.message}`)
  } finally {
    versionsLoading.value = false
  }
}

async function enterVersions() {
  versionsLoading.value = true
  try {
    if (!versionIndexLoaded.value) await loadVersionIndex()
    if (!pickedDoc.value || !docs.value.some((d) => d.id === pickedDoc.value)) {
      pickedDoc.value = versionDocs.value[0]?.id || ''
    }
  } finally {
    versionsLoading.value = false
  }
  await loadVersions()
}

function pickDoc(doc) {
  if (pickedDoc.value === doc.id) return
  pickedDoc.value = doc.id
  versions.value = []
  loadVersions()
}

/** 「70.7 KB」→ 字节数，用于算相邻版本的体积变化；认不出就返回 NaN */
function parseSize(text) {
  const match = String(text || '').match(/([\d.]+)\s*(B|KB|MB|GB)/i)
  if (!match) return NaN
  const unit = { b: 1, kb: 1024, mb: 1024 ** 2, gb: 1024 ** 3 }[match[2].toLowerCase()]
  return Number(match[1]) * unit
}

/** 每个版本相对上一版（versions[idx + 1]）的变化摘要；最旧一版返回空串 */
function changeSummary(idx) {
  const newer = versions.value[idx]
  const older = versions.value[idx + 1]
  if (!newer || !older) return ''
  const parts = []
  const chunkDelta = (newer.chunks || 0) - (older.chunks || 0)
  if (chunkDelta) parts.push(`切片 ${chunkDelta > 0 ? '+' : '−'}${Math.abs(chunkDelta)}`)
  const newerSize = parseSize(newer.size)
  const olderSize = parseSize(older.size)
  if (Number.isFinite(newerSize) && Number.isFinite(olderSize) && newerSize !== olderSize) {
    const delta = newerSize - olderSize
    parts.push(`大小 ${delta > 0 ? '+' : '−'}${humanSize(Math.abs(delta))}`)
  }
  return parts.length ? `较 v${older.version_no}：${parts.join('，')}` : `与 v${older.version_no} 规模一致`
}

function askRestore(item) {
  const doc = currentDoc.value
  if (!doc) return
  dialog.value = {
    icon: 'history',
    tone: 'accent',
    title: `回滚到 v${item.version_no}？`,
    message: `「${doc.name}」的当前内容会先保存为一条新快照，然后恢复到 ${item.created_at || '该版本'} 的内容。之后仍可再次回滚回来。`,
    confirmText: '回滚',
    danger: false,
    run: () => doRestore(item),
  }
}

async function doRestore(item) {
  acting.value = item.id
  try {
    await api.post(`/versions/${item.id}/restore`, {})
    notify(`已回滚到 v${item.version_no}`)
    await loadWorkspace()
    await loadVersions()
  } catch (err) {
    notify(`回滚失败：${err.message}`)
  } finally {
    acting.value = ''
  }
}

/* ---------------------------------------------------------------- 摘要 */
const summaries = ref([])
const kbSummary = ref(null)
const sumLoading = ref(false)
const sumError = ref('')
const sumBusy = ref('')
const expandedId = ref('')

function fmtEpoch(value) {
  const num = Number(value)
  if (!Number.isFinite(num) || num <= 0) return ''
  const d = new Date(num * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

async function loadSummaries() {
  sumLoading.value = true
  sumError.value = ''
  try {
    const [list, kbk] = await Promise.all([api.get('/summaries'), api.get('/summaries/kb')])
    summaries.value = list.summaries || []
    kbSummary.value = kbk.summary || null
  } catch (err) {
    sumError.value = err.message || '读取摘要失败'
  } finally {
    sumLoading.value = false
  }
}

const docSummaries = computed(() => {
  const rows = docs.value.map((doc) => ({
    doc,
    item: summaries.value.find((s) => s.target_id === doc.id),
  }))
  // 已生成摘要的文档排前面，打开就能看到成果
  return rows.sort((a, b) => Number(Boolean(b.item?.content)) - Number(Boolean(a.item?.content)))
})
const summarizedCount = computed(() => docSummaries.value.filter((row) => row.item?.content).length)
const summaryPct = computed(() =>
  docs.value.length ? Math.round((summarizedCount.value / docs.value.length) * 100) : 0,
)
const kbSummaryUpdated = computed(() => fmtEpoch(kbSummary.value?.updated))

function upsertSummary(item) {
  const rest = summaries.value.filter(
    (s) => !(s.target_type === item.target_type && s.target_id === item.target_id),
  )
  summaries.value = [item, ...rest]
}

async function genDoc(doc) {
  if (sumBusy.value) return
  sumBusy.value = doc.id
  try {
    const data = await api.post(`/summaries/document/${doc.id}/generate`, { force: true })
    if (data.summary) upsertSummary(data.summary)
    notify('摘要已生成')
  } catch (err) {
    notify(`生成失败：${err.message}`)
  } finally {
    sumBusy.value = ''
  }
}

async function genKb() {
  if (sumBusy.value) return
  sumBusy.value = 'kb'
  try {
    const data = await api.post('/summaries/kb/generate', { force: true })
    kbSummary.value = data.summary || null
    notify('知识库摘要已生成')
  } catch (err) {
    notify(`生成失败：${err.message}`)
  } finally {
    sumBusy.value = ''
  }
}

function toggleExpand(id) {
  expandedId.value = expandedId.value === id ? '' : id
}

function plainPreview(text, max = 130) {
  const plain = String(text || '')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/\*\*/g, '')
    .replace(/^\s*[-*•]\s+/gm, '')
    .replace(/\s+/g, ' ')
    .replace(/^摘要[\s：:]+/, '')
    .trim()
  return plain.length > max ? `${plain.slice(0, max)}…` : plain
}

/* ---------------------------------------------------------------- 图谱 */
const graph = computed(() => state.graph || { entities: [], relations: [] })
const allowRemote = ref(false)
const graphBusy = ref(false)

const topEntities = computed(() =>
  [...(graph.value.entities || [])]
    .sort((a, b) => (b.mentions || 0) - (a.mentions || 0))
    .slice(0, 10),
)
const topMax = computed(() => Math.max(1, ...topEntities.value.map((item) => item.mentions || 0)))
const entityPct = (item) => Math.max(6, Math.round(((item.mentions || 0) / topMax.value) * 100))

const graphDocs = computed(() => graph.value.stats?.documents ?? know.value.graph?.documents ?? 0)

const graphTypes = computed(() => {
  const raw = graph.value.stats?.types || know.value.graph?.types || {}
  let rows = Object.entries(raw).map(([label, count]) => ({ label, count: Number(count) || 0 }))
  if (!rows.length && (graph.value.entities || []).length) {
    const counts = {}
    for (const entity of graph.value.entities) {
      const label = entity.type || '其他'
      counts[label] = (counts[label] || 0) + 1
    }
    rows = Object.entries(counts).map(([label, count]) => ({ label, count }))
  }
  const total = rows.reduce((sum, row) => sum + row.count, 0) || 1
  return rows
    .map((row) => ({ ...row, pct: Math.max(4, Math.round((row.count / total) * 100)) }))
    .sort((a, b) => b.count - a.count)
})

async function buildGraph() {
  if (graphBusy.value) return
  graphBusy.value = true
  try {
    const data = await api.post('/graph/build', { allow_remote: allowRemote.value })
    state.graph = data.graph
    notify(`图谱已更新：实体 ${data.entities}，关系 ${data.relations}`)
  } catch (err) {
    notify(`构建失败：${err.message}`)
  } finally {
    graphBusy.value = false
  }
}

function askClearGraph() {
  dialog.value = {
    icon: 'trash',
    tone: 'danger',
    title: '清空图谱数据？',
    message: '当前知识库的实体与关系会全部删除，文档与向量索引不受影响。此操作不可撤销。',
    confirmText: '清空',
    danger: true,
    run: doClearGraph,
  }
}

async function doClearGraph() {
  try {
    await api.post('/graph/clear', {})
    state.graph = { entities: [], relations: [], stats: {} }
    notify('图谱已清空')
  } catch (err) {
    notify(`清空失败：${err.message}`)
  }
}

/* ---------------------------------------------------------------- 权限 */
const perm = ref(null)
const permLoading = ref(false)
const permError = ref('')

async function loadPerm() {
  permLoading.value = true
  permError.value = ''
  try {
    perm.value = await api.get('/permissions')
  } catch (err) {
    perm.value = null
    permError.value = err.message || '读取权限失败'
  } finally {
    permLoading.value = false
  }
}

const LEVEL_LABEL = { read: '只读', write: '可写', admin: '管理员' }
const LEVEL_HINT = {
  read: '可以查看并检索这个知识库',
  write: '可以查看、上传与修改文档',
  admin: '可以管理文档、成员与设置',
}
const VIS_HINT = {
  private: '仅所有者和被邀请的成员可见',
  public: '所有登录用户都可以查看与检索',
}

const members = computed(() => perm.value?.permission?.members || [])
const levelKey = computed(() => perm.value?.your_level || '')
const levelLabel = computed(() => LEVEL_LABEL[levelKey.value] || levelKey.value || '—')
const levelHint = computed(() => LEVEL_HINT[levelKey.value] || '当前账号对这个知识库的访问级别')
const visHint = computed(() => VIS_HINT[perm.value?.permission?.visibility] || '决定谁可以查看与检索这个知识库')
const membersNote = computed(() =>
  perm.value?.permission?.visibility === 'public'
    ? '还没有单独添加成员；当前为全员可见。'
    : '还没有添加其他成员；私有知识库仅所有者和成员可见。',
)

/* ---------------------------------------------------------------- 生命周期 */
onMounted(() => {
  window.addEventListener('keydown', onGlobalKey)
  if (state.booted && !state.stats) loadWorkspace()
  if (!state.graph && !state.graphLoading) loadGraph()
  if (tab.value === 'summaries') loadSummaries()
  if (tab.value === 'access') loadPerm()
  if (tab.value === 'versions') enterVersions()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onGlobalKey)
})

watch(tab, (value) => {
  router.replace({ query: value === 'overview' ? {} : { tab: value } })
  if (value === 'summaries') loadSummaries()
  if (value === 'access') loadPerm()
  if (value === 'graph' && !state.graph) loadGraph()
  if (value === 'versions') enterVersions()
})

// 浏览器前进/后退切换 ?tab= 时，分段控件跟着同步
watch(
  () => route.query.tab,
  (value) => {
    if (value && TABS.some((t) => t.key === value) && value !== tab.value) tab.value = value
  },
)

watch(docs, () => {
  if (tab.value === 'versions' && !versionsLoading.value && !acting.value) enterVersions()
})

watch(
  () => state.activeKb,
  () => {
    pickedDoc.value = ''
    versionIndexLoaded.value = false
    versionDocCounts.value = new Map()
    expandedId.value = ''
    kbSummary.value = null
    summaries.value = []
    perm.value = null
    if (tab.value === 'summaries') loadSummaries()
    if (tab.value === 'access') loadPerm()
    if (tab.value === 'versions') enterVersions()
  },
)
</script>

<template>
  <div class="view doc-view">
    <div class="content">
      <!-- 分段控件和刷新同一行：菜单居中，刷新靠右，头部不再空一层 -->
      <div class="mp-toolbar">
        <div class="tabbar" role="tablist" aria-label="知识管理视图">
        <span
          class="tabbar-ink"
          :style="{ transform: `translate3d(${tabIndex * 100}%, 0, 0)` }"
          aria-hidden="true"
        />
        <button
          v-for="(t, i) in TABS"
          :id="`mp-tab-${t.key}`"
          :key="t.key"
          :ref="(el) => setTabRef(el, i)"
          class="tabbar-seg"
          :class="{ 'is-on': tab === t.key }"
          type="button"
          role="tab"
          :aria-selected="tab === t.key"
          :aria-controls="`mp-panel-${t.key}`"
          :tabindex="tab === t.key ? 0 : -1"
          @click="selectTab(t.key)"
          @keydown="onTabKeydown($event, i)"
        >
          {{ t.label }}
        </button>
        </div>

        <button
          class="btn ghost mp-refresh"
          type="button"
          :disabled="refreshing"
          @click="refresh"
        >
          <Icon name="refresh" :size="14" :class="{ 'mp-spin': refreshing }" />
          <span>{{ refreshing ? '刷新中…' : '刷新' }}</span>
        </button>
      </div>

      <Transition name="tabpanel" mode="out-in">
        <section
          :id="`mp-panel-${tab}`"
          :key="tab"
          class="tabpanel"
          role="tabpanel"
          :aria-labelledby="`mp-tab-${tab}`"
          tabindex="-1"
        >
          <!-- ============================== 概览 ============================== -->
          <template v-if="tab === 'overview'">
            <div class="stat-grid mp-stats">
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot" />文档</div>
                <div class="stat-value">{{ metrics.total }}</div>
                <div class="stat-sub">待重建 {{ metrics.stale }} 篇 · {{ humanSize(know.total_bytes) }}</div>
              </article>
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot ok" />切片</div>
                <div class="stat-value">{{ metrics.chunks }}</div>
                <div class="stat-sub">向量占用 {{ humanSize(stats.vector_bytes) }}</div>
              </article>
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot" />图谱实体</div>
                <div class="stat-value">{{ graph.entities.length }}</div>
                <div class="stat-sub">{{ graph.relations.length }} 条关系</div>
              </article>
              <article class="stat-card mp-stat">
                <div class="stat-head">
                  <i class="stat-dot" :class="summaryRate >= 100 ? 'ok' : 'warn'" />摘要覆盖
                </div>
                <div class="stat-value">{{ summaryRate }}%</div>
                <div class="stat-sub">{{ summaryDone }} / {{ summaryDocs }} 份已生成</div>
                <div class="mp-progress" aria-hidden="true"><span :style="{ width: summaryRate + '%' }" /></div>
              </article>
            </div>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>内容构成</h3>
                  <p>文档格式、内容模态与标签分布</p>
                </div>
              </header>
              <div v-if="typeRows.length" class="mp-bars">
                <div v-for="row in typeRows" :key="row.key" class="mp-bar-row">
                  <span class="mp-bar-label">{{ row.label }}</span>
                  <div class="mp-bar"><span :style="{ width: row.pct + '%' }" /></div>
                  <span class="mp-bar-count">{{ row.count }}</span>
                </div>
              </div>
              <p v-else class="mp-muted">还没有可统计的文档。</p>

              <div class="mp-dl">
                <div class="mp-dl-row">
                  <span class="mp-dl-k">模态</span>
                  <div class="mp-dl-v">
                    <span v-for="m in modalityRows" :key="m.key" class="mp-chip">{{ m.label }} <b>{{ m.count }}</b> 篇</span>
                    <span v-if="!modalityRows.length" class="mp-muted">—</span>
                  </div>
                </div>
                <div class="mp-dl-row">
                  <span class="mp-dl-k">标签</span>
                  <div class="mp-dl-v">
                    <span v-for="t in tagRows" :key="t.name" class="mp-chip">{{ t.name }} <b>{{ t.count }}</b> 篇</span>
                    <span v-if="!tagRows.length" class="mp-muted">未打标签 · {{ know.untagged ?? 0 }} 篇</span>
                  </div>
                </div>
              </div>
            </section>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>体积最大的文档</h3>
                  <p>按文件大小排序，共 {{ metrics.total }} 篇</p>
                </div>
              </header>
              <div v-if="largest.length" class="mp-doc-list">
                <div v-for="(doc, i) in largest" :key="doc.name" class="mp-doc-row">
                  <span class="mp-doc-rank">{{ i + 1 }}</span>
                  <div class="mp-doc-main">
                    <div class="mp-doc-name ellipsis" :title="doc.name">{{ doc.name }}</div>
                    <div class="mp-doc-track"><span :style="{ width: largestPct(doc) + '%' }" /></div>
                  </div>
                  <div class="mp-doc-meta">
                    <b>{{ humanSize(doc.size_bytes) }}</b>
                    <span>{{ doc.chunks || 0 }} 切片</span>
                  </div>
                </div>
              </div>
              <p v-else class="mp-muted mp-empty-line">知识库里还没有文档。</p>
            </section>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>最近 7 天提问趋势</h3>
                  <p>{{ dailyTotal ? `共 ${dailyTotal} 次提问` : '按天统计知识库问答次数' }}</p>
                </div>
              </header>
              <div
                v-if="dailyTotal"
                class="mp-chart"
                role="img"
                :aria-label="`最近 7 天共 ${dailyTotal} 次提问`"
              >
                <div
                  v-for="row in dailyRows"
                  :key="row.full"
                  class="mp-chart-col"
                  :title="`${row.full} · ${row.value} 次提问`"
                >
                  <span class="mp-chart-val">{{ row.value || '' }}</span>
                  <div class="mp-chart-track"><span :style="{ height: row.height + 'px' }" /></div>
                  <span class="mp-chart-day">{{ row.day }}</span>
                </div>
              </div>
              <div v-else class="mp-empty">
                <span class="mp-empty-ico"><Icon name="chart" :size="20" /></span>
                <b>最近 7 天没有提问记录</b>
                <p>在右侧向助手提问后，这里会按天显示提问次数。</p>
              </div>
            </section>
          </template>

          <!-- ============================== 版本 ============================== -->
          <template v-else-if="tab === 'versions'">
            <div class="vp-layout">
              <aside class="panel vp-side" aria-label="文档列表">
                <header class="vp-side-head">
                  <h3>文档</h3>
                  <span class="vp-side-count">{{ docs.length }} 篇</span>
                </header>
                <div v-if="versionDocs.length" class="vp-doc-list">
                  <button
                    v-for="doc in versionDocs"
                    :key="doc.id"
                    class="vp-doc"
                    :class="{ 'is-on': currentDoc && currentDoc.id === doc.id }"
                    type="button"
                    :aria-pressed="currentDoc && currentDoc.id === doc.id"
                    @click="pickDoc(doc)"
                  >
                    <span class="vp-doc-ico" :class="'tone-' + ((TYPE_META[doc.type] || {}).tone || 'text')">
                      <Icon name="doc" :size="14" />
                    </span>
                    <span class="vp-doc-text">
                      <span class="vp-doc-name" :title="doc.name">{{ doc.name }}</span>
                      <span class="vp-doc-meta">
                        <b v-if="snapshotCount(doc)" class="vp-doc-snap">{{ snapshotCount(doc) }} 个快照</b>
                        <span v-if="snapshotCount(doc)" class="vp-dot-sep" aria-hidden="true">·</span>
                        <span>{{ doc.chunks || 0 }} 切片</span>
                        <span class="vp-dot-sep" aria-hidden="true">·</span>
                        <span>{{ doc.size || '—' }}</span>
                      </span>
                    </span>
                  </button>
                </div>
                <div v-else class="mp-empty mp-empty-sm">
                  <span class="mp-empty-ico"><Icon name="doc" :size="18" /></span>
                  <b>还没有文档</b>
                  <p>上传文档后可在这里查看历史版本。</p>
                </div>
                <footer v-if="versionDocs.length && versionIndexLoaded" class="vp-side-foot">
                  <span>{{ versionDocCounts.size }} / {{ docs.length }} 份有快照</span>
                  <span>共 {{ versionSnapshotTotal }} 个</span>
                </footer>
              </aside>

              <section class="panel vp-detail">
                <template v-if="currentDoc">
                  <header class="vp-detail-head">
                    <span
                      class="vp-detail-ico"
                      :class="'tone-' + ((TYPE_META[currentDoc.type] || {}).tone || 'text')"
                      aria-hidden="true"
                    >
                      <Icon name="doc" :size="17" />
                    </span>
                    <div class="vp-detail-title">
                      <h3 :title="currentDoc.name">{{ currentDoc.name }}</h3>
                      <p>
                        {{ (TYPE_META[currentDoc.type] || {}).label || currentDoc.type || '文档' }} ·
                        {{ currentDoc.chunks || 0 }} 切片 · {{ currentDoc.size || '—' }} · 索引于
                        {{ currentDoc.indexed_at || '—' }}
                      </p>
                    </div>
                    <span class="vp-count-pill">
                      {{ versionsLoading && !versions.length ? '读取中…' : versions.length ? `${versions.length} 个快照` : '无快照' }}
                    </span>
                  </header>

                  <div v-if="versionsLoading" class="mp-loading" role="status">
                    <span class="mp-spinner" aria-hidden="true" />正在读取版本…
                  </div>
                  <ol v-else-if="versions.length" class="vp-timeline">
                    <li
                      v-for="(item, idx) in versions"
                      :key="item.id"
                      class="vp-ver"
                      :class="{ 'is-now': idx === 0 }"
                    >
                      <span class="vp-rail" aria-hidden="true"><i /></span>
                      <div class="vp-ver-body">
                        <div class="vp-ver-top">
                          <span class="vp-tag">v{{ item.version_no }}</span>
                          <span class="vp-note ellipsis" :title="item.note || ''">{{ item.note || '手动快照' }}</span>
                          <span v-if="idx === 0" class="vp-now"><Icon name="check" :size="11" />当前版本</span>
                        </div>
                        <div class="vp-ver-meta">
                          <span>{{ item.created_at || item.indexed_at || '—' }}</span>
                          <span>{{ item.chunks || 0 }} 切片</span>
                          <span>{{ item.size || humanSize(item.size_bytes) }}</span>
                        </div>
                        <p v-if="changeSummary(idx)" class="vp-delta">{{ changeSummary(idx) }}</p>
                        <div v-if="idx !== 0" class="vp-ver-act">
                          <button
                            class="btn-mini accent"
                            type="button"
                            :disabled="acting === item.id"
                            @click="askRestore(item)"
                          >
                            <Icon name="history" :size="13" />
                            <span>{{ acting === item.id ? '回滚中…' : '回滚到此版本' }}</span>
                          </button>
                        </div>
                      </div>
                    </li>
                    <!-- 只有一版时，把「以后这里会出现旧快照」画在时间线末尾，避免大片留白 -->
                    <li v-if="versions.length === 1" class="vp-ver is-ghost">
                      <span class="vp-rail" aria-hidden="true"><i /></span>
                      <div class="vp-ghost-body">
                        <b>暂无更早的版本</b>
                        <p>重新导入同名文档时，旧内容会自动保存为快照并接在这里，可随时回滚。</p>
                      </div>
                    </li>
                  </ol>
                  <div v-else class="mp-empty">
                    <span class="mp-empty-ico"><Icon name="history" :size="20" /></span>
                    <b>这份文档还没有版本快照</b>
                    <p>重新导入同名文档时，旧内容会自动保存为快照；回滚会把那一版重新入库，成为新的当前版本。</p>
                  </div>
                  <p v-if="versions.length" class="vp-foot">
                    快照保存的是旧版本的内容副本。回滚会先把当前内容存为快照，再把所选版本重新入库，任何一版都不会丢失。
                  </p>
                </template>
                <div v-else class="mp-empty">
                  <span class="mp-empty-ico"><Icon name="doc" :size="20" /></span>
                  <b>还没有文档</b>
                  <p>先到「全部文档」上传文件，再回来查看版本快照。</p>
                  <button class="btn-mini accent" type="button" @click="router.push('/')">前往全部文档</button>
                </div>
              </section>
            </div>
          </template>

          <!-- ============================== 摘要 ============================== -->
          <template v-else-if="tab === 'summaries'">
            <div v-if="sumError" class="mp-banner" role="alert">
              <Icon name="alert" :size="15" />
              <span>读取摘要失败：{{ sumError }}</span>
              <button class="btn-mini" type="button" @click="loadSummaries">重试</button>
            </div>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>知识库总览摘要</h3>
                  <p v-if="kbSummary?.content">
                    跨文档归纳主题与要点{{ kbSummaryUpdated ? ` · 更新于 ${kbSummaryUpdated}` : '' }}
                  </p>
                  <p v-else>跨文档归纳整个知识库的主题、要点与关键词</p>
                </div>
                <button
                  v-if="kbSummary?.content"
                  class="btn-mini accent"
                  type="button"
                  :disabled="sumBusy === 'kb'"
                  @click="genKb"
                >
                  <Icon name="sparkle" :size="13" />
                  <span>{{ sumBusy === 'kb' ? '生成中…' : '重新生成' }}</span>
                </button>
              </header>

              <div v-if="kbSummary?.content" class="sm-kb"><RichText :content="kbSummary.content" /></div>
              <div v-else class="mp-empty">
                <span class="mp-empty-ico"><Icon name="sparkle" :size="20" /></span>
                <b>还没有知识库总览摘要</b>
                <p>{{ metrics.total ? '生成后会把整个知识库的主题、要点与关键词汇总在这里。' : '知识库里还没有文档，先上传文档再生成摘要。' }}</p>
                <button
                  class="btn-mini primary"
                  type="button"
                  :disabled="sumBusy === 'kb' || !metrics.total"
                  @click="genKb"
                >
                  <Icon name="sparkle" :size="13" />
                  <span>{{ sumBusy === 'kb' ? '生成中…' : '生成摘要' }}</span>
                </button>
              </div>
              <p v-if="sumBusy === 'kb'" class="mp-loading sm-working" role="status">
                <span class="mp-spinner" aria-hidden="true" />正在调用模型生成摘要，通常需要几秒…
              </p>
            </section>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>文档摘要</h3>
                  <p>已生成 {{ summarizedCount }} / {{ docs.length }} 份</p>
                </div>
                <span class="sm-pct">{{ summaryPct }}%</span>
              </header>
              <div class="mp-progress sm-progress" aria-hidden="true"><span :style="{ width: summaryPct + '%' }" /></div>

              <div v-if="sumLoading" class="mp-loading" role="status">
                <span class="mp-spinner" aria-hidden="true" />正在读取摘要…
              </div>
              <div v-else-if="docSummaries.length" class="sm-list">
                <article v-for="row in docSummaries" :key="row.doc.id" class="sm-row">
                  <span class="sm-ico" :class="'tone-' + ((TYPE_META[row.doc.type] || {}).tone || 'text')">
                    <Icon name="doc" :size="15" />
                  </span>
                  <div class="sm-main">
                    <div class="sm-top">
                      <span class="sm-name ellipsis" :title="row.doc.name">{{ row.doc.name }}</span>
                      <span v-if="row.item?.content" class="sm-badge done">已生成</span>
                      <span v-else class="sm-badge">未生成</span>
                    </div>
                    <p v-if="!row.item?.content" class="sm-preview">还没有为这份文档生成摘要。</p>
                    <template v-else>
                      <p v-if="expandedId !== row.doc.id" class="sm-preview">{{ plainPreview(row.item.content) }}</p>
                      <div v-else class="sm-expanded"><RichText :content="row.item.content" /></div>
                      <div class="sm-links">
                        <button
                          class="sm-more"
                          type="button"
                          :aria-expanded="expandedId === row.doc.id"
                          @click="toggleExpand(row.doc.id)"
                        >
                          <span>{{ expandedId === row.doc.id ? '收起' : '展开全文' }}</span>
                          <Icon :name="expandedId === row.doc.id ? 'chevron-up' : 'chevron-down'" :size="12" />
                        </button>
                        <span v-if="row.item.updated" class="sm-time">更新于 {{ fmtEpoch(row.item.updated) }}</span>
                      </div>
                    </template>
                  </div>
                  <button
                    class="btn-mini"
                    :class="{ accent: !row.item?.content }"
                    type="button"
                    :disabled="sumBusy === row.doc.id"
                    @click="genDoc(row.doc)"
                  >
                    <Icon name="sparkle" :size="13" />
                    <span>{{ sumBusy === row.doc.id ? '生成中…' : row.item?.content ? '重新生成' : '生成' }}</span>
                  </button>
                </article>
              </div>
              <div v-else class="mp-empty">
                <span class="mp-empty-ico"><Icon name="doc" :size="20" /></span>
                <b>还没有文档</b>
                <p>先到「全部文档」上传文件，再回来生成摘要。</p>
                <button class="btn-mini accent" type="button" @click="router.push('/')">前往全部文档</button>
              </div>
            </section>
          </template>

          <!-- ============================== 图谱 ============================== -->
          <template v-else-if="tab === 'graph'">
            <div class="stat-grid mp-stats">
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot" />实体</div>
                <div class="stat-value">{{ graph.entities.length }}</div>
                <div class="stat-sub">{{ graphTypes.length }} 种实体类型</div>
              </article>
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot ok" />关系</div>
                <div class="stat-value">{{ graph.relations.length }}</div>
                <div class="stat-sub">实体之间的连接</div>
              </article>
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot" />来源文档</div>
                <div class="stat-value">{{ graphDocs }}</div>
                <div class="stat-sub">已抽取图谱的文档</div>
              </article>
              <article class="stat-card mp-stat">
                <div class="stat-head"><i class="stat-dot warn" />最高提及</div>
                <div class="stat-value">{{ topEntities[0]?.mentions || 0 }}</div>
                <div class="stat-sub">{{ topEntities[0] ? topEntities[0].name : '暂无实体' }}</div>
              </article>
            </div>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>高频实体</h3>
                  <p>按文档内提及次数排序，最多显示 10 个</p>
                </div>
                <div v-if="topEntities.length" class="gr-actions">
                  <button
                    class="btn-mini danger"
                    type="button"
                    :disabled="graphBusy"
                    @click="askClearGraph"
                  >
                    <Icon name="trash" :size="13" /><span>清空</span>
                  </button>
                  <button class="btn-mini" type="button" @click="router.push('/graph')">
                    <Icon name="network" :size="13" /><span>星云图谱</span>
                  </button>
                  <button
                    class="btn-mini primary"
                    type="button"
                    :disabled="graphBusy || !metrics.total"
                    @click="buildGraph"
                  >
                    <Icon name="sparkle" :size="13" />
                    <span>{{ graphBusy ? '构建中…' : '构建图谱' }}</span>
                  </button>
                </div>
              </header>

              <p v-if="graphBusy" class="mp-loading" role="status">
                <span class="mp-spinner" aria-hidden="true" />正在抽取实体与关系，文档较多时需要一会儿…
              </p>
              <ol v-else-if="topEntities.length" class="gr-entity-list">
                <li v-for="(item, i) in topEntities" :key="item.id" class="gr-entity">
                  <span class="gr-rank">{{ i + 1 }}</span>
                  <span class="gr-name ellipsis" :title="item.name">{{ item.name }}</span>
                  <span class="gr-type">{{ item.type || '其他' }}</span>
                  <span class="gr-mentions">
                    <span class="gr-bar"><span :style="{ width: entityPct(item) + '%' }" /></span>
                    <b class="gr-num">{{ item.mentions || 0 }}</b>
                  </span>
                </li>
              </ol>
              <div v-else class="mp-empty">
                <span class="mp-empty-ico"><Icon name="network" :size="20" /></span>
                <b>图谱还是空的</b>
                <p v-if="metrics.total">基于当前知识库的文档在本地抽取实体与关系；上传文档不会自动建图。</p>
                <p v-else>当前知识库还没有文档，先到「全部文档」上传后再构建图谱。</p>
                <button
                  class="btn-mini primary"
                  type="button"
                  :disabled="graphBusy || !metrics.total"
                  @click="buildGraph"
                >
                  <Icon name="sparkle" :size="13" /><span>{{ graphBusy ? '构建中…' : '构建图谱' }}</span>
                </button>
              </div>
            </section>

            <section v-if="graphTypes.length" class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>实体类型分布</h3>
                  <p>共 {{ graph.entities.length }} 个实体</p>
                </div>
              </header>
              <div class="mp-bars">
                <div v-for="row in graphTypes" :key="row.label" class="mp-bar-row">
                  <span class="mp-bar-label">{{ row.label }}</span>
                  <div class="mp-bar"><span :style="{ width: row.pct + '%' }" /></div>
                  <span class="mp-bar-count">{{ row.count }}</span>
                </div>
              </div>
            </section>

            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>数据来源与隐私</h3>
                  <p>默认只在本机构建；外发抽取需要你显式打开开关</p>
                </div>
              </header>
              <GraphSourcePanel v-model:allow-remote="allowRemote" @imported="loadGraph" />
            </section>
          </template>

          <!-- ============================== 权限 ============================== -->
          <template v-else-if="tab === 'access'">
            <section class="panel mp-panel">
              <header class="mp-head">
                <div class="mp-head-text">
                  <h3>访问权限</h3>
                  <p>仅对当前知识库「{{ activeKbName || '未选择' }}」生效</p>
                </div>
              </header>

              <div v-if="permLoading" class="mp-loading" role="status">
                <span class="mp-spinner" aria-hidden="true" />正在读取权限…
              </div>
              <div v-else-if="permError" class="mp-empty">
                <span class="mp-empty-ico warn"><Icon name="alert" :size="20" /></span>
                <b>读取权限失败</b>
                <p>{{ permError }}</p>
                <button class="btn-mini accent" type="button" @click="loadPerm">重试</button>
              </div>
              <template v-else-if="perm">
                <div class="ac-list">
                  <div class="ac-row">
                    <span class="ac-ico"><Icon name="person" :size="16" /></span>
                    <div class="ac-main">
                      <span class="ac-k">所有者</span>
                      <span class="ac-hint">创建并管理这个知识库的账号</span>
                    </div>
                    <b class="ac-v">{{ perm.permission?.owner || '—' }}</b>
                  </div>
                  <div class="ac-row">
                    <span class="ac-ico"><Icon name="lock" :size="16" /></span>
                    <div class="ac-main">
                      <span class="ac-k">可见性</span>
                      <span class="ac-hint">{{ visHint }}</span>
                    </div>
                    <span class="ac-pill">{{ perm.permission?.visibility_label || '—' }}</span>
                  </div>
                  <div class="ac-row">
                    <span class="ac-ico"><Icon name="shield" :size="16" /></span>
                    <div class="ac-main">
                      <span class="ac-k">你的权限</span>
                      <span class="ac-hint">{{ levelHint }}</span>
                    </div>
                    <span class="ac-pill accent">{{ levelLabel }}</span>
                  </div>
                  <div class="ac-row">
                    <span class="ac-ico"><Icon name="users" :size="16" /></span>
                    <div class="ac-main">
                      <span class="ac-k">成员</span>
                      <span class="ac-hint">被邀请协作的账号及其权限级别</span>
                    </div>
                    <b class="ac-v">{{ members.length }} 人</b>
                  </div>
                </div>

                <div v-if="members.length" class="ac-members">
                  <div v-for="m in members" :key="m.user_id" class="ac-member">
                    <span class="ac-avatar">{{ (m.name || m.username || '?').slice(0, 1) }}</span>
                    <span class="ac-member-name ellipsis">{{ m.name || m.username }}</span>
                    <span class="ac-pill">{{ m.level_label || m.level }}</span>
                  </div>
                </div>
                <p v-else class="mp-foot-note">{{ membersNote }}</p>
              </template>
            </section>
          </template>

          <!-- ============================== 工作流 ============================== -->
          <template v-else>
            <WorkflowStudio @confirm="(payload) => (dialog = payload)" />
          </template>
        </section>
      </Transition>
    </div>

    <!-- 确认弹层：替代浏览器原生 confirm，Esc / 点遮罩取消 -->
    <Teleport to="body">
      <Transition name="dlg">
        <div v-if="dialog" class="dlg-mask" @click.self="closeDialog">
          <div
            class="dlg"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="mp-dlg-title"
            aria-describedby="mp-dlg-desc"
          >
            <span class="dlg-ico" :class="dialog.tone"><Icon :name="dialog.icon" :size="20" /></span>
            <h2 id="mp-dlg-title">{{ dialog.title }}</h2>
            <p id="mp-dlg-desc">{{ dialog.message }}</p>
            <div class="dlg-actions">
              <button class="btn" type="button" @click="closeDialog">取消</button>
              <button
                ref="dialogConfirmEl"
                class="btn primary"
                :class="{ danger: dialog.danger }"
                type="button"
                @click="confirmDialog"
              >
                {{ dialog.confirmText }}
              </button>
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

/* 页头只留刷新按钮：标题与说明已去掉，这里把上下留白收紧并靠右 */
.view > .content {
  padding-top: 10px;
}

/* 分段控件 + 刷新同一行：菜单居中撑开，刷新贴右，两者永不相压 */
.mp-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex: none;
}

.mp-toolbar > .tabbar {
  flex: 1 1 auto;
  min-width: 0;
  max-width: 680px;
  margin-inline: auto;
}

.mp-refresh {
  flex: none;
  height: 34px;
  padding: 0 15px 0 13px;
  border-radius: 999px;
  border: 1px solid var(--line-2);
  background: #fff;
  color: var(--label-2);
  font-size: 12.5px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
  transition: color 0.16s ease, border-color 0.16s ease, background-color 0.16s ease,
    transform 0.12s ease;
}

.mp-refresh:hover:not(:disabled) {
  color: #0071e3;
  border-color: rgba(0, 113, 227, 0.38);
  background: #f6faff;
}

.mp-refresh:active:not(:disabled) {
  transform: scale(0.96);
}

.mp-refresh:disabled {
  opacity: 0.6;
  cursor: default;
}

/* 窄屏：菜单占主列，刷新只留图标，别把分段控件挤扁 */
@media (max-width: 760px) {
  .mp-toolbar {
    gap: 8px;
  }

  .mp-refresh {
    padding: 0 9px;
  }

  .mp-refresh span {
    display: none;
  }

  /* 六段挤在 300 多像素里会逐字换行，窄屏缩字号并禁止换行 */
  .tabbar-seg {
    font-size: 11.5px;
    white-space: nowrap;
    padding: 0 2px;
  }
}

/* 底部贴齐左右两栏白卡：内容不满一屏时整列撑满，滚到底时最后一张卡直接贴主区底边 */
.view > .content {
  flex: 1 0 auto;
  padding-bottom: 0;
}

/* ---------------------------------------------------------------- 分段控件 */
.tabbar {
  position: relative;
  align-self: center;
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  width: min(100%, 680px);
  padding: 3px;
  border-radius: 999px;
  background: rgba(118, 118, 128, 0.14);
  box-shadow: inset 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  isolation: isolate;
}

.tabbar-ink {
  position: absolute;
  top: 3px;
  bottom: 3px;
  left: 3px;
  width: calc((100% - 6px) / 6);
  border-radius: 999px;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.12), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  transition: transform 380ms var(--ease-move);
  pointer-events: none;
  z-index: 0;
  will-change: transform;
}

.tabbar-seg {
  position: relative;
  z-index: 1;
  height: 34px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: #48484d;
  user-select: none;
  transition: color 220ms var(--ease-emphasis);
}

.tabbar-seg:hover:not(.is-on) {
  color: var(--label);
}

.tabbar-seg.is-on {
  color: var(--label);
  font-weight: 600;
}

.tabbar-seg:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 1px;
}

/* 切页：旧内容 120ms 淡出，新内容 300ms 上浮淡入（只动 opacity / transform） */
.tabpanel {
  display: flex;
  flex-direction: column;
  flex: 1 0 auto;
  gap: 16px;
  outline: none;
  /* 主栏宽度会随侧栏 / 助手收展变化，用容器查询而不是视口断点 */
  container-type: inline-size;
}

/* 各页签最后一张卡（或最后一行分栏布局）吃满剩余高度，底边和左右两栏白卡齐平 */
.tabpanel > :last-child {
  flex: 1 0 auto;
}

.tabpanel-enter-active {
  transition: opacity 200ms var(--ease-emphasis), transform 300ms var(--ease-move);
}

.tabpanel-leave-active {
  transition: opacity 120ms var(--ease-emphasis);
}

.tabpanel-enter-from {
  opacity: 0;
  transform: translate3d(0, 6px, 0);
}

.tabpanel-leave-to {
  opacity: 0;
}

/* ---------------------------------------------------------------- 统计卡 */
.mp-stats {
  gap: 12px;
}

.mp-stat {
  display: flex;
  flex-direction: column;
  padding: 16px 18px;
  border-radius: 12px;
  transition: none;
}

.mp-stat:hover {
  transform: none;
  box-shadow: var(--shadow-1);
}

.mp-stat .stat-head {
  font-size: 12px;
  font-weight: 500;
  color: var(--label-2);
}

.mp-stat .stat-value {
  margin-top: 6px;
  font-size: 28px;
  line-height: 1.1;
}

.mp-stat .stat-sub {
  margin-top: 6px;
  /* 窄卡里换行而不是截断：待重建 / 向量占用这些数字要能看全 */
  white-space: normal;
  overflow: visible;
  text-overflow: clip;
  line-height: 1.4;
  font-size: 11.5px;
  color: var(--label-2);
}

.mp-progress {
  height: 4px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.06);
  overflow: hidden;
}

.mp-stat .mp-progress {
  margin-top: auto;
  padding-top: 0;
  margin-bottom: 0;
  position: relative;
  top: 6px;
}

.mp-progress > span {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--system-blue);
  transition: width 500ms var(--ease-move);
}

/* ---------------------------------------------------------------- 面板 */
.mp-panel {
  padding: 20px 22px;
}

.mp-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 12px;
  margin-bottom: 14px;
}

.mp-head-text {
  min-width: 0;
}

.mp-head h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.mp-head p {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.45;
  color: var(--label-2);
}

.mp-muted {
  margin: 0;
  font-size: 12.5px;
  line-height: 24px;
  color: var(--label-2);
}

.mp-empty-line {
  padding: 4px 0;
}

.mp-foot-note {
  margin: 14px 0 0;
  padding-top: 12px;
  border-top: 0.5px solid var(--line);
  font-size: 12px;
  line-height: 1.55;
  color: var(--label-2);
}

/* ---------------------------------------------------------------- 条形分布 */
.mp-bars {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.mp-bar-row {
  display: grid;
  /* 标签列要放得下 "markdown" / "confluence" 这类英文类型名：
     52px 时会被截成 "markdo…"，反而比留白更难看 */
  grid-template-columns: 76px minmax(0, 1fr) 28px;
  align-items: center;
  gap: 12px;
  font-size: 12.5px;
  color: var(--label-2);
}

.mp-bar-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mp-bar {
  height: 8px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.05);
  overflow: hidden;
}

.mp-bar > span {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--system-blue);
  opacity: 0.9;
  transition: width 500ms var(--ease-move);
}

.mp-bar-count {
  text-align: right;
  font-weight: 600;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

/* 模态 / 标签 */
.mp-dl {
  margin-top: 16px;
  border-top: 0.5px solid var(--line);
}

.mp-dl-row {
  display: flex;
  align-items: flex-start;
  gap: 16px;
  padding: 10px 0;
  border-bottom: 0.5px solid var(--line);
}

.mp-dl-row:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}

.mp-dl-k {
  flex: none;
  width: 52px;
  font-size: 12.5px;
  line-height: 24px;
  color: var(--label-2);
}

.mp-dl-v {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.mp-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 10px;
  border-radius: 999px;
  background: var(--apple-grey);
  font-size: 12px;
  color: var(--label);
  white-space: nowrap;
}

.mp-chip b {
  font-weight: 600;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

/* 体积最大的文档 */
.mp-doc-list {
  display: flex;
  flex-direction: column;
}

.mp-doc-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  border-top: 0.5px solid var(--line);
}

.mp-doc-row:first-child {
  border-top: 0;
  padding-top: 2px;
}

.mp-doc-rank {
  flex: none;
  width: 16px;
  text-align: center;
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.mp-doc-main {
  flex: 1;
  min-width: 0;
}

.mp-doc-name {
  font-size: 13px;
  line-height: 1.4;
  color: var(--label);
}

.mp-doc-track {
  margin-top: 6px;
  height: 4px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.05);
  overflow: hidden;
}

.mp-doc-track > span {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.6);
  transition: width 500ms var(--ease-move);
}

.mp-doc-meta {
  flex: none;
  display: flex;
  flex-direction: column;
  gap: 1px;
  text-align: right;
}

.mp-doc-meta b {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

.mp-doc-meta span {
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

/* 提问趋势 */
.mp-chart {
  display: flex;
  align-items: stretch;
  gap: 10px;
  padding-top: 2px;
}

.mp-chart-col {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
}

.mp-chart-val {
  height: 16px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.mp-chart-track {
  width: 100%;
  height: 96px;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  border-bottom: 1px solid var(--line-2);
}

.mp-chart-track > span {
  width: min(100%, 28px);
  border-radius: 6px 6px 2px 2px;
  background: var(--system-blue);
  opacity: 0.88;
  transition: height 500ms var(--ease-move), opacity 200ms var(--ease-emphasis);
}

.mp-chart-col:hover .mp-chart-track > span {
  opacity: 1;
}

.mp-chart-day {
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

/* ---------------------------------------------------------------- 空态 / 加载 / 提示 */
.mp-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 24px 16px 26px;
  text-align: center;
}

.mp-empty-ico {
  width: 44px;
  height: 44px;
  margin-bottom: 4px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
}

.mp-empty-ico.warn {
  background: rgba(255, 149, 0, 0.14);
  color: var(--warn);
}

.mp-empty b {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--label);
}

.mp-empty p {
  margin: 0;
  max-width: 340px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.mp-empty .btn-mini {
  margin-top: 10px;
}

.mp-empty-sm {
  padding: 16px 8px 10px;
}

.mp-loading {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  padding: 14px 0;
  font-size: 12.5px;
  color: var(--label-2);
}

.mp-spinner {
  flex: none;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  border: 2px solid rgba(0, 0, 0, 0.12);
  border-top-color: var(--label-2);
  animation: mp-spin 800ms linear infinite;
}

.mp-spin {
  animation: mp-spin 800ms linear infinite;
}

@keyframes mp-spin {
  to {
    transform: rotate(360deg);
  }
}

.mp-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 14px;
  border-radius: 10px;
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
  font-size: 12.5px;
}

.mp-banner .btn-mini {
  margin-left: auto;
}

/* ---------------------------------------------------------------- 按钮（面板内） */
.btn-mini {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  gap: 5px;
  height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  border: 0.5px solid rgba(0, 0, 0, 0.14);
  background: #fff;
  color: var(--label);
  font-size: 12.5px;
  font-weight: 500;
  letter-spacing: -0.005em;
  white-space: nowrap;
  transition: background-color 200ms var(--ease-emphasis), transform 140ms var(--ease-emphasis),
    opacity 200ms var(--ease-emphasis), border-color 200ms var(--ease-emphasis);
}

.btn-mini:hover:not(:disabled) {
  background: var(--apple-grey);
}

.btn-mini:active:not(:disabled) {
  transform: scale(0.96);
}

.btn-mini:disabled {
  opacity: 0.42;
  cursor: default;
}

.btn-mini.accent {
  color: var(--system-blue);
  border-color: rgba(0, 113, 227, 0.34);
}

.btn-mini.accent:hover:not(:disabled) {
  background: var(--blue-soft);
}

.btn-mini.primary {
  background: var(--system-blue);
  border-color: transparent;
  color: #fff;
  font-weight: 500;
}

.btn-mini.primary:hover:not(:disabled) {
  background: var(--system-blue-hover);
}

.btn-mini.danger {
  color: var(--danger);
  border-color: rgba(215, 0, 21, 0.24);
}

.btn-mini.danger:hover:not(:disabled) {
  background: rgba(255, 59, 48, 0.08);
}

/* ---------------------------------------------------------------- 版本 */
.vp-layout {
  display: grid;
  grid-template-columns: minmax(180px, 236px) minmax(0, 1fr);
  gap: 14px;
  /* 两栏等高：右侧详情与左侧列表底边对齐，不出现悬挂的短卡片 */
  align-items: stretch;
}

.vp-side {
  display: flex;
  flex-direction: column;
  padding: 16px 12px 12px;
  margin: 0;
}

.vp-side-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  padding: 0 8px 8px;
}

.vp-side-head h3 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.vp-side-count {
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.vp-doc-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-height: 0;
  max-height: 440px;
  overflow-y: auto;
}

.vp-doc {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  width: 100%;
  padding: 9px 8px;
  border-radius: 9px;
  text-align: left;
  transition: background-color 200ms var(--ease-emphasis);
}

.vp-doc .vp-doc-ico {
  margin-top: 1px;
}

.vp-doc:hover {
  background: rgba(0, 0, 0, 0.04);
}

.vp-doc.is-on {
  background: rgba(0, 113, 227, 0.09);
}

.vp-doc-ico,
.sm-ico {
  flex: none;
  width: 28px;
  height: 28px;
  border-radius: 7px;
  display: grid;
  place-items: center;
  background: var(--apple-grey);
  color: var(--label-2);
}

.sm-ico {
  width: 30px;
  height: 30px;
  border-radius: 8px;
}

.tone-pdf {
  background: rgba(255, 59, 48, 0.1) !important;
  color: #c4271e !important;
}

.tone-word {
  background: rgba(0, 113, 227, 0.1) !important;
  color: #0062c4 !important;
}

.tone-text {
  background: rgba(118, 118, 128, 0.12) !important;
  color: #515158 !important;
}

.tone-sheet {
  background: rgba(52, 199, 89, 0.13) !important;
  color: #1a7f45 !important;
}

.tone-image {
  background: rgba(175, 82, 222, 0.12) !important;
  color: #8944b4 !important;
}

.tone-ppt {
  background: rgba(255, 149, 0, 0.13) !important;
  color: #b25f00 !important;
}

.vp-doc-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

/* 文档名最多两行完整显示，不靠省略号吞掉识别信息 */
.vp-doc-name {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--label);
}

.vp-doc.is-on .vp-doc-name {
  color: #0058b8;
  font-weight: 600;
}

.vp-doc-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0 5px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.vp-doc-snap {
  font-weight: 500;
  color: var(--blue-deep);
}

.vp-dot-sep {
  color: rgba(0, 0, 0, 0.28);
}

.vp-side-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 8px;
  padding: 10px 8px 2px;
  border-top: 0.5px solid var(--line);
  font-size: 11px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.vp-detail {
  display: flex;
  flex-direction: column;
  padding: 20px 22px 18px;
  min-height: 280px;
}

.vp-detail > .mp-empty {
  flex: 1;
}

.vp-detail-head {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 16px;
}

.vp-detail-ico {
  flex: none;
  width: 34px;
  height: 34px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  background: var(--apple-grey);
  color: var(--label-2);
}

.vp-detail-title {
  flex: 1;
  min-width: 0;
}

.vp-detail-title h3 {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  line-height: 1.35;
  letter-spacing: -0.01em;
  color: var(--label);
}

.vp-detail-title p {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.vp-count-pill {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 10px;
  border-radius: 999px;
  background: var(--apple-grey);
  font-size: 11.5px;
  font-weight: 500;
  color: var(--label-2);
  white-space: nowrap;
}

.vp-timeline {
  list-style: none;
  margin: 0 0 14px;
  padding: 0;
}

.vp-ver {
  position: relative;
  display: flex;
  gap: 12px;
  padding-bottom: 14px;
}

.vp-ver:last-child {
  padding-bottom: 0;
}

.vp-rail {
  position: relative;
  flex: none;
  width: 12px;
  display: flex;
  justify-content: center;
}

.vp-rail::before {
  content: "";
  position: absolute;
  top: 16px;
  bottom: -14px;
  left: 50%;
  width: 1px;
  margin-left: -0.5px;
  background: rgba(0, 0, 0, 0.1);
}

.vp-ver:last-child .vp-rail::before {
  display: none;
}

.vp-rail i {
  position: relative;
  z-index: 1;
  margin-top: 5px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: #fff;
  border: 2px solid rgba(0, 0, 0, 0.22);
}

.vp-ver.is-now .vp-rail i {
  background: var(--system-blue);
  border-color: var(--system-blue);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.14);
}

.vp-ver-body {
  flex: 1;
  min-width: 0;
  padding: 10px 14px 12px;
  border-radius: 10px;
  background: #fafafc;
  border: 0.5px solid var(--line);
}

.vp-ver.is-now .vp-ver-body {
  background: rgba(0, 113, 227, 0.045);
  border-color: rgba(0, 113, 227, 0.14);
}

.vp-ver-top {
  display: flex;
  align-items: center;
  gap: 8px;
}

.vp-tag {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 6px;
  background: var(--blue-soft);
  color: var(--blue-deep);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.vp-note {
  flex: 1;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--label);
}

.vp-now {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  background: rgba(52, 199, 89, 0.14);
  color: #157f3c;
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
}

.vp-ver-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-top: 5px;
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.vp-ver-act {
  margin-top: 8px;
}

.vp-delta {
  margin: 7px 0 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

/* 时间线末尾的虚线占位：只有一版快照时说明「以后这里会出现旧版本」 */
.vp-ver.is-ghost .vp-rail i {
  background: transparent;
  border: 1.5px dashed rgba(0, 0, 0, 0.26);
}

.vp-ghost-body {
  flex: 1;
  min-width: 0;
  padding: 1px 0 0;
}

.vp-ghost-body b {
  display: block;
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.5;
  color: var(--label-2);
}

.vp-ghost-body p {
  margin: 2px 0 0;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--label-2);
}

.vp-foot {
  margin: auto 0 0;
  padding-top: 12px;
  border-top: 0.5px solid var(--line);
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--label-2);
}

/* ---------------------------------------------------------------- 摘要 */
.sm-kb {
  padding-top: 2px;
}

.sm-working {
  margin-top: 12px;
  padding: 10px 0 0;
  border-top: 0.5px solid var(--line);
}

.sm-pct {
  flex: none;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

.sm-progress {
  margin: -4px 0 4px;
}

.sm-list {
  margin-top: 4px;
}

.sm-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 14px 0;
  border-top: 0.5px solid var(--line);
}

.sm-row:first-child {
  border-top: 0;
}

.sm-main {
  flex: 1;
  min-width: 0;
}

.sm-top {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.sm-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
}

.sm-badge {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  background: rgba(118, 118, 128, 0.12);
  font-size: 10.5px;
  font-weight: 500;
  color: var(--label-2);
  white-space: nowrap;
}

.sm-badge.done {
  background: rgba(52, 199, 89, 0.14);
  color: #157f3c;
}

.sm-preview {
  margin: 5px 0 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.sm-expanded {
  margin-top: 8px;
  padding: 12px 14px;
  border-radius: 10px;
  background: #fafafc;
  border: 0.5px solid var(--line);
}

.sm-links {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 6px;
}

.sm-more {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 0;
  font-size: 12px;
  font-weight: 500;
  color: var(--system-blue);
  border-radius: 4px;
  transition: color 200ms var(--ease-emphasis);
}

.sm-more:hover {
  color: var(--blue-deep);
}

.sm-time {
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

/* ---------------------------------------------------------------- 图谱 */
.gr-actions {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}

.gr-entity-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.gr-entity {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 0;
  border-top: 0.5px solid var(--line);
}

.gr-entity:first-child {
  border-top: 0;
  padding-top: 2px;
}

.gr-rank {
  flex: none;
  width: 16px;
  text-align: right;
  font-size: 11.5px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.gr-name {
  flex: 0 1 auto;
  max-width: 48%;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--label);
}

.gr-type {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  background: var(--apple-grey);
  font-size: 11px;
  color: var(--label-2);
  white-space: nowrap;
}

.gr-mentions {
  flex: none;
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  width: 112px;
}

.gr-bar {
  flex: 1;
  height: 5px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.05);
  overflow: hidden;
}

.gr-bar > span {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.62);
  transition: width 500ms var(--ease-move);
}

.gr-num {
  width: 34px;
  text-align: right;
  font-size: 12px;
  font-weight: 600;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

/* ---------------------------------------------------------------- 权限 */
.ac-list {
  display: flex;
  flex-direction: column;
}

.ac-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 13px 0;
  border-top: 0.5px solid var(--line);
}

.ac-row:first-child {
  border-top: 0;
  padding-top: 2px;
}

.ac-ico {
  flex: none;
  width: 32px;
  height: 32px;
  border-radius: 8px;
  display: grid;
  place-items: center;
  background: var(--apple-grey);
  color: var(--label-2);
}

.ac-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.ac-k {
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
}

.ac-hint {
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--label-2);
}

.ac-v {
  flex: none;
  font-size: 13px;
  font-weight: 600;
  color: var(--label);
}

.ac-pill {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 10px;
  border-radius: 999px;
  background: var(--apple-grey);
  font-size: 12px;
  font-weight: 500;
  color: var(--label);
  white-space: nowrap;
}

.ac-pill.accent {
  background: var(--blue-soft);
  color: var(--blue-deep);
}

.ac-members {
  margin-top: 4px;
  padding-top: 12px;
  border-top: 0.5px solid var(--line);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ac-member {
  display: flex;
  align-items: center;
  gap: 10px;
}

.ac-avatar {
  flex: none;
  width: 28px;
  height: 28px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  background: var(--apple-grey);
  font-size: 12px;
  font-weight: 600;
  color: var(--label-2);
}

.ac-member-name {
  flex: 1;
  font-size: 12.5px;
  color: var(--label);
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
  width: min(100%, 340px);
  padding: 22px 20px 18px;
  border-radius: 16px;
  background: rgba(255, 255, 255, 0.97);
  box-shadow: var(--shadow-2);
  text-align: center;
}

.dlg-ico {
  width: 44px;
  height: 44px;
  margin: 0 auto 10px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
}

.dlg-ico.accent {
  background: var(--blue-soft);
  color: var(--system-blue);
}

.dlg-ico.danger {
  background: rgba(255, 59, 48, 0.1);
  color: var(--danger);
}

.dlg h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.dlg p {
  margin: 6px 0 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.dlg-actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 18px;
}

.dlg-actions .btn {
  height: 34px;
  padding: 0 12px;
  font-size: 13px;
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

/* ---------------------------------------------------------------- 通用 */
.ellipsis {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 1240px) {
  .vp-layout {
    grid-template-columns: minmax(160px, 188px) minmax(0, 1fr);
  }

  .gr-mentions {
    width: 84px;
  }
}

/* 主栏较窄（如 1280 窗口 + 助手展开）时：版本页改为上下布局，文档横排选择 */
@container (max-width: 600px) {
  .vp-layout {
    grid-template-columns: minmax(0, 1fr);
  }

  .vp-side {
    padding-bottom: 10px;
  }

  .vp-doc-list {
    flex-direction: row;
    max-height: none;
    gap: 6px;
    overflow-x: auto;
    padding-bottom: 2px;
  }

  .vp-doc {
    flex: 0 0 196px;
    width: 196px;
    background: var(--apple-grey);
  }

  .vp-doc:hover {
    background: #ececef;
  }

  .vp-doc.is-on {
    background: rgba(0, 113, 227, 0.1);
  }

  .gr-mentions {
    width: 72px;
  }

  .gr-name {
    max-width: 40%;
  }
}
</style>