import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

test('saves a quick memo and clears the form', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/capture/' && route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({
        title: '架空の企画',
        body: '確認したい内容',
      })
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({
          path: '00_Inbox/2026-09-06-架空の企画.md',
          title: '架空の企画',
          commit: 'abc1234',
          pushed: true,
          github_url: 'https://example.com/note',
        }),
      })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/capture')
  await page.getByLabel('タイトル（任意）').fill('架空の企画')
  await page.getByLabel('本文').fill('確認したい内容')
  await page.getByLabel('本文').press('Control+Enter')
  await expect(page.getByText('保存しました', { exact: true })).toBeVisible()
  await expect(page.getByText('00_Inbox/2026-09-06-架空の企画.md')).toBeVisible()
  await expect(page.getByLabel('本文')).toHaveValue('')
})

test('shows Vault settings guidance when status is not configured', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, null, {
    vaultStatus: { configured: false },
  })

  await page.goto('/capture')

  await expect(page.getByText('vault が未設定です', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Vault 設定を開く' })).toHaveAttribute(
    'href',
    '/settings/vault'
  )
  await expect(page).toHaveURL(/\/capture$/)
})

test('shows Vault settings guidance when capture returns 409', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/capture/' && route.request().method() === 'POST') {
      await route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'vault not configured' }),
      })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/capture')
  await page.getByLabel('本文').fill('架空の確認内容')
  await page.getByRole('button', { name: '保存する' }).click()

  await expect(page.getByText('vault が未設定です', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Vault 設定を開く' })).toBeVisible()
})

test('keeps a memo that could not be pushed and clears the form', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/capture/' && route.request().method() === 'POST') {
      await route.fulfill({
        status: 502,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'the note was committed locally but could not be pushed' }),
      })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/capture')
  await page.getByLabel('タイトル（任意）').fill('送れないメモ')
  await page.getByLabel('本文').fill('架空の本文')
  await page.getByRole('button', { name: '保存する' }).click()

  const notice = page.getByRole('status')
  await expect(notice).toContainText('サーバーには保存しました')
  await expect(notice).toContainText('「同期」')
  await expect(page.getByText('the note was committed locally')).toHaveCount(0)
  await expect(page.getByLabel('本文')).toHaveValue('')
  await expect(page.getByLabel('タイトル（任意）')).toHaveValue('')
})
