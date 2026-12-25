<script setup>
/**
 * 数据源：把企业系统里的文档拉进知识库。
 *
 * 这个页面之前不存在 —— 企业微信 / 钉钉 / 飞书 只做了「问答入口」（群里提问、我们回答），
 * 并没有把云文档、云盘、Wiki、代码仓库里的内容拉进来。后端补了 5 个内容源之后，
 * 这张页面就是它们的操作台：填凭据 → 测试连通 → 预演 → 同步。
 *
 * 表单完全由后端的 field_meta 驱动（中文名 / 占位符 / 说明 / 控件类型），
 * 所以后端加字段时这张页面不用改。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import BrandIcon from '../components/BrandIcon.vue'
import { notify, state } from '../store'
import { api } from '../api'

const kbs = computed(() => state.kbs || [])

/** embedded：嵌在「系统设置」的标签页里用，去掉自己的整页内边距与滚动容器 */
const props = defineProps({
  embedded: { type: Boolean, default: false },
})

const router = useRouter()

const rows = ref([])
const drafts = reactive({})
const openId = ref('')
const busy = reactive({})
const results = reactive({})
const loading = ref(true)
const error = ref('')
const limit = ref(20)
const batch = ref('')
/** 用户在哪张卡上点过「保存 / 测试 / 预演 / 同步」：没点过之前不标「必填」，免得一打开就满屏黄标 */
const touched = reactive({})

const CONTENT_IDS = ['feishu_docs', 'wecom_drive', 'dingtalk_drive', 'confluence', 'git_repo']
const IM_IDS = ['wecom', 'dingtalk', 'feishu']

const groups = computed(() => [
  {
    key: 'enterprise',
    title: '企业内容源',
    hint: '飞书云文档 / 企业微信微盘 / 钉钉钉盘 / Confluence / Git —— 把企业里的文档真正变成知识库内容',
    rows: rows.value.filter((row) => CONTENT_IDS.includes(row.id)),
  },
  {
    key: 'im',
    title: 'IM 问答入口',
    hint: '群里 @ 机器人提问 / 收推送 —— 这些是问答通道，本身不产生文档',
    rows: rows.value.filter((row) => IM_IDS.includes(row.id)),
  },
  {
    key: 'other',
    title: '其他拉取源',
    hint: '邮件、只读数据库、自定义 HTTP 接口，和内容源共用同一套入库流程',
    rows: rows.value.filter((row) => !CONTENT_IDS.includes(row.id) && !IM_IDS.includes(row.id)),
  },
])

const configuredCount = computed(() => rows.value.filter((row) => row.configured).length)

/** 后端返回的是原始值（数组 / 布尔 / 数字 / 对象），表单里统一转成可编辑的样子 */
function toDraft(row) {
  const out = {}
  for (const field of row.fields || []) {
    const meta = (row.field_meta || {})[field] || {}
    const value = row.config ? row.config[field] : ''
    if (meta.type === 'list') out[field] = Array.isArray(value) ? value.join(', ') : value || ''
    else if (meta.type === 'json') out[field] = value && Object.keys(value).length ? JSON.stringify(value, null, 2) : ''
    else if (meta.type === 'bool') out[field] = Boolean(value)
    else if (meta.type === 'number') out[field] = value === '' || value === null || value === undefined ? '' : Number(value)
    else out[field] = value === null || value === undefined ? '' : String(value)
  }
  return out
}

async function load() {
  loading.value = true
  try {
    const data = await api.get('/integrations')
    const items = data.items || {}
    const catalog = data.catalog || []
    rows.value = catalog.map((row) => {
      const status = items[row.id] || {}
      return {
        ...row,
        configured: Boolean(status.configured ?? row.configured),
        last_run: status.last_run || '',
        last_sync: status.last_sync || '',
        ok: status.ok,
        detail: status.detail || '',
        tracked: status.tracked || 0,
      }
    })
    for (const row of rows.value) {
      if (!drafts[row.id]) drafts[row.id] = toDraft(row)
    }
    error.value = ''
  } catch (err) {
    error.value = err.message || '读取数据源配置失败'
  } finally {
    loading.value = false
  }
}

