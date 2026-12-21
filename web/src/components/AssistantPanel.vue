<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { activeKbName, loadOps, metrics, notify, state } from '../store'

const panel = ref('assistant') // assistant | detail
const mode = ref('chat') // chat | skills | agent | flows
const draft = ref('')
const sending = ref(false)
const messages = ref([])
const scroller = ref(null)
const cite = ref(true)
const skills = ref([])
const flows = ref([])
const pickedSkill = ref('')
const pickedFlow = ref('')
const listLoading = ref(false)
const listError = ref('')
const historyOpen = ref(false)
const convs = ref([])
const openedChat = ref(null)
const historyLoading = ref(false)
const historyError = ref('')

const kbName = computed(() => activeKbName.value || '默认知识库')
const connected = computed(() => !!state.health)

/* 两个分段控件共用一个「滑动的底色/下划线」：位置靠 transform 走，
   切换时是滑过去而不是原地闪一下——就是 design.md 里那套 500ms 缓入缓出。 */
const segEl = ref(null)
const tabsEl = ref(null)
const segInk = ref({ transform: 'translateX(0)', width: '0' })
const tabInk = ref({ transform: 'translateX(0)', width: '0' })

function measureInk() {
  const seg = segEl.value
  if (seg) {
    const on = seg.querySelector('button.is-on')
    if (on) segInk.value = { transform: `translateX(${on.offsetLeft}px)`, width: `${on.offsetWidth}px` }
  }
  const tabs = tabsEl.value
  if (tabs) {
    const on = tabs.querySelector('.tab.is-on')
    if (on) tabInk.value = { transform: `translateX(${on.offsetLeft}px)`, width: `${on.offsetWidth}px` }
  }
}

onMounted(() => {
  measureInk()
  window.addEventListener('resize', measureInk)
})

onBeforeUnmount(() => window.removeEventListener('resize', measureInk))

watch([mode, panel, historyOpen, () => state.assistantCollapsed], () => nextTick(measureInk))

/** 收起 / 展开右侧助手：记到 localStorage，刷新后保持 */
function toggleAssistant() {
  state.assistantCollapsed = !state.assistantCollapsed
  try {
    localStorage.setItem('myrag_assistant_collapsed', state.assistantCollapsed ? '1' : '0')
  } catch (err) {
    /* 隐私模式下写不了也不影响使用 */
  }
}

const welcome = computed(() => {
  const docs = metrics.value.total
  const stale = metrics.value.stale
  const lines = [`你好！我是你的知识库助手。当前知识库包含 ${docs} 个文档，${stale ? `其中 ${stale} 个待重建索引。` : '索引都是最新的。'}`]
  lines.push('你可以向我提问，我会基于知识库内容回答，并标注引用来源。')
  if (stale) lines.push('索引还没建好。先在左下角「检索与索引」里重建一次，回答会更准。')
  return lines.join('\n\n')
})

const suggestions = [
  '总结一下知识库中的文档内容',
  '查找软件分类相关的资料',
  '文档里有哪些接口说明？',
  '生成一份项目文档的结构大纲',
]

const agentSuggestions = [
  '把知识库里的接口整理成一张表',
  '哪些文档提到了 VR 实训',
  '根据文档画一张系统结构说明',
]

watch(panel, (v) => {
  if (v === 'detail' && !state.ops) loadOps()
})

/** 技能 / 工作流都是真接口，切到对应 tab 才拉，省一次启动请求 */
watch(mode, async (value) => {
  if (value === 'skills' && !skills.value.length) await loadSkills()
  if (value === 'flows' && !flows.value.length) await loadFlows()
})

async function loadSkills() {
  listLoading.value = true
  listError.value = ''
  try {
    const data = await api.get('/skills')
    skills.value = data.skills || []
  } catch (err) {
    listError.value = err.message
  } finally {
    listLoading.value = false
  }
}

async function loadFlows() {
  listLoading.value = true
  listError.value = ''
  try {
    const data = await api.get('/workflows')
    flows.value = data.workflows || []
  } catch (err) {
    listError.value = err.message
  } finally {
    listLoading.value = false
  }
}

