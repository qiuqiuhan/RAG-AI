<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import SideNav from './components/SideNav.vue'
import AssistantPanel from './components/AssistantPanel.vue'
import { activeKbName, loadWorkspace, metrics, state } from './store'

const route = useRoute()
const router = useRouter()
const full = computed(() => Boolean(route.meta.full))

/* 侧栏里从上到下的页面顺序：切页时按这个顺序决定滑入方向，
   去更靠后的页面从右侧滑入，回更靠前的页面从左侧滑入（HIG 的空间一致性）。 */
const PAGE_ORDER = ['library', 'stats', 'manage', 'graph', 'settings', 'system']
const pageShift = ref('0px')

router.beforeEach((to, from) => {
  const a = PAGE_ORDER.indexOf(from.name)
  const b = PAGE_ORDER.indexOf(to.name)
  pageShift.value = a === -1 || b === -1 || a === b ? '0px' : b > a ? '18px' : '-18px'
})

onMounted(loadWorkspace)

const llm = computed(() => state.health?.llm_model || '—')
</script>

<template>
  <div class="shell">
    <div v-if="state.error" class="err-strip">
      <span>⚠</span>
      <span>{{ state.error }}</span>
      <button class="btn ghost" style="margin-left: auto; height: 24px" @click="loadWorkspace">重试</button>
    </div>

    <div class="work" :class="{ 'is-full': full, 'is-rail': state.rail, 'is-assist-off': state.assistantCollapsed }">
      <SideNav />

      <main class="main" :style="{ '--page-shift': pageShift }">
        <!-- 切页动效见 styles.css 的 .page-*：只动 transform/opacity，方向由 pageShift 决定 -->
        <router-view v-slot="{ Component }">
          <transition name="page">
            <component :is="Component" />
          </transition>
        </router-view>
      </main>

      <AssistantPanel v-if="!full" />
    </div>

    <footer class="statusbar">
      <span>{{ activeKbName || '默认知识库' }}</span>
      <span>{{ metrics.total }} 篇文档</span>
      <span>{{ metrics.chunks }} 个切片</span>
      <span>{{ llm }}</span>
      <span v-if="metrics.stale" class="stale">
        <i />
        {{ metrics.stale }} 篇待重建
      </span>
    </footer>
  </div>

  <div class="toast" :class="{ show: state.toast }">{{ state.toast }}</div>
</template>

<style scoped>
.shell {
  position: relative;
}

.err-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 36px;
  margin-bottom: 12px;
  padding: 0 14px;
  border-radius: 999px;
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
  font-size: 12.5px;
}

/* 底部状态条：贴画布，不抢白卡的边 */
.statusbar {
  flex: none;
  height: 40px;
  display: flex;
  align-items: center;
  gap: 22px;
  padding: 0 10px;
  font-size: 11.5px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  letter-spacing: 0;
}

.statusbar > span + span {
  position: relative;
}

.statusbar > span + span::before {
  content: "";
  position: absolute;
  left: -11px;
  top: 50%;
  width: 1px;
  height: 10px;
  margin-top: -5px;
  background: rgba(0, 0, 0, 0.12);
}

.statusbar .stale {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: #a86200;
}

.statusbar .stale i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #ff9500;
}
</style>
