<script>
  import { goto } from '$app/navigation'
  import { page } from '$app/state'
  import { tick } from 'svelte'
  import { onDestroy, onMount } from 'svelte'
  import ConfirmDialog from '$lib/components/common/ConfirmDialog.svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import MarkdownContent from '$lib/components/common/MarkdownContent.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'
  import { applyToolEvent, finishActivity, toolIcon } from '$lib/utils/chatStream.js'
  import { convertWikilinks } from '$lib/utils/wikilink.js'

  let thread = $state(/** @type {any} */ (null))
  let message = $state('')
  let streaming = $state(false)
  let deleting = $state(false)
  let confirmOpen = $state(false)
  let error = $state('')
  let notConfigured = $state(false)
  let transcript = $state(/** @type {HTMLElement | null} */ (null))
  const threadId = $derived(page.params.id)

  // 読み上げ（ElevenLabs）。backend の status.speech_enabled が false ならボタンを出さない
  const AUTO_SPEAK_KEY = 'vaultweb.chat.autoSpeak'
  let speechEnabled = $state(false)
  let autoSpeak = $state(false)
  let speakingId = $state(/** @type {number | null} */ (null))
  let loadingSpeechId = $state(/** @type {number | null} */ (null))
  /** @type {Map<number, string>} 取得済み音声の object URL（発言 id → URL） */
  const audioUrls = new Map()
  /** @type {HTMLAudioElement | null} */
  let player = null

  // 発言のコピー（zen-mentor の chat と同じく Markdown の原文を入れる）
  let copiedId = $state(/** @type {string | number | null} */ (null))
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let copiedTimer

  onMount(async () => {
    try {
      autoSpeak = localStorage.getItem(AUTO_SPEAK_KEY) === '1'
    } catch {
      // private mode などで localStorage が使えない場合は既定のまま
    }
    const [threadResult, statusResult] = await Promise.allSettled([
      vaultService.getThread(threadId),
      vaultService.getStatus(),
    ])
    if (statusResult.status === 'fulfilled') {
      speechEnabled = Boolean(statusResult.value?.speech_enabled)
    }
    if (threadResult.status === 'fulfilled') thread = threadResult.value
    else handleError(threadResult.reason, '相談を読み込めませんでした。')
  })
  onDestroy(() => {
    clearTimeout(copiedTimer)
    stopSpeaking()
    for (const url of audioUrls.values()) URL.revokeObjectURL(url)
    audioUrls.clear()
  })
  /** 読み上げ対象の発言 id（保存済みの assistant 発言だけが持つ）。 */
  function speechId(item) {
    if (item.role !== 'assistant' || item.streaming) return null
    if (typeof item.serverId === 'number') return item.serverId
    return typeof item.id === 'number' ? item.id : null
  }
  function setAutoSpeak(value) {
    autoSpeak = value
    try {
      localStorage.setItem(AUTO_SPEAK_KEY, value ? '1' : '0')
    } catch {
      // 保存できなくても今のセッションでは有効
    }
  }
  function stopSpeaking() {
    if (player) {
      player.pause()
      player.onended = null
      player.src = ''
    }
    speakingId = null
  }
  async function speak(messageId) {
    if (speakingId === messageId) {
      stopSpeaking()
      return
    }
    stopSpeaking()
    if (loadingSpeechId !== null) return
    loadingSpeechId = messageId
    error = ''
    try {
      let url = audioUrls.get(messageId)
      if (!url) {
        const blob = await vaultService.fetchSpeech(threadId, messageId)
        url = URL.createObjectURL(blob)
        audioUrls.set(messageId, url)
        markAudioSaved(messageId)
      }
      if (!player) player = new Audio()
      player.src = url
      player.onended = () => {
        if (speakingId === messageId) speakingId = null
      }
      await player.play()
      speakingId = messageId
    } catch (reason) {
      if (isVaultNotConfigured(reason)) notConfigured = true
      else error = getVaultError(reason, '読み上げに失敗しました。')
    } finally {
      loadingSpeechId = null
    }
  }
  async function copyMessage(item) {
    try {
      await navigator.clipboard.writeText(item.content)
      copiedId = item.id
      clearTimeout(copiedTimer)
      copiedTimer = setTimeout(() => (copiedId = null), 1500)
    } catch {
      error = 'コピーできませんでした。'
    }
  }
  function markAudioSaved(messageId) {
    if (!thread) return
    thread.messages = thread.messages.map((item) =>
      speechId(item) === messageId ? { ...item, has_audio: true } : item
    )
  }
  async function scrollToBottom() {
    await tick()
    transcript?.scrollTo({ top: transcript.scrollHeight, behavior: 'smooth' })
  }
  async function send() {
    const content = message.trim()
    if (!content || streaming || !thread) return
    const currentThread = thread
    message = ''
    error = ''
    streaming = true
    const userMessage = { id: `local-user-${Date.now()}`, role: 'user', content, sources: [] }
    const assistant = {
      id: `local-assistant-${Date.now()}`,
      role: 'assistant',
      content: '',
      sources: [],
      streaming: true,
    }
    const assistantId = assistant.id
    let assistantContent = ''
    let assistantSources = []
    // AI が呼んだツールの手順（backend は保存しないので、この場で表示するだけ）
    let assistantActivity = []
    const updateAssistant = (changes) => {
      currentThread.messages = currentThread.messages.map((item) =>
        item.id === assistantId ? { ...item, ...changes } : item
      )
    }
    currentThread.messages = [...currentThread.messages, userMessage, assistant]
    await scrollToBottom()
    try {
      await vaultService.streamMessage(threadId, content, {
        onSources: (sources) => {
          assistantSources = sources
          updateAssistant({ sources: assistantSources })
        },
        onTool: (tool) => {
          assistantActivity = applyToolEvent(assistantActivity, tool)
          updateAssistant({ activity: assistantActivity })
          void scrollToBottom()
        },
        onDelta: (delta) => {
          assistantContent += delta
          updateAssistant({ content: assistantContent })
          void scrollToBottom()
        },
        onDone: (event) => {
          // 保存済みの id を持たせて読み上げ対象にする（local id は key として残す）
          updateAssistant({ serverId: event.message_id, has_audio: false })
          if (autoSpeak && speechEnabled && typeof event.message_id === 'number') {
            void speak(event.message_id)
          }
        },
        onError: (detail) => {
          error = detail
        },
      })
    } catch (reason) {
      if (isVaultNotConfigured(reason)) {
        notConfigured = true
        error = ''
      } else if (!error) error = getVaultError(reason, '回答を取得できませんでした。')
    } finally {
      updateAssistant({
        streaming: false,
        content: assistantContent,
        sources: assistantSources,
        activity: finishActivity(assistantActivity),
      })
      streaming = false
    }
  }
  function handleKeydown(event) {
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault()
      void send()
    }
  }
  async function remove() {
    if (deleting) return
    deleting = true
    try {
      await vaultService.deleteThread(threadId)
      await goto('/chat')
    } catch (reason) {
      handleError(reason, '相談を削除できませんでした。')
      deleting = false
    }
  }
  function handleError(reason, fallback) {
    if (isVaultNotConfigured(reason)) notConfigured = true
    else error = getVaultError(reason, fallback)
  }
