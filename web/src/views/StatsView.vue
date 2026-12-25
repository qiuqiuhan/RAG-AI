<script setup>
import { computed } from 'vue'
import { humanSize } from '../api'
import Icon from '../components/Icon.vue'
import { TYPE_META, activeKbName, loadWorkspace, metrics, state } from '../store'

const stats = computed(() => state.stats || {})
const graphStats = computed(() => state.graph?.stats || {})

const types = computed(() => {
  const raw = stats.value.types || {}
  const total = Object.values(raw).reduce((sum, n) => sum + n, 0) || 1
  return Object.entries(raw)
    .map(([key, count]) => ({
      key,
      label: (TYPE_META[key] || {}).label || key,
      count,
      pct: Math.round((count / total) * 100),
    }))
    .sort((a, b) => b.count - a.count)
})

const usage = computed(() => stats.value.usage || {})
const daily = computed(() => {
  const raw = usage.value.daily || {}
  // 后端按日期倒序给，这里翻成从旧到新，柱状图才符合阅读方向
  const rows = Object.entries(raw)
    .sort(([a], [b]) => a.localeCompare(b))
    .slice(-7)
  const max = Math.max(1, ...rows.map(([, item]) => item.tokens || 0))
  return rows.map(([day, item]) => ({
    day: day.slice(5),
    tokens: item.tokens || 0,
    height: Math.max(4, Math.round(((item.tokens || 0) / max) * 92)),
  }))
})

const coverage = computed(() => {
  const total = metrics.value.total || 0
  if (!total) return 0
  return Math.round(((total - metrics.value.stale) / total) * 100)
})

const largest = computed(() => (stats.value.knowledge?.largest || []).slice(0, 6))
</script>

<template>
  <div class="view doc-view">
    <header class="page-head">
      <div class="page-title">
        <span class="eyebrow">知识库 · {{ activeKbName || '未选择' }}</span>
        <h1>数据统计</h1>
        <p>文档、切片、用量与费用的当前快照</p>
      </div>
      <div class="topbar-actions">
        <button class="btn ghost" @click="loadWorkspace">
          <Icon name="refresh" :size="14" />
          <span>刷新</span>
        </button>
      </div>
    </header>

    <div class="content">
      <div class="stat-grid">
        <div class="stat-card">
          <div class="stat-head"><i class="stat-dot" />文档总数</div>
          <div class="stat-value">{{ metrics.total }}</div>
          <div class="stat-sub">{{ types.length }} 种格式</div>
        </div>
        <div class="stat-card">
          <div class="stat-head"><i class="stat-dot ok" />索引覆盖</div>
          <div class="stat-value">{{ coverage }}%</div>
          <div class="stat-sub">待重建 {{ metrics.stale }} 份</div>
        </div>
        <div class="stat-card">
          <div class="stat-head"><i class="stat-dot" />片段</div>
          <div class="stat-value">{{ metrics.chunks }}</div>
          <div class="stat-sub">{{ humanSize(stats.vector_bytes) }} 向量</div>
        </div>
        <div class="stat-card">
          <div class="stat-head"><i class="stat-dot warn" />存储</div>
          <div class="stat-value">{{ humanSize(stats.storage_bytes) }}</div>
          <div class="stat-sub">{{ state.health?.storage?.label || 'SQLite' }}</div>
        </div>
      </div>

      <div class="cols">
        <section class="panel">
          <h3>文档类型分布</h3>
          <div v-for="row in types" :key="row.key" class="bar-row">
            <span>{{ row.label }}</span>
            <div class="bar"><span :style="{ width: row.pct + '%' }" /></div>
            <span class="num">{{ row.count }}</span>
          </div>
          <div v-if="!types.length" class="empty-line">暂无数据</div>
        </section>

        <section class="panel">
          <h3>知识图谱</h3>
          <div class="kv"><span>实体</span><b>{{ graphStats.entities ?? stats.knowledge?.graph?.entities ?? 0 }}</b></div>
          <div class="kv"><span>关系</span><b>{{ graphStats.relations ?? stats.knowledge?.graph?.relations ?? 0 }}</b></div>
          <div class="kv"><span>已覆盖文档</span><b>{{ graphStats.documents ?? stats.knowledge?.graph?.documents ?? 0 }}</b></div>
          <div class="kv"><span>文档摘要</span><b>{{ stats.knowledge?.summaries?.summarized ?? 0 }} / {{ stats.knowledge?.summaries?.documents ?? 0 }}</b></div>
        </section>
      </div>

      <section class="panel">
        <h3>近 7 天用量</h3>
        <div v-if="daily.length" class="spark">
          <div v-for="day in daily" :key="day.day" class="spark-col" :title="`${day.day} · ${day.tokens} tokens`">
            <div class="spark-bar" :style="{ height: day.height + 'px' }" />
            <span>{{ day.day }}</span>
          </div>
        </div>
        <div v-else class="empty-line">最近 7 天没有调用记录</div>

        <div class="usage">
          <div class="usage-cell"><span>问答次数</span><b>{{ usage.questions ?? 0 }}</b></div>
          <div class="usage-cell"><span>Tokens</span><b>{{ usage.tokens ?? 0 }}</b></div>
          <div class="usage-cell"><span>成本</span><b>$ {{ (usage.cost ?? 0).toFixed(4) }}</b></div>
          <div class="usage-cell">
            <span>检索成功率</span>
            <b>{{ Math.round((usage.retrieval_success_rate ?? 0) * 100) }}%</b>
            <em v-if="usage.queries">
              {{ usage.retrieval_hits || 0 }} / {{ usage.queries }} 次检索有引用<template v-if="usage.cache_hits">，另 {{ usage.cache_hits }} 次走缓存</template>
            </em>
            <em v-else>最近 7 天没有检索记录</em>
          </div>
        </div>
      </section>

      <section class="panel">
        <h3>最大的文档</h3>
        <div v-for="doc in largest" :key="doc.name" class="kv">
          <span class="ellipsis">{{ doc.name }}</span>
          <b>{{ humanSize(doc.size_bytes) }}</b>
        </div>
        <div v-if="!largest.length" class="empty-line">暂无数据</div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.view {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
}

