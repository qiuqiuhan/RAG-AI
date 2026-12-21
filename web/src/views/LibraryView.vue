<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import { api } from '../api'
import { notify, reloadDocs, removeDoc, state, uploadFiles } from '../store'

const fileRef = ref(null)
const dragging = ref(false)
const tab = ref('all')
const tabFilter = ref('')
const statusFilter = computed({
  get: () => state.statusFilter,
  set: (value) => {
    state.statusFilter = value
  },
})
const checked = ref([])
const preview = ref(null)
const newFolder = ref(false)
const newName = ref('')

/** 命令面板里选中一份文档：回到首页并直接打开它的预览 */
watch(
  () => state.focusDoc,
  (id) => {
    if (!id) return
    const doc = state.docs.find((item) => item.id === id)
    if (doc) preview.value = doc
    state.focusDoc = ''
  },
)

const TYPE_SHORT = { pdf: 'PDF', word: 'DOC', text: 'MD', sheet: 'XLS', image: 'IMG' }

const typeOf = (doc) => doc.type || 'text'

/** 侧栏点「表格 / 图片」时，上面的 tab 跟着走，避免两处筛选打架 */
watch(
  () => state.filter,
  (value) => {
    if (value === 'sheet' || value === 'image') tab.value = value
    else if (['pdf', 'word', 'text'].includes(value)) tab.value = 'docs'
    else tab.value = 'all'
  },
)

const rows = computed(() => {
  const keyword = state.query.trim().toLowerCase()
  return state.docs.filter((doc) => {
    const type = typeOf(doc)
    if (tab.value === 'docs' && !['pdf', 'word', 'text'].includes(type)) return false
    if (tab.value === 'sheet' && type !== 'sheet') return false
    if (tab.value === 'image' && !['image', 'video', 'audio'].includes(type)) return false
    if (state.filter !== 'all') {
      if (state.filter === 'image') {
        if (!['image', 'video', 'audio'].includes(type)) return false
      } else if (type !== state.filter) return false
    }
    if (tabFilter.value && type !== tabFilter.value) return false
    if (statusFilter.value === 'indexed' && isStale(doc)) return false
    if (statusFilter.value === 'stale' && !isStale(doc)) return false
    if (!keyword) return true
    return (doc.name || '').toLowerCase().includes(keyword)
  })
})

function copyName(doc) {
  if (navigator.clipboard) navigator.clipboard.writeText(doc.name)
  notify('已复制文件名')
}

/* 「查看全部文档」弹层：列表不滚，翻页看全部 */
const showAll = ref(false)

/* 待重建小胶囊：直接带去检索与索引设置 */
const router = useRouter()
function goIndexSettings() {
  router.push('/settings')
}

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onEsc)
})

/* 弹层用 Esc 关，跟系统的对话框一致 */
function onEsc(event) {
  if (event.key !== 'Escape') return
  if (showAll.value) showAll.value = false
  else if (preview.value) preview.value = null
}

watch([preview, showAll], ([p, a]) => {
  if (p || a) window.addEventListener('keydown', onEsc)
  else window.removeEventListener('keydown', onEsc)
})

const tabCounts = computed(() => {
  const docs = state.docs
  const isDoc = (t) => ['pdf', 'word', 'text'].includes(t)
  return {
    all: docs.length,
    docs: docs.filter((d) => isDoc(typeOf(d))).length,
    sheet: docs.filter((d) => typeOf(d) === 'sheet').length,
    image: docs.filter((d) => ['image', 'video', 'audio'].includes(typeOf(d))).length,
  }
})

const total = computed(() => state.docs.length)
const stale = computed(() => (state.stats?.stale ?? state.docs.filter((d) => !d.index).length) || 0)
const indexed = computed(() => Math.max(total.value - stale.value, 0))
const formats = computed(() => new Set(state.docs.map((d) => typeOf(d))).size)
const bytes = computed(() => state.docs.reduce((sum, d) => sum + (d.size_bytes || 0), 0))
const chunks = computed(() => state.stats?.chunks || 0)

const humanBytes = (n) => {
  if (!n) return '0 KB'
  const units = ['B', 'KB', 'MB', 'GB']
  let value = n
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i += 1
  }
  // 原界面是 164.1 KB 这种一位小数，超过 1000 才取整
  return `${value >= 1000 || i === 0 ? Math.round(value) : value.toFixed(1)} ${units[i]}`
}

const isStale = (doc) => {
  if (stale.value >= total.value && stale.value > 0) return true
  return !doc.index
}