</script>

{#snippet activityLines(activity)}
  {#each activity as step, index (index)}<li class:pending={step.status === 'start'}>
      <span aria-hidden="true">{toolIcon(step.name)}</span>
      <span class="label"
        >{step.label}{step.detail ? ` — ${step.detail}` : ''}{#if step.status === 'start'}<span
            class="spinner"
            aria-label="実行中">…</span
          >{:else if step.status === 'incomplete'}<span class="note">（中断）</span>{/if}</span
      >
    </li>{/each}
{/snippet}

<svelte:head><title>{thread?.title || 'AI相談'} | VaultWeb</title></svelte:head>
<main class="conversation-page">
  <header>
    <a href="/chat">‹ 相談一覧</a>
    <div>
      <h1>{thread?.title || '新しい相談'}</h1>
      <p>VaultWeb AI concierge</p>
    </div>
    <div class="actions">
      {#if speechEnabled}<label class="auto-speak"
          ><input
            type="checkbox"
            checked={autoSpeak}
            onchange={(event) => setAutoSpeak(event.currentTarget.checked)}
          />自動で読み上げ</label
        >{/if}
      <button class="delete" type="button" onclick={() => (confirmOpen = true)}>削除</button>
    </div>
  </header>
  {#if notConfigured}<VaultNotConfigured />{/if}
  <ErrorMessage bind:error />
  <section class="transcript" bind:this={transcript} aria-label="会話">
    {#if !thread}<p class="loading">読み込み中…</p>{:else if !thread.messages.length}<div
        class="empty"
      >
        <h2>何を一緒に考えますか？</h2>
        <p>vault に保存した情報を根拠に回答します。</p>
      </div>{:else}{#each thread.messages as item (item.id)}<article
          class:user={item.role === 'user'}
          class:assistant={item.role === 'assistant'}
        >
          <p class="role">{item.role === 'user' ? 'あなた' : 'AI'}</p>
          <div class="bubble">
            {#if item.role === 'assistant'}<MarkdownContent
                content={convertWikilinks(item.content)}
                variant="bubble"
                deferDiagrams={item.streaming}
              />{#if item.streaming && !item.content}<span class="typing">考えています…</span
                >{/if}{:else}<p>{item.content}</p>{/if}
          </div>
          {#if item.role === 'assistant' && item.activity?.length}{#if item.streaming}<ul
                class="activity"
                aria-label="調べている手順"
              >
                {@render activityLines(item.activity)}
              </ul>{:else}<details class="activity-summary">
                <summary>調べた手順（{item.activity.length}件）</summary>
                <ul class="activity">{@render activityLines(item.activity)}</ul>
              </details>{/if}{/if}
          {#if !item.streaming && item.content}{@const id = speechEnabled ? speechId(item) : null}
            <div class="message-actions">
              <button
                type="button"
                class:done={copiedId === item.id}
                aria-label={item.role === 'user' ? '質問をコピー' : '回答をコピー'}
                onclick={() => copyMessage(item)}
                >{copiedId === item.id ? '✓ コピーしました' : '⧉ コピー'}</button
              >{#if id !== null}<button
                  type="button"
                  class:active={speakingId === id}
                  disabled={loadingSpeechId !== null && loadingSpeechId !== id}
                  aria-pressed={speakingId === id}
                  onclick={() => speak(id)}
                  >{#if loadingSpeechId === id}音声を生成中…{:else if speakingId === id}■ 停止{:else}🔊
                    {item.has_audio ? '再生' : '読み上げ'}{/if}</button
                >{/if}
            </div>{/if}
          {#if item.role === 'assistant' && item.sources?.length}<div class="sources">
              <strong>根拠</strong>{#each item.sources as source}<a
                  href={`/vault/note?path=${encodeURIComponent(source.path)}`}
                  >{source.title}{source.heading
                    ? ` — ${source.heading.replace(/^#+\s*/, '')}`
                    : ''}</a
                >{/each}
            </div>{/if}
        </article>{/each}{/if}
  </section>
  <form
    onsubmit={(event) => {
      event.preventDefault()
      void send()
    }}
  >
    <label for="chat-message">メッセージ</label><textarea
      id="chat-message"
      bind:value={message}
      onkeydown={handleKeydown}
      rows="3"
      placeholder="質問を入力（Ctrl / ⌘ + Enter で送信）"
      disabled={streaming || !thread}
    ></textarea><button type="submit" disabled={!message.trim() || streaming || !thread}
      >{streaming ? '回答中…' : '送信'}</button
    >
  </form>
</main>
<ConfirmDialog
  bind:open={confirmOpen}
  title="相談を削除"
  message="この相談とすべてのメッセージを削除します。元に戻せません。"
  confirmText={deleting ? '削除中…' : '削除'}
  onconfirm={remove}
/>

<style>
  .conversation-page {
    max-width: 900px;
    height: calc(100vh - 4rem);
    margin: 0 auto;
    padding: 1rem;
    display: grid;
    grid-template-rows: auto auto minmax(0, 1fr) auto;
    gap: 0.75rem;
  }
  header {
    display: grid;
    grid-template-columns: auto 1fr auto;
    align-items: center;
    gap: 1rem;
  }
  header a {
    color: #4f46e5;
    text-decoration: none;
  }
  h1 {
    margin: 0;
    color: #111827;
    font-size: 1.2rem;
  }
  header p {
    margin: 0.15rem 0 0;
    color: #9ca3af;
    font-size: 0.72rem;
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 0.75rem;
  }
  .auto-speak {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    color: #4b5563;
    font-size: 0.8rem;
    white-space: nowrap;
    cursor: pointer;
  }
  .delete {
    border: 1px solid #fecaca;
    border-radius: 0.5rem;
    padding: 0.45rem 0.7rem;
    color: #b91c1c;
    background: white;
    cursor: pointer;
  }
  .message-actions {
    display: flex;
    gap: 0.4rem;
    padding: 0.4rem 0.25rem 0;
  }
  .user .message-actions {
    justify-content: flex-end;
  }
  .message-actions button {
    border: 1px solid #c7d2fe;
    border-radius: 0.4rem;
    padding: 0.25rem 0.6rem;
    background: #eef2ff;
    color: #4338ca;
    font: inherit;
    font-size: 0.73rem;
    cursor: pointer;
  }
  .message-actions button.done {
    border-color: #a7f3d0;
    background: #ecfdf5;
    color: #047857;
  }
  .message-actions button.active {
    background: #4f46e5;
    border-color: #4f46e5;
    color: white;
  }
  .message-actions button:disabled {
    opacity: 0.5;
    cursor: default;
  }
  .transcript {
    /* ErrorMessage は空のとき要素を出さないため、行を明示して form が 1fr 行に落ちないようにする */
    grid-row: 3;
    min-height: 0;
    overflow-y: auto;
    padding: 1rem;
    border: 1px solid #e5e7eb;
    border-radius: 0.9rem;
    background: #fff;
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
  .user .bubble {
    background: #4f46e5;
    color: white;
  }
  .user .bubble p {
    margin: 0;
    white-space: pre-wrap;
  }
  .sources {
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    align-items: center;
    padding: 0.5rem 0.25rem 0;
    font-size: 0.73rem;
  }
  .sources strong {
    color: #6b7280;
  }
  .sources a {
    padding: 0.25rem 0.45rem;
    border-radius: 0.35rem;
    background: #eef2ff;
    color: #4338ca;
    text-decoration: none;
  }
  .activity {
    list-style: none;
    margin: 0;
    padding: 0.45rem 0.25rem 0;
    color: #6b7280;
    font-size: 0.73rem;
  }
  .activity li {
    display: flex;
    gap: 0.35rem;
    align-items: baseline;
    padding: 0.1rem 0;
  }
  .activity .label {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .activity li.pending {
    color: #4b5563;
  }
  .activity .spinner {
    display: inline-block;
    margin-left: 0.2rem;
    animation: activity-blink 1s ease-in-out infinite;
  }
  .activity .note {
    color: #9ca3af;
  }
  @keyframes activity-blink {
    50% {
      opacity: 0.3;
    }
  }
  .activity-summary {
    padding: 0.45rem 0.25rem 0;
    font-size: 0.73rem;
  }
  .activity-summary summary {
    color: #6b7280;
    cursor: pointer;
  }
  .activity-summary .activity {
    padding-top: 0.25rem;
  }
  .typing,
  .loading {
    color: #6b7280;
    font-size: 0.85rem;
  }
  .empty {
    display: grid;
    place-items: center;
    min-height: 100%;
    text-align: center;
    color: #6b7280;
  }
  .empty h2 {
    margin-bottom: 0;
    color: #374151;
  }
  .empty p {
    margin-top: 0.35rem;
  }
  form {
    grid-row: 4;
    display: grid;
    grid-template-columns: 1fr auto;
    gap: 0.6rem;
    align-items: end;
  }
  form label {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
  }
  textarea {
    box-sizing: border-box;
    width: 100%;
    resize: none;
    border: 1px solid #d1d5db;
    border-radius: 0.7rem;
    padding: 0.75rem;
    font: inherit;
  }
  textarea:focus {
    outline: 0;
    border-color: #6366f1;
    box-shadow: 0 0 0 3px #e0e7ff;
  }
  form button {
    height: 100%;
    min-height: 3rem;
    border: 0;
    border-radius: 0.65rem;
    padding: 0.7rem 1.1rem;
    background: #4f46e5;
    color: white;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }
  form button:disabled {
    opacity: 0.5;
  }
  @media (max-width: 600px) {
    .conversation-page {
      height: calc(100dvh - 4rem);
      padding: 0.65rem;
    }
    header {
      grid-template-columns: auto 1fr auto;
      gap: 0.5rem;
    }
    header p {
      display: none;
    }
    .auto-speak {
      font-size: 0.72rem;
    }
    .transcript {
      padding: 0.65rem;
      border-radius: 0.65rem;
    }
    .transcript article {
      max-width: 94%;
    }
    form {
      grid-template-columns: 1fr;
    }
    form button {
      min-height: 2.7rem;
    }
  }
</style>
