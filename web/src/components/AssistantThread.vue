<script setup>
import { computed, ref } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { notify, openViewer } from '../store'

/* 对话线程：问答 / 技能 / Agent / 工作流 四个界面共用同一套气泡、来源、轨迹与操作，
   历史回看时传 :actions="false" 关掉复制 / 重试，避免只读页面出现可点操作。 */
const props = defineProps({
  messages: { type: Array, default: () => [] },
  sending: { type: Boolean, default: false },
  thinkingText: { type: String, default: '正在检索并作答…' },
  actions: { type: Boolean, default: true },
})
const emit = defineEmits(['copy', 'retry'])

const lastAiIndex = computed(() => {
  for (let i = props.messages.length - 1; i >= 0; i -= 1) {
    if (props.messages[i].role === 'ai') return i
  }
  return -1
})

function traceRows(msg) {
  return Array.isArray(msg.trace) ? msg.trace.filter((row) => row && (row.tool || row.name || row.summary)) : []
}

function traceLabel(row) {
  const name = row.tool || row.name || '步骤'
  if (row.skipped) return `${name} 已跳过`
  if (row.type === 'tool_call') return `调用 ${name}`
  if (row.ok === false) return `${name} 失败`
  return name
}

function traceMeta(row) {
  const bits = []
  if (row.type === 'tool_result' || row.duration_ms != null) {
    if (row.ok === false) bits.push('失败')
    else if (row.duration_ms != null) bits.push(`${Math.round(Number(row.duration_ms))} ms`)
  }
  return bits.join(' · ')
}

/* ---------- 引用条：文档名 · 章节 · 页码 + 原文片段 + 下载 ---------- */

/** 位置串：页码/章节/工作表都按「有就写」处理，不硬凑空标签 */
function whereOf(src) {
  const bits = []
  if (src.page) bits.push(`第 ${src.page} 页`)
  if (src.section) bits.push(src.section)
  if (src.sheet) bits.push(`工作表「${src.sheet}」`)
  if (src.row_start) bits.push(`第 ${src.row_start} 行`)
  return bits.join(' · ') || '全文'
}

/** 文档类型：决定点开时用哪种解析视图（PDF 分页 / 表格 / 图片 / 文本） */
const EXT_KIND = {
  pdf: 'pdf',
  doc: 'word',
  docx: 'word',
  xls: 'sheet',
  xlsx: 'sheet',
  csv: 'sheet',
  png: 'image',
  jpg: 'image',
  jpeg: 'image',
  bmp: 'image',
  webp: 'image',
  tif: 'image',
  tiff: 'image',
}

function kindOf(name) {
  const ext = String(name || '').split('.').pop().toLowerCase()
  return EXT_KIND[ext] || 'text'
}

/** 点文档名：直接在右侧查看分栏打开原文（不离开当前对话） */
function openSource(src) {
  if (!src.document_id) return
  openViewer({
    id: src.document_id,
    name: src.source,
    type: kindOf(src.source),
    kb_id: src.kb_id || '',
  })
}

const downloadingKey = ref('')

/** 下载原文：跨库检索的引用要带上它自己的 kb_id，否则会去当前库找 */
async function downloadSource(src) {
  if (!src.document_id) return
  const key = `${src.kb_id || ''}:${src.document_id}`
  if (downloadingKey.value) return
  downloadingKey.value = key
  try {
    await api.downloadDocument(src.document_id, src.source, src.kb_id || '')
    notify(`已开始下载《${src.source}》`)
  } catch (err) {
    notify(err.message || '下载失败')
  } finally {
    downloadingKey.value = ''
  }
}

/** 安全提示：这段资料被检出可疑指令 / 含个人信息，都要在引用条上明示 */
function riskOf(src) {
  if (src.injection_risk === 'high') return '高危'
  if (src.injection_risk === 'medium') return '可疑'
  return ''
}

/** 片段预览：表格类资料原样显示会是一排竖线，读起来像乱码。
 *  这里把「| a | b |」压成「a · b」，分隔行（---|---）直接丢掉。 */
function previewOf(src) {
  const raw = String(src.snippet || src.text || '')
  if (!raw.includes('|')) return raw
  const cells = raw
    .split(/\s*\|\s*/)
    .map((cell) => cell.trim())
    .filter((cell) => cell && !/^:?-{2,}:?$/.test(cell))
  const merged = cells.join(' · ')
  return merged || raw
}
</script>

