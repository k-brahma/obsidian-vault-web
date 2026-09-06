function escapeHtml(value) {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;')
}

/** Markdown 中の Obsidian wikilink を VaultWeb のノートリンクへ変換する。 */
export function convertWikilinks(content = '') {
  return content.replace(/\[\[([^\]\n]+)\]\]/g, (match, inner) => {
    const [targetPart, alias] = inner.split('|', 2)
    const name = targetPart.split('#', 1)[0].trim()
    if (!name) return match
    const label = (alias || targetPart).trim()
    return `<a href="/vault/note?name=${encodeURIComponent(name)}">${escapeHtml(label)}</a>`
  })
}
