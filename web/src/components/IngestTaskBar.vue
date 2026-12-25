<script setup>
/**
 * 入库任务条：只在「有事要你看见」时出现。
 *
 * 判定口径：正在跑（等待/解析中/切片中/向量化中）、失败待重试、转人工。
 * 成功的批次不显示 —— 文档已经躺在列表里了，再挂一条「已完成」只是噪音。
 * 跑完 / 结案后整条消失，页面回到原来的样子。
 *
 * 状态口径与后端 jobs.py 一致：
 *   等待 → 解析中 → 切片中 → 向量化中 → 成功
 *   失败（还能自动/人工重试）→ 转人工（死信）→ 已处理（人工结案）
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { loadIngestJobs, notify, reloadDocs, resolveIngestJob, retryIngestJob, state } from '../store'

const open = ref(false)
let timer = 0
let lastActive = 0
/** 轮询间隔：有任务时 8 秒一次（多开几个标签也不会把接口打满），
    撞上限流就退避，最多 40 秒再试 */
let interval = 8000

const ACTIVE = ['queued', 'running', 'parsing', 'chunking', 'embedding']

const jobs = computed(() => state.ingestJobs || [])
const ACTIVE_SET = [...ACTIVE, 'failed', 'dead']
const activeJobs = computed(() => jobs.value.filter((job) => ACTIVE.includes(job.status)))
const failedJobs = computed(() => jobs.value.filter((job) => job.status === 'failed'))
const deadJobs = computed(() => jobs.value.filter((job) => job.status === 'dead'))

/** 需要展示的：进行中 → 失败 → 转人工；成功的、已结案的一律不出现 */
const pendingJobs = computed(() => {
  const order = ['parsing', 'chunking', 'embedding', 'running', 'queued', 'dead', 'failed']
  return jobs.value
    .filter((job) => ACTIVE_SET.includes(job.status))
    .sort((a, b) => order.indexOf(a.status) - order.indexOf(b.status) || b.created - a.created)
})
const visible = computed(() => pendingJobs.value.slice(0, 8))

const summary = computed(() => {
  const parts = []
  if (activeJobs.value.length) parts.push(`${activeJobs.value.length} 个进行中`)
  if (failedJobs.value.length) parts.push(`${failedJobs.value.length} 个待重试`)
  if (deadJobs.value.length) parts.push(`${deadJobs.value.length} 个待人工`)
  return parts.join(' · ')
})

function stageText(job) {
  if (job.status === 'queued') {
    return job.cooling_down ? `冷却 ${job.next_attempt_in}s` : '等待'
  }
  if (job.status === 'dead') return '转人工'
  if (job.status === 'done') return '成功'
  if (job.status === 'failed') return job.error_label || '失败'
  if (job.status === 'resolved') return '已处理'
  const percent = Number(job.progress || 0)
  return percent ? `${job.status_label} ${percent}%` : job.status_label
}

/** 有任务在跑才轮询；从「有」变「没有」时顺手刷新文档列表 */
async function refresh() {
  const ok = await loadIngestJobs()
  if (ok) {
    interval = 8000
  } else {
    // 限流 / 网络抖动：拉长间隔，别继续顶着打
    interval = Math.min(40000, interval * 2)
  }
  const now = activeJobs.value.length
  if (lastActive > 0 && now === 0) await reloadDocs()
  lastActive = now
  schedule()
}

function schedule() {
  clearInterval(timer)
  timer = 0
  if (!activeJobs.value.length) return
  // 页面切到后台就不轮询：用户看不到，没必要占请求额度
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
  timer = setInterval(refresh, interval)
}

function onVisible() {
  if (document.visibilityState === 'visible') refresh()
}

watch(
  () => activeJobs.value.length,
  (now) => {
    if (now > 0) open.value = true
    interval = 8000
    schedule()
  },
)

onMounted(async () => {
  await loadIngestJobs()
  lastActive = activeJobs.value.length
  // 一进来就有要处理的事（在跑 / 失败 / 转人工）就展开，别让用户以为「什么都没发生」
  if (visible.value.length) open.value = true
  schedule()
  document.addEventListener('visibilitychange', onVisible)
})

onBeforeUnmount(() => {
  clearInterval(timer)
  document.removeEventListener('visibilitychange', onVisible)
})

async function retry(job) {
  try {
    await retryIngestJob(job)
    open.value = true
    schedule()
  } catch (err) {
    notify(err.message || '重试失败')
  }
}

async function resolve(job) {
  try {
    await resolveIngestJob(job)
  } catch (err) {
    notify(err.message || '结案失败')
  }
}
</script>

