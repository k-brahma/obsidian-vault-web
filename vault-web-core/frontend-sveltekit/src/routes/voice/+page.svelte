<script>
  import { onDestroy, onMount, tick } from 'svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'

  /** @typedef {import('@elevenlabs/client').Conversation} VoiceConversation */
  /** @typedef {import('@elevenlabs/client').Status} VoiceStatus */
  /** @typedef {import('@elevenlabs/client').Mode} VoiceMode */

  let loading = $state(true)
  let voiceEnabled = $state(false)
  let notConfigured = $state(false)
  let error = $state('')

  let status = $state(/** @type {VoiceStatus} */ ('disconnected'))
  let mode = $state(/** @type {VoiceMode} */ ('listening'))
  let elapsed = $state(0)
  /** 中断中か。接続は切ってあり（課金なし）、会話の文字と経過時間だけ残している */
  let paused = $state(false)
  /** エラーではない知らせ（無音で自動終了した、など） */
  let notice = $state('')
  let turns = $state(/** @type {{ id: number, role: 'user' | 'agent', text: string }[]} */ ([]))
  let transcript = $state(/** @type {HTMLElement | null} */ (null))

  /** @typedef {{ tier?: string, used?: number, limit?: number, remaining?: number, resets_at?: string }} VoiceCredits */

  /** ElevenLabs の残クレジット。付随情報なので、取れなくても会話は妨げない */
  let credits = $state(/** @type {VoiceCredits | null} */ (null))
  /** 残高そのものが未設定（503）。行ごと出さない */
  let creditsOff = $state(false)
  /** 残高を読めなかった（502 など）。小さく添えるだけ */
  let creditsFailed = $state(false)
  /** 会話を始めた時点の `used`。終了後の値との差を「この会話で −N」と出す */
  let usedAtStart = $state(/** @type {number | null} */ (null))
  /** この会話で消費したクレジット（差が取れないときは null） */
  let spent = $state(/** @type {number | null} */ (null))

  /** SDK のハンドル。UI から読まないので $state にしない */
  let conversation = /** @type {VoiceConversation | null} */ (null)
  /** @type {ReturnType<typeof setInterval> | undefined} */
  let timer
  /**
   * 会話終了後に残高を読み直すためのタイマー
   * @type {ReturnType<typeof setTimeout> | undefined}
   */
  let creditsTimer
  /** ページ離脱後に残高を読み直さないための印 */
  let destroyed = false
  let turnId = 0

  const creditsFormat = new Intl.NumberFormat('ja-JP')
  /** 実測値（API_CONTRACT §5b-1）。残りが少ないときの「あと約 N 分」に使う */
  const CREDITS_PER_MINUTE = 730
  const LOW_CREDITS = 2000
  /** 会話が終わってから残高を読み直すまでの待ち（ElevenLabs 側の集計を待つ） */
  const CREDITS_REFRESH_DELAY = 3000

  /** 開発中の見える化。ボタン操作と SDK のイベントを console に残す */
  function log(event, detail) {
    console.log(`[voice] ${event}`, detail ?? '')
  }

  const active = $derived(status !== 'disconnected')
  const statusLabel = $derived(
    status === 'connecting'
      ? '接続中…'
      : status === 'disconnecting'
        ? '切断中…'
        : status === 'connected'
          ? mode === 'speaking'
            ? '話しています'
            : '聞いています'
          : paused
            ? '中断中（接続なし・課金なし）'
            : '待機中'
  )
  const elapsedLabel = $derived(
    `${Math.floor(elapsed / 60)}:${String(elapsed % 60).padStart(2, '0')}`
  )

  /** 「ElevenLabs 残り 19,850 / 30,000（10/10 にリセット）」 */
  const creditsLabel = $derived.by(() => {
    const remaining = credits?.remaining
    const limit = credits?.limit
    if (typeof remaining !== 'number' || typeof limit !== 'number') return ''
    const reset = formatResetDate(credits?.resets_at)
    const suffix = reset ? `（${reset} にリセット）` : ''
    return `ElevenLabs 残り ${creditsFormat.format(remaining)} / ${creditsFormat.format(limit)}${suffix}`
  })
  const creditsLow = $derived(
    typeof credits?.remaining === 'number' && credits.remaining < LOW_CREDITS
  )
  /** 残りが少ないときだけ添える目安（730 クレジット/分の実測値で換算） */
  const creditsMinutesLabel = $derived.by(() => {
    const remaining = credits?.remaining
    if (!creditsLow || typeof remaining !== 'number') return ''
    if (remaining < CREDITS_PER_MINUTE) return 'あと 1 分未満'
    return `あと約 ${Math.floor(remaining / CREDITS_PER_MINUTE)} 分`
  })

  /**
   * `2026-10-10T19:23:58Z` をローカル時刻の「10/10」にする（読めなければ空）。
   *
   * @param {string | undefined} value
   */
  function formatResetDate(value) {
    if (!value) return ''
    const date = new Date(value)
    if (Number.isNaN(date.getTime())) return ''
    return `${date.getMonth() + 1}/${date.getDate()}`
  }

  onMount(() => {
    // 残高は状態取得と並列に読む（残高待ちで画面を止めない）
    void loadStatus()
    void loadCredits()
  })

  onDestroy(() => {
    destroyed = true
    stopTimer()
    clearTimeout(creditsTimer)
    void stop()
  })

  async function loadStatus() {
    try {
      const result = await vaultService.getStatus()
      voiceEnabled = Boolean(result?.voice_enabled)
    } catch (reason) {
      if (isVaultNotConfigured(reason)) notConfigured = true
      else error = getVaultError(reason, '状態を取得できませんでした。')
    } finally {
      loading = false
    }
  }

  /**
   * 残高を読む。読んでいる間は前の値を出したままにする（消して点滅させない）。
   * 失敗しても `error`（ErrorMessage）には流さない。残高は付随情報で、会話の妨げにしない。
   *
   * @returns {Promise<VoiceCredits | null>}
   */
  async function loadCredits() {
    try {
      const result = await vaultService.getVoiceCredits()
      log('credits', result)
      credits = result
      creditsOff = false
      creditsFailed = false
      return result
    } catch (reason) {
      log('credits failed', reason)
      const httpStatus = reason?.response?.status ?? reason?.status
      if (httpStatus === 503) {
        // ELEVENLABS_API_KEY 未設定。残高の行ごと出さない
        credits = null
        creditsOff = true
        creditsFailed = false
      } else {
        // 502（ElevenLabs が返さなかった）や、backend 未実装の 404
        creditsFailed = true
      }
      return null
    }
  }

  /** 会話が終わったら少し待って残高を読み直し、この会話の消費を出す */
  function scheduleCreditsRefresh() {
    clearTimeout(creditsTimer)
    if (destroyed) return
    creditsTimer = setTimeout(async () => {
      const result = await loadCredits()
      const after = result?.used
      if (typeof usedAtStart === 'number' && typeof after === 'number') {
        const diff = after - usedAtStart
        spent = diff > 0 ? diff : null
      }
    }, CREDITS_REFRESH_DELAY)
  }

  function startTimer() {
    stopTimer()
    timer = setInterval(() => (elapsed += 1), 1000)
  }
  function stopTimer() {
    clearInterval(timer)
    timer = undefined
  }

  async function scrollToBottom() {
    await tick()
    transcript?.scrollTo({ top: transcript.scrollHeight, behavior: 'smooth' })
  }

  /**
   * 会話を始める。``resume`` のときは中断前の発言を残し、挨拶を省いて
   * 直前の文脈を Agent に渡す（接続は毎回新しい会話）。
   *
   * @param {{ resume?: boolean }} [options]
   */
  async function start({ resume = false } = {}) {
    log(resume ? 'button: 再開' : 'button: 話す', { active, voiceEnabled, turns: turns.length })
    if (active || !voiceEnabled) return
    error = ''
    notice = ''
    const previousTurns = resume ? turns : []
    if (!resume) {
      turns = []
      elapsed = 0
    }
    // この会話の消費は、開始時点の used との差で出す（再開は元の基準を引き継ぐ）
    clearTimeout(creditsTimer)
    spent = null
    if (!resume || usedAtStart === null) {
      usedAtStart = typeof credits?.used === 'number' ? credits.used : null
    }
    paused = false
    status = 'connecting'
    // SDK は重いので「話す」を押した瞬間に読み込む
    const voice = await import('$lib/voice/conversation.js')
    try {
      await voice.requestMicrophoneAccess()
      const session = await vaultService.createVoiceSession()
      log('session issued', { agent_id: session.agent_id, expires_at: session.expires_at })
      conversation = await voice.startVoiceSession({
        conversationToken: session.conversation_token,
        vaultSession: session.vault_session,
        firstMessage: resume ? 'はい、続きをどうぞ。' : undefined,
        onStatusChange: ({ status: next }) => {
          log('status', next)
          status = next
          if (next === 'connected') startTimer()
          if (next === 'disconnected') {
            stopTimer()
            conversation = null
            scheduleCreditsRefresh()
          }
        },
        onModeChange: ({ mode: next }) => {
          log('mode', next)
          mode = next
        },
        onMessage: ({ message, role }) => {
          log(`message (${role})`, message)
          if (!message) return
          turns = [...turns, { id: turnId++, role, text: message }]
          void scrollToBottom()
        },
        onDisconnect: (details) => {
          log('disconnect', details)
          const message = voice.disconnectionMessage(details)
          if (message) error = message
          else if (details?.reason === 'agent' && !paused) {
            notice =
              '会話を終了しました（無音が続いたため。分数を消費しないよう自動で切っています）。'
          }
        },
        onError: (message, context) => {
          log('error', { message, context })
          error = message || '音声対話でエラーが発生しました。'
        },
      })
      log('connected', { conversationId: conversation?.getId?.(), resume })
      if (resume && conversation) voice.sendResumeContext(conversation, previousTurns)
    } catch (reason) {
      log('start failed', reason)
      stopTimer()
      conversation = null
      status = 'disconnected'
      handleStartError(reason)
    }
  }

  /**
   * 接続を切る。``pause`` なら中断扱い（会話の文字と経過時間を残し、「再開」を出す）。
   * 中断も終了も ElevenLabs 側の会話は終わるので、切っている間は課金されない。
   *
   * @param {{ pause?: boolean }} [options]
   */
  async function stop({ pause = false } = {}) {
    log(pause ? 'button: 中断' : 'button: 止める', { status, elapsed })
    if (!conversation) {
      if (!pause) paused = false
      return
    }
    const handle = conversation
    conversation = null
    paused = pause
    const voice = await import('$lib/voice/conversation.js')
    await voice.endVoiceSession(handle)
    stopTimer()
    status = 'disconnected'
    scheduleCreditsRefresh()
  }

  /** @param {any} reason */
  function handleStartError(reason) {
    if (isVaultNotConfigured(reason)) {
      notConfigured = true
      return
    }
    const httpStatus = reason?.response?.status ?? reason?.status
    if (httpStatus === 404) {
      error = '音声対話の API がサーバにありません。サーバ側の対応を待ってください。'
      return
    }
    if (httpStatus === 503) {
      voiceEnabled = false
      error = '音声対話は未設定です。サーバ側で ElevenLabs の Agent を設定すると使えます。'
      return
    }
    error = getVaultError(reason, '音声対話を開始できませんでした。')
  }