const metaOf = (doc) => {
  if (doc.parsed?.tables) return `${doc.parsed.tables} 表`
  if (doc.pages) return `${doc.pages} 页`
  return ''
}

function pickFile() {
  fileRef.value && fileRef.value.click()
}

async function onFiles(event) {
  const files = event.target.files
  await uploadFiles(files)
  event.target.value = ''
}

async function onDrop(event) {
  dragging.value = false
  const files = event.dataTransfer?.files
  if (files && files.length) await uploadFiles(files)
}

const allChecked = computed(() => rows.value.length > 0 && checked.value.length === rows.value.length)

function toggleAll() {
  checked.value = allChecked.value ? [] : rows.value.map((d) => d.id)
}

function toggle(id) {
  const i = checked.value.indexOf(id)
  if (i >= 0) checked.value.splice(i, 1)
  else checked.value.push(id)
}

async function drop(doc) {
  await removeDoc(doc)
  checked.value = checked.value.filter((id) => id !== doc.id)
}

async function createFolder() {
  const name = newName.value.trim()
  if (!name) return
  try {
    await api.createKb(name)
    newFolder.value = false
    newName.value = ''
    notify(`已创建「${name}」`)
    await reloadDocs()
  } catch (err) {
    notify(err.message)
  }
}
</script>

