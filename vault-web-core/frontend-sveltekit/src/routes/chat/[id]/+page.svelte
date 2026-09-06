<script>
  import { goto } from '$app/navigation'
  import { page } from '$app/state'
  import { tick } from 'svelte'
  import { onMount } from 'svelte'
  import ConfirmDialog from '$lib/components/common/ConfirmDialog.svelte'
  import ErrorMessage from '$lib/components/common/ErrorMessage.svelte'
  import MarkdownContent from '$lib/components/common/MarkdownContent.svelte'
  import VaultNotConfigured from '$lib/components/vault/VaultNotConfigured.svelte'
  import { getVaultError, isVaultNotConfigured, vaultService } from '$lib/services/vaultService.js'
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

  onMount(async () => {
    try {
      thread = await vaultService.getThread(threadId)
    } catch (reason) {
      handleError(reason, '相談を読み込めませんでした。')
    }
  })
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
        onDelta: (delta) => {
          assistantContent += delta
          updateAssistant({ content: assistantContent })
          void scrollToBottom()
        },
        onDone: () => {},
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
      updateAssistant({ streaming: false, content: assistantContent, sources: assistantSources })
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

<svelte:head><title>{thread?.title || 'AI相談'} | VaultWeb</title></svelte:head>
<main class="conversation-page">
  <header>
    <a href="/chat">‹ 相談一覧</a>
    <div>
      <h1>{thread?.title || '新しい相談'}</h1>
      <p>VaultWeb AI concierge</p>
    </div>
    <button class="delete" type="button" onclick={() => (confirmOpen = true)}>削除</button>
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
  .delete {
    border: 1px solid #fecaca;
    border-radius: 0.5rem;
    padding: 0.45rem 0.7rem;
    color: #b91c1c;
    background: white;
    cursor: pointer;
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
