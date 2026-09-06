import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

test('searches notes and links to the selected path', async ({ page, context }) => {
  const path = '20_Projects/架空プロジェクト.md'
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/search/') {
      expect(url.searchParams.get('q')).toBe('設計メモ')
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ query: '設計メモ', results: [{ path, title: '架空プロジェクト', heading: '## 次の作業', snippet: '設計メモの確認内容です。', score: 0.82, modified_at: '2026-09-02T10:00:00Z', github_url: 'https://example.com/note' }] }) })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/search')
  await page.getByLabel('検索').fill('設計メモ')
  await page.getByLabel('検索').press('Enter')
  await expect(page).toHaveURL(/q=%E8%A8%AD%E8%A8%88%E3%83%A1%E3%83%A2/)
  const result = page.getByRole('link', { name: /架空プロジェクト/ })
  await expect(result).toContainText('設計メモの確認内容です。')
  await expect(result).toHaveAttribute('href', `/vault/note?path=${encodeURIComponent(path)}`)
})
