<script setup>
/**
 * 数据浏览：左边一排数据源按钮，点哪个就列哪个里面的东西，可以逐条或整页同步进知识库。
 *
 * 和「数据源」页的分工：
 *   - 数据源页：配凭据、测连通（配置面）
 *   - 数据浏览页：看每个源里到底有什么、哪些还没进库、点一下把它同步进来（内容面）
 *
 * 列清单走 GET /integrations/browse/<id>，**只读**；同步才真的写知识库。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import BrandIcon from '../components/BrandIcon.vue'
import { notify } from '../store'
import { api, humanSize } from '../api'

const router = useRouter()

const sources = ref([])
const active = ref('')
const detail = ref(null)
const loading = ref(true)
const listError = ref('')
const limit = ref(50)
const busy = reactive({}) // { [id]: 'page' | itemId }
const result = ref(null)
// 说明气泡：默认收起，只留一个感叹号按钮
const tipOpen = ref(false)
// 邮件正文预览（null = 关着）
const preview = ref(null)

const current = computed(() => sources.value.find((row) => row.id === active.value) || {})

/**
 * 每个源一个极短名字。
 * 图标列只有 76px 宽，全名放不下，所以短名走这里、全名走 title 悬停。
 * 图标本身在 components/BrandIcon.vue 里按品牌画（品牌色 + 白色符号）。
 */
const SOURCE_LOOK = {
  feishu_docs: { short: '飞书' },
  wecom_drive: { short: '微盘' },
  dingtalk_drive: { short: '钉盘' },
  confluence: { short: 'Wiki' },
  git_repo: { short: 'Git' },
  email: { short: '邮件' },
  database: { short: '数据库' },
  rest: { short: '接口' },
}

function shortOf(id) {
  return (SOURCE_LOOK[id] || {}).short || id
}

const mode = computed(() => detail.value?.mode || current.value.mode || 'items')
const rows = computed(() => detail.value?.items || [])
const tableColumns = computed(() => detail.value?.columns || [])
const tableRows = computed(() => detail.value?.rows || [])

const configuredCount = computed(() => sources.value.filter((row) => row.configured).length)

async function loadSources() {
  loading.value = true
  try {
    const data = await api.get('/integrations/browse')
    sources.value = data.sources || []
    listError.value = ''
    if (!active.value && sources.value.length) {
      // 优先落在第一个已配好的源上，别让用户先看到一个红叉
      const first = sources.value.find((row) => row.configured) || sources.value[0]
      await pick(first.id)
      return
    }
    if (active.value) await loadItems()
  } catch (err) {
    listError.value = err.message || '读取数据源清单失败'
  } finally {
    loading.value = false
  }
}

// 每个源拉过的清单留在前端：切走再切回直接复用，不再请求（后端还有 90 秒缓存兜底）
const cache = reactive({})

async function pick(id, force = false) {
  if (active.value === id && detail.value && !force) return
  active.value = id
  // 未配置的源不发请求：后端一定会回 400，前端只会多出一条红条，
  // 而页面本身已经有「还没配好，先去数据源填一下」的空态了。
  // force（用户手动点刷新）时仍然放行，方便配好凭据后立刻验证。
  const target = sources.value.find((row) => row.id === id)
  if (!force && target && !target.configured) {
    detail.value = null
    result.value = ''
    listError.value = ''
    return
  }
  const hit = cache[id]
  if (!force && hit && hit.limit === limit.value) {
    // 有存货：立刻显示，不再等网络
    detail.value = hit.data
    result.value = ''
    listError.value = ''
    return
  }
  detail.value = null
  result.value = ''
  // 换源时把上一个源的报错清掉，否则红条会挂在页面上误导人
  listError.value = ''
  await loadItems(force)
}

/**
 * 静默刷新：``silent`` 时不切到 loading 态、也不清空当前清单。
 * 同步成功后要在后台对齐后端状态，但如果先把列表换成「正在读…」，
 * 用户会以为页面自己被跳走/清空了。
 */
async function loadItems(force = false, silent = false) {
  if (!active.value) return
  const id = active.value
  const source = sources.value.find((row) => row.id === id)
  // 未配置的源：只有用户显式点「刷新」才请求（那时要看到后端给的具体缺项），
  // 自动加载一律跳过，免得一进页面就挂着一条红条。
  if (!force && !silent && source && !source.configured) {
    detail.value = null
    return
  }
  const hit = cache[id]
  if (!force && hit && hit.limit === limit.value) {
    detail.value = hit.data
    return
  }
  if (!silent) loading.value = true
  try {
    const data = await api.get(
      `/integrations/browse/${id}?limit=${limit.value}&refresh=${force ? 1 : 0}`,
    )
    if (id === active.value) detail.value = data
    cache[id] = { limit: limit.value, data }
    listError.value = ''
  } catch (err) {
    if (!silent && id === active.value) detail.value = null
    if (!silent) listError.value = err.message || '读取清单失败'
  } finally {
    if (!silent) loading.value = false
  }
}

