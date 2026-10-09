<script>
  import MarkdownContent from '$lib/components/common/MarkdownContent.svelte'
  import CsvTable from '$lib/components/vault/CsvTable.svelte'
  import { isCsvPath } from '$lib/utils/csv.js'
  import { convertWikilinks } from '$lib/utils/wikilink.js'

  let { note, onclose = () => {} } = $props()
  const isCsv = $derived(isCsvPath(note?.path))
  const renderedBody = $derived(isCsv ? '' : convertWikilinks(note?.body || ''))
</script>

{#if note}
  <article class="note-view">
    <header>
      <div class="heading">
        <p class="path">{note.path}</p>
        <h2>{note.title}</h2>
      </div>
      <div class="actions">
        {#if note.github_url}
          <a href={note.github_url} target="_blank" rel="noopener noreferrer">GitHub で開く</a>
        {/if}
        <button type="button" onclick={() => onclose()}>閉じる</button>
      </div>
    </header>
    {#if isCsv}
      <CsvTable text={note.body ?? note.content ?? ''} />
    {:else}
      <MarkdownContent content={renderedBody} variant="document" />
    {/if}
  </article>
{/if}

<style>
  .note-view {
    min-width: 0;
    background: white;
    border: 1px solid #e5e7eb;
    border-radius: 0.9rem;
    padding: 1.25rem;
  }
  header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 1rem;
    border-bottom: 1px solid #e5e7eb;
    padding-bottom: 1rem;
    margin-bottom: 1.25rem;
  }
  .heading {
    min-width: 0;
  }
  .path {
    margin: 0 0 0.35rem;
    color: #6b7280;
    font-size: 0.78rem;
    overflow-wrap: anywhere;
  }
  h2 {
    margin: 0;
    color: #111827;
    font-size: 1.35rem;
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    flex-shrink: 0;
  }
  a,
  button {
    border: 1px solid #c7d2fe;
    border-radius: 0.5rem;
    padding: 0.5rem 0.7rem;
    background: #fff;
    color: #4338ca;
    font: inherit;
    font-size: 0.82rem;
    text-decoration: none;
    cursor: pointer;
    white-space: nowrap;
  }
  @media (max-width: 640px) {
    .note-view {
      padding: 1rem;
      border-radius: 0;
      border-left: 0;
      border-right: 0;
    }
    header {
      flex-direction: column;
    }
    .actions {
      width: 100%;
    }
  }
</style>
