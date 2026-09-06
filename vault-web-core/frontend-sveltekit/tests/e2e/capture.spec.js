import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

test('saves a quick memo and clears the form', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/capture/' && route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ title: '架空の企画', body: '確認したい内容' })
      await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ path: '00_Inbox/2026-09-06-架空の企画.md', title: '架空の企画', commit: 'abc1234', pushed: true, github_url: 'https://example.com/note' }) })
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
