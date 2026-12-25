<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { closeViewer, notify, reloadDocs, state } from '../store'

/**
 * 文档查看分栏：点文件列表里的文件名 / 眼睛后出现在主区右半边，
 * 与「页面1（文件列表）」平分主区，右侧仍保留 AI 助手。
 * 正文按解析块渲染，显式开启文字选中，整段选中可直接 Ctrl/⌘+C 复制，
 * 顶部的「复制全文」则一次复制整篇。
 */

/** 展开 / 收起状态；收起动画期间保留最后一份文档的内容，等面板宽度滑到 0 再隐藏 */
const open = computed(() => !!state.viewerDoc)
const doc = ref(state.viewerDoc)
const loading = ref(false)
const error = ref('')
const data = ref(null)
const copied = ref(false)
const copyLocalBusy = ref(false)
const copiedLocal = ref(false)
const downloading = ref(false)
const bodyEl = ref(null)
let requestSeq = 0
let copiedTimer = 0
let copyLocalTimer = 0

const KIND_LABEL = { text: '文本', pdf: 'PDF', word: 'Word', sheet: '表格', image: '图片' }

const kind = computed(() => data.value?.kind || doc.value?.type || 'text')
const kindLabel = computed(() => KIND_LABEL[kind.value] || '文档')
const plainText = computed(() => data.value?.text || '')
const blocks = computed(() => data.value?.blocks || [])
const imageSrc = computed(() => data.value?.image || '')
const isRemote = computed(() => Boolean(doc.value?.remote || data.value?.document?.remote))
const remoteInfo = computed(() => doc.value?.remote || data.value?.document?.remote || null)

const meta = computed(() => {
  const info = data.value?.document || doc.value || {}
  const bits = []
  const remote = info.remote || doc.value?.remote
  if (remote) bits.push(`来自 ${remote.host_name || remote.host || '远程电脑'}`)
  bits.push(kindLabel.value)
  const size = info.size || humanBytes(info.size_bytes)
  if (size) bits.push(size)
  if (info.chunks) bits.push(`${info.chunks} 个片段`)
  if (info.indexed_at) bits.push(`索引于 ${info.indexed_at}`)
  return bits.filter(Boolean)
})

function humanBytes(n) {
  if (!n) return ''
  const units = ['B', 'KB', 'MB', 'GB']
  let value = n
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i += 1
  }
  return `${value >= 1000 || i === 0 ? Math.round(value) : value.toFixed(1)} ${units[i]}`
}

/** PDF 按页分组，其余文档合成一组；页与页之间插一条小分隔。
 *  同一张原图可能被多个 OCR 块共用，只在第一次出现的位置展示缩略图，
 *  否则一段扫描文字下面挂三五张一样的图。 */
const groups = computed(() => {
  const list = blocks.value
  if (!list.length) return []
  const seenImage = new Set()
  const annotate = (block) => {
    if (!block.image_id) return block
    const first = !seenImage.has(block.image_id)
    seenImage.add(block.image_id)
    return first ? { ...block, showImage: true } : block
  }

  if (!list.some((block) => block.page > 0)) {
    return [{ page: 0, blocks: list.map(annotate) }]
  }
  const out = []
  for (const block of list.map(annotate)) {
    const last = out[out.length - 1]
    if (last && last.page === block.page) last.blocks.push(block)
    else out.push({ page: block.page, blocks: [block] })
  }
  return out
})

/** 位置说明：表格在第几页第几张、Excel 哪个工作表第几行。
 *  只写「有信息量」的定位，普通段落不挂这些标签。 */
function blockNote(block) {
  const bits = []
  if (block.table_index) {
    const size = block.table_rows && block.table_cols ? `（${block.table_rows}×${block.table_cols}）` : ''
    bits.push(`第 ${block.page || 1} 页 · 表 ${block.table_index}${size}`)
  } else if (block.table_rows && block.table_cols && !block.sheet) {
    // 没有页码的表格（Markdown / Word）：至少把结构尺寸说清楚
    bits.push(`表格 ${block.table_rows}×${block.table_cols}`)
  }
  if (block.sheet) {
    let range = ''
    if (block.row_start) {
      range = block.row_end && block.row_end !== block.row_start
        ? ` · 第 ${block.row_start}–${block.row_end} 行`
        : ` · 第 ${block.row_start} 行`
    }
    bits.push(`工作表「${block.sheet}」${range}`)
  }
  return bits.join(' · ')
}

