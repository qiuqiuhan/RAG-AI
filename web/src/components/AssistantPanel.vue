<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from './Icon.vue'
import AssistantThread from './AssistantThread.vue'
import { api } from '../api'
import { activeKbName, loadOps, metrics, noteManualAssistantToggle, notify, refreshHealth, state, toggleStage } from '../store'

const router = useRouter()
const panel = ref('assistant') // assistant | detail
const mode = ref('chat') // chat | skills | agent | flows
const draft = ref('')
const scroller = ref(null)
const cite = ref(true)
const skills = ref([])
const flows = ref([])
const pickedSkill = ref('')
const pickedFlow = ref('')
const skillValues = reactive({})
const listLoading = ref(false)
const listError = ref('')
const historyOpen = ref(false)
const convs = ref([])
const openedChat = ref(null)
const historyLoading = ref(false)
const historyError = ref('')

/* 四个界面共用的标签定义：图标 + 文案，标签栏与无障碍 id 都从这里生成 */
const TABS = [
  { key: 'chat', label: '问答', icon: 'chat' },
  { key: 'skills', label: '技能', icon: 'wand' },
  { key: 'agent', label: 'Agent', icon: 'sparkle' },
  { key: 'flows', label: '工作流', icon: 'flow' },
]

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

watch([mode, panel, historyOpen, () => state.assistantCollapsed, () => state.stageCollapsed], () =>
  nextTick(measureInk),
)

/** 内容区收起后助手接管整块宽度，切到「大尺寸」版式 */
const wide = computed(() => !!state.stageCollapsed)

/** 大尺寸首页：还没开始对话，先给一个能直接打字的落点（技能/工作流仍用列表版） */
const bigHome = computed(
  () =>
    wide.value &&
    !historyOpen.value &&
    !messages.value.length &&
    (mode.value === 'chat' || mode.value === 'agent'),
)

/** 大尺寸输入框的占位：比窄栏多写一句，提示这里能直接开始 */
const widePlaceholder = computed(() =>
  mode.value === 'agent'
    ? '描述你想完成的任务，我会自己检索、调技能、产出文档'
    : '今天帮你做些什么？问我知识库里的任何内容，回答会标出出处',
)

/** 当前生成模型，显示在大输入框右下角（和设置页保持同一个来源） */
const modelName = computed(() => state.health?.llm_model || '—')

/* ---------------------------------------------- 模型切换 / 添加
   大输入框右下角那个模型胶囊：点开是档案列表，选一个立即生效；
   列表底部还能就地新增一个（写进 data/models.json，和设置页同一份数据） */
const modelOpen = ref(false)
const modelList = ref([])
const modelActive = ref('')
const modelLoading = ref(false)
const modelError = ref('')
const modelBusy = ref('')
const modelPos = ref({})
const modelWrap = ref(null)
const modelChip = ref(null)
const addOpen = ref(false)
const addBusy = ref(false)
const addError = ref('')
const addForm = reactive({ label: '', base_url: '', model: '', api_key: '' })

async function loadModelList() {
  modelLoading.value = true
  modelError.value = ''
  try {
    const data = await api.models()
    modelList.value = data.models || []
    modelActive.value = data.active || ''
  } catch (err) {
    modelError.value = err.message
  } finally {
    modelLoading.value = false
  }
}

/** 点在别处就收起来；点在胶囊或弹层内部不动 */
function onModelAway(e) {
  if (!modelOpen.value) return
  if (modelWrap.value && modelWrap.value.contains(e.target)) return
  modelOpen.value = false
}

onMounted(() => document.addEventListener('mousedown', onModelAway))
onBeforeUnmount(() => document.removeEventListener('mousedown', onModelAway))

async function openModelMenu() {
  if (modelOpen.value) {
    modelOpen.value = false
    return
  }
  modelOpen.value = true
  addOpen.value = false
  addError.value = ''
  loadModelList()
  // 优先向下方展开（那里是空白区，不挡标题和模式胶囊）；下方不够再翻到上面
  await nextTick()
  const el = modelChip.value
  if (!el) return
  const box = el.getBoundingClientRect()
  const width = 304
  const openUp = window.innerHeight - box.bottom < 320
  modelPos.value = {
    left: `${Math.max(12, Math.min(box.left + box.width - width, window.innerWidth - width - 12))}px`,
    ...(openUp
      ? { bottom: `${window.innerHeight - box.top + 8}px` }
      : { top: `${box.bottom + 8}px` }),
    width: `${width}px`,
  }
}

async function pickModel(m) {
  if (modelBusy.value) return
  if (m.id === modelActive.value) {
    modelOpen.value = false
    return
  }
  modelBusy.value = m.id
  try {
    await api.activateModel(m.id)
    modelActive.value = m.id
    await refreshHealth()
    notify(`已切换到「${m.label || m.id}」，下一次提问生效`)
    modelOpen.value = false
  } catch (err) {
    notify(`切换失败：${err.message}`)
  } finally {
    modelBusy.value = ''
  }
}

async function submitModelForm() {
  if (addBusy.value) return
  if (!addForm.base_url.trim() || !addForm.model.trim()) {
    addError.value = '接口地址和模型名称都要填'
    return
  }
  addBusy.value = true
  addError.value = ''
  try {
    const body = {
      label: addForm.label.trim() || addForm.model.trim(),
      kind: 'openai',
      base_url: addForm.base_url.trim(),
      model: addForm.model.trim(),
      temperature: 0.2,
      extra_body: {},
    }
    if (addForm.api_key.trim()) body.api_key = addForm.api_key.trim()
    const res = await api.saveModel(body)
    modelList.value = res.models || []
    // 新加的模型直接设为当前：用户在聊天里添加，就是想马上用它
    if (res.saved) {
      await api.activateModel(res.saved)
      modelActive.value = res.saved
    } else {
      modelActive.value = res.active || ''
    }
    await refreshHealth()
    addForm.label = ''
    addForm.base_url = ''
    addForm.model = ''
    addForm.api_key = ''
    addOpen.value = false
    modelOpen.value = false
    notify('已添加并切换到新模型')
  } catch (err) {
    addError.value = err.message
  } finally {
    addBusy.value = false
  }
}

/** 收起 / 展开右侧助手：记到 localStorage，刷新后保持 */
function toggleAssistant() {
  noteManualAssistantToggle()
  state.assistantCollapsed = !state.assistantCollapsed
  // 助手要收成窄条，内容区就得回来——不然整屏只剩一条 56px 的窄栏
  if (state.assistantCollapsed && state.stageCollapsed) toggleStage(false)
  try {
    localStorage.setItem('myrag_assistant_collapsed', state.assistantCollapsed ? '1' : '0')
  } catch (err) {
    /* 隐私模式下写不了也不影响使用 */
  }
}

const welcome = computed(() => ({
  docs: metrics.value.total ?? 0,
  stale: metrics.value.stale ?? 0,
}))

/* 建议项带图标：看一眼就知道是「总结 / 检索 / 查文档」哪类动作 */
const suggestions = [
  { text: '总结一下知识库中的文档内容', icon: 'doc' },
  { text: '查找软件分类相关的资料', icon: 'search' },
  { text: '文档里有哪些接口说明？', icon: 'book' },
  { text: '生成一份项目文档的结构大纲', icon: 'layers' },
]

/* Agent 能力标签：不摆死标签，点一下就发一条对应能力的示例任务 */
const agentCaps = [
  { label: '知识库检索', icon: 'search', prompt: '哪些文档提到了 VR 实训？' },
  { label: '技能调用', icon: 'wand', prompt: '用文档总结技能帮我总结《项目信息整理》' },
  { label: '文档产出', icon: 'doc', prompt: '把知识库里的接口说明整理成一张 Excel 表' },
]

const agentSuggestions = [
  { text: '把知识库里的接口整理成一张表', icon: 'grid' },
  { text: '哪些文档提到了 VR 实训', icon: 'search' },
  { text: '根据文档画一张系统结构说明', icon: 'network' },
]

watch(panel, (v) => {
  if (v === 'detail' && !state.ops) loadOps()
})

/** 技能 / 工作流都是真接口，切到对应 tab 才拉，省一次启动请求 */
watch(mode, async (value) => {
  if (value === 'skills' && !skills.value.length && !listLoading.value) await loadSkills()
  // 工作流可能刚在管理端新建 / 删除，切回来时静默刷新，旧列表先留着不闪
  if (value === 'flows') await loadFlows(!!flows.value.length)
})

async function loadSkills() {
  listLoading.value = true
  listError.value = ''
  try {
    const data = await api.get('/skills')
    skills.value = data.skills || []
    if (pickedSkill.value && !skills.value.some((item) => item.id === pickedSkill.value)) pickedSkill.value = ''
  } catch (err) {
    listError.value = err.message
  } finally {
    listLoading.value = false
  }
}

async function loadFlows(silent = false) {
  if (!silent) {
    listLoading.value = true
    listError.value = ''
  }
  try {
    const data = await api.get('/workflows')
    flows.value = data.workflows || []
    if (pickedFlow.value && !flows.value.some((item) => item.id === pickedFlow.value)) pickedFlow.value = ''
  } catch (err) {
    if (!silent) listError.value = err.message
  } finally {
    if (!silent) listLoading.value = false
  }
}

