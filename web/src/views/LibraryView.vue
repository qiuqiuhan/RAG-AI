<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import IngestTaskBar from '../components/IngestTaskBar.vue'
import { api } from '../api'
import { notify, openViewer, reloadDocs, removeDoc, state, uploadFiles } from '../store'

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
const newFolder = ref(false)
const newName = ref('')
/** 当前在右侧查看分栏里打开的文档 id，用来高亮对应行 */
const viewingId = computed(() => state.viewerDoc?.id || '')

/** 命令面板里选中一份文档：回到首页并直接在右侧分栏打开它 */
watch(
  () => state.focusDoc,
  (id) => {
    if (!id) return
    const doc = state.docs.find((item) => item.id === id)
    if (doc) openViewer(doc)
    state.focusDoc = ''
  },
  { immediate: true },
)

// 类型短标：必须覆盖 chunker 里的全部 doc_type，否则会落到 fallback 的 DOC。
// 之前 markdown 没登记 → .md 显示成 DOC，而纯文本 .txt 显示成 MD，正好错位。
const TYPE_SHORT = {
  pdf: 'PDF',
  word: 'DOC',
  markdown: 'MD',
  text: 'TXT',
  sheet: 'XLS',
  ppt: 'PPT',
  image: 'IMG',
  email: 'MAIL',
  code: 'CODE',
}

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

/* 「待重建」口径要提前定：下面 rows 的筛选、表格里的状态徽标都要用它。
   之前 isStale 写在文件靠后的位置，computed 一旦在 setup 还没走到那行 const 时
   就被求值（HMR 热更新、或组件更新抢在 setup 收尾前触发），就会撞上 TDZ：
   Cannot access 'isStale' before initialization —— 整个渲染当场中断，页面空白。
   凡是「渲染要用到的常量」，定义顺序一律排在用到它的 computed 之前。 */
const total = computed(() => state.docs.length)
const stale = computed(() => (state.stats?.stale ?? state.docs.filter((d) => !d.index).length) || 0)
const isStale = (doc) => {
  if (stale.value >= total.value && stale.value > 0) return true
  return !doc.index
}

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

/**
 * 列表分页：每页条数可以自己选（10 / 20 / 50 / 100），默认 20。
 * 文档只会越存越多，如果不分页，列表会一直往下长，页面越拉越高、首屏渲染也越来越慢。
 * 每页条数固定后，列表在卡片里滚动，高度不会随文档数膨胀。
 */
const pageSize = ref(20)
const PAGE_OPTIONS = [10, 20, 50, 100]
const page = ref(1)

const totalPages = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize.value)))

const pagedRows = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return rows.value.slice(start, start + pageSize.value)
})

/* 换每页条数后回到第一页 */
watch(pageSize, () => {
  page.value = 1
})

/* 页码窗口：页数少全列出来，页数多时只留首尾和当前页附近，中间用省略号 */
const pageList = computed(() => {
  const total = totalPages.value
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1)
  const cur = page.value
  const keep = new Set([1, total, cur - 1, cur, cur + 1])
  if (cur <= 3) [2, 3, 4].forEach((n) => keep.add(n))
  if (cur >= total - 2) [total - 1, total - 2, total - 3].forEach((n) => keep.add(n))
  const nums = [...keep].filter((n) => n >= 1 && n <= total).sort((a, b) => a - b)
  const out = []
  nums.forEach((n, i) => {
    if (i && n - nums[i - 1] > 1) out.push('…')
    out.push(n)
  })
  return out
})

function goPage(target) {
  if (target < 1 || target > totalPages.value) return
  page.value = target
}

/* 换了关键词、类型、状态，或文档被删到不够，页码都要回到有效范围 */
watch([() => state.query, tab, tabFilter, statusFilter, () => state.filter], () => {
  page.value = 1
})

watch(totalPages, (n) => {
  if (page.value > n) page.value = n
})

function copyName(doc) {
  if (navigator.clipboard) navigator.clipboard.writeText(doc.name)
  notify('已复制文件名')
}

/* 「查看全部文档」弹层：列表不滚，翻页看全部 */
const showAll = ref(false)

/**
 * 列表滚动条：只在滚动的时候现身，停下来 3 秒就淡出，不长期占视觉。
 * 槽位宽度是固定的（见 .tbody 的 scrollbar 规则），所以显隐都不会让列宽跳动。
 */
