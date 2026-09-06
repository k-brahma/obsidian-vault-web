import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

test('shows VaultWeb navigation and sync result', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/sync/') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          pulled: true,
          head_commit: 'abc1234',
          changed: 12,
          indexed: 12,
          removed: 1,
          embedded_chunks: 40,
          duration_ms: 3200,
        }),
      })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.goto('/capture')
  await expect(page.getByRole('heading', { name: 'VaultWeb' })).toBeVisible()
  for (const name of ['保存', 'ノート', '検索', 'AI相談'])
    await expect(page.getByRole('link', { name, exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'アカウント' }).click()
  await expect(page.getByRole('link', { name: 'Vault 設定' })).toHaveAttribute(
    'href',
    '/settings/vault'
  )
  await page.getByRole('button', { name: '同期', exact: true }).click()
  await expect(page.getByRole('status')).toHaveText('同期しました（変更 12 件・索引 12 件）')
})

test('mobile menu provides all primary destinations', async ({ page, context }) => {
  await setupAuthenticatedApi(page, context, async (route) =>
    route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  )
  await page.setViewportSize({ width: 375, height: 780 })
  await page.goto('/capture')
  await page.getByRole('button', { name: 'メニューを開く' }).click()
  const menu = page.getByRole('navigation', { name: '' }).last()
  for (const name of ['保存', 'ノート', '検索', 'AI相談', 'Vault 設定'])
    await expect(menu.getByRole('link', { name, exact: true })).toBeVisible()
})

test('sync shows Vault settings guidance when the vault is not configured', async ({
  page,
  context,
}) => {
  await setupAuthenticatedApi(page, context, async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/vault/sync/' && route.request().method() === 'POST') {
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
  await page.getByRole('button', { name: '同期', exact: true }).click()

  const status = page.getByRole('status')
  await expect(status).toContainText('vault が未設定です')
  await expect(status.getByRole('link', { name: 'Vault 設定を開く' })).toHaveAttribute(
    'href',
    '/settings/vault'
  )
})