<template>
  <div class="thread" role="log" :aria-live="sending ? 'polite' : 'off'" aria-label="对话内容">
    <div v-for="(msg, i) in messages" :key="i" class="t-msg" :class="msg.role">
      <div v-if="msg.role === 'ai'" class="t-ava"><Icon name="sparkle" :size="12" /></div>
      <div class="t-body" :class="{ 'is-ai': msg.role === 'ai' }">
        <div class="t-bubble" :class="{ bad: msg.error }">
          <p v-for="(line, j) in String(msg.text || '').split('\n')" :key="j">{{ line }}</p>
          <div v-if="msg.note" class="t-note">{{ msg.note }}</div>

          <details v-if="traceRows(msg).length" class="t-trace">
            <summary>执行轨迹（{{ traceRows(msg).length }} 条）</summary>
            <ol>
              <li v-for="(row, ti) in traceRows(msg)" :key="ti">
                <span class="tr-name">{{ traceLabel(row) }}</span>
                <span v-if="traceMeta(row)" class="tr-meta">{{ traceMeta(row) }}</span>
                <span v-if="row.error" class="tr-err">{{ row.error }}</span>
                <span v-else-if="row.summary" class="tr-sum">{{ row.summary }}</span>
              </li>
            </ol>
          </details>

          <details v-if="msg.sources && msg.sources.length" class="t-cites">
            <summary>
              <Icon name="link" :size="12" />
              <span>引用资料 · {{ msg.sources.length }} 段</span>
              <span class="tc-sub">文档名 · 章节 · 页码</span>
            </summary>
            <ol class="tc-list">
              <li v-for="(src, si) in msg.sources" :key="si" class="tc-item">
                <div class="tc-head">
                  <span class="tc-idx">[{{ src.index || si + 1 }}]</span>
                  <button
                    type="button"
                    class="tc-name"
                    :disabled="!src.document_id"
                    :title="src.document_id ? '在右侧打开原文' : '这份资料没有可定位的文档'"
                    @click="openSource(src)"
                  >
                    {{ src.source }}
                  </button>
                  <span class="tc-where">{{ whereOf(src) }}</span>
                  <span v-if="src.level && src.level !== 'internal'" class="tc-tag is-level">
                    {{ src.level_label }}级
                  </span>
                  <span v-if="riskOf(src)" class="tc-tag is-risk">{{ riskOf(src) }}指令</span>
                  <span
                    v-if="src.pii_count"
                    class="tc-tag is-pii"
                    title="已在外发前打码，知识库原文未改动"
                  >
                    含 {{ src.pii_count }} 处个人信息
                  </span>
                  <button
                    v-if="src.document_id"
                    type="button"
                    class="tc-dl"
                    :disabled="downloadingKey === `${src.kb_id || ''}:${src.document_id}`"
                    title="下载原始文件"
                    @click="downloadSource(src)"
                  >
                    <Icon name="download" :size="12" /><span>下载</span>
                  </button>
                </div>
                <p class="tc-text">{{ previewOf(src) }}</p>
              </li>
            </ol>
          </details>
        </div>

        <div v-if="actions && msg.role === 'ai' && !msg.error" class="t-actions">
          <button type="button" class="t-act" aria-label="复制这条回答" title="复制" @click="emit('copy', msg)">
            <Icon name="copy" :size="13" /><span>复制</span>
          </button>
          <button
            v-if="i === lastAiIndex"
            type="button"
            class="t-act"
            :disabled="sending"
            aria-label="重新生成这条回答"
            title="重新生成"
            @click="emit('retry')"
          >
            <Icon name="refresh" :size="13" /><span>重试</span>
          </button>
        </div>
      </div>
    </div>

    <div v-if="sending" class="t-msg ai">
      <div class="t-ava"><Icon name="sparkle" :size="12" /></div>
      <div class="t-bubble thinking" role="status" aria-live="polite">
        <span class="dots" aria-hidden="true"><i /><i /><i /></span>
        <span>{{ thinkingText }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.thread {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.t-msg {
  display: flex;
  align-items: flex-start;
  gap: 9px;
}

.t-msg.user {
  justify-content: flex-end;
}

.t-ava {
  width: 26px;
  height: 26px;
  flex: none;
  margin-top: 2px;
  display: grid;
  place-items: center;
  border-radius: 9px;
  background: var(--apple-black);
  color: #fff;
}

.t-body {
  min-width: 0;
  max-width: 84%;
}

.t-body.is-ai {
  flex: 1;
  max-width: none;
}

.t-bubble {
  padding: 12px 15px;
  border-radius: 16px;
  background: var(--apple-grey);
  font-size: 13.5px;
  line-height: 1.62;
  letter-spacing: -0.005em;
  color: var(--label);
  overflow-wrap: anywhere;
}

.t-msg.user .t-bubble {
  background: var(--system-blue);
  color: #fff;
  border-bottom-right-radius: 6px;
}

.t-msg.ai .t-bubble {
  border-top-left-radius: 6px;
}

.t-bubble p {
  margin: 0 0 10px;
  white-space: pre-wrap;
}

.t-bubble p:last-of-type {
  margin-bottom: 0;
}

.t-bubble.bad {
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
}

.t-bubble.thinking {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--label-2);
}

.dots {
  display: inline-flex;
  gap: 3px;
}

.dots i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--label-2);
  animation: dot-pulse 1.1s ease-in-out infinite;
}

