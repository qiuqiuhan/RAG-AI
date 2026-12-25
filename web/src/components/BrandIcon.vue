<script setup>
/**
 * 数据源图标。
 *
 * 有官方素材的源直接用官方 App 图标 / 官方 logo（放在 public/brand/ 下，不依赖外网）：
 *   飞书、钉钉、企业微信（含各自的微盘/钉盘/IM 入口）、QQ 邮箱（邮件）用各家 App 图标；
 *   Wiki 用 Confluence 官方 logo；Git 用 Git 官方标志（#F05032 官方品牌色）。
 * 没有品牌归属的通用源（数据库、第三方接口、企业内部回调、MCP）用 Google 官方
 * Material Symbols 的 database / code / webhook / extension 图标路径（Apache-2.0），不再自绘。
 * 13 个数据源 id 全部有图，兜底分支只防未来新增 id 时出现空白。
 */
import { computed } from 'vue'

const props = defineProps({
  id: { type: String, required: true },
  size: { type: [Number, String], default: 34 },
})

const OFFICIAL = {
  // 内容源与同品牌的 IM 入口共用一个官方 App 图标
  feishu_docs: 'brand/feishu.png',
  feishu: 'brand/feishu.png',
  wecom_drive: 'brand/wecom.png',
  wecom: 'brand/wecom.png',
  dingtalk_drive: 'brand/dingtalk.png',
  dingtalk: 'brand/dingtalk.png',
  confluence: 'brand/confluence.svg',
  git_repo: 'brand/git.svg',
  email: 'brand/qqmail.png',
}

const base = import.meta.env.BASE_URL || '/'
// 静态图片带版本号：换图标后浏览器不会继续用旧缓存
const VERSION = '4'
const src = computed(() =>
  OFFICIAL[props.id] ? `${base}${OFFICIAL[props.id]}?v=${VERSION}` : '',
)
</script>

