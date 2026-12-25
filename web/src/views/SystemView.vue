<script setup>
/**
 * 系统设置：AI 模型配置（多档案、切换当前模型、测试连接）。
 * 档案存在 data/models.json；切换后下一次提问立即生效，无需重启 api.py。
 *
 * 数据源（飞书 / 微盘 / 钉盘 / Confluence / Git）原本是独立一页，
 * 它本质上是"配置"，所以并到这里当一个标签页；侧栏不再单列。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import LogPanel from '../components/LogPanel.vue'
import SourcesView from './SourcesView.vue'
import { api } from '../api'
import { refreshHealth, state } from '../store'

/* ---------------- 分段菜单：模型 / 数据源 / 资料 / 日志 ---------------- */
const TABS = [
  { key: 'model', label: '模型' },
  { key: 'sources', label: '数据源' },
  { key: 'profile', label: '资料' },
  { key: 'logs', label: '日志' },
]
const route = useRoute()
const router = useRouter()
const tab = ref(TABS.some((t) => t.key === route.query.tab) ? String(route.query.tab) : 'model')
const tabIndex = computed(() => Math.max(0, TABS.findIndex((t) => t.key === tab.value)))

function selectTab(key) {
  tab.value = key
  if (String(route.query.tab || '') !== key) {
    router.replace({ query: { ...route.query, tab: key } })
  }
}

// 从「数据浏览」点「去配置」进来时带 ?tab=sources，跟着切过去
watch(
  () => route.query.tab,
  (value) => {
    const next = String(value || '')
    if (next && TABS.some((t) => t.key === next) && next !== tab.value) tab.value = next
  },
)

const tabRefs = []
function setTabRef(el, i) {
  tabRefs[i] = el
}

function onTabKeydown(event, i) {
  const step = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0
  if (!step) return
  event.preventDefault()
  const next = (i + step + TABS.length) % TABS.length
  selectTab(TABS[next].key)
  tabRefs[next]?.focus()
}

/* ---------------- 个人资料（侧栏头像） ---------------- */
const avatarInput = ref(null)
const savingAvatar = ref(false)
const profileTip = ref('')
const profileTipWarn = ref(false)

function pickAvatar() {
  if (!savingAvatar.value) avatarInput.value?.click()
}

async function onAvatarChange(event) {
  const file = event.target.files && event.target.files[0]
  event.target.value = ''
  if (!file) return
  if (!String(file.type || '').startsWith('image/')) {
    profileTipWarn.value = true
    profileTip.value = '请选择图片文件（PNG / JPG / WebP）'
    return
  }
  if (file.size > 8 * 1024 * 1024) {
    profileTipWarn.value = true
    profileTip.value = '图片不能超过 8 MB'
    return
  }
  savingAvatar.value = true
  profileTip.value = ''
  try {
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(String(reader.result || ''))
      reader.onerror = () => reject(new Error('读取图片失败'))
      reader.readAsDataURL(file)
    })
    const res = await api.saveAvatar(dataUrl)
    state.profile = res
    profileTipWarn.value = false
    profileTip.value = '头像已更新，侧栏左上角已生效'
  } catch (err) {
    profileTipWarn.value = true
    profileTip.value = `上传失败：${err.message}`
  } finally {
    savingAvatar.value = false
  }
}

async function resetAvatar() {
  if (savingAvatar.value) return
  savingAvatar.value = true
  profileTip.value = ''
  try {
    const res = await api.clearAvatar()
    state.profile = res
    profileTipWarn.value = false
    profileTip.value = '已恢复默认图标'
  } catch (err) {
    profileTipWarn.value = true
    profileTip.value = `恢复失败：${err.message}`
  } finally {
    savingAvatar.value = false
  }
}