const listScrolling = ref(false)
let listScrollTimer = null
function onListScroll() {
  listScrolling.value = true
  clearTimeout(listScrollTimer)
  listScrollTimer = setTimeout(() => {
    listScrolling.value = false
  }, 3000)
}

/* 待重建小胶囊：直接带去检索与索引设置 */
const router = useRouter()
function goIndexSettings() {
  router.push('/settings')
}

/* ---------------------------------------------------------------- 重建索引 */
/**
 * 右上角那枚「重建索引」是 HIG 里的 pull-down button：按钮本身不替用户决定，
 * 点开之后在两档代价完全不同的动作里二选一。
 *   · 一键重构：先清空当前库的向量集合，再把全部文档重新解析一遍 —— 最干净也最慢
 *   · 部分重建：只补建索引指纹过期的文档 —— 快，换完模型或改完切片参数用这一档
 * 后端 /rebuild 本来就是 full / 增量两种语义，这里只在前端收口，不另造接口。
 */
const rebuildMenu = ref(false)
/** '' | 'full' | 'stale'：正在跑哪一档，顺手用它禁用按钮，避免重复提交 */
const rebuildBusy = ref('')
/** 一键重构会把集合清空重来，代价大，先走一层确认（HIG：破坏性/重操作先确认） */
const rebuildConfirm = ref(false)
const rebuildBtnRef = ref(null)
const rebuildMenuRef = ref(null)
const confirmCancelRef = ref(null)
/** 菜单用 Teleport 挂到 body：主区 .content 是 overflow-y:auto，留在原地会被裁掉 */
const rebuildPos = ref({ top: 0, left: 0 })

/* 「渲染要用到的常量」一律排在用到它的 computed 之前（参考上面 isStale 的教训） */
const canRebuild = computed(() => total.value > 0)
const rebuildLabel = computed(() => {
  if (rebuildBusy.value === 'full') return '正在重构…'
  if (rebuildBusy.value === 'stale') return '正在重建…'
  return '重建索引'
})

/** 把菜单的右上角贴到按钮的右下角，并挡在视口里；滚动/缩放时跟着按钮走 */
function placeRebuildMenu() {
  const el = rebuildBtnRef.value
  if (!el) return
  const box = el.getBoundingClientRect()
  const width = 300
  const left = Math.min(Math.max(box.right, width + 12), window.innerWidth - 12)
  rebuildPos.value = { top: Math.round(box.bottom + 8), left: Math.round(left) }
}

/** 菜单里第一个可选项：打开后焦点直接落到这儿，键盘用户不用再按一次 Tab */
function firstMenuItem() {
  return rebuildMenuRef.value?.querySelector('[role="menuitem"]:not([disabled])') || null
}

async function openRebuildMenu() {
  if (rebuildBusy.value || !canRebuild.value) return
  placeRebuildMenu()
  rebuildMenu.value = true
  await nextTick()
  firstMenuItem()?.focus()
}

function closeRebuildMenu(refocus = false) {
  rebuildMenu.value = false
  if (refocus) rebuildBtnRef.value?.focus()
}

function toggleRebuildMenu() {
  if (rebuildMenu.value) closeRebuildMenu()
  else openRebuildMenu()
}

/** 一键重构走确认框；确认框里的「取消」拿到初始焦点，回车不会误触重操作 */
async function askFullRebuild() {
  closeRebuildMenu()
  rebuildConfirm.value = true
  await nextTick()
  confirmCancelRef.value?.focus()
}

/* 点菜单外面就收起：菜单被 Teleport 走了，没法靠父级冒泡判断，直接听全局 pointerdown */
function onDocPointerDown(event) {
  const target = event.target
  if (rebuildMenuRef.value?.contains(target)) return
  if (rebuildBtnRef.value?.contains(target)) return
  closeRebuildMenu()
}

/* 菜单里的键盘：上下键在可选项之间走，Esc 收起并把焦点还给按钮，Tab 直接离开 */
function onMenuKeydown(event) {
  if (event.key === 'Escape') {
    event.stopPropagation()
    closeRebuildMenu(true)
    return
  }
  if (event.key === 'Tab') {
    // HIG 的菜单按 Tab 就关：焦点该离开这一层，而不是在菜单里打转
    closeRebuildMenu()
    return
  }
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  const items = Array.from(
    rebuildMenuRef.value?.querySelectorAll('[role="menuitem"]:not([disabled])') || [],
  )
  if (!items.length) return
  const at = items.indexOf(document.activeElement)
  let next
  if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = items.length - 1
  else if (event.key === 'ArrowDown') next = at < 0 ? 0 : (at + 1) % items.length
  else next = at < 0 ? items.length - 1 : (at - 1 + items.length) % items.length
  items[next].focus()
}