onMounted(load)

function toggle(row) {
  openId.value = openId.value === row.id ? '' : row.id
}

/** 表单值 → 接口值：列表按逗号切、JSON 要能解析、数字转 number */
function fromDraft(row) {
  const payload = {}
  for (const field of row.fields || []) {
    const meta = (row.field_meta || {})[field] || {}
    const value = drafts[row.id][field]
    if (meta.type === 'list') {
      payload[field] = String(value || '')
        .split(/[,，]/)
        .map((item) => item.trim())
        .filter(Boolean)
    } else if (meta.type === 'json') {
      const text = String(value || '').trim()
      try {
        payload[field] = text ? JSON.parse(text) : {}
      } catch (err) {
        throw new Error(`${meta.label || field} 不是合法 JSON`)
      }
    } else if (meta.type === 'bool') {
      payload[field] = Boolean(value)
    } else if (meta.type === 'number') {
      payload[field] = value === '' ? 0 : Number(value)
    } else {
      payload[field] = String(value ?? '')
    }
  }
  return payload
}

async function run(row, kind) {
  if (busy[row.id]) return
  touched[row.id] = true
  busy[row.id] = kind
  results[row.id] = null
  try {
    if (kind === 'save') {
      const saved = await api.post(`/integrations/${row.id}/config`, fromDraft(row))
      row.configured = Boolean(saved.configured)
      results[row.id] = {
        kind: 'save',
        ok: Boolean(saved.configured),
        message: saved.configured ? '已保存，凭据齐了' : '已保存，但还缺必填项（下面标红的没填）',
      }
      notify(`${row.name} 配置已保存`)
      await load()
    } else if (kind === 'test') {
      const res = await api.post(`/integrations/${row.id}/test`, {})
      const hasCount = typeof res.count === 'number'
      const unit = row.id === 'email' ? '封邮件' : '份文档'
      results[row.id] = {
        kind: 'test',
        ok: Boolean(res.ok),
        // 报错时带上源名，一眼知道是哪张卡失败了
        message: res.ok
          ? hasCount
            ? `连通正常，这次能拉 ${res.count} ${unit}${res.count ? '' : '（是空的，或者「只拉未读」拦住了）'}`
            : `连通正常${res.detail ? '：' + res.detail : ''}`
          : `${failText(row, '测试', res.error)}`,
        sample: (res.sample || []).map((item) => item.title),
      }
    } else {
      const dry = kind === 'dry'
      const res = await api.post(`/integrations/${row.id}/sync`, {
        dry_run: dry,
        limit: Number(limit.value) || null,
      })
      results[row.id] = summarize(row, res, dry)
      if (!dry && results[row.id].ok) await load()
    }
  } catch (err) {
    results[row.id] = { kind, ok: false, message: err.message || '操作失败' }
  } finally {
    busy[row.id] = ''
  }
}

/** 把不同源的同步返回统一成一段人话 + 明细列表。
 *  内容源回 {total, skipped, applied[], failed[]}；邮件回 {scanned, ingested, items[], failed[]}。 */
