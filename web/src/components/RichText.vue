<script setup>
/**
 * 极简 Markdown 排版：只认标题 / 无序与有序列表 / 段落 / **加粗**。
 * 摘要由本地摘要库生成，内容原样存在库里（带 ## 标题与 - 列表），
 * 这里只做块级拆分，模板逐段输出，不用 v-html。
 */
import { computed } from 'vue'

const props = defineProps({
  content: { type: String, default: '' },
})

function parse(text) {
  const out = []
  let list = null
  for (const raw of String(text || '').split(/\r?\n/)) {
    const line = raw.trim()
    if (!line) {
      list = null
      continue
    }
    const heading = line.match(/^#{1,6}\s+(.+)$/)
    if (heading) {
      list = null
      out.push({ type: 'h', text: heading[1].trim() })
      continue
    }
    const bullet = line.match(/^[-*•]\s+(.+)$/)
    if (bullet) {
      if (!list || list.type !== 'ul') {
        list = { type: 'ul', items: [] }
        out.push(list)
      }
      list.items.push(bullet[1].trim())
      continue
    }
    const numbered = line.match(/^\d+[.、)]\s+(.+)$/)
    if (numbered) {
      if (!list || list.type !== 'ol') {
        list = { type: 'ol', items: [] }
        out.push(list)
      }
      list.items.push(numbered[1].trim())
      continue
    }
    list = null
    out.push({ type: 'p', text: line })
  }
  return out
}

function segs(text) {
  const parts = []
  String(text || '')
    .split(/(\*\*[^*]+\*\*)/g)
    .forEach((chunk) => {
      if (!chunk) return
      if (chunk.startsWith('**') && chunk.endsWith('**') && chunk.length > 4) {
        parts.push({ b: true, text: chunk.slice(2, -2) })
      } else {
        parts.push({ b: false, text: chunk })
      }
    })
  return parts
}

const blocks = computed(() => parse(props.content))
</script>

<template>
  <div class="rt">
    <template v-for="(blk, i) in blocks" :key="i">
      <h4 v-if="blk.type === 'h'">{{ blk.text }}</h4>
      <ul v-else-if="blk.type === 'ul'">
        <li v-for="(it, j) in blk.items" :key="j">
          <template v-for="(s, k) in segs(it)" :key="k">
            <b v-if="s.b">{{ s.text }}</b>
            <template v-else>{{ s.text }}</template>
          </template>
        </li>
      </ul>
      <ol v-else-if="blk.type === 'ol'">
        <li v-for="(it, j) in blk.items" :key="j">
          <template v-for="(s, k) in segs(it)" :key="k">
            <b v-if="s.b">{{ s.text }}</b>
            <template v-else>{{ s.text }}</template>
          </template>
        </li>
      </ol>
      <p v-else>
        <template v-for="(s, k) in segs(blk.text)" :key="k">
          <b v-if="s.b">{{ s.text }}</b>
          <template v-else>{{ s.text }}</template>
        </template>
      </p>
    </template>
  </div>
</template>

<style scoped>
.rt {
  font-size: 13px;
  line-height: 1.72;
  color: #2c2c30;
  letter-spacing: -0.003em;
}

.rt h4 {
  margin: 14px 0 6px;
  font-size: 13.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
}

.rt h4:first-child {
  margin-top: 0;
}

.rt p {
  margin: 0 0 8px;
}

.rt p:last-child {
  margin-bottom: 0;
}

.rt ul,
.rt ol {
  margin: 0 0 8px;
  padding-left: 18px;
}

.rt ul:last-child,
.rt ol:last-child {
  margin-bottom: 0;
}

.rt li {
  margin: 4px 0;
  padding-left: 1px;
}

.rt li::marker {
  color: var(--label-2);
}

.rt b {
  font-weight: 600;
  color: var(--label);
}
</style>