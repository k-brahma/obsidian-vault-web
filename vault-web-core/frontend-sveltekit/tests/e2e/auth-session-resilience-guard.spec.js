import { expect, test } from '@playwright/test'
import { createMockJwt } from './helpers/auth.js'

function json(route, body, status = 200) {
  return route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify(body),
  })
}

function validAccessToken() {
  return createMockJwt({ exp: Math.floor(Date.now() / 1000) + 60 * 60 })
}

/**
 * ページ内で refresh を 1 回だけ走らせ、その前後のセッション状態を返す。
 * refresh は失敗する前提なので、投げられたエラーは握りつぶす。
 */
async function refreshOnce(page, accessToken) {
  return page.evaluate(async (access) => {
    const { authService, isAuthenticated } = await import('/src/lib/auth.js')
    const { getAccessToken, setAuthTokens } = await import('/src/lib/api.js')

    await setAuthTokens(access, 'unused-by-the-web-client')
    isAuthenticated.set(true)

    await authService.refreshToken().catch(() => {})

    let authenticated = null
    isAuthenticated.subscribe((value) => (authenticated = value))()
    return { authenticated, access: getAccessToken(), path: window.location.pathname }
  }, accessToken)
}

test.describe('Auth session resilience', () => {
  test('keeps the session when refresh fails transiently', async ({ page }) => {
    const accessToken = validAccessToken()
    let logoutCalls = 0

    await page.route('**/api/auth/refresh**', (route) => json(route, {}, 503))
    await page.route('**/api/auth/logout**', (route) => {
      logoutCalls += 1
      return json(route, { message: 'Logged out' })
    })
    await page.route('**/api/auth/me**', (route) => json(route, { detail: 'unused' }, 401))

    await page.goto('/login')
    const result = await refreshOnce(page, accessToken)

    // 5xx はセッションの終了ではない。トークンも認証状態もそのまま残す。
    expect(result.authenticated).toBe(true)
    expect(result.access).toBe(accessToken)
    expect(result.path).toBe('/login')
    expect(logoutCalls).toBe(0)
  })

  test('clears the session locally without calling server logout when refresh is rejected', async ({
    page,
  }) => {
    const accessToken = validAccessToken()
    let logoutCalls = 0

    await page.route('**/api/auth/refresh**', (route) =>
      json(route, { detail: 'Invalid refresh token' }, 401)
    )
    await page.route('**/api/auth/logout**', (route) => {
      logoutCalls += 1
      return json(route, { message: 'Logged out' })
    })

    await page.goto('/login')
    const result = await refreshOnce(page, accessToken)

    expect(result.authenticated).toBe(false)
    expect(result.access).toBe('')
    // 他タブがローテーションしたばかりのトークンを blacklist しないため、
    // 拒否された refresh では /auth/logout を呼ばない。
    expect(logoutCalls).toBe(0)
    // /login の上では /login へリダイレクトし直さない（エラー表示が消えるため）。
    expect(result.path).toBe('/login')
  })
})
