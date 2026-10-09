// AI 相談の SSE を扱う小さな純関数群（vaultService.streamMessage と chat 画面で共有）

/**
 * SSE の 1 ブロック（空行区切り）から `data:` 行を取り出して JSON にする。
 * data 行がなければ null。
 * @param {string} block
 */
export function parseSseBlock(block) {
  const data = block
    .split('\n')
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).trimStart())
    .join('\n')
  if (!data) return null
  return JSON.parse(data)
}

/**
 * 根拠ノートの一覧を path + heading で重複除去する（先に出た順を保つ）。
 * `sources` イベントは複数回届きうるため、届くたびにこの結果で置き換える。
 * @param {any[]} sources
 */
export function dedupeSources(sources) {
  if (!Array.isArray(sources)) return []
  const seen = new Set()
  const result = []
  for (const source of sources) {
    if (!source?.path) continue
    const key = `${source.path}\u0000${source.heading || ''}`
    if (seen.has(key)) continue
    seen.add(key)
    result.push(source)
  }
  return result
}

const TOOL_ICONS = {
  search_vault: '🔍',
  read_note: '📄',
  list_dir: '📁',
}

/** @param {string} name */
export function toolIcon(name) {
  return TOOL_ICONS[name] || '🔧'
}

/**
 * `tool` イベントを手順一覧に反映した新しい配列を返す。
 * - start: 1 行追加する
 * - done: 同じ name で start のままの行を古い順に探して更新する（N 番目の start と N 番目の done を対にする）。
 *   同じ label の行があればそちらを優先する。見つからなければ done の行として追加する。
 * @param {Array<{name: string, label: string, detail?: string, status: string}>} activity
 * @param {{name?: string, status?: string, label?: string, detail?: string}} tool
 */
export function applyToolEvent(activity, tool) {
  if (!tool || typeof tool !== 'object') return activity
  const name = String(tool.name || '')
  const label = String(tool.label || name || 'ツール')
  const detail = tool.detail ? String(tool.detail) : ''
  if (tool.status !== 'done') {
    return [...activity, { name, label, detail, status: 'start' }]
  }
  const pending = (/** @type {any} */ item) => item.name === name && item.status === 'start'
  let index = activity.findIndex((item) => pending(item) && item.label === label)
  if (index < 0) index = activity.findIndex(pending)
  if (index < 0) return [...activity, { name, label, detail, status: 'done' }]
  return activity.map((item, i) =>
    i === index ? { ...item, detail: detail || item.detail, status: 'done' } : item
  )
}

/**
 * ストリームが終わった時点で start のまま残った行を「中断」にする。
 * @param {Array<{status: string}>} activity
 */
export function finishActivity(activity) {
  if (!activity.some((item) => item.status === 'start')) return activity
  return activity.map((item) =>
    item.status === 'start' ? { ...item, status: 'incomplete' } : item
  )
}
