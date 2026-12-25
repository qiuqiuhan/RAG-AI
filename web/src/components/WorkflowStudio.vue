<script setup>
/**
 * 工作流编排：新建 / 编辑 / 删除工作流。
 * 一条工作流是一串步骤：提示词（llm，可选先检索知识库）或技能（skill，复用技能中心）。
 * 模板变量：{input} 用户输入 · {prev} 上一步输出 · {step:步骤名} 指定步骤输出。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { notify, state } from '../store'

const emit = defineEmits(['confirm'])

const workflows = ref([])
const skills = ref([])
const loading = ref(false)
const error = ref('')
const saving = ref(false)
const editorOpen = ref(false)
const formError = ref('')

const form = reactive({
  id: '',
  name: '',
  description: '',
  steps: [],
})

const docs = computed(() => state.docs || [])

const WHEN_OPTIONS = [
  { value: '', label: '总是执行' },
  { value: 'nonempty', label: '上一步有输出' },
  { value: 'empty', label: '上一步无输出' },
  { value: 'contains', label: '上一步包含指定文本' },
  { value: 'not_contains', label: '上一步不包含指定文本' },
]

function skillById(id) {
  return skills.value.find((item) => item.id === id) || null
}

function skillInputs(step) {
  const skill = skillById(step.skill)
  return Array.isArray(skill?.inputs) ? skill.inputs : []
}

function docName(id) {
  return docs.value.find((doc) => doc.id === id)?.name || id
}

async function loadWorkflows() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.get('/workflows')
    workflows.value = data.workflows || []
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

async function loadSkills() {
  if (skills.value.length) return
  try {
    const data = await api.get('/skills')
    skills.value = data.skills || []
  } catch (err) {
    notify(`读取技能列表失败：${err.message}`)
  }
}

function blankStep(type = 'llm') {
  return {
    name: `步骤${form.steps.length + 1}`,
    type,
    prompt: '',
    retrieval: '',
    skill: skills.value[0]?.id || '',
    values: {},
    when: '',
    whenKeyword: '',
  }
}

function toEditableStep(step) {
  const raw = String(step?.when || '').trim()
  let when = raw
  let whenKeyword = ''
  if (raw.startsWith('contains:')) {
    when = 'contains'
    whenKeyword = raw.slice('contains:'.length)
  } else if (raw.startsWith('not_contains:')) {
    when = 'not_contains'
    whenKeyword = raw.slice('not_contains:'.length)
  }
  return {
    name: step?.name || '',
    type: step?.type === 'skill' ? 'skill' : 'llm',
    prompt: step?.prompt || '',
    retrieval: step?.retrieval || '',
    skill: step?.skill || skills.value[0]?.id || '',
    values: { ...(step?.values || {}) },
    when,
    whenKeyword,
  }
}

async function newWorkflow() {
  await loadSkills()
  Object.assign(form, { id: '', name: '', description: '', steps: [blankStep('llm')] })
  formError.value = ''
  editorOpen.value = true
}

async function editWorkflow(item) {
  await loadSkills()
  try {
    const data = await api.get(`/workflows/${item.id}`)
    const wf = data.workflow || {}
    Object.assign(form, {
      id: wf.id || item.id,
      name: wf.name || '',
      description: wf.description || '',
      steps: (wf.steps || []).map(toEditableStep),
    })
    formError.value = ''
    editorOpen.value = true
  } catch (err) {
    notify(`读取工作流失败：${err.message}`)
  }
}

function closeEditor() {
  if (saving.value) return
  editorOpen.value = false
  formError.value = ''
}

function addStep(type) {
  form.steps.push(blankStep(type))
}

function removeStep(index) {
  form.steps.splice(index, 1)
}

function moveStep(index, delta) {
  const target = index + delta
  if (target < 0 || target >= form.steps.length) return
  const [item] = form.steps.splice(index, 1)
  form.steps.splice(target, 0, item)
}

function onSkillChange(step) {
  step.values = {}
}

function stepValue(step, key) {
  if (!step.values[key]) step.values[key] = ''
  return step.values[key]
}

function shortTime(ts) {
  if (!ts) return ''
  return new Date(Number(ts) * 1000).toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function validate() {
  if (!form.name.trim()) return '先给工作流起个名字。'
  if (!form.steps.length) return '至少要有一个步骤。'
  const names = new Set()
  for (let i = 0; i < form.steps.length; i += 1) {
    const step = form.steps[i]
    const name = step.name.trim()
    if (!name) return `第 ${i + 1} 步还没有步骤名。`
    if (names.has(name)) return `步骤名「${name}」重复了，步骤名要唯一（{step:步骤名} 靠它取结果）。`
    names.add(name)
    if (step.type === 'skill') {
      if (!step.skill) return `第 ${i + 1} 步（${name}）还没有选技能。`
    } else if (!step.prompt.trim()) {
      return `第 ${i + 1} 步（${name}）还没有填提示词。`
    }
    if ((step.when === 'contains' || step.when === 'not_contains') && !step.whenKeyword.trim()) {
      return `第 ${i + 1} 步（${name}）选了「${WHEN_OPTIONS.find((o) => o.value === step.when)?.label}」，要填判断文本。`
    }
  }
  return ''
}

function buildPayload() {
  return {
    id: form.id || undefined,
    name: form.name.trim(),
    description: form.description.trim(),
    steps: form.steps.map((step) => {
      const clean = { name: step.name.trim(), type: step.type }
      if (step.type === 'skill') {
        clean.skill = step.skill
        const values = {}
        for (const inp of skillInputs(step)) {
          const value = String(step.values?.[inp.key] || '').trim()
          if (value) values[inp.key] = value
        }
        clean.values = values
      } else {
        clean.prompt = step.prompt.trim()
        if (step.retrieval.trim()) clean.retrieval = step.retrieval.trim()
      }
      if (step.when === 'contains' || step.when === 'not_contains') {
        clean.when = `${step.when}:${step.whenKeyword.trim()}`
      } else if (step.when) {
        clean.when = step.when
      }
      return clean
    }),
  }
}

async function save() {
  if (saving.value) return
  const problem = validate()
  formError.value = problem
  if (problem) return
  saving.value = true
  try {
    const res = await api.post('/workflows', buildPayload())
    const saved = res.workflow || {}
    notify(`已保存「${saved.name || form.name}」· 到右侧助手「工作流」里选中即可运行`)
    editorOpen.value = false
    formError.value = ''
    await loadWorkflows()
  } catch (err) {
    formError.value = `保存失败：${err.message}`
  } finally {
    saving.value = false
  }
}

function askDelete(item) {
  emit('confirm', {
    tone: 'danger',
    icon: 'trash',
    title: '删除工作流',
    message: `确定删除「${item.name}」吗？删除后右侧助手的工作流列表里也不会再出现。`,
    confirmText: '删除',
    danger: true,
    run: async () => {
      try {
        await api.del(`/workflows/${item.id}`)
        notify(`已删除「${item.name}」`)
        if (form.id === item.id) editorOpen.value = false
        await loadWorkflows()
      } catch (err) {
        notify(`删除失败：${err.message}`)
      }
    },
  })
}

onMounted(loadWorkflows)
</script>

<template>
  <div class="wf-studio">
    <section class="panel wf-hero">
      <div class="wf-hero-text">
        <h3>工作流编排</h3>
        <p>
          把「提示词」和「技能」串成一条执行链：上一步的输出用 <code>{prev}</code> 传给下一步，也可以按条件跳过某一步。
          保存后，在右侧助手的「工作流」里选中它即可运行。
        </p>
      </div>
      <button class="btn primary" type="button" @click="newWorkflow">
        <Icon name="plus" :size="14" />
        <span>新建工作流</span>
      </button>
    </section>

    <!-- 编排器 -->
    <section v-if="editorOpen" class="panel wf-editor" aria-label="工作流编排器">
      <header class="wf-editor-head">
        <div>
          <h3>{{ form.id ? '编辑工作流' : '新建工作流' }}</h3>
          <p>
            模板变量：<code>{input}</code> 用户输入 · <code>{prev}</code> 上一步输出 ·
            <code>{step:步骤名}</code> 指定步骤输出；条件不满足的步骤会自动跳过。
          </p>
        </div>
        <div class="wf-editor-actions">
          <button class="btn ghost" type="button" :disabled="saving" @click="closeEditor">取消</button>
          <button class="btn primary" type="button" :disabled="saving" @click="save">
            {{ saving ? '保存中…' : '保存工作流' }}
          </button>
        </div>
      </header>

      <div class="wf-meta">
        <label class="wf-field">
          <span class="wf-label">名称 <i aria-hidden="true">*</i></span>
          <input v-model="form.name" class="field" maxlength="40" placeholder="例如：接口对接评估" />
        </label>
        <label class="wf-field">
          <span class="wf-label">说明（选填）</span>
          <input v-model="form.description" class="field" maxlength="200" placeholder="一句话说明这条链路做什么" />
        </label>
      </div>

      <div class="wf-steps">
        <article v-for="(step, index) in form.steps" :key="index" class="wf-step">
          <header class="wf-step-head">
            <span class="wf-step-no">{{ index + 1 }}</span>
            <input
              v-model="step.name"
              class="field wf-step-name"
              maxlength="20"
              placeholder="步骤名（唯一）"
              :aria-label="`第 ${index + 1} 步名称`"
            />
            <div class="wf-type" role="group" :aria-label="`第 ${index + 1} 步类型`">
              <button
                type="button"
                class="wf-type-btn"
                :class="{ 'is-on': step.type === 'llm' }"
                :aria-pressed="step.type === 'llm'"
                @click="step.type = 'llm'"
              >
                提示词
              </button>
              <button
                type="button"
                class="wf-type-btn"
                :class="{ 'is-on': step.type === 'skill' }"
                :aria-pressed="step.type === 'skill'"
                @click="step.type = 'skill'; onSkillChange(step)"
              >
                技能
              </button>
            </div>
            <div class="wf-step-ops">
              <button
                type="button"
                class="icon-btn"
                title="上移"
                aria-label="上移这一步"
                :disabled="index === 0"
                @click="moveStep(index, -1)"
              >
                <Icon name="chevron-up" :size="14" />
              </button>
              <button
                type="button"
                class="icon-btn"
                title="下移"
                aria-label="下移这一步"
                :disabled="index === form.steps.length - 1"
                @click="moveStep(index, 1)"
              >
                <Icon name="chevron-down" :size="14" />
              </button>
              <button type="button" class="icon-btn danger" title="删除步骤" aria-label="删除这一步" @click="removeStep(index)">
                <Icon name="trash" :size="14" />
              </button>
            </div>
          </header>

          <div v-if="step.type === 'llm'" class="wf-step-body">
            <label class="wf-field">
              <span class="wf-label">提示词 <i aria-hidden="true">*</i></span>
              <textarea
                v-model="step.prompt"
                class="field wf-textarea"
                rows="4"
                placeholder="例如：把下面的内容整理成一份要点清单，分条列出：&#10;{prev}"
              />
            </label>
            <label class="wf-field">
              <span class="wf-label">先检索知识库（选填）</span>
              <input
                v-model="step.retrieval"
                class="field"
                placeholder="填检索问题，例如：{input}；留空则不检索"
              />
            </label>
          </div>

          <div v-else class="wf-step-body">
            <label class="wf-field">
              <span class="wf-label">技能 <i aria-hidden="true">*</i></span>
              <select v-model="step.skill" class="field" @change="onSkillChange(step)">
                <option v-if="!skills.length" value="">（还没有可用技能）</option>
                <option v-for="skill in skills" :key="skill.id" :value="skill.id">
                  {{ skill.name }}（{{ skill.id }}）
                </option>
              </select>
            </label>
            <div v-if="skillById(step.skill)" class="wf-bind">
              <p class="wf-bind-hint">
                参数绑定（支持模板变量；文本类留空会自动填上一步输出 {{ '{prev}' }}）
              </p>
              <label v-for="inp in skillInputs(step)" :key="inp.key" class="wf-field">
                <span class="wf-label">
                  {{ inp.label }}（{{ inp.key }}）<i v-if="inp.required" aria-hidden="true">*</i>
                </span>
                <select
                  v-if="inp.type === 'document'"
                  class="field"
                  :value="stepValue(step, inp.key)"
                  @change="step.values[inp.key] = $event.target.value"
                >
                  <option value="">使用文档 id…</option>
                  <option v-for="doc in docs" :key="doc.id" :value="doc.id">
                    {{ doc.name }}（{{ doc.id }}）
                  </option>
                  <option
                    v-if="stepValue(step, inp.key) && !docs.some((d) => d.id === stepValue(step, inp.key))"
                    :value="stepValue(step, inp.key)"
                  >
                    {{ docName(stepValue(step, inp.key)) }}
                  </option>
                </select>
                <input
                  v-else
                  class="field"
                  :value="stepValue(step, inp.key)"
                  :placeholder="inp.placeholder || '支持 {input} / {prev} 等模板变量'"
                  @input="step.values[inp.key] = $event.target.value"
                />
              </label>
            </div>
          </div>

          <div class="wf-when">
            <label class="wf-field wf-when-select">
              <span class="wf-label">执行条件</span>
              <select v-model="step.when" class="field">
                <option v-for="opt in WHEN_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
              </select>
            </label>
            <label v-if="step.when === 'contains' || step.when === 'not_contains'" class="wf-field wf-when-kw">
              <span class="wf-label">判断文本</span>
              <input v-model="step.whenKeyword" class="field" placeholder="例如：待确认" />
            </label>
            <p v-if="index === 0" class="wf-when-note">第 1 步总是执行，条件从第 2 步开始生效。</p>
          </div>
        </article>
      </div>

      <div class="wf-add-row">
        <button class="btn ghost" type="button" @click="addStep('llm')">
          <Icon name="plus" :size="14" /><span>添加提示词步骤</span>
        </button>
        <button class="btn ghost" type="button" @click="addStep('skill')">
          <Icon name="plus" :size="14" /><span>添加技能步骤</span>
        </button>
      </div>

      <p v-if="formError" class="wf-alert" role="alert">
        <Icon name="alert" :size="14" />
        <span>{{ formError }}</span>
      </p>
    </section>

    <!-- 已保存列表 -->
    <section class="panel wf-list-panel">
      <header class="wf-list-head">
        <div>
          <h3>已保存的工作流</h3>
          <p>{{ workflows.length ? `共 ${workflows.length} 条 · 在右侧助手「工作流」里选中即可运行` : '还没有保存过工作流' }}</p>
        </div>
        <button class="icon-btn" type="button" title="刷新" aria-label="刷新工作流列表" :disabled="loading" @click="loadWorkflows">
          <Icon name="refresh" :size="15" />
        </button>
      </header>

      <div v-if="loading" class="wf-state" role="status">正在读取工作流…</div>
      <div v-else-if="error" class="wf-state error" role="alert">
        <b>工作流列表没读出来</b>
        <p>{{ error }}</p>
        <button class="btn" type="button" @click="loadWorkflows">重试</button>
      </div>
      <div v-else-if="!workflows.length" class="wf-state empty">
        <span class="wf-state-ico"><Icon name="flow" :size="20" /></span>
        <b>还没有工作流</b>
        <p>点「新建工作流」，先放一个提示词步骤，或者串一个技能步骤，保存后就能在右侧助手运行。</p>
        <button class="btn primary" type="button" @click="newWorkflow">新建第一条工作流</button>
      </div>
      <div v-else class="wf-cards">
        <article v-for="item in workflows" :key="item.id" class="wf-card" :class="{ 'is-editing': form.id === item.id }">
          <div class="wf-card-main">
            <div class="wf-card-top">
              <span class="wf-card-glyph"><Icon name="flow" :size="16" /></span>
              <h4>{{ item.name }}</h4>
              <span class="wf-chip">{{ item.steps || 0 }} 步</span>
            </div>
            <p class="wf-card-desc">{{ item.description || '（没有填写说明）' }}</p>
          </div>
          <div class="wf-card-actions">
            <button class="btn" type="button" @click="editWorkflow(item)">
              <Icon name="pencil" :size="14" /><span>编辑</span>
            </button>
            <button class="btn ghost danger" type="button" @click="askDelete(item)">
              <Icon name="trash" :size="14" /><span>删除</span>
            </button>
          </div>
        </article>
      </div>
    </section>
  </div>
</template>

<style scoped>
.wf-studio {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 工作流页签在「知识管理」里是最后一块：列表卡吃满剩余高度，和左右两栏白卡底边齐平 */
.wf-studio > :last-child {
  flex: 1 0 auto;
}

