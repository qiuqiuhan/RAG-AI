<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from './Icon.vue'
import {
  activeKbName,
  loadGraph,
  loadOps,
  loadWorkspace,
  metrics,
  noteManualRailToggle,
  notify,
  state,
  switchKb,
  toggleStage,
  typeCounts,
} from '../store'
import { api } from '../api'
import { go, transitionTo } from '../transition'

const route = useRoute()
const router = useRouter()
const kbOpen = ref(false)
const paletteOpen = ref(false)
const paletteQ = ref('')
const asideEl = ref(null)
const kbBtn = ref(null)
const kbTop = ref(118)

const PAGES = [
  { label: '全部文档', hint: '文档列表与上传', path: '/', name: 'library' },
  { label: '远程文档', hint: '通过 SSH 只读查看其他电脑共享的文档', path: '/remote', name: 'remote' },
  { label: '数据统计', hint: '文档数、切片、用量与费用', path: '/stats', name: 'stats' },
  { label: '知识管理', hint: '概览 / 版本 / 摘要 / 图谱 / 权限', path: '/manage', name: 'manage' },
  { label: '数据浏览', hint: '按源查看内容，随时同步进知识库', path: '/browse', name: 'browse' },
  { label: '星云图谱', hint: '实体与关系的交互画布', path: '/graph', name: 'graph' },
  { label: '检索与索引设置', hint: '索引配置、重建与试跑', path: '/settings', name: 'settings' },
  { label: '系统设置', hint: '模型 / 数据源接入 / 个人资料 / 日志', path: '/system', name: 'system' },
]

const palettePages = computed(() => {
  const q = paletteQ.value.trim().toLowerCase()
  if (!q) return PAGES
  return PAGES.filter((p) => (p.label + p.hint).toLowerCase().includes(q))
})

const paletteDocs = computed(() => {
  const q = paletteQ.value.trim().toLowerCase()
  const docs = state.docs.filter((doc) => !q || (doc.name || '').toLowerCase().includes(q))
  return docs.slice(0, 8)
})

function openPalette() {
  paletteQ.value = ''
  paletteOpen.value = true
}

function closePalette() {
  paletteOpen.value = false
}

function gotoPage(path) {
  closePalette()
  if (route.path !== path) go(router, path)
}

function gotoDoc(doc) {
  closePalette()
  state.filter = 'all'
  state.statusFilter = 'all'
  state.query = ''
  state.focusDoc = doc.id
  if (route.path !== '/') go(router, '/')
}

function toggleRail() {
  noteManualRailToggle()
  state.rail = !state.rail
  if (state.rail) kbOpen.value = false
  try {
    localStorage.setItem('myrag_rail', state.rail ? '1' : '0')
  } catch (err) {
    /* 隐私模式下写不了也不影响使用 */
  }
}

/** 收起态只有 72px，浮层放不进去：先展开侧栏再打开知识库列表 */
function toggleKbSheet() {
  if (state.rail) state.rail = false
  kbOpen.value = !kbOpen.value
  if (kbOpen.value) nextTick(placeKbSheet)
  else cancelKbEdit()
}

/* ---------------- 知识库（文件夹）增删改 ---------------- */
const kbMode = ref('') // '' | 'create' | 'rename'
const kbEditId = ref('')
const kbName = ref('')
const kbBusy = ref(false)
const kbError = ref('')
const kbInputEl = ref(null)

function focusKbInput(selectAll = false) {
  nextTick(() => {
    const raw = kbInputEl.value
    const el = Array.isArray(raw) ? raw[0] : raw
    if (!el) return
    el.focus()
    if (selectAll) el.select()
  })
}

function openCreateKb() {
  kbMode.value = 'create'
  kbEditId.value = ''
  kbName.value = ''
  kbError.value = ''
  focusKbInput()
}

function startRenameKb(kb) {
  kbMode.value = 'rename'
  kbEditId.value = kb.id
  kbName.value = kb.name || ''
  kbError.value = ''
  focusKbInput(true)
}

function cancelKbEdit() {
  kbMode.value = ''
  kbEditId.value = ''
  kbName.value = ''
  kbError.value = ''
}

