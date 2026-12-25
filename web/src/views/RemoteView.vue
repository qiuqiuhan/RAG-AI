<script setup>
/**
 * 远程文档：通过 SSH 只读查看其他电脑共享文件夹里的文档。
 *
 * 两个分页（对照 Apple HIG 分段控件）：
 *   · 其他电脑：配置远端电脑、测试连接、浏览共享目录、在线查看 / 复制到本机；
 *   · 本机共享：选定一个文件夹开启内嵌只读 SSH 服务，给别的电脑查看。
 *
 * 远端文件永远只读：界面只提供「查看」与「复制到本机」，没有编辑、删除、上传入口。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import Icon from '../components/Icon.vue'
import { api, humanSize } from '../api'
import { TYPE_META, closeViewer, notify, openViewer, reloadDocs, state } from '../store'

const route = useRoute()

/* ---------------------------------------------------------------- 分页 */
const tab = ref(route.query.tab === 'share' ? 'share' : 'hosts')
const viewEl = ref(null)

function scrollToTop() {
  nextTick(() => {
    viewEl.value?.scrollTo({ top: 0, behavior: 'smooth' })
    viewEl.value?.querySelector('.remote-page')?.scrollTo({ top: 0, behavior: 'smooth' })
  })
}

function setTab(next) {
  if (tab.value === next) return
  // 切到「本机共享」时，右半边还在看远程文档会显得拥挤；先收起查看分栏
  if (state.viewerDoc?.remote) closeViewer()
  tab.value = next
  if (next === 'share' && !share.value && !shareLoading.value) loadShare()
  scrollToTop()
}

watch(
  () => route.query.tab,
  (q) => {
    const next = q === 'share' ? 'share' : 'hosts'
    if (next !== tab.value) setTab(next)
  },
)

/* ---------------------------------------------------------------- 远端电脑列表 */
const hosts = ref([])
const hostsLoading = ref(false)
const hostsError = ref('')
const selectedId = ref('')
const testingId = ref('')
const testResults = reactive({})
const selectedHost = computed(() => hosts.value.find((h) => h.id === selectedId.value) || null)

async function loadHosts({ reloadFiles = true } = {}) {
  hostsLoading.value = true
  hostsError.value = ''
  try {
    const res = await api.get('/remote/hosts')
    hosts.value = res.hosts || []
    if (!hosts.value.some((h) => h.id === selectedId.value)) {
      selectedId.value = hosts.value[0]?.id || ''
      curPath.value = '/'
      listing.value = null
      filesError.value = ''
    }
    if (selectedId.value && reloadFiles) await loadFiles(curPath.value || '/')
  } catch (err) {
    hostsError.value = err.message || String(err)
  } finally {
    hostsLoading.value = false
  }
}

function activateHost(host) {
  if (selectedId.value === host.id && listing.value && !filesError.value) return
  selectedId.value = host.id
  curPath.value = '/'
  filterText.value = ''
  listing.value = null
  filesError.value = ''
  loadFiles('/')
}

async function testHost(host) {
  if (testingId.value) return
  testingId.value = host.id
  testResults[host.id] = { state: 'testing', text: '正在连接对方电脑…' }
  try {
    const res = await api.post(`/remote/hosts/${encodeURIComponent(host.id)}/test`, {})
    testResults[host.id] = {
      state: 'ok',
      latency: res.latency_ms,
      text: `连接正常 · ${res.latency_ms} ms · ${res.files} 个文档 / ${res.folders} 个文件夹`,
    }
    if (res.host) {
      const idx = hosts.value.findIndex((h) => h.id === host.id)
      if (idx >= 0) hosts.value[idx] = { ...hosts.value[idx], ...res.host }
    }
    notify(`已连接到「${host.name}」`)
  } catch (err) {
    testResults[host.id] = { state: 'fail', text: err.message || '连接失败' }
  } finally {
    if (testingId.value === host.id) testingId.value = ''
  }
}

function hostStatus(host) {
  return testResults[host.id] || { state: 'idle', text: host.fingerprint ? '已记录主机指纹' : '尚未连接' }
}

/* ---------------------------------------------------------------- 添加 / 编辑电脑 */
const hostSheetOpen = ref(false)
const editingHost = ref(null)
const savingHost = ref(false)
const hostFormError = ref('')
const hostNameInput = ref(null)
const hostForm = reactive({ name: '', host: '', port: 2222, username: '', password: '' })

function openAddHost() {
  editingHost.value = null
  Object.assign(hostForm, { name: '', host: '', port: 2222, username: '', password: '' })
  hostFormError.value = ''
  hostSheetOpen.value = true
  nextTick(() => hostNameInput.value?.focus())
}

function openEditHost(host) {
  editingHost.value = host
  Object.assign(hostForm, {
    name: host.name || '',
    host: host.host || '',
    port: Number(host.port) || 2222,
    username: host.username || '',
    password: '',
  })
  hostFormError.value = ''
  hostSheetOpen.value = true
  nextTick(() => hostNameInput.value?.focus())
}

function closeHostSheet() {
  if (savingHost.value) return
  hostSheetOpen.value = false
  hostFormError.value = ''
}

async function saveHost() {
  if (savingHost.value) return
  hostFormError.value = ''
  const payload = {
    name: hostForm.name.trim(),
    host: hostForm.host.trim(),
    port: Number(hostForm.port) || 2222,
    username: hostForm.username.trim(),
  }
  if (hostForm.password) payload.password = hostForm.password
  if (editingHost.value) payload.id = editingHost.value.id
  if (!payload.host) {
    hostFormError.value = '请填写对方电脑的 IP 地址或主机名。'
    return
  }
  if (!payload.username) {
    hostFormError.value = '请填写对方电脑「本机共享」里设置的用户名。'
    return
  }
  if (!editingHost.value && !payload.password) {
    hostFormError.value = '请填写对方电脑「本机共享」里显示的密码。'
    return
  }
  savingHost.value = true
  try {
    const res = await api.post('/remote/hosts', payload)
    hosts.value = res.hosts || []
    const addedId = res.host.id
    hostSheetOpen.value = false
    notify(editingHost.value ? `已更新「${res.host.name}」` : `已添加「${res.host.name}」`)
    const hadSelection = hosts.value.some((h) => h.id === selectedId.value)
    const wasSelected = editingHost.value?.id === addedId
    editingHost.value = null
    if (!hadSelection || wasSelected || !selectedId.value) {
      selectedId.value = addedId
      curPath.value = '/'
      filterText.value = ''
      filesError.value = ''
      delete testResults[addedId]
      await loadFiles('/')
    }
  } catch (err) {
    hostFormError.value = err.message || String(err)
  } finally {
    savingHost.value = false
  }
}

/* ---------------------------------------------------------------- 删除电脑 */
const confirmDelete = ref(null)
const deletingId = ref('')

async function doDeleteHost(host) {
  if (!host || deletingId.value) return
  deletingId.value = host.id
  try {
    const res = await api.del(`/remote/hosts/${encodeURIComponent(host.id)}`)
    hosts.value = res.hosts || []
    delete testResults[host.id]
    confirmDelete.value = null
    if (state.viewerDoc?.remote?.host_id === host.id) closeViewer()
    if (selectedId.value === host.id) {
      selectedId.value = hosts.value[0]?.id || ''
      listing.value = null
      filesError.value = ''
      curPath.value = '/'
      filterText.value = ''
      if (selectedId.value) await loadFiles('/')
    }
    notify(`已删除「${host.name}」`)
  } catch (err) {
    notify(err.message || '删除失败')
  } finally {
    deletingId.value = ''
  }
}

/* ---------------------------------------------------------------- 共享目录浏览 */
const listing = ref(null)
const curPath = ref('/')
const filesLoading = ref(false)
const filesError = ref('')
const filterText = ref('')
let listSeq = 0

const entries = computed(() => listing.value?.entries || [])
const filteredEntries = computed(() => {
  const q = filterText.value.trim().toLowerCase()
  if (!q) return entries.value
  return entries.value.filter((entry) => (entry.name || '').toLowerCase().includes(q))
})
const breadcrumb = computed(() => {
  const path = listing.value?.path || curPath.value || '/'
  const crumbs = [{ name: '共享文件夹', path: '/' }]
  const parts = path.split('/').filter(Boolean)
  let acc = ''
  for (const part of parts) {
    acc += `/${part}`
    crumbs.push({ name: part, path: acc })
  }
  return crumbs
})

async function loadFiles(path = '/') {
  const hostId = selectedId.value
  if (!hostId) {
    listing.value = null
    return
  }
  const seq = ++listSeq
  filesLoading.value = true
  filesError.value = ''
  try {
    const res = await api.get(
      `/remote/hosts/${encodeURIComponent(hostId)}/files?path=${encodeURIComponent(path || '/')}`,
    )
    if (seq !== listSeq || hostId !== selectedId.value) return
    listing.value = res
    curPath.value = res.path || '/'
    const prev = testResults[hostId]
    if (!prev || prev.state !== 'ok' || !prev.latency) {
      testResults[hostId] = { state: 'ok', text: '已连接，可只读浏览' }
    }
  } catch (err) {
    if (seq !== listSeq || hostId !== selectedId.value) return
    listing.value = null
    filesError.value = err.message || String(err)
    testResults[hostId] = { state: 'fail', text: err.message || '连接失败' }
  } finally {
    if (seq === listSeq) filesLoading.value = false
  }
}

function goParent() {
  const parent = listing.value?.parent
  if (parent !== null && parent !== undefined) {
    filterText.value = ''
    loadFiles(parent)
  }
}

function goCrumb(crumb) {
  if (crumb.path === (listing.value?.path || curPath.value)) return
  filterText.value = ''
  loadFiles(crumb.path)
}

/* ---------------------------------------------------------------- 查看 / 复制 */
const copyingPath = ref('')
const copiedPaths = reactive({})
const copyTimers = new Map()
const viewingId = computed(() => state.viewerDoc?.id || '')

function remoteDocId(entry) {
  return `remote:${selectedId.value}:${entry.path}`
}

function typeLabel(type) {
  const meta = TYPE_META[type]
  return meta ? meta.label : '文档'
}

function typeBadge(type) {
  return (
    {
      pdf: 'PDF',
      word: 'DOC',
      text: 'TXT',
      sheet: 'XLS',
      image: 'IMG',
    }[type] || 'DOC'
  )
}