/** 低置信度：机器自己也不确定的地方，必须显式标出来，不能混在正文里当正常内容 */
function lowLabel(block) {
  const score = Number(block.ocr_score)
  return score > 0 ? `低置信度 ${Math.round(score * 100)}%` : '低置信度'
}

function blockClass(block) {
  const level = Number(block.heading_level || 0)
  return {
    'is-h1': level === 1,
    'is-h2': level === 2,
    'is-sub': level >= 3,
    'is-table': block.modality === 'table',
    'is-low': Boolean(block.low_confidence),
  }
}

/** OCR 原图：按 image_id 取一次，存成 data URL 直接当 img src */
const images = ref({})
const preview = ref('')

async function loadImages(list, docId) {
  images.value = {}
  const ids = [...new Set(list.filter((b) => b.image_id).map((b) => b.image_id))]
  for (const id of ids.slice(0, 24)) {
    try {
      const res = await api.get(`/documents/${encodeURIComponent(docId)}/image/${encodeURIComponent(id)}`)
      if (res && res.image) images.value = { ...images.value, [id]: res.image }
    } catch {
      // 原图缺失不影响阅读识别文本：少一张图比整篇打不开好
    }
  }
}

async function load() {
  const current = doc.value
  if (!current) return
  const seq = ++requestSeq
  loading.value = true
  error.value = ''
  data.value = null
  copied.value = false
  copiedLocal.value = false
  copyLocalBusy.value = false
  try {
    const remote = current.remote
    const res = remote
      ? await api.get(
          `/remote/hosts/${encodeURIComponent(remote.host_id)}/content?path=${encodeURIComponent(remote.path)}`,
        )
      : await api.get(`/documents/${encodeURIComponent(current.id)}/content`)
    if (seq !== requestSeq) return
    data.value = res
    preview.value = ''
    // 远程文档的原图在对方电脑上，本机接口取不到，跳过提示即可；
    // 图片类文档本身已经把原图铺在上面了，不用再挂缩略图
    if (
      !remote
      && res.kind !== 'image'
      && Array.isArray(res.blocks)
      && res.blocks.some((b) => b.image_id)
    ) {
      loadImages(res.blocks, current.id)
    }
    await nextTick()
    if (bodyEl.value) bodyEl.value.scrollTop = 0
  } catch (err) {
    if (seq === requestSeq) error.value = err.message || String(err)
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

watch(
  () => state.viewerDoc,
  (next) => {
    if (!next) return
    doc.value = next
    load()
  },
  { immediate: true },
)

function fallbackCopy(text) {
  const area = document.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', '')
  area.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0'
  document.body.appendChild(area)
  area.select()
  let ok = false
  try {
    ok = document.execCommand('copy')
  } catch (err) {
    ok = false
  }
  document.body.removeChild(area)
  return ok
}

async function copyAll() {
  const text = plainText.value
  if (!text) {
    notify('这份文档没有可复制的文本')
    return
  }
  let ok = false
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
      ok = true
    }
  } catch (err) {
    ok = false
  }
  if (!ok) ok = fallbackCopy(text)
  if (!ok) {
    notify('复制失败，请直接在正文里选中文字复制')
    return
  }
  copied.value = true
  clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => (copied.value = false), 1800)
  notify(`已复制《${doc.value?.name || '文档'}》全文`)
}

/** 把当前远程文档复制进本机当前知识库（只读远端，不改对方文件） */
async function copyToLocal() {
  const remote = remoteInfo.value
  if (!remote || copyLocalBusy.value) return
  copyLocalBusy.value = true
  try {
    const res = await api.post(`/remote/hosts/${encodeURIComponent(remote.host_id)}/copy`, {
      path: remote.path,
    })
    await reloadDocs()
    copiedLocal.value = true
    clearTimeout(copyLocalTimer)
    copyLocalTimer = setTimeout(() => (copiedLocal.value = false), 2200)
    notify(
      res.status === 'skipped'
        ? `本机知识库已有相同文档《${res.name}》`
        : `已复制到本机知识库：《${res.name}》`,
    )
  } catch (err) {
    notify(err.message || '复制到本机失败')
  } finally {
    copyLocalBusy.value = false
  }
}