function summarize(row, res, dry) {
  const failed = res.failed || []
  if (res.ok === false) {
    return { kind: dry ? 'dry' : 'sync', ok: false, message: failText(row, dry ? '预演' : '同步', res.error || res.message), failed }
  }
  if (row.id === 'email') {
    const items = res.items || []
    const scanned = res.scanned ?? items.length
    const ingested = res.ingested ?? items.filter((it) => it.status === 'ingested').length
    return {
      kind: dry ? 'dry' : 'sync',
      ok: true,
      message: dry
        ? `预演：${res.folder || 'INBOX'} 里扫到 ${scanned} 封，本批会入库 ${ingested || items.length} 封（真有正文或可入库附件才算）`
        : `同步完成：入库 ${ingested} 封，失败 ${failed.length} 封。邮件正文和附件都在「全部文档」里，类型是文本/Word/PDF，标签带「邮件」`,
      applied: items.map((it) => ({
        name: it.subject || it.uid,
        status: it.status === 'ingested' ? '已入库' : it.status === 'dry_run' ? '将入库' : it.message || it.status,
      })),
      failed,
    }
  }
  const applied = res.applied || []
  return {
    kind: dry ? 'dry' : 'sync',
    ok: true,
    message: dry
      ? `预演：可见 ${res.total ?? 0} 份，本次会处理 ${applied.length} 份，跳过 ${res.skipped ?? 0} 份`
      : `同步完成：入库 ${applied.length} 份，跳过 ${res.skipped ?? 0} 份，失败 ${failed.length} 份。内容在「全部文档」里，标签带来源名`,
    applied,
    failed,
  }
}

/** 批量：只跑已经配好的源，一个失败不影响下一个 */
async function runAll(kind) {
  if (batch.value) return
  const targets = rows.value.filter((row) => row.configured && row.sync_supported)
  if (!targets.length) {
    notify('还没有配置好的数据源')
    return
  }
  batch.value = kind
  for (const row of targets) {
    await run(row, kind)
  }
  batch.value = ''
  notify(kind === 'dry' ? '预演完成，看每张卡片的结果' : '同步完成')
}

function statusText(row) {
  if (!row.configured) return '未配置'
  if (row.ok === false) return '上次失败'
  if (row.last_sync) return `上次同步 ${row.last_sync}`
  return '已配置'
}

/** 还差哪些必填项：说人话（App ID、App Secret），别甩 app_id 这种原始键名 */
function missingFields(row) {
  const draft = drafts[row.id] || {}
  return (row.required || []).filter((field) => !String(draft[field] ?? '').trim())
}

/** 后端字段名里夹英文的，前端只改显示文案，不动数据键 */
const LABEL_PATCH = { '知识库 space_id': '知识库节点 ID' }

function labelOf(row, field) {
  const label = ((row.field_meta || {})[field] || {}).label || field
  return LABEL_PATCH[label] || label
}

/** 后端报错里的「缺 app_id、app_secret」换成「缺 App ID、App Secret」 */
function labelText(row, text) {
  return String(text || '').replace(/缺\s*([a-z0-9_,、\s]+)/i, (match, keys) => {
    const names = keys
      .split(/[,、\s]+/)
      .filter(Boolean)
      .map((key) => labelOf(row, key))
    return names.length ? `缺 ${names.join('、')}` : match
  })
}

/** 后端错误里常常已经带了源名（「飞书云文档 尚未配置：缺 app_id」），别再叠一层变成重复的抬头 */
function failText(row, action, err) {
  const text = labelText(row, String(err || '').trim() || '未知原因')
  const rest = text.startsWith(row.name) ? text.slice(row.name.length).trim() : text
  return `${row.name} ${action}失败：${rest}`
}

function fieldError(row, field) {
  // 没提交过就不标红：空表单上的必填标记只会变成噪音
  if (!touched[row.id]) return false
  // 密钥字段也算：已保存的密钥后端会回传掩码串，这里为空就说明真的没配
  if ((row.required || []).includes(field) && !String(drafts[row.id][field] || '').trim()) return true
  return false
}

/**
 * 占位符只是示例，不是已填的值。
 * 形如 cli_a1b2c3d4e5 这种纯样例串前面加「例：」，让人一眼看出是格式示范；
 * 已经是中文说明（留空 = 应用根目录 / 可选，如 7xxxxxxx）的保持原样。
 */
function placeholderOf(row, field) {
  const text = String(((row.field_meta || {})[field] || {}).placeholder || '')
  if (!text) return ''
  const looksLikeSample = /^[\w.\-@:/]{3,}$/.test(text)
  return looksLikeSample ? `例：${text}` : text
}
</script>

