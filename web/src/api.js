/**
 * 与 api.py 通讯的唯一出口。
 * 所有接口都返回 JSON；失败时抛 ApiError，页面统一用 err.message 展示。
 */

const BASE = '/api'

export class ApiError extends Error {
  constructor(message, status) {
    super(message)
    this.status = status
  }
}

let token = localStorage.getItem('myrag_token') || ''

export function setToken(value) {
  token = value || ''
  if (token) localStorage.setItem('myrag_token', token)
  else localStorage.removeItem('myrag_token')
}

async function request(path, { method = 'GET', body, headers = {}, raw = false, _retried = false } = {}) {
  const init = { method, headers: { ...headers } }
  if (token) init.headers.Authorization = `Bearer ${token}`
  if (body !== undefined) {
    if (raw) {
      init.body = body
    } else {
      init.headers['Content-Type'] = 'application/json'
      init.body = JSON.stringify(body)
    }
  }

  let res
  try {
    res = await fetch(BASE + path, init)
  } catch (err) {
    throw new ApiError('连不上后端：确认 python api.py 已启动（默认 8600 端口）', 0)
  }

  /* 429 不直接摔给页面：首屏会并发拉好几个接口，一个被限流就整块数据缺失，
     看起来像「页面没内容」。按 Retry-After 等一小会儿自动重试一次，
     还不行再抛 —— 让「偶发」尽量在请求层被吸收掉。 */
  if (res.status === 429 && !_retried) {
    const wait = Math.min(Math.max(Number(res.headers.get('Retry-After') || 1), 0.5), 3) * 1000
    await new Promise((resolve) => setTimeout(resolve, wait))
    return request(path, { method, body, headers, raw, _retried: true })
  }

  const text = await res.text()
  let data = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = { raw: text }
  }

  if (!res.ok) {
    const detail = (data && (data.error || data.message)) || `请求失败（${res.status}）`
    throw new ApiError(detail, res.status)
  }
  return data
}