</script>

<svelte:head><title>音声対話 | VaultWeb</title></svelte:head>
<main class="voice-page">
  <header>
    <p>Voice concierge</p>
    <h1>音声対話</h1>
    <span>vault の内容を根拠に、声で答えます。</span>
  </header>

  {#if notConfigured}<VaultNotConfigured />{/if}
  <ErrorMessage bind:error />

  {#if loading}
    <p class="muted">読み込み中…</p>
  {:else if !voiceEnabled && !notConfigured}
    <section class="unavailable" role="status">
      <strong>音声対話は未設定です</strong>
      <p>サーバ側で ElevenLabs の Agent を設定すると使えます。</p>
    </section>
  {:else if voiceEnabled}
    <section class="console">
      <div class="state">
        <span
          class="dot"
          class:live={status === 'connected'}
          class:pending={status === 'connecting'}
        ></span>
        <strong>{statusLabel}</strong>
        {#if active || paused}<span class="elapsed" aria-label="通話時間の合計">{elapsedLabel}</span
          >{/if}
      </div>
      {#if !creditsOff}
        {#if creditsLabel}
          <p class="credits" class:low={creditsLow}>
            <span>{creditsLabel}</span>
            {#if creditsMinutesLabel}<span class="minutes">{creditsMinutesLabel}</span>{/if}
            {#if spent !== null}<span class="spent"
                >この会話で −{creditsFormat.format(spent)} クレジット</span
              >{/if}
          </p>
        {/if}
        {#if creditsFailed}
          <p class="credits-failed">残高を取得できませんでした</p>
        {/if}
      {/if}
      {#if active}
        <div class="controls">
          <button
            type="button"
            class="pause"
            onclick={() => void stop({ pause: true })}
            disabled={status !== 'connected'}
          >
            ⏸ 中断
          </button>
          <button type="button" class="stop" onclick={() => void stop()}>■ 止める</button>
        </div>
      {:else if paused}
        <div class="controls">
          <button type="button" class="pause resume" onclick={() => void start({ resume: true })}>
            ▶ 再開
          </button>
          <button type="button" class="stop" onclick={() => void stop()}>■ 終了</button>
        </div>
      {:else}
        <button type="button" class="talk" onclick={() => void start()} disabled={notConfigured}>
          🎤 話す
        </button>
      {/if}
      <p class="hint">
        {#if notice}
          {notice}
        {:else if paused}
          接続を切っています（課金なし）。「再開」で続きから話せます。会話の文字は残ります。
        {:else if active}
          質問を言い終えたら黙って待ちます（答えまで5〜10秒）。席を外すときは「中断」、終わるときは「止める」。
        {:else}
          「話す」を押すとマイクの許可を求めます。無料枠のため会話時間には上限があります。
        {/if}
      </p>
      {#if credits?.tier === 'free'}
        <p class="hint">無料プランは月 10,000 クレジット。1 往復で 400〜700 使います。</p>
      {/if}
    </section>

    <section class="transcript" bind:this={transcript} aria-label="会話">
      {#if turns.length}
        {#each turns as turn (turn.id)}
          <article class:user={turn.role === 'user'} class:agent={turn.role === 'agent'}>
            <p class="role">{turn.role === 'user' ? 'あなた' : 'AI'}</p>
            <div class="bubble"><p>{turn.text}</p></div>
          </article>
        {/each}
      {:else}
        <div class="empty">
          <span>🎙️</span>
          <h2>声で聞いてみましょう</h2>
          <p>話した内容と答えがここに文字で残ります（保存はされません）。</p>
        </div>
      {/if}
    </section>
  {/if}
</main>

<style>
  .voice-page {
    max-width: 900px;
    margin: 0 auto;
    padding: 2rem 1rem 4rem;
  }
  header {
    margin-bottom: 1.5rem;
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
    margin: 0.2rem 0 0.3rem;
    color: #111827;
  }
  header span,
  .muted {
    color: #6b7280;
  }
  .unavailable {
    padding: 1rem;
    border: 1px solid #e5e7eb;
    border-radius: 0.75rem;
    background: white;
    color: #6b7280;
  }
  .unavailable strong {
    color: #374151;
  }
  .unavailable p {
    margin: 0.35rem 0 0;
    font-size: 0.88rem;
  }
  .console {
    display: grid;
    justify-items: center;
    gap: 0.9rem;
    padding: 1.5rem 1rem;
    margin-bottom: 1rem;
    border: 1px solid #e5e7eb;
    border-radius: 0.9rem;
    background: white;
  }
  .state {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    color: #374151;
  }
  .dot {
    width: 0.6rem;
    height: 0.6rem;
    border-radius: 50%;
    background: #d1d5db;
  }
  .dot.pending {
    background: #f59e0b;
  }
  .dot.live {
    background: #16a34a;
    animation: pulse 1.4s ease-in-out infinite;
  }
  @keyframes pulse {
    50% {
      opacity: 0.35;
    }
  }
  .elapsed {
    color: #9ca3af;
    font-size: 0.75rem;
    font-variant-numeric: tabular-nums;
  }
  .credits {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 0.15rem 0.6rem;
    margin: -0.35rem 0 0;
    color: #6b7280;
    font-size: 0.78rem;
    text-align: center;
    font-variant-numeric: tabular-nums;
  }
  .credits.low {
    color: #92400e;
    font-weight: 600;
  }
  .credits .minutes,
  .credits .spent {
    color: inherit;
    opacity: 0.85;
  }
  .credits-failed {
    margin: -0.35rem 0 0;
    color: #9ca3af;
    font-size: 0.72rem;
    text-align: center;
  }
  .console button {
    width: 100%;
    max-width: 22rem;
    min-height: 3.5rem;
    border: 0;
    border-radius: 0.8rem;
    padding: 0.9rem 1.2rem;
    font: inherit;
    font-size: 1.05rem;
    font-weight: 700;
    color: white;
    cursor: pointer;
  }
  .console button.talk {
    background: #4f46e5;
  }
  .console button.stop {
    background: #b91c1c;
  }
  .console button.pause {
    background: #d97706;
  }
  .console button.pause.resume {
    background: #059669;
  }
  .controls {
    display: flex;
    gap: 0.75rem;
    width: 100%;
    max-width: 22rem;
  }
  .controls button {
    flex: 1;
    min-width: 0;
  }
  .console button:disabled {
    opacity: 0.5;
    cursor: default;
  }
  .hint {
    margin: 0;
    color: #6b7280;
    font-size: 0.8rem;
    text-align: center;
  }
  .transcript {
    max-height: 55vh;
    overflow-y: auto;
    padding: 1rem;
    border: 1px solid #e5e7eb;
    border-radius: 0.9rem;
    background: white;
  }
  .transcript article {
    max-width: 82%;
    margin-bottom: 1rem;
  }
  .transcript article.user {
    margin-left: auto;
  }
  .role {
    margin: 0 0 0.25rem;
    color: #9ca3af;
    font-size: 0.72rem;
  }
  .user .role {
    text-align: right;
  }
  .bubble {
    padding: 0.8rem 1rem;
    border-radius: 0.85rem;
    background: #f3f4f6;
    color: #1f2937;
  }
  .bubble p {
    margin: 0;
    white-space: pre-wrap;
  }
  .user .bubble {
    background: #4f46e5;
    color: white;
  }
  .empty {
    padding: 2.5rem 1rem;
    text-align: center;
    color: #6b7280;
  }
  .empty > span {
    font-size: 2.5rem;
  }
  .empty h2 {
    margin-bottom: 0;
    color: #374151;
    font-size: 1.05rem;
  }
  .empty p {
    margin-top: 0.35rem;
    font-size: 0.85rem;
  }
  @media (max-width: 560px) {
    .voice-page {
      padding: 1rem 0.75rem 3rem;
    }
    .console {
      padding: 1.25rem 0.75rem;
    }
    .console button {
      max-width: none;
      min-height: 3.75rem;
    }
    .transcript {
      max-height: none;
      padding: 0.65rem;
      border-radius: 0.65rem;
    }
    .transcript article {
      max-width: 94%;
    }
  }
</style>
