import axios from 'axios'
import { jwtDecode } from 'jwt-decode'
import { isAccountDeletedError, redirectAfterAccountDeleted } from './auth-notices.js'
import { getAuthStorage } from './auth-storage.js'
import { isCapacitorApp } from './platform.js'

export function getApiBaseUrl() {
  if (import.meta.env.VITE_API_BASE_URL) {
    return import.meta.env.VITE_API_BASE_URL
  }

  if (isCapacitorApp()) {
    return import.meta.env.VITE_CAPACITOR_API_BASE_URL || 'http://10.0.2.2:19800/api'
  }

  return import.meta.env.VITE_API_BASE_URL || '/api'
}

const api = axios.create({
  baseURL: getApiBaseUrl(),
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
  },
})

export async function setAuthTokens(access, refresh) {
  await getAuthStorage().setAuthTokens(access, refresh)
}

export function getAccessToken() {
  return getAuthStorage().getAccessToken()
}

export function getRefreshToken() {
  return getAuthStorage().getRefreshToken()
}

export function clearAuthTokens() {
  return getAuthStorage().clearAuthTokens()
}

export async function apiFetch(path, init = {}) {
  const headers = new Headers(init.headers || {})
  const token = getAccessToken()

  if (token) {
    headers.set('Authorization', `Bearer ${token}`)
  }

  return fetch(`${getApiBaseUrl()}${path}`, {
    ...init,
    credentials: init.credentials || 'include',
    headers,
  })
}

function isTokenExpiringSoon(token, thresholdMinutes = 5) {
  try {
    const decoded = jwtDecode(token)
    const exp = decoded.exp || 0
    const expiryTime = exp * 1000
    const currentTime = Date.now()
    const timeUntilExpiry = expiryTime - currentTime
    const thresholdMs = thresholdMinutes * 60 * 1000

    return timeUntilExpiry < thresholdMs
  } catch (error) {
    console.error('Error decoding token:', error)
    return true
  }
}

function isAuthRetryExempt(url = '') {
  return [
    '/auth/login',
    '/auth/mfa-login',
    '/auth/refresh',
    '/auth/google',
    '/auth/google/callback',
  ].some((path) => url.includes(path))
}

// 進行中の refresh を共有するための single-flight プロミス。
// バックエンドは refresh のたびに旧トークンをローテーション（blacklist）するため、
// 複数経路（リクエスト interceptor / 401 リトライ / auth.js のタイマー）が同時に
// refresh を走らせると、片方が相手のトークンを失効させて不当なログアウトを招く。
// 全経路がこの 1 本のリクエストを共有することで二重ローテーションを防ぐ。
let inFlightRefresh = null

/**
 * refresh トークンで新しいトークンペアを取得する（single-flight）。
 * 進行中の refresh があればそれを再利用し、無ければ 1 本だけ発行する。
 * 成功時に新トークンを保存し、レスポンス全体（access/refresh/user）を返す。
 * 副作用（リダイレクト等）は行わないので、失敗時の扱いは呼び出し側に委ねる。
 */
export function refreshTokensSingleFlight() {
  if (inFlightRefresh) {
    return inFlightRefresh
  }

  const refreshToken = getRefreshToken()
  if (isCapacitorApp() && !refreshToken) {
    return Promise.reject(new Error('No refresh token available'))
  }
  const data = isCapacitorApp() ? { refresh: refreshToken } : undefined

  inFlightRefresh = axios
    .post(`${getApiBaseUrl()}/auth/refresh`, data, {
      withCredentials: true,
      headers: { 'X-Auth-Client': isCapacitorApp() ? 'capacitor' : 'web' },
    })
    .then(async (response) => {
      const { access, refresh } = response.data
      await setAuthTokens(access, refresh)
      return response.data
    })
    .finally(() => {
      inFlightRefresh = null
    })

  return inFlightRefresh
}

/**
 * ログアウト時にサーバー側で refresh トークンを失効させる（ベストエフォート）。
 * 失敗してもローカルのログアウトは止めない。
 */
export async function serverLogout() {
  const refreshToken = getRefreshToken()
  if (isCapacitorApp() && !refreshToken) {
    return
  }
  const data = isCapacitorApp() ? { refresh: refreshToken } : undefined

  try {
    await axios.post(`${getApiBaseUrl()}/auth/logout`, data, {
      withCredentials: true,
      headers: { 'X-Auth-Client': isCapacitorApp() ? 'capacitor' : 'web' },
    })
  } catch (error) {
    console.error('Server logout failed:', error)
  }
}

async function refreshAccessToken() {
  // refresh トークンが無い（＝未ログイン、ログイン失敗時の 401 など）場合は、
  // トークンクリアやリダイレクトをせず素直に投げる。ここでリダイレクトすると
  // ログインページ上の 401 で画面がリロードされ、エラー表示が消えてしまう。
  if (!getAuthStorage().canRefresh()) {
    throw new Error('No refresh token available')
  }

  try {
    const data = await refreshTokensSingleFlight()
    return data.access
  } catch (error) {
    if (isAccountDeletedError(error)) {
      await redirectAfterAccountDeleted(() => clearAuthTokens())
    } else {
      await clearAuthTokens()
      window.location.href = '/login'
    }
    throw error
  }
}

api.interceptors.request.use(
  async (config) => {
    let token = getAccessToken()

    if (token && !isAuthRetryExempt(config.url) && isTokenExpiringSoon(token)) {
      try {
        token = await refreshAccessToken()
      } catch (error) {
        console.error('Failed to refresh token:', error)
        return Promise.reject(error)
      }
    }

    if (token) {
      config.headers.Authorization = `Bearer ${token}`
    }

    return config
  },
  (error) => Promise.reject(error)
)

api.interceptors.response.use(
  (response) => response,
  async (error) => {
    const originalRequest = error.config

    if (error.response?.status === 502) {
      // backend 自身が 502 を返す場合（vault の git 同期失敗など）は detail を保持し、
      // proxy 由来の 502（backend 停止）だけを汎用メッセージに置き換える
      const upstreamDetail =
        error.response.data && typeof error.response.data === 'object'
          ? error.response.data.detail
          : ''
      const fallback = 'サーバーに接続できません。しばらくお待ちください。'
      error.response.data = {
        detail: upstreamDetail || fallback,
        message: upstreamDetail || fallback,
      }
      return Promise.reject(error)
    }

    if (error.response?.status === 503) {
      error.response.data = {
        detail: 'サービスが一時的に利用できません。しばらくお待ちください。',
        message: 'サービスが一時的に利用できません。しばらくお待ちください。',
      }
      return Promise.reject(error)
    }

    if (error.response?.status === 401 && isAccountDeletedError(error)) {
      await redirectAfterAccountDeleted(() => clearAuthTokens(), error)
      return Promise.reject(error)
    }

    if (
      error.response?.status === 401 &&
      !originalRequest._retry &&
      !isAuthRetryExempt(originalRequest.url)
    ) {
      originalRequest._retry = true

      try {
        const newToken = await refreshAccessToken()
        originalRequest.headers.Authorization = `Bearer ${newToken}`
        return api(originalRequest)
      } catch (refreshError) {
        console.error('Token refresh failed:', refreshError)
      }
    }

    return Promise.reject(error)
  }
)

export default api
