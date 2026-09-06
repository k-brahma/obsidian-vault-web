<script>
  import { page } from '$app/state'
  import api from '$lib/api'
  import { authService, user } from '$lib/auth.js'
  import { getErrorMessage } from '$lib/errorHandler'
  import { t, uiLocale } from '$lib/i18n.js'
  import { formatDateTimeWithTimeZone } from '$lib/utils/dateTimeUtils.js'

  let checkingAuth = $state(true)
  let authed = $state(false)
  let tokenStatus = $state('unchecked')
  let confirming = $state(false)
  let confirmed = $state(false)
  let accepted = $state(false)
  let error = $state('')
  let scheduledForLabel = $state('')
  const userTimeZone = $derived(/** @type {any} */ ($user)?.timezone ?? '')

  function pageTitle() {
    if (!checkingAuth && authed && !confirmed) {
      if (tokenStatus === 'wrong-account') {
        return t($uiLocale, 'account.deleteFinalWrongAccountTitle')
      }
      if (tokenStatus === 'invalid') {
        return t($uiLocale, 'account.deleteFinalInvalidTitle')
      }
    }
    return t($uiLocale, 'account.deleteFinalTitle')
  }

  $effect(() => {
    const token = page.params.token

    ;(async () => {
      checkingAuth = true
      tokenStatus = 'unchecked'
      error = ''

      authed = await authService.checkAuth()
      if (authed) {
        try {
          await api.post('/auth/me/delete-confirm/validate', { token })
          tokenStatus = 'valid'
        } catch (err) {
          tokenStatus = err?.response?.status === 403 ? 'wrong-account' : 'invalid'
        }
      }

      checkingAuth = false
    })()
  })

  function formatDate(value) {
    return formatDateTimeWithTimeZone(value, $uiLocale, userTimeZone)
  }

  async function confirmDeletion() {
    if (!accepted || confirming || tokenStatus !== 'valid') return

    error = ''
    confirming = true

    try {
      const response = await api.post('/auth/me/delete-confirm', {
        token: page.params.token,
      })
      scheduledForLabel = formatDate(response.data?.deletion_scheduled_for)
      confirmed = true
      // ログアウトはしない。予約状態を反映させるためユーザー情報を更新する。
      await authService.fetchUser()
    } catch (err) {
      error = getErrorMessage(err)
      if (err?.response?.status === 403) {
        tokenStatus = 'wrong-account'
      } else if (err?.response?.status === 400 || err?.response?.status === 404) {
        tokenStatus = 'invalid'
      }
    } finally {
      confirming = false
    }
  }
</script>

<svelte:head>
  <title>{pageTitle()} - VaultWeb</title>
</svelte:head>

<main class="confirm-page">
  <section class="confirm-panel">
    <h1>{pageTitle()}</h1>

    {#if checkingAuth}
      <p class="description">{t($uiLocale, 'common.loading')}</p>
    {:else if confirmed}
      <p class="description">{t($uiLocale, 'account.deleteFinalDone')}</p>
      {#if scheduledForLabel}
        <p class="scheduled">
          {t($uiLocale, 'account.deleteFinalScheduledFor', { date: scheduledForLabel })}
        </p>
      {/if}
      <a class="action-link" href="/capture">{t($uiLocale, 'account.deleteFinalGoDashboard')}</a>
    {:else if !authed}
      <p class="description">{t($uiLocale, 'account.deleteFinalLoginRequired')}</p>
      <a class="action-link" href="/login?next={encodeURIComponent(page.url.pathname)}">
        {t($uiLocale, 'auth.submitLogin')}
      </a>
    {:else if tokenStatus === 'wrong-account'}
      <p class="description">{t($uiLocale, 'account.deleteFinalWrongAccount')}</p>
      <button class="link-button" type="button" onclick={() => authService.logout()}>
        {t($uiLocale, 'nav.logout')}
      </button>
    {:else if tokenStatus === 'invalid'}
      <p class="description">{t($uiLocale, 'account.deleteFinalInvalid')}</p>
      <a class="action-link" href="/settings/account">
        {t($uiLocale, 'account.deleteFinalGoAccountSettings')}
      </a>
    {:else}
      <p class="description">{t($uiLocale, 'account.deleteFinalDescription')}</p>
      <p class="warning">{t($uiLocale, 'account.deleteFinalWarning')}</p>

      {#if error}
        <div class="error-message">{error}</div>
      {/if}

      <label class="confirm-check">
        <input type="checkbox" bind:checked={accepted} disabled={confirming} />
        <span>{t($uiLocale, 'account.deleteFinalAccept')}</span>
      </label>

      <button
        class="delete-button"
        type="button"
        onclick={confirmDeletion}
        disabled={!accepted || confirming || tokenStatus !== 'valid'}
      >
        {confirming
          ? t($uiLocale, 'account.deletingAccount')
          : t($uiLocale, 'account.deleteFinalButton')}
      </button>
    {/if}
  </section>
</main>

<style>
  .confirm-page {
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 1.5rem;
    background: #f8fafc;
  }

  .confirm-panel {
    width: min(100%, 34rem);
    background: white;
    border: 1px solid #fecaca;
    border-radius: 0.5rem;
    padding: 1.5rem;
  }

  h1 {
    margin: 0 0 1rem;
    color: #991b1b;
    font-size: 1.25rem;
  }

  .description {
    margin: 0 0 0.75rem;
    color: #1f2937;
    font-size: 0.875rem;
    line-height: 1.6;
  }

  .warning {
    margin: 0 0 1.25rem;
    color: #991b1b;
    font-size: 0.875rem;
    font-weight: 600;
    line-height: 1.6;
  }

  .scheduled {
    margin: 0 0 1rem;
    color: #1f2937;
    font-size: 0.9375rem;
    font-weight: 600;
  }

  .action-link {
    display: inline-block;
    color: #4f46e5;
    text-decoration: none;
    font-size: 0.875rem;
    font-weight: 500;
  }

  .action-link:hover {
    text-decoration: underline;
  }

  .link-button {
    display: inline-block;
    padding: 0;
    border: none;
    background: transparent;
    color: #4f46e5;
    cursor: pointer;
    font-size: 0.875rem;
    font-weight: 500;
  }

  .link-button:hover {
    text-decoration: underline;
  }

  .confirm-check {
    display: flex;
    gap: 0.625rem;
    align-items: flex-start;
    margin-bottom: 1rem;
    color: #1f2937;
    font-size: 0.875rem;
    line-height: 1.5;
  }

  .confirm-check input {
    margin-top: 0.1875rem;
  }

  .delete-button {
    padding: 0.625rem 1rem;
    font-size: 0.875rem;
    border: none;
    border-radius: 0.375rem;
    background-color: #dc2626;
    color: white;
    cursor: pointer;
  }

  .delete-button:hover:not(:disabled) {
    background-color: #b91c1c;
  }

  .delete-button:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .error-message {
    padding: 0.75rem 1rem;
    border-radius: 0.375rem;
    font-size: 0.875rem;
    margin-bottom: 1rem;
    background-color: #fee;
    color: #dc2626;
    border: 1px solid #fecaca;
  }

  @media (max-width: 640px) {
    .delete-button {
      width: 100%;
    }
  }
</style>
