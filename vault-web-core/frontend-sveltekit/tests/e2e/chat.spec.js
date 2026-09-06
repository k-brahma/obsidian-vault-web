import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

test('streams an answer and shows its sources', async ({ page, context }) => {
  let sseCalled = false
  let sseFulfilled = false
  let ssePayload = null
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/chat/threads/12/') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ id: 12, title: '架空の相談', created_at: '2026-09-06T04:00:00Z', updated_at: '2026-09-06T04:10:00Z', messages: [] }) })
      return
    }
    if (url.pathname === '/api/vault/chat/threads/12/messages/') {
      sseCalled = true
      ssePayload = route.request().postDataJSON()
      const body = 'data: {"sources":[{"path":"40_Knowledge/架空資料.md","title":"架空資料","heading":"## 要点","github_url":"https://example.com/source"}]}\n\ndata: {"delta":"回答です。"}\n\ndata: {"delta":" [[架空資料#要点]]"}\n\ndata: {"done":true,"message_id":34}\n\n'
      await route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body,
      })
      sseFulfilled = true
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/chat/12')
  await page.getByLabel('メッセージ').fill('要点を教えて')
  await page.getByLabel('メッセージ').press('Control+Enter')
  await expect.poll(() => sseCalled).toBe(true)
  await expect.poll(() => sseFulfilled).toBe(true)
  expect(ssePayload).toEqual({ message: '要点を教えて' })
  await expect(page.getByText('回答です。')).toBeVisible()
  await expect(page.getByText('根拠', { exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: /架空資料 — 要点/ })).toHaveAttribute('href', '/vault/note?path=40_Knowledge%2F%E6%9E%B6%E7%A9%BA%E8%B3%87%E6%96%99.md')
  await expect(page.getByRole('link', { name: '架空資料#要点', exact: true })).toHaveAttribute('href', '/vault/note?name=%E6%9E%B6%E7%A9%BA%E8%B3%87%E6%96%99')
})

test('deletes a thread after confirmation', async ({ page, context }) => {
  let deleted = false
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/chat/threads/12/' && route.request().method() === 'GET') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ id: 12, title: '削除する相談', created_at: '2026-09-06T04:00:00Z', updated_at: '2026-09-06T04:10:00Z', messages: [] }) })
      return
    }
    if (url.pathname === '/api/vault/chat/threads/12/' && route.request().method() === 'DELETE') { deleted = true; await route.fulfill({ status: 204, body: '' }); return }
    if (url.pathname === '/api/vault/chat/threads/') { await route.fulfill({ status: 200, contentType: 'application/json', body: '[]' }); return }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })
  await page.goto('/chat/12')
  await page.getByRole('button', { name: '削除', exact: true }).click()
  await expect(page.getByRole('heading', { name: '相談を削除' })).toBeVisible()
  await page.getByRole('button', { name: '削除', exact: true }).last().click()
  await expect.poll(() => deleted).toBe(true)
  await expect(page).toHaveURL(/\/chat$/)
})
