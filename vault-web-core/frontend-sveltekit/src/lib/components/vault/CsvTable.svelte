<script>
  import { parseCsv } from '$lib/utils/csv.js'

  let { text = '', maxRows = 500 } = $props()

  const parsed = $derived.by(() => {
    // 空行（フィールド 1 つで空）は表示しない
    const rows = parseCsv(text).filter((row) => !(row.length === 1 && row[0] === ''))
    const header = rows[0] || []
    const body = rows.slice(1)
    const columns = Math.max(header.length, ...body.slice(0, maxRows).map((row) => row.length))
    return {
      header,
      rows: body.slice(0, maxRows),
      columns,
      total: body.length,
    }
  })
  const pad = (/** @type {string[]} */ row, /** @type {number} */ columns) =>
    Array.from({ length: columns }, (_, index) => row[index] ?? '')
</script>

{#if !parsed.header.length}
  <p class="empty">（空の CSV です）</p>
{:else}
  <div class="csv-table">
    <table>
      <thead>
        <tr
          >{#each pad(parsed.header, parsed.columns) as cell, index (index)}<th>{cell}</th
            >{/each}</tr
        >
      </thead>
      <tbody>
        {#each parsed.rows as row, rowIndex (rowIndex)}<tr
            >{#each pad(row, parsed.columns) as cell, index (index)}<td>{cell}</td>{/each}</tr
          >{/each}
      </tbody>
    </table>
  </div>
  <p class="count">
    {parsed.total}行{#if parsed.total > parsed.rows.length}（先頭 {parsed.rows.length} 行を表示。…以下省略）{/if}
  </p>
{/if}

<style>
  .csv-table {
    max-width: 100%;
    overflow-x: auto;
    border: 1px solid #e5e7eb;
    border-radius: 0.5rem;
  }
  table {
    border-collapse: collapse;
    font-size: 0.82rem;
    min-width: 100%;
  }
  th,
  td {
    padding: 0.4rem 0.6rem;
    border-bottom: 1px solid #e5e7eb;
    text-align: left;
    vertical-align: top;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    min-width: 6rem;
    max-width: 28rem;
  }
  th {
    position: sticky;
    top: 0;
    background: #f9fafb;
    color: #374151;
    font-weight: 600;
  }
  tbody tr:nth-child(even) td {
    background: #fcfcfd;
  }
  .count,
  .empty {
    margin: 0.6rem 0 0;
    color: #6b7280;
    font-size: 0.78rem;
  }
</style>
