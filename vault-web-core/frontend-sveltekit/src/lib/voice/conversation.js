/**
 * ElevenLabs Agents（`@elevenlabs/client`）の薄いラッパ。
 *
 * route / component から SDK を直接 import しない。接続の作法（WebRTC・
 * dynamicVariables の渡し方・マイク許可）はこのモジュールに閉じ込める。
 * SDK は重いので、呼び出し側は `await import('$lib/voice/conversation.js')` で
 * 「話す」を押した瞬間に読み込む（CODING_POLICY 11）。
 */
import { Conversation } from '@elevenlabs/client'

/** @typedef {import('@elevenlabs/client').Conversation} VoiceConversation */
/** @typedef {import('@elevenlabs/client').Status} VoiceStatus */
/** @typedef {import('@elevenlabs/client').Mode} VoiceMode */
/** @typedef {import('@elevenlabs/client').Role} VoiceRole */
/** @typedef {import('@elevenlabs/client').DisconnectionDetails} DisconnectionDetails */

/**
 * マイクの利用許可を取る。
 *
 * SDK も内部で `getUserMedia` を呼ぶが、先に取っておくと「許可されなかった」を
 * 接続エラーと区別して案内できる。確認用に開いた track はここで閉じる。
 *
 * @returns {Promise<void>}
 */
export async function requestMicrophoneAccess() {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
    throw new Error(
      'このブラウザではマイクを使えません。HTTPS（または localhost）で開いているか確認してください。'
    )
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    for (const track of stream.getTracks()) track.stop()
  } catch (reason) {
    throw new Error(microphoneErrorMessage(reason))
  }
}

/**
 * @param {any} reason
 * @returns {string}
 */
function microphoneErrorMessage(reason) {
  switch (reason?.name) {
    case 'NotAllowedError':
    case 'SecurityError':
      return 'マイクの使用が許可されませんでした。ブラウザの設定でこのサイトのマイクを許可してから、もう一度お試しください。'
    case 'NotFoundError':
    case 'OverconstrainedError':
      return 'マイクが見つかりません。マイクを接続してからもう一度お試しください。'
    case 'NotReadableError':
      return 'マイクを使用できませんでした。ほかのアプリがマイクを使っていないか確認してください。'
    default:
      return 'マイクを開始できませんでした。もう一度お試しください。'
  }
}

/**
 * 音声対話を開始する。backend の `POST /vault/voice/sessions/` が返した値をそのまま渡す。
 *
 * @param {object} params
 * @param {string} params.conversationToken backend が発行した短命の会話トークン
 * @param {string} params.vaultSession Webhook がユーザーを特定するための使い捨ての値
 * @param {string} [params.firstMessage] Agent の最初の一言を差し替える（再開時に挨拶をやり直さないため）
 * @param {(props: { conversationId: string }) => void} [params.onConnect]
 * @param {(details: DisconnectionDetails) => void} [params.onDisconnect]
 * @param {(message: string, context?: any) => void} [params.onError]
 * @param {(props: { message: string, role: VoiceRole }) => void} [params.onMessage]
 * @param {(props: { mode: VoiceMode }) => void} [params.onModeChange]
 * @param {(props: { status: VoiceStatus }) => void} [params.onStatusChange]
 * @returns {Promise<VoiceConversation>}
 */
export async function startVoiceSession({
  conversationToken,
  vaultSession,
  firstMessage,
  onConnect = () => {},
  onDisconnect = () => {},
  onError = () => {},
  onMessage = () => {},
  onModeChange = () => {},
  onStatusChange = () => {},
}) {
  return await Conversation.startSession({
    conversationToken,
    connectionType: 'webrtc',
    dynamicVariables: { vault_session: vaultSession },
    // Agent 側で first_message の override を許可してある（setup_voice_agent）
    ...(firstMessage !== undefined ? { overrides: { agent: { firstMessage } } } : {}),
    onConnect,
    onDisconnect,
    onError,
    onMessage,
    onModeChange,
    onStatusChange,
  })
}

/**
 * 中断前の会話を、再開した新しい会話の Agent に渡す（返答は起こさない文脈更新）。
 *
 * 「中断」は接続を切る（切っている間は課金されない）ので、Agent 側の会話履歴は
 * 再開時に空になる。直前のやりとりを文脈として渡して、続きから話せるようにする。
 *
 * @param {VoiceConversation} conversation
 * @param {{ role: 'user' | 'agent', text: string }[]} turns 中断前の発言（古い順）
 * @param {number} [limit] 渡す発言数の上限（新しい方から）
 */
export function sendResumeContext(conversation, turns, limit = 8) {
  const recent = turns.slice(-limit)
  if (!recent.length) return
  const lines = recent.map((t) => `${t.role === 'user' ? '利用者' : 'あなた'}: ${t.text}`)
  conversation.sendContextualUpdate(
    `利用者が中断していた会話を再開しました。直前のやりとりは次のとおりです。続きとして対応してください。\n${lines.join('\n')}`
  )
}

/**
 * 接続を閉じる。すでに閉じている場合も含め、例外は握りつぶす
 * （ページ離脱時の後始末で失敗させないため）。
 *
 * @param {VoiceConversation | null} conversation
 * @returns {Promise<void>}
 */
export async function endVoiceSession(conversation) {
  if (!conversation) return
  try {
    await conversation.endSession()
  } catch {
    // 切断済み・接続前に閉じた場合は何もしない
  }
}

/**
 * 切断理由の日本語表示。異常終了だけメッセージを返し、
 * 正常終了（利用者・Agent からの終了）は `''` を返す。
 *
 * @param {DisconnectionDetails} details
 * @returns {string}
 */
export function disconnectionMessage(details) {
  if (details?.reason !== 'error') return ''
  if (/quota_exceeded|run out of credits/i.test(details.message || '')) {
    return 'ElevenLabs のクレジットを使い切りました。プランの更新日まで、または追加購入するまで音声対話は使えません。'
  }
  return details.message
    ? `音声接続が切断されました（${details.message}）`
    : '音声接続が切断されました。通信環境を確認してもう一度お試しください。'
}
