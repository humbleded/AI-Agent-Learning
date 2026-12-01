import { computed, ref } from 'vue'

export interface User { username: string; role: 'admin' | 'user' | 'guest'; tenant: string }
interface Session { access_token: string; user: User }

const tokenKey = 'workbench-v2-access'
export const user = ref<User | null>(null)
export const isGuest = computed(() => !user.value || user.value.role === 'guest')
export const sessionError = ref('')
export const retrievalMode = ref<'hybrid' | 'bm25'>('hybrid')
export const useMemory = ref(false)
let opening: Promise<void> | undefined
let renewal: { expiredToken: string; promise: Promise<void> } | undefined

function clearSession() {
  sessionStorage.removeItem(tokenKey)
  user.value = null
}

export function signOut() {
  clearSession()
  location.replace('/login')
}

function request(path: string, init: RequestInit, token: string | null) {
  const url = new URL(path, location.origin)
  if (!path.startsWith('/api/') || url.origin !== location.origin || !url.pathname.startsWith('/api/'))
    throw new Error('接口地址无效。')
  const headers = new Headers(init.headers)
  if (token) headers.set('Authorization', 'Bearer ' + token)
  return fetch(path, { ...init, headers, redirect: 'error' })
}

async function readSession(response: Response, fallback: string): Promise<Session> {
  const data = await response.json().catch(() => null)
  if (!response.ok || !data?.access_token || !data.user)
    throw new Error(data?.error?.message ?? fallback)
  return data
}

function saveSession(session: Session) {
  sessionStorage.setItem(tokenKey, session.access_token)
  user.value = session.user
  sessionError.value = ''
}

async function openGuest(previousToken: string | null) {
  const response = await request('/api/auth/guest', { method: 'POST' }, null)
  const session = await readSession(response, '暂时无法进入公开工作台，请稍后重试。')
  // A member may have signed in while this guest request was in flight.
  if (sessionStorage.getItem(tokenKey) === previousToken) saveSession(session)
}

async function restoreSession() {
  const token = sessionStorage.getItem(tokenKey)
  if (token) {
    const response = await request('/api/auth/me', {}, token)
    if (response.ok) {
      const data = await response.json()
      if (!data.user) throw new Error('无法确认当前账号，请刷新页面重试。')
      if (sessionStorage.getItem(tokenKey) === token) user.value = data.user
      return
    }
    if (response.status !== 401) throw new Error('暂时无法确认当前账号，请稍后重试。')
  }
  await openGuest(token)
}

export async function ensureSession() {
  if (user.value || sessionError.value) return
  opening ??= restoreSession().catch(error => {
    sessionError.value = error instanceof TypeError ? '无法连接工作台，请稍后重试。' : error.message
  }).finally(() => { opening = undefined })
  await opening
}

export async function apiFetch(path: string, init: RequestInit = {}) {
  const token = sessionStorage.getItem(tokenKey)
  const role = user.value?.role
  const response = await request(path, init, token)
  if (response.status !== 401 || !token || !role || sessionError.value) return response

  if (role !== 'guest') {
    if (token === sessionStorage.getItem(tokenKey)) {
      clearSession()
      // Destroy cached member views and re-open this URL with a public session.
      location.reload()
    }
    return response
  }
  if (user.value?.role !== 'guest') return response

  if (token === sessionStorage.getItem(tokenKey)) {
    if (renewal?.expiredToken !== token)
      renewal = { expiredToken: token, promise: openGuest(token) }
    try {
      await renewal.promise
    } catch {
      if (token === sessionStorage.getItem(tokenKey))
        sessionError.value = '公开会话暂时无法续签，请稍后刷新重试。'
      return response
    }
  }

  const renewedToken = sessionStorage.getItem(tokenKey)
  if (!renewedToken || user.value?.role !== 'guest') return response
  // A raw request can replay once. A quota response (429) never triggers issuance.
  const retried = await request(path, init, renewedToken)
  if (retried.status === 401 && renewedToken === sessionStorage.getItem(tokenKey))
    sessionError.value = '公开会话已失效，请刷新页面重试。'
  return retried
}

export async function login(credentials: {username: string; password: string}) {
  const response = await request('/api/auth/login', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(credentials),
  }, null)
  saveSession(await readSession(response, '登录失败，请稍后重试。'))
}

export function knowledgeInput(question: string) {
  return {
    question,
    mode: isGuest.value ? 'bm25' : retrievalMode.value,
    use_memory: !isGuest.value && useMemory.value,
  }
}
