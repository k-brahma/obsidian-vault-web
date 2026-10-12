<script>
  import { goto } from '$app/navigation'
  import { page } from '$app/state'
  import { onMount } from 'svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import SearchField from '$lib/components/common/SearchField.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'

  let q = $state('')
  let results = $state([])
  let searched = $state(false)
  let loading = $state(false)
  let error = $state('')
  let notConfigured = $state(false)

  onMount(() => {
    q = page.url.searchParams.get('q') || ''
    if (q.trim()) void search(false)
  })

  async function search(updateUrl = true) {
    const query = q.trim()
    if (!query || loading) return
    loading = true
    error = ''
    if (updateUrl)
      await goto(`/search?q=${encodeURIComponent(query)}`, { replaceState: true, noScroll: true })
    try {
      results = (await vaultService.search(query, 20)).results || []
      searched = true
    } catch (reason) {
      if (isVaultNotConfigured(reason)) notConfigured = true
      else error = getVaultError(reason, '検索に失敗しました。')
    } finally {
      loading = false
    }
  }

  function handleKeydown(event) {
    if (event.key === 'Enter') void search()
  }
  function clear() {
    results = []
    searched = false
    void goto('/search', { replaceState: true })
  }
</script>

<svelte:head><title>検索 | VaultWeb</title></svelte:head>
<main class="search-page">
  <header>
    <p>Search</p>
    <h1>ノートを検索</h1>
    <span>タイトルと本文から必要な情報を探します。</span>
  </header>
  <section class="search-box">
    <SearchField
      id="vault-search"
      label="検索"
      bind:value={q}
      placeholder="キーワードを入力"
      clearable
      clearTitle="検索語を消去"
      onkeydown={handleKeydown}
      onclear={clear}
    >
      {#snippet after()}<button
          type="button"
          onclick={() => search()}
          disabled={!q.trim() || loading}>{loading ? '検索中…' : '検索'}</button
        >{/snippet}
    </SearchField>
  </section>
  {#if notConfigured}<VaultNotConfigured />{/if}
  <ErrorMessage bind:error />
  {#if searched}
    <p class="count">{results.length} 件の結果</p>
    {#if results.length}
      <div class="results">
        {#each results as result, index (`${result.path}#${result.heading ?? ''}#${index}`)}<a
            class="result"
            href={`/vault/note?path=${encodeURIComponent(result.path)}`}
            ><div class="result-title">
              <h2>{result.title}</h2>
              <span>{Math.round((result.score || 0) * 100)}%</span>
            </div>
            <p class="path">{result.path}</p>
            {#if result.heading}<p class="heading">{result.heading}</p>{/if}
            <p class="snippet">{result.snippet}</p></a
          >{/each}
      </div>
    {:else}<div class="empty">該当するノートはありません。</div>{/if}
  {/if}
</main>

<style>
  .search-page {
    max-width: 900px;
    margin: 0 auto;
    padding: 2rem 1rem 4rem;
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
    margin: 0.2rem 0 0.35rem;
    font-size: 2rem;
    color: #111827;
  }
  header span {
    color: #6b7280;
  }
  .search-box {
    margin: 1.5rem 0 1rem;
    padding: 1rem;
    background: white;
    border: 1px solid #e5e7eb;
    border-radius: 0.8rem;
  }
  .search-box button {
    border: 0;
    border-radius: 0.5rem;
    padding: 0.58rem 1rem;
    background: #4f46e5;
    color: white;
    font: inherit;
    font-weight: 650;
    cursor: pointer;
  }
  .search-box button:disabled {
    opacity: 0.5;
  }
  .count {
    color: #6b7280;
    font-size: 0.85rem;
  }
  .results {
    display: grid;
    gap: 0.75rem;
  }
  .result {
    display: block;
    padding: 1rem 1.1rem;
    border: 1px solid #e5e7eb;
    border-radius: 0.8rem;
    background: white;
    color: inherit;
    text-decoration: none;
    transition: 0.15s ease;
  }
  .result:hover {
    border-color: #a5b4fc;
    transform: translateY(-1px);
    box-shadow: 0 6px 18px rgba(15, 23, 42, 0.06);
  }
  .result-title {
    display: flex;
    justify-content: space-between;
    gap: 1rem;
  }
  .result h2 {
    margin: 0;
    color: #111827;
    font-size: 1.05rem;
  }
  .result-title span {
    color: #4f46e5;
    font-size: 0.75rem;
  }
  .path {
    margin: 0.3rem 0;
    color: #9ca3af;
    font-size: 0.75rem;
    overflow-wrap: anywhere;
  }
  .heading {
    margin: 0.65rem 0 0.2rem;
    color: #4f46e5;
    font-size: 0.83rem;
    font-weight: 650;
  }
  .snippet {
    margin: 0.35rem 0 0;
    color: #4b5563;
    line-height: 1.6;
  }
  .empty {
    padding: 3rem 1rem;
    text-align: center;
    color: #6b7280;
    background: white;
    border: 1px dashed #d1d5db;
    border-radius: 0.8rem;
  }
  @media (max-width: 480px) {
    .search-page {
      padding: 1rem 0.75rem 3rem;
    }
    .search-box {
      margin-left: -0.75rem;
      margin-right: -0.75rem;
      border-radius: 0;
      border-left: 0;
      border-right: 0;
    }
  }
</style>