/** 下载原始文件：拿到的是上传时的原始格式（PDF/Word/Excel…），不是解析后的文本 */
async function downloadOriginal() {
  const target = data.value?.document || doc.value
  const id = target?.id || doc.value?.id
  if (!id || downloading.value) return
  downloading.value = true
  try {
    await api.downloadDocument(
      id,
      target?.name || doc.value?.name || '',
      target?.kb_id || doc.value?.kb_id || '',
    )
    notify(`已开始下载《${target?.name || doc.value?.name || '文档'}》`)
  } catch (err) {
    notify(err.message || '下载失败')
  } finally {
    downloading.value = false
  }
}

function onKeydown(event) {
  if (event.key !== 'Escape' || !open.value) return
  closeViewer()
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  clearTimeout(copiedTimer)
  clearTimeout(copyLocalTimer)
})
</script>

<template>
  <aside
    class="viewer"
    :class="{ 'is-open': open }"
    role="region"
    :aria-label="doc ? `查看文档：${doc.name}` : '文档查看'"
    :aria-hidden="!open"
    :inert="!open"
  >
    <template v-if="doc">
      <header class="v-head">
      <div class="v-title-row">
        <span v-if="isRemote" class="v-badge is-remote">
          <Icon name="remote" :size="11" />
          <span>远程只读</span>
        </span>
        <span class="v-badge">{{ kindLabel }}</span>
        <h2 class="v-name" :title="doc.name">{{ doc.name }}</h2>
        <button class="icon-btn v-close" type="button" title="关闭查看（Esc）" aria-label="关闭文档查看" @click="closeViewer">
          <Icon name="close" :size="15" />
        </button>
      </div>
      <div class="v-meta-row">
        <div class="v-meta">
          <template v-for="(item, index) in meta" :key="item">
            <i v-if="index" class="sep" />
            <span>{{ item }}</span>
          </template>
        </div>
        <div class="v-actions">
          <button
            v-if="isRemote"
            class="v-copy v-copy-remote"
            :class="{ 'is-done': copiedLocal }"
            type="button"
            :disabled="copyLocalBusy"
            title="把这份远程文档复制到本机知识库，不会修改对方电脑上的文件"
            @click="copyToLocal"
          >
            <Icon :name="copiedLocal ? 'check' : 'copy'" :size="13" />
            <span>{{ copyLocalBusy ? '复制中…' : copiedLocal ? '已复制到本机' : '复制到本机' }}</span>
          </button>
          <button
            v-if="!isRemote"
            class="v-copy"
            type="button"
            :disabled="downloading || loading || !doc.id"
            title="下载上传时的原始文件（PDF / Word / Excel 等）"
            @click="downloadOriginal"
          >
            <Icon name="download" :size="13" />
            <span>{{ downloading ? '准备中…' : '下载原文' }}</span>
          </button>
          <button
            class="v-copy"
            :class="{ 'is-done': copied }"
            type="button"
            :disabled="loading || !plainText"
            :title="plainText ? '复制整篇文档文字' : '这份文档没有可复制的文本'"
            @click="copyAll"
          >
            <Icon :name="copied ? 'check' : 'copy'" :size="13" />
            <span>{{ copied ? '已复制' : '复制全文' }}</span>
          </button>
        </div>
      </div>
    </header>

    <div ref="bodyEl" class="v-body">
      <!-- 加载骨架 -->
      <div v-if="loading" class="v-skeleton" aria-live="polite" aria-label="正在读取文档">
        <i v-for="n in 7" :key="n" :style="{ width: n % 3 === 1 ? '92%' : n % 3 === 2 ? '100%' : '76%' }" />
      </div>

      <!-- 读取失败 -->
      <div v-else-if="error" class="v-state">
        <span class="v-state-ico"><Icon name="alert" :size="18" /></span>
        <b>文档读取失败</b>
        <p>{{ error }}</p>
        <button class="btn" type="button" @click="load">
          <Icon name="refresh" :size="14" />
          <span>重新加载</span>
        </button>
      </div>

      <template v-else-if="data">
        <div v-if="isRemote" class="v-remote-note">
          <Icon name="lock" :size="13" />
          <span>
            只读文档，来自「{{ remoteInfo?.host_name || '远程电脑' }}」；不能修改或删除对方电脑上的文件，可在正文里选中复制，或点「复制到本机」保存到本机知识库。
          </span>
        </div>
        <div v-if="data.truncated" class="v-notice">文档较长，这里只展示前 40 万字；「复制全文」复制的也是已加载部分。</div>

        <figure v-if="imageSrc" class="v-image">
          <img :src="imageSrc" :alt="doc.name" />
        </figure>

        <div v-if="groups.length" class="v-doc">
          <section v-for="(group, gi) in groups" :key="gi" class="v-group">
            <div v-if="group.page" class="v-page"><span>第 {{ group.page }} 页</span></div>
            <template v-for="(block, bi) in group.blocks" :key="bi">
              <!-- 定位 + 不确定标记：先说清「这段来自哪」，再给正文 -->
              <div v-if="blockNote(block) || block.low_confidence" class="v-marks">
                <span v-if="blockNote(block)" class="v-loc">{{ blockNote(block) }}</span>
                <span
                  v-if="block.low_confidence"
                  class="v-low"
                  :title="block.confidence_reason || '机器无法确定这段内容，建议对照原文核对'"
                >
                  {{ lowLabel(block) }}
                </span>
              </div>

              <!-- OCR 原图：识别文本旁边就能对照原图 -->
              <figure v-if="block.showImage && images[block.image_id] && kind !== 'image'" class="v-src">
                <img
                  :src="images[block.image_id]"
                  alt="识别原图"
                  loading="lazy"
                  @click="preview = images[block.image_id]"
                />
                <figcaption>识别原图 · 点击查看大图</figcaption>
              </figure>

              <h3 v-if="block.heading_level === 1" class="v-block" :class="blockClass(block)">{{ block.text }}</h3>
              <h4 v-else-if="block.heading_level === 2" class="v-block" :class="blockClass(block)">{{ block.text }}</h4>
              <div v-else-if="block.modality === 'table'" class="v-block" :class="blockClass(block)">{{ block.text }}</div>
              <p v-else class="v-block" :class="blockClass(block)">{{ block.text }}</p>
            </template>
          </section>
        </div>

        <div v-else-if="!imageSrc" class="v-state">
          <span class="v-state-ico"><Icon name="doc" :size="18" /></span>
          <b>这份文档没有可展示的文本内容</b>
          <p>可能是纯扫描件或解析结果为空，换一份文档试试。</p>
        </div>
      </template>
    </div>

    <footer class="v-foot">
      <span class="v-hint">
        {{ isRemote ? '远程只读 · 正文可选中复制，或复制到本机知识库' : '正文可直接选中文字，Ctrl / ⌘ + C 复制' }}
      </span>
    </footer>

    <!-- 原图大图：点缩略图进来，点任意处退出 -->
    <div v-if="preview" class="v-lightbox" role="dialog" aria-label="识别原图" @click="preview = ''">
      <img :src="preview" alt="识别原图" />
      <button class="v-lightbox-close" type="button" @click.stop="preview = ''">关闭</button>
    </div>
    </template>
  </aside>
