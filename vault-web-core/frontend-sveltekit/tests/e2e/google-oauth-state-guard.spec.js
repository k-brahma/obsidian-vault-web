import { expect, test } from '@playwright/test'
import { createMockJwt } from './helpers/auth.js'

// backend は Google OAuth の state をフローを始めたブラウザに結び付ける
// (accounts/api/api.py の google_login / google_callback, docs は LangTrail の
// docs/OAUTH_STATE_BINDING.md を参照)。/api/auth/google/login が httpOnly・SameSite=Lax
// の Cookie に state を入れ、/api/auth/google/callback はその Cookie と POST された state が
// 一致したときだけログインを完了させる。ここではその契約をモックで再現し、
// /auth/google/callback ページ (frontend) がその契約どおりに動くことを確認する。
// Google ログインの UI ボタンは現在停止中のため、ポップアップ経由のフローではなく
// コールバックページへの直接遷移で検証する。

const STATE_COOKIE = 'google_oauth_state'
const STATE_COOKIE_PATH = '/api/auth/google/callback'
const ISSUED_STATE = 'state-issued-to-this-browser'
const CALLBACK_URL = `/auth/google/callback?code=google-code&state=${ISSUED_STATE}`

function readCookie(cookieHeader, name) {
  const pair = (cookieHeader || '')
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith(`${name}=`))
  return pair ? pair.slice(name.length + 1) : null
}

const user = {
  id: '1',
  email: 'google-user@example.com',
  full_name: 'Google User',
  email_verified: true,
  date_joined: new Date().toISOString(),
}

async function mockBackend(context) {
  const callbacks = []
  let signedIn = false

  await context.route('**/api/**', async (route) => {
    const request = route.request()
    const url = request.url()

    if (url.includes('/api/auth/google/callback')) {
      const { state } = request.postDataJSON()
      const boundState = readCookie(await request.headerValue('cookie'), STATE_COOKIE)
      callbacks.push({ state, boundState })
      if (!boundState || boundState !== state) {
        return route.fulfill({
          status: 400,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Invalid or expired OAuth state' }),
        })
      }
      signedIn = true
      return route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ access: createMockJwt(), refresh: 'google-refresh', user }),
      })
    }

    if (url.includes('/api/auth/me')) {
      return signedIn
        ? route.fulfill({ contentType: 'application/json', body: JSON.stringify(user) })
        : route.fulfill({
            status: 401,
            contentType: 'application/json',
            body: JSON.stringify({ detail: 'Not authenticated' }),
          })
    }

    if (url.includes('/api/auth/refresh')) {
      return route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Refresh token is invalid' }),
      })
    }

    if (url.includes('/api/vault/status')) {
      return route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ configured: false }),
      })
    }

    return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  return callbacks
}

test.describe('Google OAuth state binding', () => {
  test('completes Google sign-in when the callback POST carries the state cookie', async ({
    page,
    context,
  }) => {
    const callbacks = await mockBackend(context)
    await context.addCookies([
      {
        name: STATE_COOKIE,
        value: ISSUED_STATE,
        domain: 'localhost',
        path: STATE_COOKIE_PATH,
        httpOnly: true,
        sameSite: 'Lax',
      },
    ])

    await page.goto(CALLBACK_URL)
    await page.waitForURL('**/capture', { timeout: 15000 })

    expect(callbacks).toEqual([{ state: ISSUED_STATE, boundState: ISSUED_STATE }])
  })

  test('shows an error instead of signing in when the callback URL is opened without the state cookie', async ({
    page,
    context,
  }) => {
    const callbacks = await mockBackend(context)

    await page.goto(CALLBACK_URL)

    await expect(page.getByRole('heading', { name: 'Google ログインに失敗しました' })).toBeVisible({
      timeout: 15000,
    })
    await expect(page.locator('.error-message')).toHaveText(
      'Google ログインを完了できませんでした。もう一度お試しください。'
    )
    expect(callbacks).toEqual([{ state: ISSUED_STATE, boundState: null }])
    await expect(page).toHaveURL(/\/auth\/google\/callback\?/)
    expect(await page.evaluate(() => document.cookie)).not.toContain('access_token')
  })
})