.wf-hero,
.wf-editor,
.wf-list-panel {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.wf-hero {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.wf-hero h3,
.wf-editor-head h3,
.wf-list-head h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.wf-hero p,
.wf-editor-head p,
.wf-list-head p {
  margin: 4px 0 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--label-2);
}

.wf-hero code,
.wf-editor-head code {
  padding: 1px 5px;
  border-radius: 5px;
  background: rgba(0, 0, 0, 0.055);
  font-size: 11.5px;
  color: var(--label);
}

.wf-hero .btn {
  flex: none;
}

.wf-editor-head,
.wf-list-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}

.wf-editor-actions {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
}

.wf-meta {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr);
  gap: 12px;
}

.wf-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}

.wf-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--label-2);
}

.wf-label i {
  margin-left: 2px;
  font-style: normal;
  color: var(--danger);
}

.wf-steps {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.wf-step {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px;
  border-radius: 14px;
  background: var(--apple-grey);
}

.wf-step-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.wf-step-no {
  width: 24px;
  height: 24px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--apple-black);
  color: #fff;
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.wf-step-name {
  flex: 1;
  min-width: 0;
  height: 36px;
  background: var(--card-white);
  font-weight: 600;
}

.wf-type {
  flex: none;
  display: inline-flex;
  padding: 2px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.07);
}