</template>

<style scoped>
.viewer {
  /* 与助手面板同一档对比度：正文强调 4.5:1 以上的可读性 */
  --label-2: #525255;
  --label-3: #666669;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-radius: var(--radius-shell);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  overflow: hidden;
}

.v-head {
  flex: none;
  padding: 16px 16px 12px 20px;
  border-bottom: 1px solid var(--sep);
}

.v-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.v-badge {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 8px;
  border-radius: 6px;
  background: var(--apple-grey);
  color: var(--label-2);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.02em;
}

.v-badge.is-remote {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.v-name {
  flex: 1;
  min-width: 0;
  margin: 0;
  font-size: 15.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.v-close {
  flex: none;
  margin-left: 2px;
}

.v-meta-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-top: 8px;
}

.v-meta {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 8px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--label-3);
}

.v-meta .sep {
  width: 1px;
  height: 9px;
  background: var(--line-2);
}

.v-actions {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 6px;
}

.v-copy {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 11px;
  border: 0;
  border-radius: var(--radius-buttons);
  background: rgba(0, 113, 227, 0.09);
  color: var(--system-blue);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  transition: background-color var(--dur-micro) var(--ease-emphasis),
    color var(--dur-micro) var(--ease-emphasis), transform var(--dur-micro) var(--ease-emphasis);
}