async function submitKbEdit() {
  if (kbBusy.value) return
  const name = kbName.value.trim()
  if (!name) {
    kbError.value = '知识库名称不能为空'
    focusKbInput()
    return
  }
  kbBusy.value = true
  kbError.value = ''
  try {
    if (kbMode.value === 'create') {
      const res = await api.createKb(name)
      const created = res?.knowledge_base
      if (created) {
        state.kbs = [...state.kbs, { ...created, documents: 0 }]
      }
      cancelKbEdit()
      notify(`已新建知识库「${name}」`)
    } else {
      const res = await api.renameKb(kbEditId.value, name)
      const updated = res?.knowledge_base
      const renamed = (updated && updated.name) || name
      state.kbs = state.kbs.map((item) =>
        item.id === kbEditId.value ? { ...item, name: renamed } : item,
      )
      cancelKbEdit()
      notify(`已重命名为「${renamed}」`)
    }
  } catch (err) {
    kbError.value = err.message || '操作失败'
  } finally {
    kbBusy.value = false
  }
}

async function removeKb(kb) {
  if (kbBusy.value) return
  const count = Number(kb.documents || 0)
  const tip = count
    ? `删除知识库「${kb.name}」？其中 ${count} 篇文档和索引会一并删除，无法恢复。`
    : `删除知识库「${kb.name}」？`
  if (!window.confirm(tip)) return
  kbBusy.value = true
  kbError.value = ''
  const wasActive = state.activeKb === kb.id
  try {
    const res = await api.deleteKb(kb.id)
    if (kbEditId.value === kb.id) cancelKbEdit()
    state.kbs = state.kbs.filter((item) => item.id !== kb.id)
    if (wasActive) {
      // 删掉的是当前库：切到后端选好的新库，文档和统计要重新拉
      state.activeKb = (res && res.active) || (state.kbs[0] && state.kbs[0].id) || ''
      await loadWorkspace()
    } else if (res && res.active) {
      state.activeKb = res.active
    }
    notify(`已删除知识库「${kb.name}」`)
  } catch (err) {
    kbError.value = err.message || '删除失败'
  } finally {
    kbBusy.value = false
  }
}

/** 浮层贴着「默认知识库」这一行往下弹，而不是钉死在某个 y 值上 */
function placeKbSheet() {
  if (!asideEl.value || !kbBtn.value) return
  const box = asideEl.value.getBoundingClientRect()
  kbTop.value = Math.round(kbBtn.value.getBoundingClientRect().bottom - box.top + 8)
}

/* ---------------------------------------------------------------- 选中胶囊
   滚动区里那枚蓝色底块只有一块，选中项换人时用 translateY 滑过去
   （只动 transform / height，不重排列表），像 macOS 侧栏的选中态。 */
const ink = ref({ y: 0, height: 36, show: false })
const inkReady = ref(false)

function measureInk() {
  const box = asideEl.value && asideEl.value.querySelector('.scroll')
  if (!box) return
  const item = box.querySelector('.nav-item.is-active')
  if (!item) {
    ink.value = { ...ink.value, show: false }
    return
  }
  ink.value = { y: item.offsetTop, height: item.offsetHeight, show: true }
  // 首帧定位好之后才开启过渡，刷新页面时胶囊不会从顶部滑下来
  if (!inkReady.value) requestAnimationFrame(() => (inkReady.value = true))
}

function onKey(event) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    paletteOpen.value ? closePalette() : openPalette()
  } else if (event.key === 'Escape' && paletteOpen.value) {
    closePalette()
  }
}

let inkObserver = null
let inkRaf = 0
let lastScrollHeight = -1

/* 把量尺寸推迟到首帧绘制之后：切换页面时新页刚挂载，
   若在这里同步读 offsetTop 会被迫整页重排，滑动动画第一帧就顿一下。 */
function scheduleInk() {
  if (inkRaf) cancelAnimationFrame(inkRaf)
  inkRaf = requestAnimationFrame(() => {
    inkRaf = requestAnimationFrame(() => {
      inkRaf = 0
      measureInk()
    })
  })
}

onMounted(() => {
  window.addEventListener('keydown', onKey)
  window.addEventListener('resize', scheduleInk)
  // 只监听滚动区的高度变化（增删筛选项）；侧栏收展时宽度在动画里逐帧变化，
  // 若跟着每帧重量一次会反复触发整页同步布局，页面会一顿一顿的。
  if (typeof ResizeObserver !== 'undefined' && asideEl.value) {
    const scrollBox = asideEl.value.querySelector('.scroll')
    if (scrollBox) {
      inkObserver = new ResizeObserver((entries) => {
        if (state.rail) return
        const h = Math.round(entries[0].contentRect.height)
        if (h === lastScrollHeight) return
        lastScrollHeight = h
        scheduleInk()
      })
      inkObserver.observe(scrollBox)
    }
  }
  scheduleInk()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKey)
  window.removeEventListener('resize', scheduleInk)
  if (inkObserver) inkObserver.disconnect()
  if (inkRaf) cancelAnimationFrame(inkRaf)
})