export const api = {
  /** 通用出口：新页面直接用 get/post，不必每个接口都来这儿登记一遍 */
  get: (path) => request(path),
  post: (path, body = {}) => request(path, { method: 'POST', body }),
  del: (path) => request(path, { method: 'DELETE' }),
  health: () => request('/health'),
  knowledgeBases: () => request('/knowledge_bases'),
  activateKb: (id) => request(`/knowledge_bases/${id}/activate`, { method: 'POST', body: {} }),
  createKb: (name) => request('/knowledge_bases', { method: 'POST', body: { name } }),
  renameKb: (id, name) =>
    request(`/knowledge_bases/${encodeURIComponent(id)}/rename`, { method: 'POST', body: { name } }),
  deleteKb: (id) =>
    request(`/knowledge_bases/${encodeURIComponent(id)}?confirm=1`, { method: 'DELETE' }),
  documents: () => request('/documents'),
  stats: (days = 7) => request(`/stats?days=${days}`),
  graph: () => request('/graph'),
  ops: () => request('/ops'),
  settings: () => request('/settings'),
  saveSettings: (body) => request('/settings', { method: 'POST', body }),
  profile: () => request('/profile'),
  saveAvatar: (image) => request('/profile/avatar', { method: 'POST', body: { image } }),
  clearAvatar: () => request('/profile/avatar', { method: 'DELETE' }),
  models: () => request('/models'),
  saveModel: (body) => request('/models/save', { method: 'POST', body }),
  deleteModel: (id) => request('/models/delete', { method: 'POST', body: { id } }),
  activateModel: (id) => request('/models/activate', { method: 'POST', body: { id } }),
  checkModel: (id) => request('/models/check', { method: 'POST', body: id ? { id } : {} }),
  systemLogs: ({ log = 'app', level = '', keyword = '', limit = 200 } = {}) => {
    const params = new URLSearchParams({ log, limit: String(limit) })
    if (level) params.set('level', level)
    if (keyword) params.set('q', keyword)
    return request(`/system_logs?${params.toString()}`)
  },
  fingerprint: () => request('/index/fingerprint'),
  deleteDoc: (id) => request(`/documents/${id}`, { method: 'DELETE' }),
  query: (question, extra = {}) =>
    request('/query', { method: 'POST', body: { question, ...extra } }),
  search: (question, extra = {}) =>
    request('/search', { method: 'POST', body: { question, ...extra } }),
  rebuild: (full = false) => request('/rebuild', { method: 'POST', body: { full } }),

  /** 上传走 multipart，浏览器自己带 boundary */
  async upload(file) {
    const form = new FormData()
    form.append('file', file)
    const res = await fetch(BASE + '/upload', {
      method: 'POST',
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      body: form,
    })
    const text = await res.text()
    const data = text ? JSON.parse(text) : null
    if (!res.ok) throw new ApiError((data && (data.error || data.message)) || '上传失败', res.status)
    return data
  },

  /**
   * 批量上传：一次请求带多个文件。
   * 后端不会同步解析，直接返回 job，进度去任务条里看 —— 几十个文件
   * 逐个 await 会让浏览器排满连接，而用户其实只想「丢进去就好」。
   */
  async uploadBatch(files) {
    const form = new FormData()
    for (const file of files) form.append('files', file)
    const res = await fetch(BASE + '/upload/batch', {
      method: 'POST',
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      body: form,
    })
    const text = await res.text()
    const data = text ? JSON.parse(text) : null
    if (!res.ok) throw new ApiError((data && (data.error || data.message)) || '批量上传失败', res.status)
    return data
  },

  /** 后台任务列表。scope=ingest 只取入库类，不混「生成摘要」这类小活 */
  jobs: (scope = '') => request(`/jobs${scope ? `?scope=${encodeURIComponent(scope)}` : ''}`),
  retryJob: (id) => request(`/jobs/${id}/retry`, { method: 'POST' }),
  resolveJob: (id, note = '') =>
    request(`/jobs/${id}/resolve`, { method: 'POST', body: { note } }),

  /**
   * 下载文档原始文件。
   * 不能用 <a href> 直接指过去：鉴权走 Authorization 头，普通链接带不上 token，
   * 开新标签只会拿到 401。所以先 fetch 成 blob，再触发一次浏览器保存。
   * kbId 只在跨库检索的引用里需要（那是别的库的文档）。
   */
  async downloadDocument(id, filename = '', kbId = '') {
    const url = `${BASE}/documents/${encodeURIComponent(id)}/file${
      kbId ? `?kb=${encodeURIComponent(kbId)}` : ''
    }`
    let res
    try {
      res = await fetch(url, { headers: token ? { Authorization: `Bearer ${token}` } : {} })
    } catch {
      throw new ApiError('连不上后端：确认 python api.py 已启动（默认 8600 端口）', 0)
    }
    if (!res.ok) {
      let detail = `下载失败（${res.status}）`
      try {
        const data = await res.json()
        if (data && (data.error || data.message)) detail = data.error || data.message
      } catch {
        /* 错误响应不是 JSON：保留默认文案 */
      }
      throw new ApiError(detail, res.status)
    }
    const blob = await res.blob()
    const objectUrl = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = filename || 'document'
    document.body.appendChild(link)
    link.click()
    link.remove()
    // 立刻 revoke 会让部分浏览器取消保存，留 4 秒再回收
    setTimeout(() => URL.revokeObjectURL(objectUrl), 4000)
    return true
  },
}

/** 前端报错上报到后端日志（fire-and-forget，失败也不打扰用户） */
export function reportClientError(payload) {
  try {
    fetch(`${BASE}/client-log`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true,
    }).catch(() => {})
  } catch {
    /* 忽略 */
  }
}

/** 文档大小：优先用后端格式化好的字符串 */
export function humanSize(bytes) {
  if (!bytes && bytes !== 0) return '—'
  const units = ['B', 'KB', 'MB', 'GB']
  let value = bytes
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i += 1
  }
  return `${value >= 10 || i === 0 ? Math.round(value) : value.toFixed(1)} ${units[i]}`
}
