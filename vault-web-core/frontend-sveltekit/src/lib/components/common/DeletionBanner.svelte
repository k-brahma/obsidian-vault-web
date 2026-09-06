<script>
  import api from '$lib/api'
  import { authService, user } from '$lib/auth.js'
  import { getErrorMessage } from '$lib/errorHandler'
  import { t, uiLocale } from '$lib/i18n.js'
  import { formatDateTimeWithTimeZone } from '$lib/utils/dateTimeUtils.js'

  let canceling = $state(false)
  let error = $state('')

  const scheduledFor = $derived(/** @type {any} */ ($user)?.deletion_scheduled_for ?? null)
  const userTimeZone = $derived(/** @type {any} */ ($user)?.timezone ?? '')

  function formatDate(value) {
    return formatDateTimeWithTimeZone(value, $uiLocale, userTimeZone)
  }

  async function cancelDeletion() {
    if (canceling) return

    error = ''
    canceling = true

    try {
      await api.post('/auth/me/delete-cancel', {})
      // 予約解除を反映させるためユーザー情報を更新する（バナーが消える）。
      await authService.fetchUser()
    } catch (err) {
      error = getErrorMessage(err)
    } finally {
      canceling = false
    }
  }
</script>

{#if scheduledFor}
  <div class="deletion-banner" role="alert">
    <div class="deletion-banner-inner">
      <p class="deletion-banner-message">
        {t($uiLocale, 'account.deletionBannerMessage', { date: formatDate(scheduledFor) })}
        {#if error}
          <span class="deletion-banner-error">{error}</span>
        {/if}
      </p>
      <button
        class="deletion-banner-cancel"
        type="button"
        onclick={cancelDeletion}
        disabled={canceling}
      >
        {canceling
          ? t($uiLocale, 'account.deletionCanceling')
          : t($uiLocale, 'account.deletionBannerCancel')}
      </button>
    </div>
  </div>
{/if}

<style>
  .deletion-banner {
    background-color: #fef2f2;
    border-bottom: 1px solid #fecaca;
  }

  .deletion-banner-inner {
    max-width: 1400px;
    margin: 0 auto;
    padding: 0.625rem 1rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    flex-wrap: wrap;
  }

  .deletion-banner-message {
    margin: 0;
    color: #991b1b;
    font-size: 0.875rem;
    font-weight: 500;
    line-height: 1.5;
  }

  .deletion-banner-error {
    display: block;
    color: #b91c1c;
    font-weight: 400;
  }

  .deletion-banner-cancel {
    flex-shrink: 0;
    padding: 0.4rem 0.875rem;
    font-size: 0.8125rem;
    font-weight: 500;
    border: 1px solid #dc2626;
    border-radius: 0.375rem;
    background-color: white;
    color: #dc2626;
    cursor: pointer;
    transition: background-color 0.15s ease-in-out;
  }

  .deletion-banner-cancel:hover:not(:disabled) {
    background-color: #fee2e2;
  }

  .deletion-banner-cancel:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
</style>