/* 路由、类型筛选、索引状态筛选、侧栏收展都会让选中项换位置 */
watch(
  () => [route.name, state.filter, state.statusFilter, state.rail],
  () => scheduleInk(),
)

function pickStatus(value) {
  state.statusFilter = state.statusFilter === value ? 'all' : value
  toggleStage(false)
  if (route.name !== 'library') go(router, '/')
}

const computerName = computed(() => state.health?.host || '本机')
const profileAvatar = computed(() => state.profile?.avatar || '')
const kbDocs = computed(() => {
  const kb = state.kbs.find((item) => item.id === state.activeKb)
  return kb ? kb.documents : 0
})

const onLibrary = computed(() => route.name === 'library')

/** 覆盖率曾经是「已索引 / 总数」，索引为空时正好是 0%，和原界面一致 */
const coverage = computed(() => {
  if (!metrics.value.total) return 0
  return Math.round((metrics.value.indexed / metrics.value.total) * 100)
})

/**
 * 健康度的颜色语义：够用（绿）、要补（橙）、明显缺口（红）。
 * 只影响颜色，不改数值，避免同一份数据出现两套判断。
 */
const healthTone = computed(() => {
  // 库里还没有文档时不该标红，那只是空，不是病
  if (!metrics.value.total) return 'is-empty'
  if (coverage.value >= 90) return 'is-good'
  if (coverage.value >= 60) return 'is-warn'
  return 'is-low'
})

function pickAll() {
  state.filter = 'all'
  // 点菜单就把内容区放回来（启动时它让给了 AI 助手首页）
  toggleStage(false)
  if (!onLibrary.value) go(router, '/')
}

async function pickKb(id) {
  kbOpen.value = false
  cancelKbEdit()
  toggleStage(false)
  await switchKb(id)
}

/** 悬停就预取，点进去时数据已经在手里 */
function prefetchGraph() {
  if (!state.graph && !state.graphLoading) loadGraph()
}

function prefetchOps() {
  if (!state.ops) loadOps()
}
</script>