<template>
  <section v-if="visible.length" class="jobbar">
    <div class="jobbar-head" @click="open = !open">
      <span class="jobbar-ico"><Icon name="layers" :size="14" /></span>
      <div class="jobbar-title">
        <strong>入库任务</strong>
        <span class="jobbar-sum">{{ summary }}</span>
      </div>
      <span class="jobbar-more">{{ open ? '收起' : '展开' }}</span>
    </div>

    <ul v-show="open" class="jobbar-list">
      <li v-for="job in visible" :key="job.id" class="jobbar-row" :class="`is-${job.status}`">
        <span class="jobbar-dot" />
        <div class="jobbar-main">
          <div class="jobbar-name">{{ job.title }}</div>
          <div class="jobbar-msg">{{ job.message || job.status_label }}</div>
        </div>
        <span class="jobbar-stage">{{ stageText(job) }}</span>
        <span class="jobbar-try" :title="`已尝试 ${job.attempts_label} 次`">{{ job.attempts_label }}</span>
        <div class="jobbar-actions">
          <button v-if="job.can_retry" class="jobbar-btn" @click="retry(job)">重试</button>
          <button v-if="job.needs_human" class="jobbar-btn ghost" @click="resolve(job)">已处理</button>
        </div>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.jobbar {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 14px;
  padding: 10px 14px;
  margin-bottom: 12px;
}

.jobbar-head {
  display: flex;
  align-items: center;
  gap: 9px;
  cursor: pointer;
  user-select: none;
}

.jobbar-ico {
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border-radius: 8px;
  background: var(--blue-soft);
  color: var(--system-blue);
  flex: none;
}

.jobbar-title {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}

.jobbar-title strong {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--label);
}

.jobbar-sum {
  font-size: 12px;
  color: var(--label-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.jobbar-more {
  margin-left: auto;
  font-size: 12px;
  color: var(--label-3);
}

.jobbar-list {
  list-style: none;
  margin: 8px 0 0;
  padding: 0;
  border-top: 1px solid var(--sep);
}

.jobbar-row {
  /* 固定列宽：状态、次数、操作三列各自定宽，所有行的右边缘才会对齐。
     用 flex 时按钮多少会改变列宽，几行叠在一起看着就是歪的。 */
  display: grid;
  grid-template-columns: 7px minmax(0, 1fr) 78px 34px 118px;
  align-items: center;
  gap: 10px;
  padding: 8px 0;
  border-bottom: 1px solid var(--sep);
}

.jobbar-row:last-child {
  border-bottom: none;
  padding-bottom: 2px;
}

.jobbar-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--label-3);
  justify-self: center;
}

.jobbar-row.is-parsing .jobbar-dot,
.jobbar-row.is-chunking .jobbar-dot,
.jobbar-row.is-embedding .jobbar-dot {
  background: var(--system-blue);
  animation: job-pulse 1.4s ease-in-out infinite;
}

.jobbar-row.is-done .jobbar-dot { background: var(--ok); }
.jobbar-row.is-failed .jobbar-dot { background: var(--warn); }
.jobbar-row.is-dead .jobbar-dot { background: var(--danger); }
.jobbar-row.is-resolved .jobbar-dot { background: var(--line-strong); }

@keyframes job-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.25; }
}

.jobbar-main {
  min-width: 0;
}

.jobbar-name {
  font-size: 12.5px;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.jobbar-msg {
  font-size: 11.5px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.jobbar-stage {
  font-size: 11.5px;
  color: var(--label-2);
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.jobbar-row.is-dead .jobbar-stage { color: var(--danger); }
.jobbar-row.is-failed .jobbar-stage { color: var(--warn); }

.jobbar-try {
  text-align: right;
  font-size: 11px;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
}

.jobbar-actions {
  display: flex;
  gap: 6px;
  justify-content: flex-end;
}

.jobbar-btn {
  border: 1px solid var(--line-2);
  background: var(--surface);
  color: var(--label);
  font-size: 11.5px;
  padding: 3px 9px;
  border-radius: 999px;
  cursor: pointer;
  transition: background 160ms ease, border-color 160ms ease;
}

.jobbar-btn:hover {
  background: var(--fill);
  border-color: var(--line-strong);
}

.jobbar-btn.ghost {
  color: var(--label-2);
}

@media (max-width: 640px) {
  .jobbar-row { grid-template-columns: 7px minmax(0, 1fr) 72px 96px; }
  .jobbar-try { display: none; }
  .jobbar-msg { display: none; }
}
</style>