/* ---------------------------------------------- 技能：输入表单与默认值 */
const docs = computed(() => state.docs || [])
const activeSkill = computed(() => skills.value.find((item) => item.id === pickedSkill.value) || null)
const activeFlow = computed(() => flows.value.find((item) => item.id === pickedFlow.value) || null)
const skillInputs = computed(() => (Array.isArray(activeSkill.value?.inputs) ? activeSkill.value.inputs : []))
const skillDocInputs = computed(() => skillInputs.value.filter((item) => item.type === 'document'))
const skillTextInputs = computed(() =>
  skillInputs.value.filter((item) => item.type === 'text' || item.type === 'question'),
)
// 第一个文本输入由底部输入框承接，其余（暂无内置技能用到）在表单里填
const skillMainInput = computed(() => skillTextInputs.value[0] || null)
const skillExtraInputs = computed(() => skillTextInputs.value.slice(1))
const skillQuestionRequired = computed(() => skillTextInputs.value.some((item) => item.required))
const skillDocsReady = computed(() =>
  skillDocInputs.value.every((item) => !item.required || !!skillValues[item.key]),
)
const skillMainNote = computed(() => {
  if (!skillMainInput.value) return ''
  const label = skillMainInput.value.label
  return skillMainInput.value.required
    ? `「${label}」为必填，在下方输入框填写后发送。`
    : `「${label}」可留空，留空会按默认要求处理。`
})

/** 文档类输入给一个合理默认：单文档技能选第一份；对比类技能按顺序取前两份，不会默认指向同一份 */
function ensureSkillDefaults() {
  const list = docs.value
  skillDocInputs.value.forEach((item, index) => {
    const current = skillValues[item.key]
    if (current && list.some((doc) => doc.id === current)) return
    skillValues[item.key] = list[index]?.id || ''
  })
}

function pickSkill(id) {
  pickedSkill.value = id
  for (const key of Object.keys(skillValues)) delete skillValues[key]
  ensureSkillDefaults()
  // 展开的表单就在选中行下面，滚到可见位置，省得用户自己翻
  nextTick(() => {
    const el = scroller.value?.querySelector('.pick-list .form-card')
    if (el) el.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
  })
}

function pickFlow(id) {
  pickedFlow.value = id
}

watch(docs, () => {
  if (pickedSkill.value) ensureSkillDefaults()
})
watch(activeSkill, () => {
  if (pickedSkill.value) ensureSkillDefaults()
})

/** 按技能类别给语义图标，列表不靠纯文字区分 */
function skillGlyph(item) {
  const map = { 产出: 'doc', 理解: 'book', 问答: 'chat' }
  return map[item.category] || 'wand'
}

/** 类别 → 色调：卡片图标用同色系的淡底 + 深色图标，扫一眼能分出「产出/理解/问答」三堆 */
function toneOf(category) {
  const map = { 产出: 'tone-make', 生成: 'tone-make', 理解: 'tone-read', 分析: 'tone-read', 问答: 'tone-ask' }
  return map[category] || 'tone-plain'
}

/* ---------------------------------------------- 输入区状态 */
const trimmedDraft = computed(() => draft.value.trim())

const placeholder = computed(() => {
  if (mode.value === 'agent') return '描述你想完成的任务，例如：把接口整理成一张表'
  if (mode.value === 'skills') {
    if (!activeSkill.value) return '先在上方选择一个技能…'
    if (!skillMainInput.value) return '这个技能无需补充输入，点发送即可运行'
    return (
      skillMainInput.value.placeholder ||
      (skillMainInput.value.required
        ? `填写「${skillMainInput.value.label}」…`
        : `补充「${skillMainInput.value.label}」（可选）…`)
    )
  }
  if (mode.value === 'flows') {
    return activeFlow.value ? '输入工作流的起始内容…' : '先在上方选择一条工作流…'
  }
  return '针对你的文档提问…'
})

const modeHint = computed(() => {
  if (mode.value === 'agent') {
    return { icon: 'sparkle', text: 'Agent 会自动决定是否检索、调技能或产出文档' }
  }
  if (mode.value === 'skills') {
    const skill = activeSkill.value
    if (!skill) return { icon: 'wand', text: '先在上方选择一个技能，再在这里补充要求' }
    if (!skillMainInput.value) return { icon: 'wand', text: `已选「${skill.name}」· 直接发送即可运行` }
    return { icon: 'wand', text: `在下方填写「${skillMainInput.value.label}」后发送` }
  }
  if (mode.value === 'flows') {
    const flow = activeFlow.value
    if (!flow) return { icon: 'flow', text: '先在上方选择一条工作流' }
    return { icon: 'flow', text: `将运行「${flow.name}」，下方输入会作为起始内容` }
  }
  return null
})

/* 每个界面各记各的对话：切 tab 不会把上一个模式的结果混到「结果」区里 */
const threads = reactive({ chat: [], skills: [], agent: [], flows: [] })
const messages = computed(() => threads[mode.value])
const busyMode = ref('')
const busy = computed(() => !!busyMode.value)
const sending = computed(() => busyMode.value === mode.value)

const canSend = computed(() => {
  if (busy.value) return false
  if (mode.value === 'chat' || mode.value === 'agent') return !!trimmedDraft.value
  if (mode.value === 'flows') return !!activeFlow.value && !!trimmedDraft.value
  if (!activeSkill.value || !skillDocsReady.value) return false
  return skillQuestionRequired.value ? !!trimmedDraft.value : true
})

const thinkingText = computed(() => {
  if (mode.value === 'agent') return '正在思考并调用工具…'
  if (mode.value === 'skills' || mode.value === 'flows') return '正在执行…'
  return '正在检索并作答…'
})

/* ---------------------------------------------- 发送 / 重试 */
function tuningSnapshot() {
  const tuning = state.settings?.retrieval
  return tuning ? { ...tuning } : null
}

function tuningPayload(tuning) {
  return tuning ? { top_k: tuning.top_k, min_score: tuning.min_score, mode: tuning.mode } : {}
}

function buildSkillValues(question) {
  const values = {}
  for (const item of skillInputs.value) {
    if (item.type === 'document') values[item.key] = skillValues[item.key] || ''
    else if (item === skillMainInput.value) values[item.key] = question
    else values[item.key] = String(skillValues[item.key] || '').trim()
  }
  return values
}

async function runRequest(question, ctx) {
  const tuning = ctx.tuning
  if (ctx.mode === 'agent') {
    const res = await api.post('/agent', {
      question,
      ...(tuning ? { top_k: tuning.top_k, min_score: tuning.min_score } : {}),
    })
    const trace = Array.isArray(res.trace) ? res.trace : []
    const tools = [...new Set(trace.map((row) => row.tool || row.name).filter(Boolean))]
    const steps = res.steps || 0
    return {
      role: 'ai',
      text: res.answer || '（没有拿到回答）',
      sources: res.sources || [],
      note: tools.length ? `调用了 ${tools.length} 个工具 · ${steps} 步` : `未调用工具 · ${steps} 步`,
      trace,
      ctx,
    }
  }
  if (ctx.mode === 'skills') {
    const res = await api.post('/skills/run', { skill: ctx.skill, values: ctx.values })
    return {
      role: 'ai',
      text: res.answer || res.output || '（没有拿到回答）',
      sources: res.sources || [],
      note: `技能 · ${ctx.skillName}`,
      ctx,
    }
  }
  if (ctx.mode === 'flows') {
    const res = await api.post('/workflows/run', { id: ctx.flow, input: question })
    const steps = Array.isArray(res.steps) ? res.steps : []
    return {
      role: 'ai',
      text: res.output || '（没有输出）',
      sources: res.sources || [],
      note: steps.length ? `工作流 · ${ctx.flowName} · ${steps.length} 步` : `工作流 · ${ctx.flowName}`,
      // 每一步做了什么、产出摘要，展开「执行轨迹」就能看到
      trace: steps.map((step) => ({
        type: 'tool_result',
        name: step.name || '步骤',
        ok: true,
        skipped: !!step.skipped,
        summary: step.skipped
          ? '条件不满足，已跳过'
          : String(step.output || '').replace(/\s+/g, ' ').slice(0, 99),
      })),
      ctx,
    }
  }
  const res = await api.query(question, {
    ...(ctx.cite ? {} : { no_citations: true }),
    ...tuningPayload(tuning),
  })
  return {
    role: 'ai',
    text: res.answer || '（没有拿到回答）',
    sources: res.sources || res.hits || [],
    // 安全动作要让人看得见：拦了什么、脱敏了几处，都写在这一行里
    note: guardNote(res),
    ctx,
  }
}

/** 把后端的拦截/加固结果翻译成一句人话（没有触发就返回空串，不占地方） */
function guardNote(res) {
  const status = String(res.status || '')
  if (status === 'blocked_secret') {
    const level = res.policy?.level_label || res.policy?.level || '机密'
    return `已拦截：资料含${level}内容，当前模型在外部，本轮未发送任何内容`
  }
  if (status === 'blocked_injection') {
    return '已拦截：问句或资料中检出提示注入，本轮未调用模型'
  }
  const guard = res.guard || {}
  const bits = []
  if (guard.dropped?.length) bits.push(`隔离 ${guard.dropped.length} 段含可疑指令的资料`)
  if (guard.pii_total) bits.push(`外发前已对 ${guard.pii_total} 处个人信息打码`)
  return bits.join(' · ')
}

