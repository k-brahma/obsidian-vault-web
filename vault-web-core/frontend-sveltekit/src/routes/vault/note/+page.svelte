<script>
  import { page } from '$app/state'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import NoteView from '$lib/components/vault/NoteView.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'

  let note = $state(/** @type {any} */ (null))
  let loading = $state(true)
  let notFound = $state(false)
  let error = $state('')
  let notConfigured = $state(false)

  // ノート本文の wikilink は同じルート（/vault/note?name=...）へ遷移するため、
  // onMount では 2 回目以降の遷移でノートが読み直されない。クエリ文字列を追跡して
  // 変わるたびに取得し直す。遷移が連続したときは最後の要求だけを採用する。
  let requestId = 0

  async function loadNote(path, name) {
    const id = ++requestId
    loading = true
    notFound = false
    error = ''
    notConfigured = false
    note = null
    if (!path && !name) {
      notFound = true
      loading = false
      return
    }
    try {
      const resolvedPath = path || (await vaultService.resolve(name)).path
      const loaded = await vaultService.getNote(resolvedPath)
      if (id !== requestId) return
      note = loaded
    } catch (reason) {
      if (id !== requestId) return
      if (isVaultNotConfigured(reason)) notConfigured = true
      else if (reason?.response?.status === 404) notFound = true
      else error = getVaultError(reason, 'ノートを読み込めませんでした。')
    } finally {
      if (id === requestId) loading = false
    }
  }

  $effect(() => {
    const path = page.url.searchParams.get('path')
    const name = page.url.searchParams.get('name')
    void loadNote(path, name)
  })
</script>

<svelte:head><title>{note?.title || 'ノート'} | VaultWeb</title></svelte:head>
<main class="note-page">
  {#if loading}<p>読み込み中…</p>{:else if notConfigured}<VaultNotConfigured
    />{:else if notFound}<section class="not-found">
      <h1>ノートが見つかりません</h1>
      <p>名前やパスが変更された可能性があります。</p>
      <a href="/search">検索する</a>
    </section>{:else if error}<ErrorMessage bind:error autoHide={false} />{:else if note}<NoteView
      {note}
      onclose={() => history.back()}
    />{/if}
</main>

<style>
  .note-page {
    max-width: 980px;
    margin: 0 auto;
    padding: 1.5rem 1rem 4rem;
  }
  .not-found {
    padding: 3rem 1rem;
    text-align: center;
    background: white;
    border-radius: 1rem;
    border: 1px solid #e5e7eb;
  }
  .not-found h1 {
    color: #111827;
  }
  .not-found p {
    color: #6b7280;
  }
  .not-found a {
    display: inline-block;
    margin-top: 0.6rem;
    padding: 0.65rem 1rem;
    border-radius: 0.55rem;
    background: #4f46e5;
    color: white;
    text-decoration: none;
  }
  @media (max-width: 640px) {
    .note-page {
      padding: 1rem 0 3rem;
    }
    .not-found {
      margin: 0 1rem;
    }
  }
</style>