/** 真跑重建：full=true 走一键重构，false 只补建过期的那些 */
async function runRebuild(full) {
  if (rebuildBusy.value) return
  closeRebuildMenu()
  rebuildConfirm.value = false
  rebuildBusy.value = full ? 'full' : 'stale'
  try {
    const res = await api.rebuild(full)
    // 重建后索引登记、待重建计数、片段数都变了，一起刷新
    await reloadDocs()
    const failed = (res && res.failed) || []
    const bits = [`已重建 ${(res && res.rebuilt) ?? 0} 份`]
    if (res && res.skipped) bits.push(`跳过 ${res.skipped} 份`)
    if (res && res.chunks) bits.push(`${res.chunks} 个片段`)
    if (failed.length) bits.push(`${failed.length} 份失败`)
    notify(`重建完成：${bits.join(' · ')}`)
  } catch (err) {
    notify(`重建失败：${err.message || '未知错误'}`)
  } finally {
    rebuildBusy.value = ''
  }
}

/* 菜单开着才挂全局监听，收起立刻摘掉，别让一个隐藏的菜单继续吃事件 */
watch(rebuildMenu, (open) => {
  if (open) {
    document.addEventListener('pointerdown', onDocPointerDown)
    window.addEventListener('resize', placeRebuildMenu)
    window.addEventListener('scroll', placeRebuildMenu, true)
  } else {
    document.removeEventListener('pointerdown', onDocPointerDown)
    window.removeEventListener('resize', placeRebuildMenu)
    window.removeEventListener('scroll', placeRebuildMenu, true)
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onEsc)
  document.removeEventListener('pointerdown', onDocPointerDown)
  window.removeEventListener('resize', placeRebuildMenu)
  window.removeEventListener('scroll', placeRebuildMenu, true)
  clearTimeout(listScrollTimer)
})

/* 本页的遮罩层（弹层 / 下拉菜单 / 确认框）任意一层开着就挂 Esc 监听 */
const anyOverlay = computed(
  () => showAll.value || newFolder.value || rebuildMenu.value || rebuildConfirm.value,
)

watch(anyOverlay, (open) => {
  if (open) window.addEventListener('keydown', onEsc)
  else window.removeEventListener('keydown', onEsc)
})

/* 遮罩层统一用 Esc 关，跟系统的对话框一致（查看分栏的 Esc 由 DocumentViewer 自己处理）。
   层级从高到低收：先收下拉菜单，再收确认框，最后是列表弹层 */
function onEsc(event) {
  if (event.key !== 'Escape') return
  if (rebuildMenu.value) {
    closeRebuildMenu(true)
    return
  }
  if (rebuildConfirm.value) {
    rebuildConfirm.value = false
    return
  }
  if (showAll.value) showAll.value = false
  else if (newFolder.value) newFolder.value = false
}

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

/** 低置信度处数：解析时机器自己也没把握的地方（识别模糊、表格串列、缺表头）。
 *  这类文档比「识别得干净」的更该被点开核对，所以优先占住「详情」列。 */
const lowOf = (doc) => Number(doc.parsed?.low_confidence || 0)

const metaOf = (doc) => {
  const low = lowOf(doc)
  if (low > 0) return `${low} 处低置信`
  // OCR 置信度优先显示：扫描件最需要一眼看出「识别得靠不靠谱」
  const score = doc.parsed?.ocr_score
  if (typeof score === 'number' && score > 0) return `OCR ${Math.round(score * 100)}%`
  if (doc.parsed?.tables) return `${doc.parsed.tables} 表`
  if (doc.pages) return `${doc.pages} 页`
  return ''
}