async function scrollDown() {
  await nextTick()
  const el = scroller.value
  if (el) el.scrollTop = el.scrollHeight
}

async function send(text) {
  const question = (text ?? draft.value).trim()
  if (busy.value) return
  const tuning = tuningSnapshot()
  let ctx = null
  let bubbleText = question

  if (mode.value === 'skills') {
    const skill = activeSkill.value
    if (!skill) return notify('先在上方选一个技能')
    const missingDoc = skillDocInputs.value.find((item) => item.required && !skillValues[item.key])
    if (missingDoc) return notify(`请先选择「${missingDoc.label}」`)
    const missingExtra = skillExtraInputs.value.find(
      (item) => item.required && !String(skillValues[item.key] || '').trim(),
    )
    if (missingExtra) return notify(`请填写「${missingExtra.label}」`)
    if (!question && skillQuestionRequired.value && skillMainInput.value) {
      return notify(`请填写「${skillMainInput.value.label}」`)
    }
    if (!question) bubbleText = '（无补充要求，按默认要求处理）'
    ctx = {
      mode: 'skills',
      skill: skill.id,
      skillName: skill.name,
      values: buildSkillValues(question),
      tuning,
    }
  } else if (mode.value === 'flows') {
    const flow = activeFlow.value
    if (!flow) return notify('先在上方选一条工作流')
    if (!question) return notify('请输入工作流的起始内容')
    ctx = { mode: 'flows', flow: flow.id, flowName: flow.name, tuning }
  } else if (mode.value === 'agent') {
    if (!question) return
    ctx = { mode: 'agent', tuning }
  } else {
    if (!question) return
    ctx = { mode: 'chat', cite: cite.value, tuning }
  }

  // 请求期间用户可能切 tab：先记住发起时的数组引用，结果仍回到原界面
  const list = messages.value
  draft.value = ''
  list.push({ role: 'user', text: bubbleText })
  busyMode.value = ctx.mode
  scrollDown()
  try {
    const reply = await runRequest(question, ctx)
    list.push(reply)
  } catch (err) {
    list.push({ role: 'ai', text: `出错了：${err.message}`, error: true, ctx })
  } finally {
    busyMode.value = ''
    scrollDown()
  }
}

/** 重新生成最后一条 AI 回答：沿用发起时的模式 / 技能 / 文档 / 检索参数，原位替换而不追加新消息 */
async function retryLast() {
  if (busy.value) return
  const list = messages.value
  const idx = list.length - 1
  const last = list[idx]
  if (!last || last.role !== 'ai' || !last.ctx) return
  let userIdx = idx - 1
  while (userIdx >= 0 && list[userIdx].role !== 'user') userIdx -= 1
  const question = userIdx >= 0 ? list[userIdx].text : ''
  busyMode.value = last.ctx.mode
  scrollDown()
  try {
    const reply = await runRequest(question, last.ctx)
    list.splice(idx, 1, reply)
  } catch (err) {
    list.splice(idx, 1, { role: 'ai', text: `出错了：${err.message}`, error: true, ctx: last.ctx })
  } finally {
    busyMode.value = ''
    scrollDown()
  }
}

async function copyAnswer(msg) {
  try {
    await navigator.clipboard.writeText(String(msg.text || ''))
    notify('回答已复制')
  } catch (err) {
    notify('复制失败，请手动选中文字复制')
  }
}

/* 中文输入法选词时的回车不发送（keydown 阶段 isComposing 为 true）；
   大输入框是多行文本，Shift + Enter 留给换行 */
function onEnter(e) {
  if (e.isComposing || e.keyCode === 229) return
  if (e.shiftKey) return
  e.preventDefault()
  send()
}

/* ---------------------------------------------- 标签页键盘导航 */
const tabRefs = {}
function setTabRef(key, el) {
  if (el) tabRefs[key] = el
}

function selectTab(key, focus = false) {
  if (mode.value === key) {
    if (focus) tabRefs[key]?.focus()
    return
  }
  mode.value = key
  nextTick(() => {
    measureInk()
    if (focus) tabRefs[key]?.focus()
  })
}

function onTabKey(e) {
  const keys = TABS.map((tab) => tab.key)
  const current = keys.indexOf(mode.value)
  let next = -1
  if (e.key === 'ArrowRight') next = (current + 1) % keys.length
  else if (e.key === 'ArrowLeft') next = (current - 1 + keys.length) % keys.length
  else if (e.key === 'Home') next = 0
  else if (e.key === 'End') next = keys.length - 1
  if (next < 0) return
  e.preventDefault()
  selectTab(keys[next], true)
}

/* ---------------------------------------------- 历史会话（只读回看） */
const historyMessages = computed(() => {
  const list = (openedChat.value && openedChat.value.messages) || []
  return list.map((msg) => ({
    role: msg.role === 'user' ? 'user' : 'ai',
    text: String(msg.content || msg.text || ''),
  }))
})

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

function reset() {
  threads[mode.value] = []
  draft.value = ''
}
</script>

