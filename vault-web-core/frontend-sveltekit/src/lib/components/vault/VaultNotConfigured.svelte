<script>
  import { t, uiLocale } from '$lib/i18n.js'
</script>

<section class="not-configured" role="alert">
  <div>
    <strong>{t($uiLocale, 'vaultSettings.notConfigured')}</strong>
    <p>{t($uiLocale, 'vaultSettings.notConfiguredDescription')}</p>
  </div>
  <a href="/settings/vault">{t($uiLocale, 'vaultSettings.openSettings')}</a>
</section>

<style>
  .not-configured {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    margin: 0 0 1rem;
    padding: 1rem;
    border: 1px solid #fcd34d;
    border-radius: 0.75rem;
    background: #fffbeb;
    color: #92400e;
  }
  strong {
    color: #78350f;
  }
  p {
    margin: 0.25rem 0 0;
    font-size: 0.88rem;
  }
  a {
    flex: 0 0 auto;
    padding: 0.6rem 0.85rem;
    border-radius: 0.55rem;
    background: #92400e;
    color: white;
    font-size: 0.85rem;
    font-weight: 700;
    text-decoration: none;
  }
  @media (max-width: 560px) {
    .not-configured {
      align-items: stretch;
      flex-direction: column;
    }
    a {
      text-align: center;
    }
  }
</style>
