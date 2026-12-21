<script setup>
/**
 * 运行日志：读取后端 data/logs 下的 app / error / query / llm 日志，
 * 接口报错、模型调用和前端异常都会落在这里，排查问题先看「错误日志」。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'

const TABS = [
  { id: 'error', label: '错误日志' },
  { id: 'app', label: '应用日志' },
  { id: 'query', label: '检索日志' },
  { id: 'llm', label: '模型日志' },
]
const LEVELS = [
  { value: '', label: '全部' },
  { value: 'WARNING', label: '警告以上' },
  { value: 'ERROR', label: '仅错误' },
]

const logName = ref('error')
const level = ref('')
const keyword = ref('')
const lines = ref([])
const files = ref({})
const levels = ref({})
const loading = ref(false)
const errorText = ref('')
const autoRefresh = ref(false)
const copied = ref(false)

let debounceTimer = 0
let pollTimer = 0
let copiedTimer = 0
let seq = 0

const currentPath = computed(() => (files.value[logName.value] || {}).current || '')
const errorCount = computed(() => Number(levels.value.ERROR || 0) + Number(levels.value.CRITICAL || 0))
const sizeText = computed(() => {
  const bytes = Number((files.value[logName.value] || {}).bytes || 0)
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
})

async function loadLogs(silent = false) {
  const mySeq = ++seq
  if (!silent) loading.value = true
  try {
    const res = await api.systemLogs({
      log: logName.value,
      level: level.value,
      keyword: keyword.value.trim(),
      limit: 200,
    })
    if (mySeq !== seq) return
    errorText.value = ''
    files.value = res.files || {}
    levels.value = res.levels || {}
    const next = res.lines || []
    // 自动刷新时内容没变就不重绘，避免列表闪一下
    const prev = lines.value
    if (silent && prev.length === next.length && prev.every((row, i) => row.raw === next[i].raw)) return
    lines.value = next
  } catch (err) {
    if (mySeq !== seq) return
    errorText.value = err.message || '读取日志失败'
  } finally {
    if (mySeq === seq) loading.value = false
  }
}

function stamp(row) {
  if (!row.ts) return ''
  return row.ts.slice(5)
}

function levelName(value) {
  const map = { DEBUG: '调试', INFO: '信息', WARNING: '警告', ERROR: '错误', CRITICAL: '严重' }
  return map[value] || value || ''
}

function levelClass(row) {
  const v = String(row.level || '').toUpperCase()
  if (v === 'ERROR' || v === 'CRITICAL') return 'bad'
  if (v === 'WARNING') return 'warn'
  if (v === 'DEBUG') return 'debug'
  return 'info'
}

async function copyLines() {
  const text = lines.value.map((row) => row.raw || row.message || '').join('\n')
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    const area = document.createElement('textarea')
    area.value = text
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    try {
      document.execCommand('copy')
    } catch {
      /* 忽略 */
    }
    document.body.removeChild(area)
  }
  copied.value = true
  clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => (copied.value = false), 1600)
}

watch([logName, level], () => loadLogs())
watch(keyword, () => {
  clearTimeout(debounceTimer)
  debounceTimer = setTimeout(() => loadLogs(), 250)
})
watch(autoRefresh, (on) => {
  clearInterval(pollTimer)
  pollTimer = on ? setInterval(() => loadLogs(true), 4000) : 0
})

onMounted(() => loadLogs())
onBeforeUnmount(() => {
  clearTimeout(debounceTimer)
  clearTimeout(copiedTimer)
  clearInterval(pollTimer)
})
</script>

<template>
  <section class="panel log-panel">
    <div class="panel-head log-head">
      <div class="panel-title">
        <h3>运行日志</h3>
        <p class="panel-desc">接口报错、模型调用与前端异常统一记录，出问题先看这里</p>
      </div>
      <div class="log-actions">
        <button
          class="btn ghost auto-btn"
          :class="{ on: autoRefresh }"
          :title="autoRefresh ? '每 4 秒自动刷新' : '开启自动刷新'"
          @click="autoRefresh = !autoRefresh"
        >
          <i class="live-dot" />
          <span>{{ autoRefresh ? '自动刷新中' : '自动刷新' }}</span>
        </button>
        <button class="btn ghost" :disabled="loading" @click="loadLogs()">
          <Icon name="refresh" :size="14" />
          <span>{{ loading ? '读取中…' : '刷新' }}</span>
        </button>
        <button class="btn ghost" :disabled="!lines.length" @click="copyLines">
          <span>{{ copied ? '已复制' : '复制' }}</span>
        </button>
      </div>
    </div>

    <div class="log-toolbar">
      <div class="log-tabs" role="tablist" aria-label="日志类型">
        <button
          v-for="tab in TABS"
          :key="tab.id"
          class="log-tab"
          :class="{ on: logName === tab.id }"
          role="tab"
          :aria-selected="logName === tab.id"
          @click="logName = tab.id"
        >
          {{ tab.label }}
          <span v-if="tab.id === 'error' && errorCount" class="tab-count">{{ errorCount > 99 ? '99+' : errorCount }}</span>
        </button>
      </div>
      <div class="log-filters">
        <div class="level-chips">
          <button
            v-for="item in LEVELS"
            :key="item.value"
            class="level-chip"
            :class="{ on: level === item.value }"
            @click="level = item.value"
          >
            {{ item.label }}
          </button>
        </div>
        <div class="log-search">
          <Icon name="search" :size="13" />
          <input v-model="keyword" type="text" placeholder="搜索关键字，如 500 / 模型名" spellcheck="false" />
        </div>
      </div>
    </div>

    <div class="log-meta">
      <span class="log-file" :title="currentPath">{{ currentPath || '日志文件尚未生成' }}</span>
      <span class="log-size">{{ sizeText }} · 最多显示最近 200 条</span>
    </div>

    <div v-if="errorText" class="note warn-note">读取日志失败：{{ errorText }}</div>

    <div v-else class="log-list" role="log" aria-live="off">
      <div v-if="!lines.length && !loading" class="log-empty">暂时没有日志</div>
      <div v-for="(row, i) in lines" :key="i" class="log-row">
        <span class="log-ts">{{ stamp(row) }}</span>
        <span class="log-level" :class="levelClass(row)">{{ levelName(row.level) || '日志' }}</span>
        <span class="log-logger" :title="row.logger">{{ row.logger }}</span>
        <span class="log-msg">{{ row.message }}</span>
      </div>
      <div v-if="!lines.length && loading" class="log-empty">正在读取日志…</div>
    </div>
  </section>