.dots i:nth-child(2) {
  animation-delay: 0.15s;
}

.dots i:nth-child(3) {
  animation-delay: 0.3s;
}

@keyframes dot-pulse {
  0%,
  80%,
  100% {
    opacity: 0.35;
    transform: translateY(0);
  }
  40% {
    opacity: 1;
    transform: translateY(-2px);
  }
}

.t-note {
  margin-top: 8px;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--label-2);
}

.t-cites {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid rgba(0, 0, 0, 0.07);
  font-size: 12px;
}

.t-cites summary {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-height: 26px;
  cursor: pointer;
  list-style: none;
  font-size: 12px;
  font-weight: 500;
  color: var(--blue-deep);
}

.t-cites summary::-webkit-details-marker {
  display: none;
}

.t-cites summary::before {
  content: '›';
  display: inline-block;
  font-size: 14px;
  line-height: 1;
  color: var(--label-3);
  transition: transform var(--dur-base) var(--ease-emphasis);
}

.t-cites[open] summary::before {
  transform: rotate(90deg);
}

/* 展开后补一句「里面是什么」，用户不用点开才知道能看页码 */
.tc-sub {
  font-weight: 400;
  color: var(--label-3);
}

.tc-list {
  margin: 6px 0 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 8px;
}

.tc-item {
  padding: 8px 10px;
  border-radius: 10px;
  background: rgba(0, 0, 0, 0.028);
}

.tc-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.tc-idx {
  flex: none;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  color: var(--blue-deep);
}

/* 文档名是按钮：点一下在右侧打开原文，不是跳走整个页面 */
.tc-name {
  max-width: 46%;
  padding: 0;
  border: 0;
  background: none;
  font: inherit;
  font-weight: 600;
  color: var(--label);
  text-align: left;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  cursor: pointer;
}

.tc-name:hover:not(:disabled) {
  color: var(--blue-deep);
  text-decoration: underline;
}

.tc-name:disabled {
  cursor: default;
}

.tc-where {
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.tc-tag {
  padding: 1px 6px;
  border-radius: 6px;
  font-size: 11px;
  line-height: 16px;
  font-weight: 500;
}

.tc-tag.is-level {
  background: rgba(255, 149, 0, 0.14);
  color: #8a4b00;
}

.tc-tag.is-risk {
  background: rgba(255, 59, 48, 0.12);
  color: #b3261e;
}

.tc-tag.is-pii {
  background: rgba(0, 122, 255, 0.1);
  color: var(--blue-deep);
}

.tc-dl {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 24px;
  padding: 0 8px;
  border-radius: 7px;
  font-size: 11.5px;
  color: var(--blue-deep);
  background: rgba(0, 122, 255, 0.09);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.tc-dl:hover:not(:disabled) {
  background: rgba(0, 122, 255, 0.16);
}

.tc-dl:disabled {
  opacity: 0.5;
  cursor: default;
}

/* 原文片段最多三行：引用是核对用的，不该把整段正文糊上来 */
.tc-text {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--label-2);
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

@media (pointer: coarse) {
  .tc-dl {
    height: 32px;
    padding: 0 10px;
  }
}

.t-trace {
  margin-top: 10px;
  font-size: 12px;
  color: var(--label-2);
}

.t-trace summary {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-height: 26px;
  cursor: pointer;
  list-style: none;
  font-weight: 500;
  color: var(--label-2);
}

.t-trace summary::-webkit-details-marker {
  display: none;
}

.t-trace summary::before {
  content: '›';
  display: inline-block;
  font-size: 14px;
  line-height: 1;
  color: var(--label-3);
  transition: transform var(--dur-base) var(--ease-emphasis);
}

.t-trace[open] summary::before {
  transform: rotate(90deg);
}

.t-trace ol {
  margin: 8px 0 0;
  padding-left: 18px;
  display: grid;
  gap: 5px;
}

.t-trace li {
  line-height: 1.5;
}

.tr-name {
  font-weight: 500;
  color: var(--label);
}

.tr-meta {
  margin-left: 6px;
  color: var(--label-3);
}

.tr-sum {
  margin-left: 6px;
  color: var(--label-2);
}

.tr-err {
  display: block;
  margin-top: 2px;
  color: var(--danger);
}

.t-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  margin-top: 4px;
  margin-left: -6px;
}

.t-act {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 30px;
  padding: 0 8px;
  border-radius: 8px;
  font-size: 12px;
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.t-act:hover {
  background: rgba(0, 0, 0, 0.05);
  color: var(--label);
}

.t-act:active {
  transform: scale(0.96);
}

.t-act:disabled {
  opacity: 0.45;
  cursor: default;
}

@media (pointer: coarse) {
  .t-act {
    height: 40px;
    padding: 0 10px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .dots i {
    animation: none;
    opacity: 0.7;
  }
}
</style>