.v-copy:hover:not(:disabled) {
  background: rgba(0, 113, 227, 0.15);
}

.v-copy:active:not(:disabled) {
  transform: scale(0.96);
}

.v-copy:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.v-copy.is-done {
  background: rgba(52, 199, 89, 0.14);
  color: #1b7f45;
}

.v-copy-remote {
  background: rgba(52, 199, 89, 0.13);
  color: #1b7f45;
}

.v-copy-remote:hover:not(:disabled) {
  background: rgba(52, 199, 89, 0.22);
}

.v-copy-remote.is-done {
  background: rgba(52, 199, 89, 0.22);
  color: #146c38;
}

.v-remote-note {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-bottom: 14px;
  padding: 9px 12px;
  border-radius: 10px;
  background: rgba(0, 113, 227, 0.07);
  color: #235684;
  font-size: 12px;
  line-height: 1.55;
  user-select: none;
  -webkit-user-select: none;
}

.v-remote-note svg {
  flex: none;
  margin-top: 1px;
}

.v-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
  padding: 16px 12px 24px 20px;
  scroll-behavior: smooth;
  /* 文档正文必须可选中、可复制 */
  user-select: text;
  -webkit-user-select: text;
  cursor: text;
  /* 全局隐藏了滚动条，查看文档这一栏要单独显示，方便感知长文位置 */
  scrollbar-width: auto;
  scrollbar-gutter: stable;
  -ms-overflow-style: auto;
}

/* 覆盖全局的 scrollbar 隐藏规则，做出 macOS 风格的细圆条 */
.v-body::-webkit-scrollbar {
  display: block !important;
  width: 10px !important;
  height: 10px !important;
}

.v-body::-webkit-scrollbar-track {
  background: transparent;
}

.v-body::-webkit-scrollbar-thumb {
  border: 2px solid transparent;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.28);
  background-clip: padding-box;
}

.v-body::-webkit-scrollbar-thumb:hover {
  background: rgba(0, 0, 0, 0.46);
  background-clip: padding-box;
}

.v-body ::selection {
  background: rgba(0, 113, 227, 0.22);
}

.v-doc {
  user-select: text;
  -webkit-user-select: text;
}

.v-group + .v-group {
  margin-top: 4px;
}

.v-page {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 16px 0 10px;
  user-select: none;
  -webkit-user-select: none;
}

.v-page:first-child {
  margin-top: 0;
}

.v-page::after {
  content: "";
  flex: 1;
  height: 1px;
  background: var(--sep);
}

.v-page span {
  flex: none;
  font-size: 11px;
  font-weight: 500;
  letter-spacing: 0.02em;
  color: var(--label-3);
}

.v-block {
  margin: 0 0 12px;
  font-size: 14px;
  line-height: 1.78;
  color: var(--label);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  user-select: text;
  -webkit-user-select: text;
}

.v-block:last-child {
  margin-bottom: 0;
}

.v-block.is-h1 {
  margin: 2px 0 12px;
  font-size: 19px;
  font-weight: 600;
  line-height: 1.35;
  letter-spacing: -0.015em;
}

.v-block.is-h2 {
  margin: 18px 0 8px;
  font-size: 16px;
  font-weight: 600;
  line-height: 1.4;
  letter-spacing: -0.01em;
}

.v-block.is-sub {
  margin: 14px 0 6px;
  font-size: 14px;
  font-weight: 600;
}