.wf-type-btn {
  height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.wf-type-btn.is-on {
  background: #fff;
  color: var(--label);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.1);
}

.wf-step-ops {
  flex: none;
  display: flex;
  align-items: center;
  gap: 2px;
}

.wf-step-ops .icon-btn {
  width: 32px;
  height: 32px;
  color: var(--label-2);
}

.wf-step-ops .icon-btn:disabled {
  opacity: 0.35;
  cursor: default;
}

.wf-step-ops .icon-btn.danger:hover:not(:disabled) {
  background: rgba(255, 59, 48, 0.1);
  color: var(--danger);
}

.wf-step-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.wf-step-body .field,
.wf-when .field {
  background: var(--card-white);
}

.wf-textarea {
  height: auto;
  min-height: 92px;
  padding: 9px 12px;
  line-height: 1.55;
  resize: vertical;
}

.wf-bind {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--card-white);
}

.wf-bind-hint {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--label-2);
}

.wf-when {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  flex-wrap: wrap;
}

.wf-when-select {
  width: 190px;
}

.wf-when-kw {
  flex: 1;
  min-width: 150px;
}

.wf-when-note {
  margin: 0 0 8px;
  font-size: 11.5px;
  color: var(--label-3);
}

.wf-add-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.wf-alert {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 0;
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(255, 59, 48, 0.08);
  color: var(--danger);
  font-size: 12.5px;
  line-height: 1.5;
}