<template>
  <div class="view view-fit">
    <!-- 页头：一句话说清这一屏是什么 -->
    <header class="page-head hero">
      <div class="page-title">
        <span class="eyebrow">知识库</span>
        <h1>{{ state.health?.knowledge_base?.name || '默认知识库' }}</h1>
        <p>{{ total }} 篇文档 · {{ chunks }} 个片段 · 索引覆盖 {{ total ? Math.round((indexed / total) * 100) : 0 }}%</p>
      </div>
      <div class="topbar-actions">
        <button class="more-link" @click="showAll = true">
          <span>查看全部文档</span>
          <Icon name="chevron-right" :size="12" />
        </button>
        <button class="btn" @click="newFolder = true">
          <Icon name="folder" :size="15" />
          <span>新建文件夹</span>
        </button>
        <button class="btn primary" @click="pickFile">
          <Icon name="plus" :size="15" />
          <span>导入</span>
        </button>
      </div>
    </header>

    <div class="content">
      <!-- 四张指标卡 -->
      <div class="stat-grid">
        <div class="stat-card">
          <div class="stat-head"><Icon name="doc" :size="13" class="mi blue" /><span>文档总数</span></div>
          <div class="stat-value">{{ total }}</div>
          <div class="stat-sub">{{ formats }} 种格式</div>
        </div>
        <div class="stat-card">
          <div class="stat-head"><Icon name="check" :size="13" class="mi green" /><span>已索引</span></div>
          <div class="stat-value">{{ indexed }}</div>
          <div class="stat-sub">覆盖率 {{ total ? Math.round((indexed / total) * 100) : 0 }}%</div>
        </div>
        <div class="stat-card">
          <div class="stat-head"><Icon name="alert" :size="13" class="mi amber" /><span>待重建</span></div>
          <div class="stat-value">{{ stale }}</div>
          <div class="stat-sub">需要处理</div>
        </div>
        <div class="stat-card">
          <div class="stat-head"><Icon name="layers" :size="13" class="mi violet" /><span>总大小</span></div>
          <div class="stat-value">{{ humanBytes(bytes) }}</div>
          <div class="stat-sub">{{ chunks }} 个片段</div>
        </div>
      </div>

      <!-- 拖拽上传 -->
      <div
        class="drop"
        :class="{ 'is-over': dragging }"
        @click="pickFile"
        @dragover.prevent="dragging = true"
        @dragleave.prevent="dragging = false"
        @drop.prevent="onDrop"
      >
        <div class="drop-inner">
          <div class="drop-ico"><Icon name="upload" :size="16" /></div>
          <div class="drop-text">
            <div class="drop-title">拖拽文件到此处，或点击上传</div>
            <div class="drop-sub">PDF / Word / TXT / MD / Excel / 图片 / CSV · 单文件 ≤ 20MB</div>
          </div>
        </div>
      </div>
      <input ref="fileRef" type="file" multiple hidden @change="onFiles" />

      <!-- 工具条：大类 + 搜索 + 筛选，一张白卡收住 -->
      <div class="toolbar">
        <div class="toolbar-top">
          <div class="tabs">
            <button class="tab" :class="{ 'is-on': tab === 'all' }" @click="tab = 'all'">
              全部文件 <span>{{ tabCounts.all }}</span>
            </button>
            <button class="tab" :class="{ 'is-on': tab === 'docs' }" @click="tab = 'docs'">
              文档 <span>{{ tabCounts.docs }}</span>
            </button>
            <button class="tab" :class="{ 'is-on': tab === 'sheet' }" @click="tab = 'sheet'">
              表格 <span>{{ tabCounts.sheet }}</span>
            </button>
            <button class="tab" :class="{ 'is-on': tab === 'image' }" @click="tab = 'image'">
              图片 <span>{{ tabCounts.image }}</span>
            </button>
          </div>

          <!-- 待重建：缩成右上角一个小提示，点它去设置页 -->
          <button v-if="stale" class="stale-chip" :title="`${stale} 份文档索引待重建，点这里去「检索与索引设置」重建`" @click="goIndexSettings">
            <i class="dot" />
            <span>{{ stale }} 份待重建</span>
            <Icon name="chevron-right" :size="11" />
          </button>
        </div>

        <div class="search-box">
          <Icon name="search" :size="15" />
          <input v-model="state.query" placeholder="搜索文件名、内容或标签" />
        </div>
        <select class="field" v-model="tabFilter">
          <option value="">全部类型</option>
          <option value="pdf">PDF</option>
          <option value="word">Word</option>
          <option value="text">文本</option>
          <option value="sheet">表格</option>
        </select>
        <select class="field" v-model="statusFilter">
          <option value="all">全部状态</option>
          <option value="indexed">已索引</option>
          <option value="stale">待重建</option>
        </select>
        <button class="icon-btn" title="刷新" @click="reloadDocs">
          <Icon name="refresh" :size="16" />
        </button>
      </div>

      <!-- 文件表 -->
      <div class="table">
        <div class="thead">
          <span class="c-check">
            <button class="check" :class="{ 'is-on': allChecked }" @click="toggleAll">
              <Icon v-if="allChecked" name="check" :size="11" />
            </button>
          </span>
          <span class="c-name">文件名</span>
          <span class="c-type">类型</span>
          <span class="c-state">状态</span>
          <span class="c-act">操作</span>
        </div>

        <div class="tbody">
          <div v-for="doc in rows" :key="doc.id" class="trow">
          <span class="c-check">
            <button class="check" :class="{ 'is-on': checked.includes(doc.id) }" @click="toggle(doc.id)">
              <Icon v-if="checked.includes(doc.id)" name="check" :size="11" />
            </button>
          </span>
          <span class="c-name">
            <button class="name" :title="doc.name" @click="preview = doc">{{ doc.name }}</button>
            <span v-if="metaOf(doc)" class="meta">{{ metaOf(doc) }}</span>
          </span>
          <span class="c-type">{{ TYPE_SHORT[typeOf(doc)] || 'DOC' }}</span>
          <span class="c-state">
            <span class="badge" :class="isStale(doc) ? 'warn' : 'ok'">
              {{ isStale(doc) ? '待重建' : '已索引' }}
            </span>
          </span>
          <span class="c-act">
            <button class="icon-btn sm" title="查看详情" @click="preview = doc">
              <Icon name="eye" :size="15" />
            </button>
            <button class="icon-btn sm" title="复制文件名" @click="copyName(doc)">
              <Icon name="link" :size="15" />
            </button>
            <button class="icon-btn sm" title="删除" @click="drop(doc)">
              <Icon name="trash" :size="15" />
            </button>
          </span>
        </div>

        <div v-if="!rows.length" class="empty">
          <b>没有匹配的文件</b>
          <span>换个关键词，或点上方「导入」添加文档</span>
        </div>
        </div>
      </div>
    </div>

    <!-- 底部统计条 -->
    <div class="list-foot">
      <span>共 {{ rows.length }} 条</span>
      <div class="pager">
        <button class="pg" disabled><Icon name="chevron-left" :size="12" /></button>
        <button class="pg is-on">1</button>
        <button class="pg" disabled><Icon name="chevron-right" :size="12" /></button>
      </div>
      <span class="foot-right">{{ chunks }} 个片段 · 单页显示全部</span>
    </div>

    <!-- 全部文档：列表是有限行，剩下的在这里一次看完 -->
    <div v-if="showAll" class="mask" @click.self="showAll = false">
      <div class="sheet all">
        <div class="sheet-head">
          <b>全部文档</b>
          <span class="all-count">{{ state.docs.length }} 个文件 · {{ chunks }} 个片段</span>
          <button class="icon-btn sm" @click="showAll = false"><Icon name="close" :size="14" /></button>
        </div>

        <div class="all-list">
          <div v-for="doc in state.docs" :key="'all-' + doc.id" class="all-row">
            <span class="all-name">
              <button class="name" :title="doc.name" @click="showAll = false; preview = doc">{{ doc.name }}</button>
              <span v-if="metaOf(doc)" class="meta">{{ metaOf(doc) }}</span>
            </span>
            <span class="all-type">{{ TYPE_SHORT[typeOf(doc)] || 'DOC' }}</span>
            <span class="badge" :class="isStale(doc) ? 'warn' : 'ok'">
              {{ isStale(doc) ? '待重建' : '已索引' }}
            </span>
          </div>
          <div v-if="!state.docs.length" class="empty"><b>还没有文档</b><span>点右上角「导入」加一份</span></div>
        </div>

        <div class="all-foot">点文件名看详情 · Esc 关闭</div>
      </div>
    </div>

    <!-- 文档详情 -->
    <div v-if="preview" class="mask" @click.self="preview = null">
      <div class="sheet">
        <div class="sheet-head">
          <b>{{ preview.name }}</b>
          <button class="icon-btn sm" @click="preview = null"><Icon name="close" :size="14" /></button>
        </div>
        <div class="kv"><span>类型</span><b>{{ TYPE_SHORT[typeOf(preview)] || 'DOC' }}</b></div>
        <div class="kv"><span>大小</span><b>{{ preview.size || humanBytes(preview.size_bytes) }}</b></div>
        <div class="kv"><span>片段</span><b>{{ preview.chunks || 0 }}</b></div>
        <div class="kv" v-if="preview.parsed?.tables"><span>表格</span><b>{{ preview.parsed.tables }}</b></div>
        <div class="kv"><span>索引时间</span><b>{{ preview.indexed_at || '未建索引' }}</b></div>
        <div class="kv"><span>索引指纹</span><b>{{ preview.index || '—' }}</b></div>
        <div class="kv"><span>原文路径</span><b class="path">{{ preview.path || '—' }}</b></div>
      </div>
    </div>

    <!-- 新建文件夹 -->
    <div v-if="newFolder" class="mask" @click.self="newFolder = false">
      <div class="sheet narrow">
        <div class="sheet-head"><b>新建文件夹</b></div>
        <input v-model="newName" class="field wide" placeholder="文件夹名称" @keyup.enter="createFolder" />
        <div class="sheet-actions">
          <button class="btn ghost" @click="newFolder = false">取消</button>
          <button class="btn primary" @click="createFolder">创建</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 页头：一屏只讲一件事 */