/* ---------------- AI 模型配置 ---------------- */
const PRESETS = [
  { key: 'deepseek', label: 'DeepSeek', base_url: 'https://api.deepseek.com', model: 'deepseek-chat', hint: '官方接口，OpenAI 兼容' },
  { key: 'qwen', label: '通义千问', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', hint: '阿里云百炼' },
  { key: 'kimi', label: 'Kimi', base_url: 'https://api.moonshot.cn/v1', model: 'kimi-latest', hint: '月之暗面' },
  { key: 'zhipu', label: '智谱 GLM', base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash', hint: '智谱开放平台' },
  { key: 'doubao', label: '豆包', base_url: 'https://ark.cn-beijing.volces.com/api/v3', model: '', hint: '模型填火山方舟的推理接入点 ID' },
  { key: 'openai', label: 'OpenAI', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini', hint: '需要可访问的网络' },
  { key: 'ollama', label: 'Ollama 本地', base_url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:7b', hint: '本地模型，密钥留空' },
]

const modelData = ref({ models: [], active: '', tasks: {}, routes: {} })
const modelsError = ref('')
const modelsTip = ref('')
const modelsTipWarn = ref(false)
const editing = ref(null)
const savingModel = ref(false)
const testingId = ref('')
const switching = ref('')
const deletingId = ref('')
const testResults = reactive({})

const modelList = computed(() => modelData.value.models || [])
const activeProfile = computed(() => modelList.value.find((m) => m.id === modelData.value.active) || null)

async function loadModels() {
  modelsError.value = ''
  try {
    modelData.value = await api.models()
  } catch (err) {
    modelsError.value = err.message
  }
}

function openAdd(preset = null) {
  editing.value = {
    isNew: true,
    id: '',
    label: preset ? preset.label : '',
    base_url: preset ? preset.base_url : '',
    model: preset ? preset.model : '',
    api_key: '',
    temperature: 0.2,
    extra_body: preset && preset.key === 'deepseek' ? { thinking: { type: 'disabled' } } : {},
    presetKey: preset ? preset.key : '',
  }
  modelsTip.value = ''
}

function openEdit(m) {
  editing.value = {
    isNew: false,
    id: m.id,
    label: m.label || m.id,
    base_url: m.base_url || '',
    model: m.model || '',
    api_key: '',
    temperature: typeof m.temperature === 'number' ? m.temperature : 0.2,
    extra_body: m.extra_body || {},
    presetKey: '',
    has_key: m.has_key,
    key_hint: m.key_hint,
  }
  modelsTip.value = ''
}

function closeEdit() {
  editing.value = null
}

function applyPreset(preset) {
  const e = editing.value
  if (!e) return
  e.base_url = preset.base_url
  e.model = preset.model || e.model
  e.presetKey = preset.key
  if (!e.label || e.isNew) e.label = preset.label
  if (preset.key === 'deepseek' && !e.extra_body) e.extra_body = { thinking: { type: 'disabled' } }
}

async function submitModel() {
  const e = editing.value
  if (!e || savingModel.value) return
  if (!e.base_url.trim()) {
    modelsTipWarn.value = true
    modelsTip.value = '请先填写接口地址（Base URL）'
    return
  }
  if (!e.model.trim()) {
    modelsTipWarn.value = true
    modelsTip.value = '请填写模型名称'
    return
  }
  savingModel.value = true
  modelsTip.value = ''
  try {
    const body = {
      label: e.label.trim() || e.model.trim(),
      kind: 'openai',
      base_url: e.base_url.trim(),
      model: e.model.trim(),
      temperature: Number(e.temperature ?? 0.2),
      extra_body: e.extra_body || {},
    }
    if (e.id) body.id = e.id
    if (e.api_key.trim()) body.api_key = e.api_key.trim()
    const res = await api.saveModel(body)
    const wasNew = e.isNew
    modelData.value = res
    editing.value = null
    modelsTipWarn.value = false
    const savedLabel = body.label
    if (res.active === res.saved) {
      modelsTip.value = `已保存「${savedLabel}」，下一次提问立即生效`
      await refreshHealth()
    } else {
      modelsTip.value = wasNew
        ? `已保存「${savedLabel}」，可以点「测试连接」或「设为当前」`
        : `已保存「${savedLabel}」`
    }
  } catch (err) {
    modelsTipWarn.value = true
    modelsTip.value = `保存失败：${err.message}`
  } finally {
    savingModel.value = false
  }
}

async function useModel(m) {
  if (switching.value) return
  switching.value = m.id
  modelsTip.value = ''
  try {
    await api.activateModel(m.id)
    await loadModels()
    await refreshHealth()
    modelsTipWarn.value = false
    modelsTip.value = `已切换到「${m.label || m.id}」，下一次提问立即生效`
  } catch (err) {
    modelsTipWarn.value = true
    modelsTip.value = `切换失败：${err.message}`
  } finally {
    switching.value = ''
  }
}

async function testModel(m) {
  if (testingId.value) return
  testingId.value = m.id
  testResults[m.id] = { loading: true }
  try {
    const res = await api.checkModel(m.id)
    testResults[m.id] = (res.results && res.results[0]) || { ok: false, error: '没有返回测试结果' }
  } catch (err) {
    testResults[m.id] = { ok: false, error: err.message }
  } finally {
    testingId.value = ''
  }
}

async function removeModel(m) {
  if (deletingId.value) return
  if (!window.confirm(`删除模型档案「${m.label || m.id}」？如果它正被使用，会自动切到列表里的第一个模型。`)) return
  deletingId.value = m.id
  modelsTip.value = ''
  try {
    modelData.value = await api.deleteModel(m.id)
    delete testResults[m.id]
    if (editing.value && editing.value.id === m.id) editing.value = null
    await refreshHealth()
    modelsTipWarn.value = false
    modelsTip.value = `已删除「${m.label || m.id}」`
  } catch (err) {
    modelsTipWarn.value = true
    modelsTip.value = `删除失败：${err.message}`
  } finally {
    deletingId.value = ''
  }
}

onMounted(loadModels)
</script>

<template>
  <div class="view doc-view">
    <header class="page-head">
      <div class="mp-toolbar">
        <div class="tabbar" role="tablist" aria-label="系统设置视图">
          <span
            class="tabbar-ink"
            :style="{ transform: `translate3d(${tabIndex * 100}%, 0, 0)` }"
            aria-hidden="true"
          />
          <button
            v-for="(t, i) in TABS"
            :id="`sv-tab-${t.key}`"
            :key="t.key"
            :ref="(el) => setTabRef(el, i)"
            class="tabbar-seg"
            :class="{ 'is-on': tab === t.key }"
            type="button"
            role="tab"
            :aria-selected="tab === t.key"
            :aria-controls="`sv-panel-${t.key}`"
            :tabindex="tab === t.key ? 0 : -1"
            @click="selectTab(t.key)"
            @keydown="onTabKeydown($event, i)"
          >
            {{ t.label }}
          </button>
        </div>

        <button v-if="tab === 'model'" class="btn ghost mp-refresh" @click="loadModels">
          <Icon name="refresh" :size="14" />
          <span>刷新</span>
        </button>
      </div>
    </header>

    <div class="content">
      <!-- 数据源：原来独立一页，现在作为「配置」的一部分 -->
      <SourcesView v-if="tab === 'sources'" embedded />

      <div v-show="tab === 'profile'" class="panel profile-panel" :id="'sv-panel-profile'">
        <div class="panel-head">
          <div class="panel-title">
            <h3>个人资料</h3>
            <p class="panel-desc">侧栏左上角的头像；侧栏收起后点一下头像即可重新展开</p>
          </div>
        </div>
        <div class="profile-row">
          <div class="profile-preview" :class="{ 'has-avatar': !!state.profile.avatar }">
            <img v-if="state.profile.avatar" :src="state.profile.avatar" alt="当前头像" />
            <svg v-else viewBox="0 0 24 24" width="26" height="26" fill="#fff" aria-hidden="true">
              <path d="M12 2.6l2.35 6.05L20.4 11l-6.05 2.35L12 19.4l-2.35-6.05L3.6 11l6.05-2.35z" />
            </svg>
          </div>
          <div class="profile-info">
            <b>{{ state.profile.avatar ? '当前使用自定义头像' : '默认图标' }}</b>
            <span class="profile-hint">支持 PNG / JPG / WebP，自动居中裁成正方形，只保存在本机 data/avatar.png。</span>
            <div class="profile-actions">
              <button class="btn" :disabled="savingAvatar" @click="pickAvatar">
                <Icon name="plus" :size="14" />
                <span>{{ savingAvatar ? '处理中…' : state.profile.avatar ? '更换头像' : '上传头像' }}</span>
              </button>
              <button class="btn ghost" v-if="state.profile.avatar" :disabled="savingAvatar" @click="resetAvatar">
                恢复默认
              </button>
              <input
                ref="avatarInput"
                class="avatar-file"
                type="file"
                accept="image/png,image/jpeg,image/webp,image/gif"
                @change="onAvatarChange"
              />
              <span v-if="profileTip" class="cfg-tip" :class="{ warn: profileTipWarn }">{{ profileTip }}</span>
            </div>
          </div>
        </div>
      </div>

      <div v-show="tab === 'model'" class="panel model-panel" :id="'sv-panel-model'">
        <div class="panel-head">
          <div class="panel-title">
            <h3>AI 模型配置</h3>
            <p class="panel-desc">配置问答、摘要、Agent 使用的大模型，支持任意 OpenAI 兼容接口</p>
          </div>
          <button class="btn ghost" @click="openAdd()">
            <Icon name="plus" :size="14" />
            <span>新增模型</span>
          </button>
        </div>

        <div class="preset-row">
          <span class="preset-label">快速添加</span>
          <button
            v-for="p in PRESETS"
            :key="p.key"
            class="preset-chip"
            :title="p.hint || p.base_url"
            @click="openAdd(p)"
          >
            {{ p.label }}
          </button>
        </div>

        <div class="note warn-note" v-if="modelsError">读取模型配置失败：{{ modelsError }}</div>

        <div class="model-list" v-else>
          <div
            class="model-row"
            v-for="m in modelList"
            :key="m.id"
            :class="{ current: m.id === modelData.active }"
          >
            <div class="model-avatar">{{ (m.label || m.id).slice(0, 1).toUpperCase() }}</div>
            <div class="model-main">
              <div class="model-title">
                <b>{{ m.label || m.id }}</b>
                <span class="model-badge current-badge" v-if="m.id === modelData.active">当前使用</span>
              </div>
              <div class="model-meta">
                <span class="model-chip">{{ m.model || '未填模型' }}</span>
                <span class="model-url" :title="m.base_url">{{ m.base_url }}</span>
                <span class="model-key">{{ m.has_key ? `密钥 ${m.key_hint || '已保存'}` : '无需密钥' }}</span>
              </div>
              <div
                class="model-test"
                v-if="testResults[m.id]"
                :class="{ ok: testResults[m.id].ok, bad: !testResults[m.id].ok && !testResults[m.id].loading }"
              >
                <template v-if="testResults[m.id].loading">正在连接模型…</template>
                <template v-else-if="testResults[m.id].ok">连接正常 · {{ testResults[m.id].ms }} ms</template>
                <template v-else>{{ testResults[m.id].error || '连接失败' }}</template>
              </div>
            </div>
            <div class="model-actions">
              <button
                class="btn-mini primary-mini"
                v-if="m.id !== modelData.active"
                :disabled="!!switching"
                @click="useModel(m)"
              >
                {{ switching === m.id ? '切换中…' : '设为当前' }}
              </button>
              <button class="btn-mini" :disabled="!!testingId" @click="testModel(m)">
                {{ testingId === m.id ? '测试中…' : '测试连接' }}
              </button>
              <button class="btn-mini" @click="openEdit(m)">编辑</button>
              <button class="btn-mini danger" :disabled="!!deletingId" @click="removeModel(m)">删除</button>
            </div>
          </div>
          <div class="model-empty" v-if="!modelList.length">
            <b>还没有模型档案</b>
            <span>用上面的「快速添加」挑一个服务商（或点「新增模型」），填好接口地址和 Key 就能用了。</span>
          </div>
        </div>

        <div class="model-editor" v-if="editing">
          <div class="editor-head">
            <b>{{ editing.isNew ? '新增模型' : `编辑「${editing.label || editing.id}」` }}</b>
            <button class="icon-btn" title="关闭" @click="closeEdit">
              <Icon name="close" :size="13" />
            </button>
          </div>
          <div class="editor-presets" v-if="editing.isNew">
            <span class="cfg-hint">按服务商填入地址：</span>
            <button
              v-for="p in PRESETS"
              :key="p.key"
              class="preset-chip small"
              :class="{ on: editing.presetKey === p.key }"
              :title="p.hint || p.base_url"
              @click="applyPreset(p)"
            >
              {{ p.label }}
            </button>
          </div>
          <div class="cfg-grid">
            <label class="cfg-item">
              <span class="cfg-label">显示名称</span>
              <input v-model="editing.label" class="input-sm" placeholder="例如：通义千问 Plus" />
            </label>
            <label class="cfg-item">
              <span class="cfg-label">模型名称</span>
              <input v-model="editing.model" class="input-sm" placeholder="例如：qwen-plus" spellcheck="false" />
            </label>
            <label class="cfg-item span-2">
              <span class="cfg-label">接口地址 Base URL</span>
              <input v-model="editing.base_url" class="input-sm" placeholder="https://.../v1" spellcheck="false" />
            </label>
            <label class="cfg-item span-2">
              <span class="cfg-label">
                API Key
                <em class="key-state">
                  {{ editing.isNew ? '本地模型可留空' : (editing.has_key ? `已保存 ${editing.key_hint}，留空不修改` : '当前未设置') }}
                </em>
              </span>
              <input
                v-model="editing.api_key"
                class="input-sm"
                type="password"
                autocomplete="new-password"
                :placeholder="editing.isNew ? 'sk-...' : '留空表示保持原来的密钥'"
              />
            </label>
          </div>
          <div class="editor-foot">
            <button class="btn primary" :disabled="savingModel" @click="submitModel">
              <Icon name="check" :size="14" />
              <span>{{ savingModel ? '保存中…' : '保存模型' }}</span>
            </button>
            <button class="btn" :disabled="savingModel" @click="closeEdit">取消</button>
            <span class="cfg-hint">保存后点「测试连接」确认密钥和地址可用</span>
          </div>
        </div>

        <div class="cfg-foot model-foot">
          <span class="cfg-tip" :class="{ warn: modelsTipWarn }" v-if="modelsTip">{{ modelsTip }}</span>
          <span class="muted cfg-default" v-else-if="activeProfile">
            当前生效：{{ activeProfile.model }} · 切换后下一次提问立即生效
          </span>
        </div>
        <div class="note">
          模型档案全部保存在 <code>data/models.json</code>，密钥不会回显到页面；已不再从 <code>.env</code> 生成内置档案。向量 / 重排模型仍在 <code>.env</code> 里配置。
        </div>
      </div>

      <div v-show="tab === 'logs'" :id="'sv-panel-logs'">
        <LogPanel />
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 页头只剩标签行：把全局那块大留白收掉 */
.view > .page-head {
  justify-content: stretch;
  padding: 8px 28px 2px;
}

/* 分段控件（与「知识管理」同款）：模型 / 数据源 / 资料 / 日志 */
.mp-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding-top: 10px;
}

.tabbar {
  position: relative;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  width: min(100%, 480px);
  margin-inline: auto;
  padding: 3px;
  border-radius: 999px;
  background: rgba(118, 118, 128, 0.14);
  box-shadow: inset 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  isolation: isolate;
}

.tabbar-ink {
  position: absolute;
  top: 3px;
  bottom: 3px;
  left: 3px;
  width: calc((100% - 6px) / 4);
  border-radius: 999px;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.12), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  transition: transform 380ms var(--ease-move);
  pointer-events: none;
  z-index: 0;
  will-change: transform;
}

.tabbar-seg {
  position: relative;
  z-index: 1;
  height: 34px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: #48484d;
  user-select: none;
  transition: color 220ms var(--ease-emphasis);
}

.tabbar-seg.is-on {
  color: var(--label);
  font-weight: 600;
}

.tabbar-seg:focus-visible {
  outline: 2px solid var(--system-blue);
  outline-offset: 2px;
}

/* 刷新按钮：白胶囊，只在「模型」标签下出现 */
.mp-refresh {
  flex: none;
  height: 34px;
  padding: 0 15px 0 13px;
  border-radius: 999px;
  border: 1px solid var(--line-2);
  background: #fff;
  color: var(--label-2);
  font-size: 12.5px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
  transition: color 0.16s ease, border-color 0.16s ease, background-color 0.16s ease;
}

.mp-refresh:hover {
  color: #0071e3;
  border-color: rgba(0, 113, 227, 0.38);
  background: #f6faff;
}

@media (max-width: 760px) {
  .mp-toolbar {
    gap: 8px;
  }

  .tabbar {
    width: 100%;
  }

  .tabbar-seg {
    font-size: 11.5px;
  }

  .mp-refresh span {
    display: none;
  }
}

.view {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
}

/* 底部贴齐左右两栏白卡：内容不满一屏时整列撑满，滚到底时日志卡直接贴主区底边 */
.view > .content {
  flex: 1 0 auto;
  padding-bottom: 0;
}

.content > :last-child {
  flex: 1 0 auto;
}

.muted {
  font-size: 11.5px;
  color: var(--label-3);
}

.panel-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

.panel-head h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.note {
  margin-top: 10px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.note code {
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 5px;
  background: #f1f2f4;
  color: #3c424b;
}

.warn-note {
  color: #8a5a00;
  background: #fff9ec;
  border: 1px solid #f4e2b8;
  border-radius: 8px;
  padding: 7px 9px;
}

.cfg-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px 24px;
}

.cfg-item {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  cursor: pointer;
}

.cfg-label {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
  color: var(--label-2);
  min-height: 18px;
}

.cfg-hint {
  font-size: 11px;
  line-height: 1.45;
  color: var(--label-3);
}

.cfg-tip {
  font-size: 11.5px;
  color: #1b6b3a;
  line-height: 1.4;
}

.cfg-tip.warn {
  color: #8a5a00;
}

.cfg-default {
  margin-left: auto;
}

@media (max-width: 720px) {
  .cfg-grid {
    grid-template-columns: 1fr;
  }
}

/* ---------------- 个人资料 ---------------- */
.profile-panel .panel-head {
  align-items: flex-start;
}

.profile-row {
  display: flex;
  align-items: center;
  gap: 14px;
}

.profile-preview {
  flex: none;
  width: 56px;
  height: 56px;
  border-radius: 16px;
  display: grid;
  place-items: center;
  background: var(--system-blue);
  box-shadow: 0 5px 14px rgba(0, 113, 227, 0.26);
  overflow: hidden;
}

.profile-preview.has-avatar {
  background: #fff;
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.12), inset 0 0 0 1px rgba(0, 0, 0, 0.06);
}

.profile-preview img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.profile-info {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.profile-info b {
  font-size: 13px;
  font-weight: 600;
}

.profile-hint {
  font-size: 11px;
  line-height: 1.45;
  color: var(--label-3);
}

.profile-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 6px;
}

.profile-actions .btn {
  height: 32px;
  padding: 0 13px;
  font-size: 12px;
}

.avatar-file {
  display: none;
}

/* ---------------- AI 模型配置 ---------------- */
.model-panel .panel-head {
  align-items: flex-start;
}

.panel-title h3 {
  margin: 0;
}

.panel-desc {
  margin: 4px 0 0;
  font-size: 11.5px;
  color: var(--label-3);
  line-height: 1.45;
}

.preset-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 4px;
}