<template>
  <aside class="side" ref="asideEl">
    <!-- 品牌 / 头像：有自定义头像就显示头像，点一下收展侧栏 -->
    <div class="brand">
      <button
        class="mark brand-toggle"
        :class="{ 'has-avatar': !!profileAvatar }"
        :title="state.rail ? '展开侧栏' : '收起侧栏'"
        :aria-label="state.rail ? '展开侧栏' : '收起侧栏'"
        :aria-expanded="!state.rail"
        @click="toggleRail"
      >
        <img v-if="profileAvatar" :src="profileAvatar" alt="" />
        <svg v-else viewBox="0 0 24 24" width="18" height="18" fill="#fff" aria-hidden="true">
          <path d="M12 2.6l2.35 6.05L20.4 11l-6.05 2.35L12 19.4l-2.35-6.05L3.6 11l6.05-2.35z" />
        </svg>
      </button>
      <span class="brand-name">MyRAG AI</span>
      <button class="icon-btn brand-icon search-btn" title="搜索（Ctrl+K）" @click="openPalette">
        <Icon name="search" :size="15" />
      </button>
    </div>

    <!-- 本机卡片：显示电脑图标和电脑名，点开管理知识库 -->
    <button
      class="user-card"
      :class="{ 'is-open': kbOpen }"
      ref="kbBtn"
      :title="computerName"
      :aria-expanded="kbOpen"
      @click="toggleKbSheet"
    >
      <span class="avatar device-ico"><Icon name="monitor" :size="15" /></span>
      <span class="user-name">{{ computerName }}</span>
      <Icon name="chevron-down" :size="14" class="user-chev" />
    </button>

    <div class="scroll" :class="{ 'has-ink': ink.show }">
      <!-- 选中胶囊：用 transform 在行与行之间滑动 -->
      <i
        class="nav-ink"
        :class="{ 'is-ready': inkReady }"
        :style="{
          transform: `translate3d(0, ${ink.y}px, 0)`,
          height: `${ink.height}px`,
          opacity: ink.show ? 1 : 0,
        }"
        aria-hidden="true"
      />
      <div class="group-title">工作台</div>
      <button
        class="nav-item"
        title="全部文档"
        :class="{ 'is-active': onLibrary && state.filter === 'all' }"
        @click="pickAll"
      >
        <span class="ico"><Icon name="folder" :size="16" /></span>
        <span>全部文档</span>
        <span class="count">{{ typeCounts.all }}</span>
      </button>
      <button class="nav-item" title="远程文档" :class="{ 'is-active': route.name === 'remote' }" @click="transitionTo(() => router.push('/remote'))">
        <span class="ico"><Icon name="remote" :size="16" /></span>
        <span>远程文档</span>
      </button>
      <button class="nav-item" title="数据统计" :class="{ 'is-active': route.name === 'stats' }" @click="transitionTo(() => router.push('/stats'))">
        <span class="ico"><Icon name="chart" :size="16" /></span>
        <span>数据统计</span>
      </button>

      <div class="group-title">知识资产</div>
      <button class="nav-item" title="知识管理" :class="{ 'is-active': route.name === 'manage' }" @click="transitionTo(() => router.push('/manage'))">
        <span class="ico"><Icon name="layers" :size="16" /></span>
        <span>知识管理</span>
      </button>
      <button
        class="nav-item"
        title="数据浏览"
        :class="{ 'is-active': route.name === 'browse' }"
        @click="transitionTo(() => router.push('/browse'))"
      >
        <span class="ico"><Icon name="inbox" :size="16" /></span>
        <span>数据浏览</span>
      </button>
      <button
        class="nav-item"
        title="星云图谱"
        :class="{ 'is-active': route.name === 'graph' }"
        @mouseenter="prefetchGraph"
        @click="transitionTo(() => router.push('/graph'))"
      >
        <span class="ico"><Icon name="network" :size="16" /></span>
        <span>星云图谱</span>
      </button>

      <div class="group-title">索引状态</div>
      <button
        class="state-row"
        :class="{ 'is-on': state.statusFilter === 'indexed' }"
        @click="pickStatus('indexed')"
      >
        <i class="dot ok" />
        <span>已索引</span>
        <b>{{ metrics.indexed }}</b>
      </button>
      <button
        class="state-row"
        :class="{ 'is-on': state.statusFilter === 'stale' }"
        @click="pickStatus('stale')"
      >
        <i class="dot warn" />
        <span>待重建</span>
        <b>{{ metrics.stale }}</b>
      </button>
      <div class="state-row">
        <i class="dot ok" />
        <span>片段总数</span>
        <b>{{ metrics.chunks }}</b>
      </div>
    </div>

    <!-- 索引健康度：贴在侧栏底部固定，不进滚动区，免得被裁一半 -->
    <!-- 一行标题 + 一条细进度：百分比跟着状态变色，下面用细条给出「还差多少」的直观量感 -->
    <div
      class="health"
      :class="healthTone"
      :title="`已索引 ${metrics.indexed} / 共 ${metrics.total} 份文档`"
    >
      <div class="health-top">
        <span class="health-label">索引健康度</span>
        <b class="health-num">{{ coverage }}<em>%</em></b>
      </div>
      <div class="health-bar" role="progressbar" :aria-valuenow="coverage" aria-valuemin="0" aria-valuemax="100">
        <i :style="{ width: coverage + '%' }" />
      </div>
      <!-- 百分比只是个结论，这行小字给出它由什么算出来的 -->
      <p class="health-note">
        {{ metrics.total ? `${metrics.indexed} / ${metrics.total} 份已索引` : '还没有文档' }}
      </p>
    </div>

    <div class="side-foot">
      <button
        class="nav-item"
        title="检索与索引设置"
        :class="{ 'is-active': route.name === 'settings' }"
        @mouseenter="prefetchOps"
        @click="transitionTo(() => router.push('/settings'))"
      >
        <span class="ico"><Icon name="tune" :size="16" /></span>
        <span>检索与索引设置</span>
      </button>
      <button
        class="nav-item"
        title="系统设置"
        :class="{ 'is-active': route.name === 'system' }"
        @click="transitionTo(() => router.push('/system'))"
      >
        <span class="ico"><Icon name="gear" :size="16" /></span>
        <span>系统设置</span>
      </button>
    </div>

    <!-- 知识库管理浮层：从本机卡片下方展开 -->
    <div v-if="kbOpen && !state.rail" class="kb-sheet" :style="{ top: kbTop + 'px' }">
      <div class="kb-sheet-head">
        <span>知识库</span>
        <button class="kb-add" title="新建知识库" :disabled="kbBusy" @click="openCreateKb">
          <Icon name="plus" :size="13" />
        </button>
      </div>

      <div v-if="kbMode === 'create'" class="kb-editor">
        <input
          ref="kbInputEl"
          v-model="kbName"
          class="kb-input"
          placeholder="新知识库名称"
          maxlength="24"
          @keyup.enter="submitKbEdit"
          @keyup.esc="cancelKbEdit"
        />
        <div class="kb-editor-actions">
          <button class="kb-mini primary" :disabled="kbBusy" @click="submitKbEdit">
            {{ kbBusy ? '创建中…' : '创建' }}
          </button>
          <button class="kb-mini" :disabled="kbBusy" @click="cancelKbEdit">取消</button>
        </div>
      </div>

      <div
        v-for="kb in state.kbs"
        :key="kb.id"
        class="kb-row-wrap"
        :class="{ 'is-active': kb.id === state.activeKb }"
      >
        <div v-if="kbMode === 'rename' && kbEditId === kb.id" class="kb-editor inline">
          <input
            ref="kbInputEl"
            v-model="kbName"
            class="kb-input"
            maxlength="24"
            @keyup.enter="submitKbEdit"
            @keyup.esc="cancelKbEdit"
          />
          <div class="kb-editor-actions">
            <button class="kb-mini primary" :disabled="kbBusy" @click="submitKbEdit">
              {{ kbBusy ? '保存中…' : '保存' }}
            </button>
            <button class="kb-mini" :disabled="kbBusy" @click="cancelKbEdit">取消</button>
          </div>
        </div>
        <template v-else>
          <button class="kb-row" @click="pickKb(kb.id)">
            <span class="ellipsis">{{ kb.name }}</span>
            <span class="count">{{ kb.documents }} 篇</span>
          </button>
          <div class="kb-row-actions">
            <button class="kb-action" title="重命名" :disabled="kbBusy" @click.stop="startRenameKb(kb)">
              <Icon name="pencil" :size="12" />
            </button>
            <button class="kb-action danger" title="删除" :disabled="kbBusy" @click.stop="removeKb(kb)">
              <Icon name="trash" :size="12" />
            </button>
          </div>
        </template>
      </div>

      <div v-if="kbError" class="kb-error">{{ kbError }}</div>
      <div v-if="!state.kbs.length" class="kb-empty">还没有知识库，点右上角 + 新建</div>
      <div class="kb-sheet-foot">
        共 {{ state.kbs.length }} 个知识库 · 当前「{{ activeKbName }}」{{ kbDocs }} 篇
      </div>
    </div>
  </aside>

  <!-- 命令面板：侧栏那枚放大镜和 Ctrl+K 都指向这里 -->
  <Teleport to="body">
    <div v-if="paletteOpen" class="cmd-mask" @click.self="closePalette">
      <div class="cmd">
        <div class="cmd-head">
          <Icon name="search" :size="15" />
          <input
            v-model="paletteQ"
            class="cmd-input"
            placeholder="搜索页面或文档…"
            autofocus
            @keyup.enter="palettePages.length && gotoPage(palettePages[0].path)"
          />
          <kbd>Esc</kbd>
        </div>
        <div class="cmd-body">
          <div class="cmd-title">页面</div>
          <button v-for="page in palettePages" :key="page.path" class="cmd-row" @click="gotoPage(page.path)">
            <span class="cmd-label">{{ page.label }}</span>
            <span class="cmd-hint">{{ page.hint }}</span>
          </button>

          <div class="cmd-title">文档 · {{ paletteDocs.length }}</div>
          <button v-for="doc in paletteDocs" :key="doc.id" class="cmd-row" @click="gotoDoc(doc)">
            <span class="cmd-label ellipsis">{{ doc.name }}</span>
            <span class="cmd-hint">{{ doc.type }}</span>
          </button>
          <div v-if="!paletteDocs.length" class="cmd-empty">没有匹配的文档</div>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.side {
  position: relative;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-radius: var(--radius-shell);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
}

