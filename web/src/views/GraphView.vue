<script setup>
/**
 * 星云知识图谱。
 *
 * 这里不做自己画的 SVG：画布就是 src/nebula.py 生成的那一张交互星云（黑底、发光节点、
 * 拖拽平移、滚轮缩放、悬停提示、类型图例），和后端保持同一份实现，
 * 所以浏览器版和桌面版看起来完全一致。Vue 只负责外面那条工具栏和「更多」弹层。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import GraphSourcePanel from '../components/GraphSourcePanel.vue'
import { activeKbName, loadGraph, metrics, state } from '../store'

const router = useRouter()

const graph = computed(() => state.graph || { entities: [], relations: [], stats: {} })
const entities = computed(() => graph.value.entities || [])
const relations = computed(() => graph.value.relations || [])
const meta = computed(
  () =>
    `${entities.value.length} 实体 · ${relations.value.length} 关系 · ${metrics.value.total} 份文档`,
)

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
      <button class="nb-back" title="返回知识库" @click="router.push('/')">
        <Icon name="arrow-left" :size="16" />
      </button>

      <div class="nb-head">
        <b>星云知识图谱</b>
        <span>{{ activeKbName }} · {{ meta }}</span>
      </div>

      <div class="nb-actions">
        <div class="more-wrap">
          <button class="btn ghost" @click="moreOpen = !moreOpen">
            <Icon name="more" :size="14" />
            <span>更多</span>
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

        <button class="btn primary" :disabled="busy || !metrics.total" @click="build">
          <Icon name="sparkle" :size="14" />
          <span>{{ busy ? '正在构建…' : '构建图谱' }}</span>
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
        <div class="nb-empty-title">这张星云还是空的</div>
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
.nebula {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  border-radius: var(--radius-cards);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  overflow: hidden;
}

.nb-bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: 12px;
  height: 78px;
  padding: 0 22px 0 16px;
}

.nb-back {
  width: 34px;
  height: 34px;
  border-radius: var(--radius-buttons);
  display: grid;
  place-items: center;
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.nb-back:hover {
  background: rgba(0, 0, 0, 0.05);
}

.nb-head {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.nb-head b {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.02em;
}

.nb-head span {
  font-size: 11.5px;
  color: var(--label-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.nb-actions {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
}

.more-wrap {
  position: relative;
}

.more-panel {
  position: absolute;
  top: 44px;
  right: 0;
  width: 320px;
  max-height: 66vh;
  overflow-y: auto;
  padding: 14px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: saturate(180%) blur(20px);
  box-shadow: var(--shadow-2);
  z-index: 20;
  animation: sheet-in 260ms var(--ease-emphasis) backwards;
}

@keyframes sheet-in {
  from {
    opacity: 0;
    transform: translateY(-6px) scale(0.98);
  }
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
  font-size: 11.5px;
  color: var(--label-2);
  margin-bottom: 4px;
}

.more-input {
  width: 100%;
  height: 30px;
  padding: 0 9px;
  border: 1px solid var(--line);
  border-radius: 8px;
  font-size: 12px;
  background: #fff;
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
  border-radius: 6px;
  font-size: 12px;
  color: var(--label);
  text-align: left;
}

.more-row:hover {
  background: var(--fill);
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
  background: var(--line);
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
  padding: 0 18px 18px;
  display: flex;
}

.nb-frame {
  flex: 1;
  width: 100%;
  border: 0;
  border-radius: var(--radius-media);
  background: var(--apple-black);
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.24);
}

.nb-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 24px;
  border-radius: var(--radius-media);
  background: var(--apple-grey);
  text-align: center;
}

.nb-empty-title {
  font-size: 21px;
  font-weight: 600;
  letter-spacing: -0.02em;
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
  margin-top: 6px;
  font-size: 11px;
  color: var(--label-3);
}
</style>