<template>
  <aside class="aside" :class="{ 'is-collapsed': state.assistantCollapsed, 'is-wide': wide }">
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
        <button
          v-if="wide && panel === 'assistant' && !historyOpen"
          class="icon-btn"
          title="历史会话"
          aria-label="打开历史会话"
          @click="openHistory"
        >
          <Icon name="history" :size="15" />
        </button>
        <button
          v-if="wide && panel === 'assistant' && !historyOpen"
          class="icon-btn"
          title="新会话"
          aria-label="清空当前对话开始新会话"
          @click="reset"
        >
          <Icon name="plus" :size="15" />
        </button>
        <button
          class="icon-btn restore-btn"
          :title="wide ? '展开内容区' : '收起内容区，让 AI 助手铺满'"
          :aria-label="wide ? '展开内容区' : '收起内容区，让 AI 助手铺满'"
          :aria-expanded="!wide"
          @click="toggleStage()"
        >
          <Icon name="panel" :size="15" />
        </button>
        <div class="seg" role="group" aria-label="右侧面板切换" ref="segEl">
          <i class="seg-ink" :style="segInk" aria-hidden="true" />
          <button :class="{ 'is-on': panel === 'assistant' }" :aria-pressed="panel === 'assistant'" @click="panel = 'assistant'">助手</button>
          <button :class="{ 'is-on': panel === 'detail' }" :aria-pressed="panel === 'detail'" @click="panel = 'detail'">详情</button>
        </div>
      </div>

      <template v-if="panel === 'assistant'">
        <!-- 大尺寸首页：内容区收起后助手铺满整块，先给一个能直接开口的落点 -->
        <div v-if="bigHome" class="wide-home">
          <div class="wide-body">
            <h2 class="wide-title">MyRAG AI，我帮你</h2>

            <div class="wide-modes" role="tablist" aria-label="助手模式">
              <button
                v-for="tab in TABS"
                :key="tab.key"
                class="wmode"
                :class="{ 'is-on': mode === tab.key }"
                role="tab"
                :aria-selected="mode === tab.key"
                @click="selectTab(tab.key)"
              >
                <Icon :name="tab.icon" :size="14" />
                <span>{{ tab.label }}</span>
              </button>
            </div>

            <div class="wide-input">
              <textarea
                v-model="draft"
                class="wide-ask"
                :placeholder="widePlaceholder"
                :disabled="busy"
                rows="2"
                aria-label="向 AI 助手输入内容"
                @keydown.enter="onEnter"
              />
              <div class="wide-bar">
                <button
                  class="wide-cite"
                  role="switch"
                  :aria-checked="cite"
                  title="回答基于知识库内容并逐句标注出处"
                  @click="cite = !cite"
                >
                  <span class="switch" :class="{ 'is-on': cite }" aria-hidden="true"><i /></span>
                  <span>{{ cite ? '引用知识库' : '不使用引用' }}</span>
                </button>
                <div class="wide-bar-right">
                  <div class="model-wrap" ref="modelWrap" @keydown.esc="modelOpen = false">
                    <button
                      ref="modelChip"
                      class="model-chip"
                      :class="{ 'is-open': modelOpen }"
                      :aria-expanded="modelOpen"
                      aria-haspopup="menu"
                      :title="`当前模型：${modelName}，点这里切换或添加`"
                      @click="openModelMenu"
                    >
                      <span class="model-name">{{ modelName }}</span>
                      <Icon name="chevron-down" :size="12" class="model-caret" />
                    </button>

                    <div v-if="modelOpen" class="model-pop" :style="modelPos" role="menu" aria-label="生成模型">
                      <template v-if="!addOpen">
                        <div class="pop-head">生成模型</div>

                        <div v-if="modelLoading" class="pop-empty">正在读取模型…</div>
                        <div v-else-if="modelError" class="pop-empty">{{ modelError }}</div>
                        <template v-else>
                          <button
                            v-for="m in modelList"
                            :key="m.id"
                            class="model-row"
                            role="menuitemradio"
                            :aria-checked="m.id === modelActive"
                            @click="pickModel(m)"
                          >
                            <span class="model-row-main">
                              <span class="model-row-label">{{ m.label || m.id }}</span>
                              <span class="model-row-sub">
                                {{ m.model || m.base_url || m.id }}
                              </span>
                            </span>
                            <Icon v-if="m.id === modelActive" name="check" :size="14" class="model-row-check" />
                            <span v-else-if="modelBusy === m.id" class="model-row-busy">切换中…</span>
                          </button>
                          <div v-if="!modelList.length" class="pop-empty">还没有可用模型</div>
                        </template>

                        <div class="pop-sep" />
                        <button class="model-add" @click="addOpen = true">
                          <Icon name="plus" :size="14" />
                          <span>添加模型</span>
                        </button>
                      </template>

                      <template v-else>
                        <div class="pop-head is-form">
                          <button class="icon-btn pop-back" title="返回模型列表" aria-label="返回模型列表" @click="addOpen = false">
                            <Icon name="chevron-left" :size="13" />
                          </button>
                          <span>添加模型</span>
                        </div>
                        <label class="pop-field">
                          <span>名称</span>
                          <input v-model="addForm.label" placeholder="例如 本地 Qwen" />
                        </label>
                        <label class="pop-field">
                          <span>接口地址</span>
                          <input v-model="addForm.base_url" placeholder="https://api.deepseek.com/v1" />
                        </label>
                        <label class="pop-field">
                          <span>模型</span>
                          <input v-model="addForm.model" placeholder="deepseek-chat" />
                        </label>
                        <label class="pop-field">
                          <span>密钥</span>
                          <input v-model="addForm.api_key" type="password" placeholder="本地模型可留空" />
                        </label>
                        <p v-if="addError" class="pop-error">{{ addError }}</p>
                        <button class="btn primary pop-submit" :disabled="addBusy" @click="submitModelForm">
                          {{ addBusy ? '保存中…' : '保存并使用' }}
                        </button>
                        <p class="pop-note">密钥只写进本机 data/models.json，不会回显</p>
                      </template>
                    </div>
                  </div>
                  <button
                    class="send"
                    :class="{ ready: canSend }"
                    :disabled="!canSend"
                    aria-label="发送"
                    title="发送（Enter）"
                    @click="send()"
                  >
                    <Icon name="send" :size="16" />
                  </button>
                </div>
              </div>
            </div>

            <div class="wide-sug">
              <button
                v-for="item in suggestions.slice(0, 3)"
                :key="item.text"
                class="wide-sug-btn"
                @click="send(item.text)"
              >
                <Icon :name="item.icon" :size="13" />
                <span>{{ item.text }}</span>
              </button>
            </div>

            <p class="wide-note">内容由 AI 生成，请核实重要信息</p>
          </div>
        </div>

        <div v-else class="who">
          <div class="ai-ava"><Icon name="sparkle" :size="14" /></div>
          <div class="who-text">
            <div class="who-name">AI 助手</div>
            <div class="who-sub">
              <i class="live" :class="{ off: !connected }" aria-hidden="true" />
              已连接到：{{ kbName }}
            </div>
          </div>
          <button class="icon-btn" title="历史会话" aria-label="打开历史会话" @click="openHistory">
            <Icon name="history" :size="15" />
          </button>
          <button class="icon-btn" title="新会话" aria-label="清空当前对话开始新会话" @click="reset">
            <Icon name="plus" :size="15" />
          </button>
        </div>

        <!-- 历史会话：列出本库的对话，点开只读回看 -->
        <div v-if="historyOpen" class="history">
          <div class="history-head">
            <button class="icon-btn" title="返回" aria-label="返回助手" @click="closeHistory">
              <Icon name="chevron-left" :size="14" />
            </button>
            <span class="ellipsis">{{ openedChat ? openedChat.title || '历史对话' : '历史会话' }}</span>
            <span class="history-count">{{ openedChat ? (openedChat.messages || []).length + ' 条' : convs.length + ' 个' }}</span>
          </div>

          <div class="history-body">
            <template v-if="openedChat">
              <AssistantThread v-if="historyMessages.length" :messages="historyMessages" :actions="false" />
              <div v-else class="empty-line">这段对话没有内容。</div>
            </template>

            <template v-else>
              <div v-if="historyLoading" class="empty-line">正在读取历史会话…</div>
              <div v-else-if="historyError" class="state-card" role="alert">
                <div class="state-title">历史会话没读出来</div>
                <p class="state-desc">{{ historyError }}</p>
                <button class="btn" @click="openHistory">重试</button>
              </div>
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

        <!-- 四个模式：标签始终可见，带图标和文字 -->
        <div v-if="!historyOpen && !bigHome" class="tabs" ref="tabsEl" role="tablist" aria-label="助手模式">
          <i class="tab-ink" :style="tabInk" aria-hidden="true" />
          <button
            v-for="tab in TABS"
            :key="tab.key"
            :ref="(el) => setTabRef(tab.key, el)"
            class="tab"
            :class="{ 'is-on': mode === tab.key }"
            role="tab"
            :id="`assist-tab-${tab.key}`"
            :aria-selected="mode === tab.key"
            aria-controls="assist-pane"
            :tabindex="mode === tab.key ? 0 : -1"
            @click="selectTab(tab.key)"
            @keydown="onTabKey"
          >
            <Icon :name="tab.icon" :size="15" />
            <span>{{ tab.label }}</span>
          </button>
        </div>

        <div v-if="!historyOpen && !bigHome" ref="scroller" class="chat">
          <div id="assist-pane" class="pane" :key="mode" role="tabpanel" :aria-labelledby="`assist-tab-${mode}`">
            <!-- 问答 / Agent：对话线程 -->
            <template v-if="mode === 'chat' || mode === 'agent'">
              <template v-if="!messages.length">
                <template v-if="mode === 'chat'">
                  <div class="hello">
                    <div class="hello-top">
                      <div class="ai-ava small"><Icon name="sparkle" :size="13" /></div>
                      <div>
                        <div class="hello-title">你好，我是知识库助手</div>
                        <p class="hello-sub">
                          已连接「{{ kbName }}」· 共 {{ welcome.docs }} 篇文档{{
                            welcome.stale ? `，${welcome.stale} 篇待重建索引` : '，索引都是最新的'
                          }}
                        </p>
                      </div>
                    </div>
                    <p class="hello-body">向我提问，我会基于知识库内容回答并逐句标注引用来源；答完可以复制或重新生成。</p>
                    <p v-if="welcome.stale" class="hello-warn">
                      <Icon name="alert" :size="14" />
                      <span>索引还没建好，先到左下角「检索与索引」重建一次，回答会更准。</span>
                    </p>
                  </div>

                  <div class="section-head">
                    <span class="section-title">你可以试试</span>
                    <span class="section-hint">点一下直接提问</span>
                  </div>
                  <div class="sug-group">
                    <button v-for="item in suggestions" :key="item.text" class="sug" @click="send(item.text)">
                      <span class="sug-glyph"><Icon :name="item.icon" :size="15" /></span>
                      <span class="sug-text">{{ item.text }}</span>
                      <Icon name="chevron-right" :size="14" class="chev" />
                    </button>
                  </div>
                </template>

                <template v-else>
                  <div class="hello">
                    <div class="hello-top">
                      <div class="ai-ava small"><Icon name="sparkle" :size="13" /></div>
                      <div>
                        <div class="hello-title">Agent 模式</div>
                        <p class="hello-sub">我会自己决定要不要检索、调技能或产出文档，再把答案和执行轨迹一起给你。</p>
                      </div>
                    </div>
                    <div class="caps" role="group" aria-label="Agent 能力示例，点一下直接试">
                      <button
                        v-for="cap in agentCaps"
                        :key="cap.label"
                        type="button"
                        class="cap"
                        :title="`试一下：${cap.prompt}`"
                        :aria-label="`${cap.label}：${cap.prompt}`"
                        :disabled="busy"
                        @click="send(cap.prompt)"
                      >
                        <Icon :name="cap.icon" :size="13" />
                        <span>{{ cap.label }}</span>
                        <Icon name="chevron-right" :size="11" class="cap-go" />
                      </button>
                    </div>
                    <p class="hello-tap">点一下上面的标签，直接交给 Agent 试一次。</p>
                  </div>

                  <div class="section-head">
                    <span class="section-title">你可以试试</span>
                    <span class="section-hint">点一下直接交给 Agent</span>
                  </div>
                  <div class="sug-group">
                    <button v-for="item in agentSuggestions" :key="item.text" class="sug" @click="send(item.text)">
                      <span class="sug-glyph"><Icon :name="item.icon" :size="15" /></span>
                      <span class="sug-text">{{ item.text }}</span>
                      <Icon name="chevron-right" :size="14" class="chev" />
                    </button>
                  </div>
                </template>
              </template>

              <AssistantThread
                v-else
                :messages="messages"
                :sending="sending"
                :thinking-text="thinkingText"
                @copy="copyAnswer"
                @retry="retryLast"
              />
            </template>

            <!-- 技能：选技能 → 填输入 → 结果 -->
            <template v-else-if="mode === 'skills'">
              <div class="pane-head">
                <div>
                  <div class="pane-title">选择技能</div>
                  <p class="pane-sub">
                    选一个技能并补全它的输入，结果会显示在下方{{ skills.length ? ` · 共 ${skills.length} 个` : '' }}
                  </p>
                </div>
                <button class="icon-btn" title="刷新技能列表" aria-label="刷新技能列表" @click="loadSkills">
                  <Icon name="refresh" :size="15" />
                </button>
              </div>

              <div v-if="listLoading" class="skeleton-group" aria-busy="true" aria-label="正在读取技能">
                <div v-for="n in 3" :key="n" class="sk-row">
                  <i class="sk sk-glyph" />
                  <div class="sk-lines"><i class="sk sk-line w50" /><i class="sk sk-line w85" /></div>
                </div>
              </div>
              <div v-else-if="listError" class="state-card" role="alert">
                <div class="state-title">技能列表没读出来</div>
                <p class="state-desc">{{ listError }}</p>
                <button class="btn" @click="loadSkills">重试</button>
              </div>
              <template v-else>
                <div v-if="!skills.length" class="state-card">
                  <div class="state-glyph"><Icon name="wand" :size="18" /></div>
                  <div class="state-title">还没有技能</div>
                  <p class="state-desc">在 skills/ 目录放一个 skill.json 就会出现在这里。</p>
                </div>
                <div v-else class="pick-list" role="listbox" aria-label="技能列表">
                  <div v-for="item in skills" :key="item.id" class="pick-item">
                    <button
                      class="pick-row"
                      :class="[{ 'is-on': pickedSkill === item.id }, toneOf(item.category)]"
                      role="option"
                      :aria-selected="pickedSkill === item.id"
                      @click="pickSkill(item.id)"
                    >
                      <span class="pick-glyph"><Icon :name="skillGlyph(item)" :size="16" /></span>
                      <span class="pick-main">
                        <span class="pick-top">
                          <span class="pick-name">{{ item.name }}</span>
                          <span v-if="item.category" class="pick-tag">{{ item.category }}</span>
                        </span>
                        <span class="pick-desc">{{ item.description || '—' }}</span>
                      </span>
                      <span class="pick-check" :class="{ on: pickedSkill === item.id }" aria-hidden="true">
                        <Icon v-if="pickedSkill === item.id" name="check" :size="13" />
                      </span>
                    </button>

                    <!-- 选中行下面就地展开该技能的输入表单，不用滚到列表末尾找 -->
                    <div v-if="pickedSkill === item.id && activeSkill" class="form-card">
                      <template v-if="skillDocInputs.length">
                        <div v-if="!docs.length" class="form-warn">
                          <Icon name="alert" :size="14" />
                          <span>当前知识库还没有文档，先上传一份再使用这个技能。</span>
                        </div>
                        <template v-else>
                          <label v-for="inp in skillDocInputs" :key="inp.key" class="field-wrap">
                            <span class="field-label">
                              {{ inp.label }}<i v-if="inp.required" class="req" aria-hidden="true">*</i>
                            </span>
                            <select
                              class="field"
                              :value="skillValues[inp.key] || ''"
                              @change="skillValues[inp.key] = $event.target.value"
                            >
                              <option value="" disabled>选择文档…</option>
                              <option v-for="doc in docs" :key="doc.id" :value="doc.id">{{ doc.name }}</option>
                            </select>
                          </label>
                        </template>
                      </template>

                      <label v-for="inp in skillExtraInputs" :key="inp.key" class="field-wrap">
                        <span class="field-label">
                          {{ inp.label }}<i v-if="inp.required" class="req" aria-hidden="true">*</i>
                        </span>
                        <input v-model="skillValues[inp.key]" class="field" :placeholder="inp.placeholder || ''" />
                      </label>

                      <div v-if="skillMainNote" class="form-note">{{ skillMainNote }}</div>

                      <button
                        v-if="!skillQuestionRequired && skillDocsReady"
                        class="btn form-run"
                        :disabled="busy"
                        @click="send('')"
                      >
                        按默认要求直接生成
                      </button>
                    </div>
                  </div>
                </div>
              </template>

              <template v-if="messages.length">
                <div class="section-head">
                  <span class="section-title">结果</span>
                  <span class="section-hint">可复制或重试最后一条</span>
                </div>
                <AssistantThread
                  :messages="messages"
                  :sending="sending"
                  :thinking-text="thinkingText"
                  @copy="copyAnswer"
                  @retry="retryLast"
                />
              </template>
            </template>

            <!-- 工作流：选一条链 → 输入起始内容 → 结果 -->
            <template v-else>
              <div class="pane-head">
                <div>
                  <div class="pane-title">选择工作流</div>
                  <p class="pane-sub">
                    选一条编排好的链路，下方输入会作为起始内容{{ flows.length ? ` · 共 ${flows.length} 条` : '' }}
                  </p>
                </div>
                <button class="icon-btn" title="刷新工作流列表" aria-label="刷新工作流列表" @click="loadFlows">
                  <Icon name="refresh" :size="15" />
                </button>
              </div>

              <div v-if="listLoading" class="skeleton-group" aria-busy="true" aria-label="正在读取工作流">
                <div v-for="n in 2" :key="n" class="sk-row">
                  <i class="sk sk-glyph" />
                  <div class="sk-lines"><i class="sk sk-line w50" /><i class="sk sk-line w85" /></div>
                </div>
              </div>
              <div v-else-if="listError" class="state-card" role="alert">
                <div class="state-title">工作流列表没读出来</div>
                <p class="state-desc">{{ listError }}</p>
                <button class="btn" @click="loadFlows">重试</button>
              </div>
              <template v-else>
                <div v-if="!flows.length" class="state-card">
                  <div class="state-glyph"><Icon name="flow" :size="18" /></div>
                  <div class="state-title">还没有工作流</div>
                  <p class="state-desc">先到管理端编排一条，保存后会出现在这里，选中即可运行。</p>
                  <button class="btn" @click="router.push({ name: 'manage', query: { tab: 'workflows' } })">去管理端编排</button>
                </div>
                <div v-else class="pick-list" role="listbox" aria-label="工作流列表">
                  <button
                    v-for="item in flows"
                    :key="item.id"
                    class="pick-row tone-flow"
                    :class="{ 'is-on': pickedFlow === item.id }"
                    role="option"
                    :aria-selected="pickedFlow === item.id"
                    @click="pickFlow(item.id)"
                  >
                    <span class="pick-glyph"><Icon name="flow" :size="16" /></span>
                    <span class="pick-main">
                      <span class="pick-top">
                        <span class="pick-name">{{ item.name }}</span>
                        <span v-if="(item.steps || []).length" class="pick-tag">{{ item.steps.length }} 步</span>
                      </span>
                      <span class="pick-desc">{{ item.description || '（没有说明）' }}</span>
                    </span>
                    <span class="pick-check" :class="{ on: pickedFlow === item.id }" aria-hidden="true">
                      <Icon v-if="pickedFlow === item.id" name="check" :size="13" />
                    </span>
                  </button>

                  <!-- 只有一两条工作流时，右半边会空着；补一张「去编排」的虚线卡，空也不显得断掉 -->
                  <button
                    class="pick-row pick-add"
                    type="button"
                    @click="router.push({ name: 'manage', query: { tab: 'workflows' } })"
                  >
                    <span class="pick-glyph"><Icon name="plus" :size="16" /></span>
                    <span class="pick-main">
                      <span class="pick-top"><span class="pick-name">编排新的工作流</span></span>
                      <span class="pick-desc">在管理端把技能串成一条链路，保存后就会出现在这里。</span>
                    </span>
                  </button>
                </div>

                <div v-if="activeFlow" class="form-card">
                  <div class="form-head">
                    <span class="form-title">{{ activeFlow.name }}</span>
                    <span class="form-badge">已选择</span>
                  </div>
                  <p v-if="activeFlow.description" class="form-desc">{{ activeFlow.description }}</p>
                  <p class="form-desc">在下方输入起始内容后发送，运行完成会显示输出和引用资料。</p>
                </div>
              </template>

              <template v-if="messages.length">
                <div class="section-head">
                  <span class="section-title">结果</span>
                  <span class="section-hint">可复制或重试最后一条</span>
                </div>
                <AssistantThread
                  :messages="messages"
                  :sending="sending"
                  :thinking-text="thinkingText"
                  @copy="copyAnswer"
                  @retry="retryLast"
                />
              </template>
            </template>
          </div>
        </div>

        <div v-if="!historyOpen && !bigHome" class="composer">
          <!-- 引用开关只对「问答」有效；其它模式显示当前上下文提示，不摆无效控件 -->
          <div v-if="mode === 'chat'" class="cite-row">
            <button
              class="cite-toggle"
              role="switch"
              :aria-checked="cite"
              aria-label="引用知识库并标注出处"
              @click="cite = !cite"
            >
              <span class="switch" :class="{ 'is-on': cite }" aria-hidden="true"><i /></span>
              <span class="cite-label">引用</span>
            </button>
            <span class="cite-hint">基于知识库内容作答，逐句标注出处</span>
          </div>
          <div v-else class="mode-hint">
            <Icon :name="modeHint.icon" :size="13" />
            <span class="ellipsis" :title="modeHint.text">{{ modeHint.text }}</span>
          </div>

          <div class="input-row" :class="{ 'is-ready': canSend }">
            <input
              v-model="draft"
              class="ask"
              :placeholder="placeholder"
              :disabled="busy"
              aria-label="向 AI 助手输入内容"
              autocomplete="off"
              enterkeyhint="send"
              @keydown.enter="onEnter"
            />
            <button
              class="send"
              :class="{ ready: canSend }"
              :disabled="!canSend"
              aria-label="发送"
              title="发送（Enter）"
              @click="send()"
            >
              <Icon name="send" :size="15" />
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
        <div class="d-kv">
          <span>索引健康分</span>
          <b>{{ state.ops?.health ?? '—' }} {{ state.ops?.grade ? '· ' + state.ops.grade : '' }}</b>
        </div>
        <button class="btn" style="margin-top: 14px; width: 100%" @click="loadOps">刷新状态</button>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.aside {
  /* 无障碍对比度：HIG 对正文要求至少 4.5:1；原 tertiary #86868b 在白底只有约 3.5:1。
     只覆盖助手面板内部（CSS 变量向下继承到子组件），不影响全局色板 */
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
  padding: 14px 18px 4px;
}

