import { expect, test } from '@playwright/test'
import { setupAuthenticatedApi } from './helpers/auth.js'

const emptyConfig = {
  configured: false,
  repo_url: '',
  branch: 'main',
  git_author_name: 'vault-web',
  git_author_email: 'vault-web@example.invalid',
  inbox_dir: '00_Inbox',
  index_exclude_dirs: ['scripts', 'tmp'],
  github_blob_url: '',
  deploy_key_public: '',
  deploy_key_fingerprint: '',
  has_deploy_key: false,
  clone_present: false,
  updated_at: null,
}

const generatedKey = {
  deploy_key_public: 'ssh-ed25519 AAAAFAKEPUBLICKEY vault-web@example.invalid',
  deploy_key_fingerprint: 'SHA256:FAKEFINGERPRINT',
}

test('configures an unconfigured vault, generates its key, and tests the connection', async ({
  page,
  context,
}) => {
  let config = { ...emptyConfig }

  await setupAuthenticatedApi(page, context, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/api/vault/config/' && request.method() === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(config),
      })
      return
    }
    if (url.pathname === '/api/vault/config/deploy-key/' && request.method() === 'POST') {
      config = { ...config, configured: true, has_deploy_key: true, ...generatedKey }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(generatedKey),
      })
      return
    }
    if (url.pathname === '/api/vault/config/' && request.method() === 'PUT') {
      expect(request.postDataJSON()).toEqual({
        repo_url: 'git@github.com:example-user/example-vault.git',
        branch: 'develop',
        git_author_name: 'Vault Web',
        git_author_email: 'vault-web@example.invalid',
        inbox_dir: '01_Inbox',
        index_exclude_dirs: ['scripts', 'tmp', 'drafts'],
        github_blob_url: '',
      })
      config = { ...config, ...request.postDataJSON(), reset: true }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(config),
      })
      return
    }
    if (url.pathname === '/api/vault/config/test/' && request.method() === 'POST') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, message: 'connected', branch_found: true }),
      })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/settings/vault')
  await expect(page.getByRole('heading', { name: 'Vault 設定', exact: true })).toBeVisible()

  await page.getByRole('button', { name: '鍵を生成' }).click()
  await expect(page.getByLabel('公開鍵')).toHaveValue(generatedKey.deploy_key_public)
  await expect(page.getByText(`Fingerprint: ${generatedKey.deploy_key_fingerprint}`)).toBeVisible()
  await expect(page.getByText('Allow write access', { exact: false })).toBeVisible()

  await page.getByLabel('リポジトリ URL').fill('git@github.com:example-user/example-vault.git')
  await page.getByLabel('ブランチ').fill('develop')
  await page.getByLabel('Git author 名').fill('Vault Web')
  await page.getByLabel('Inbox ディレクトリ').fill('01_Inbox')
  await page.getByLabel('索引から除外するディレクトリ').fill('scripts, tmp, drafts')
  await page.getByRole('button', { name: '設定を保存' }).click()

  await expect(
    page.getByText(
      'リポジトリまたはブランチが変わったので索引を作り直します。「同期」を押してください。'
    )
  ).toBeVisible()

  await page.getByRole('button', { name: '接続をテスト' }).click()
  await expect(page.getByText('接続できました。')).toBeVisible()
  await expect(page.getByText('connected', { exact: true })).toBeVisible()
  await expect(page.getByText('指定したブランチが見つかりました。')).toBeVisible()
})

test('requires confirmation before deleting Vault settings and index', async ({
  page,
  context,
}) => {
  let deleteCalls = 0
  await setupAuthenticatedApi(page, context, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/api/vault/config/' && request.method() === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ...emptyConfig,
          configured: true,
          repo_url: 'git@github.com:example-user/example-vault.git',
          has_deploy_key: true,
          ...generatedKey,
        }),
      })
      return
    }
    if (url.pathname === '/api/vault/config/' && request.method() === 'DELETE') {
      deleteCalls += 1
      await route.fulfill({ status: 204, body: '' })
      return
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/settings/vault')
  await page.getByRole('button', { name: '設定と索引を削除' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Vault 設定と索引を削除' })).toBeVisible()
  expect(deleteCalls).toBe(0)

  await dialog.getByRole('button', { name: '設定と索引を削除' }).click()
  await expect(page.getByText('設定と索引を削除しました。')).toBeVisible()
  expect(deleteCalls).toBe(1)
})

test('rejects a non-SSH repository URL before sending it', async ({ page, context }) => {
  let putCalls = 0
  await setupAuthenticatedApi(page, context, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/api/vault/config/' && request.method() === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(emptyConfig),
      })
      return
    }
    if (url.pathname === '/api/vault/config/' && request.method() === 'PUT') {
      putCalls += 1
    }
    await route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
  })

  await page.goto('/settings/vault')
  await page.getByLabel('リポジトリ URL').fill('https://example.invalid/example-vault.git')
  await page.getByRole('button', { name: '設定を保存' }).click()

  await expect(
    page.getByText('リポジトリ URL は git@ または ssh:// で始めてください。')
  ).toBeVisible()
  expect(putCalls).toBe(0)
})
