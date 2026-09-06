<script>
  import { goto } from '$app/navigation'
  import { onMount } from 'svelte'
  import { authService } from '$lib/auth.js'
  import ConfirmDialog from '$lib/components/common/ConfirmDialog.svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import { t, uiLocale } from '$lib/i18n.js'
  import { getVaultError, vaultService } from '$lib/services/vaultService.js'

  const defaults = {
    repo_url: '',
    branch: 'main',
    git_author_name: 'vault-web',
    git_author_email: '',
    inbox_dir: '00_Inbox',
    index_exclude_dirs: ['scripts', 'tmp', 'logs', 'config', 'templates'],
    github_blob_url: '',
  }

  let loading = $state(true)
  let saving = $state(false)
  let generatingKey = $state(false)
  let testing = $state(false)
  let deleting = $state(false)
  let config = $state(/** @type {any} */ ({ ...defaults }))
  let excludeDirs = $state(defaults.index_exclude_dirs.join(', '))
  let error = $state('')
  let notice = $state('')
  let resetNotice = $state(false)
  let copyNotice = $state('')
  let testResult = $state(/** @type {any} */ (null))
  let regenerateOpen = $state(false)
  let deleteOpen = $state(false)
  let publicKeyTextarea = $state(/** @type {HTMLTextAreaElement | null} */ (null))

  onMount(async () => {
    const authenticated = await authService.checkAuth()
    if (!authenticated) {
      await goto('/login')
      return
    }

    try {
      applyConfig(await vaultService.getConfig())
    } catch (reason) {
      error = getVaultError(reason, t($uiLocale, 'vaultSettings.loadFailed'))
    } finally {
      loading = false
    }
  })

  function applyConfig(value) {
    config = { ...defaults, ...value }
    excludeDirs = (config.index_exclude_dirs || []).join(', ')
  }

  function isValidRepoUrl(value) {
    return value.startsWith('git@') || value.startsWith('ssh://')
  }

  async function save() {
    if (saving) return
    const repoUrl = config.repo_url.trim()
    if (!isValidRepoUrl(repoUrl)) {
      error = t($uiLocale, 'vaultSettings.repoInvalid')
      return
    }

    saving = true
    error = ''
    notice = ''
    resetNotice = false
    try {
      const result = await vaultService.updateConfig({
        repo_url: repoUrl,
        branch: config.branch.trim(),
        git_author_name: config.git_author_name.trim(),
        git_author_email: config.git_author_email.trim(),
        inbox_dir: config.inbox_dir.trim(),
        index_exclude_dirs: excludeDirs
          .split(',')
          .map((value) => value.trim())
          .filter(Boolean),
        github_blob_url: config.github_blob_url.trim(),
      })
      applyConfig(result)
      notice = t($uiLocale, 'vaultSettings.saved')
      resetNotice = result.reset === true
    } catch (reason) {
      error = getVaultError(reason, t($uiLocale, 'vaultSettings.saveFailed'))
    } finally {
      saving = false
    }
  }

  async function generateKey() {
    if (generatingKey) return
    generatingKey = true
    error = ''
    copyNotice = ''
    try {
      const result = await vaultService.generateDeployKey()
      // configured はサーバ側の定義（repo_url が保存済みか）に従う。鍵の生成だけでは変えない
      config = {
        ...config,
        has_deploy_key: true,
        deploy_key_public: result.deploy_key_public,
        deploy_key_fingerprint: result.deploy_key_fingerprint,
      }
    } catch (reason) {
      error = getVaultError(reason, t($uiLocale, 'vaultSettings.generateFailed'))
    } finally {
      generatingKey = false
    }
  }

  async function copyPublicKey() {
    const publicKey = config.deploy_key_public || ''
    if (!publicKey) return
    copyNotice = ''
    try {
      await navigator.clipboard.writeText(publicKey)
      copyNotice = t($uiLocale, 'vaultSettings.copied')
    } catch {
      publicKeyTextarea?.select()
      const copied = document.execCommand('copy')
      copyNotice = t($uiLocale, copied ? 'vaultSettings.copied' : 'vaultSettings.copyFailed')
    }
  }

  async function testConnection() {
    if (testing) return
    testing = true
    error = ''
    testResult = null
    try {
      testResult = await vaultService.testConfig()
    } catch (reason) {
      error = getVaultError(reason, t($uiLocale, 'vaultSettings.testFailed'))
    } finally {
      testing = false
    }
  }

  async function deleteConfig() {
    if (deleting) return
    deleting = true
    error = ''
    try {
      await vaultService.deleteConfig()
      applyConfig({ configured: false, has_deploy_key: false })
      notice = t($uiLocale, 'vaultSettings.deleted')
      resetNotice = false
      testResult = null
    } catch (reason) {
      error = getVaultError(reason, t($uiLocale, 'vaultSettings.deleteFailed'))
    } finally {
      deleting = false
    }
  }