function formatSize(size) {
  return humanSize(size)
}

function formatTime(sec) {
  if (!sec) return '—'
  const date = new Date(Number(sec) * 1000)
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (n) => String(n).padStart(2, '0')
  const now = new Date()
  const md = `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
  if (date.getFullYear() === now.getFullYear()) return `${md} ${pad(date.getHours())}:${pad(date.getMinutes())}`
  return `${date.getFullYear()}-${md}`
}

function openEntry(entry) {
  if (!selectedHost.value) return
  if (entry.is_dir) {
    filterText.value = ''
    loadFiles(entry.path)
    return
  }
  openViewer({
    id: remoteDocId(entry),
    name: entry.name,
    type: entry.type,
    size: humanSize(entry.size),
    size_bytes: entry.size,
    remote: {
      host_id: selectedHost.value.id,
      host_name: selectedHost.value.name,
      host: selectedHost.value.host,
      port: selectedHost.value.port,
      path: entry.path,
    },
  })
}

async function copyEntry(entry) {
  if (!selectedId.value || copyingPath.value) return
  const hostId = selectedId.value
  copyingPath.value = entry.path
  try {
    const res = await api.post(`/remote/hosts/${encodeURIComponent(hostId)}/copy`, {
      path: entry.path,
    })
    await reloadDocs()
    copiedPaths[entry.path] = true
    clearTimeout(copyTimers.get(entry.path))
    copyTimers.set(
      entry.path,
      setTimeout(() => {
        delete copiedPaths[entry.path]
        copyTimers.delete(entry.path)
      }, 2400),
    )
    notify(
      res.status === 'skipped'
        ? `本机知识库已有相同文档《${res.name}》`
        : `已复制到本机知识库：《${res.name}》`,
    )
  } catch (err) {
    notify(err.message || '复制到本机失败')
  } finally {
    copyingPath.value = ''
  }
}

/* ---------------------------------------------------------------- 本机共享 */
const share = ref(null)
const shareLoading = ref(false)
const shareError = ref('')
const shareSaving = ref(false)
const showSharePwd = ref(false)
const shareForm = reactive({ folder: '', port: 2222, username: 'myrag', password: '' })

function fillShareForm(data = {}) {
  shareForm.folder = data.folder || ''
  shareForm.port = Number(data.port) || 2222
  shareForm.username = data.username || 'myrag'
  shareForm.password = data.password || ''
}

async function loadShare() {
  shareLoading.value = true
  shareError.value = ''
  try {
    const data = await api.get('/remote/share')
    share.value = data
    fillShareForm(data)
  } catch (err) {
    shareError.value = err.message || String(err)
  } finally {
    shareLoading.value = false
  }
}

async function submitShare(enabled) {
  if (shareSaving.value) return
  const payload = {
    enabled,
    folder: shareForm.folder.trim(),
    port: Number(shareForm.port) || 2222,
    username: shareForm.username.trim(),
    password: shareForm.password,
  }
  if (enabled && !payload.folder) {
    notify('请填写本机的共享文件夹路径')
    return
  }
  shareSaving.value = true
  try {
    const data = await api.post('/remote/share', payload)
    share.value = data
    fillShareForm(data)
    shareError.value = ''
    notify(data.running ? '本机只读共享已开启' : '已停止本机共享')
  } catch (err) {
    shareError.value = err.message || String(err)
    notify(err.message || '保存共享设置失败')
  } finally {
    shareSaving.value = false
  }
}

const addressList = computed(() => {
  const data = share.value
  if (!data) return []
  const port = data.running ? data.running_port || data.port : data.port
  return (data.addresses || ['127.0.0.1']).map((ip) => `${ip}:${port}`)
})

const shortFp = computed(() => {
  const fp = share.value?.fingerprint || ''
  if (!fp) return '开启后生成'
  return `${fp.slice(0, 16).replace(/(.{4})/g, '$1 ').trim()}…`
})

const allowedList = computed(() => {
  const exts = share.value?.allowed_extensions || [
    '.pdf',
    '.docx',
    '.md',
    '.markdown',
    '.txt',
    '.csv',
    '.xlsx',
    '.xls',
    '.png',
    '.jpg',
    '.jpeg',
  ]
  return [...new Set(exts.map((ext) => ext.replace(/^\./, '').toUpperCase()))]
})

/* ---------------------------------------------------------------- 一键自检
   「远程连接连不上」可能是后端没起、共享没开、目录被移走、端口被占、
   没有局域网 IP、对方没开共享、密码不对、网络不通 —— 一项项猜太慢，
   这里按真实链路顺序跑一遍，把每一环的结论摊开。
   只用现成接口（/remote/share、/remote/hosts、/remote/hosts/{id}/test），
   后端已经把这些失败都翻译成中文，自检只负责收集与排序，不改任何后端代码。 */
const diagOpen = ref(false)
const diagRunning = ref(false)
const diagItems = ref([])
const diagElapsed = ref(0)

const DIAG_ICON = { ok: 'check', warn: 'alert', fail: 'alert', info: 'info' }

function diagPush(key, label, state, detail, action = null) {
  diagItems.value.push({ key, label, state, detail, action })
}

const diagSummary = computed(() => {
  const items = diagItems.value
  if (!items.length) return { tone: 'idle', text: diagRunning.value ? '正在检查…' : '还没有检查' }
  const fail = items.filter((item) => item.state === 'fail').length
  const warn = items.filter((item) => item.state === 'warn').length
  if (fail) return { tone: 'fail', text: `${fail} 项异常${warn ? `，${warn} 项需要留意` : ''}` }
  if (warn) return { tone: 'warn', text: `没有异常，${warn} 项需要留意` }
  return { tone: 'ok', text: '全部检查通过' }
})

function diagGoShare() {
  diagOpen.value = false
  setTab('share')
}

async function runDiagnostics() {
  if (diagRunning.value) return
  diagRunning.value = true
  diagOpen.value = true
  diagItems.value = []
  diagElapsed.value = 0
  const startedAll = performance.now()
  let shareData = null

  /* ① 后端与远程模块：这一条失败，后面全部无从谈起 */
  const startedApi = performance.now()
  try {
    shareData = await api.get('/remote/share')
    diagPush('api', '后端服务与远程模块', 'ok', `接口正常，响应 ${Math.round(performance.now() - startedApi)} ms`)
  } catch (err) {
    diagPush('api', '后端服务与远程模块', 'fail', `请求失败：${err.message || err}。请确认后端（8600 端口）正在运行。`)
  }

  if (shareData) {
    const port = Number(shareData.running_port) || Number(shareData.port) || 2222

    /* ② 本机共享服务有没有真的在监听 */
    if (shareData.running) {
      diagPush('share', '本机共享服务', 'ok', `正在监听 0.0.0.0:${port}，其他电脑可以连进来`)
    } else if (shareData.enabled && shareData.error) {
      diagPush('share', '本机共享服务', 'fail', `已开启但服务没起来：${shareData.error}`, { label: '去本机共享', run: diagGoShare })
    } else if (shareData.enabled) {
      diagPush('share', '本机共享服务', 'fail', '已开启但没在监听，去「本机共享」看错误提示', { label: '去本机共享', run: diagGoShare })
    } else {
      diagPush('share', '本机共享服务', 'warn', '共享没有开启，别的电脑连不进来（只影响「被连」，不影响你去连别人）', { label: '去开启', run: diagGoShare })
    }

    /* ③ 共享目录：后端只在运行中才证明目录真实存在且可读 */
    if (shareData.folder) {
      diagPush(
        'folder',
        '共享文件夹',
        shareData.running ? 'ok' : 'info',
        shareData.running ? `${shareData.folder}（存在且可读）` : `${shareData.folder}（未开启时后端不校验，建议开启后确认）`,
      )
    } else {
      diagPush('folder', '共享文件夹', shareData.enabled ? 'fail' : 'warn', '还没有指定共享目录，别人连进来会是空的', { label: '去设置', run: diagGoShare })
    }

    /* ④ 端口：设置值与实际监听值不一致时，对方按界面上的端口会连不上 */
    const wantPort = Number(shareData.port) || 2222
    if (shareData.running && Number(shareData.running_port) && Number(shareData.running_port) !== wantPort) {
      diagPush('port', 'SSH 端口', 'warn', `设置的是 ${wantPort}，实际监听 ${shareData.running_port}，保存一次让两者一致`)
    } else {
      diagPush('port', 'SSH 端口', 'ok', `TCP ${wantPort}${shareData.running ? ' 正在监听' : ' 待开启'}；对方连接时填 IP:${port}`)
    }

    /* ⑤ 局域网地址：没有 IP 时对方根本没有可填的地址 */
    const addrs = (shareData.addresses || []).filter(Boolean)
    if (!addrs.length) {
      diagPush('lan', '局域网地址', 'warn', '没有检测到局域网 IP（没连 Wi-Fi/网线，或只有回环地址），对方无法按 IP 访问')
    } else {
      diagPush('lan', '局域网地址', 'ok', `本机地址 ${addrs.map((ip) => `${ip}:${port}`).join(' / ')}（对方填这个）`)
    }
  }

  /* ⑥ 每台已添加电脑：就是「添加电脑 → 测试连接」那条链路，密码错/对方没开/网络不通都会在这一步暴露 */
  let list = hosts.value
  if (!list.length) {
    try {
      const res = await api.get('/remote/hosts')
      list = res.hosts || []
    } catch (err) {
      list = []
    }
  }
  if (!list.length) {
    diagPush('hosts', '其他电脑', 'info', '还没有添加其他电脑；要连别人的电脑时先「添加电脑」再自检')
  } else {
    for (const host of list) {
      const started = performance.now()
      try {
        const res = await api.post(`/remote/hosts/${encodeURIComponent(host.id)}/test`, {})
        const latency = res.latency_ms ?? Math.round(performance.now() - started)
        diagPush(`host-${host.id}`, `连接到「${host.name || host.host}」`, 'ok', `连接正常 · ${latency} ms · ${res.files ?? 0} 个文档 / ${res.folders ?? 0} 个文件夹`)
        if (res.host) {
          const index = hosts.value.findIndex((item) => item.id === host.id)
          if (index >= 0) hosts.value[index] = { ...hosts.value[index], ...res.host }
        }
      } catch (err) {
        diagPush(`host-${host.id}`, `连接到「${host.name || host.host}」`, 'fail', err.message || String(err))
      }
    }
  }

  /* ⑦ 防火墙：浏览器看不到系统防火墙状态，只能给结论性提示（本机已放行 2222） */
  const fwPort = Number(shareData?.running_port) || Number(shareData?.port) || 2222
  diagPush(
    'fw',
    '防火墙与网络',
    'info',
    `本机已为 TCP ${fwPort} 添加入站放行规则「MyRAG 远程文档共享 2222」；换端口或换一台被连的电脑时，需要在被连的那台机器上放行同一端口。`,
  )

  diagElapsed.value = Math.round(performance.now() - startedAll)
  diagRunning.value = false
}

function diagReportText() {
  const mark = { ok: '［通过］', warn: '［留意］', fail: '［异常］', info: '［说明］' }
  const lines = [
    `MyRAG 远程文档自检 · ${new Date().toLocaleString()}`,
    `结论：${diagSummary.value.text}（耗时 ${diagElapsed.value} ms）`,
    '',
  ]
  for (const item of diagItems.value) lines.push(`${mark[item.state] || ''}${item.label}：${item.detail}`)
  return lines.join('\n')
}

function copyDiagReport() {
  if (!diagItems.value.length) return
  copyText(diagReportText(), '自检结果')
}

/* ---------------------------------------------------------------- 小工具 */
async function copyText(text, label = '') {
  if (!text) return
  let ok = false
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
      ok = true
    }
  } catch (err) {
    ok = false
  }
  if (!ok) {
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0'
    document.body.appendChild(area)
    area.select()
    try {
      ok = document.execCommand('copy')
    } catch (err) {
      ok = false
    }
    document.body.removeChild(area)
  }
  notify(ok ? `已复制${label ? ` ${label}` : ''}` : '复制失败，请手动选择复制')
}

function onKeydown(event) {
  if (event.key !== 'Escape') return
  if (diagOpen.value) diagOpen.value = false
  else if (hostSheetOpen.value) closeHostSheet()
  else if (confirmDelete.value) confirmDelete.value = null
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  loadHosts()
  if (tab.value === 'share') loadShare()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  for (const timer of copyTimers.values()) clearTimeout(timer)
  copyTimers.clear()
})
</script>

<template>
  <div ref="viewEl" class="view remote-view">
    <div class="remote-shell">
    <header class="page-head">
      <div class="page-title">
        <span class="eyebrow">跨电脑协作</span>
        <h1>远程文档</h1>
        <p>通过 SSH 只读查看其他电脑共享的文件夹，或把文档复制到本机知识库</p>
      </div>
      <div class="topbar-actions">
        <button class="btn ghost rm-diag-btn" type="button" :disabled="diagRunning" @click="runDiagnostics">
          <Icon :name="diagRunning ? 'refresh' : 'shield'" :size="14" />
          <span>{{ diagRunning ? '自检中…' : '运行自检' }}</span>
        </button>
        <div class="rm-tabs" role="tablist" aria-label="远程文档分页">
          <span class="rm-tabs-thumb" :class="{ 'is-right': tab === 'share' }" aria-hidden="true" />
          <button
            type="button"
            role="tab"
            :aria-selected="tab === 'hosts'"
            :class="{ 'is-on': tab === 'hosts' }"
            @click="setTab('hosts')"
          >
            <Icon name="remote" :size="14" />
            <span>其他电脑</span>
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="tab === 'share'"
            :class="{ 'is-on': tab === 'share' }"
            @click="setTab('share')"
          >
            <Icon name="lock" :size="14" />
            <span>本机共享</span>
          </button>
        </div>
      </div>
    </header>

    <div
      class="content remote-page"
      :class="{ 'is-empty': tab === 'hosts' && !hosts.length && !hostsLoading }"
    >
      <!-- ======================================================= 其他电脑 -->
      <template v-if="tab === 'hosts'">
        <div v-if="hostsError" class="rm-warn rm-warn-block" role="alert">
          <Icon name="alert" :size="14" />
          <span>{{ hostsError }}</span>
          <button class="btn ghost rm-inline-btn" type="button" @click="loadHosts()">重试</button>
        </div>

        <!-- 空态：三步引导 -->
        <section v-if="!hosts.length && !hostsLoading" class="rm-card rm-empty">
          <span class="rm-empty-ico"><Icon name="remote" :size="24" /></span>
          <h2>还没有添加其他电脑</h2>
          <p>两台电脑都安装本软件后，就能像浏览本地文件夹一样只读查看对方的文档。</p>
          <div class="rm-steps">
            <div class="rm-step">
              <i>1</i>
              <div>
                <b>对方电脑开启共享</b>
                <span>打开本软件「远程文档 → 本机共享」，选一个文件夹并开启共享。</span>
              </div>
            </div>
            <div class="rm-step">
              <i>2</i>
              <div>
                <b>这台电脑添加电脑</b>
                <span>填写对方界面里显示的 IP、端口、用户名和密码。</span>
              </div>
            </div>
            <div class="rm-step">
              <i>3</i>
              <div>
                <b>只读查看或复制</b>
                <span>在线查看对方文档，或复制到本机知识库；不会修改对方文件。</span>
              </div>
            </div>
          </div>
          <button class="btn primary rm-empty-cta" type="button" @click="openAddHost">
            <Icon name="plus" :size="16" />
            <span>添加电脑</span>
          </button>
        </section>

        <!-- 已添加的电脑 -->
        <section v-else-if="hosts.length" class="rm-section">
          <div class="rm-section-head">
            <div>
              <b>已添加的电脑</b>
              <span>选中一台电脑查看它的共享文件夹；连接信息只保存在本机。</span>
            </div>
            <div class="rm-section-actions">
              <button class="btn rm-icon-action" type="button" title="刷新远端电脑列表" :disabled="hostsLoading" @click="loadHosts()">
                <Icon name="refresh" :size="14" :class="{ 'rm-spin': hostsLoading }" />
                <span>刷新</span>
              </button>
              <button class="btn primary rm-icon-action" type="button" title="添加电脑" @click="openAddHost">
                <Icon name="plus" :size="15" />
                <span>添加电脑</span>
              </button>
            </div>
          </div>

          <div v-if="hostsLoading && !hosts.length" class="rm-hosts">
            <div v-for="n in 2" :key="n" class="rm-host rm-host-skeleton"><i /><i /><i /></div>
          </div>

          <div class="rm-hosts">
            <article
              v-for="host in hosts"
              :key="host.id"
              class="rm-host"
              :class="{ 'is-active': selectedId === host.id }"
              @click="activateHost(host)"
            >
              <button class="rm-host-main" type="button" @click="activateHost(host)">
                <span class="rm-host-ico"><Icon name="remote" :size="16" /></span>
                <span class="rm-host-title">
                  <b :title="host.name">{{ host.name }}</b>
                  <small :title="`${host.username}@${host.host}:${host.port}`">
                    {{ host.username }}@{{ host.host }}:{{ host.port }}
                  </small>
                </span>
                <span v-if="selectedId === host.id" class="rm-host-current" title="当前正在浏览">
                  <Icon name="check" :size="12" />
                </span>
              </button>
              <div class="rm-host-status" :class="`is-${hostStatus(host).state}`">
                <i />
                <span>{{ hostStatus(host).text }}</span>
              </div>
              <div class="rm-host-actions">
                <button
                  class="rm-link-btn"
                  type="button"
                  :disabled="testingId === host.id"
                  @click.stop="testHost(host)"
                >
                  <Icon name="refresh" :size="12" :class="{ 'rm-spin': testingId === host.id }" />
                  <span>{{ testingId === host.id ? '测试中…' : '测试连接' }}</span>
                </button>
                <span class="rm-host-spacer" />
                <button class="icon-btn rm-mini-btn" type="button" title="编辑这台电脑" aria-label="编辑" @click.stop="openEditHost(host)">
                  <Icon name="pencil" :size="13" />
                </button>
                <button class="icon-btn rm-mini-btn" type="button" title="删除这台电脑" aria-label="删除" @click.stop="confirmDelete = host">
                  <Icon name="trash" :size="13" />
                </button>
              </div>
            </article>
          </div>
        </section>

        <!-- 共享文件夹浏览器 -->
        <section v-if="selectedHost" class="rm-card rm-browser" aria-label="共享文件夹">
          <header class="rm-browser-head">
            <div class="rm-browser-title">
              <span class="rm-host-ico is-small"><Icon name="remote" :size="14" /></span>
              <div>
                <b>{{ selectedHost.name }}</b>
                <small>{{ selectedHost.username }}@{{ selectedHost.host }}:{{ selectedHost.port }}</small>
              </div>
            </div>
            <div class="rm-browser-actions">
              <div class="rm-search">
                <Icon name="search" :size="13" />
                <input v-model="filterText" type="search" placeholder="筛选当前文件夹" aria-label="筛选当前文件夹" />
              </div>
              <button
                class="icon-btn"
                type="button"
                title="刷新当前文件夹"
                aria-label="刷新当前文件夹"
                :disabled="filesLoading"
                @click="loadFiles(curPath)"
              >
                <Icon name="refresh" :size="15" :class="{ 'rm-spin': filesLoading }" />
              </button>
            </div>
          </header>

          <div class="rm-crumbs">
            <button
              v-if="listing && listing.parent !== null && listing.parent !== undefined"
              class="rm-crumb-back"
              type="button"
              @click="goParent"
            >
              ← 上一级
            </button>
            <nav class="rm-crumb-path" aria-label="当前路径">
              <template v-for="(crumb, index) in breadcrumb" :key="crumb.path">
                <span v-if="index" class="rm-crumb-sep">/</span>
                <button
                  class="rm-crumb"
                  :class="{ 'is-current': index === breadcrumb.length - 1 }"
                  type="button"
                  :disabled="index === breadcrumb.length - 1"
                  @click="goCrumb(crumb)"
                >
                  {{ crumb.name }}
                </button>
              </template>
            </nav>
            <span class="rm-readonly-pill"><Icon name="lock" :size="11" />只读</span>
          </div>

          <div class="rm-table" :aria-busy="filesLoading">
            <div class="rm-row rm-head">
              <span class="rm-c1">名称</span>
              <span class="rm-c2">大小</span>
              <span class="rm-c3">修改时间</span>
              <span class="rm-c4">操作</span>
            </div>

            <!-- 加载骨架 -->
            <div v-if="filesLoading" class="rm-skeleton" aria-live="polite" aria-label="正在读取共享文件夹">
              <div v-for="n in 4" :key="n" class="rm-row">
                <span class="rm-c1"><i class="rm-sk rm-sk-tag" /><i class="rm-sk rm-sk-name" :style="{ width: `${42 + n * 9}%` }" /></span>
                <span class="rm-c2"><i class="rm-sk rm-sk-sm" /></span>
                <span class="rm-c3"><i class="rm-sk rm-sk-sm" /></span>
                <span class="rm-c4" />
              </div>
            </div>

            <!-- 错误态 -->
            <div v-else-if="filesError" class="rm-state" role="alert">
              <span class="rm-state-ico is-err"><Icon name="alert" :size="18" /></span>
              <b>读取共享文件夹失败</b>
              <p>{{ filesError }}</p>
              <button class="btn" type="button" @click="loadFiles(curPath)">
                <Icon name="refresh" :size="14" />
                <span>重试</span>
              </button>
            </div>

            <!-- 空态 -->
            <div v-else-if="!filteredEntries.length" class="rm-state">
              <span class="rm-state-ico"><Icon name="folder" :size="18" /></span>
              <template v-if="filterText.trim()">
                <b>没有匹配「{{ filterText.trim() }}」的文件</b>
                <p>换个关键词，或清空筛选查看全部内容。</p>
                <button class="btn ghost" type="button" @click="filterText = ''">清空筛选</button>
              </template>
              <template v-else>
                <b>这个文件夹里没有可查看的文档</b>
                <p>只显示支持在线查看的常见文档、表格与图片；其他类型的文件会被隐藏。</p>
              </template>
            </div>

            <!-- 目录内容 -->
            <template v-else>
              <template v-for="entry in filteredEntries" :key="entry.path">
                <!-- 文件夹 -->
                <div v-if="entry.is_dir" class="rm-row is-folder">
                  <button class="rm-c1 rm-name rm-name-btn" type="button" :title="`打开文件夹 ${entry.name}`" @click="openEntry(entry)">
                    <span class="rm-type is-folder"><Icon name="folder" :size="15" /></span>
                    <span class="rm-fname">{{ entry.name }}</span>
                  </button>
                  <span class="rm-c2">—</span>
                  <span class="rm-c3">{{ formatTime(entry.mtime) }}</span>
                  <span class="rm-c4 rm-row-actions">
                    <button class="rm-link-btn" type="button" @click="openEntry(entry)">打开</button>
                  </span>
                </div>
                <!-- 文档 -->
                <div v-else class="rm-row" :class="{ 'is-viewing': viewingId === remoteDocId(entry) }">
                  <button
                    class="rm-c1 rm-name rm-name-btn"
                    type="button"
                    :title="`查看文档（只读）：${entry.name}`"
                    @click="openEntry(entry)"
                  >
                    <span class="rm-type" :class="`t-${entry.type}`">{{ typeBadge(entry.type) }}</span>
                    <span class="rm-fname">{{ entry.name }}</span>
                  </button>
                  <span class="rm-c2">{{ formatSize(entry.size) }}</span>
                  <span class="rm-c3">{{ formatTime(entry.mtime) }}</span>
                  <span class="rm-c4 rm-row-actions">
                    <button
                      class="icon-btn rm-row-btn"
                      type="button"
                      :class="{ 'is-active': viewingId === remoteDocId(entry) }"
                      :title="`查看文档（${typeLabel(entry.type)}，只读）`"
                      :aria-label="`查看 ${entry.name}`"
                      @click="openEntry(entry)"
                    >
                      <Icon name="eye" :size="15" />
                    </button>
                    <button
                      class="icon-btn rm-row-btn rm-copy-btn"
                      type="button"
                      :class="{ 'is-done': copiedPaths[entry.path] }"
                      :title="copiedPaths[entry.path] ? '已复制到本机' : '复制到本机知识库'"
                      :aria-label="`复制 ${entry.name} 到本机`"
                      :disabled="copyingPath === entry.path"
                      @click="copyEntry(entry)"
                    >
                      <Icon :name="copiedPaths[entry.path] ? 'check' : 'copy'" :size="15" />
                    </button>
                  </span>
                </div>
              </template>
            </template>
          </div>

          <footer class="rm-browser-foot">
            <span v-if="listing">
              共 {{ entries.length }} 项<template v-if="filterText.trim()">，筛选后 {{ filteredEntries.length }} 项</template>
            </span>
            <span v-else>远程共享目录</span>
            <span>只读访问 · 不能修改、删除或上传到对方电脑</span>
          </footer>
        </section>

        <!-- 使用提示 -->
        <section v-if="selectedHost" class="rm-card rm-hint-card">
          <Icon name="info" :size="15" />
          <div>
            <b>只想看，不会改</b>
            <p>
              点文件名或眼睛图标会像本地文档一样在主区右侧打开查看分栏，正文可以直接选中复制；点复制按钮会把文档保存到当前本机知识库，对方电脑上的原文件始终保持不变。
            </p>
          </div>
        </section>
      </template>

      <!-- ======================================================= 本机共享 -->
      <template v-else>
        <section v-if="shareLoading && !share" class="rm-card rm-state">
          <span class="rm-state-ico"><Icon name="lock" :size="18" /></span>
          <b>正在读取本机共享设置…</b>
        </section>

        <section v-else-if="shareError && !share" class="rm-card rm-state" role="alert">
          <span class="rm-state-ico is-err"><Icon name="alert" :size="18" /></span>
          <b>读取本机共享设置失败</b>
          <p>{{ shareError }}</p>
          <button class="btn" type="button" @click="loadShare">
            <Icon name="refresh" :size="14" />
            <span>重试</span>
          </button>
        </section>

        <template v-else-if="share">
          <section class="rm-card rm-share-status" :class="{ 'is-on': share.running }">
            <div class="rm-share-head">
              <span class="rm-share-ico" :class="{ 'is-on': share.running }">
                <Icon name="lock" :size="18" />
              </span>
              <div class="rm-share-heading">
                <b>本机只读共享</b>
                <p v-if="share.running">
                  其他电脑现在可以通过 SSH 连接这台电脑，只读浏览下面这个文件夹里的文档。
                </p>
                <p v-else>
                  开启后，另一台安装本软件的电脑可以通过 SSH 只读查看你指定的文件夹，不能修改或删除。
                </p>
              </div>
              <span class="rm-status-pill" :class="{ 'is-on': share.running }">
                <i />
                {{ share.running ? '运行中' : '未开启' }}
              </span>
            </div>

            <div v-if="share.error" class="rm-warn rm-warn-block">
              <Icon name="alert" :size="14" />
              <span>{{ share.error }}</span>
            </div>

            <div v-if="share.running" class="rm-share-info">
              <div class="rm-info-row">
                <span class="rm-info-k">连接地址</span>
                <div class="rm-info-v rm-addresses">
                  <button
                    v-for="addr in addressList"
                    :key="addr"
                    class="rm-address-chip"
                    type="button"
                    :title="`点击复制 ${addr}`"
                    @click="copyText(addr, `地址 ${addr}`)"
                  >
                    <span>{{ addr }}</span>
                    <Icon name="copy" :size="11" />
                  </button>
                </div>
              </div>
              <div class="rm-info-row">
                <span class="rm-info-k">用户名</span>
                <div class="rm-info-v rm-inline-value">
                  <code>{{ share.username }}</code>
                  <button class="icon-btn rm-mini-btn" type="button" title="复制用户名" aria-label="复制用户名" @click="copyText(share.username, '用户名')">
                    <Icon name="copy" :size="13" />
                  </button>
                </div>
              </div>
              <div class="rm-info-row">
                <span class="rm-info-k">密码</span>
                <div class="rm-info-v rm-inline-value">
                  <code>{{ showSharePwd ? share.password : '••••••••' }}</code>
                  <button
                    class="icon-btn rm-mini-btn"
                    type="button"
                    :title="showSharePwd ? '隐藏密码' : '显示密码'"
                    :aria-label="showSharePwd ? '隐藏密码' : '显示密码'"
                    @click="showSharePwd = !showSharePwd"
                  >
                    <Icon :name="showSharePwd ? 'lock' : 'eye'" :size="13" />
                  </button>
                  <button class="icon-btn rm-mini-btn" type="button" title="复制密码" aria-label="复制密码" @click="copyText(share.password, '密码')">
                    <Icon name="copy" :size="13" />
                  </button>
                </div>
              </div>
              <div class="rm-info-row">
                <span class="rm-info-k">主机指纹</span>
                <div class="rm-info-v rm-inline-value">
                  <code class="rm-fp">{{ shortFp }}</code>
                  <button
                    v-if="share.fingerprint"
                    class="icon-btn rm-mini-btn"
                    type="button"
                    title="复制主机指纹"
                    aria-label="复制主机指纹"
                    @click="copyText(share.fingerprint, '主机指纹')"
                  >
                    <Icon name="copy" :size="13" />
                  </button>
                </div>
              </div>
              <div class="rm-tip">
                <Icon name="info" :size="13" />
                <span>
                  对方在「远程文档 → 其他电脑」里填写上面的地址、用户名和密码即可连接。如果连不上，请确认两台电脑网络互通，并在 Windows 防火墙中允许 Python 监听端口
                  {{ share.running_port || share.port }} 的入站连接。
                </span>
              </div>
            </div>
            <div v-else class="rm-addresses rm-addresses-off">
              <span class="rm-muted">本机可用地址</span>
              <span v-for="addr in addressList" :key="addr" class="rm-address-chip is-static">{{ addr }}</span>
            </div>
          </section>

          <section class="rm-card rm-share-form">
            <header class="rm-card-head">
              <div>
                <b>共享设置</b>
                <p>选定一个文件夹作为可查看目录；里面的子文件夹也会一并共享，且全部只读。</p>
              </div>
            </header>
            <div class="rm-form-grid">
              <label class="rm-field rm-field-wide">
                <span>共享文件夹（本机绝对路径）</span>
                <input
                  v-model="shareForm.folder"
                  class="field"
                  type="text"
                  placeholder="例如 D:\ShareDocs 或 C:\Users\你\Documents\共享资料"
                  :disabled="shareSaving"
                  autocomplete="off"
                />
              </label>
              <label class="rm-field">
                <span>SSH 端口</span>
                <input
                  v-model.number="shareForm.port"
                  class="field"
                  type="number"
                  min="1024"
                  max="65535"
                  :disabled="shareSaving"
                />
              </label>
              <label class="rm-field">
                <span>用户名</span>
                <input
                  v-model="shareForm.username"
                  class="field"
                  type="text"
                  autocomplete="off"
                  :disabled="shareSaving"
                />
              </label>
              <label class="rm-field rm-field-wide">
                <span>连接密码 <small>至少 4 位；开启时留空会自动生成</small></span>
                <div class="rm-pwd-input">
                  <input
                    v-model="shareForm.password"
                    class="field"
                    :type="showSharePwd ? 'text' : 'password'"
                    placeholder="对方连接时需要输入"
                    autocomplete="new-password"
                    :disabled="shareSaving"
                  />
                  <button
                    class="icon-btn"
                    type="button"
                    :title="showSharePwd ? '隐藏密码' : '显示密码'"
                    :aria-label="showSharePwd ? '隐藏密码' : '显示密码'"
                    @click="showSharePwd = !showSharePwd"
                  >
                    <Icon :name="showSharePwd ? 'lock' : 'eye'" :size="14" />
                  </button>
                </div>
              </label>
            </div>

            <div class="rm-share-actions">
              <template v-if="!share.running">
                <button class="btn primary" type="button" :disabled="shareSaving || shareLoading" @click="submitShare(true)">
                  <Icon name="link" :size="14" />
                  <span>{{ shareSaving ? '正在开启…' : '保存并开启共享' }}</span>
                </button>
              </template>
              <template v-else>
                <button class="btn" type="button" :disabled="shareSaving" @click="submitShare(true)">
                  <Icon name="check" :size="14" />
                  <span>{{ shareSaving ? '保存中…' : '保存并应用' }}</span>
                </button>
                <button class="btn ghost rm-danger" type="button" :disabled="shareSaving" @click="submitShare(false)">
                  停止共享
                </button>
              </template>
              <span class="rm-form-hint">共享期间本软件需要保持运行；关闭软件后共享自动停止，下次打开会自动恢复。</span>
            </div>

            <div class="rm-allowed">
              <span class="rm-allowed-title">允许查看的文档格式</span>
              <span v-for="ext in allowedList" :key="ext" class="rm-ext">{{ ext }}</span>
            </div>
          </section>

          <section class="rm-card rm-readonly-card">
            <b><Icon name="shield" :size="15" />只读保护</b>
            <ul>
              <li>对方只能读取共享文件夹里的文档，无法写入、修改、删除或重命名任何文件。</li>
              <li>只放行白名单内的常见文档、表格和图片格式，其他类型的文件不会出现在目录里。</li>
              <li>路径经过规范化与真实路径校验，禁止用 <code>..</code> 或符号链接跳出共享目录。</li>
            </ul>
          </section>
        </template>
      </template>
    </div>
    </div>

    <!-- ======================================================= 添加 / 编辑电脑弹层 -->
    <div
      v-if="hostSheetOpen"
      class="rm-mask"
      role="dialog"
      aria-modal="true"
      :aria-label="editingHost ? '编辑电脑' : '添加电脑'"
      @click.self="closeHostSheet"
    >
      <div class="rm-sheet">
        <header class="rm-sheet-head">
          <div>
            <b>{{ editingHost ? '编辑电脑' : '添加电脑' }}</b>
            <p>填写对方电脑「远程文档 → 本机共享」里显示的连接信息。</p>
          </div>
          <button class="icon-btn" type="button" aria-label="关闭" @click="closeHostSheet">
            <Icon name="close" :size="15" />
          </button>
        </header>
        <div class="rm-sheet-body">
          <label class="rm-field">
            <span>显示名称 <small>可选，默认「用户名@IP」</small></span>
            <input
              ref="hostNameInput"
              v-model="hostForm.name"
              class="field"
              type="text"
              placeholder="例如：实验室电脑"
              autocomplete="off"
            />
          </label>
          <div class="rm-form-row">
            <label class="rm-field rm-grow">
              <span>IP 地址 / 主机名 <small>支持直接粘贴 IP:端口</small></span>
              <input
                v-model="hostForm.host"
                class="field"
                type="text"
                placeholder="192.168.1.20 或 192.168.1.20:2222"
                autocomplete="off"
              />
            </label>
            <label class="rm-field rm-port">
              <span>端口</span>
              <input v-model.number="hostForm.port" class="field" type="number" min="1" max="65535" />
            </label>
          </div>
          <div class="rm-form-row">
            <label class="rm-field rm-grow">
              <span>用户名</span>
              <input
                v-model="hostForm.username"
                class="field"
                type="text"
                placeholder="对方设置的用户名"
                autocomplete="off"
              />
            </label>
            <label class="rm-field rm-grow">
              <span>密码 <small v-if="editingHost">留空表示不修改</small></span>
              <input
                v-model="hostForm.password"
                class="field"
                type="password"
                :placeholder="editingHost ? '不修改请留空' : '对方设置的连接密码'"
                autocomplete="new-password"
              />
            </label>
          </div>
          <div v-if="hostFormError" class="rm-form-err" role="alert">
            <Icon name="alert" :size="13" />
            <span>{{ hostFormError }}</span>
          </div>
        </div>
        <footer class="rm-sheet-foot">
          <button class="btn ghost" type="button" :disabled="savingHost" @click="closeHostSheet">取消</button>
          <button class="btn primary" type="button" :disabled="savingHost" @click="saveHost">
            <Icon name="check" :size="14" />
            <span>{{ savingHost ? '保存中…' : editingHost ? '保存修改' : '添加并连接' }}</span>
          </button>
        </footer>
      </div>
    </div>

    <!-- ======================================================= 删除确认 -->
    <div
      v-if="confirmDelete"
      class="rm-mask"
      role="alertdialog"
      aria-modal="true"
      aria-label="删除电脑"
      @click.self="confirmDelete = null"
    >
      <div class="rm-sheet narrow">
        <header class="rm-sheet-head">
          <div>
            <b>删除「{{ confirmDelete.name }}」？</b>
            <p>只会移除这台电脑在本机的连接信息，不会影响对方电脑上的任何文件。</p>
          </div>
        </header>
        <footer class="rm-sheet-foot">
          <button class="btn ghost" type="button" :disabled="deletingId === confirmDelete.id" @click="confirmDelete = null">
            取消
          </button>
          <button
            class="btn rm-danger-btn"
            type="button"
            :disabled="deletingId === confirmDelete.id"
            @click="doDeleteHost(confirmDelete)"
          >
            {{ deletingId === confirmDelete.id ? '删除中…' : '删除' }}
          </button>
        </footer>
      </div>
    </div>

    <!-- ======================================================= 一键自检 -->
    <div
      v-if="diagOpen"
      class="rm-mask"
      role="dialog"
      aria-modal="true"
      aria-label="远程连接自检"
      @click.self="diagRunning ? null : (diagOpen = false)"
    >
      <div class="rm-sheet rm-diag">
        <header class="rm-sheet-head">
          <div>
            <b>远程连接自检</b>
            <p>按顺序查后端接口、本机共享、共享目录、端口、局域网地址，再逐台测试已添加电脑的连通性。</p>
          </div>
          <button class="icon-btn" type="button" aria-label="关闭" @click="diagOpen = false">
            <Icon name="close" :size="15" />
          </button>
        </header>
        <div class="rm-sheet-body">
          <div class="rm-diag-sum" :class="`is-${diagSummary.tone}`">
            <Icon
              :name="diagSummary.tone === 'ok' ? 'check' : diagSummary.tone === 'warn' ? 'alert' : diagSummary.tone === 'fail' ? 'alert' : 'info'"
              :size="15"
            />
            <b>{{ diagSummary.text }}</b>
            <span v-if="!diagRunning && diagElapsed">耗时 {{ diagElapsed }} ms</span>
          </div>
          <ul class="rm-diag-list">
            <li v-for="item in diagItems" :key="item.key" :class="`is-${item.state}`">
              <Icon :name="DIAG_ICON[item.state] || 'info'" :size="14" />
              <div class="rm-diag-text">
                <b>{{ item.label }}</b>
                <p>{{ item.detail }}</p>
              </div>
              <button v-if="item.action" class="btn ghost rm-inline-btn" type="button" @click="item.action.run()">
                {{ item.action.label }}
              </button>
            </li>
            <li v-if="diagRunning && !diagItems.length" class="is-info">
              <Icon name="refresh" :size="14" />
              <div class="rm-diag-text"><b>正在检查…</b></div>
            </li>
          </ul>
        </div>
        <footer class="rm-sheet-foot">
          <button class="btn ghost" type="button" :disabled="diagRunning" @click="runDiagnostics">
            <Icon name="refresh" :size="14" />
            <span>{{ diagRunning ? '检查中…' : '重新检查' }}</span>
          </button>
          <button class="btn primary" type="button" :disabled="!diagItems.length" @click="copyDiagReport">
            <Icon name="copy" :size="14" />
            <span>复制结果</span>
          </button>
        </footer>
      </div>
    </div>
  </div>
</template>

<style scoped>
.remote-view {
  --label-2: #525255;
  --label-3: #666669;
  overflow: hidden;
}

/* 用容器查询而不是视口媒体查询：打开右侧文档查看分栏或收起助手后，
   页面宽度变化时页头、分页控件与卡片自动跟着收紧 / 展开。
   容器放在 remote-shell 上（不含弹层），避免布局包含影响 fixed 遮罩的定位基准。 */
.remote-shell {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  container-type: inline-size;
  container-name: remote;
}

/* ---------------------------------------------------------------- 页头
   网格布局：小字眉 + 大标题在左，分页控件靠右上，说明文字单独占满整行，
   这样主区变窄时说明也不会被右侧控件挤成 awkward 的折行。 */
.remote-view .page-head {
  flex: none;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  grid-template-areas:
    "eyebrow actions"
    "title   actions"
    "sub     sub";
  align-items: start;
  column-gap: 24px;
  padding-top: clamp(20px, 3.4vh, 28px);
  padding-bottom: 20px;
}

.remote-view .page-title {
  display: contents;
}

.remote-view .page-head .eyebrow {
  grid-area: eyebrow;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.06em;
  line-height: 1.4;
  color: var(--label-2);
}

.remote-view .page-head h1 {
  grid-area: title;
  margin: 4px 0 0;
  font-size: 30px;
  line-height: 1.14;
  font-weight: 700;
  letter-spacing: -0.022em;
  color: var(--label);
}

.remote-view .page-head p {
  grid-area: sub;
  margin: 8px 0 0;
  max-width: 640px;
  font-size: 14px;
  line-height: 1.55;
  color: var(--label-2);
}

.remote-view .page-head .topbar-actions {
  grid-area: actions;
  align-self: end;
  margin-left: 0;
  padding-bottom: 1px;
}

/* ---------------------------------------------------------------- 分页控件
   两枚分页等宽 + 绝对定位滑块，切换时白底药丸平滑滑过去（纯 CSS 过渡）。 */
.rm-tabs {
  --rm-tab-w: 102px;
  position: relative;
  display: inline-flex;
  padding: 3px;
  gap: 0;
  border-radius: 999px;
  background: rgba(118, 118, 128, 0.12);
}

.rm-tabs-thumb {
  position: absolute;
  top: 3px;
  left: 3px;
  width: var(--rm-tab-w);
  height: 30px;
  border-radius: 999px;
  background: #fff;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.14), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  transition: transform var(--dur-move) var(--ease-move);
  will-change: transform;
  pointer-events: none;
}

.rm-tabs-thumb.is-right {
  transform: translateX(100%);
}

.rm-tabs button {
  position: relative;
  z-index: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: var(--rm-tab-w);
  height: 30px;
  padding: 0;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--label-2);
  font-size: 13px;
  font-weight: 500;
  letter-spacing: 0.01em;
  white-space: nowrap;
  transition: color var(--dur-micro) var(--ease-emphasis);
}

.rm-tabs button:hover {
  color: var(--label);
}

.rm-tabs button.is-on {
  background: transparent;
  color: var(--label);
  font-weight: 600;
  box-shadow: none;
}

/* ---------------------------------------------------------------- 卡片 / 通用 */
.rm-card {
  flex: none;
  min-width: 0;
  padding: 20px 22px;
  border-radius: var(--radius-shell);
  background: var(--card-white);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03), 0 10px 28px rgba(0, 0, 0, 0.045);
}

.remote-page {
  gap: 16px;
  /* 底部不留白：最下方那张卡贴到主区底边，跟左侧栏、右侧助手两张白卡的底边齐平 */
  padding-bottom: 0;
}

/* 单卡状态（读取中 / 出错）也撑到底边，文案在卡内垂直居中 */
.remote-page > .rm-state {
  flex: 1 0 auto;
  justify-content: center;
}

/* 本机共享页签最下方的只读保护卡同样吃满剩余高度 */
.remote-page > .rm-readonly-card {
  flex: 1 0 auto;
}

.rm-section {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.rm-section-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.rm-section-head > div:first-child {
  min-width: 0;
}

.rm-section-head > div:first-child > b {
  display: block;
  font-size: 19px;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: var(--label);
}

.rm-section-head > div:first-child > span {
  display: block;
  margin-top: 3px;
  font-size: 13px;
  color: var(--label-2);
}

.rm-section-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.rm-warn {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  padding: 9px 12px;
  border-radius: 10px;
  background: rgba(255, 149, 0, 0.11);
  color: #8a5200;
  font-size: 12px;
  line-height: 1.55;
}

.rm-warn svg {
  flex: none;
  margin-top: 2px;
}

.rm-warn-block {
  align-items: center;
}

.rm-warn-block span {
  flex: 1;
  min-width: 0;
}

.rm-inline-btn {
  height: 26px;
  padding: 0 10px;
  font-size: 12px;
}

.rm-spin {
  animation: rm-rotate 0.9s linear infinite;
}

@keyframes rm-rotate {
  to {
    transform: rotate(360deg);
  }
}

.rm-mini-btn {
  flex: none;
  width: 26px;
  height: 26px;
  border-radius: 7px;
}

/* ---------------------------------------------------------------- 空态引导
   空态卡片吃满剩余高度，内容在卡片内垂直居中：页面不再头重脚轻、底部大片留白。 */
.rm-empty {
  /* flex-shrink 必须为 0：内容比剩余高度高时让卡片随内容撑开、由内容区滚动，
     而不是把卡片压扁成居中溢出（顶部会被裁掉又滚不上去）。 */
  flex: 1 0 auto;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 420px;
  padding: 48px 40px;
  text-align: center;
  animation: rm-rise 320ms var(--ease-move) both;
}

@keyframes rm-rise {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
}

.rm-empty-ico {
  display: grid;
  place-items: center;
  width: 64px;
  height: 64px;
  margin-bottom: 20px;
  border-radius: 18px;
  background: linear-gradient(180deg, #edf5ff 0%, #dcebff 100%);
  color: var(--system-blue);
  box-shadow: inset 0 0 0 1px rgba(0, 113, 227, 0.08);
}

.rm-empty-ico svg {
  width: 30px;
  height: 30px;
}

.rm-empty h2 {
  margin: 0;
  font-size: 21px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.012em;
  color: var(--label);
}

.rm-empty > p {
  max-width: 560px;
  margin: 8px 0 0;
  font-size: 14px;
  line-height: 1.6;
  color: var(--label-2);
  text-wrap: balance;
}

.rm-steps {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  width: 100%;
  max-width: 760px;
  margin: 30px 0 28px;
  text-align: left;
}

.rm-step {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 16px;
  border-radius: 14px;
  background: var(--apple-grey);
  border: 1px solid rgba(0, 0, 0, 0.025);
}

.rm-step > i {
  flex: none;
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  margin-top: 0;
  border-radius: 50%;
  background: #fff;
  color: var(--system-blue);
  font-size: 12px;
  font-style: normal;
  font-weight: 700;
  line-height: 1;
  box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.05), 0 1px 2px rgba(0, 0, 0, 0.05);
}

.rm-step b {
  display: block;
  font-size: 14px;
  line-height: 20px;
  font-weight: 600;
  letter-spacing: -0.005em;
  color: var(--label);
}

.rm-step span {
  display: block;
  margin-top: 4px;
  font-size: 13px;
  line-height: 1.55;
  color: var(--label-2);
}

/* 主行动按钮：比普通工具按钮更高更亮，一眼落在它身上 */
.rm-empty .rm-empty-cta.btn.primary {
  height: 44px;
  padding: 0 22px;
  gap: 6px;
  font-size: 15px;
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), 0 8px 20px rgba(0, 113, 227, 0.24);
}

/* ---------------------------------------------------------------- 电脑卡片 */
.rm-hosts {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 12px;
}

.rm-host {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
  padding: 16px 16px 12px;
  border: 1.5px solid transparent;
  border-radius: 16px;
  background: var(--card-white);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03), 0 10px 28px rgba(0, 0, 0, 0.045);
  cursor: pointer;
  transition: transform var(--dur-base) var(--ease-emphasis),
    border-color var(--dur-base) var(--ease-emphasis), box-shadow var(--dur-base) var(--ease-emphasis);
}

.rm-host:hover {
  transform: translateY(-1px);
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.07);
}

.rm-host.is-active {
  border-color: var(--system-blue);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.1);
}

.rm-host-main {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  text-align: left;
}

.rm-host-ico {
  flex: none;
  display: grid;
  place-items: center;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: var(--apple-grey);
  color: var(--label-2);
  transition: background-color var(--dur-base) var(--ease-emphasis),
    color var(--dur-base) var(--ease-emphasis);
}

.rm-host-ico.is-small {
  width: 28px;
  height: 28px;
  border-radius: 9px;
}

.rm-host.is-active .rm-host-ico {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.rm-host-title {
  flex: 1;
  min-width: 0;
}

.rm-host-title b {
  display: block;
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-host-title small {
  display: block;
  margin-top: 2px;
  font-size: 12px;
  color: var(--label-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-host-current {
  flex: none;
  display: grid;
  place-items: center;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--system-blue);
  color: #fff;
}

.rm-host-status {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 16px;
  font-size: 11px;
  line-height: 1.4;
  color: var(--label-3);
}

.rm-host-status i {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #b9b9be;
}

.rm-host-status.is-ok {
  color: #1b7f45;
}

.rm-host-status.is-ok i {
  background: #34c759;
}

.rm-host-status.is-fail {
  color: #b3261e;
}

.rm-host-status.is-fail i {
  background: #ff3b30;
}

.rm-host-status.is-testing {
  color: #8a5200;
}

.rm-host-status.is-testing i {
  background: #ff9500;
}

.rm-host-status span {
  min-width: 0;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.rm-host-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  margin-top: auto;
  padding-top: 6px;
  border-top: 1px solid var(--line);
}

.rm-host-spacer {
  flex: 1;
}

.rm-link-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 7px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--system-blue);
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.rm-link-btn:hover:not(:disabled) {
  background: rgba(0, 113, 227, 0.08);
}

.rm-link-btn:disabled {
  opacity: 0.55;
  cursor: default;
}

.rm-host-skeleton {
  cursor: default;
  gap: 10px;
  padding: 16px 14px;
}

.rm-host-skeleton i {
  display: block;
  height: 12px;
  border-radius: 6px;
  background: linear-gradient(90deg, #f1f1f4 25%, #e7e7ec 37%, #f1f1f4 63%);
  background-size: 400% 100%;
  animation: rm-shimmer 1.3s ease infinite;
}

.rm-host-skeleton i:nth-child(1) {
  width: 55%;
  height: 16px;
}

.rm-host-skeleton i:nth-child(2) {
  width: 82%;
}

.rm-host-skeleton i:nth-child(3) {
  width: 40%;
}

@keyframes rm-shimmer {
  0% {
    background-position: 100% 0;
  }
  100% {
    background-position: -100% 0;
  }
}

/* ---------------------------------------------------------------- 文件夹浏览器
   浏览器卡片是「其他电脑」列表态的主体：内容装得下时自己向下撑开吃满剩余高度，
   把下方的提示卡一起推到主区底边；内容装不下时保持原高、由页面滚动（不压缩卡片）。 */
.rm-browser {
  flex: 1 0 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 0;
  overflow: hidden;
}

.rm-browser-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 13px 16px;
  border-bottom: 1px solid var(--sep);
}

.rm-browser-title {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 9px;
}

.rm-browser-title > div {
  min-width: 0;
}

.rm-browser-title b {
  display: block;
  font-size: 13.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-browser-title small {
  display: block;
  margin-top: 1px;
  font-size: 11px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-browser-actions {
  flex: none;
  display: flex;
  align-items: center;
  gap: 4px;
}

.rm-search {
  position: relative;
  display: flex;
  align-items: center;
}

.rm-search svg {
  position: absolute;
  left: 9px;
  color: var(--label-3);
  pointer-events: none;
}

.rm-search input {
  width: 158px;
  height: 30px;
  padding: 0 10px 0 27px;
  border: 1px solid transparent;
  border-radius: 9px;
  background: var(--apple-grey);
  font-size: 12px;
  color: var(--label);
  outline: none;
  transition: background-color var(--dur-base) var(--ease-emphasis),
    border-color var(--dur-base) var(--ease-emphasis), box-shadow var(--dur-base) var(--ease-emphasis);
}

.rm-search input:focus {
  background: #fff;
  border-color: rgba(0, 113, 227, 0.45);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}

.rm-search input::placeholder {
  color: var(--label-3);
}

.rm-crumbs {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 16px;
  border-bottom: 1px solid var(--line);
  background: rgba(0, 0, 0, 0.016);
}

.rm-crumb-back {
  flex: none;
  height: 24px;
  padding: 0 8px;
  border: 0;
  border-radius: 7px;
  background: rgba(0, 0, 0, 0.05);
  color: var(--label-2);
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
  transition: background-color var(--dur-micro) var(--ease-emphasis), color var(--dur-micro) var(--ease-emphasis);
}

.rm-crumb-back:hover {
  background: rgba(0, 0, 0, 0.08);
  color: var(--label);
}

.rm-crumb-path {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 2px;
  overflow: hidden;
  white-space: nowrap;
}

.rm-crumb-sep {
  flex: none;
  color: #b4b4b8;
  font-size: 11px;
}

.rm-crumb {
  flex: 0 1 auto;
  min-width: 0;
  max-width: 160px;
  height: 24px;
  padding: 0 5px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--label-2);
  font-size: 11.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  transition: background-color var(--dur-micro) var(--ease-emphasis), color var(--dur-micro) var(--ease-emphasis);
}

.rm-crumb:hover:not(:disabled) {
  background: rgba(0, 0, 0, 0.05);
  color: var(--label);
}

.rm-crumb.is-current {
  flex: 0 1 auto;
  color: var(--label);
  font-weight: 500;
  cursor: default;
  opacity: 1;
}

.rm-readonly-pill {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 8px;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.09);
  color: #235684;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
}

.rm-table {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow-y: auto;
}

.rm-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 84px 118px 76px;
  align-items: center;
  gap: 10px;
  height: 46px;
  padding: 0 16px;
  border-top: 1px solid var(--line);
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.rm-row.rm-head {
  height: 30px;
  border-top: 0;
  background: rgba(0, 0, 0, 0.018);
  font-size: 11px;
  font-weight: 500;
  color: var(--label-3);
}

.rm-row:not(.rm-head):hover {
  background: rgba(0, 0, 0, 0.022);
}

.rm-row.is-viewing {
  background: rgba(0, 113, 227, 0.055);
  box-shadow: inset 3px 0 0 var(--system-blue);
}

.rm-c2,
.rm-c3 {
  min-width: 0;
  font-size: 11.5px;
  color: var(--label-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-c2 {
  font-variant-numeric: tabular-nums;
}

.rm-c4 {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 2px;
}

.rm-name {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  text-align: left;
}

.rm-name-btn {
  cursor: pointer;
  color: var(--label);
}

.rm-fname {
  min-width: 0;
  font-size: 13px;
  font-weight: 450;
  color: var(--label);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  transition: color var(--dur-micro) var(--ease-emphasis);
}

.rm-name-btn:hover .rm-fname {
  color: var(--system-blue);
}

.rm-row.is-viewing .rm-fname {
  font-weight: 500;
  color: #0a4f9e;
}

.rm-type {
  flex: none;
  display: inline-grid;
  place-items: center;
  width: 36px;
  height: 22px;
  border-radius: 6px;
  background: var(--apple-grey);
  color: var(--label-2);
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.03em;
}

.rm-type.is-folder {
  background: rgba(0, 113, 227, 0.09);
  color: var(--system-blue);
}

.rm-type.t-pdf {
  background: rgba(255, 59, 48, 0.1);
  color: #b3261e;
}

.rm-type.t-word {
  background: rgba(0, 113, 227, 0.1);
  color: #0a5db8;
}

.rm-type.t-sheet {
  background: rgba(52, 199, 89, 0.13);
  color: #1b7f45;
}

.rm-type.t-text {
  background: rgba(88, 86, 214, 0.1);
  color: #4c4ab8;
}

.rm-type.t-image {
  background: rgba(255, 149, 0, 0.12);
  color: #965800;
}

.rm-row-btn {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  color: var(--label-2);
}

.rm-row-btn.is-active {
  background: rgba(0, 113, 227, 0.1);
  color: var(--system-blue);
}

.rm-copy-btn:hover:not(:disabled) {
  background: rgba(52, 199, 89, 0.12);
  color: #1b7f45;
}

.rm-copy-btn.is-done {
  background: rgba(52, 199, 89, 0.14);
  color: #1b7f45;
}

.rm-copy-btn:disabled {
  opacity: 0.45;
}

.rm-skeleton .rm-row {
  border-top: 0;
}

.rm-sk {
  display: inline-block;
  height: 10px;
  border-radius: 5px;
  background: linear-gradient(90deg, #f1f1f4 25%, #e7e7ec 37%, #f1f1f4 63%);
  background-size: 400% 100%;
  animation: rm-shimmer 1.3s ease infinite;
}

.rm-sk-tag {
  flex: none;
  width: 36px;
  height: 22px;
  border-radius: 6px;
}

.rm-sk-name {
  max-width: 150px;
}

.rm-sk-sm {
  width: 48px;
}

.rm-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 36px 18px;
  text-align: center;
}

.rm-state-ico {
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  margin-bottom: 4px;
  border-radius: 50%;
  background: var(--apple-grey);
  color: var(--label-2);
}

.rm-state-ico.is-err {
  background: rgba(255, 59, 48, 0.1);
  color: #b3261e;
}

.rm-state b {
  font-size: 14px;
  font-weight: 600;
  color: var(--label);
}

.rm-state p {
  max-width: 390px;
  margin: 0 0 10px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--label-2);
}

.rm-browser-foot {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 9px 16px;
  border-top: 1px solid var(--sep);
  font-size: 11px;
  color: var(--label-3);
}

.rm-hint-card {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 13px 16px;
  color: var(--label-2);
}

.rm-hint-card > svg {
  flex: none;
  margin-top: 2px;
  color: var(--system-blue);
}

.rm-hint-card b {
  display: block;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--label);
}

.rm-hint-card p {
  margin: 3px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--label-2);
}

/* ---------------------------------------------------------------- 本机共享 */
.rm-share-status {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rm-share-head {
  display: flex;
  align-items: flex-start;
  gap: 11px;
}

.rm-share-ico {
  flex: none;
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  border-radius: 12px;
  background: var(--apple-grey);
  color: var(--label-2);
}

.rm-share-ico.is-on {
  background: rgba(52, 199, 89, 0.14);
  color: #1b7f45;
}

.rm-share-heading {
  flex: 1;
  min-width: 0;
}

.rm-share-heading b {
  display: block;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.012em;
  color: var(--label);
}

.rm-share-heading p {
  margin: 4px 0 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--label-2);
}

.rm-status-pill {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  background: var(--apple-grey);
  color: var(--label-2);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
}

.rm-status-pill i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #a8a8ad;
}

.rm-status-pill.is-on {
  background: rgba(52, 199, 89, 0.14);
  color: #1b7f45;
}

.rm-status-pill.is-on i {
  background: #34c759;
}

.rm-share-info {
  display: flex;
  flex-direction: column;
  gap: 9px;
  padding-top: 13px;
  border-top: 1px solid var(--sep);
}

.rm-info-row {
  display: grid;
  grid-template-columns: 76px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  min-height: 26px;
}

.rm-info-k {
  font-size: 12px;
  color: var(--label-3);
}

.rm-info-v {
  min-width: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12.5px;
  color: var(--label);
}

.rm-info-v code {
  display: inline-block;
  max-width: 100%;
  padding: 3px 8px;
  border-radius: 7px;
  background: var(--fill);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  color: var(--label);
  overflow-wrap: anywhere;
  user-select: text;
  -webkit-user-select: text;
}

.rm-addresses {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.rm-address-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 9px;
  border: 0;
  border-radius: 8px;
  background: rgba(0, 113, 227, 0.08);
  color: #0a5db8;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  cursor: pointer;
  transition: background-color var(--dur-micro) var(--ease-emphasis);
}

.rm-address-chip:hover:not(.is-static) {
  background: rgba(0, 113, 227, 0.15);
}

.rm-address-chip.is-static {
  background: var(--fill);
  color: var(--label-2);
  cursor: default;
  font-family: inherit;
}

.rm-addresses-off {
  align-items: center;
  padding-top: 11px;
  border-top: 1px solid var(--sep);
}

.rm-muted {
  font-size: 12px;
  color: var(--label-3);
}

.rm-tip {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin-top: 2px;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--fill);
  color: var(--label-2);
  font-size: 11.5px;
  line-height: 1.55;
}

.rm-tip svg {
  flex: none;
  margin-top: 2px;
  color: var(--label-3);
}

.rm-card-head b {
  display: block;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.012em;
  color: var(--label);
}

.rm-card-head p {
  margin: 4px 0 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--label-2);
}

.rm-form-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px 14px;
  margin-top: 14px;
}

.rm-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}

.rm-field-wide {
  grid-column: 1 / -1;
}

.rm-field > span {
  display: block;
  font-size: 12px;
  font-weight: 600;
  color: var(--label-2);
}

.rm-field > span small {
  margin-left: 4px;
  font-size: 11px;
  font-weight: 400;
  color: var(--label-3);
}

.rm-field .field {
  width: 100%;
  min-width: 0;
}

.rm-pwd-input {
  position: relative;
  display: flex;
  align-items: center;
}

.rm-pwd-input .field {
  padding-right: 36px;
}

.rm-pwd-input .icon-btn {
  position: absolute;
  right: 3px;
  top: 3px;
  width: 30px;
  height: 30px;
}

.rm-share-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 16px;
}

.rm-form-hint {
  flex: 1 1 220px;
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--label-3);
}

.rm-danger {
  color: #c4322b;
}

.rm-danger:hover:not(:disabled) {
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
}

.rm-allowed {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}

.rm-allowed-title {
  margin-right: 3px;
  font-size: 11.5px;
  color: var(--label-3);
}

.rm-ext {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 6px;
  border-radius: 6px;
  background: var(--fill);
  color: var(--label-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
}

.rm-readonly-card {
  padding: 15px 18px;
}

.rm-readonly-card > b {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--label);
}

.rm-readonly-card > b svg {
  color: #1b7f45;
}

.rm-readonly-card ul {
  margin: 8px 0 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--label-2);
}

.rm-readonly-card code {
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--fill);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
}

/* ---------------------------------------------------------------- 弹层 */
.rm-mask {
  position: fixed;
  inset: 0;
  z-index: 80;
  display: grid;
  place-items: center;
  padding: 20px;
  background: rgba(0, 0, 0, 0.22);
  backdrop-filter: blur(10px);
  animation: rm-fade 200ms var(--ease-emphasis);
}

@keyframes rm-fade {
  from {
    opacity: 0;
  }
}

.rm-sheet {
  width: 440px;
  max-width: 100%;
  max-height: calc(100vh - 48px);
  overflow-y: auto;
  padding: 24px 24px 20px;
  border-radius: 20px;
  background: #fff;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.22), 0 0 0 0.5px rgba(0, 0, 0, 0.06);
  animation: rm-sheet-in 320ms var(--ease-move) backwards;
}

.rm-sheet.narrow {
  width: 400px;
}

@keyframes rm-sheet-in {
  from {
    opacity: 0;
    transform: translateY(10px) scale(0.98);
  }
}

.rm-sheet-head {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 18px;
}

.rm-sheet-head > div {
  flex: 1;
  min-width: 0;
}

.rm-sheet-head b {
  display: block;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--label);
}

.rm-sheet-head p {
  margin: 4px 0 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--label-2);
}

.rm-sheet-head .icon-btn {
  flex: none;
  margin: -3px -5px 0 0;
}

.rm-sheet-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.rm-sheet .field {
  height: 38px;
}

.rm-form-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}

.rm-grow {
  flex: 1 1 0;
}

.rm-port {
  flex: 0 0 100px;
}

.rm-form-err {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 9px;
  background: rgba(255, 59, 48, 0.08);
  color: #b3261e;
  font-size: 12px;
  line-height: 1.5;
}

.rm-form-err svg {
  flex: none;
  margin-top: 2px;
}

.rm-sheet-foot {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 22px;
}

.rm-sheet-foot .btn {
  height: 38px;
  padding: 0 18px;
  font-size: 14px;
  font-weight: 500;
}

.rm-danger-btn {
  background: #ff3b30;
  color: #fff;
}

.rm-danger-btn:hover:not(:disabled) {
  background: #e12d24;
  color: #fff;
}

/* ---------------------------------------------------------------- 容器宽度自适应
   基于主区实际宽度（不是视口）：收起 AI 助手时自动展开，打开查看分栏时自动收紧。 */
@container remote (max-width: 760px) {
  /* 主区约 650px（助手展开）时：步骤改单列，并整体收紧纵向节奏，
     让「图标 → 标题 → 说明 → 三步 → 按钮」在一屏内完整露出、卡片仍吃满剩余高度。 */
  .rm-empty {
    padding: 26px 32px;
  }

  .rm-empty-ico {
    width: 56px;
    height: 56px;
    margin-bottom: 16px;
    border-radius: 16px;
  }

  .rm-empty-ico svg {
    width: 26px;
    height: 26px;
  }

  .rm-empty h2 {
    font-size: 20px;
  }

  .rm-steps {
    grid-template-columns: 1fr;
    max-width: 480px;
    margin: 16px 0;
  }

  .rm-step {
    padding: 14px;
  }

  .rm-hosts {
    grid-template-columns: 1fr;
  }

  .rm-empty .rm-empty-cta.btn.primary {
    height: 42px;
  }
}

@container remote (max-width: 600px) {
  .rm-card {
    padding: 14px 14px;
  }

  .rm-browser {
    padding: 0;
  }

  .rm-empty {
    min-height: 360px;
    padding: 28px 18px 24px;
  }

  .rm-empty-ico {
    width: 56px;
    height: 56px;
    margin-bottom: 16px;
    border-radius: 16px;
  }

  .rm-empty-ico svg {
    width: 26px;
    height: 26px;
  }

  .rm-empty h2 {
    font-size: 19px;
  }

  .rm-empty > p {
    font-size: 13px;
  }

  .rm-empty .rm-empty-cta.btn.primary {
    height: 42px;
    font-size: 14px;
  }

  .rm-steps {
    gap: 8px;
    margin: 20px 0;
  }

  .rm-step {
    gap: 9px;
    padding: 12px;
    border-radius: 12px;
  }

  .rm-step > i {
    width: 20px;
    height: 20px;
    font-size: 11px;
  }

  .rm-step b {
    font-size: 13px;
    line-height: 18px;
  }

  .rm-step span {
    font-size: 12px;
  }

  .rm-section-head > div:first-child > b {
    font-size: 17px;
  }

  .rm-section-actions .btn.rm-icon-action span {
    display: none;
  }

  .rm-section-actions .btn.rm-icon-action {
    width: 34px;
    height: 34px;
    padding: 0;
    gap: 0;
  }

  .rm-browser-head {
    flex-wrap: wrap;
    padding: 11px 12px 10px;
    gap: 8px;
  }

  .rm-browser-actions {
    width: 100%;
  }

  .rm-search {
    flex: 1;
  }

  .rm-search input {
    width: 100%;
  }

  .rm-crumbs {
    flex-wrap: wrap;
    padding: 7px 12px;
    gap: 6px;
  }

  .rm-row {
    grid-template-columns: minmax(0, 1fr) 62px 62px;
    gap: 6px;
    padding: 0 12px;
    height: 44px;
  }

  .rm-row .rm-c3 {
    display: none;
  }

  .rm-fname {
    font-size: 12.5px;
  }

  .rm-browser-foot {
    padding: 8px 12px;
    gap: 4px;
  }

  .rm-share-head {
    flex-wrap: wrap;
  }

  .rm-status-pill {
    margin-left: 51px;
  }

  .rm-info-row {
    grid-template-columns: 1fr;
    gap: 4px;
    align-items: start;
  }

  .rm-form-grid {
    grid-template-columns: 1fr;
  }

  .rm-form-row {
    flex-direction: column;
  }

  .rm-port {
    flex: 1 1 auto;
    width: 100%;
  }

  .rm-share-actions .btn {
    flex: 1 1 auto;
  }
}

@container remote (max-width: 520px) {
  .remote-view .page-head {
    grid-template-columns: minmax(0, 1fr);
    grid-template-areas:
      "eyebrow"
      "title"
      "actions"
      "sub";
    row-gap: 10px;
  }

  .remote-view .page-head .topbar-actions {
    align-self: start;
    justify-self: start;
    padding-bottom: 0;
  }

  .remote-view .page-head h1 {
    font-size: 24px;
  }

  .rm-tabs {
    --rm-tab-w: 96px;
  }

  .rm-tabs button {
    font-size: 12.5px;
  }
}

/* 与全局内容区留白对齐：≤1500 宽时内容区左右 24，页头同步到 24 */
@media (max-width: 1500px) {
  .remote-view .page-head {
    padding-left: 24px;
    padding-right: 24px;
  }
}

/* ---------------------------------------------------------------- 一键自检 */
/* 页头上的自检按钮：和分段控件同高，排在它左边，视觉上属于「操作」而不是「分页」 */
.rm-diag-btn {
  height: 34px;
  padding: 0 12px;
  font-size: 13px;
  gap: 6px;
}

.rm-sheet.rm-diag {
  width: min(560px, calc(100vw - 48px));
}

.rm-diag-sum {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 11px;
  background: var(--fill-2, rgba(120, 120, 128, 0.08));
  color: var(--text-2, #4a4a4f);
  font-size: 12.5px;
}

.rm-diag-sum b {
  font-size: 13px;
  font-weight: 600;
}

.rm-diag-sum span {
  margin-left: auto;
  font-size: 11.5px;
  opacity: 0.6;
}

.rm-diag-sum.is-ok {
  background: rgba(52, 199, 89, 0.12);
  color: #146c2e;
}

.rm-diag-sum.is-warn {
  background: rgba(255, 149, 0, 0.12);
  color: #8a5200;
}

.rm-diag-sum.is-fail {
  background: rgba(255, 59, 48, 0.1);
  color: #b3261e;
}

.rm-diag-list {
  list-style: none;
  margin: 12px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.rm-diag-list li {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 9px 10px;
  border-radius: 10px;
  color: var(--text-2, #4a4a4f);
}

.rm-diag-list li > svg {
  flex: 0 0 auto;
  margin-top: 1px;
}

.rm-diag-text {
  flex: 1;
  min-width: 0;
}

.rm-diag-text b {
  display: block;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-1, #1c1c1e);
}

.rm-diag-text p {
  margin: 3px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-2, #5f5f66);
  word-break: break-word;
}

.rm-diag-list li.is-ok > svg {
  color: #248a3d;
}

.rm-diag-list li.is-warn > svg {
  color: #c26a00;
}

.rm-diag-list li.is-fail > svg {
  color: #d1372c;
}

.rm-diag-list li.is-info > svg {
  color: var(--text-3, #8e8e93);
}

.rm-diag-list li.is-fail {
  background: rgba(255, 59, 48, 0.05);
}

.rm-diag-list li .rm-inline-btn {
  flex: 0 0 auto;
  align-self: center;
}

@media (prefers-reduced-motion: reduce) {
  .rm-spin,
  .rm-host-skeleton i,
  .rm-sk {
    animation: none;
  }

  .rm-mask,
  .rm-sheet,
  .rm-empty {
    animation: none;
  }

  .rm-tabs-thumb {
    transition: none;
  }

  .rm-host:hover {
    transform: none;
  }
}
</style>