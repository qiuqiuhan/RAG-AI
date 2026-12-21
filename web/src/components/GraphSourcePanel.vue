<script setup>
/**
 * 「数据来源与隐私」：和旧版 Streamlit 里的那一段一一对应。
 * 默认本地、默认不外发；要调模型抽取必须显式打开开关，另外还得在 .env 放开开关。
 */
import { ref } from 'vue'
import Icon from './Icon.vue'
import { state } from '../store'

defineProps({
  compact: { type: Boolean, default: false },
})
const emit = defineEmits(['imported'])

const allowRemote = defineModel('allowRemote', { type: Boolean, default: false })

const file = ref(null)
const busy = ref('')
const inputRef = ref(null)

function pick(event) {
  file.value = event.target.files?.[0] || null
}

async function upload(replace) {
  if (!file.value) return
  busy.value = replace ? 'replace' : 'append'
  try {
    const text = await file.value.text()
    const parsed = JSON.parse(text)
    const entities = parsed.entities || []
    const relations = (parsed.relations || []).map((rel) => ({
      ...rel,
      source: rel.source ?? rel.from,
      target: rel.target ?? rel.to,
    }))
    const resp = await fetch('/api/graph/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ entities, relations, replace }),
    })
    const data = await resp.json()
    if (!resp.ok) throw new Error(data.error || '导入失败')
    state.graph = data.graph
    state.toast = replace
      ? `图谱已导入：实体 ${data.entities}，关系 ${data.relations}`
      : `已追加：实体 ${data.entities}，关系 ${data.relations}`
    file.value = null
    if (inputRef.value) inputRef.value.value = ''
    emit('imported')
  } catch (err) {
    state.toast = `导入失败：${err.message}`
  } finally {
    busy.value = ''
    setTimeout(() => {
      state.toast = ''
    }, 2600)
  }
}
</script>

<template>
  <div class="source">
    <p class="note">
      图谱只在你主动构建或导入 JSON 时更新；上传文档不会自动建图。画布在浏览器本地绘制，不会把图谱或原文发送到外部服务。
    </p>

    <div class="switch-row">
      <div class="switch-text">
        <span class="switch-title">允许模型抽取</span>
        <span class="switch-desc">把文档内容发送给外部模型服务抽取实体与关系</span>
      </div>
      <button
        class="switch"
        type="button"
        role="switch"
        :aria-checked="allowRemote"
        aria-label="允许把文档内容发送给模型抽取"
        @click="allowRemote = !allowRemote"
      >
        <i />
      </button>
    </div>
    <p v-if="allowRemote" class="warn" role="note">模型抽取会把选中的文档内容发送到外部模型服务，请确认已获得授权。</p>

    <div class="import">
      <label class="file-pick">
        <input ref="inputRef" type="file" accept="application/json,.json" @change="pick" />
        <Icon name="upload" :size="14" />
        <span class="ellipsis">{{ file ? file.name : '选择 JSON 文件' }}</span>
      </label>
      <div class="import-actions">
        <button class="btn-mini accent" type="button" :disabled="!file || !!busy" @click="upload(true)">
          <span>{{ busy === 'replace' ? '导入中…' : '导入并替换' }}</span>
        </button>
        <button class="btn-mini" type="button" :disabled="!file || !!busy" @click="upload(false)">
          <span>{{ busy === 'append' ? '导入中…' : '追加导入' }}</span>
        </button>
      </div>
    </div>
    <p class="note tiny">
      JSON 格式：<code>{"entities":[{"name":"A","type":"产品","mentions":3}]}</code>，关系两端需在实体列表中。
    </p>
  </div>
</template>

<style scoped>
.source {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.note {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.note.tiny {
  font-size: 11.5px;
  line-height: 1.6;
}

.note code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 5px;
  background: var(--apple-grey);
  color: #3c424b;
  word-break: break-all;
}

/* HIG：设置行 = 左侧标题与说明 + 右侧开关，开关本身不套边框 */
.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 10px 0 2px;
}

.switch-text {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.switch-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--label);
}

.switch-desc {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--label-2);
}

.switch {
  position: relative;
  flex: none;
  width: 40px;
  height: 24px;
  border-radius: 999px;
  background: rgba(120, 120, 128, 0.24);
  transition: background-color 240ms var(--ease-emphasis);
}

.switch i {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 2px 4px rgba(0, 0, 0, 0.18), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  transition: transform 260ms var(--ease-move);
}

.switch[aria-checked="true"] {
  background: var(--system-blue);
}

.switch[aria-checked="true"] i {
  transform: translateX(16px);
}

.warn {
  margin: 0;
  padding: 8px 10px;
  border-radius: 8px;
  background: #fff7e8;
  border: 0.5px solid #f0dcb4;
  font-size: 11.5px;
  line-height: 1.5;
  color: #8a5a00;
}

.import {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.file-pick {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  height: 32px;
  padding: 0 12px;
  border-radius: 9px;
  background: var(--apple-grey);
  font-size: 12.5px;
  color: var(--label-2);
  cursor: pointer;
  overflow: hidden;
  transition: background-color 200ms var(--ease-emphasis), color 200ms var(--ease-emphasis);
}

.file-pick:hover {
  background: #ececef;
  color: var(--label);
}

.file-pick input {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
}

.ellipsis {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.import-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.btn-mini {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 30px;
  padding: 0 12px;
  border-radius: 999px;
  border: 0.5px solid rgba(0, 0, 0, 0.14);
  background: #fff;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--label);
  white-space: nowrap;
  transition: background-color 200ms var(--ease-emphasis), transform 140ms var(--ease-emphasis),
    opacity 200ms;
}

.btn-mini:hover:not(:disabled) {
  background: var(--apple-grey);
}

.btn-mini:active:not(:disabled) {
  transform: scale(0.96);
}

.btn-mini:disabled {
  opacity: 0.42;
  cursor: default;
}

.btn-mini.accent {
  color: var(--system-blue);
  border-color: rgba(0, 113, 227, 0.34);
}

.btn-mini.accent:hover:not(:disabled) {
  background: var(--blue-soft);
}
</style>