</script>

<svelte:head><title>{t($uiLocale, 'vaultSettings.pageTitle')} | VaultWeb</title></svelte:head>

<main class="settings-page">
  <header>
    <div>
      <p class="eyebrow">{t($uiLocale, 'vaultSettings.eyebrow')}</p>
      <h1>{t($uiLocale, 'vaultSettings.heading')}</h1>
      <span>{t($uiLocale, 'vaultSettings.description')}</span>
    </div>
    <a href="/capture">← {t($uiLocale, 'vaultSettings.backToCapture')}</a>
  </header>

  <ErrorMessage bind:error autoHide={false} />
  {#if notice}<div class="notice success" role="status">{notice}</div>{/if}
  {#if resetNotice}<div class="notice warning" role="alert">
      {t($uiLocale, 'vaultSettings.resetNotice')}
    </div>{/if}

  {#if loading}
    <p class="loading">{t($uiLocale, 'common.loading')}</p>
  {:else}
    <form
      class="panel config-panel"
      onsubmit={(event) => {
        event.preventDefault()
        void save()
      }}
    >
      <label for="repo-url">{t($uiLocale, 'vaultSettings.repoUrl')}</label>
      <input
        id="repo-url"
        bind:value={config.repo_url}
        placeholder="git@github.com:your-name/your-vault.git"
        required
        disabled={saving}
      />
      <small>{t($uiLocale, 'vaultSettings.repoHelp')}</small>

      <div class="two-columns">
        <div>
          <label for="branch">{t($uiLocale, 'vaultSettings.branch')}</label>
          <input id="branch" bind:value={config.branch} required disabled={saving} />
        </div>
        <div>
          <label for="inbox-dir">{t($uiLocale, 'vaultSettings.inboxDir')}</label>
          <input id="inbox-dir" bind:value={config.inbox_dir} required disabled={saving} />
        </div>
      </div>

      <div class="two-columns">
        <div>
          <label for="author-name">{t($uiLocale, 'vaultSettings.authorName')}</label>
          <input id="author-name" bind:value={config.git_author_name} required disabled={saving} />
        </div>
        <div>
          <label for="author-email">{t($uiLocale, 'vaultSettings.authorEmail')}</label>
          <input
            id="author-email"
            type="email"
            bind:value={config.git_author_email}
            required
            disabled={saving}
          />
        </div>
      </div>

      <label for="exclude-dirs">{t($uiLocale, 'vaultSettings.excludeDirs')}</label>
      <input id="exclude-dirs" bind:value={excludeDirs} disabled={saving} />
      <small>{t($uiLocale, 'vaultSettings.excludeHelp')}</small>

      <label for="github-blob-url"
        >{t($uiLocale, 'vaultSettings.githubBlobUrl')} ({t(
          $uiLocale,
          'vaultSettings.optional'
        )})</label
      >
      <input id="github-blob-url" bind:value={config.github_blob_url} disabled={saving} />

      <div class="actions">
        <button type="submit" disabled={saving}>
          {saving ? t($uiLocale, 'vaultSettings.saving') : t($uiLocale, 'vaultSettings.save')}
        </button>
      </div>
    </form>

    <section class="panel">
      <div class="section-heading">
        <div>
          <h2>{t($uiLocale, 'vaultSettings.deployKeyTitle')}</h2>
          <p>{t($uiLocale, 'vaultSettings.deployKeyDescription')}</p>
        </div>
        <button
          type="button"
          class="secondary"
          disabled={generatingKey}
          onclick={() => {
            if (config.has_deploy_key) regenerateOpen = true
            else void generateKey()
          }}
        >
          {generatingKey
            ? t($uiLocale, 'vaultSettings.generatingKey')
            : config.has_deploy_key
              ? t($uiLocale, 'vaultSettings.regenerateKey')
              : t($uiLocale, 'vaultSettings.generateKey')}
        </button>
      </div>

      {#if config.has_deploy_key && config.deploy_key_public}
        <div class="key-instructions">
          {t($uiLocale, 'vaultSettings.deployInstructions')}
        </div>
        <label for="deploy-key-public">{t($uiLocale, 'vaultSettings.publicKey')}</label>
        <textarea
          id="deploy-key-public"
          bind:this={publicKeyTextarea}
          value={config.deploy_key_public}
          rows="4"
          readonly
        ></textarea>
        <div class="key-meta">
          <button type="button" class="secondary" onclick={copyPublicKey}>
            {t($uiLocale, 'vaultSettings.copyPublicKey')}
          </button>
          {#if copyNotice}<span role="status">{copyNotice}</span>{/if}
          <span
            ><strong>{t($uiLocale, 'vaultSettings.fingerprint')}:</strong>
            {config.deploy_key_fingerprint}</span
          >
        </div>
      {/if}
    </section>

    <section class="panel">
      <div class="section-heading">
        <div>
          <h2>{t($uiLocale, 'vaultSettings.connectionTitle')}</h2>
          <p>{t($uiLocale, 'vaultSettings.connectionDescription')}</p>
        </div>
        <button type="button" class="secondary" disabled={testing} onclick={testConnection}>
          {testing
            ? t($uiLocale, 'vaultSettings.testingConnection')
            : t($uiLocale, 'vaultSettings.testConnection')}
        </button>
      </div>
      {#if testResult}<div
          class:success={testResult.ok}
          class:error-result={!testResult.ok}
          class="test-result"
          role="status"
        >
          <strong
            >{testResult.ok
              ? t($uiLocale, 'vaultSettings.connected')
              : t($uiLocale, 'vaultSettings.connectionFailed')}</strong
          >
          <span>{testResult.message}</span>
          <span
            >{testResult.branch_found
              ? t($uiLocale, 'vaultSettings.branchFound')
              : t($uiLocale, 'vaultSettings.branchMissing')}</span
          >
        </div>{/if}
    </section>

    <section class="panel danger-zone">
      <div>
        <h2>{t($uiLocale, 'vaultSettings.dangerTitle')}</h2>
        <p>{t($uiLocale, 'vaultSettings.dangerDescription')}</p>
      </div>
      <button type="button" class="danger" disabled={deleting} onclick={() => (deleteOpen = true)}>
        {deleting
          ? t($uiLocale, 'vaultSettings.deleting')
          : t($uiLocale, 'vaultSettings.deleteConfig')}
      </button>
    </section>
  {/if}
</main>

<ConfirmDialog
  bind:open={regenerateOpen}
  title={t($uiLocale, 'vaultSettings.regenerateTitle')}
  message={t($uiLocale, 'vaultSettings.regenerateMessage')}
  confirmText={t($uiLocale, 'vaultSettings.regenerateKey')}
  confirmButtonClass="primary"
  onconfirm={generateKey}
/>
<ConfirmDialog
  bind:open={deleteOpen}
  title={t($uiLocale, 'vaultSettings.deleteTitle')}
  message={t($uiLocale, 'vaultSettings.deleteMessage')}
  confirmText={t($uiLocale, 'vaultSettings.deleteConfig')}
  onconfirm={deleteConfig}
/>

<style>
  .settings-page {
    max-width: 880px;
    margin: 0 auto;
    padding: 2rem 1rem 4rem;
  }
  header,
  .section-heading,
  .danger-zone {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
  }
  header {
    margin-bottom: 1.5rem;
  }
  header a {
    flex: 0 0 auto;
    color: #4f46e5;
    font-size: 0.88rem;
    text-decoration: none;
  }
  .eyebrow {
    margin: 0;
    color: #4f46e5;
    font-size: 0.75rem;
    font-weight: 700;
    letter-spacing: 0.1em;
    text-transform: uppercase;
  }
  h1 {
    margin: 0.2rem 0 0.35rem;
    color: #111827;
  }
  header span,
  .section-heading p,
  .danger-zone p {
    color: #6b7280;
  }
  .panel {
    display: grid;
    gap: 0.6rem;
    margin-bottom: 1rem;
    padding: clamp(1rem, 4vw, 1.5rem);
    border: 1px solid #e5e7eb;
    border-radius: 0.9rem;
    background: white;
  }
  h2 {
    margin: 0;
    color: #111827;
    font-size: 1.15rem;
  }
  .section-heading p,
  .danger-zone p {
    margin: 0.35rem 0 0;
    font-size: 0.88rem;
  }
  label {
    margin-top: 0.35rem;
    color: #374151;
    font-size: 0.86rem;
    font-weight: 650;
  }
  input,
  textarea {
    box-sizing: border-box;
    width: 100%;
    border: 1px solid #d1d5db;
    border-radius: 0.6rem;
    padding: 0.72rem 0.8rem;
    color: #111827;
    background: white;
    font: inherit;
  }
  textarea[readonly] {
    resize: vertical;
    background: #f9fafb;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.78rem;
    overflow-wrap: anywhere;
  }
  small {
    color: #6b7280;
  }
  .two-columns {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 1rem;
  }
  .two-columns > div {
    display: grid;
    gap: 0.6rem;
  }
  .actions {
    display: flex;
    justify-content: flex-end;
    margin-top: 0.7rem;
  }
  button {
    border: 0;
    border-radius: 0.6rem;
    padding: 0.68rem 1rem;
    background: #4f46e5;
    color: white;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }
  button.secondary {
    border: 1px solid #c7d2fe;
    background: #eef2ff;
    color: #4338ca;
  }
  button.danger {
    flex: 0 0 auto;
    border: 1px solid #fecaca;
    background: white;
    color: #b91c1c;
  }
  button:disabled {
    cursor: wait;
    opacity: 0.55;
  }
  .notice,
  .test-result,
  .key-instructions {
    margin-bottom: 1rem;
    padding: 0.8rem 1rem;
    border-radius: 0.65rem;
    font-size: 0.88rem;
  }
  .notice.success,
  .test-result.success {
    border: 1px solid #bbf7d0;
    background: #f0fdf4;
    color: #166534;
  }
  .notice.warning,
  .key-instructions {
    border: 1px solid #fde68a;
    background: #fffbeb;
    color: #92400e;
  }
  .test-result.error-result {
    border: 1px solid #fecaca;
    background: #fef2f2;
    color: #b91c1c;
  }
  .test-result {
    display: grid;
    gap: 0.25rem;
    margin: 0;
  }
  .key-meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.75rem;
    color: #4b5563;
    font-size: 0.82rem;
    overflow-wrap: anywhere;
  }
  .danger-zone {
    border-color: #fecaca;
  }
  .loading {
    padding: 3rem;
    color: #6b7280;
    text-align: center;
  }
  @media (max-width: 640px) {
    .settings-page {
      padding: 1rem 0 3rem;
    }
    header,
    .panel {
      border-left: 0;
      border-right: 0;
      border-radius: 0;
    }
    header,
    .section-heading,
    .danger-zone {
      align-items: stretch;
      flex-direction: column;
    }
    header {
      padding: 0 1rem;
    }
    .two-columns {
      grid-template-columns: 1fr;
      gap: 0.6rem;
    }
    .section-heading button,
    .danger-zone button {
      width: 100%;
    }
  }
</style>