<template>
  <div class="sources" :class="{ 'is-embedded': props.embedded }">
    <header class="head">
      <div class="head-line">
        <span class="pill" :class="{ on: configuredCount }">{{ configuredCount }} / {{ rows.length }} 已配置</span>
      </div>
      <div class="head-actions">
        <label class="limit">
          <span>单次上限</span>
          <input v-model.number="limit" type="number" min="1" max="200" />
        </label>
        <button class="btn" :disabled="!!batch" @click="runAll('dry')">
          {{ batch === 'dry' ? '预演中…' : '全部预演' }}
        </button>
        <button class="btn primary" :disabled="!!batch" @click="runAll('sync')">
          {{ batch === 'sync' ? '同步中…' : '全部同步' }}
        </button>
      </div>
    </header>

    <div v-if="error" class="sv-banner error">{{ error }}</div>
    <div v-if="loading" class="sv-banner">正在读取配置…</div>

    <section v-for="group in groups" :key="group.key" class="group">
      <div class="group-head">
        <h2>{{ group.title }}</h2>
        <span class="dim">{{ group.hint }}</span>
      </div>

      <article
        v-for="row in group.rows"
        :key="row.id"
        class="card"
        :class="{ open: openId === row.id }"
      >
        <button class="card-head" @click="toggle(row)">
          <span class="ico" :class="{ on: row.configured }">
            <BrandIcon :id="row.id" :size="30" />
            <!-- 配好了就在右下角点一颗绿勾，别再整块换成对勾图标 -->
            <i v-if="row.configured" class="ico-done"><Icon name="check" :size="8" /></i>
          </span>
          <span class="title">
            <b>{{ row.name }}</b>
            <em>{{ row.summary }}</em>
          </span>
          <span class="state" :class="{ on: row.configured, bad: row.ok === false }">{{ statusText(row) }}</span>
          <span v-if="row.tracked" class="tracked">追踪 {{ row.tracked }} 份</span>
          <Icon :name="openId === row.id ? 'chevron-down' : 'chevron-right'" :size="14" class="chev" />
        </button>

        <div v-if="openId === row.id" class="card-body">
          <!-- 必填项缺口直接写在表单上方：填之前就知道要准备什么，不用先点一次测试去撞报错 -->
          <p v-if="missingFields(row).length" class="sv-missing">
            <Icon name="alert" :size="13" />
            <span>还缺必填：{{ missingFields(row).map((f) => labelOf(row, f)).join('、') }}</span>
          </p>

          <div class="fields">
            <label v-for="field in row.fields" :key="field" class="sv-field" :class="{ wide: (row.field_meta[field] || {}).type === 'json' }">
              <span class="f-label">
                {{ labelOf(row, field) }}
                <i v-if="(row.field_meta[field] || {}).secret" class="tag">密钥</i>
                <i v-if="fieldError(row, field)" class="tag warn">必填</i>
              </span>

              <select v-if="(row.field_meta[field] || {}).type === 'select'" v-model="drafts[row.id][field]">
                <option v-for="opt in (row.field_meta[field] || {}).options || []" :key="opt" :value="opt">{{ opt }}</option>
              </select>

              <!-- 写入知识库：后端要的是 kb_id，但没人记得住 kb-4d704231，这里换成选名字 -->
              <select v-else-if="field === 'kb_id' && kbs.length" v-model="drafts[row.id][field]">
                <option value="">跟随当前知识库</option>
                <option v-for="kb in kbs" :key="kb.id" :value="kb.id">{{ kb.name }}</option>
                <option v-if="drafts[row.id][field] && !kbs.some((kb) => kb.id === drafts[row.id][field])" :value="drafts[row.id][field]">
                  {{ drafts[row.id][field] }}（不在列表里）
                </option>
              </select>

              <span v-else-if="(row.field_meta[field] || {}).type === 'bool'" class="switch-cell">
                <input v-model="drafts[row.id][field]" type="checkbox" />
                <em>{{ drafts[row.id][field] ? '开' : '关' }}</em>
              </span>

              <textarea
                v-else-if="(row.field_meta[field] || {}).type === 'json'"
                v-model="drafts[row.id][field]"
                rows="3"
                spellcheck="false"
              />

              <input
                v-else
                v-model="drafts[row.id][field]"
                :type="(row.field_meta[field] || {}).type === 'number' ? 'number' : (row.field_meta[field] || {}).secret ? 'password' : 'text'"
                :placeholder="placeholderOf(row, field)"
                :autocomplete="(row.field_meta[field] || {}).secret ? 'new-password' : 'off'"
              />

              <small v-if="(row.field_meta[field] || {}).help">{{ (row.field_meta[field] || {}).help }}</small>
            </label>
          </div>

          <div class="actions">
            <button class="btn" :disabled="!!busy[row.id]" @click="run(row, 'save')">
              {{ busy[row.id] === 'save' ? '保存中…' : '保存' }}
            </button>
            <button class="btn" :disabled="!!busy[row.id]" @click="run(row, 'test')">
              {{ busy[row.id] === 'test' ? '测试中…' : '测试连通' }}
            </button>
            <button class="btn" :disabled="!!busy[row.id]" @click="run(row, 'dry')">
              {{ busy[row.id] === 'dry' ? '预演中…' : '预演（不写库）' }}
            </button>
            <button class="btn primary" :disabled="!!busy[row.id]" @click="run(row, 'sync')">
              {{ busy[row.id] === 'sync' ? '同步中…' : '同步到知识库' }}
            </button>
          </div>

          <p v-if="row.id === 'email'" class="sv-note">
            微软已禁止 Outlook 的密码登录（服务器返回 Basic authentication is disabled）。用 Outlook 就跑一次
            <code>python -m src.integrations.outlook_oauth --client-id &lt;APP_ID&gt;</code>
            做设备码授权，client_id 与 refresh_token 会自动写进配置，回来点「测试连通」即可；
            QQ / 163 / 企业邮箱用授权码就行，这步不需要。
          </p>

          <div v-if="results[row.id]" class="result" :class="{ bad: !results[row.id].ok }">
            <div class="r-head">
              <Icon :name="results[row.id].ok ? 'check' : 'alert'" :size="14" />
              <span>{{ results[row.id].message }}</span>
            </div>

            <ul v-if="results[row.id].sample && results[row.id].sample.length" class="r-list">
              <li v-for="(title, i) in results[row.id].sample" :key="i">{{ title }}</li>
            </ul>

            <ul v-if="(results[row.id].applied || []).length" class="r-list">
              <li v-for="(item, i) in results[row.id].applied.slice(0, 12)" :key="i">
                <span class="ok-dot" /> {{ item.name || item.title }}
                <i>{{ item.status === 'dry_run' ? '将入库' : item.status }}</i>
              </li>
              <li v-if="results[row.id].applied.length > 12" class="dim">
                还有 {{ results[row.id].applied.length - 12 }} 份…
              </li>
            </ul>

            <ul v-if="(results[row.id].failed || []).length" class="r-list bad">
              <li v-for="(item, i) in results[row.id].failed.slice(0, 8)" :key="i">
                {{ item.title || item.name }} — {{ item.error }}
              </li>
            </ul>

            <!-- 入库了就别让人找：一键跳到「全部文档」 -->
            <button
              v-if="results[row.id].kind === 'sync' && results[row.id].ok"
              class="sv-goto"
              @click="router.push('/')"
            >
              去「全部文档」查看 <Icon name="chevron-right" :size="12" />
            </button>
          </div>
        </div>
      </article>
    </section>

    <footer class="foot dim">
      定时同步交给系统计划任务（不往你数据库里写任务表）：
      <code>python -m src.integrations.sync_all</code>，退出码 0 成功 / 1 有失败，可直接接告警。
    </footer>
  </div>