.collapse-btn {
  width: 34px;
  height: 34px;
  margin-right: auto;
  color: var(--label-2);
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
  font-size: 11.5px;
  font-weight: 500;
  letter-spacing: 0.14em;
  color: var(--label-2);
  user-select: none;
  transition: color var(--dur-base) var(--ease-emphasis);
}

.dock-btn:hover .dock-label {
  color: var(--label);
}

/* 助手身份：一行黑标 + 在线状态 */
.who {
  flex: none;
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 6px 18px 10px;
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
  font-size: 14.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  line-height: 1.35;
}

.who-sub {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 2px;
  font-size: 12px;
  color: var(--label-2);
}

.live {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: var(--success-green);
}

.live.off {
  background: rgba(0, 0, 0, 0.25);
}

.who .icon-btn {
  width: 34px;
  height: 34px;
  color: var(--label-2);
}

.who .icon-btn:first-of-type {
  margin-left: auto;
}

/* 模式切换：图标 + 文字标签，选中态有蓝色下划线滑动 + 蓝字 + 加粗（不只靠颜色） */
.tabs {
  position: relative;
  flex: none;
  display: flex;
  gap: 2px;
  height: 48px;
  padding: 0 12px;
  border-bottom: 1px solid var(--line);
}

.tab-ink {
  position: absolute;
  bottom: 0;
  left: 0;
  height: 2.5px;
  border-radius: 3px;
  background: var(--system-blue);
  transition: transform var(--dur-move) var(--ease-move), width var(--dur-move) var(--ease-move);
  pointer-events: none;
}