async function scrollDown() {
  await nextTick()
  const el = scroller.value
  if (el) el.scrollTop = el.scrollHeight
}

async function send(text) {
  const question = (text ?? draft.value).trim()
  if (!question || sending.value) return
  if (mode.value === 'skills' && !pickedSkill.value) {
    notify('先在下面选一个技能')
    return
  }
  if (mode.value === 'flows' && !pickedFlow.value) {
    notify('先在下面选一个工作流')
    return
  }
  draft.value = ''
  messages.value.push({ role: 'user', text: question })
  sending.value = true
  scrollDown()
  // 设置页里保存的检索参数：召回片段数 / 相关度阈值 / 检索架构
  const tuning = state.settings && state.settings.retrieval
  const tunePayload = tuning
    ? { top_k: tuning.top_k, min_score: tuning.min_score, mode: tuning.mode }
    : {}
  try {
    if (mode.value === 'agent') {
      const res = await api.post('/agent', {
        question,
        ...(tuning ? { top_k: tuning.top_k, min_score: tuning.min_score } : {}),
      })
      messages.value.push({
        role: 'ai',
        text: res.answer || '（没有拿到回答）',
        sources: res.sources || [],
        note: `调用 ${(res.trace || []).length} 个工具 · ${res.steps || 0} 步`,
      })
    } else if (mode.value === 'skills') {
      const res = await api.post('/skills/run', {
        skill: pickedSkill.value,
        values: { question },
      })
      messages.value.push({
        role: 'ai',
        text: res.answer || res.output || '（没有拿到回答）',
        sources: res.sources || [],
        note: `技能 · ${skillName(pickedSkill.value)}`,
      })
    } else if (mode.value === 'flows') {
      const res = await api.post('/workflows/run', { id: pickedFlow.value, input: question })
      messages.value.push({
        role: 'ai',
        text: res.output || '（没有输出）',
        sources: res.sources || [],
        note: `工作流 · ${flowName(pickedFlow.value)}`,
      })
    } else {
      const res = await api.query(question, {
        ...(cite.value ? {} : { no_citations: true }),
        ...tunePayload,
      })
      messages.value.push({
        role: 'ai',
        text: res.answer || '（没有拿到回答）',
        sources: res.sources || res.hits || [],
      })
    }
  } catch (err) {
    messages.value.push({ role: 'ai', text: `出错了：${err.message}`, error: true })
  } finally {
    sending.value = false
    scrollDown()
  }
}

/* ---------------------------------------------- 历史会话（只读回看） */
async function openHistory() {
  historyOpen.value = true
  openedChat.value = null
  historyLoading.value = true
  historyError.value = ''
  try {
    const data = await api.get('/chats')
    convs.value = data.conversations || []
  } catch (err) {
    historyError.value = err.message
  } finally {
    historyLoading.value = false
  }
}

function closeHistory() {
  historyOpen.value = false
  openedChat.value = null
}

async function openChat(id) {
  historyLoading.value = true
  historyError.value = ''
  try {
    const data = await api.get(`/chats/${id}`)
    openedChat.value = data.conversation
  } catch (err) {
    historyError.value = err.message
  } finally {
    historyLoading.value = false
  }
}

function shortTime(ts) {
  if (!ts) return ''
  const diff = Date.now() / 1000 - Number(ts)
  if (diff < 3600) return `${Math.max(1, Math.round(diff / 60))} 分钟前`
  if (diff < 86400) return `${Math.round(diff / 3600)} 小时前`
  return `${Math.round(diff / 86400)} 天前`
}

function skillName(id) {  return skills.value.find((item) => item.id === id)?.name || id
}

function flowName(id) {
  return flows.value.find((item) => item.id === id)?.name || id
}

function reset() {
  messages.value = []
}
</script>