const metaTitleOf = (doc) => {
  const low = lowOf(doc)
  if (!low) return ''
  const score = doc.parsed?.ocr_score
  const head = typeof score === 'number' && score > 0
    ? `扫描识别平均置信度 ${Math.round(score * 100)}%`
    : '解析时机器无法完全确定'
  return `${head}，其中 ${low} 处标为低置信度；打开文档会把这些段落单独标出来，建议对照原文核对。`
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

const allChecked = computed(
  () => pagedRows.value.length > 0 && pagedRows.value.every((d) => checked.value.includes(d.id)),
)

function toggleAll() {
  const ids = pagedRows.value.map((d) => d.id)
  if (allChecked.value) checked.value = checked.value.filter((id) => !ids.includes(id))
  else checked.value = [...new Set([...checked.value, ...ids])]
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
            <div class="drop-sub">PDF / Word / TXT / MD / Excel / 图片 / CSV · 单文件 ≤ 20MB，选多个文件自动转后台</div>
          </div>
        </div>
      </div>
      <input ref="fileRef" type="file" multiple hidden @change="onFiles" />

      <!-- 后台入库任务：小文件同步跑完不出现，大文件 / 批量才在这里排队 -->
      <IngestTaskBar />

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

          <!-- 重建索引：卡片的右上角，点开再选「一键重构」还是「部分重建」 -->
          <div class="rebuild">
            <button
              ref="rebuildBtnRef"
              class="rebuild-btn"
              :class="{ 'is-open': rebuildMenu }"
              :disabled="!canRebuild || !!rebuildBusy"
              :aria-expanded="rebuildMenu ? 'true' : 'false'"
              aria-haspopup="menu"
              :title="canRebuild ? '重建当前知识库的向量索引' : '还没有文档，导入之后再重建'"
              @click="toggleRebuildMenu"
            >
              <span v-if="rebuildBusy" class="spinner" aria-hidden="true" />
              <Icon v-else name="layers" :size="15" />
              <span class="label">{{ rebuildLabel }}</span>
              <Icon name="chevron-down" :size="11" class="caret" />
            </button>

            <Teleport to="body">
              <div
                v-if="rebuildMenu"
                ref="rebuildMenuRef"
                class="rebuild-menu"
                role="menu"
                aria-label="重建索引"
                :style="{ top: rebuildPos.top + 'px', left: rebuildPos.left + 'px' }"
                @keydown="onMenuKeydown"
              >
                <button class="mi" role="menuitem" tabindex="-1" @click="askFullRebuild">
                  <span class="mi-ico"><Icon name="refresh" :size="15" /></span>
                  <span class="mi-text">
                    <b>一键重构</b>
                    <em>清空向量集合并重新解析全部 {{ total }} 份文档，最干净也最慢</em>
                  </span>
                </button>
                <button
                  class="mi"
                  role="menuitem"
                  tabindex="-1"
                  :disabled="!stale"
                  @click="runRebuild(false)"
                >
                  <span class="mi-ico amber"><Icon name="alert" :size="15" /></span>
                  <span class="mi-text">
                    <b>部分重建</b>
                    <em v-if="stale">只补建索引过期的 {{ stale }} 份，换模型 / 改切片后用这一档</em>
                    <em v-else>当前索引都是最新的，没有需要补建的文档</em>
                  </span>
                </button>
                <div class="menu-foot">重建只影响向量索引，原始文件与已入库文档都不会被删除</div>
              </div>
            </Teleport>
          </div>
        </div>

        <div class="search-box">
          <Icon name="search" :size="15" />
          <input v-model="state.query" :placeholder="state.viewerDoc ? '搜索文件' : '搜索文件名、内容或标签'" />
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

      <!-- 列表卡：表格与底栏同属一张白卡，底边和左右两栏的白卡齐平 -->
      <div class="list-card">
        <!-- 文件表：表头放进滚动区里吸顶，这样表头与数据行天然同宽，滚动条占多少宽度都不会错位 -->
        <div class="table">
          <div
            class="tbody"
            :class="{ 'is-scrolling': listScrolling }"
            @scroll.passive="onListScroll"
          >
            <div class="thead">
              <span class="c-check">
                <button class="check" :class="{ 'is-on': allChecked }" @click="toggleAll">
                  <Icon v-if="allChecked" name="check" :size="11" />
                </button>
              </span>
              <span class="c-name">文件名</span>
              <span class="c-meta">详情</span>
              <span class="c-type">类型</span>
              <span class="c-state">状态</span>
              <span class="c-act">操作</span>
            </div>
            <div v-for="doc in pagedRows" :key="doc.id" class="trow" :class="{ 'is-viewing': viewingId === doc.id }">
              <span class="c-check">
                <button class="check" :class="{ 'is-on': checked.includes(doc.id) }" @click="toggle(doc.id)">
                  <Icon v-if="checked.includes(doc.id)" name="check" :size="11" />
                </button>
              </span>
              <span class="c-name">
                <button class="name" :title="doc.name" @click="openViewer(doc)">{{ doc.name }}</button>
              </span>
              <span class="c-meta" :class="{ 'is-low': lowOf(doc) }" :title="metaTitleOf(doc)">{{ metaOf(doc) || '' }}</span>
              <span class="c-type">{{ TYPE_SHORT[typeOf(doc)] || 'DOC' }}</span>
              <span class="c-state">
                <span class="badge" :class="isStale(doc) ? 'warn' : 'ok'">
                  {{ isStale(doc) ? '待重建' : '已索引' }}
                </span>
              </span>
              <span class="c-act">
                <button class="icon-btn sm" title="查看文档" @click="openViewer(doc)">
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

        <!-- 底部统计条：收进卡片当表尾，不另起一块悬浮区 -->
        <div class="list-foot">
          <span>共 {{ rows.length }} 条</span>
          <div class="pager">
            <button class="pg" :disabled="page <= 1" title="上一页" @click="goPage(page - 1)">
              <Icon name="chevron-left" :size="12" />
            </button>
            <template v-for="(item, i) in pageList" :key="'pg-' + i">
              <span v-if="item === '…'" class="pg-gap">…</span>
              <button v-else class="pg" :class="{ 'is-on': item === page }" @click="goPage(item)">
                {{ item }}
              </button>
            </template>
            <button class="pg" :disabled="page >= totalPages" title="下一页" @click="goPage(page + 1)">
              <Icon name="chevron-right" :size="12" />
            </button>
          </div>
          <span class="foot-right">
            <span class="foot-chunks">{{ chunks }} 个片段 ·</span>
            <label class="foot-size">
              <span>每页</span>
              <select v-model.number="pageSize" title="每页显示多少条">
                <option v-for="n in PAGE_OPTIONS" :key="n" :value="n">{{ n }}</option>
              </select>
              <span>条</span>
            </label>
          </span>
        </div>
      </div>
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
              <button class="name" :title="doc.name" @click="showAll = false; openViewer(doc)">{{ doc.name }}</button>
            </span>
            <span class="all-meta" :class="{ 'is-low': lowOf(doc) }" :title="metaTitleOf(doc)">{{ metaOf(doc) || '' }}</span>
            <span class="all-type">{{ TYPE_SHORT[typeOf(doc)] || 'DOC' }}</span>
            <span class="badge" :class="isStale(doc) ? 'warn' : 'ok'">
              {{ isStale(doc) ? '待重建' : '已索引' }}
            </span>
          </div>
          <div v-if="!state.docs.length" class="empty"><b>还没有文档</b><span>点右上角「导入」加一份</span></div>
        </div>

        <div class="all-foot">点文件名在右侧分栏查看文档 · Esc 关闭</div>
      </div>
    </div>

    <!-- 一键重构：把集合清空重来，代价大，先确认 -->
    <div v-if="rebuildConfirm" class="mask" @click.self="rebuildConfirm = false">
      <div class="sheet narrow" role="alertdialog" aria-labelledby="rebuild-confirm-title">
        <div class="sheet-head">
          <b id="rebuild-confirm-title">一键重构全部索引？</b>
        </div>
        <p class="sheet-note">
          会先清空当前知识库的向量集合，再把全部 {{ total }} 份文档（{{ humanBytes(bytes) }}）重新解析一遍。
          重建期间检索结果可能不完整；文档与原始文件不会被删除。
        </p>
        <div class="sheet-actions">
          <button ref="confirmCancelRef" class="btn ghost" @click="rebuildConfirm = false">取消</button>
          <button class="btn primary" @click="runRebuild(true)">一键重构</button>
        </div>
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
  padding: 0 28px;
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

/* 工具条：一张白卡，第一行分段 + 右上角重建入口与待重建提示，第二行搜索与筛选 */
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

/* ---------------------------------------------------- 重建索引（下拉按钮） */
/* 灰底同筛选框，不做实心蓝：这一屏的主操作是「导入」，重建是维护动作 */
.rebuild {
  /* 没有「N 份待重建」胶囊时，由它自己顶到卡片右上角 */
  margin-left: auto;
  position: relative;
  flex: none;
  display: inline-flex;
}

.rebuild-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 9px 0 12px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  color: var(--label);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis), transform var(--dur-micro) var(--ease-emphasis);
}