.tab {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 48px;
  padding: 0 12px;
  border-radius: 10px;
  font-size: 13.5px;
  font-weight: 500;
  letter-spacing: -0.005em;
  color: var(--label-2);
  transition: color var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis);
}

.tab svg {
  opacity: 0.72;
  transition: opacity var(--dur-base) var(--ease-emphasis),
    transform var(--dur-base) var(--ease-emphasis);
}

.tab:hover {
  color: var(--label);
  background: rgba(0, 0, 0, 0.035);
}

.tab:active svg {
  transform: scale(0.92);
}

.tab.is-on {
  color: var(--system-blue);
  font-weight: 600;
}

.tab.is-on svg {
  opacity: 1;
}

.tab:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: -3px;
}

.chat {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px 20px 12px;
  scrollbar-width: none;
}

.chat::-webkit-scrollbar {
  display: none;
}

.pane {
  display: flex;
  flex-direction: column;
  gap: 2px;
  animation: pane-in var(--dur-ui, 0.28s) var(--ease-emphasis) both;
}

@keyframes pane-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

/* ---------- 欢迎卡 ---------- */
.hello {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  border-radius: 18px;
  background: var(--apple-grey);
}

.hello-top {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.hello-title {
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.015em;
  line-height: 1.4;
  color: var(--label);
}

.hello-sub {
  margin: 3px 0 0;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--label-2);
}

.hello-body {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--label-2);
}

.hello-warn {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 0;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--warn-bg);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.5;
}

.hello-warn svg {
  flex: none;
  margin-top: 1px;
}

.caps {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.cap {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 9px 0 10px;
  border: 0;
  border-radius: 999px;
  background: var(--card-white);
  color: var(--label-2);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  box-shadow: inset 0 0 0 1px var(--line);
  transition: color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis),
    transform var(--dur-base) var(--ease-emphasis);
}

.cap:hover:not(:disabled) {
  color: var(--system-blue);
  box-shadow: inset 0 0 0 1px rgba(0, 113, 227, 0.4);
}

.cap:active:not(:disabled) {
  transform: scale(0.96);
}

.cap:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 2px;
}

.cap:disabled {
  opacity: 0.5;
  cursor: default;
}

.cap-go {
  color: var(--label-3);
  transition: transform var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.cap:hover:not(:disabled) .cap-go {
  transform: translateX(1px);
  color: var(--system-blue);
}

.hello-tap {
  margin: 0;
  font-size: 12px;
  line-height: 1.45;
  color: var(--label-3);
}

/* ---------- 分组标题 ---------- */
.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  margin: 18px 2px 8px;
}

.section-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--label);
}

.section-hint {
  font-size: 12px;
  color: var(--label-3);
}

/* ---------- 建议列表：灰底分组卡片，一行一个动作 ---------- */
.sug-group {
  display: flex;
  flex-direction: column;
  border-radius: 16px;
  background: var(--apple-grey);
  overflow: hidden;
}

.sug {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 48px;
  padding: 10px 12px 10px 14px;
  text-align: left;
  font-size: 13.5px;
  line-height: 1.45;
  color: var(--label);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.sug + .sug {
  border-top: 1px solid rgba(0, 0, 0, 0.055);
}

.sug:hover {
  background: rgba(0, 0, 0, 0.045);
}

.sug:active {
  background: rgba(0, 0, 0, 0.075);
}

.sug-glyph {
  width: 28px;
  height: 28px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 8px;
  background: var(--card-white);
  color: var(--system-blue);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}

.sug-text {
  flex: 1;
  min-width: 0;
}

.sug .chev {
  flex: none;
  color: var(--label-3);
  transition: transform var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.sug:hover .chev {
  transform: translateX(2px);
  color: var(--system-blue);
}

/* ---------- 技能 / 工作流页头 ---------- */
.pane-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.pane-title {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--label);
}

.pane-sub {
  margin: 4px 0 0;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--label-2);
}

.pane-head .icon-btn {
  flex: none;
  width: 34px;
  height: 34px;
  color: var(--label-2);
}

/* 骨架也排成卡片网格：加载完不会有「一坨灰条突然变成两列卡片」的跳感 */
.skeleton-group {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(268px, 1fr));
  gap: 10px;
}

.sk-row {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 13px 14px;
  border-radius: 14px;
  background: var(--card-white);
  border: 1px solid var(--line);
}

.sk {
  display: block;
  border-radius: 6px;
  background: linear-gradient(
    90deg,
    rgba(0, 0, 0, 0.06) 25%,
    rgba(0, 0, 0, 0.03) 37%,
    rgba(0, 0, 0, 0.06) 63%
  );
  background-size: 400% 100%;
  animation: shimmer 1.3s ease-in-out infinite;
}

.sk-glyph {
  width: 32px;
  height: 32px;
  flex: none;
  border-radius: 10px;
}

.sk-lines {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.sk-line {
  height: 9px;
}

.sk-line.w50 {
  width: 38%;
}

.sk-line.w85 {
  width: 82%;
}

@keyframes shimmer {
  from {
    background-position: 100% 0;
  }
  to {
    background-position: 0 0;
  }
}

/* ---------- 空态 / 错误态 ---------- */
.state-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 26px 18px;
  border-radius: 16px;
  background: var(--apple-grey);
  text-align: center;
}

.state-glyph {
  width: 40px;
  height: 40px;
  display: grid;
  place-items: center;
  margin-bottom: 4px;
  border-radius: 12px;
  background: var(--card-white);
  color: var(--label-2);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.06);
}

.state-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--label);
}

.state-desc {
  max-width: 290px;
  margin: 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--label-2);
}

.state-card .btn {
  margin-top: 8px;
  min-height: 36px;
}

/* ---------- 技能 / 工作流：卡片网格（不再是整块灰底的长条列表） ---------- */
.pick-list {
  display: grid;
  /* 268px 起跳：窄面板自动一列，820px 宽态正好两列，七条技能排成 4 行而不是一条长带 */
  grid-template-columns: repeat(auto-fill, minmax(268px, 1fr));
  gap: 10px;
}

/* display:contents 不生成盒子：卡片直接成为网格项，
   这样「选中技能下方的输入表单」才能跨整行展开（grid-column: 1 / -1） */
.pick-item {
  display: contents;
}

.pick-row {
  position: relative;
  display: flex;
  align-items: flex-start;
  gap: 11px;
  width: 100%;
  height: 100%;
  padding: 13px 14px;
  border-radius: 14px;
  background: var(--card-white);
  border: 1px solid var(--line);
  text-align: left;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    border-color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis),
    transform var(--dur-base) var(--ease-emphasis);
}

.pick-row:hover {
  border-color: rgba(0, 0, 0, 0.13);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.05), 0 8px 24px rgba(0, 0, 0, 0.04);
  transform: translateY(-1px);
}

.pick-row:active {
  transform: none;
  background: rgba(0, 0, 0, 0.02);
}

.pick-row.is-on {
  background: var(--blue-soft);
  border-color: rgba(0, 113, 227, 0.42);
  box-shadow: 0 0 0 1px rgba(0, 113, 227, 0.14);
  transform: none;
}