<template>
  <aside class="aside" :class="{ 'is-collapsed': state.assistantCollapsed }">
    <!-- 收起态：一条窄栏，点一下黑钻按钮把助手展开 -->
    <div v-if="state.assistantCollapsed" class="dock">
      <button class="dock-btn" title="展开 AI 助手" aria-label="展开 AI 助手" @click="toggleAssistant">
        <span class="dock-badge"><Icon name="sparkle" :size="15" /></span>
        <span class="dock-label">AI 助手</span>
      </button>
    </div>

    <div v-else class="assist-inner">
    <!-- 右上角：收起按钮 + 面板切换 -->
    <div class="switch-row">
      <button class="icon-btn collapse-btn" title="收起 AI 助手" aria-label="收起 AI 助手" @click="toggleAssistant">
        <Icon name="chevron-right" :size="15" />
      </button>
      <div class="seg" ref="segEl">
        <i class="seg-ink" :style="segInk" />
        <button :class="{ 'is-on': panel === 'assistant' }" @click="panel = 'assistant'">助手</button>
        <button :class="{ 'is-on': panel === 'detail' }" @click="panel = 'detail'">详情</button>
      </div>
    </div>

    <template v-if="panel === 'assistant'">
      <div class="who">
        <div class="ai-ava"><Icon name="sparkle" :size="14" /></div>
        <div class="who-text">
          <div class="who-name">AI 助手</div>
          <div class="who-sub">
            <i class="live" :class="{ off: !connected }" />
            已连接到：{{ kbName }}
          </div>
        </div>
        <button class="icon-btn" title="历史会话" @click="openHistory">
          <Icon name="history" :size="15" />
        </button>
        <button class="icon-btn" title="新会话" @click="reset">
          <Icon name="plus" :size="15" />
        </button>
      </div>

      <!-- 历史会话：列出本库的对话，点开只读回看 -->
      <div v-if="historyOpen" class="history">
        <div class="history-head">
          <button class="icon-btn" title="返回" @click="closeHistory">
            <Icon name="chevron-left" :size="14" />
          </button>
          <span class="ellipsis">{{ openedChat ? openedChat.title || '历史对话' : '历史会话' }}</span>
          <span class="history-count">{{ openedChat ? (openedChat.messages || []).length + ' 条' : convs.length + ' 个' }}</span>
        </div>

        <div class="history-body">
          <template v-if="openedChat">
            <div v-for="(msg, i) in openedChat.messages" :key="i" class="msg" :class="msg.role === 'user' ? 'user' : 'ai'">
              <div v-if="msg.role !== 'user'" class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
              <div class="bubble">
                <p v-for="(line, j) in String(msg.content || msg.text || '').split('\n')" :key="j">{{ line }}</p>
              </div>
            </div>
            <div v-if="!(openedChat.messages || []).length" class="empty-line">这段对话没有内容。</div>
          </template>

          <template v-else>
            <div v-if="historyLoading" class="empty-line">正在读取历史会话…</div>
            <div v-else-if="historyError" class="empty-line">{{ historyError }}</div>
            <template v-else>
              <button v-for="conv in convs" :key="conv.id" class="list-row" @click="openChat(conv.id)">
                <span class="row-name ellipsis">{{ conv.title || '未命名对话' }}</span>
                <span class="row-desc">{{ conv.messages || 0 }} 条 · {{ shortTime(conv.updated) }}</span>
              </button>
              <div v-if="!convs.length" class="empty-line">还没有历史对话，问一句就会自动存下来。</div>
            </template>
          </template>
        </div>
      </div>

      <div v-if="!historyOpen" class="tabs" ref="tabsEl">
        <i class="tab-ink" :style="tabInk" />
        <button class="tab" :class="{ 'is-on': mode === 'chat' }" @click="mode = 'chat'">问答</button>
        <button class="tab" :class="{ 'is-on': mode === 'skills' }" @click="mode = 'skills'">技能</button>
        <button class="tab" :class="{ 'is-on': mode === 'agent' }" @click="mode = 'agent'">Agent</button>
        <button class="tab" :class="{ 'is-on': mode === 'flows' }" @click="mode = 'flows'">工作流</button>
      </div>

      <div v-if="!historyOpen" ref="scroller" class="chat">
        <template v-if="mode === 'chat' || mode === 'agent'">
          <template v-if="!messages.length">
            <template v-if="mode === 'chat'">
              <div class="msg">
                <div class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
                <div class="msg-body">
                  <div class="bubble">
                    <p v-for="(line, i) in welcome.split('\n\n')" :key="i">{{ line }}</p>
                  </div>
                  <button class="refresh-link" @click="reset">
                    <Icon name="refresh" :size="12" />
                    刷新
                  </button>
                </div>
              </div>

              <div class="sug-title">你可以试试</div>
              <button v-for="item in suggestions" :key="item" class="sug" @click="send(item)">
                <Icon name="chevron-right" :size="13" class="chev" />
                <span>{{ item }}</span>
              </button>
            </template>

            <template v-else>
              <div class="msg">
                <div class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
                <div class="bubble">
                  <p>Agent 模式：我会自己决定要不要检索、查图谱或调工具，再把答案和轨迹一起给你。</p>
                </div>
              </div>
              <div class="sug-title">你可以试试</div>
              <button v-for="item in agentSuggestions" :key="item" class="sug" @click="send(item)">
                <Icon name="chevron-right" :size="13" class="chev" />
                <span>{{ item }}</span>
              </button>
            </template>
          </template>

          <template v-else>
            <div v-for="(msg, i) in messages" :key="i" class="msg" :class="msg.role">
              <div v-if="msg.role === 'ai'" class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
              <div class="bubble" :class="{ bad: msg.error }">
                <p v-for="(line, j) in msg.text.split('\n')" :key="j">{{ line }}</p>
                <div v-if="msg.note" class="msg-note">{{ msg.note }}</div>
                <div v-if="msg.sources && msg.sources.length" class="cites">
                  引用资料 · {{ msg.sources.length }} 段
                </div>
              </div>
            </div>
            <div v-if="sending" class="msg ai">
              <div class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
              <div class="bubble thinking">{{ mode === 'agent' ? '正在思考并调用工具…' : '正在检索并作答…' }}</div>
            </div>
          </template>
        </template>

        <!-- 技能：选一个技能，接着在输入框里提问 -->
        <template v-else-if="mode === 'skills'">
          <div class="list-title">技能 · 共 {{ skills.length }} 个</div>
          <div v-if="listLoading" class="empty-line">正在读取技能…</div>
          <div v-else-if="listError" class="empty-line">{{ listError }}</div>
          <template v-else>
            <button
              v-for="item in skills"
              :key="item.id"
              class="list-row"
              :class="{ 'is-on': pickedSkill === item.id }"
              @click="pickedSkill = item.id"
            >
              <span class="row-name">{{ item.name }}</span>
              <span class="row-desc">{{ item.description || item.category }}</span>
            </button>
            <div v-if="!skills.length" class="empty-line">还没有技能，在 skills/ 目录放 skill.json 即可。</div>

            <template v-if="messages.length">
              <div class="list-title" style="margin-top: 12px">刚才的结果</div>
              <div v-for="(msg, i) in messages" :key="i" class="msg" :class="msg.role">
                <div v-if="msg.role === 'ai'" class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
                <div class="bubble" :class="{ bad: msg.error }">
                  <p v-for="(line, j) in msg.text.split('\n')" :key="j">{{ line }}</p>
                  <div v-if="msg.note" class="msg-note">{{ msg.note }}</div>
                </div>
              </div>
            </template>
          </template>
        </template>

        <!-- 工作流：选一条链，输入作为起始输入 -->
        <template v-else>
          <div class="list-title">工作流 · 共 {{ flows.length }} 条</div>
          <div v-if="listLoading" class="empty-line">正在读取工作流…</div>
          <div v-else-if="listError" class="empty-line">{{ listError }}</div>
          <template v-else>
            <button
              v-for="item in flows"
              :key="item.id"
              class="list-row"
              :class="{ 'is-on': pickedFlow === item.id }"
              @click="pickedFlow = item.id"
            >
              <span class="row-name">{{ item.name }}</span>
              <span class="row-desc">{{ item.description || `${(item.steps || []).length} 步` }}</span>
            </button>
            <div v-if="!flows.length" class="empty-line">还没有工作流，先到管理端编排一条。</div>

            <template v-if="messages.length">
              <div class="list-title" style="margin-top: 12px">刚才的结果</div>
              <div v-for="(msg, i) in messages" :key="i" class="msg" :class="msg.role">
                <div v-if="msg.role === 'ai'" class="ai-ava small"><Icon name="sparkle" :size="12" /></div>
                <div class="bubble" :class="{ bad: msg.error }">
                  <p v-for="(line, j) in msg.text.split('\n')" :key="j">{{ line }}</p>
                  <div v-if="msg.note" class="msg-note">{{ msg.note }}</div>
                </div>
              </div>
            </template>
          </template>
        </template>
      </div>

      <div v-if="!historyOpen" class="composer">
        <div class="cite-row">
          <button class="switch" :class="{ 'is-on': cite }" @click="cite = !cite"><i /></button>
          <span class="cite-label">引用</span>
          <span class="cite-hint">基于知识库内容作答，逐句标注出处</span>
        </div>

        <div class="input-row">
          <input
            v-model="draft"
            class="ask"
            placeholder="针对你的文档提问..."
            :disabled="sending"
            @keyup.enter="send()"
          />
          <button class="send" :class="{ ready: draft.trim() }" :disabled="!draft.trim() || sending" @click="send()">
            <Icon name="send" :size="14" />
          </button>
        </div>

        <div class="disclaimer">AI 生成内容可能有误，请对照引用资料核对原文</div>
      </div>
    </template>

    <!-- 详情：知识库现状 -->
    <div v-else class="detail">
      <div class="detail-title">{{ kbName }}</div>
      <div class="detail-sub">当前知识库的运行状态</div>
      <div class="d-kv"><span>文档</span><b>{{ metrics.total }}</b></div>
      <div class="d-kv"><span>已索引</span><b>{{ metrics.indexed }}</b></div>
      <div class="d-kv"><span>待重建</span><b>{{ metrics.stale }}</b></div>
      <div class="d-kv"><span>片段</span><b>{{ metrics.chunks }}</b></div>
      <div class="d-kv"><span>向量模型</span><b>{{ state.health?.embedding_model || '—' }}</b></div>
      <div class="d-kv"><span>生成模型</span><b>{{ state.health?.llm_model || '—' }}</b></div>
      <div class="d-kv"><span>存储</span><b>{{ state.health?.storage?.backend || '—' }}</b></div>
      <div class="d-kv"><span>索引健康分</span><b>{{ state.ops?.health ?? '—' }} {{ state.ops?.grade ? '· ' + state.ops.grade : '' }}</b></div>
      <button class="btn" style="margin-top: 14px; width: 100%" @click="loadOps">刷新状态</button>
    </div>
    </div>
  </aside>