.hero {
  align-items: center;
  flex-wrap: wrap;
  row-gap: 10px;
  padding: 16px 28px 8px;
}

.hero .page-title h1 {
  font-size: clamp(24px, 2vw, 30px);
  letter-spacing: var(--tracking-display);
}

.hero .page-title p {
  margin-top: 6px;
  font-size: 13px;
  color: var(--label-2);
}

/* 页头右侧的轻量入口：不做成第二个实心按钮，避免抢「导入」 */
.more-link {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 36px;
  padding: 0 2px 0 0;
  margin-right: 2px;
  color: var(--system-blue);
  font-size: 13px;
  font-weight: 500;
  white-space: nowrap;
  transition: opacity var(--dur-base) var(--ease-emphasis);
}

.more-link:hover {
  opacity: 0.7;
}

.more-link:active {
  transform: scale(0.97);
}

.content {
  padding: 0 28px 10px;
  gap: 10px;
}

/* 指标卡：数字是主角 */
.stat-card {
  padding: 11px 18px 13px;
}

.stat-card:nth-child(4) .stat-value {
  font-size: 21px;
  letter-spacing: -0.02em;
  white-space: nowrap;
}

.mi {
  flex: none;
  color: var(--label-3);
}

.mi.amber {
  color: #ff9500;
}

/* 拖拽上传：一张安静的白卡，hover 才浮起 */
.drop {
  display: grid;
  place-items: center;
  height: 70px;
  border-radius: 12px;
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  cursor: pointer;
  transition: transform var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis);
}

.drop:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-lift);
}

.drop.is-over {
  box-shadow: 0 0 0 2px var(--system-blue), var(--shadow-lift);
  background: rgba(0, 113, 227, 0.03);
}

