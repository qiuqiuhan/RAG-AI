<script setup>
/**
 * 星云知识图谱。
 *
 * 画布就是 src/nebula.py 生成的「记忆星图」（纸白底、墨黑发丝网、荧光黄标记、
 * 等宽 HUD 读数），和后端保持同一份实现，浏览器版与桌面版看起来一致。
 * Vue 只负责外面的顶部条（标题 / 状态 / 更多 / 构建）和「更多」弹层。
 * 返回入口交给左侧导航（星云图谱是导航里的一级项），顶部条不再放返回按钮，
 * 「更多」也做成和画布 FIT / SPIN 一致的轻量文字，避免黑描边框块割裂纸白界面。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from '../components/Icon.vue'
import GraphSourcePanel from '../components/GraphSourcePanel.vue'
import { activeKbName, loadGraph, metrics, state } from '../store'

const graph = computed(() => state.graph || { entities: [], relations: [], stats: {} })
const entities = computed(() => graph.value.entities || [])
const relations = computed(() => graph.value.relations || [])
const meta = computed(
  () =>
    `${entities.value.length} 实体 · ${relations.value.length} 关系 · ${metrics.value.total} 份文档`,
)

// 与画布里的「入图覆盖」同一口径：最多展示 240 个实体，其余靠搜索或缩小范围查看。
const coverage = computed(() => {
  const total = entities.value.length
  if (!total) return 0
  return Math.round((Math.min(240, total) / total) * 100)
})

const frameKey = ref(0)
const frameSrc = computed(() => `/api/graph/nebula?r=${frameKey.value}`)

const moreOpen = ref(false)
const busy = ref(false)
const allowRemote = ref(false)
const term = ref('')
const found = ref([])
const searching = ref(false)
const listOpen = ref(false)

const typeRows = computed(() => {
  const m = new Map()
  for (const e of entities.value) {
    const t = e.type || '其他'
    m.set(t, (m.get(t) || 0) + 1)
  }
  return [...m.entries()].map(([name, count]) => ({ name, count })).sort((a, b) => b.count - a.count)
})

const topEntities = computed(() =>
  [...entities.value].sort((a, b) => (b.mentions || 0) - (a.mentions || 0)).slice(0, 60),
)
const topRelations = computed(() => relations.value.slice(0, 100))

onMounted(() => {
  if (!state.graph) loadGraph()
})

// 关掉「更多」时顺手清掉搜索态，下次打开是干净的
watch(moreOpen, (open) => {
  if (!open) {
    term.value = ''
    found.value = []
  }
})

let timer = null
watch(term, (value) => {
  if (timer) clearTimeout(timer)
  const q = value.trim()
  if (!q) {
    found.value = []
    searching.value = false
    return
  }
  searching.value = true
  timer = setTimeout(async () => {
    try {
      const resp = await fetch(`/api/graph/search?q=${encodeURIComponent(q)}`)
      const data = await resp.json()
      found.value = data.entities || []
    } catch (err) {
      found.value = []
    } finally {
      searching.value = false
    }
  }, 260)
})

onBeforeUnmount(() => {
  if (timer) clearTimeout(timer)
})

function onImported() {
  frameKey.value += 1
}

async function build() {
  if (busy.value) return
  busy.value = true
  state.toast = '正在从文档标题与章节生成图谱…'
  try {
    const resp = await fetch('/api/graph/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ allow_remote: allowRemote.value }),
    })
    const data = await resp.json()
    if (!resp.ok) throw new Error(data.error || '构建失败')
    state.graph = data.graph
    frameKey.value += 1
    state.toast = `图谱已更新：实体 ${data.entities}，关系 ${data.relations}`
  } catch (err) {
    state.toast = `构建失败：${err.message}`
  } finally {
    busy.value = false
    setTimeout(() => {
      state.toast = ''
    }, 2600)
  }
}

async function clearGraph() {
  if (!confirm('清空当前知识库的图谱数据？文档与索引不受影响。')) return
  try {
    const resp = await fetch('/api/graph/clear', { method: 'POST' })
    if (!resp.ok) throw new Error('清空失败')
    state.graph = { entities: [], relations: [], stats: {} }
    frameKey.value += 1
    state.toast = '图谱已清空'
  } catch (err) {
    state.toast = `清空失败：${err.message}`
  } finally {
    setTimeout(() => {
      state.toast = ''
    }, 2400)
  }
}
</script>

<template>
  <div class="view nebula">
    <header class="nb-bar">
      <div class="nb-head">
        <span class="nb-eyebrow">MEMORY STARGRAPH / {{ String(typeRows.length || 0).padStart(2, '0') }} TYPES · {{ activeKbName }}</span>
        <div class="nb-title-row">
          <b>记忆星图</b>
          <span class="nb-live" aria-hidden="true"><i />ONLINE</span>
          <span class="nb-meta">{{ meta }}</span>
        </div>
      </div>

      <div class="nb-actions">
        <div class="more-wrap">
          <button class="nb-more" :aria-expanded="moreOpen" @click="moreOpen = !moreOpen">
            <Icon name="more" :size="11" />
            <span>MORE / 更多</span>
          </button>

          <div v-if="moreOpen" class="more-panel">
            <GraphSourcePanel v-model:allow-remote="allowRemote" @imported="onImported" />

            <p v-if="metrics.stale && entities.length" class="more-note">
              有 {{ metrics.stale }} 份文档的索引待重建；构建时会直接读取上传的原文件解析。
            </p>

            <label class="more-label">查找实体</label>
            <input v-model="term" class="more-input" placeholder="名称或描述关键词" />
            <div v-if="searching" class="more-tip">正在查找…</div>
            <template v-else-if="term.trim()">
              <div v-if="found.length" class="more-tip">命中 {{ found.length }} 个实体 · 按提及次数排序</div>
              <div v-else class="more-tip">没有匹配的实体。</div>
              <button
                v-for="item in found.slice(0, 20)"
                :key="item.id"
                class="more-row"
                @click="term = ''"
              >
                <span class="ellipsis">{{ item.name }}</span>
                <span class="more-kind">{{ item.type }}</span>
                <b>{{ item.mentions }}</b>
              </button>
            </template>

            <div class="more-sep" />
            <button class="more-row more-toggle" @click="listOpen = !listOpen">
              <span>实体与关系清单</span>
              <Icon :name="listOpen ? 'chevron-up' : 'chevron-down'" :size="14" />
            </button>
            <template v-if="listOpen">
              <div class="more-tip">实体 {{ entities.length }} 个（按提及次数，前 60）</div>
              <div class="more-list">
                <button v-for="item in topEntities" :key="item.id" class="more-row">
                  <span class="ellipsis">{{ item.name }}</span>
                  <span class="more-kind">{{ item.type }}</span>
                  <b>{{ item.mentions }}</b>
                </button>
              </div>
              <div class="more-tip">关系 {{ relations.length }} 条（前 100）</div>
              <div class="more-list">
                <div v-for="(rel, i) in topRelations" :key="i" class="more-row rel">
                  <span class="ellipsis">{{ rel.source }}</span>
                  <span class="more-kind">{{ rel.type }}</span>
                  <span class="ellipsis end">{{ rel.target }}</span>
                </div>
              </div>
            </template>

            <div class="more-sep" />
            <button class="btn ghost danger" @click="clearGraph">
              <Icon name="trash" :size="14" />
              <span>清空图谱</span>
            </button>
            <p class="more-note tiny">仅清空图谱数据，不影响文档与向量索引</p>
          </div>
        </div>

        <button class="nb-build" :disabled="busy || !metrics.total" @click="build">
          <span class="nb-build-k"><i class="nb-pct">{{ coverage }}%</i> BUILD</span>
          <span class="nb-build-t">{{ busy ? '正在构建…' : '构建图谱' }}</span>
        </button>
      </div>
    </header>

    <div class="nb-canvas">
      <iframe
        v-if="entities.length"
        :key="frameKey"
        :src="frameSrc"
        class="nb-frame"
        scrolling="no"
        title="星云知识图谱"
      />

      <div v-else class="nb-empty">
        <div class="nb-empty-kicker">△ MEMORY TOPOLOGY / 暂无节点</div>
        <div class="nb-empty-title">这张星图还是空的</div>
        <p v-if="metrics.total">
          点右上角「构建图谱」，从你上传的文档标题与章节在本地生成实体和关系。
        </p>
        <p v-else>
          图谱只从你上传的文档生成。当前知识库还没有文档，请先导入文档，再点右上角「构建图谱」。
        </p>
        <div class="nb-empty-types" v-if="typeRows.length">
          <span v-for="row in typeRows" :key="row.name">{{ row.name }} {{ row.count }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 记忆星图皮肤：纸白底、墨黑硬边框、荧光黄唯一强调色。
   与 iframe 里的 src/nebula.py 画布共用同一套色板和等宽字，视觉上连成一张图。 */
