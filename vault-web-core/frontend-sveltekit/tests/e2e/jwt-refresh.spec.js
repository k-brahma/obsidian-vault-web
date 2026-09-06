import { expect, test } from '@playwright/test'
import { createMockJwt, setAuthTokens } from './helpers/auth.js'

function json(route, body, status = 200, headers = {}) {
  return route.fulfill({
    status,
    headers,
    contentType: 'application/json',
    body: JSON.stringify(body),
  })
}

function mockUser() {
  return {
    id: 1,
    email: 'test@example.com',
    full_name: 'Test User',
    email_verified: true,
    date_joined: new Date().toISOString(),
    locale: 'ja',
  }
}

async function mockCurrentApp(page) {
  await page.route('**/api/auth/me**', (route) => json(route, mockUser()))
  // capture 画面が初期表示で呼ぶ。実 backend に当てると mock JWT が 401 になり refresh 連鎖で描画が遅れる
  await page.route('**/api/vault/status/**', (route) =>
    json(route, {
      branch: 'main',
      head_commit: null,
      head_committed_at: null,
      last_synced_at: null,
      last_indexed_at: null,
      note_count: 0,
      chunk_count: 0,
      embedding_enabled: false,
      github_repo_url: '',
      configured: true,
    })
  )
}

test.describe('JWT Token Refresh', () => {
  test('schedules refresh for a valid token', async ({ page }) => {
    await setAuthTokens(page, {
      accessToken: createMockJwt({ exp: Math.floor(Date.now() / 1000) + 60 * 60 }),
    })
    await mockCurrentApp(page)

    let refreshScheduled = false
    page.on('console', (message) => {
      if (message.text().includes('Scheduling token refresh')) refreshScheduled = true
    })

    await page.goto('/capture')
    await expect(page.getByRole('heading', { name: 'メモを保存' })).toBeVisible({ timeout: 10000 })
    await expect.poll(() => refreshScheduled).toBe(true)
  })

  test('refreshes before sending a request when the token is near expiry', async ({ page }) => {
    await setAuthTokens(page, {
      accessToken: createMockJwt({ exp: Math.floor(Date.now() / 1000) + 4 * 60 }),
      refreshToken: 'mock-refresh-token',
    })
    await mockCurrentApp(page)

    let refreshCalls = 0
    await page.route('**/api/auth/refresh**', (route) => {
      refreshCalls += 1
      return json(
        route,
        {
          access: createMockJwt({ exp: Math.floor(Date.now() / 1000) + 60 * 60 }),
          refresh: 'new-refresh-token',
          user: mockUser(),
        },
        200,
        { 'Set-Cookie': 'refresh_token=new-refresh-token; Path=/; HttpOnly; SameSite=Strict' }
      )
    })

    await page.goto('/capture')
    await expect(page.getByRole('heading', { name: 'メモを保存' })).toBeVisible({ timeout: 10000 })
    await expect.poll(() => refreshCalls).toBe(1)
  })

  test('retries a rejected vault request after refreshing', async ({ page }) => {
    await setAuthTokens(page, {
      accessToken: createMockJwt({ exp: Math.floor(Date.now() / 1000) + 60 * 60 }),
      refreshToken: 'mock-refresh-token',
    })
    await page.route('**/api/auth/me**', (route) => json(route, mockUser()))

    let treeCalls = 0
    await page.route('**/api/vault/tree/**', (route) => {
      treeCalls += 1
      return treeCalls === 1
        ? json(route, { detail: 'Token expired' }, 401)
        : json(route, { root: { name: '', path: '', type: 'dir', children: [] } })
    })

    let refreshCalls = 0
    await page.route('**/api/auth/refresh**', (route) => {
      refreshCalls += 1
      return json(route, {
        access: createMockJwt({ exp: Math.floor(Date.now() / 1000) + 60 * 60 }),
        refresh: 'new-refresh-token',
        user: mockUser(),
      })
    })

    await page.goto('/vault')
    await expect(page.getByRole('heading', { name: 'ノート', exact: true })).toBeVisible({
      timeout: 10000,
    })
    await expect.poll(() => refreshCalls).toBe(1)
    await expect.poll(() => treeCalls).toBe(2)
  })

  test('redirects to login when token refresh fails', async ({ page }) => {
    await setAuthTokens(page, {
      accessToken: createMockJwt({ exp: Math.floor(Date.now() / 1000) + 60 * 60 }),
      refreshToken: 'invalid-refresh-token',
    })

    await page.route('**/api/auth/me**', (route) => json(route, { detail: 'Token expired' }, 401))
    await page.route('**/api/auth/refresh**', (route) =>
      json(route, { detail: 'Invalid refresh token' }, 401)
    )

    await page.goto('/capture')
    await page.waitForURL(/\/login$/, { timeout: 10000 })
    await expect(page.getByRole('heading', { name: 'ログイン' })).toBeVisible()
  })
})