.preset-label {
  font-size: 11.5px;
  color: var(--label-3);
  margin-right: 2px;
}

.preset-chip {
  height: 26px;
  padding: 0 10px;
  border: 0.5px solid rgba(0, 0, 0, 0.12);
  border-radius: 999px;
  background: #fff;
  font-size: 11.5px;
  color: var(--label-2);
  cursor: pointer;
  transition: background-color 180ms cubic-bezier(0.32, 0.72, 0, 1),
    color 180ms cubic-bezier(0.32, 0.72, 0, 1), border-color 180ms cubic-bezier(0.32, 0.72, 0, 1),
    transform 140ms cubic-bezier(0.32, 0.72, 0, 1);
}

.preset-chip:hover {
  background: var(--tint-soft);
  border-color: rgba(0, 113, 227, 0.28);
  color: var(--tint);
}

.preset-chip:active {
  transform: scale(0.95);
}

.preset-chip.small {
  height: 24px;
  padding: 0 9px;
  font-size: 11px;
}

.preset-chip.on {
  background: var(--tint-soft);
  border-color: rgba(0, 113, 227, 0.36);
  color: var(--tint);
  font-weight: 500;
}

.model-list {
  margin-top: 8px;
}

/* 一个档案都没有时的空状态：不留一块空白，告诉用户下一步点哪儿 */
.model-empty {
  display: grid;
  gap: 4px;
  padding: 18px 16px;
  border: 0.5px dashed var(--line);
  border-radius: 12px;
  background: rgba(0, 0, 0, 0.01);
}