.wf-alert svg {
  flex: none;
  margin-top: 1px;
}

.wf-list-head .icon-btn {
  flex: none;
  color: var(--label-2);
}

.wf-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 26px 18px;
  border-radius: 14px;
  background: var(--apple-grey);
  text-align: center;
  font-size: 12.5px;
  color: var(--label-2);
}

.wf-state b {
  font-size: 14px;
  color: var(--label);
}

.wf-state p {
  max-width: 380px;
  margin: 0;
  line-height: 1.55;
  color: var(--label-2);
}

.wf-state .btn {
  margin-top: 8px;
}

.wf-state.error b {
  color: var(--danger);
}

.wf-state-ico {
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

.wf-cards {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.wf-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 14px;
  border-radius: 14px;
  background: var(--apple-grey);
  transition: background-color var(--dur-base) var(--ease-emphasis);
}

.wf-card.is-editing {
  background: var(--blue-soft);
}

.wf-card-main {
  min-width: 0;
  flex: 1;
}

.wf-card-top {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.wf-card-glyph {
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

.wf-card h4 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.wf-chip {
  flex: none;
  padding: 3px 7px;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.055);
  font-size: 11px;
  font-weight: 500;
  color: var(--label-2);
}

.wf-card-desc {
  margin: 5px 0 0 36px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--label-2);
}

.wf-card-actions {
  flex: none;
  display: flex;
  align-items: center;
  gap: 6px;
}

.wf-card-actions .btn {
  min-height: 32px;
  padding: 0 10px;
  font-size: 12.5px;
}

.wf-card-actions .btn.danger {
  color: var(--danger);
}

.wf-card-actions .btn.danger:hover {
  background: rgba(255, 59, 48, 0.08);
}

@media (max-width: 720px) {
  .wf-hero {
    flex-direction: column;
    align-items: flex-start;
  }

  .wf-meta {
    grid-template-columns: 1fr;
  }

  .wf-card {
    flex-direction: column;
    align-items: stretch;
  }
}
</style>