</template>

<style scoped>
.aside {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-radius: var(--radius-shell);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  overflow: hidden;
}

/* 展开态内层固定最小内容宽度：收展滑动的瞬间文字按最终宽度排好，
   由外层 overflow:hidden 像拉帘一样露出来，不在中间态反复换行 */
.assist-inner {
  flex: 1;
  min-height: 0;
  min-width: 380px;
  display: flex;
  flex-direction: column;
}

.switch-row {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  padding: 16px 18px 6px;
}

.collapse-btn {
  width: 30px;
  height: 30px;
  margin-right: auto;
  color: var(--label-3);
}

/* 收起态窄栏：黑钻按钮 + 竖排文字，点哪里都能展开 */
.aside.is-collapsed {
  align-items: center;
  padding-top: 14px;
}

.dock {
  display: flex;
  justify-content: center;
  width: 100%;
}

.dock-btn {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  width: 44px;
  padding: 8px 0 12px;
  border-radius: 14px;
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.dock-btn:hover {
  background: rgba(0, 0, 0, 0.04);
}

.dock-badge {
  width: 32px;
  height: 32px;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--apple-black);
  color: #fff;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.18);
  transition: transform var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis);
}

.dock-btn:hover .dock-badge {
  transform: translateY(-1px);
  box-shadow: 0 6px 16px rgba(0, 0, 0, 0.22);
}