.v-block.is-table {
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--fill);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.65;
  white-space: pre;
  overflow-x: auto;
  user-select: text;
  -webkit-user-select: text;
  scrollbar-width: auto;
  -ms-overflow-style: auto;
}

.v-block.is-table::-webkit-scrollbar {
  display: block !important;
  width: 0 !important;
  height: 8px !important;
}

.v-block.is-table::-webkit-scrollbar-thumb {
  border: 2px solid transparent;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.2);
  background-clip: padding-box;
}

.v-image {
  margin: 0 0 16px;
}

/* 定位与低置信度：一行小标签，压在块的上面，不打断正文节奏 */
.v-marks {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin: 12px 0 -2px;
}

.v-loc {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 5px;
  background: var(--fill);
  color: var(--label-3);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.01em;
  font-variant-numeric: tabular-nums;
}

.v-low {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 7px;
  border-radius: 5px;
  background: var(--warn-bg);
  color: var(--warn);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.01em;
  font-variant-numeric: tabular-nums;
  cursor: help;
}

/* 被标记为低置信度的正文左侧压一道细线：扫读时一眼能看出哪段不确定 */
.v-block.is-low {
  padding-left: 10px;
  box-shadow: inset 2px 0 0 rgba(255, 149, 0, 0.55);
}

/* OCR 原图缩略图：识别文本旁边留一份原图，随时对照 */
.v-src {
  margin: 10px 0 4px;
}

.v-src img {
  display: block;
  max-width: 100%;
  max-height: 220px;
  width: auto;
  border-radius: 10px;
  border: 1px solid var(--sep);
  background: var(--card-white);
  cursor: zoom-in;
  object-fit: contain;
}

.v-src figcaption {
  margin-top: 5px;
  color: var(--label-3);
  font-size: 10.5px;
  letter-spacing: 0.01em;
}

.v-lightbox {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 32px;
  background: rgba(0, 0, 0, 0.72);
  backdrop-filter: blur(6px);
  cursor: zoom-out;
}

.v-lightbox img {
  max-width: 100%;
  max-height: calc(100vh - 96px);
  border-radius: 12px;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.4);
  background: #fff;
}

.v-lightbox-close {
  position: absolute;
  top: 18px;
  right: 22px;
  height: 30px;
  padding: 0 14px;
  border: 0;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.16);
  color: #fff;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}

.v-lightbox-close:hover {
  background: rgba(255, 255, 255, 0.26);
}

.v-image img {
  display: block;
  max-width: 100%;
  height: auto;
  border-radius: 10px;
  box-shadow: var(--shadow-1);
}

.v-notice {
  margin-bottom: 14px;
  padding: 8px 12px;
  border-radius: 10px;
  background: rgba(255, 149, 0, 0.1);
  color: #8a5200;
  font-size: 12px;
  line-height: 1.55;
  user-select: none;
}

/* 骨架与状态 */
.v-skeleton {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding-top: 2px;
  user-select: none;
}

.v-skeleton i {
  display: block;
  height: 12px;
  border-radius: 6px;
  background: linear-gradient(90deg, #f1f1f4 25%, #e7e7ec 37%, #f1f1f4 63%);
  background-size: 400% 100%;
  animation: v-shimmer 1.3s ease infinite;
}

.v-skeleton i:first-child {
  height: 20px;
  border-radius: 7px;
}

@keyframes v-shimmer {
  0% {
    background-position: 100% 0;
  }
  100% {
    background-position: -100% 0;
  }
}

.v-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 40px 16px;
  text-align: center;
  user-select: none;
}

.v-state-ico {
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  margin-bottom: 4px;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
}

.v-state b {
  font-size: 14px;
  font-weight: 600;
  color: var(--label);
}

.v-state p {
  margin: 0 0 10px;
  max-width: 280px;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--label-2);
}

.v-foot {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  height: 34px;
  padding: 0 16px;
  border-top: 1px solid var(--sep);
  user-select: none;
}

.v-hint {
  font-size: 11px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 宽屏下内容按最小宽度排版：展开/收起时像拉帘一样露出，不在中途反复重排段落 */
@media (min-width: 1320px) {
  .viewer > * {
    min-width: 360px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .v-skeleton i {
    animation: none;
  }
}
</style>