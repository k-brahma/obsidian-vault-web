<script>
  import { onMount } from 'svelte'
  import { isCsvPath } from '$lib/utils/csv.js'

  let { root, selectedPath = '', onselect = () => {} } = $props()
  let openPaths = $state(new Set())
  const storageKey = 'vault-web.vault.open-directories'

  onMount(() => {
    try {
      openPaths = new Set(JSON.parse(localStorage.getItem(storageKey) || '[]'))
    } catch {
      openPaths = new Set()
    }
  })

  /** CSV は表として開くので別のアイコンにする */
  const fileIcon = (/** @type {string} */ name) => (isCsvPath(name) ? '📊' : '📄')

  function toggle(path) {
    const next = new Set(openPaths)
    if (next.has(path)) next.delete(path)
    else next.add(path)
    openPaths = next
    localStorage.setItem(storageKey, JSON.stringify([...next]))
  }
</script>

{#snippet branch(nodes)}
  <ul>
    {#each nodes || [] as node (node.path)}
      <li>
        {#if node.type === 'dir'}
          <button
            class="tree-row directory"
            type="button"
            onclick={() => toggle(node.path)}
            aria-expanded={openPaths.has(node.path)}
          >
            <span aria-hidden="true">{openPaths.has(node.path) ? '▾' : '▸'}</span><span
              >{node.name}</span
            >
          </button>
          {#if openPaths.has(node.path)}{@render branch(node.children)}{/if}
        {:else}
          <button
            class:active={selectedPath === node.path}
            class="tree-row file"
            type="button"
            onclick={() => onselect(node.path)}
          >
            <span aria-hidden="true">{fileIcon(node.name)}</span><span
              >{node.title || node.name.replace(/\.md$/i, '')}</span
            >
          </button>
        {/if}
      </li>
    {/each}
  </ul>
{/snippet}

<nav class="vault-tree" aria-label="ノートツリー">{@render branch(root?.children)}</nav>

<style>
  .vault-tree {
    min-width: 0;
  }
  ul {
    list-style: none;
    margin: 0;
    padding-left: 1rem;
  }
  .vault-tree > :global(ul) {
    padding-left: 0;
  }
  li {
    margin: 0.15rem 0;
  }
  .tree-row {
    width: 100%;
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border: 0;
    border-radius: 0.45rem;
    padding: 0.48rem 0.55rem;
    background: transparent;
    color: #374151;
    font: inherit;
    font-size: 0.88rem;
    text-align: left;
    cursor: pointer;
  }
  .tree-row span:last-child {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .tree-row:hover {
    background: #f3f4f6;
  }
  .tree-row.active {
    background: #eef2ff;
    color: #4338ca;
    font-weight: 600;
  }
  .directory {
    font-weight: 600;
    color: #1f2937;
  }
</style>