.drop-inner {
  display: flex;
  align-items: center;
  gap: 14px;
}

.drop-ico {
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  flex: none;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.drop:hover .drop-ico {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.drop-text {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.drop-title {
  font-size: 14.5px;
  font-weight: 500;
  letter-spacing: -0.01em;
}

.drop-sub {
  font-size: 12px;
  color: var(--label-3);
}

/* 工具条：一张白卡，第一行分段 + 待重建提示，第二行搜索与筛选 */
.toolbar {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto auto;
  align-items: center;
  gap: 8px 10px;
  padding: 8px 16px;
  border-radius: var(--radius-cards);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
}

.toolbar-top {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

/* 待重建：一枚小胶囊，占位很小，点它跳设置页 */
.stale-chip {
  margin-left: auto;
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 9px 0 8px;
  border-radius: var(--radius-buttons);
  background: rgba(255, 149, 0, 0.12);
  color: #8a5200;
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    transform var(--dur-micro) var(--ease-emphasis);
}

.stale-chip:hover {
  background: rgba(255, 149, 0, 0.2);
}

.stale-chip:active {
  transform: scale(0.96);
}

.stale-chip .dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #ff9500;
}

.tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
}

.tab {
  height: 28px;
  padding: 0 13px;
  border-radius: var(--radius-buttons);
  font-size: 12.5px;
  color: var(--label-2);
  white-space: nowrap;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis), box-shadow var(--dur-base) var(--ease-emphasis);
}

.tab span {
  margin-left: 3px;
  font-variant-numeric: tabular-nums;
  opacity: 0.6;
}

.tab:hover {
  color: var(--label);
}

.tab.is-on {
  background: #fff;
  color: var(--label);
  font-weight: 500;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.1);
}

.tab.is-on span {
  opacity: 0.5;
}

/* 搜索：灰底无描边，聚焦才出现一圈蓝 */
.search-box {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 200px;
  min-width: 160px;
  height: 34px;
  padding: 0 14px;
  border: 1px solid transparent;
  border-radius: var(--radius-inputs);
  background: var(--apple-grey);
  color: var(--label-3);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    border-color var(--dur-base) var(--ease-emphasis), box-shadow var(--dur-base) var(--ease-emphasis);
}

.search-box:hover {
  background: #efeff1;
}

.search-box:focus-within {
  background: #fff;
  border-color: rgba(0, 113, 227, 0.6);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}

.search-box input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: none;
  background: transparent;
  font-size: 13px;
  color: var(--label);
}

.search-box input::placeholder {
  color: var(--label-3);
}

.toolbar .field {
  width: 118px;
  flex: none;
  height: 34px;
}

.toolbar .icon-btn {
  flex: none;
}

/* 文件表：白卡自己按内容长，装不下就在卡内滚，页面本身不动 */
.table {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
  border-radius: var(--radius-cards);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  padding: 4px 18px 4px;
}

.tbody {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
}

/* 行数少时把行高匀开填满卡片，不留一块白；窗口变矮时先压行高，压到底才滚 */
.tbody .trow {
  flex: 1 1 auto;
  min-height: 48px;
  max-height: 78px;
}

.thead,
.trow {
  display: grid;
  grid-template-columns: 16px minmax(0, 1fr) 46px 74px 84px;
  align-items: center;
  gap: 12px;
}

.thead {
  flex: none;
  height: 36px;
  padding: 0 10px;
  border-bottom: 1px solid var(--line);
  font-size: 11px;
  font-weight: 500;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--label-3);
}