.dock-btn:active .dock-badge {
  transform: scale(0.9);
}

.dock-label {
  writing-mode: vertical-rl;
  font-size: 11px;
  font-weight: 500;
  letter-spacing: 0.14em;
  color: var(--label-3);
  user-select: none;
  transition: color var(--dur-base) var(--ease-emphasis);
}

.dock-btn:hover .dock-label {
  color: var(--label-2);
}

/* 助手身份：一行黑标 + 在线状态 */
.who {
  flex: none;
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 6px 20px 12px;
}

.ai-ava {
  width: 32px;
  height: 32px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--apple-black);
  color: #fff;
}

.ai-ava.small {
  width: 26px;
  height: 26px;
  border-radius: 9px;
  margin-top: 2px;
}

.who-text {
  min-width: 0;
}

.who-name {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  line-height: 1.35;
}

.who-sub {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 1px;
  font-size: 11.5px;
  color: var(--label-3);
}

.live {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--success-green);
}

.live.off {
  background: rgba(0, 0, 0, 0.18);
}

.who .icon-btn {
  width: 30px;
  height: 30px;
  color: var(--label-3);
}

.who .icon-btn:first-of-type {
  margin-left: auto;
}

/* 模式切换：细下划线，苹果的标签页 */
.tabs {
  position: relative;
  flex: none;
  display: flex;
  gap: 24px;
  height: 42px;
  padding: 0 20px;
  border-bottom: 1px solid var(--line);
}