.pick-row.is-on:hover {
  background: rgba(0, 113, 227, 0.11);
}

.pick-row:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 1px;
}

.pick-glyph {
  width: 34px;
  height: 34px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: rgba(0, 0, 0, 0.045);
  color: var(--label-2);
  transition: color var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis);
}

/* 类别色调：只染图标底与图标色，卡片本体保持中性，避免整页七彩 */
.pick-row.tone-make .pick-glyph {
  background: rgba(255, 149, 0, 0.13);
  color: #a75a00;
}

.pick-row.tone-read .pick-glyph {
  background: rgba(0, 113, 227, 0.1);
  color: var(--blue-deep);
}

.pick-row.tone-ask .pick-glyph {
  background: rgba(52, 199, 89, 0.14);
  color: #1a7f37;
}

.pick-row.tone-flow .pick-glyph {
  background: rgba(88, 86, 214, 0.11);
  color: #4b49c6;
}

.pick-row.is-on .pick-glyph {
  background: var(--system-blue);
  color: #fff;
}

.pick-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.pick-top {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  /* 右边留出勾选圈的位置，长名字不会压到圈上 */
  padding-right: 22px;
}

.pick-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.012em;
  color: var(--label);
}

.pick-tag {
  flex: none;
  padding: 2px 6px;
  border-radius: 5px;
  background: rgba(0, 0, 0, 0.05);
  font-size: 10.5px;
  font-weight: 500;
  line-height: 14px;
  color: var(--label-2);
}

.pick-desc {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  /* 固定两行高度：说明有一行也有两行的，卡片高度不一致会让每一行都参差不齐 */
  min-height: 36px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--label-2);
}

/* 勾选圈挪到卡片右上角：不再孤零零挂在一行文字的尽头 */
.pick-check {
  position: absolute;
  top: 12px;
  right: 12px;
  width: 20px;
  height: 20px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  color: #fff;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis);
}

.pick-check:not(.on) {
  box-shadow: inset 0 0 0 1.5px var(--line-2);
}

.pick-row:hover .pick-check:not(.on) {
  box-shadow: inset 0 0 0 1.5px rgba(0, 0, 0, 0.2);
}

.pick-check.on {
  background: var(--system-blue);
}

/* 「去编排」这类补位卡：虚线、无实底，一眼看出不是已有条目而是入口 */
.pick-add {
  background: transparent;
  border-style: dashed;
  border-color: rgba(0, 0, 0, 0.16);
  box-shadow: none;
}

.pick-add .pick-glyph {
  background: rgba(0, 0, 0, 0.035);
  color: var(--label-3);
}

.pick-add .pick-name {
  color: var(--label-2);
}

.pick-add:hover {
  border-color: rgba(0, 113, 227, 0.4);
  background: rgba(0, 113, 227, 0.04);
  box-shadow: none;
  transform: none;
}

.pick-add:hover .pick-glyph {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.pick-add:hover .pick-name {
  color: var(--blue-deep);
}

/* ---------- 选中技能后的输入表单 ---------- */
.form-card {
  margin-top: 10px;
  padding: 14px 15px;
  border-radius: 16px;
  background: var(--card-white);
  border: 1px solid var(--line);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
}

.pick-item .form-card {
  /* 跨整行展开：卡片是两列网格，表单必须是网格级元素才能撑满 */
  grid-column: 1 / -1;
  margin: 0 0 2px;
  border-color: rgba(0, 113, 227, 0.16);
  box-shadow: 0 2px 12px rgba(0, 0, 0, 0.05);
  animation: form-in var(--dur-base) var(--ease-emphasis) both;
}

@keyframes form-in {
  from {
    opacity: 0;
    transform: translateY(-4px);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

.form-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.form-title {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.form-badge {
  flex: none;
  padding: 4px 8px;
  border-radius: 999px;
  background: var(--blue-soft);
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  color: var(--system-blue);
}

.form-desc {
  margin: 6px 0 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--label-2);
}

.form-warn {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin-top: 10px;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--warn-bg);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.5;
}

.form-warn svg {
  flex: none;
  margin-top: 1px;
}

.field-wrap {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-top: 12px;
}

.field-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--label-2);
}

.req {
  margin-left: 3px;
  font-style: normal;
  color: var(--danger);
}

.field {
  width: 100%;
  height: 40px;
  padding: 0 12px;
  border: 1px solid var(--line-2);
  border-radius: 12px;
  background: var(--fill-2);
  font-family: inherit;
  font-size: 13px;
  color: var(--label);
  outline: none;
  transition: border-color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis);
}

select.field {
  appearance: none;
  -webkit-appearance: none;
  padding-right: 34px;
  background-image: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23666669' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'><path d='M6.4 9.6 12 15.2l5.6-5.6'/></svg>");
  background-repeat: no-repeat;
  background-position: right 12px center;
  background-size: 12px;
  cursor: pointer;
}

.field:focus {
  border-color: var(--system-blue);
  background-color: var(--card-white);
  box-shadow: 0 0 0 3px var(--blue-soft);
}

.form-note {
  margin-top: 10px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--label-2);
}

/* 表单里的「直接生成」是这一屏唯一的主操作：给它实心蓝，别用灰色的次要按钮样式 */
.form-run {
  width: 100%;
  min-height: 38px;
  margin-top: 12px;
  border-radius: 10px;
  background: var(--system-blue);
  color: #fff;
  font-size: 13px;
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.22);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.form-run:hover:not(:disabled) {
  background: #0062c4;
}

.form-run:active:not(:disabled) {
  background: #0057ad;
}

.form-run:disabled {
  opacity: 0.45;
  box-shadow: none;
}

/* ---------- 底部输入区 ---------- */
.composer {
  flex: none;
  padding: 10px 18px 14px;
  border-top: 1px solid var(--line);
  background: var(--card-white);
}

.cite-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 6px;
}

.cite-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 36px;
  padding: 0 4px 0 0;
  border-radius: 10px;
  color: var(--label);
}

.cite-toggle:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 2px;
}

.switch {
  position: relative;
  width: 38px;
  height: 22px;
  flex: none;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.18);
  transition: background-color var(--dur-ui, 0.28s) var(--ease-emphasis);
}

.switch i {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
  transition: transform var(--dur-ui, 0.28s) var(--ease-emphasis);
}

.switch.is-on {
  background: var(--system-blue);
}

.switch.is-on i {
  transform: translateX(16px);
}

.cite-label {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--label);
}

.cite-hint {
  font-size: 12px;
  color: var(--label-3);
  text-align: right;
}

.mode-hint {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 24px;
  margin-bottom: 6px;
  font-size: 12px;
  line-height: 1.4;
  color: var(--label-2);
}

.mode-hint svg {
  flex: none;
  color: var(--system-blue);
}

.mode-hint .ellipsis {
  flex: 1;
  min-width: 0;
}

.input-row {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 44px;
  padding: 0 6px 0 15px;
  border: 1px solid transparent;
  border-radius: 999px;
  background: var(--apple-grey);
  transition: border-color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis);
}

.input-row:focus-within {
  border-color: var(--system-blue);
  background: var(--card-white);
  box-shadow: 0 0 0 3px var(--blue-soft);
}

.ask {
  flex: 1;
  min-width: 0;
  height: 100%;
  border: 0;
  outline: none;
  background: transparent;
  font-family: inherit;
  font-size: 13.5px;
  color: var(--label);
}

.ask::placeholder {
  color: var(--label-3);
  opacity: 1;
}

.send {
  width: 34px;
  height: 34px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.1);
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis),
    transform var(--dur-base) var(--ease-emphasis);
}

.send.ready {
  background: var(--system-blue);
  color: #fff;
}

.send.ready:hover {
  background: var(--system-blue-hover);
}

.send.ready:active {
  transform: scale(0.92);
}

.send:disabled {
  cursor: default;
}

.disclaimer {
  margin-top: 9px;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--label-3);
  text-align: center;
}

/* ---------- 历史会话 ---------- */
.history {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 6px 20px 12px;
}

.history-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0 12px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--label);
}

.history-head .icon-btn {
  width: 34px;
  height: 34px;
  color: var(--label-2);
}

.history-head .ellipsis {
  flex: 1;
  min-width: 0;
}

.history-count {
  flex: none;
  font-size: 12px;
  font-weight: 400;
  color: var(--label-3);
}

.history-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 2px;
  scrollbar-width: none;
}

.history-body::-webkit-scrollbar {
  display: none;
}

.history-body :deep(.thread) {
  margin-top: 6px;
}

.list-row {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  width: 100%;
  padding: 11px 12px;
  border-radius: 12px;
  text-align: left;
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.list-row:hover {
  background: var(--apple-grey);
}

.list-row:active {
  background: rgba(0, 0, 0, 0.07);
}

.row-name {
  max-width: 100%;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--label);
}

.row-desc {
  font-size: 12px;
  color: var(--label-3);
}

.empty-line {
  padding: 18px 4px;
  text-align: center;
  font-size: 12.5px;
  color: var(--label-3);
}

/* ---------- 详情面板 ---------- */
.detail {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px 20px 20px;
  scrollbar-width: none;
}

.detail::-webkit-scrollbar {
  display: none;
}

.detail-title {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--label);
}

