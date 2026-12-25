<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import SideNav from './components/SideNav.vue'
import AssistantPanel from './components/AssistantPanel.vue'
import DocumentViewer from './components/DocumentViewer.vue'
import Icon from './components/Icon.vue'
import { activeKbName, closeViewer, loadWorkspace, metrics, state, toggleStage } from './store'

const route = useRoute()
const router = useRouter()
const full = computed(() => Boolean(route.meta.full))

/* 侧栏里从上到下的页面顺序：切页时按这个顺序决定滑入方向，
   去更靠后的页面从右侧滑入，回更靠前的页面从左侧滑入（HIG 的空间一致性）。 */
const PAGE_ORDER = ['library', 'remote', 'stats', 'manage', 'browse', 'graph', 'settings', 'system']
const pageShift = ref('0px')

router.beforeEach((to, from) => {
  const a = PAGE_ORDER.indexOf(from.name)
  const b = PAGE_ORDER.indexOf(to.name)
  pageShift.value = a === -1 || b === -1 || a === b ? '0px' : b > a ? '18px' : '-18px'
})

/* 窄窗口装不下三栏：侧栏 244 + 助手 380 光这两列就超过窗口宽度，
   中间内容区会被 grid 压成 0 —— 表现就是「文档列表不显示、整块空白」。
   这里按宽度先收助手、再收侧栏成图标轨道，把宽度让给内容区；
   窗口拉宽再放回来。用户自己点过收展就尊重用户的选择，不再自动改。
   注意：这几个声明必须写在 onMounted 之前 —— 热更新时 setup 会重跑并立刻
   触发已挂载组件的钩子，声明写在后面对钩子来说就是 TDZ，一碰就报错。 */
const narrowQuery = window.matchMedia('(max-width: 1100px)')
const ultraNarrowQuery = window.matchMedia('(max-width: 900px)')
let autoCollapsedForNarrow = false
let autoRailForNarrow = false

function applyNarrow() {
  if (narrowQuery.matches) {
    if (!state.assistantCollapsed) {
      autoCollapsedForNarrow = true
      state.assistantCollapsed = true
    }
  } else if (autoCollapsedForNarrow) {
    autoCollapsedForNarrow = false
    state.assistantCollapsed = false
  }

  if (ultraNarrowQuery.matches) {
    if (!state.rail) {
      autoRailForNarrow = true
      state.rail = true
    }
  } else if (autoRailForNarrow) {
    autoRailForNarrow = false
    state.rail = false
  }
}

/* 直接打开 / 刷新到某个具体页面（/remote、/stats、/manage……）时，内容区必须是看得见的：
   否则首屏就是「助手大首页」，用户会以为页面白屏或者那一页坏了。
   注意时机：启动默认 stageCollapsed = true（第一屏给助手首页），而 App 挂载时
   vue-router 的初始导航往往还没 resolve，route.name 还是 undefined —— 只在 onMounted
   里判断一次会全部漏掉，必须等 router.isReady() 之后再补一次。 */
function ensureStageVisible() {
  if (route.name && route.name !== 'library' && state.stageCollapsed) toggleStage(false)
}

onMounted(() => {
  loadWorkspace()
  ensureStageVisible()
  router.isReady().then(ensureStageVisible)
  applyNarrow()
  narrowQuery.addEventListener('change', applyNarrow)
  ultraNarrowQuery.addEventListener('change', applyNarrow)
})

onUnmounted(() => {
  narrowQuery.removeEventListener('change', applyNarrow)
  ultraNarrowQuery.removeEventListener('change', applyNarrow)
})

/* 切换页面时收起查看分栏，回到普通三栏布局（本机与远程页面之间切换也一样）；
   启动时的「助手首页」也在这时收回去——点哪个菜单，内容区就跟着回来。
   这里不能要求 prev 有值：首次进入网址（prev = undefined）同样要展开内容区。 */
watch(
  () => route.name,
  (name, prev) => {
    if (!name || name === prev) return
    closeViewer()
    ensureStageVisible()
  },
)

const llm = computed(() => state.health?.llm_model || '—')
</script>

