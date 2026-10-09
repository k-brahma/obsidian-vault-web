// 依存なしの小さな CSV パーサ（RFC 4180 相当）。
// 引用符で囲んだフィールド内のカンマ・改行、"" による引用符のエスケープ、CRLF、先頭 BOM を扱う。

/**
 * @param {string} text
 * @returns {string[][]}
 */
export function parseCsv(text) {
  const source = String(text || '').replace(/^﻿/, '')
  /** @type {string[][]} */
  const rows = []
  /** @type {string[]} */
  let row = []
  let field = ''
  let quoted = false
  let i = 0
  while (i < source.length) {
    const char = source[i]
    if (quoted) {
      if (char === '"') {
        if (source[i + 1] === '"') {
          field += '"'
          i += 2
          continue
        }
        quoted = false
      } else {
        field += char
      }
      i += 1
      continue
    }
    if (char === '"' && field === '') {
      quoted = true
    } else if (char === ',') {
      row.push(field)
      field = ''
    } else if (char === '\n' || char === '\r') {
      row.push(field)
      rows.push(row)
      row = []
      field = ''
      if (char === '\r' && source[i + 1] === '\n') i += 1
    } else {
      field += char
    }
    i += 1
  }
  // 末尾に改行がない最終行
  if (field !== '' || row.length) {
    row.push(field)
    rows.push(row)
  }
  return rows
}

/** @param {string} path */
export function isCsvPath(path) {
  return /\.csv$/i.test(String(path || ''))
}