</template>

<style scoped>
.log-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.log-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

.panel-title h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.panel-desc {
  margin: 4px 0 0;
  font-size: 11.5px;
  color: var(--label-3);
  line-height: 1.45;
}

.log-actions {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
}

.log-actions .btn {
  height: 30px;
  padding: 0 11px;
  font-size: 12px;
  gap: 5px;
}

.auto-btn .live-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--label-3);
  transition: background-color 180ms ease;
}

.auto-btn.on {
  background: var(--tint-soft);
  color: var(--tint);
}

.auto-btn.on .live-dot {
  background: var(--success-green);
  box-shadow: 0 0 0 3px rgba(52, 199, 89, 0.14);
}

.log-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-top: 2px;
}

.log-tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 9px;
  background: #f2f3f5;
}

.log-tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px;
  border-radius: 7px;
  font-size: 11.5px;
  color: var(--label-2);
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 160ms ease, color 160ms ease, box-shadow 160ms ease;
}

.log-tab:hover {
  color: var(--label);
}

.log-tab.on {
  background: #fff;
  color: var(--label);
  font-weight: 500;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}

.tab-count {
  display: inline-grid;
  place-items: center;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 999px;
  background: rgba(255, 59, 48, 0.12);
  color: var(--danger);
  font-size: 10px;
  line-height: 1;
  font-weight: 600;
}

.log-filters {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.level-chips {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.level-chip {
  height: 26px;
  padding: 0 9px;
  border-radius: 999px;
  border: 0.5px solid rgba(0, 0, 0, 0.1);
  background: #fff;
  font-size: 11px;
  color: var(--label-2);
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 160ms ease, color 160ms ease, border-color 160ms ease;
}

.level-chip:hover {
  background: #f5f5f7;
}

.level-chip.on {
  background: var(--tint-soft);
  border-color: rgba(0, 113, 227, 0.32);
  color: var(--tint);
  font-weight: 500;
}

.log-search {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 9px;
  border-radius: 9px;
  border: 0.5px solid rgba(0, 0, 0, 0.1);
  background: #fff;
  color: var(--label-3);
  transition: border-color 180ms ease, box-shadow 180ms ease;
}

.log-search:focus-within {
  border-color: rgba(0, 113, 227, 0.5);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.1);
  color: var(--label-2);
}

.log-search input {
  width: 170px;
  border: 0;
  outline: none;
  background: transparent;
  font-size: 11.5px;
  color: var(--label);
}

.log-search input::placeholder {
  color: var(--label-3);
}

.log-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 10px 0 6px;
  font-size: 10.5px;
  color: var(--label-3);
}

.log-file {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.log-size {
  flex: none;
}

.log-list {
  max-height: 360px;
  overflow-y: auto;
  overscroll-behavior: contain;
  border-radius: 10px;
  border: 0.5px solid var(--line);
  background: #fbfbfd;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  line-height: 1.55;
}

.log-empty {
  padding: 30px 14px;
  text-align: center;
  color: var(--label-3);
  font-family: var(--font-sans);
  font-size: 12px;
}

.log-row {
  display: grid;
  grid-template-columns: 104px 44px minmax(72px, 110px) minmax(0, 1fr);
  gap: 8px;
  align-items: start;
  padding: 7px 12px;
  border-top: 0.5px solid var(--sep);
}

.log-row:first-child {
  border-top: 0;
}

.log-ts {
  color: var(--label-3);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.log-level {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 18px;
  border-radius: 5px;
  font-family: var(--font-sans);
  font-size: 10px;
  font-weight: 600;
  line-height: 1;
  background: #eef0f3;
  color: var(--label-2);
}

.log-level.bad {
  background: rgba(255, 59, 48, 0.12);
  color: var(--danger);
}

.log-level.warn {
  background: rgba(255, 149, 0, 0.14);
  color: #a86200;
}

.log-level.info {
  background: rgba(0, 113, 227, 0.09);
  color: var(--tint);
}

.log-level.debug {
  background: #eef0f3;
  color: var(--label-3);
}

.log-logger {
  color: var(--label-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.log-msg {
  min-width: 0;
  color: var(--label);
  white-space: pre-wrap;
  word-break: break-word;
}

.warn-note {
  margin-top: 8px;
  font-size: 11.5px;
  color: #8a5a00;
  background: #fff9ec;
  border: 1px solid #f4e2b8;
  border-radius: 8px;
  padding: 7px 9px;
}

@media (max-width: 860px) {
  .log-head {
    flex-direction: column;
  }

  .log-actions {
    justify-content: flex-start;
  }

  .log-row {
    grid-template-columns: 92px 42px minmax(0, 1fr);
  }

  .log-logger {
    display: none;
  }
}
</style>