<template>
  <div class="shell">
    <div v-if="state.error" class="err-strip">
      <span>⚠</span>
      <span>{{ state.error }}</span>
      <button class="btn ghost" style="margin-left: auto; height: 24px" @click="loadWorkspace">重试</button>
    </div>

    <div
      class="work"
      :class="{
        'is-full': full,
        'is-rail': state.rail,
        'is-assist-off': state.assistantCollapsed,
        'is-stage-off': state.stageCollapsed,
        'is-viewer': !full && !!state.viewerDoc,
      }"
    >
      <SideNav />

      <!-- 分栏把手：贴在内容区右边缘，点一下把内容区收进左侧、让 AI 助手铺满 -->
      <button
        v-if="!full"
        class="stage-grip"
        :class="{ 'is-off': state.stageCollapsed }"
        :title="state.stageCollapsed ? '展开内容区' : '收起内容区，让 AI 助手铺满'"
        :aria-label="state.stageCollapsed ? '展开内容区' : '收起内容区，让 AI 助手铺满'"
        :aria-expanded="!state.stageCollapsed"
        @click="toggleStage()"
      >
        <Icon :name="state.stageCollapsed ? 'chevron-right' : 'chevron-left'" :size="13" />
      </button>

      <div class="stage" :class="{ 'is-split': !full && !!state.viewerDoc }">
        <main class="main" :class="{ 'is-split': !!state.viewerDoc }" :style="{ '--page-shift': pageShift }">
          <!-- 切页动效见 styles.css 的 .page-*：只动 transform/opacity，方向由 pageShift 决定。
               duration 写死是必须的：入场从 opacity:0 开始，只靠 transitionend 收尾的话，
               窗口在后台/最小化、或掉帧时事件可能永远不来，新页面就会永远停在 opacity:0
               （表现就是内容区一片空白，但 DOM 里明明有内容）。 -->
          <router-view v-slot="{ Component }">
            <transition name="page" :duration="420">
              <component :is="Component" />
            </transition>
          </router-view>
        </main>

        <!-- 文档查看始终在舞台上，收起时宽度滑到 0，展开时与页面一分为二 -->
        <DocumentViewer v-if="!full" />
      </div>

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

/* 分栏把手：一条竖向小胶囊，宽度收在两栏之间的缝隙（--gap）里居中。
   之前是 28px 圆钮、半径压在内容区右边缘上，会盖住内容最右侧 14px——
   卡片圆角、图标列、文档栏滚动条都被它吃掉一块，看着就是「样式重叠」。 */
.stage-grip {
  position: absolute;
  top: 50%;
  right: calc(var(--aside-w) + var(--gap) / 2 - 8px);
  z-index: 6;
  width: 16px;
  height: 42px;
  display: grid;
  place-items: center;
  border-radius: 999px;
  background: var(--card-white);
  color: var(--label-2);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.1), 0 0 0 0.5px rgba(0, 0, 0, 0.06);
  opacity: 0.72;
  transform: translateY(-50%);
  transition: right 480ms var(--ease-move), left 480ms var(--ease-move),
    opacity var(--dur-base) var(--ease-emphasis), color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis),
    transform var(--dur-fluid, 0.24s) var(--ease-emphasis);
}

/* 只有 16px 宽不好点：用伪元素把可点区域向外撑一点（26px 宽），视觉不变。
   只往缝里多伸一点，别盖到内容区的点击区上。 */
.stage-grip::after {
  content: '';
  position: absolute;
  inset: -4px -5px;
  border-radius: 999px;
}

.stage-grip:hover {
  opacity: 1;
  color: var(--system-blue);
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.14), 0 0 0 0.5px rgba(0, 113, 227, 0.3);
}

.stage-grip:active {
  transform: translateY(-50%) scale(0.92);
}

/* 打开「查看文档」后，文档栏右边缘是一条细滚动条；把手已经是竖条且落在缝隙里，
   这里不需要再单独改形，只保留这条注释说明为什么不再有 is-viewer 覆盖规则。 */

/* 收起态：把手退淡但留在界面上 —— 助手头部虽然也有「展开内容区」，
   可一旦助手那块渲染出问题，把手就是唯一能把内容区拉回来的入口，
   宁可多留一个淡一点的拉手，也不要让用户面对一整片空白无处可点。
   收起时内容区宽度为 0，右边缘已经没有意义，把手改贴「侧栏 - 助手」之间的缝隙。 */
.stage-grip.is-off {
  right: auto;
  left: calc(var(--rail-w) + var(--gap) / 2 - 8px);
  opacity: 0.55;
  visibility: visible;
  pointer-events: auto;
  z-index: 6;
  transform: translateY(-50%) scale(0.92);
}

.stage-grip.is-off:hover {
  opacity: 1;
  transform: translateY(-50%) scale(1);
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
