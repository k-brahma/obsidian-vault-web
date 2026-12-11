import api, { apiFetch } from '$lib/api.js'
import { dedupeSources, parseSseBlock } from '$lib/utils/chatStream.js'

const base = '/vault'
const noop = /** @type {(value: any) => void} */ (() => {})

function query(params) {
  return { params }
}

function errorMessage(error) {
  return error?.response?.data?.detail || error?.message || '通信に失敗しました。'
}

export const vaultService = {
  async getStatus() {
    return (await api.get(`${base}/status/`)).data
  },

  async getConfig() {
    return (await api.get(`${base}/config/`)).data
  },

  async updateConfig(config) {
    return (await api.put(`${base}/config/`, config)).data
  },

  async generateDeployKey() {
    return (await api.post(`${base}/config/deploy-key/`)).data
  },

  async testConfig() {
    return (await api.post(`${base}/config/test/`)).data
  },

  async deleteConfig() {
    await api.delete(`${base}/config/`)
  },

  async sync() {
    return (await api.post(`${base}/sync/`)).data
  },

  async getTree() {
    return (await api.get(`${base}/tree/`)).data
  },

  async getNote(path) {
    return (await api.get(`${base}/notes/`, query({ path }))).data
  },

  async resolve(name) {
    return (await api.get(`${base}/resolve/`, query({ name }))).data
  },

  async search(q, limit = 20) {
    return (await api.get(`${base}/search/`, query({ q, limit }))).data
  },

  async capture({ title, body }) {
    return (await api.post(`${base}/capture/`, { title, body })).data
  },

  /**
   * 音声対話（ElevenLabs Agents）を 1 回始めるための接続情報を取る。
   * `{ conversation_token, vault_session, expires_at, agent_id }` を返す。
   */
  async createVoiceSession() {
    return (await api.post(`${base}/voice/sessions/`)).data
  },

  /**
   * ElevenLabs のクレジット残高（サーバの API キーの枠）を取る。
   * `{ tier, used, limit, remaining, resets_at }` を返す。キャッシュしない。
   */
  async getVoiceCredits() {
    return (await api.get(`${base}/voice/credits/`)).data
  },

  async listThreads() {
    return (await api.get(`${base}/chat/threads/`)).data
  },

  async createThread(title = '') {
    return (await api.post(`${base}/chat/threads/`, { title })).data
  },

  async getThread(id) {
    return (await api.get(`${base}/chat/threads/${id}/`)).data
  },

  async deleteThread(id) {
    await api.delete(`${base}/chat/threads/${id}/`)
  },

  /**
   * assistant 発言の読み上げ音声（audio/mpeg）を Blob で返す。
   * 初回は backend が ElevenLabs で合成して保存し、2 回目以降は保存済みを返す。
   */
  async fetchSpeech(threadId, messageId) {
    const response = await apiFetch(
      `${base}/chat/threads/${threadId}/messages/${messageId}/speech/`,
      { method: 'POST' }
    )
    if (!response.ok) {
      let detail = `HTTP ${response.status}`
      try {
        detail = (await response.json()).detail || detail
      } catch {
        // JSON でないエラー応答はステータスを使う
      }
      throw Object.assign(new Error(detail), { status: response.status, detail })
    }
    return await response.blob()
  },

  async streamMessage(
    threadId,
    message,
    { onSources = noop, onTool = noop, onDelta = noop, onDone = noop, onError = noop } = {}
  ) {
    try {
      const response = await apiFetch(`${base}/chat/threads/${threadId}/messages/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message }),
      })

      if (!response.ok) {
        let detail = `HTTP ${response.status}`
        try {
          detail = (await response.json()).detail || detail
        } catch {
          // JSON でないエラー応答はステータスを使う
        }
        const requestError = Object.assign(new Error(detail), {
          status: response.status,
          detail,
        })
        throw requestError
      }

      if (!response.body) throw new Error('ストリームを開始できませんでした。')

      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let streamEnded = false

      const consume = (block) => {
        const event = parseSseBlock(block)
        if (!event) return
        // sources は検索のたびに複数回届きうる。最新の一覧で置き換える
        if (event.sources) onSources(dedupeSources(event.sources))
        if (event.tool) onTool(event.tool)
        if (event.delta) onDelta(event.delta)
        if (event.done) {
          streamEnded = true
          onDone(event)
        }
        if (event.error) {
          streamEnded = true
          onError(event.error)
        }
      }

      while (true) {
        const { value, done } = await reader.read()
        buffer += decoder.decode(value, { stream: !done }).replace(/\r\n/g, '\n')
        const blocks = buffer.split('\n\n')
        buffer = blocks.pop() || ''
        for (const block of blocks) consume(block)
        if (streamEnded) {
          await reader.cancel()
          return
        }
        if (done) break
      }
      if (buffer.trim()) consume(buffer)
    } catch (error) {
      onError(errorMessage(error))
      throw error
    }
  },
}

// backend が返す定型 detail の日本語表示（それ以外の detail はそのまま出す）
const KNOWN_DETAILS = {
  'sync already running': '同期または保存を実行中です。しばらく待ってからやり直してください。',
  'vault not configured': 'vault が未設定です。Vault 設定から接続情報を登録してください。',
  'title too long': 'タイトルが長すぎます（100 文字まで）。',
  'too many requests': '操作が多すぎます。しばらく待ってからやり直してください。',
  'speech not configured': '読み上げが未設定です（ELEVENLABS_API_KEY）。',
  'speech synthesis failed': '音声の生成に失敗しました。しばらくしてからやり直してください。',
  'nothing to read aloud': 'この回答には読み上げる本文がありません。',
  'voice not configured': '音声対話が未設定です（ELEVENLABS_AGENT_ID など）。',
  'voice session failed': '音声対話を開始できませんでした。しばらくしてからやり直してください。',
  'credits unavailable': '残高を取得できませんでした。',
}

export function getVaultError(error, fallback = '処理に失敗しました。') {
  const detail = error?.response?.data?.detail || error?.detail || ''
  if (detail && KNOWN_DETAILS[detail]) return KNOWN_DETAILS[detail]
  return detail || error?.message || fallback
}

// capture がサーバ上の commit までは済み、push だけ失敗したときの detail（API_CONTRACT §4）
const CAPTURE_NOT_PUSHED_DETAIL = 'the note was committed locally but could not be pushed'

export function isCaptureNotPushed(error) {
  const status = error?.response?.status ?? error?.status
  const detail = error?.response?.data?.detail ?? error?.detail
  return status === 502 && detail === CAPTURE_NOT_PUSHED_DETAIL
}

export function isVaultNotConfigured(error) {
  const status = error?.response?.status ?? error?.status
  const detail = error?.response?.data?.detail ?? error?.detail ?? error?.message
  return status === 409 && detail === 'vault not configured'
}

export default vaultService
