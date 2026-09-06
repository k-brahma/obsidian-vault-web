<script>
  import { goto } from '$app/navigation'
  import { onMount } from 'svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'

  let threads = $state(/** @type {any[]} */ ([]))
  let loading = $state(true)
  let creating = $state(false)
  let error = $state('')
  let notConfigured = $state(false)

  onMount(load)
  async function load() {
    try {
      threads = (await vaultService.listThreads()).sort(
        (a, b) => new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime()
      )
    } catch (reason) {
      handleError(reason, '相談一覧を読み込めませんでした。')
    } finally {
      loading = false
    }
  }
  async function create() {
    if (creating) return
    creating = true
    error = ''
    try {
      const thread = await vaultService.createThread('')
      await goto(`/chat/${thread.id}`)
    } catch (reason) {
      handleError(reason, '新しい相談を作成できませんでした。')
      creating = false
    }
  }
  function handleError(reason, fallback) {
    if (isVaultNotConfigured(reason)) notConfigured = true
    else error = getVaultError(reason, fallback)
  }
  function formatDate(value) {
    return value
      ? new Intl.DateTimeFormat('ja-JP', { dateStyle: 'medium', timeStyle: 'short' }).format(
          new Date(value)
        )
      : ''
  }
</script>

<svelte:head><title>AI相談 | VaultWeb</title></svelte:head>
<main class="chat-list-page">
  <header>
    <div>
      <p>AI concierge</p>
      <h1>AI相談</h1>
      <span>vault の内容を根拠に、一緒に考えます。</span>
    </div>
    <button type="button" onclick={create} disabled={creating}
      >{creating ? '作成中…' : '＋ 新しい相談'}</button
    >
  </header>
  {#if notConfigured}<VaultNotConfigured />{/if}
  <ErrorMessage bind:error />
  {#if loading}<p class="muted">読み込み中…</p>{:else if threads.length}<div class="threads">
      {#each threads as thread (thread.id)}<a href={`/chat/${thread.id}`}
          ><div>
            <h2>{thread.title || '新しい相談'}</h2>
            <p>{formatDate(thread.updated_at)}</p>
          </div>
          <span>{thread.message_count} 件 ›</span></a
        >{/each}
    </div>{:else}<section class="empty">
      <span>💬</span>
      <h2>相談を始めましょう</h2>
      <p>過去のノートを横断して、考えの整理や振り返りを手伝います。</p>
      <button type="button" onclick={create}>新しい相談</button>
    </section>{/if}
</main>

<style>
  .chat-list-page {
    max-width: 900px;
    margin: 0 auto;
    padding: 2rem 1rem 4rem;
  }
  header {
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: 1rem;
    margin-bottom: 1.5rem;
  }
  header p {
    margin: 0;
    color: #4f46e5;
    font-size: 0.75rem;
    font-weight: 700;
    letter-spacing: 0.1em;
    text-transform: uppercase;
  }
  h1 {
    margin: 0.2rem 0 0.3rem;
    color: #111827;
  }
  header span,
  .muted {
    color: #6b7280;
  }
  button {
    border: 0;
    border-radius: 0.6rem;
    padding: 0.7rem 1rem;
    background: #4f46e5;
    color: white;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
    white-space: nowrap;
  }
  button:disabled {
    opacity: 0.5;
  }
  .threads {
    display: grid;
    gap: 0.7rem;
  }
  .threads a {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    padding: 1rem 1.15rem;
    background: white;
    border: 1px solid #e5e7eb;
    border-radius: 0.75rem;
    color: inherit;
    text-decoration: none;
  }
  .threads a:hover {
    border-color: #a5b4fc;
  }
  .threads h2 {
    margin: 0;
    color: #111827;
    font-size: 1rem;
  }
  .threads p {
    margin: 0.35rem 0 0;
    color: #9ca3af;
    font-size: 0.78rem;
  }
  .threads > a > span {
    color: #6b7280;
    font-size: 0.85rem;
  }
  .empty {
    padding: 4rem 1rem;
    text-align: center;
    border: 1px dashed #d1d5db;
    border-radius: 1rem;
    background: white;
    color: #6b7280;
  }
  .empty > span {
    font-size: 2.5rem;
  }
  .empty h2 {
    color: #374151;
  }
  .empty button {
    margin-top: 0.75rem;
  }
  @media (max-width: 560px) {
    .chat-list-page {
      padding: 1rem 0.75rem 3rem;
    }
    header {
      align-items: stretch;
      flex-direction: column;
    }
    header button {
      width: 100%;
    }
  }
</style>