</template>

<style scoped>
.sources {
  height: 100%;
  overflow-y: auto;
  padding: 26px 30px 40px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

/* 嵌进系统设置的标签页：外层已经有内边距和滚动，这里不再重复 */
.sources.is-embedded {
  height: auto;
  overflow: visible;
  padding: 0;
}

.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
}

/* 页头只剩一行：左边配置进度，右边批量动作 */
.head-line {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 11.5px;
  white-space: nowrap;
}

/* 窄屏：进度一行、动作一行，动作用横滑，不挤成竖排文字 */
@media (max-width: 760px) {
  .head {
    gap: 8px;
  }

  .head-actions {
    width: 100%;
    overflow-x: auto;
    padding-bottom: 2px;
    scrollbar-width: none;
  }

  .head-actions::-webkit-scrollbar {
    display: none;
  }
}

.head h1 {
  margin: 0 0 6px;
  font-size: 24px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--label);
}

.head p {
  margin: 0;
  max-width: 560px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: nowrap;
}

.limit {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--label-2);
  white-space: nowrap;
}

.limit input {
  width: 62px;
  height: 30px;
  padding: 0 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line-2);
  background: #fff;
  font-size: 12.5px;
  color: var(--label);
  outline: none;
}

.btn {
  height: 30px;
  padding: 0 13px;
  border-radius: var(--radius-buttons);
  background: var(--apple-grey);
  color: var(--label);
  font-size: 12.5px;
  transition: background-color var(--dur-micro) var(--ease-emphasis), transform 160ms var(--ease-emphasis);
}