.nebula {
  --nb-acid: #eeff00;
  --nb-ink: #121210;
  --nb-paper: #f3f3f1;
  --nb-mono: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, "Courier New", monospace;
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  border-radius: var(--radius-cards);
  background: var(--nb-paper);
  box-shadow: var(--shadow-1);
  overflow: hidden;
}

.nb-bar {
  position: relative;
  z-index: 5;
  flex: none;
  display: flex;
  align-items: stretch;
  gap: 14px;
  height: 84px;
  padding: 0 0 0 22px;
  background: #ffffff;
  border-bottom: 4px solid var(--nb-acid);
}

.nb-head {
  align-self: center;
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.nb-eyebrow {
  font: 700 10.5px/1 var(--nb-mono);
  letter-spacing: 0.13em;
  color: #6d6d66;
  text-transform: uppercase;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.nb-title-row {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.nb-title-row b {
  font-family: "Arial Black", "Segoe UI Black", "Microsoft YaHei", var(--font-sans);
  font-size: 25px;
  line-height: 1;
  font-weight: 900;
  letter-spacing: -0.03em;
  color: var(--nb-ink);
  white-space: nowrap;
}

.nb-live {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font: 800 11px/1 var(--nb-mono);
  letter-spacing: 0.16em;
  color: #7c7c75;
  transform: translateY(1px);
  white-space: nowrap;
}

.nb-live i {
  display: inline-block;
  width: 8px;
  height: 8px;
  background: var(--nb-acid);
  border: 1.5px solid var(--nb-ink);
}

.nb-meta {
  padding-left: 12px;
  border-left: 1px solid rgba(18, 18, 16, 0.16);
  font: 600 11.5px/1 var(--nb-mono);
  letter-spacing: 0.02em;
  color: #8c8c85;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.nb-actions {
  margin-left: auto;
  align-self: stretch;
  display: flex;
  align-items: stretch;
}

.more-wrap {
  position: relative;
  align-self: center;
  margin-right: 14px;
}

/* 「更多」不做成一个描黑框的方块按钮，改成和画布里 FIT / SPIN 一致的轻量文字标尺：
   等宽大写 + 一条细下划线，视觉上跟纸白/墨黑的星图同源，不抢主操作（荧光黄构建块）。 */
.nb-more {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 26px;
  padding: 0 0 3px;
  border: 0;
  border-bottom: 1.5px solid rgba(18, 18, 16, 0.38);
  border-radius: 0;
  background: transparent;
  color: #5d5d57;
  font: 800 9.5px/1 var(--nb-mono);
  letter-spacing: 0.12em;
  text-transform: uppercase;
  white-space: nowrap;
  cursor: pointer;
  transition: color 140ms var(--ease-emphasis), border-color 140ms var(--ease-emphasis);
}

.nb-more:hover {
  color: #0b0b09;
  border-bottom-color: var(--nb-ink);
}

.nb-more[aria-expanded='true'] {
  height: 26px;
  padding: 4px 8px 3px;
  border-bottom-color: var(--nb-ink);
  background: var(--nb-acid);
  color: var(--nb-ink);
}

.nb-more:focus-visible,
.nb-build:focus-visible {
  outline: 2px solid var(--nb-ink);
  outline-offset: 3px;
}

/* 右上角荧光黄块：参考图里最醒目的色块，同时就是主操作按钮 */
.nb-build {
  align-self: stretch;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 6px;
  min-width: 172px;
  padding: 0 26px 0 22px;
  border: 0;
  border-radius: 0;
  background: var(--nb-acid);
  color: var(--nb-ink);
  text-align: left;
  cursor: pointer;
  transition: background-color 160ms var(--ease-emphasis);
}

.nb-build:hover:not(:disabled) {
  background: #e4f600;
}

.nb-build:disabled {
  background: #e6e6e0;
  color: #8f8f88;
  cursor: default;
}

.nb-build-k {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font: 800 10.5px/1 var(--nb-mono);
  letter-spacing: 0.12em;
}

.nb-pct {
  display: inline-block;
  padding: 3px 7px;
  border-radius: 999px;
  background: #ffffff;
  color: var(--nb-ink);
  font: 800 11px/1 var(--nb-mono);
  letter-spacing: 0.01em;
  font-style: normal;
}

.nb-build:disabled .nb-pct {
  color: #9a9a93;
}

.nb-build-t {
  font: 800 16px/1.1 "PingFang SC", "Microsoft YaHei", var(--font-sans);
  letter-spacing: 0.01em;
  white-space: nowrap;
}

.more-panel {
  position: absolute;
  top: 50px;
  right: 0;
  width: 320px;
  max-height: 66vh;
  overflow-y: auto;
  padding: 14px;
  border: 1.5px solid var(--nb-ink);
  border-radius: 2px;
  background: #fbfbf8;
  box-shadow: 6px 6px 0 var(--nb-ink);
  z-index: 30;
  animation: sheet-in 220ms var(--ease-emphasis) backwards;
}

@keyframes sheet-in {
  from {
    opacity: 0;
    transform: translateY(-6px);
  }
}

.more-panel :deep(.btn) {
  border-radius: 2px;
}

.more-note {
  margin: 0 0 8px;
  font-size: 11px;
  line-height: 1.55;
  color: var(--label-3);
}

.more-note.tiny {
  margin: 6px 0 0;
  text-align: center;
}

.more-label {
  display: block;
  margin-bottom: 4px;
  font: 700 10.5px/1.2 var(--nb-mono);
  letter-spacing: 0.08em;
  color: #5e5e58;
  text-transform: uppercase;
}

.more-input {
  width: 100%;
  height: 32px;
  padding: 0 9px;
  border: 1.5px solid rgba(18, 18, 16, 0.28);
  border-radius: 2px;
  font-size: 12px;
  background: #fff;
  outline: none;
}

.more-input:focus {
  border-color: var(--nb-ink);
  box-shadow: 3px 3px 0 var(--nb-acid);
}

.more-tip {
  margin: 8px 0 2px;
  font-size: 11px;
  color: var(--label-3);
}

.more-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 28px;
  padding: 0 6px;
  border-radius: 2px;
  font-size: 12px;
  color: var(--label);
  text-align: left;
}

.more-row:hover {
  background: rgba(238, 255, 0, 0.42);
}

.more-row.rel {
  cursor: default;
}

.more-row b {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
  color: var(--label-2);
}

.more-kind {
  flex: none;
  font-size: 10.5px;
  color: var(--label-3);
}

.ellipsis {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ellipsis.end {
  color: var(--label-2);
}

.more-list {
  max-height: 190px;
  overflow-y: auto;
  margin-top: 2px;
}

.more-sep {
  height: 1px;
  margin: 10px 0;
  background: rgba(18, 18, 16, 0.14);
}

.more-toggle {
  justify-content: space-between;
}

.btn.danger {
  width: 100%;
  justify-content: center;
  color: #b3261e;
}

.nb-canvas {
  flex: 1;
  min-height: 0;
  display: flex;
  background: var(--nb-paper);
}

.nb-frame {
  flex: 1;
  width: 100%;
  border: 0;
  border-radius: 0;
  background: var(--nb-paper);
  box-shadow: none;
}

.nb-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 24px;
  background: var(--nb-paper);
  text-align: center;
}

.nb-empty-kicker {
  font: 700 10.5px/1 var(--nb-mono);
  letter-spacing: 0.14em;
  color: #7c7c75;
}

.nb-empty-title {
  font-family: "Arial Black", "Segoe UI Black", "Microsoft YaHei", var(--font-sans);
  font-size: 24px;
  font-weight: 900;
  letter-spacing: -0.03em;
  color: var(--nb-ink);
}

.nb-empty p {
  margin: 0;
  max-width: 440px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--label-2);
}

.nb-empty-types {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 6px;
  margin-top: 4px;
  font: 700 11px/1 var(--nb-mono);
  color: #6d6d66;
}

.nb-empty-types span {
  padding: 5px 8px;
  border: 1px solid rgba(18, 18, 16, 0.2);
}

@media (max-width: 1100px) {
  .nb-meta {
    display: none;
  }
}

@media (max-width: 900px) {
  .nb-live {
    display: none;
  }

  .nb-build {
    min-width: 132px;
    padding: 0 16px;
  }
}
</style>