/* 蓝色下划线：跟着选中项滑过去 */
.tab-ink {
  position: absolute;
  bottom: 0;
  left: 0;
  height: 2px;
  border-radius: 2px;
  background: var(--system-blue);
  transition: transform 380ms var(--ease-move), width 380ms var(--ease-move);
  pointer-events: none;
}

.tab {
  position: relative;
  height: 42px;
  font-size: 13px;
  font-weight: 400;
  color: var(--label-2);
  transition: color var(--dur-base) var(--ease-emphasis);
}

.tab:hover {
  color: var(--label);
}

.tab.is-on {
  color: var(--label);
  font-weight: 500;
}

.chat {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 18px 20px 14px;
}

.msg {
  display: flex;
  gap: 9px;
  align-items: flex-start;
}

.msg-body {
  min-width: 0;
  flex: 1;
}

.msg.user .msg-body {
  flex: none;
  max-width: 82%;
}

.msg.user {
  justify-content: flex-end;
  margin-top: 14px;
}

.bubble {
  min-width: 0;
  padding: 12px 15px;
  border-radius: var(--radius-lg);
  background: var(--apple-grey);
  font-size: 13.5px;
  line-height: 1.62;
  letter-spacing: -0.005em;
}

.msg.ai > .bubble {
  flex: 1;
  border-top-left-radius: 6px;
}

.bubble p {
  margin: 0 0 10px;
}

.bubble p:last-of-type {
  margin-bottom: 0;
}

.bubble.bad {
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
}

.bubble.thinking {
  color: var(--label-2);
}

.msg.user .bubble {
  max-width: 78%;
  background: var(--system-blue);
  color: #fff;
  border-top-right-radius: 6px;
}

.refresh-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-top: 10px;
  font-size: 11.5px;
  color: var(--label-3);
  transition: color var(--dur-micro) var(--ease-emphasis);
}

.refresh-link:hover {
  color: var(--label);
}

.cites {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid rgba(0, 0, 0, 0.07);
  font-size: 11.5px;
  color: var(--system-blue);
}

.sug-title {
  margin: 22px 0 4px;
  font-size: 11px;
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--label-3);
}

.sug {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 46px;
  border-bottom: 1px solid var(--line);
  font-size: 13.5px;
  color: var(--label);
  text-align: left;
  transition: color var(--dur-base) var(--ease-emphasis), padding-left var(--dur-base) var(--ease-emphasis);
}