.btn:hover:not(:disabled) {
  background: #ececee;
}

.btn:active:not(:disabled) {
  transform: scale(0.97);
}

.btn.primary {
  background: var(--system-blue);
  color: #fff;
  font-weight: 500;
}

.btn.primary:hover:not(:disabled) {
  background: var(--system-blue-hover);
}

.btn:disabled {
  opacity: 0.5;
  cursor: default;
}

.meta-line {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 11.5px;
}

.pill {
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--apple-grey);
  color: var(--label-2);
  font-variant-numeric: tabular-nums;
}

.pill.on {
  background: rgba(52, 199, 89, 0.12);
  color: var(--ok);
}

.dim {
  color: var(--label-3);
}

.sv-banner {
  padding: 10px 14px;
  border-radius: var(--radius-cards);
  background: var(--apple-grey);
  font-size: 12.5px;
  color: var(--label-2);
}

.sv-banner.error {
  background: rgba(255, 59, 48, 0.08);
  color: var(--danger);
}

.group {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.group-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.group-head h2 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.01em;
  color: var(--label);
}

.group-head .dim {
  font-size: 11.5px;
}

.card {
  border-radius: var(--radius-cards);
  background: var(--card-white);
  box-shadow: var(--shadow-1);
  overflow: hidden;
  transition: box-shadow var(--dur-base) var(--ease-emphasis);
}

.card.open {
  box-shadow: var(--shadow-2);
}

.card-head {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding: 14px 16px;
  text-align: left;
}

/* 卡片头图标：直接放各家官方 App 图标，不再套一层灰底 + 通用图标 */
.ico {
  width: 30px;
  height: 30px;
  flex: none;
  position: relative;
  display: grid;
  place-items: center;
  border-radius: 0;
  background: none;
  color: var(--label-3);
}

/* 已配置：保留品牌图标，只在右下角补一个很小的绿勾 */
.ico-done {
  position: absolute;
  right: -3px;
  bottom: -3px;
  width: 13px;
  height: 13px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--ok);
  color: #fff;
  box-shadow: 0 0 0 1.5px #fff;
}

.title {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}

.title b {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--label);
}

.title em {
  font-style: normal;
  font-size: 11.5px;
  color: var(--label-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.state {
  flex: none;
  font-size: 11.5px;
  color: var(--label-3);
  font-variant-numeric: tabular-nums;
}

.state.on {
  color: var(--ok);
}

.state.bad {
  color: var(--danger);
}

.tracked {
  flex: none;
  font-size: 11px;
  color: var(--label-3);
}

.chev {
  flex: none;
  color: var(--label-3);
}

.card-body {
  padding: 2px 16px 16px;
  border-top: 1px solid var(--line);
}

/* 必填缺口提示：浅橙一条，和错误红条区分开（这不是错误，是还没填） */
.sv-missing {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 12px 0 0;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: rgba(255, 149, 0, 0.1);
  color: #8a5200;
  font-size: 11.5px;
  line-height: 1.4;
}

.fields {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr));
  gap: 14px 16px;
  padding: 14px 0 4px;
}