.model-empty b {
  font-size: 13px;
  font-weight: 600;
  color: var(--label-1);
}

.model-empty span {
  font-size: 12px;
  color: var(--label-2);
}

.model-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 0;
  border-top: 0.5px solid var(--line);
}

.model-avatar {
  flex: none;
  width: 32px;
  height: 32px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--label-2);
  background: #eef0f3;
}

.model-row.current .model-avatar {
  color: #fff;
  background: var(--tint);
  box-shadow: 0 2px 6px rgba(0, 113, 227, 0.28);
}

.model-main {
  flex: 1;
  min-width: 0;
}

.model-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 13px;
  line-height: 1.3;
}

.model-title b {
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}

.model-badge {
  flex: none;
  font-size: 10px;
  line-height: 1;
  padding: 3px 6px;
  border-radius: 999px;
  background: #f1f2f4;
  color: var(--label-2);
}

.model-badge.current-badge {
  background: var(--tint-soft);
  color: var(--tint);
  font-weight: 500;
}

.model-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 8px;
  margin-top: 4px;
  font-size: 11px;
  color: var(--label-3);
}

.model-chip {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10.5px;
  padding: 2px 6px;
  border-radius: 5px;
  background: #f5f5f7;
  color: #3c424b;
}

.model-url {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 250px;
}