.detail-sub {
  margin: 4px 0 14px;
  font-size: 12.5px;
  color: var(--label-2);
}

.d-kv {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 16px;
  padding: 11px 2px;
  border-bottom: 1px solid var(--sep);
  font-size: 13px;
}

.d-kv span {
  color: var(--label-2);
}

.d-kv b {
  font-weight: 600;
  color: var(--label);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

/* ============================================================
   大尺寸（内容区收起后，助手接管整块内容区）
   窄栏是「侧边对话」，宽态是一块完整的工作区：标题、模式、
   一张大输入卡都居中收到 860px 的可读宽度里，不随窗口无限拉开。
   ============================================================ */
.aside.is-wide .switch-row {
  padding: 16px 24px 4px;
}

.restore-btn {
  margin-right: 4px;
  color: var(--label-2);
}

.wide-home {
  flex: 1;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  /* 内容块整体压到视觉中线上方（HIG 的「先给结论，再给操作」），
     小窗口用 clamp 兜住，不会顶到卡边 */
  padding: clamp(20px, 5vh, 48px) 32px clamp(80px, 26vh, 240px);
  overflow-y: auto;
}

.wide-body {
  width: 100%;
  max-width: 860px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 18px;
}

.wide-title {
  margin: 0;
  font-size: clamp(24px, 2.4vw, 32px);
  line-height: 1.2;
  font-weight: 600;
  letter-spacing: -0.03em;
  color: var(--label);
  text-align: center;
}

/* 模式胶囊：对应窄栏的四个 tab，宽态下排成一行居中 */
.wide-modes {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 8px;
}

.wmode {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 15px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  font-size: 13px;
  font-weight: 500;
  letter-spacing: -0.005em;
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis),
    transform var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis);
}

.wmode svg {
  opacity: 0.75;
}

.wmode:hover {
  background: rgba(0, 0, 0, 0.07);
  color: var(--label);
}

.wmode:active {
  transform: scale(0.96);
}

.wmode.is-on {
  background: var(--system-blue);
  color: #fff;
  box-shadow: 0 4px 14px rgba(0, 113, 227, 0.28);
}

.wmode.is-on svg {
  opacity: 1;
}

/* 大输入卡：白底 + 一圈浅描边 + 一层散开的阴影，输入区自己撑高 */
.wide-input {
  width: 100%;
  margin-top: 6px;
  padding: 16px 16px 12px;
  border: 1px solid var(--line-2);
  border-radius: 18px;
  background: var(--card-white);
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.06);
  transition: border-color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis);
}

.wide-input:focus-within {
  border-color: rgba(0, 113, 227, 0.5);
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.06), 0 0 0 4px rgba(0, 113, 227, 0.1);
}

.wide-ask {
  display: block;
  width: 100%;
  min-height: 58px;
  max-height: 200px;
  padding: 0;
  border: 0;
  outline: none;
  background: transparent;
  font-family: inherit;
  font-size: 15px;
  line-height: 1.6;
  color: var(--label);
  resize: none;
}

.wide-ask::placeholder {
  color: var(--label-3);
  opacity: 1;
}

.wide-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 10px;
}

.wide-cite {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 32px;
  padding: 0 12px 0 8px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  font-size: 12.5px;
  font-weight: 500;
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.wide-cite:hover {
  background: rgba(0, 0, 0, 0.07);
  color: var(--label);
}

.wide-cite .switch {
  width: 32px;
  height: 18px;
}

.wide-cite .switch i {
  width: 14px;
  height: 14px;
}

.wide-cite .switch.is-on i {
  transform: translateX(14px);
}

.wide-bar-right {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* 模型胶囊：点开是档案列表（选完立即生效），列表底部可以就地新增 */
.model-wrap {
  position: relative;
  flex: none;
}

.model-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 190px;
  height: 30px;
  padding: 0 9px 0 12px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  font-size: 12px;
  font-weight: 500;
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.model-chip:hover,
.model-chip.is-open {
  background: rgba(0, 0, 0, 0.08);
  color: var(--label);
}

.model-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.model-caret {
  flex: none;
  opacity: 0.5;
  transition: transform var(--dur-base) var(--ease-emphasis);
}

.model-chip.is-open .model-caret {
  transform: rotate(180deg);
  opacity: 0.8;
}

/* 向上展开的弹层：fixed 贴着胶囊算位置，不会被输入区裁掉 */
.model-pop {
  position: fixed;
  z-index: 70;
  max-height: min(52vh, 460px);
  padding: 6px;
  border-radius: 14px;
  border: 1px solid var(--line-2);
  background: var(--card-white);
  box-shadow: 0 18px 44px rgba(0, 0, 0, 0.16), 0 1px 2px rgba(0, 0, 0, 0.06);
  overflow-y: auto;
  animation: model-pop-in 180ms var(--ease-move) both;
}

@keyframes model-pop-in {
  from {
    opacity: 0;
    transform: translateY(8px) scale(0.985);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

.pop-head {
  padding: 6px 9px 8px;
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--label-3);
}

.pop-head.is-form {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 2px 4px 8px;
  font-size: 13px;
  letter-spacing: -0.01em;
  color: var(--label);
}

.pop-back {
  width: 26px;
  height: 26px;
  color: var(--label-2);
}

.model-row {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 8px 10px;
  border-radius: 10px;
  text-align: left;
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.model-row:hover {
  background: rgba(0, 0, 0, 0.045);
}

.model-row-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.model-row-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.model-row-sub {
  font-size: 11.5px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.model-row-check {
  flex: none;
  color: var(--system-blue);
}

.model-row-busy {
  flex: none;
  font-size: 11px;
  color: var(--label-3);
}

.pop-sep {
  height: 1px;
  margin: 6px;
  background: var(--line);
}

.model-add {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 9px 10px;
  border-radius: 10px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--system-blue);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.model-add:hover {
  background: var(--blue-soft);
}

.pop-empty {
  padding: 10px;
  font-size: 12px;
  color: var(--label-3);
}

.pop-field {
  display: block;
  padding: 0 8px 8px;
}

.pop-field > span {
  display: block;
  margin-bottom: 4px;
  font-size: 11.5px;
  color: var(--label-3);
}

.pop-field input {
  width: 100%;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--line-2);
  border-radius: 8px;
  background: var(--fill-2);
  font-size: 12.5px;
  color: var(--label);
  outline: none;
  transition: border-color var(--dur-base) var(--ease-emphasis),
    box-shadow var(--dur-base) var(--ease-emphasis),
    background-color var(--dur-base) var(--ease-emphasis);
}

.pop-field input:focus {
  border-color: rgba(0, 113, 227, 0.55);
  background: var(--card-white);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.1);
}

.pop-error {
  margin: 0 10px 8px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--danger);
}

.pop-submit {
  width: calc(100% - 16px);
  margin: 2px 8px 0;
  height: 34px;
  font-size: 12.5px;
}

.pop-note {
  margin: 8px 10px 6px;
  font-size: 11px;
  line-height: 1.4;
  color: var(--label-3);
}

.wide-input .send {
  width: 38px;
  height: 38px;
}

.wide-sug {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 6px;
}

.wide-sug-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 12px;
  border-radius: var(--radius-buttons);
  font-size: 12.5px;
  color: var(--label-3);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.wide-sug-btn:hover {
  background: rgba(0, 0, 0, 0.05);
  color: var(--label);
}

.wide-sug-btn svg {
  opacity: 0.7;
}

.wide-note {
  margin: 0;
  font-size: 11.5px;
  color: var(--label-3);
  text-align: center;
}

/* 宽态有对话时：线程与输入行同样收在 820px 里，行长和阅读节奏保持一致 */
.aside.is-wide .who {
  padding: 8px 28px 12px;
}

.aside.is-wide .tabs {
  justify-content: center;
  padding: 0 24px;
  border-bottom: 1px solid var(--line);
}

.aside.is-wide .chat {
  padding: 24px 36px 12px;
}

.aside.is-wide .pane {
  width: 100%;
  max-width: 820px;
  margin: 0 auto;
}

.aside.is-wide .composer {
  display: flex;
  flex-direction: column;
  padding: 12px 36px 18px;
}

.aside.is-wide .composer > * {
  width: 100%;
  max-width: 820px;
  margin-left: auto;
  margin-right: auto;
}

.aside.is-wide .input-row {
  height: 52px;
  padding: 0 9px 0 20px;
}

.aside.is-wide .ask {
  font-size: 14.5px;
}

/* 详情的键值行在宽态下别拉成一条长带，收在同样 820px 的可读宽度 */
.aside.is-wide .detail {
  width: 100%;
  max-width: 820px;
  margin: 0 auto;
  padding: 8px 24px 24px;
}

/* ---------- 触控 / 动效降级 ---------- */
@media (pointer: coarse) {
  .tabs {
    height: 52px;
  }

  .tab {
    height: 52px;
  }

  .who .icon-btn,
  .pane-head .icon-btn,
  .collapse-btn,
  .history-head .icon-btn {
    width: 40px;
    height: 40px;
  }

  .cite-toggle {
    min-height: 44px;
  }

  .send {
    width: 36px;
    height: 36px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .pane {
    animation: none;
  }

  .sk {
    animation: none;
  }

  .pick-item .form-card {
    animation: none;
  }
}
</style>