.sug:hover {
  color: var(--system-blue);
  padding-left: 4px;
}

.sug .chev {
  color: rgba(0, 0, 0, 0.2);
  flex: none;
}

.sug:hover .chev {
  color: var(--system-blue);
}

.composer {
  flex: none;
  padding: 0 20px 6px;
  border-top: 1px solid var(--line);
}

/* ------------------------------------------------ 历史会话 */
.history {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--line);
}

.history-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 6px;
  height: 46px;
  padding: 0 14px 0 8px;
  border-bottom: 1px solid var(--line);
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
}

.history-count {
  margin-left: auto;
  font-size: 11.5px;
  font-weight: 400;
  color: var(--label-3);
}

.history-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 14px 20px 20px;
}

/* ------------------------------------------------ 技能 / 工作流 列表 */
.list-title {
  padding: 4px 2px 10px;
  font-size: 11px;
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--label-3);
}

.list-tip {
  padding: 10px 12px;
  border-radius: var(--radius);
  background: var(--apple-grey);
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.list-row {
  display: flex;
  flex-direction: column;
  gap: 3px;
  width: 100%;
  padding: 11px 12px;
  border-radius: var(--radius);
  text-align: left;
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.list-row + .list-row {
  margin-top: 2px;
}

.list-row:hover {
  background: var(--apple-grey);
}

.list-row.is-on {
  background: rgba(0, 113, 227, 0.09);
}

.row-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
}

.row-desc {
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--label-3);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.empty-line {
  padding: 12px 2px;
  font-size: 12px;
  color: var(--label-3);
}

.msg-note {
  margin-top: 8px;
  font-size: 11px;
  color: var(--label-3);
}

/* ------------------------------------------------ 输入区 */
.cite-row {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 40px;
}

.switch {
  width: 32px;
  height: 19px;
  flex: none;
  padding: 2px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.16);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.switch i {
  display: block;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
  transition: transform var(--dur-base) var(--ease-emphasis);
}

.switch.is-on {
  background: var(--system-blue);
}

.switch.is-on i {
  transform: translateX(13px);
}

.cite-label {
  font-size: 12.5px;
  color: var(--label);
}

.cite-hint {
  margin-left: auto;
  font-size: 11px;
  color: var(--label-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.input-row {
  position: relative;
  margin-top: 4px;
}

.ask {
  width: 100%;
  height: 46px;
  padding: 0 52px 0 16px;
  border: 1px solid transparent;
  border-radius: var(--radius-buttons);
  outline: none;
  font-size: 13.5px;
  background: var(--apple-grey);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    border-color var(--dur-base) var(--ease-emphasis), box-shadow var(--dur-base) var(--ease-emphasis);
}

.ask::placeholder {
  color: var(--label-3);
}

.ask:focus {
  background: #fff;
  border-color: rgba(0, 113, 227, 0.6);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}

.send {
  position: absolute;
  right: 7px;
  top: 50%;
  transform: translateY(-50%);
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.08);
  color: var(--label-3);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis), transform var(--dur-base) var(--ease-emphasis);
}

.send.ready {
  background: var(--system-blue);
  color: #fff;
  box-shadow: 0 4px 14px rgba(0, 113, 227, 0.3);
}

.send.ready:hover {
  transform: translateY(-50%) scale(1.06);
}

.disclaimer {
  padding: 8px 0 10px;
  text-align: center;
  font-size: 10.5px;
  color: var(--label-3);
}

/* 详情面板 */
.detail {
  padding: 6px 20px 20px;
  overflow-y: auto;
}

.detail-title {
  margin-top: 8px;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.02em;
}

.detail-sub {
  margin: 3px 0 16px;
  font-size: 12px;
  color: var(--label-3);
}

.d-kv {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  padding: 11px 0;
  border-top: 1px solid var(--line);
  font-size: 12.5px;
  color: var(--label-2);
}

.d-kv b {
  font-weight: 500;
  color: var(--label);
  text-align: right;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