/** 单条同步：只把这一条取下来入库 */
async function syncOne(row) {
  if (busy[row.id]) return
  busy[row.id] = 'item'
  result.value = null
  try {
    const res = await api.post(`/integrations/${active.value}/sync_item`, { id: row.id })
    const done =
      res.status === 'ingested' || res.status || (res.applied && res.applied[0] && res.applied[0].status)
    result.value = {
      ok: Boolean(res.ok),
      text: res.ok ? `「${row.title}」已入库${done ? ` · ${done}` : ''}` : res.error || '同步失败',
    }
    if (res.ok) {
      notify(`已同步：${row.title}`)
      // 先把这一行本地标成已入库、解锁按钮，再在后台对齐后端清单：
      // 重拉清单要连一次 IMAP（2–4 秒），不该让用户盯着「同步中…」等它。
      row.status = 'synced'
      row.status_text = '已入库'
      if (detail.value && detail.value.pending) {
        detail.value.pending = Math.max(0, Number(detail.value.pending) - 1)
      }
      delete cache[active.value]
      loadItems(true, true).catch(() => {})
    }
  } catch (err) {
    result.value = { ok: false, text: err.message || '同步失败' }
  } finally {
    busy[row.id] = ''
  }
}

/** 点开一封邮件看正文。只读：后端用 BODY.PEEK 取，不改已读、不入库。 */
async function openPreview(row) {
  if (!row || active.value !== 'email') return
  preview.value = {
    uid: row.id,
    title: row.title,
    subject: row.title,
    from: row.kind,
    date: row.updated,
    body: '',
    loading: true,
    error: '',
  }
  try {
    const data = await api.get(`/integrations/email/message?uid=${encodeURIComponent(row.id)}`)
    preview.value = { ...data, loading: false, error: '' }
    if ((data.images || []).length) nextTick(armImgTimeout)
  } catch (err) {
    preview.value = { ...preview.value, loading: false, error: err.message || '读取这封邮件失败' }
  }
}

function closePreview() {
  preview.value = null
}

/** 正文里有发件方没渲染出来的占位（淘宝发票的「平台发票: null」就是这种），加一句解释免得误会。 */
const hasUnfilled = computed(() => {
  const body = (preview.value && preview.value.body) || ''
  return /\bnull\b|\bundefined\b/.test(body)
})

/** 链接只显示域名，长的一整串地址读者根本看不出是啥。 */
function hostOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

