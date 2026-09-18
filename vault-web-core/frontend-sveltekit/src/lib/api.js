import axios from 'axios'
import { jwtDecode } from 'jwt-decode'
import { authService } from './auth.js'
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
  // Web では refresh トークンは /api/auth/ に限定した httpOnly Cookie。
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

export async function clearAuthTokens() {
  // 旧セッション向けに飛行中の refresh 応答でセッションが復活しないようにする。
  sessionEpoch += 1
  await getAuthStorage().clearAuthTokens()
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
  } catch {
    // 復号できないトークンは失効扱いにする（内容はログに出さない）。
    return true
  }
}

// これらのエンドポイントの 401 は「今送った資格情報への回答」であってセッションの
// 状態ではないため、refresh-and-retry もリダイレクトも行わない。
function isAuthRetryExempt(url = '') {
  return [
    '/auth/login',
    '/auth/mfa-login',
    '/auth/refresh',
    '/auth/logout',
    '/auth/google',
    '/auth/google/callback',
  ].some((path) => url.includes(path))
}

// refresh が拒否された（＝セッションが無効）のか、一時的な失敗なのかを分ける。
// 401 と「トークンが不正」を示す 400 だけがセッションの終了で、ネット断・5xx・429 は
// 一時的な失敗としてトークンを保持する。
function isInvalidRefreshResponse(error) {
  const { status, data } = error.response || {}
  if (status === 401) return true
  if (status !== 400) return false

  const code = data?.code || data?.detail?.code
  const detail = typeof data?.detail === 'string' ? data.detail : data?.message || ''
  return (
    ['token_not_valid', 'invalid_token'].includes(code) ||
    /token.*(invalid|not valid|expired|blacklisted)|(invalid|expired).*token/i.test(detail)
  )
}

function hasWebLocks() {
  return typeof navigator !== 'undefined' && Boolean(navigator.locks?.request)
}

// Web はブラウザが httpOnly の refresh Cookie を添付する。Capacitor は Cookie を
// 持たないので、自前で保存した refresh トークンを本文で送る。
function postRefresh() {
  const capacitor = isCapacitorApp()
  const data = capacitor ? { refresh: getRefreshToken() } : undefined

  return axios.post(`${getApiBaseUrl()}/auth/refresh`, data, {
    withCredentials: true,
    headers: { 'X-Auth-Client': capacitor ? 'capacitor' : 'web' },
  })
}

// 進行中の refresh を共有するための single-flight プロミス。
// バックエンドは refresh のたびに旧トークンをローテーション（blacklist）するため、
// 複数経路（リクエスト interceptor / 401 リトライ / auth.js のタイマー）が同時に
// refresh を走らせると、片方が相手のトークンを失効させて不当なログアウトを招く。
// 全経路がこの 1 本のリクエストを共有することで二重ローテーションを防ぐ。
let inFlightRefresh = null
// clearAuthTokens のたびに進む世代番号。ログアウト後に届いた refresh 応答を捨てる。
let sessionEpoch = 0

/**
 * refresh トークンで新しいトークンペアを取得する（single-flight）。
 *
 * Web では refresh Cookie を全タブで共有し、使うたびにローテーションされるため、
 * Web Locks でタブ間も直列化する。Web Locks が無い環境では、拒否されたときだけ
 * 1 回再試行する（他タブがローテーション済みの Cookie が付く）。
 *
 * セッションが無効だった場合はローカルの状態だけを消す。ここで `serverLogout()` を
 * 呼ぶと、他タブが取り直したばかりのトークンまで blacklist してしまう。
 * リダイレクトは行わないので、失敗時の扱いは呼び出し側に委ねる。
 */
export function refreshTokensSingleFlight() {
  if (inFlightRefresh) {
    return inFlightRefresh
  }

  if (!getAuthStorage().canRefresh()) {
    return Promise.reject(new Error('No refresh token available'))
  }

  const refresh = async () => {
    const epoch = sessionEpoch
    let response
    try {
      try {
        response = await postRefresh()
      } catch (error) {
        // Web Locks が無い環境では、この要求が飛行中に他タブが Cookie を
        // ローテーションしている可能性がある。2 回目は新しい Cookie が付く。
        // Capacitor は Cookie を共有しないので、再試行しても同じ死んだトークンになる。
        if (hasWebLocks() || isCapacitorApp() || !isInvalidRefreshResponse(error)) throw error
        response = await postRefresh()
      }
    } catch (error) {
      if (isInvalidRefreshResponse(error)) {
        await authService.clearLocalSession()
        error.sessionInvalid = true
      } else {
        // ネット断・5xx・429。トークンを保持したまま後で再試行する。
        authService.scheduleTokenRefresh()
      }
      throw error
    }

    // 飛行中にログアウトされたセッションを復活させない。
    if (epoch !== sessionEpoch) throw new Error('Session ended during refresh')
    await setAuthTokens(response.data.access, response.data.refresh)
    return response.data
  }

  inFlightRefresh = Promise.resolve()
    .then(() =>
      hasWebLocks() ? navigator.locks.request('vault-web-token-refresh', refresh) : refresh()
    )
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
    console.error('Server logout failed:', error.response?.status || 'network error')
  }
}

function redirectToLogin() {
  // ログインページを読み直すと、表示中のエラーが消えてしまう。
  if (window.location.pathname !== '/login') {
    window.location.href = '/login'
  }
}

async function refreshAccessToken(redirect = true) {
  try {
    const data = await refreshTokensSingleFlight()
    return data.access
  } catch (error) {
    // セッションが無効だったときだけ画面を移す。一時的な失敗では状態を保持する。
    if (isAccountDeletedError(error)) {
      await redirectAfterAccountDeleted(() => clearAuthTokens(), error)
    } else if (error.sessionInvalid && redirect) {
      redirectToLogin()
    }
    throw error
  }
}

api.interceptors.request.use(
  async (config) => {
    let token = getAccessToken()
    // `_retry` / `_skipAuthRedirect` は axios の型に無い独自フラグ。
    const request = /** @type {any} */ (config)

    if (token && !request._retry && !isAuthRetryExempt(config.url) && isTokenExpiringSoon(token)) {
      try {
        token = await refreshAccessToken(!request._skipAuthRedirect)
      } catch (error) {
        // 一時的な失敗で、まだ使える access トークンがあるならリクエストは通す。
        if (error.sessionInvalid || isTokenExpiringSoon(token, 0)) throw error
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
      originalRequest &&
      !originalRequest._retry &&
      !error.sessionInvalid &&
      !isAuthRetryExempt(originalRequest.url)
    ) {
      originalRequest._retry = true

      try {
        const newToken = await refreshAccessToken(!originalRequest._skipAuthRedirect)
        originalRequest.headers.Authorization = `Bearer ${newToken}`
        return api(originalRequest)
      } catch (refreshError) {
        // セッションが死んでいる場合は元の 401 を返す（API のメッセージを画面に出すため）。
        // 一時的な refresh 失敗のときだけ refresh 側のエラーを返し、呼び出し側に
        // ローカル状態を保持させる。
        if (!refreshError.sessionInvalid) return Promise.reject(refreshError)
        error.sessionInvalid = true
      }
    }

    return Promise.reject(error)
  }
)

export default api
