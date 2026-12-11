<script>
  import { onMount } from 'svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { t, uiLocale } from '$lib/i18n.js'
  import {
    getVaultError,
    isCaptureNotPushed,
    isVaultNotConfigured,
    vaultService,
  } from '$lib/services/vaultService.js'

  let title = $state('')
  let body = $state('')
  let saving = $state(false)
  let error = $state('')
  let saved = $state(/** @type {any} */ (null))
  // サーバには commit 済みで、GitHub への push だけ残っている（次の同期で送る）
  let savedNotPushed = $state(false)
  let notConfigured = $state(false)

  onMount(async () => {
    try {
      const status = await vaultService.getStatus()
      notConfigured = status.configured === false
    } catch (reason) {
      error = getVaultError(reason, t($uiLocale, 'vaultSettings.statusFailed'))
    }
  })

  async function submit() {
    if (!body.trim() || saving) return
    saving = true
    error = ''
    saved = null
    savedNotPushed = false
    try {
      saved = await vaultService.capture({ title: title.trim(), body: body.trim() })
      title = ''
      body = ''
    } catch (reason) {
      if (isVaultNotConfigured(reason)) notConfigured = true
      else if (isCaptureNotPushed(reason)) {
        // 入力を残すと、もう一度保存したときに同じメモがもう 1 件できてしまう
        savedNotPushed = true
        title = ''
        body = ''
      } else error = getVaultError(reason, '保存に失敗しました。')
    } finally {
      saving = false
    }
  }

  function handleKeydown(event) {
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault()
      void submit()
    }
  }
</script>

<svelte:head><title>保存 | VaultWeb</title></svelte:head>

<main class="page-shell">
  <section class="capture-card">
    <p class="eyebrow">Quick capture</p>
    <h1>メモを保存</h1>
    <p class="lead">思いついた内容を Inbox にすばやく残します。</p>
    {#if notConfigured}<VaultNotConfigured />{/if}
    <ErrorMessage bind:error />
    {#if saved}
      <div class="success" role="status">
        <strong>保存しました</strong>
        <span>{saved.path}</span>
        {#if saved.github_url}<a href={saved.github_url} target="_blank" rel="noopener noreferrer"
            >GitHub で開く</a
          >{/if}
      </div>
    {/if}
    {#if savedNotPushed}
      <div class="pending" role="status">
        <strong>サーバーには保存しました</strong>
        <span
          >GitHub
          への送信だけできませんでした。右上の「同期」を押すと送信します（もう一度保存する必要はありません）。</span
        >
      </div>
    {/if}
    <form
      onsubmit={(event) => {
        event.preventDefault()
        void submit()
      }}
    >
      <label for="capture-title">タイトル（任意）</label>
      <input
        id="capture-title"
        bind:value={title}
        maxlength="100"
        placeholder="例: 次回確認したいこと"
        disabled={saving}
      />
      <label for="capture-body">本文</label>
      <textarea
        id="capture-body"
        bind:value={body}
        onkeydown={handleKeydown}
        rows="12"
        placeholder="Markdownで入力できます"
        disabled={saving}
      ></textarea>
      <div class="form-footer">
        <span>Ctrl / ⌘ + Enter でも保存</span><button
          type="submit"
          disabled={!body.trim() || saving}>{saving ? '保存中…' : '保存する'}</button
        >
      </div>
    </form>
  </section>
</main>

<style>
  .page-shell {
    max-width: 780px;
    margin: 0 auto;
    padding: 2rem 1rem 4rem;
  }
  .capture-card {
    background: white;
    border: 1px solid #e5e7eb;
    border-radius: 1rem;
    padding: clamp(1.1rem, 4vw, 2rem);
    box-shadow: 0 10px 30px rgba(15, 23, 42, 0.05);
  }
  .eyebrow {
    margin: 0 0 0.35rem;
    color: #4f46e5;
    font-weight: 700;
    font-size: 0.75rem;
    letter-spacing: 0.1em;
    text-transform: uppercase;
  }
  h1 {
    margin: 0;
    color: #111827;
    font-size: clamp(1.7rem, 6vw, 2.25rem);
  }
  .lead {
    color: #6b7280;
    margin: 0.5rem 0 1.5rem;
  }
  form {
    display: grid;
    gap: 0.6rem;
  }
  label {
    margin-top: 0.55rem;
    color: #374151;
    font-size: 0.88rem;
    font-weight: 650;
  }
  input,
  textarea {
    box-sizing: border-box;
    width: 100%;
    border: 1px solid #d1d5db;
    border-radius: 0.65rem;
    padding: 0.78rem 0.85rem;
    background: #fff;
    color: #111827;
    font: inherit;
  }
  textarea {
    resize: vertical;
    line-height: 1.6;
    min-height: 14rem;
  }
  input:focus,
  textarea:focus {
    outline: 0;
    border-color: #6366f1;
    box-shadow: 0 0 0 3px #e0e7ff;
  }
  .form-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    margin-top: 0.8rem;
  }
  .form-footer span {
    color: #9ca3af;
    font-size: 0.78rem;
  }
  button {
    border: 0;
    border-radius: 0.6rem;
    padding: 0.72rem 1.2rem;
    background: #4f46e5;
    color: white;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }
  button:disabled {
    cursor: not-allowed;
    opacity: 0.55;
  }
  .success {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem 0.9rem;
    align-items: center;
    padding: 0.8rem 1rem;
    margin-bottom: 1rem;
    border: 1px solid #bbf7d0;
    border-radius: 0.6rem;
    background: #f0fdf4;
    color: #166534;
    font-size: 0.86rem;
    overflow-wrap: anywhere;
  }
  .pending {
    display: grid;
    gap: 0.3rem;
    padding: 0.8rem 1rem;
    margin-bottom: 1rem;
    border: 1px solid #fde68a;
    border-radius: 0.6rem;
    background: #fffbeb;
    color: #92400e;
    font-size: 0.86rem;
  }
  .success a {
    color: #166534;
    font-weight: 700;
  }
  @media (max-width: 480px) {
    .page-shell {
      padding: 1rem 0 3rem;
    }
    .capture-card {
      border-radius: 0;
      border-left: 0;
      border-right: 0;
    }
    .form-footer {
      align-items: stretch;
      flex-direction: column;
    }
    .form-footer button {
      width: 100%;
    }
  }
</style>
