<script>
  import { goto } from '$app/navigation'
  import { page } from '$app/state'
  import { onMount } from 'svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import NoteView from '$lib/components/vault/NoteView.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import VaultTree from '$lib/components/vault/VaultTree.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'

  let tree = $state(/** @type {any} */ (null))
  let note = $state(/** @type {any} */ (null))
  let loadingTree = $state(true)
  let loadingNote = $state(false)
  let error = $state('')
  let notConfigured = $state(false)

  onMount(async () => {
    try {
      tree = (await vaultService.getTree()).root
      const initialPath = page.url.searchParams.get('path')
      if (initialPath) await selectNote(initialPath, false)
    } catch (reason) {
      handleError(reason, 'ノート一覧を読み込めませんでした。')
    } finally {
      loadingTree = false
    }
  })

  async function selectNote(path, updateUrl = true) {
    loadingNote = true
    error = ''
    try {
      note = await vaultService.getNote(path)
      if (updateUrl)
        await goto(`/vault?path=${encodeURIComponent(path)}`, {
          replaceState: true,
          noScroll: true,
        })
    } catch (reason) {
      handleError(reason, 'ノートを読み込めませんでした。')
    } finally {
      loadingNote = false
    }
  }

  async function closeNote() {
    note = null
    await goto('/vault', { replaceState: true, noScroll: true })
  }

  function handleError(reason, fallback) {
    if (isVaultNotConfigured(reason)) notConfigured = true
    else error = getVaultError(reason, fallback)
  }
</script>

<svelte:head><title>ノート | VaultWeb</title></svelte:head>

<main class="vault-page">
  <header class="page-header">
    <div>
      <p>Vault</p>
      <h1>ノート</h1>
    </div>
  </header>
  {#if notConfigured}<VaultNotConfigured />{/if}
  <ErrorMessage bind:error />
  <div class:has-note={note} class="vault-layout">
    <aside class:hidden-mobile={note}>
      {#if loadingTree}<p class="muted">読み込み中…</p>{:else if tree?.children?.length}<VaultTree
          root={tree}
          selectedPath={note?.path || ''}
          onselect={selectNote}
        />{:else}<p class="muted">
          ノートはまだありません。右上の「同期」で vault を取得してください。
        </p>{/if}
    </aside>
    <section class="note-pane">
      {#if loadingNote}<p class="muted loading-note">ノートを読み込み中…</p>{:else if note}<NoteView
          {note}
          onclose={closeNote}
        />{:else}<div class="empty">
          <span>📚</span>
          <h2>ノートを選択してください</h2>
          <p>左のツリーから読みたいファイルを開けます。</p>
        </div>{/if}
    </section>
  </div>
</main>

<style>
  .vault-page {
    max-width: 1400px;
    margin: 0 auto;
    padding: 1.5rem 1rem 3rem;
  }
  .page-header p {
    margin: 0;
    color: #4f46e5;
    font-size: 0.75rem;
    font-weight: 700;
    letter-spacing: 0.1em;
    text-transform: uppercase;
  }
  h1 {
    margin: 0.2rem 0 1rem;
    font-size: 2rem;
    color: #111827;
  }
  .vault-layout {
    display: grid;
    grid-template-columns: minmax(240px, 320px) minmax(0, 1fr);
    gap: 1rem;
    align-items: start;
  }
  aside {
    max-height: calc(100vh - 8rem);
    overflow: auto;
    position: sticky;
    top: 5.5rem;
    background: white;
    border: 1px solid #e5e7eb;
    border-radius: 0.9rem;
    padding: 0.8rem;
  }
  .note-pane {
    min-width: 0;
  }
  .empty {
    display: grid;
    place-items: center;
    min-height: 55vh;
    padding: 2rem;
    text-align: center;
    color: #6b7280;
    background: white;
    border: 1px dashed #d1d5db;
    border-radius: 0.9rem;
  }
  .empty span {
    font-size: 2.5rem;
  }
  .empty h2 {
    margin: 0.5rem 0 0;
    color: #374151;
  }
  .empty p {
    margin: 0.35rem 0;
  }
  .muted {
    color: #6b7280;
    font-size: 0.9rem;
  }
  .loading-note {
    padding: 2rem;
  }
  @media (max-width: 760px) {
    .vault-page {
      padding: 1rem 0 3rem;
    }
    .page-header {
      padding: 0 1rem;
    }
    .vault-layout {
      display: block;
    }
    aside {
      position: static;
      max-height: none;
      border-radius: 0;
      border-left: 0;
      border-right: 0;
    }
    aside.hidden-mobile {
      display: none;
    }
    .empty {
      margin: 0 1rem;
      min-height: 45vh;
    }
  }
</style>