/* 品牌：一颗黑钻，Apple 式的克制 */
.brand {
  flex: none;
  height: 62px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 14px 0 20px;
  overflow: hidden;
}

.mark {
  width: 32px;
  height: 32px;
  flex: none;
  display: grid;
  place-items: center;
  padding: 0;
  border: 0;
  border-radius: 10px;
  background: var(--system-blue);
  box-shadow: 0 4px 14px rgba(0, 113, 227, 0.3);
  overflow: hidden;
  cursor: pointer;
  transition: transform 160ms var(--ease-emphasis), filter 180ms var(--ease-emphasis),
    box-shadow 180ms var(--ease-emphasis);
}

.mark.has-avatar {
  background: #fff;
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.12), inset 0 0 0 1px rgba(0, 0, 0, 0.06);
}

.mark img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.brand-toggle:hover {
  filter: brightness(0.96);
}

.brand-toggle:active {
  transform: scale(0.92);
}

.brand-toggle:focus-visible {
  outline: 2px solid rgba(0, 113, 227, 0.55);
  outline-offset: 2px;
}

.brand-name {
  font-size: 15.5px;
  font-weight: 600;
  letter-spacing: -0.02em;
  white-space: nowrap;
  overflow: hidden;
}

.brand-icon {
  flex: none;
  width: 28px;
  height: 28px;
  color: var(--label-3);
}