.trow {
  min-height: 48px;
  margin: 0 -10px;
  padding: 6px 10px;
  border-radius: 12px;
  border-bottom: 1px solid var(--line);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.trow:hover {
  background: var(--apple-grey);
}

.trow:last-child {
  border-bottom: 0;
}

.c-name {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.name {
  font-size: 13.5px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: var(--label);
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: color var(--dur-base) var(--ease-emphasis);
}

.name:hover {
  color: var(--system-blue);
}

.meta {
  font-size: 11.5px;
  color: var(--label-3);
}

.c-type {
  font-size: 11.5px;
  font-weight: 500;
  letter-spacing: 0.04em;
  color: var(--label-3);
}

.c-act {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 2px;
}

.icon-btn.sm {
  width: 28px;
  height: 28px;
  color: var(--label-3);
  opacity: 0.45;
  transition: opacity var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis), color var(--dur-base) var(--ease-emphasis);
}

.trow:hover .icon-btn.sm,
.trow:focus-within .icon-btn.sm,
.icon-btn.sm:focus-visible {
  opacity: 1;
  color: var(--label-2);
}

.icon-btn.sm:hover {
  background: rgba(0, 0, 0, 0.06);
  color: var(--label);
}

.check {
  display: grid;
  place-items: center;
  width: 16px;
  height: 16px;
  border: 1.5px solid rgba(0, 0, 0, 0.18);
  border-radius: 5px;
  background: #fff;
  color: #fff;
  transition: background-color var(--dur-micro) var(--ease-emphasis),
    border-color var(--dur-micro) var(--ease-emphasis);
}

.check:hover {
  border-color: rgba(0, 0, 0, 0.32);
}

.check.is-on {
  background: var(--system-blue);
  border-color: var(--system-blue);
}

/* 底部条：贴在画布上，不抢卡片的边 */
.list-foot {
  flex: none;
  display: flex;
  align-items: center;
  gap: 14px;
  height: 32px;
  padding: 0 28px 2px;
  font-size: 12px;
  color: var(--label-3);
}

.pager {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 0 auto;
}

.pg {
  display: grid;
  place-items: center;
  min-width: 26px;
  height: 26px;
  padding: 0 8px;
  border-radius: var(--radius-buttons);
  font-size: 12px;
  color: var(--label-2);
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.pg:hover {
  background: rgba(0, 0, 0, 0.05);
}

.pg.is-on {
  background: #fff;
  color: var(--label);
  font-weight: 500;
  box-shadow: var(--shadow-1);
}

.pg:disabled {
  opacity: 0.35;
  cursor: default;
}

.foot-right {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--label-3);
}

/* 弹层 */
.mask {
  position: fixed;
  inset: 0;
  display: grid;
  place-items: center;
  background: rgba(0, 0, 0, 0.2);
  backdrop-filter: blur(6px);
  z-index: 60;
  animation: fade 240ms var(--ease-emphasis);
}

@keyframes fade {
  from {
    opacity: 0;
  }
}

.sheet {
  width: 460px;
  max-width: calc(100vw - 48px);
  padding: 24px;
  border-radius: 14px;
  background: #fff;
  box-shadow: var(--shadow-2);
  animation: sheet-up 400ms var(--ease-emphasis) backwards;
}

@keyframes sheet-up {
  from {
    opacity: 0;
    transform: translateY(12px) scale(0.985);
  }
}

.sheet.narrow {
  width: 360px;
}

/* 全部文档：一屏列出所有文件，只有这一层自己滚 */
.sheet.all {
  width: 620px;
  padding: 22px 22px 16px;
}

.all-count {
  margin-left: 4px;
  font-size: 12px;
  color: var(--label-3);
}

.all-list {
  max-height: min(58vh, 520px);
  overflow-y: auto;
  margin: 0 -6px;
  padding: 0 6px;
}

.all-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 46px 74px;
  align-items: center;
  gap: 12px;
  min-height: 50px;
  padding: 8px 8px;
  border-top: 1px solid var(--line);
}

.all-row:first-child {
  border-top: 0;
}

.all-name {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 2px;
}

.all-type {
  font-size: 11.5px;
  font-weight: 500;
  letter-spacing: 0.04em;
  color: var(--label-3);
}

.all-foot {
  margin-top: 12px;
  font-size: 11.5px;
  color: var(--label-3);
}

.sheet-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 16px;
}

.sheet-head b {
  font-size: 18px;
  font-weight: 600;
  letter-spacing: -0.02em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sheet-head .icon-btn {
  margin-left: auto;
}

.kv {
  display: flex;
  align-items: baseline;
  gap: 14px;
  padding: 10px 0;
  border-top: 1px solid var(--line);
  font-size: 12.5px;
}

.kv > span {
  width: 72px;
  flex: none;
  color: var(--label-3);
}

.kv > b {
  font-weight: 500;
  color: var(--label);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.kv > b.path {
  font-size: 11.5px;
  color: var(--label-2);
  direction: rtl;
  text-align: left;
}

.field.wide {
  width: 100%;
  height: 40px;
}

.sheet-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 18px;
}

@media (max-width: 1500px) {
  .hero {
    padding-left: 24px;
    padding-right: 24px;
  }
  .content {
    padding-left: 24px;
    padding-right: 24px;
  }
  .list-foot {
    padding: 0 24px;
  }
}
</style>