.rebuild-btn:hover:not(:disabled) {
  background: #ececf0;
}

.rebuild-btn:active:not(:disabled) {
  transform: scale(0.97);
}

/* 展开态：底色再压一档，跟弹出的菜单形成「按下去」的连续感 */
.rebuild-btn.is-open {
  background: #e6e6eb;
}

.rebuild-btn:disabled {
  color: var(--label-3);
  cursor: default;
}

.rebuild-btn .caret {
  color: var(--label-3);
  transition: transform var(--dur-base) var(--ease-move);
}

.rebuild-btn.is-open .caret {
  transform: rotate(180deg);
}

/* 重建进行中的转子：HIG 的 indeterminate spinner，转起来就代表「还在跑」 */
.spinner {
  width: 13px;
  height: 13px;
  flex: none;
  border: 1.6px solid rgba(0, 0, 0, 0.14);
  border-top-color: var(--system-blue);
  border-radius: 50%;
  animation: spawn-spin 700ms linear infinite;
}

@keyframes spawn-spin {
  to {
    transform: rotate(360deg);
  }
}

/* 菜单：Teleport 到 body 的浮层，右边缘贴按钮右边缘（transform 负责左移自身宽度） */
.rebuild-menu {
  position: fixed;
  z-index: 70;
  width: 300px;
  padding: 6px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.94);
  backdrop-filter: saturate(180%) blur(20px);
  box-shadow: 0 14px 36px rgba(0, 0, 0, 0.16), 0 0 0 0.5px rgba(0, 0, 0, 0.1);
  transform: translateX(-100%);
  transform-origin: top right;
  animation: menu-in 180ms var(--ease-move);
}

