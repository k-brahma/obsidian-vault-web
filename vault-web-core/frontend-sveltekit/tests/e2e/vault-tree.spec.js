import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

test('opens a tree note and restores it from the URL', async ({ page, context }) => {
  const path = '40_Knowledge/Web開発/架空ノート.md'
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/tree/') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ root: { name: '', path: '', type: 'dir', children: [{ name: '40_Knowledge', path: '40_Knowledge', type: 'dir', children: [{ name: 'Web開発', path: '40_Knowledge/Web開発', type: 'dir', children: [{ name: '架空ノート.md', path, type: 'file', title: '架空ノート', size: 1234, modified_at: '2026-09-06T04:12:00Z', github_url: 'https://example.com/note' }] }] }] } }) })
      return
    }
    if (url.pathname === '/api/vault/notes/') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ path, title: '架空ノート', content: '# 架空ノート', frontmatter: {}, body: '# 架空ノート\n\n[[関連メモ|関連]]', size: 1234, modified_at: '2026-09-06T04:12:00Z', github_url: 'https://example.com/note', backlinks: [] }) })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/vault')
  await page.getByRole('button', { name: /40_Knowledge/ }).click()
  await page.getByRole('button', { name: /Web開発/ }).click()
  await page.getByRole('button', { name: /架空ノート/ }).click()
  await expect(page).toHaveURL(new RegExp(`path=${encodeURIComponent(path)}`))
  await expect(page.getByRole('heading', { name: '架空ノート', exact: true, level: 2 })).toBeVisible()
  await expect(page.getByRole('link', { name: '関連' })).toHaveAttribute('href', '/vault/note?name=%E9%96%A2%E9%80%A3%E3%83%A1%E3%83%A2')
  await page.reload()
  await expect(page.getByRole('heading', { name: '架空ノート', exact: true, level: 2 })).toBeVisible()
})

test('renders a csv note as a table and caps long files', async ({ page, context }) => {
  const path = '30_Areas/架空一覧.csv'
  const rows = Array.from({ length: 501 }, (_, index) => `${index + 1},項目${index + 1},`)
  const body = `番号,名前,メモ\n1,"架空, 会社","複数\n行"\n${rows.slice(1).join('\n')}\n`
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/notes/') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ path, title: '架空一覧', content: body, frontmatter: {}, body, size: body.length, modified_at: '2026-09-06T04:12:00Z', github_url: 'https://example.com/csv', backlinks: [] }) })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto(`/vault/note?path=${encodeURIComponent(path)}`)
  await expect(page.getByRole('heading', { name: '架空一覧', exact: true, level: 2 })).toBeVisible()
  await expect(page.getByRole('columnheader', { name: '名前' })).toBeVisible()
  await expect(page.getByRole('cell', { name: '架空, 会社', exact: true })).toBeVisible()
  await expect(page.getByRole('row')).toHaveCount(501)
  await expect(page.getByText(/501行（先頭 500 行を表示。…以下省略）/)).toBeVisible()
})