<template>
  <img v-if="src" :src="src" :alt="props.id" class="brand-img" />
  <svg
    v-else
    :width="props.size"
    :height="props.size"
    viewBox="0 0 40 40"
    fill="none"
    aria-hidden="true"
    class="brand-ico"
  >
    <!-- 数据库：Google 官方 Material Symbols「database」图标（Apache-2.0），白字灰蓝底 -->
    <template v-if="props.id === 'database'">
      <rect width="40" height="40" rx="11" fill="#4C6478" />
      <svg x="6" y="6" width="28" height="28" viewBox="0 -960 960 960">
        <path
          fill="#fff"
          d="M480-120q-151 0-255.5-46.5T120-280v-400q0-66 105.5-113T480-840q149 0 254.5 47T840-680v400q0 67-104.5 113.5T480-120Zm0-479q89 0 179-25.5T760-679q-11-29-100.5-55T480-760q-91 0-178.5 25.5T200-679q14 30 101.5 55T480-599Zm0 199q42 0 81-4t74.5-11.5q35.5-7.5 67-18.5t57.5-25v-120q-26 14-57.5 25t-67 18.5Q600-528 561-524t-81 4q-42 0-82-4t-75.5-11.5Q287-543 256-554t-56-25v120q25 14 56 25t66.5 18.5Q358-408 398-404t82 4Zm0 200q46 0 93.5-7t87.5-18.5q40-11.5 67-26t32-29.5v-98q-26 14-57.5 25t-67 18.5Q600-328 561-324t-81 4q-42 0-82-4t-75.5-11.5Q287-343 256-354t-56-25v99q5 15 31.5 29t66.5 25.5q40 11.5 88 18.5t94 7Z"
        />
      </svg>
    </template>

    <!-- 第三方接口：Google 官方 Material Symbols「code」图标（Apache-2.0，圆角变体），白字紫底 -->
    <template v-else-if="props.id === 'rest'">
      <rect width="40" height="40" rx="11" fill="#7C5CFF" />
      <svg x="5" y="5" width="30" height="30" viewBox="0 -960 960 960">
        <path
          fill="#fff"
          d="m193-479 155 155q11 11 11 28t-11 28q-11 11-28 11t-28-11L108-452q-6-6-8.5-13T97-480q0-8 2.5-15t8.5-13l184-184q12-12 28.5-12t28.5 12q12 12 12 28.5T349-635L193-479Zm574-2L612-636q-11-11-11-28t11-28q11-11 28-11t28 11l184 184q6 6 8.5 13t2.5 15q0 8-2.5 15t-8.5 13L668-268q-12 12-28 11.5T612-269q-12-12-12-28.5t12-28.5l155-155Z"
        />
      </svg>
    </template>

    <!-- 企业内部系统集成（回调推送）：Google 官方 Material Symbols「webhook」，白字深灰底 -->
    <template v-else-if="props.id === 'internal'">
      <rect width="40" height="40" rx="11" fill="#5B6472" />
      <svg x="6" y="6" width="28" height="28" viewBox="0 -960 960 960">
        <path
          fill="#fff"
          d="M280-120q-83 0-141.5-58.5T80-320q0-56 27-101.5t72-71.5q21-12 41 .5t20 34.5q0 11-4.5 20T223-425q-28 15-45.5 43T160-320q0 50 35 85t85 35q50 0 85-35t35-85q0-17 9.5-28.5T436-360h199q8-9 19.5-14.5T680-380q25 0 42.5 17.5T740-320q0 25-17.5 42.5T680-260q-14 0-25.5-5.5T635-280H476q-14 69-68.5 114.5T280-120Zm0-140q-25 0-42.5-17.5T220-320q0-22 14-38t34-21l94-156q-29-27-45.5-64.5T300-680q0-83 58.5-141.5T500-880q70 0 123.5 42.5T694-730q5 19-7 34.5T655-680q-13 0-24.5-9.5T615-713q-11-38-42-62.5T500-800q-50 0-85 35t-35 85q0 33 16.5 60.5T439-576q14 8 17.5 20t-3.5 24L337-338q2 5 2.5 9t.5 9q0 25-17.5 42.5T280-260Zm400 140q-26 0-50.5-6.5T584-144q-27-15-21.5-45.5T603-220q5 0 11 2t11 5q13 7 26.5 10t28.5 3q50 0 85-35t35-85q0-50-35-85t-85-35q-10 0-19 1.5t-18 4.5q-16 5-30 .5T592-449L489-621q-21-4-35-20t-14-39q0-25 17.5-42.5T500-740q25 0 42.5 17.5T560-680v8.5q0 3.5-2 8.5l87 146q8-2 17-2.5t18-.5q83 0 141.5 58.5T880-320q0 83-58.5 141.5T680-120Z"
        />
      </svg>
    </template>

    <!-- MCP 服务接入（把知识库当工具对外暴露）：Google 官方 Material Symbols「extension」，白字青底 -->
    <template v-else-if="props.id === 'mcp'">
      <rect width="40" height="40" rx="11" fill="#0F8B8D" />
      <svg x="6" y="6" width="28" height="28" viewBox="0 -960 960 960">
        <path
          fill="#fff"
          d="M352-120H200q-33 0-56.5-23.5T120-200v-152q48 0 84-30.5t36-77.5q0-47-36-77.5T120-568v-152q0-33 23.5-56.5T200-800h160q0-42 29-71t71-29q42 0 71 29t29 71h160q33 0 56.5 23.5T800-720v160q42 0 71 29t29 71q0 42-29 71t-71 29v160q0 33-23.5 56.5T720-120H568q0-50-31.5-85T460-240q-45 0-76.5 35T352-120Zm-152-80h85q24-66 77-93t98-27q45 0 98 27t77 93h85v-240h80q8 0 14-6t6-14q0-8-6-14t-14-6h-80v-240H480v-80q0-8-6-14t-14-6q-8 0-14 6t-6 14v80H200v88q54 20 87 67t33 105q0 57-33 104t-87 68v88Zm260-260Z"
        />
      </svg>
    </template>

    <!-- 兜底 -->
    <template v-else>
      <rect width="40" height="40" rx="11" fill="#8E8E93" />
      <rect x="12" y="11.6" width="16" height="16.8" rx="3" stroke="#fff" stroke-width="2" />
    </template>
  </svg>
</template>

<style scoped>
.brand-img {
  display: block;
  width: 100%;
  height: 100%;
  /* App 图标圆角；官方图标多为白底，用一道极淡描边把边界交代清楚 */
  border-radius: 24%;
  box-shadow: 0 0 0 0.5px rgba(0, 0, 0, 0.08);
}

.brand-ico {
  display: block;
  flex: none;
  shape-rendering: geometricPrecision;
}
</style>