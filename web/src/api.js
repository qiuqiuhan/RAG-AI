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

async function request(path, { method = 'GET', body, headers = {}, raw = false } = {}) {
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