@keyframes menu-in {
  from {
    opacity: 0;
    transform: translateX(-100%) translateY(-4px) scale(0.96);
  }
}

/* 菜单项：上一行标题、下一行说清代价 —— 两档差的是几分钟还是几秒，得让人一眼看懂 */
.rebuild-menu .mi {
  display: grid;
  grid-template-columns: 26px minmax(0, 1fr);
  align-items: start;
  gap: 10px;
  width: 100%;
  padding: 8px 9px 9px;
  border-radius: 8px;
  text-align: left;
  color: var(--label);
  transition: background-color 160ms var(--ease-emphasis), color 160ms var(--ease-emphasis);
}

/* 高亮沿用系统菜单的做法：整块变蓝、文字转白 */
.rebuild-menu .mi:hover:not(:disabled),
.rebuild-menu .mi:focus {
  background: var(--system-blue);
  color: #fff;
  outline: none;
}

/* 不可用项（比如没有待重建文档时的「部分重建」）：压淡但保留可读，
   HIG 要求禁用态仍然看得清「为什么不能点」，所以不用灰到看不见 */
.rebuild-menu .mi:disabled {
  opacity: 0.55;
  cursor: default;
}

.mi-ico {
  display: grid;
  place-items: center;
  width: 26px;
  height: 26px;
  border-radius: 7px;
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
  transition: background-color 160ms var(--ease-emphasis), color 160ms var(--ease-emphasis);
}

.mi-ico.amber {
  background: rgba(255, 149, 0, 0.14);
  color: #b26a00;
}

.rebuild-menu .mi:hover:not(:disabled) .mi-ico,
.rebuild-menu .mi:focus .mi-ico {
  background: rgba(255, 255, 255, 0.22);
  color: #fff;
}

.mi-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.mi-text b {
  font-size: 13px;
  font-weight: 500;
  letter-spacing: -0.01em;
}

.mi-text em {
  font-style: normal;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--label-3);
}

.rebuild-menu .mi:hover:not(:disabled) .mi-text em,
.rebuild-menu .mi:focus .mi-text em {
  color: rgba(255, 255, 255, 0.78);
}

.menu-foot {
  margin-top: 4px;
  padding: 7px 9px 3px;
  border-top: 1px solid var(--line);
  font-size: 11px;
  line-height: 1.4;
  color: var(--label-3);
}

/* 窄屏让位给搜索框：按钮收成图标 + 箭头，功能不丢 */
@media (max-width: 980px) {
  .rebuild-btn .label {
    display: none;
  }

  .rebuild-btn {
    padding: 0 8px 0 10px;
  }
}