.model-key {
  color: var(--label-3);
}

.model-test {
  margin-top: 6px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--label-2);
  word-break: break-word;
}

.model-test.ok {
  color: #1b6b3a;
}

.model-test.bad {
  color: #97342c;
}

.model-actions {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 1px;
}

.btn-mini {
  height: 28px;
  padding: 0 10px;
  border: 0.5px solid rgba(0, 0, 0, 0.12);
  border-radius: 8px;
  background: #fff;
  font-size: 11.5px;
  color: var(--label);
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 180ms cubic-bezier(0.32, 0.72, 0, 1),
    transform 140ms cubic-bezier(0.32, 0.72, 0, 1), opacity 180ms;
}

.btn-mini:hover:not(:disabled) {
  background: #f5f5f7;
}

.btn-mini:active:not(:disabled) {
  transform: scale(0.95);
}

.btn-mini:disabled {
  opacity: 0.45;
  cursor: default;
}

.btn-mini.primary-mini {
  border-color: transparent;
  background: var(--tint);
  color: #fff;
  font-weight: 500;
}

.btn-mini.primary-mini:hover:not(:disabled) {
  background: #0064c8;
}

.btn-mini.danger {
  color: #97342c;
}

.btn-mini.danger:hover:not(:disabled) {
  background: #fdf1f0;
  border-color: #f3d3d0;
}