.search-btn {
  margin-left: auto;
}

/* 用户卡：全圆角，像设置里那一行 */
.user-card {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  height: 44px;
  margin: 0 14px 6px;
  padding: 0 12px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  overflow: hidden;
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.user-card:hover {
  background: #ececee;
}

.avatar {
  width: 26px;
  height: 26px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: #fff;
  box-shadow: inset 0 0 0 1px rgba(0, 0, 0, 0.06);
  color: var(--label);
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1;
  overflow: hidden;
}

.avatar-img {
  display: block;
  object-fit: cover;
}

.device-ico {
  position: relative;
  overflow: visible;
  color: var(--label-2);
}

/* 在线小绿点：贴在电脑图标右下角 */
.device-ico::after {
  content: '';
  position: absolute;
  right: -1px;
  bottom: -1px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #34c759;
  box-shadow: 0 0 0 1.5px #fff;
}

.user-name {
  font-size: 13px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.user-chev {
  margin-left: auto;
  color: var(--label-3);
  transition: transform 320ms cubic-bezier(0.34, 1.4, 0.64, 1),
    color 200ms var(--ease-emphasis);
  will-change: transform;
}

/* 展开知识库列表时箭头翻转，带一点回弹 */
.user-card.is-open .user-chev {
  transform: rotate(180deg);
  color: var(--blue, #0071e3);
}

.scroll {
  position: relative;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 6px 0 10px;
}

/* 选中胶囊：只有一块底，行间滑动，只动 transform / height / opacity */
.nav-ink {
  position: absolute;
  top: 0;
  left: 12px;
  right: 12px;
  z-index: 0;
  border-radius: var(--radius);
  background: rgba(0, 113, 227, 0.09);
  opacity: 0;
  pointer-events: none;
  transition: opacity 180ms var(--ease-emphasis);
  will-change: transform;
}

.nav-ink.is-ready {
  transition: transform 380ms var(--ease-move), height 260ms var(--ease-move),
    opacity 180ms var(--ease-emphasis);
}

.scroll .group-title:first-child {
  margin-top: 14px;
}

.group-title {
  padding: 0 22px;
  margin: 20px 0 6px;
  font-size: 10.5px;
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
}

.nav-item {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 10px;
  width: calc(100% - 24px);
  margin: 1px 12px;
  height: 36px;
  padding: 0 10px;
  border-radius: var(--radius);
  font-size: 13.5px;
  color: var(--label);
  text-align: left;
  white-space: nowrap;
  overflow: hidden;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.nav-item:hover {
  background: rgba(0, 0, 0, 0.04);
}

.nav-item:active {
  background: rgba(0, 0, 0, 0.07);
}

.nav-item.is-active {
  background: rgba(0, 113, 227, 0.09);
  color: var(--system-blue);
  font-weight: 500;
}

.nav-item.is-active .ico {
  color: var(--system-blue);
}

.ico {
  flex: none;
  display: inline-flex;
  color: var(--label-3);
  transition: color var(--dur-base) var(--ease-emphasis),
    transform 160ms var(--ease-emphasis);
}

/* 按住时图标轻微回弹，给一点 Apple 式的按压反馈 */
.nav-item:active .ico {
  transform: scale(0.88);
}

/* 选中胶囊接管底色：选中项本身透明，胶囊滑过时才有「滑过去」而不是原地闪。
   文档类型 / 索引状态是多选筛选，保留各自静态底色，不参与滑动胶囊。 */
.scroll.has-ink .nav-item.is-active,
.scroll.has-ink .nav-item.is-active:hover {
  background: transparent;
}

.count {
  margin-left: auto;
  font-size: 11.5px;
  font-weight: 400;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
}

.nav-item.is-active .count {
  color: var(--system-blue);
}

.tail {
  margin-left: 4px;
  color: var(--label-3);
  flex: none;
}

.count + .tail {
  margin-left: 2px;
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sub-row {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  width: calc(100% - 24px);
  margin: 1px 12px;
  height: 30px;
  padding: 0 10px 0 48px;
  border-radius: var(--radius);
  font-size: 12.5px;
  color: var(--label-2);
  text-align: left;
  white-space: nowrap;
  overflow: hidden;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.sub-row:hover {
  background: rgba(0, 0, 0, 0.04);
}

.sub-row.is-active {
  background: rgba(0, 113, 227, 0.09);
  color: var(--system-blue);
  font-weight: 500;
}

.sub-row.is-active .count {
  color: var(--system-blue);
}

.state-row {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 9px;
  width: calc(100% - 24px);
  margin: 1px 12px;
  height: 30px;
  padding: 0 10px;
  border-radius: var(--radius);
  font-size: 12.5px;
  color: var(--label-2);
  text-align: left;
  white-space: nowrap;
  overflow: hidden;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

button.state-row {
  cursor: pointer;
}

button.state-row:hover {
  background: rgba(0, 0, 0, 0.04);
}

.state-row.is-on {
  background: rgba(0, 113, 227, 0.09);
  color: var(--system-blue);
}

.state-row.is-on b {
  color: var(--system-blue);
}

.state-row b {
  margin-left: auto;
  font-weight: 500;
  font-size: 12px;
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.2);
}

.dot.ok {
  background: var(--success-green);
}

.dot.warn {
  background: #ff9500;
}

/* 健康度：一张灰色小卡，标题一行 + 细进度条，颜色只表达状态 */
.health {
  flex: none;
  display: flex;
  flex-direction: column;
  gap: 9px;
  margin: 10px 16px 0;
  padding: 11px 14px 13px;
  border-radius: 12px;
  background: var(--apple-grey);
  overflow: hidden;
}

.health-top {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}

.health-label {
  flex: 1 1 auto;
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.2;
  color: var(--label-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.health-num {
  flex: none;
  font-size: 15px;
  font-weight: 600;
  line-height: 1;
  letter-spacing: -0.01em;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

/* 百分号压低一档，数字才是主角 */
.health-num em {
  font-style: normal;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0;
  color: var(--label-3);
  margin-left: 1px;
}

.health-bar {
  height: 4px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.07);
  overflow: hidden;
}

/* 明细行：说明这个百分比是怎么来的，避免只给结论 */
.health-note {
  margin: -3px 0 0;
  font-size: 10.5px;
  line-height: 1.25;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}

.health-bar i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--success-green);
  transition: width 0.45s cubic-bezier(0.32, 0.72, 0, 1);
}

/* 状态色：数字、进度条同步变色，文字保持中性灰，避免整块发花 */
.health.is-good .health-num {
  color: #248a3d;
}

.health.is-warn .health-num {
  color: #b25e00;
}

.health.is-warn .health-bar i {
  background: #ff9500;
}

.health.is-low .health-num {
  color: var(--danger);
}

.health.is-low .health-bar i {
  background: var(--danger);
}

/* 空库：保持中性，不制造告警 */
.health.is-empty .health-num {
  color: var(--label-2);
}

.side-foot {
  flex: none;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 10px 0 12px;
  border-top: 1px solid var(--line);
}

/* 知识库切换浮层 */
.kb-sheet {
  position: absolute;
  left: 14px;
  right: 14px;
  top: 118px;
  padding: 8px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.86);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  box-shadow: var(--shadow-2);
  z-index: 20;
  animation: sheet-in 260ms var(--ease-emphasis) backwards;
}

@keyframes sheet-in {
  from {
    opacity: 0;
    transform: scale(0.97) translateY(-6px);
  }
}

.kb-sheet-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 4px 8px 10px;
  font-size: 10.5px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--label-3);
}

.kb-add {
  width: 24px;
  height: 24px;
  display: grid;
  place-items: center;
  border-radius: 7px;
  color: var(--label-2);
  transition: background-color 160ms ease, color 160ms ease;
}

.kb-add:hover:not(:disabled) {
  background: rgba(0, 113, 227, 0.1);
  color: var(--tint);
}

.kb-add:disabled {
  opacity: 0.4;
}

.kb-row-wrap {
  display: flex;
  align-items: center;
  gap: 2px;
  border-radius: var(--radius);
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.kb-row-wrap:hover {
  background: rgba(0, 0, 0, 0.05);
}

.kb-row-wrap.is-active {
  background: rgba(0, 113, 227, 0.09);
}

.kb-row {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  height: 36px;
  padding: 0 6px 0 10px;
  border-radius: var(--radius);
  font-size: 13px;
  text-align: left;
  color: var(--label);
}

.kb-row-wrap.is-active .kb-row {
  color: var(--system-blue);
  font-weight: 500;
}

.kb-row-wrap.is-active .kb-row .count {
  color: var(--system-blue);
}

.kb-row .count {
  margin-left: auto;
  flex: none;
  font-size: 11px;
}

.kb-row-actions {
  flex: none;
  display: flex;
  align-items: center;
  gap: 1px;
  padding-right: 4px;
  opacity: 0.55;
  transition: opacity 160ms ease;
}

.kb-row-wrap:hover .kb-row-actions,
.kb-row-wrap:focus-within .kb-row-actions {
  opacity: 1;
}

.kb-action {
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: 6px;
  color: var(--label-2);
  transition: background-color 160ms ease, color 160ms ease;
}

.kb-action:hover:not(:disabled) {
  background: rgba(0, 0, 0, 0.06);
  color: var(--label);
}

.kb-action.danger:hover:not(:disabled) {
  background: rgba(255, 59, 48, 0.1);
  color: var(--danger);
}

.kb-action:disabled {
  opacity: 0.35;
}

.kb-editor {
  padding: 8px 8px 9px;
  margin: 0 0 4px;
  border-radius: 10px;
  background: rgba(0, 0, 0, 0.035);
}

.kb-editor.inline {
  flex: 1;
  min-width: 0;
  margin: 2px 0;
  padding: 6px;
}

.kb-input {
  width: 100%;
  height: 30px;
  padding: 0 9px;
  border-radius: 8px;
  border: 1px solid rgba(0, 0, 0, 0.1);
  background: #fff;
  font-size: 12.5px;
  color: var(--label);
  outline: none;
  transition: border-color 180ms ease, box-shadow 180ms ease;
}

.kb-input:focus {
  border-color: rgba(0, 113, 227, 0.55);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}

.kb-editor-actions {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 6px;
}

.kb-mini {
  flex: 1;
  height: 26px;
  padding: 0 8px;
  border-radius: 7px;
  font-size: 11.5px;
  color: var(--label-2);
  background: rgba(0, 0, 0, 0.05);
  transition: background-color 160ms ease, color 160ms ease;
}

.kb-mini:hover:not(:disabled) {
  background: rgba(0, 0, 0, 0.08);
  color: var(--label);
}

.kb-mini.primary {
  background: var(--system-blue);
  color: #fff;
  font-weight: 500;
}

.kb-mini.primary:hover:not(:disabled) {
  background: #0069d2;
  color: #fff;
}

.kb-mini:disabled {
  opacity: 0.5;
}

.kb-error {
  margin: 6px 6px 2px;
  padding: 6px 8px;
  border-radius: 8px;
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
  font-size: 11.5px;
  line-height: 1.45;
}

.kb-empty {
  padding: 14px 10px;
  text-align: center;
  font-size: 11.5px;
  color: var(--label-3);
}

.kb-sheet-foot {
  padding: 9px 10px 4px;
  margin-top: 6px;
  border-top: 1px solid var(--line);
  font-size: 11px;
  color: var(--label-3);
}

/* ---------------------------------------------------------------- 命令面板 */
.cmd-mask {
  position: fixed;
  inset: 0;
  z-index: 300;
  padding-top: 14vh;
  display: flex;
  justify-content: center;
  align-items: flex-start;
  background: rgba(0, 0, 0, 0.18);
  backdrop-filter: blur(8px);
}

.cmd {
  width: min(580px, 92vw);
  max-height: 64vh;
  display: flex;
  flex-direction: column;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.98);
  box-shadow: 0 30px 70px rgba(0, 0, 0, 0.22);
  overflow: hidden;
  animation: cmd-in 320ms var(--ease-emphasis) backwards;
}

@keyframes cmd-in {
  from {
    opacity: 0;
    transform: translateY(-10px) scale(0.985);
  }
}

.cmd-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  height: 56px;
  padding: 0 18px;
  border-bottom: 1px solid var(--line);
  color: var(--label-3);
}

.cmd-input {
  flex: 1;
  height: 34px;
  border: 0;
  outline: none;
  font-size: 15px;
  color: var(--label);
  background: transparent;
  letter-spacing: -0.01em;
}

.cmd-input::placeholder {
  color: var(--label-3);
}

.cmd-head kbd {
  font-size: 10.5px;
  padding: 3px 7px;
  border-radius: 6px;
  background: var(--apple-grey);
  color: var(--label-3);
}

.cmd-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px;
}

.cmd-title {
  padding: 10px 12px 6px;
  font-size: 10.5px;
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--label-3);
}

.cmd-row {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  height: 38px;
  padding: 0 12px;
  border-radius: var(--radius);
  text-align: left;
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.cmd-row:hover {
  background: rgba(0, 0, 0, 0.05);
}

.cmd-label {
  font-size: 13.5px;
  color: var(--label);
}

.cmd-hint {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--label-3);
  white-space: nowrap;
}

.cmd-empty {
  padding: 12px;
  font-size: 12px;
  color: var(--label-3);
}
</style>