/* 列表卡：文件表 + 底部统计条合成一张白卡。
   卡片撑到主区最底，底边和左侧栏、右侧助手两张白卡落在同一条水平线上；
   底部两个圆角跟外壳一致（14px），与左右卡片的底角弧度对齐。 */
.list-card {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  border-radius: var(--radius-cards) var(--radius-cards) var(--radius-shell) var(--radius-shell);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
}

/* 文件表：白卡的上半部分，行多时只在卡内滚 */
.table {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
  padding: 4px 18px 4px;
}

.tbody {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  /* 全站默认隐藏滚动条外观，这里把列表的细滚动条留出来；标准属性在各家浏览器都能生效。
   滑块平时是透明的，滚动时（或鼠标移到列表上）才现身 */
  scrollbar-width: thin;
  scrollbar-color: transparent transparent;
}

.tbody.is-scrolling,
.tbody:hover {
  scrollbar-color: rgba(0, 0, 0, 0.28) transparent;
}

.tbody::-webkit-scrollbar {
  width: 10px !important;
  height: 10px !important;
  display: block !important;
}

.tbody::-webkit-scrollbar-track {
  background: transparent;
}

/* 去掉 Windows 原生的上下箭头按钮，只留一根细滑块 */
.tbody::-webkit-scrollbar-button {
  display: none !important;
  width: 0 !important;
  height: 0 !important;
}

/* 平时透明；滚动中或鼠标停在列表上才显示 */
.tbody::-webkit-scrollbar-thumb {
  background: transparent;
  border-radius: 4px;
  border: 2px solid transparent;
  background-clip: content-box;
  transition: background-color 260ms ease;
}

.tbody.is-scrolling::-webkit-scrollbar-thumb {
  background: rgba(0, 0, 0, 0.26);
  background-clip: content-box;
}

.tbody:hover::-webkit-scrollbar-thumb {
  background: rgba(0, 0, 0, 0.34);
  background-clip: content-box;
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
  /* 勾选 | 文件名 | 详情（表数/页数） | 类型 | 状态 | 操作 —— 各列位置固定，每行的详情竖着对齐 */
  grid-template-columns: 16px minmax(0, 1fr) 62px 46px 74px 84px;
  align-items: center;
  gap: 12px;
}

.thead {
  flex: none;
  position: sticky;
  top: 0;
  z-index: 3;
  height: 36px;
  padding: 0 10px;
  border-bottom: 1px solid var(--line);
  /* 吸顶时行内容不能从表头底下透出来 */
  background: var(--card-white);
  /* 字号、字距跟下面的内容完全一致，否则表头看起来会比内容缩进一两像素 */
  font-size: 11.5px;
  font-weight: 500;
  letter-spacing: 0;
  font-variant-numeric: tabular-nums;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
}