.model-editor {
  margin-top: 10px;
  padding: 14px 16px;
  border-radius: 12px;
  background: #f7f8fa;
  border: 1px solid rgba(0, 0, 0, 0.06);
}

.editor-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
  font-size: 13px;
}

.icon-btn {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  border: none;
  background: transparent;
  color: var(--label-2);
  display: grid;
  place-items: center;
  cursor: pointer;
  transition: background-color 160ms;
}

.icon-btn:hover {
  background: rgba(0, 0, 0, 0.06);
}

.editor-presets {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 12px;
}

.cfg-item.span-2 {
  grid-column: 1 / -1;
}

.input-sm {
  width: 100%;
  height: 34px;
  padding: 0 10px;
  border: 1px solid rgba(0, 0, 0, 0.08);
  border-radius: 9px;
  background: #fff;
  font-size: 12.5px;
  color: var(--label);
  outline: none;
  transition: border-color 200ms cubic-bezier(0.32, 0.72, 0, 1),
    box-shadow 200ms cubic-bezier(0.32, 0.72, 0, 1);
}

.input-sm::placeholder {
  color: var(--label-3);
}

.input-sm:focus {
  border-color: rgba(0, 113, 227, 0.6);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}

.key-state {
  margin-left: auto;
  font-style: normal;
  font-size: 10.5px;
  color: var(--label-3);
}

.editor-foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}

.editor-foot .cfg-hint {
  margin-left: 4px;
}

.model-foot {
  margin-top: 10px;
}

@media (max-width: 860px) {
  .model-row {
    flex-wrap: wrap;
  }

  .model-actions {
    width: 100%;
    justify-content: flex-start;
    padding-left: 44px;
  }
}
</style>