/* 底部贴齐左右两栏白卡：内容不满一屏时整列撑满，滚到底时最后一张卡直接贴主区底边 */
.view > .content {
  flex: 1 0 auto;
  padding-bottom: 0;
}

.content > :last-child {
  flex: 1 0 auto;
}

.cols {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.cols .panel {
  margin-top: 0;
}

.bar-row .num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.kv {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  height: 32px;
  font-size: 12.5px;
  color: var(--label-2);
  border-bottom: 1px solid var(--line);
}

.kv:last-child {
  border-bottom: 0;
}

.kv b {
  font-weight: 600;
  color: var(--label);
  font-variant-numeric: tabular-nums;
}

.ellipsis {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.empty-line {
  font-size: 12px;
  color: var(--label-3);
  padding: 6px 0;
}

.spark {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  height: 118px;
  margin: 6px 0 14px;
  padding: 0 2px 6px;
  border-bottom: 1px solid var(--line);
}

.spark-col {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  flex: 1;
  height: 100%;
}

.spark-bar {
  width: 100%;
  max-width: 28px;
  border-radius: 8px;
  background: var(--system-blue);
  opacity: 0.85;
  transition: opacity var(--dur-base) var(--ease-emphasis);
}

.spark-col:hover .spark-bar {
  opacity: 1;
}

.spark-col span {
  font-size: 10px;
  color: var(--label-3);
}

.usage {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.usage-cell {
  padding: 14px 16px;
  border-radius: var(--radius-lg);
  background: var(--apple-grey);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.usage-cell span {
  font-size: 11.5px;
  color: var(--label-3);
}

.usage-cell b {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
}

/* 检索成功率下面那行明细：只给一个百分数看不出分母是什么，容易误判 */
.usage-cell em {
  font-style: normal;
  font-size: 11px;
  line-height: 1.45;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
}
</style>