.trow {
  min-height: 48px;
  /* 不再用负外边距出血：行与表头必须同宽，否则各列起点会比表头偏 10px */
  margin: 0;
  padding: 6px 10px;
  border-radius: 12px;
  border-bottom: 1px solid var(--line);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.trow:hover {
  background: var(--apple-grey);
}

/* 当前在右侧查看分栏里打开的文档：整行淡蓝底 + 左侧一道系统蓝 */
.trow.is-viewing {
  background: var(--blue-soft);
  box-shadow: inset 3px 0 0 var(--system-blue);
}

.trow.is-viewing:hover {
  background: rgba(0, 113, 227, 0.11);
}

.trow:last-child {
  border-bottom: 0;
}

.c-name {
  min-width: 0;
  display: flex;
  align-items: center;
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

/* 详情（26 表 / 1 页）：单独一列，所有行竖直对齐，不再压在文件名下面 */
.c-meta {
  min-width: 0;
  font-size: 11.5px;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 有低置信度内容：用警示色标出来，扫列表就知道哪几份需要核对 */
.c-meta.is-low {
  color: var(--warn);
  font-weight: 600;
  cursor: help;
}

.c-type {
  font-size: 11.5px;
  font-weight: 500;
  letter-spacing: 0.04em;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
}

.c-act {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 2px;
}

/* 操作列表头跟着按钮一起右对齐，否则「操作」两个字与图标错开 */
.thead .c-act {
  justify-content: flex-end;
  text-align: right;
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

/* 底部条：卡内表尾，一条发丝线隔开，三段等宽网格让分页真正居中 */
.list-foot {
  flex: none;
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  align-items: center;
  column-gap: 16px;
  height: 42px;
  padding: 0 18px;
  border-top: 1px solid var(--line);
  background: var(--card-white);
  font-size: 12px;
  line-height: 20px;
  font-variant-numeric: tabular-nums;
  color: var(--label-2);
}

/* 左右两段文案与分页按钮统一 28px 行高，三者垂直居中在同一中线上 */
.list-foot > span {
  display: inline-flex;
  align-items: center;
  height: 28px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.list-foot > span:first-child {
  justify-self: start;
}

.pager {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

/* 翻页按钮统一 28×28 圆形：常态、当前页、不可用尺寸完全一致 */
.pg {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border-radius: var(--radius-buttons);
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  color: var(--label-2);
  transition: background-color var(--dur-micro) var(--ease-emphasis),
    color var(--dur-micro) var(--ease-emphasis), box-shadow var(--dur-micro) var(--ease-emphasis),
    transform var(--dur-micro) var(--ease-emphasis);
}

.pg:not(:disabled):hover {
  background: rgba(0, 0, 0, 0.05);
  color: var(--label);
}

.pg:not(:disabled):active {
  transform: scale(0.94);
}

.pg.is-on {
  background: #fff;
  color: var(--label);
  font-weight: 600;
  box-shadow: var(--shadow-1), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
}

.pg:disabled {
  opacity: 0.35;
  cursor: default;
}

/* 页码省略号：与圆形页码同高，不参与点击 */
.pg-gap {
  display: grid;
  place-items: center;
  width: 22px;
  height: 28px;
  font-size: 12px;
  color: var(--label-3, var(--label-2));
}

.foot-right {
  justify-self: end;
  gap: 6px;
}

/* 每页条数：看上去像一句说明文字，点开才是下拉，不抢分页控件的注意力 */
.foot-size {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 24px;
  padding: 0 6px;
  border-radius: 7px;
  color: var(--label-2);
  cursor: pointer;
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.foot-size:hover {
  background: rgba(0, 0, 0, 0.05);
}

.foot-size select {
  appearance: none;
  border: 0;
  padding: 0 14px 0 2px;
  background-color: transparent;
  /* 自绘小箭头，提示这里可以点开选条数 */
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='8' height='8' viewBox='0 0 8 8'%3E%3Cpath d='M1.5 3L4 5.5 6.5 3' stroke='%238E8E93' stroke-width='1.2' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 2px center;
  font: inherit;
  font-variant-numeric: tabular-nums;
  color: var(--label);
  font-weight: 500;
  cursor: pointer;
}

.foot-size select:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 1px;
  border-radius: 4px;
}

/* 窄屏（手机 / 小窗口）：一行放不下三段，收掉「共 N 条」和片段数，只留页码 + 每页条数 */
@media (max-width: 640px) {
  .list-foot {
    grid-template-columns: auto 1fr;
    column-gap: 10px;
    padding: 0 12px;
  }

  .list-foot > span:first-of-type {
    display: none;
  }

  .list-foot .pager {
    justify-self: start;
  }

  .list-foot .foot-chunks {
    display: none;
  }
}

/* 窄屏表格：列宽收紧、图标缩小，六个列仍然对齐 */
@media (max-width: 700px) {
  .thead,
  .trow {
    grid-template-columns: 14px minmax(0, 1fr) 46px 34px 58px 62px;
    gap: 7px;
  }

  .c-meta,
  .c-type {
    font-size: 10.5px;
  }

  .icon-btn.sm {
    width: 22px;
  }
}

/* 极窄（手机竖屏）：实在放不下 6 列，收掉「详情」「类型」，优先保住文件名 */
@media (max-width: 560px) {
  .thead,
  .trow {
    grid-template-columns: 14px minmax(0, 1fr) 58px 62px;
  }

  .thead .c-meta,
  .thead .c-type,
  .trow .c-meta,
  .trow .c-type {
    display: none;
  }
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
  grid-template-columns: minmax(0, 1fr) 62px 46px 74px;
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
  align-items: center;
  min-width: 0;
}

/* 与主列表一致：详情单独一列 */
.all-meta {
  min-width: 0;
  font-size: 11.5px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.all-meta.is-low {
  color: var(--warn);
  font-weight: 600;
  cursor: help;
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

/* 确认框里的说明：说清后果，不吓人也不含糊 */
.sheet-note {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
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
}

</style>