const URL_IN_BODY = /https?:\/\/[^\s<>"'）)】]+/g
const FILE_KINDS = ['PDF', 'JPG', 'JPEG', 'PNG', 'GIF', 'WEBP', 'ZIP', 'XLSX', 'XLS', 'DOCX', 'DOC', 'PPTX']

/** 链接说人话：.pdf 就显示「PDF 文件」，别把一长串签名地址糊在正文里。 */
function fileLabel(url) {
  const m = url.match(/\.([a-z0-9]{2,5})(?:[?#]|$)/i)
  const ext = m ? m[1].toUpperCase() : ''
  if (FILE_KINDS.includes(ext)) return `${ext} 文件`
  return '打开链接'
}

/** 把正文切成「普通文字 / 可点的链接」，渲染时链接只露出 PDF、图片这类标签。 */
const bodyParts = computed(() => {
  const body = (preview.value && preview.value.body) || ''
  const out = []
  const seen = new Set()
  let shown = 0
  let last = 0
  let m
  URL_IN_BODY.lastIndex = 0
  while ((m = URL_IN_BODY.exec(body)) !== null) {
    if (m.index > last) out.push({ text: body.slice(last, m.index) })
    // 同一封邮件里的营销跳转地址动辄出现十几次，按 host+path 归一，
    // 而且正文里最多露出 4 个胶囊，其余的全部省略，正文才干净
    let key = m[0]
    try {
      const u = new URL(m[0])
      key = u.host + u.pathname
    } catch {
      /* 不是完整地址就按原样去重 */
    }
    if (seen.has(key) || shown >= 4) {
      out.push({ text: '' })
    } else {
      seen.add(key)
      shown += 1
      out.push({ url: m[0], label: fileLabel(m[0]), key: m.index })
    }
    last = m.index + m[0].length
  }
  if (last < body.length) out.push({ text: body.slice(last) })
  return out
})

/** 营销邮件里混着的 1×1 打点图，加载完发现太小就把这一格撤掉，别留灰方块。 */
function onMailImgLoad(ev) {
  const img = ev && ev.target
  if (!img) return
  if (img.naturalWidth <= 3 || img.naturalHeight <= 3) {
    const cell = img.closest('a')
    if (cell) cell.style.display = 'none'
  }
}

function onMailImgError(ev) {
  const img = ev && ev.target
  const cell = img && img.closest('a')
  if (cell) {
    cell.classList.add('bw-img-dead')
    cell.title = '缩略图加载不出来，点开看原图'
  }
}

/**
 * 邮件图片挂在对方的 CDN 上，可能被网络策略一直挂着不响应（既不完成也不报错），
 * 那就把那一格换成「点开看原图」，总比留一排空灰框强。
 */
let imgTimer = 0
function armImgTimeout() {
  clearTimeout(imgTimer)
  imgTimer = setTimeout(() => {
    document.querySelectorAll('.bw-imgs img').forEach((im) => {
      if (im.complete && im.naturalWidth > 0) return
      const cell = im.closest('a')
      if (cell) {
        cell.classList.add('bw-img-dead')
        cell.title = '缩略图加载不出来，点开看原图'
      }
    })
  }, 4000)
}

onBeforeUnmount(() => clearTimeout(imgTimer))

async function syncFromPreview() {
  const uid = preview.value && preview.value.uid
  if (!uid) return
  const row = rows.value.find((item) => item.id === uid) || { id: uid, title: preview.value.subject }
  await syncOne(row)
  if (result.value && result.value.ok) closePreview()
}

/** 整页同步：按单次上限，走原来的批量链路（内容没变会自动跳过） */
async function syncPage() {
  if (!active.value || busy.page) return
  busy.page = 'page'
  result.value = null
  try {
    const res = await api.post(`/integrations/${active.value}/sync`, {
      dry_run: false,
      limit: limit.value,
    })
    result.value = { ok: true, text: summarize(res) }
    notify('同步完成')
    await loadItems(true)
    await loadSources()
  } catch (err) {
    result.value = { ok: false, text: err.message || '同步失败' }
  } finally {
    busy.page = ''
  }
}

/** 后端各源返回结构不同（内容源 / 邮件 / 数据库 / 接口），这里统一成一句话 */
function summarize(res) {
  if (!res) return '同步完成'
  if (typeof res.total === 'number' && typeof res.applied !== 'undefined') {
    const applied = (res.applied || []).length
    return `本批入库 ${applied} 份，跳过 ${res.skipped || 0} 份${res.failed && res.failed.length ? `，失败 ${res.failed.length} 份` : ''}（源端共 ${res.total} 份）`
  }
  if (typeof res.ingested === 'number') {
    return `扫描 ${res.scanned || 0} 封，入库 ${res.ingested} 封${res.failed && res.failed.length ? `，失败 ${res.failed.length} 封` : ''}`
  }
  if (typeof res.rows !== 'undefined' || typeof res.chunks !== 'undefined') {
    return `入库 ${res.written || res.ingested || 1} 条，切片 ${res.chunks || 0} 个`
  }
  return '同步完成'
}

function cell(value) {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function sizeText(row) {
  // 邮件列表只取了信封（不下正文），没有字数可显示，就别摆一个「—」占位
  if (active.value === 'email') return ''
  return row.size ? humanSize(row.size) : ''
}

onMounted(loadSources)
</script>

<template>
  <div class="browse">
    <div class="bw-body">
      <!-- 左侧：一列数据源图标 -->
      <aside class="bw-rail">
        <button
          v-for="src in sources"
          :key="src.id"
          class="bw-src"
          :class="{ active: src.id === active, off: !src.configured }"
          :title="src.configured ? `${src.name}${src.tracked ? ` · 已同步 ${src.tracked} 份` : ''}` : `${src.name}：${src.hint || '未配置'}`"
          @click="pick(src.id)"
        >
          <span class="bw-src-ico">
            <BrandIcon :id="src.id" :size="32" />
          </span>
          <span class="bw-src-label">{{ shortOf(src.id) }}</span>
          <i v-if="src.ok === false" class="bw-src-flag" />
        </button>

        <button class="bw-src bw-src-tool" title="去「系统设置 → 数据源」配凭据、测连通" @click="router.push('/system?tab=sources')">
          <span class="bw-src-ico bw-src-ico-tool"><Icon name="tune" :size="17" /></span>
          <span class="bw-src-label">配置</span>
        </button>
      </aside>

      <!-- 右侧：这个源里的内容。工具条也在卡片里，不再浮在页面顶上 -->
      <section class="bw-main">
        <div class="bw-main-head">
          <div class="bw-main-title">
            <b>{{ detail?.name || current.name || '—' }}</b>
            <span class="dim">{{ mode === 'table' ? '查询结果（每条记录一份文档）' : '内容清单' }}</span>
          </div>

          <div class="bw-main-tools">
            <span v-if="detail?.ok" class="bw-main-stat">
              <span v-if="mode === 'table'">共 {{ detail.total || 0 }} 行</span>
              <span v-else>共 {{ detail.total || 0 }} 条</span>
              <span class="bw-main-stat-dim">显示 {{ detail.shown || 0 }}</span>
            </span>
            <span v-if="detail?.pending" class="bw-todo">待入库 {{ detail.pending }}</span>

            <label class="bw-limit">
              <span>单次上限</span>
              <input v-model.number="limit" type="number" min="1" max="200" @change="loadItems(true)" />
            </label>
            <button class="bw-btn" :disabled="loading" @click="loadItems(true)">
              {{ loading ? '读取中…' : '刷新' }}
            </button>

            <!-- 说明收进一个感叹号：鼠标、触屏都点得开 -->
            <div class="bw-tip-wrap">
              <button
                class="bw-tip-btn"
                :class="{ on: tipOpen }"
                :aria-expanded="tipOpen"
                aria-label="使用说明"
                title="使用说明"
                @click="tipOpen = !tipOpen"
              >
                <span>!</span>
              </button>
              <!-- 点空白处也收起气泡（透明层压在气泡下方，不挡气泡本身） -->
              <div v-if="tipOpen" class="bw-tip-mask" @click="tipOpen = false" />
              <div v-if="tipOpen" class="bw-tip-pop">
                <b>怎么用</b>
                <ul>
                  <li>点左边图标选数据源，右边列出它里面的内容。</li>
                  <li>每行的「同步」只拉这一条；「同步本页」按上限批量拉，内容没变会自动跳过。</li>
                  <li>列表是只读的：看内容不写库，点同步才入库。</li>
                  <li>列表会缓存 90 秒，来回切换源不会重新拉；点「刷新」强制取最新。</li>
                  <li>凭据在「数据源」页配，现在 {{ configuredCount }} / {{ sources.length }} 个源已配置。</li>
                </ul>
              </div>
            </div>

            <button
              class="bw-btn primary"
              :disabled="!active || !!busy.page || !current.configured"
              @click="syncPage"
            >
              <span class="bw-label-wide">{{ busy.page ? '同步中…' : '同步本页' }}</span>
              <span class="bw-label-narrow">{{ busy.page ? '同步中…' : '同步' }}</span>
            </button>
          </div>
        </div>

        <div v-if="listError" class="bw-banner error">{{ listError }}</div>

        <p v-if="detail?.note" class="bw-note">{{ detail.note }}</p>

        <div v-if="!current.configured" class="bw-empty">
          <Icon name="alert" :size="16" />
          <span>{{ current.name }} 还没配好{{ current.hint ? `（${current.hint}）` : '' }}，先去「数据源」页填一下。</span>
          <button class="bw-link" @click="router.push('/system?tab=sources')">去配置</button>
        </div>

        <div v-else-if="loading" class="bw-empty">正在读 {{ current.name }} 的内容…</div>

        <div v-else-if="detail && !detail.ok" class="bw-banner error">{{ detail.error || '读取失败' }}</div>

        <div v-else-if="mode === 'table'" class="bw-table-wrap">
          <table v-if="tableRows.length" class="bw-table">
            <thead>
              <tr>
                <th v-for="col in tableColumns" :key="col">{{ col }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, i) in tableRows" :key="i">
                <td v-for="col in tableColumns" :key="col" :title="cell(row[col])">{{ cell(row[col]) }}</td>
              </tr>
            </tbody>
          </table>
          <div v-else class="bw-empty">查询没有返回数据</div>
        </div>

        <ul v-else-if="rows.length" class="bw-list">
          <li
            v-for="row in rows"
            :key="row.id"
            class="bw-row"
            :class="{ 'is-openable': active === 'email' }"
            :title="active === 'email' ? '点开看这封邮件的正文' : ''"
            @click="active === 'email' && openPreview(row)"
          >
            <span class="bw-badge" :class="row.status">{{ row.status_text }}</span>
            <div class="bw-row-main">
              <b class="bw-row-title" :title="row.title">{{ row.title }}</b>
              <em class="bw-row-sub">
                <span class="bw-row-time">{{ row.updated || '—' }}</span>
                <span v-if="row.kind" class="bw-row-kind" :title="row.kind">{{ row.kind }}</span>
                <span v-if="row.name" class="bw-row-kind" :title="row.name">{{ row.name }}</span>
                <span v-if="sizeText(row)">{{ sizeText(row) }}</span>
              </em>
            </div>
            <Icon v-if="active === 'email'" name="eye" :size="14" class="bw-row-eye" />
            <button
              class="bw-mini"
              :disabled="!row.syncable || !!busy[row.id] || !!busy.page"
              :title="row.syncable ? '把这一条同步进知识库' : '这个格式不进知识库'"
              @click.stop="syncOne(row)"
            >
              {{ busy[row.id] ? '同步中…' : row.status === 'synced' ? '重新同步' : '同步' }}
            </button>
          </li>
        </ul>

        <div v-else-if="detail" class="bw-empty">
          <span>{{ current.name }} 里没有可显示的内容{{ detail.total ? '（都超出显示上限了，调大单次上限）' : '' }}</span>
        </div>

        <div v-if="result" class="bw-result" :class="{ bad: !result.ok }">
          <Icon :name="result.ok ? 'check' : 'alert'" :size="14" />
          <span>{{ result.text }}</span>
        </div>
      </section>
    </div>

    <!-- 邮件正文预览：只读，点空白或关闭都能退出去 -->
    <div v-if="preview" class="bw-modal-mask" @click.self="closePreview">
      <div class="bw-modal">
        <header class="bw-modal-head">
          <div class="bw-modal-title">
            <b>{{ preview.subject || preview.title }}</b>
            <em>
              <span v-if="preview.from">{{ preview.from }}</span>
              <span v-if="preview.date">· {{ preview.date }}</span>
              <span v-if="preview.body_chars">· 正文 {{ preview.body_chars }} 字</span>
            </em>
          </div>
          <button class="bw-modal-close" title="关闭" @click="closePreview">
            <Icon name="close" :size="15" />
          </button>
        </header>

        <div class="bw-modal-body">
          <div v-if="preview.loading" class="bw-empty">正在取这封邮件…</div>
          <div v-else-if="preview.error" class="bw-banner error">{{ preview.error }}</div>
          <template v-else>
            <!-- 发票、验证码、下载按钮都是链接，放正文前面，一打开就能点 -->
            <div v-if="(preview.links || []).length" class="bw-links bw-links-top">
              <span class="bw-sec-title">这封邮件里的链接 {{ preview.links.length }} 个 · 点开在新窗口</span>
              <a
                v-for="link in preview.links"
                :key="link.url"
                class="bw-link"
                :href="link.url"
                target="_blank"
                rel="noreferrer"
                :title="link.url"
              >
                <Icon name="link" :size="13" />
                <b>{{ link.text }}</b>
                <em>{{ hostOf(link.url) }}</em>
              </a>
            </div>

            <div class="bw-mail-body"><template v-for="(part, i) in bodyParts" :key="i"><a
                  v-if="part.url"
                  class="bw-inline-link"
                  :href="part.url"
                  target="_blank"
                  rel="noreferrer"
                  :title="part.url"
                ><Icon name="doc" :size="11" />{{ part.label }}</a><span v-else>{{ part.text }}</span></template><span v-if="!bodyParts.length">（这封邮件没有可显示的纯文本正文，可能只有附件或纯 HTML）</span></div>
            <p v-if="preview.truncated" class="bw-note">正文太长，这里只显示前 8000 字；同步时全文入库。</p>

            <div v-if="(preview.images || []).length" class="bw-links">
              <span class="bw-sec-title">正文图片 {{ preview.images.length }} 张 · 点开看大图</span>
              <div class="bw-imgs">
                <a
                  v-for="(src, idx) in preview.images"
                  :key="src"
                  :href="src"
                  target="_blank"
                  rel="noreferrer"
                  :title="'第 ' + (idx + 1) + ' 张：' + src"
                  :data-i="'图 ' + (idx + 1)"
                >
                  <img
                    :src="src"
                    alt="邮件图片"
                    loading="lazy"
                    referrerpolicy="no-referrer"
                    @load="onMailImgLoad"
                    @error="onMailImgError"
                  />
                </a>
              </div>
            </div>

            <div v-if="(preview.attachments || []).length" class="bw-attach">
              <span>附件 {{ preview.attachments.length }} 个</span>
              <i v-for="att in preview.attachments" :key="att.name">{{ att.name }} · {{ humanSize(att.size) }}</i>
            </div>

            <p v-if="hasUnfilled" class="bw-note">
              正文里的 null / undefined 是发件方模板没填出来留下的占位，不是这里的读取失败；这封邮件真正的文件在上面的链接里。
            </p>
          </template>
        </div>

        <footer class="bw-modal-foot">
          <span class="dim">只读预览：不改已读、不入库</span>
          <button class="bw-btn" @click="closePreview">关闭</button>
          <button
            class="bw-btn primary"
            :disabled="preview.loading || !!busy[preview.uid]"
            @click="syncFromPreview"
          >
            {{ busy[preview.uid] ? '同步中…' : '同步这封' }}
          </button>
        </footer>
      </div>
    </div>
  </div>
</template>

<style scoped>
.browse {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 0;
  /* 不留内边距：图标列和内容卡直接顶到主区边缘，上下才和左右两栏的卡片齐平 */
  padding: 0;
}

/* 感叹号：说明都收在这里 */
.bw-tip-wrap {
  position: relative;
  display: flex;
}

.bw-tip-btn {
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1;
  transition: background-color var(--dur-micro) var(--ease-emphasis),
    color var(--dur-micro) var(--ease-emphasis), transform 160ms var(--ease-emphasis);
}

.bw-tip-btn:hover {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.bw-tip-btn:active {
  transform: scale(0.94);
}

.bw-tip-btn.on {
  background: var(--system-blue);
  color: #fff;
}

/* 气泡只动 transform，不做 opacity 起手：动画帧不推进的环境里也不会看不见 */
.bw-tip-mask {
  position: fixed;
  inset: 0;
  z-index: 29;
}

.bw-tip-pop {
  position: absolute;
  top: 38px;
  right: 0;
  z-index: 30;
  width: min(340px, calc(100vw - 40px));
  padding: 12px 14px 11px;
  border-radius: 12px;
  background: #fff;
  box-shadow: var(--shadow-2);
  animation: tip-in 220ms var(--ease-emphasis) backwards;
}

@keyframes tip-in {
  from {
    transform: translateY(-6px) scale(0.98);
  }
}

.bw-tip-pop b {
  display: block;
  margin-bottom: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--label);
}

.bw-tip-pop ul {
  margin: 0;
  padding-left: 15px;
  font-size: 11.5px;
  line-height: 1.75;
  color: var(--label-2);
}

.bw-limit {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--label-2);
}

/* 显式写 height:auto：别被全局 .field 那类输入框样式带成 30px 高 */
.bw-limit input {
  width: 66px;
  height: 30px;
  padding: 0 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line-2);
  background: #fff;
  font-size: 12.5px;
  color: var(--label);
  outline: none;
}

.bw-btn {
  height: 30px;
  padding: 0 13px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  color: var(--label);
  font-size: 12.5px;
  white-space: nowrap;
  transition: background-color var(--dur-micro) var(--ease-emphasis), transform 160ms var(--ease-emphasis);
}

.bw-btn:hover:not(:disabled) {
  background: #ececee;
}

.bw-btn:active:not(:disabled) {
  transform: scale(0.97);
}

.bw-btn.primary {
  background: var(--system-blue);
  color: #fff;
  font-weight: 500;
}

.bw-btn.primary:hover:not(:disabled) {
  background: var(--system-blue-hover);
}

.bw-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

/* 窄屏按钮换短文案，工具一行才放得下 */
.bw-label-narrow {
  display: none;
}

.dim {
  color: var(--label-3);
}

.bw-banner {
  flex: none;
  padding: 10px 14px;
  border-radius: var(--radius-cards);
  background: var(--apple-grey);
  font-size: 12.5px;
  color: var(--label-2);
}

.bw-banner.error {
  background: rgba(255, 59, 48, 0.08);
  color: var(--danger);
}

/* 左右两栏：左栏图标列定宽不伸缩，右栏吃掉剩下的高度自己滚 */
.bw-body {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: 14px;
}

/* 左栏：一列图标（76px），图标下面挂极短名字，全名走 title 悬停 */
.bw-rail {
  flex: none;
  width: 76px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
  padding: 10px 0 8px;
  border-radius: var(--radius-shell);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  overflow-y: auto;
}

.bw-src {
  position: relative;
  flex: none;
  width: 58px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 1px;
  padding: 6px 0 5px;
  border-radius: 11px;
  color: var(--label);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    transform 160ms var(--ease-emphasis);
}

.bw-src:hover {
  background: rgba(0, 0, 0, 0.045);
}

.bw-src:active {
  transform: scale(0.94);
}

.bw-src.active {
  background: rgba(0, 113, 227, 0.1);
}

/* 没配凭据的源：整块压暗，点进去右侧会明确说缺什么 */
.bw-src.off {
  opacity: 0.9;
}

/* 未配置的源：只压淡、不改色相，品牌色依旧认得出 */
.bw-src.off .bw-src-ico {
  opacity: 0.72;
  transition: opacity 160ms var(--ease-emphasis);
}

.bw-src.off:hover .bw-src-ico {
  opacity: 0.92;
}

.bw-src.off:hover {
  opacity: 1;
}

.bw-src-ico {
  height: 32px;
  width: 32px;
  display: grid;
  place-items: center;
  color: var(--label-2);
  transition: transform 160ms var(--ease-emphasis);
}

/* 图标跟着容器尺寸缩放：矮窗口把容器压小时不会被裁掉或压到文字上 */
.bw-src-ico :deep(svg) {
  width: 100%;
  height: 100%;
}

/* 「配置」不是品牌源，保持线性图标的小尺寸 */
.bw-src-ico-tool {
  height: 26px;
  width: 26px;
}

.bw-src:active .bw-src-ico {
  transform: scale(0.9);
}

.bw-src-label {
  max-width: 60px;
  font-size: 9.5px;
  line-height: 1.2;
  letter-spacing: 0.01em;
  color: var(--label-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.bw-src.active .bw-src-label {
  color: var(--system-blue);
  font-weight: 500;
}

/* 上次同步失败的小橙点，贴在图标右上角 */
.bw-src-flag {
  position: absolute;
  top: 6px;
  right: 12px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #ff9500;
  box-shadow: 0 0 0 1.5px var(--card-white);
}

/* 底部「配置」等于去数据源页。不钉死在底部：矮窗口里也要能被滚到 */
.bw-src-tool {
  margin-top: 8px;
  padding-top: 9px;
  border-top: 1px solid var(--line);
  border-radius: 0 0 11px 11px;
  color: var(--label-2);
}

.bw-link {
  padding: 0 2px;
  color: var(--system-blue);
  font-size: inherit;
  background: none;
}

.bw-link:hover {
  text-decoration: underline;
}

.bw-main {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px 18px 14px;
  border-radius: var(--radius-shell);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
}

.bw-main-head {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  /* 工具条并进卡片头：底部一条淡线把它和清单分开 */
  padding-bottom: 10px;
  border-bottom: 1px solid var(--line);
}

/* 上限 / 刷新 / 说明 / 同步本页：都在卡片头右侧 */
.bw-main-tools {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-left: auto;
}

.bw-main-title {
  display: flex;
  align-items: baseline;
  gap: 10px;
  font-size: 14px;
}

.bw-main-title b {
  font-weight: 600;
  letter-spacing: -0.01em;
}

.bw-main-title .dim {
  font-size: 11.5px;
}

.bw-main-stat {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.bw-main-stat-dim {
  color: var(--label-3);
  opacity: 0.75;
}

.bw-todo {
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(255, 149, 0, 0.12);
  color: #a86400;
}

.bw-note {
  flex: none;
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--label-3);
}

.bw-empty {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 22px 4px;
  font-size: 12.5px;
  color: var(--label-2);
}

/* 清单一整块自己滚，页头不动 */
.bw-list {
  flex: 1;
  min-height: 0;
  margin: 0;
  padding: 0;
  list-style: none;
  overflow-y: auto;
}

.bw-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 9px 8px;
  border-radius: var(--radius);
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.bw-row + .bw-row {
  box-shadow: inset 0 1px 0 var(--line);
}

.bw-row:hover {
  background: rgba(0, 0, 0, 0.025);
}

/* 邮件行可以点开看正文 */
.bw-row.is-openable {
  cursor: pointer;
}

.bw-row.is-openable:hover {
  background: rgba(0, 113, 227, 0.05);
}

.bw-row-eye {
  flex: none;
  color: var(--label-3);
  opacity: 0;
  transition: opacity var(--dur-micro) var(--ease-emphasis);
}

.bw-row.is-openable:hover .bw-row-eye {
  opacity: 1;
}

.bw-badge {
  flex: none;
  width: 62px;
  padding: 3px 0;
  border-radius: 999px 6px 6px 999px;
  text-align: center;
  font-size: 10.5px;
  background: var(--apple-grey);
  color: var(--label-2);
}

.bw-badge.synced {
  background: rgba(52, 199, 89, 0.12);
  color: var(--ok);
}

.bw-badge.new {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.bw-badge.changed {
  background: rgba(255, 149, 0, 0.14);
  color: #a86400;
}

.bw-badge.unsupported {
  background: rgba(0, 0, 0, 0.06);
  color: var(--label-3);
}

.bw-row-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.bw-row-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.bw-row-sub {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11.5px;
  font-style: normal;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
}

.bw-row-sub > span {
  overflow: hidden;
  text-overflow: ellipsis;
}

.bw-row-time {
  flex: none;
  font-size: 11.5px;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
}

.bw-row-kind {
  flex: 1;
  min-width: 0;
}

.bw-mini {
  flex: none;
  height: 26px;
  padding: 0 11px;
  border-radius: var(--radius-sm);
  background: var(--apple-grey);
  color: var(--label);
  font-size: 11.5px;
  transition: background-color var(--dur-micro) var(--ease-emphasis), transform 160ms var(--ease-emphasis);
}

.bw-mini:hover:not(:disabled) {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.bw-mini:active:not(:disabled) {
  transform: scale(0.96);
}

.bw-mini:disabled {
  opacity: 0.45;
  cursor: default;
}

.bw-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
  border-radius: var(--radius-cards);
  box-shadow: inset 0 0 0 1px var(--line);
}

.bw-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.bw-table th,
.bw-table td {
  padding: 8px 12px;
  text-align: left;
  white-space: nowrap;
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.bw-table th {
  position: sticky;
  top: 0;
  background: var(--apple-grey);
  font-weight: 500;
  color: var(--label-2);
  font-size: 11.5px;
}

.bw-table td {
  color: var(--label);
  border-top: 1px solid var(--line);
}

.bw-result {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  border-radius: var(--radius-cards);
  background: rgba(52, 199, 89, 0.1);
  color: #17683a;
  font-size: 12px;
  line-height: 1.5;
}

.bw-result.bad {
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
}

/* ---------------------------------------------------------- 邮件正文预览 */
.bw-modal-mask {
  position: fixed;
  inset: 0;
  z-index: 200;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgba(0, 0, 0, 0.28);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
}

/* 只动 transform：动画帧不推进的环境里也不会看不见 */
.bw-modal {
  width: min(720px, 100%);
  max-height: min(82vh, 760px);
  display: flex;
  flex-direction: column;
  border-radius: 14px;
  background: #fff;
  box-shadow: 0 30px 70px rgba(0, 0, 0, 0.24);
  overflow: hidden;
  animation: modal-in 240ms var(--ease-emphasis) backwards;
}

@keyframes modal-in {
  from {
    transform: translateY(10px) scale(0.985);
  }
}

.bw-modal-head {
  flex: none;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 16px 18px 12px;
  border-bottom: 1px solid var(--line);
}

.bw-modal-title {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.bw-modal-title b {
  font-size: 15px;
  font-weight: 600;
  line-height: 1.4;
  letter-spacing: -0.01em;
  color: var(--label);
  word-break: break-word;
}

.bw-modal-title em {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11.5px;
  font-style: normal;
  color: var(--label-3);
}

.bw-modal-close {
  flex: none;
  width: 28px;
  height: 28px;
  display: grid;
  place-items: center;
  border-radius: 8px;
  color: var(--label-2);
  background: var(--apple-grey);
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.bw-modal-close:hover {
  background: rgba(0, 0, 0, 0.09);
}

.bw-modal-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 14px 18px 16px;
}

.bw-mail-body {
  margin: 0;
  font-family: inherit;
  font-size: 13px;
  line-height: 1.75;
  color: var(--label);
  white-space: pre-wrap;
  word-break: break-word;
}

/* 正文里的地址不糊原文，换成「PDF 文件」这种小胶囊，点开就是原件 */
.bw-inline-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border-radius: 6px;
  background: rgba(0, 113, 227, 0.08);
  color: #0071e3;
  font-size: 12px;
  font-weight: 550;
  text-decoration: none;
  white-space: nowrap;
  vertical-align: baseline;
  transition: background-color 0.14s ease;
}

.bw-inline-link:hover {
  background: rgba(0, 113, 227, 0.16);
}

.bw-inline-link svg {
  flex: none;
}

.bw-attach {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
  font-size: 11.5px;
  color: var(--label-3);
}

/* 链接 / 图片区：邮件正文里最要紧的东西（发票、验证码、二维码） */
.bw-links {
  margin-top: 14px;
  padding-top: 11px;
  border-top: 1px solid var(--line);
  display: flex;
  flex-direction: column;
  gap: 7px;
}

/* 置顶的链接区：和正文之间也留一条分线，视觉上单独一块 */
.bw-links-top {
  margin-top: 0;
  padding-top: 0;
  padding-bottom: 12px;
  border-top: 0;
  border-bottom: 1px solid var(--line);
  margin-bottom: 12px;
}

.bw-sec-title {
  font-size: 11px;
  letter-spacing: 0.02em;
  color: var(--label-3);
}

.bw-link {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid var(--line);
  background: #fff;
  font-size: 12.5px;
  color: var(--label);
  text-decoration: none;
  transition: background 0.14s ease, border-color 0.14s ease;
}

.bw-link:hover {
  background: var(--apple-blue-soft, #eef4ff);
  border-color: rgba(0, 122, 255, 0.35);
}

.bw-link svg {
  flex: none;
  color: #007aff;
}

.bw-link b {
  font-weight: 550;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.bw-link em {
  margin-left: auto;
  flex: none;
  max-width: 42%;
  font-style: normal;
  font-size: 10.5px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.bw-imgs {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.bw-imgs a {
  display: block;
  width: 96px;
  height: 96px;
  border-radius: 8px;
  overflow: hidden;
  border: 1px solid var(--line);
  background: var(--apple-grey);
}

.bw-imgs img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

/* 缩略图挂掉（对方 CDN 不通）：缩成一排小标签，点开仍是原图，别占满一屏灰框 */
.bw-imgs a.bw-img-dead {
  width: auto;
  height: 26px;
  padding: 0 9px;
  border-radius: 6px;
  display: inline-flex;
  align-items: center;
  font-size: 10.5px;
  color: var(--label-2);
  background: var(--apple-grey);
  text-decoration: none;
}

.bw-imgs a.bw-img-dead img {
  display: none;
}

.bw-imgs a.bw-img-dead::after {
  content: attr(data-i);
}

.bw-attach i {
  padding: 3px 8px;
  border-radius: 6px;
  background: var(--apple-grey);
  font-style: normal;
  color: var(--label-2);
}

.bw-modal-foot {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 11px 18px;
  border-top: 1px solid var(--line);
  background: rgba(0, 0, 0, 0.012);
}

.bw-modal-foot .dim {
  margin-right: auto;
  font-size: 11px;
}

/* 窄屏（手机 / 平板竖屏）：图标列收窄、行内次要信息让位，保证标题能读全 */
@media (max-width: 760px) {
  /* 链接卡在窄屏放不下「文字 + 域名」两列：文字换行显示完整，域名让位 */
  .bw-link b {
    white-space: normal;
  }

  .bw-link em {
    display: none;
  }
  .browse {
    padding: 0;
    gap: 0;
  }

  /* 卡片头在手机上一行放不下：标题占一行，工具条另一行可横向滑动 */
  .bw-main-head {
    flex-wrap: wrap;
    gap: 8px;
    padding-bottom: 8px;
  }

  .bw-main-title {
    width: 100%;
    min-width: 0;
    overflow: hidden;
    white-space: nowrap;
  }

  .bw-main-title .dim,
  .bw-main-stat,
  .bw-limit,
  .bw-todo {
    display: none;
  }

  .bw-label-wide {
    display: none;
  }

  .bw-label-narrow {
    display: inline;
  }

  .bw-main-tools {
    width: 100%;
    flex-wrap: nowrap;
    gap: 6px;
    margin-left: 0;
    overflow-x: auto;
    overflow-y: hidden;
    padding-bottom: 2px;
    scrollbar-width: none;
  }

  .bw-main-tools::-webkit-scrollbar {
    display: none;
  }

  /* 气泡在窄屏改成贴屏幕两侧，别被工具行的右对齐挤出去 */
  .bw-tip-pop {
    position: fixed;
    left: 12px;
    right: 12px;
    top: 88px;
    width: auto;
  }

  .bw-todo {
    white-space: nowrap;
  }

  .bw-rail {
    width: 64px;
  }

  .bw-src {
    width: 50px;
  }

  .bw-row {
    gap: 8px;
    padding: 8px 4px;
  }

  .bw-badge {
    width: 50px;
    border-radius: 999px;
    font-size: 9.5px;
  }

  .bw-row-kind {
    display: none;
  }

  .bw-main {
    padding: 12px 12px 10px;
  }
}

/* 矮窗口（笔记本半屏、浏览器被压扁）时把图标列再压紧一点，
   否则 8 个源 + 配置会超出可视高度，得滚动才看得到最后几个 */
@media (max-height: 780px) {
  .bw-rail {
    gap: 1px;
    padding: 8px 0 6px;
  }

  .bw-src {
    padding: 4px 0 3px;
  }

  .bw-src-ico {
    height: 30px;
    width: 30px;
  }

  .bw-src-label {
    font-size: 9px;
  }

  .bw-src-tool {
    margin-top: 5px;
    padding-top: 6px;
  }
}
</style>