/* 注意：类名必须带 sv- 前缀。全局 styles.css 里 .field 是「输入框」样式
   （height:36px + padding），普通名字套在字段容器上会把整块压扁、按钮叠到表单上。 */
.sv-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  height: auto;
  padding: 0;
  border: 0;
  background: none;
}

.sv-field.wide {
  grid-column: 1 / -1;
}

.f-label {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--label-2);
}

.tag {
  font-style: normal;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--apple-grey);
  color: var(--label-3);
}

.tag.warn {
  background: rgba(255, 149, 0, 0.14);
  color: var(--warn);
}

.sv-field input,
.sv-field select,
.sv-field textarea {
  width: 100%;
  height: 32px;
  padding: 0 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line-2);
  background: #fff;
  font-size: 12.5px;
  color: var(--label);
  outline: none;
  font-family: inherit;
  transition: border-color 180ms ease, box-shadow 180ms ease;
}

/* 占位符必须一眼看出「这不是已填的值」，否则 cli_a1b2c3d4e5 会被当成填好的 App ID */
.sv-field input::placeholder,
.sv-field textarea::placeholder {
  color: var(--label-3);
  opacity: 0.55;
}

.sv-field textarea {
  height: auto;
  padding: 8px 10px;
  line-height: 1.5;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  resize: vertical;
}

.sv-field input:focus,
.sv-field select:focus,
.sv-field textarea:focus {
  border-color: rgba(0, 113, 227, 0.55);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}

.sv-field small {
  font-size: 10.5px;
  line-height: 1.45;
  color: var(--label-3);
}

.switch-cell {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 32px;
}

.switch-cell input {
  width: 16px;
  height: 16px;
}

.switch-cell em {
  font-style: normal;
  font-size: 12px;
  color: var(--label-2);
}

.actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding-top: 8px;
}

.sv-goto {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-top: 10px;
  height: 26px;
  padding: 0 11px;
  border-radius: var(--radius-buttons);
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
  font-size: 11.5px;
  font-weight: 500;
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.sv-goto:hover {
  background: rgba(0, 113, 227, 0.16);
}

.sv-note {
  margin: 10px 0 0;
  padding: 9px 12px;
  border-radius: var(--radius-sm);
  background: var(--apple-grey);
  font-size: 11.5px;
  line-height: 1.7;
  color: var(--label-2);
}

.sv-note code {
  padding: 2px 6px;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.05);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  word-break: break-all;
}

.result {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: rgba(52, 199, 89, 0.07);
  font-size: 12px;
  color: var(--label);
}

.result.bad {
  background: rgba(255, 59, 48, 0.06);
}

.r-head {
  display: flex;
  align-items: center;
  gap: 7px;
  font-weight: 500;
}

.result:not(.bad) .r-head {
  color: var(--ok);
}

.result.bad .r-head {
  color: var(--danger);
}

.r-list {
  margin: 8px 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 11.5px;
  color: var(--label-2);
  max-height: 220px;
  overflow-y: auto;
}

.r-list li {
  display: flex;
  align-items: center;
  gap: 7px;
}

.r-list li i {
  font-style: normal;
  font-size: 10.5px;
  color: var(--label-3);
}

.r-list.bad li {
  color: var(--danger);
  display: block;
  line-height: 1.5;
}

.ok-dot {
  width: 5px;
  height: 5px;
  flex: none;
  border-radius: 50%;
  background: var(--success-green);
}

.foot {
  margin-top: 4px;
  font-size: 11.5px;
  line-height: 1.7;
}

.foot code {
  padding: 2px 6px;
  border-radius: 6px;
  background: var(--apple-grey);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
}
</style>