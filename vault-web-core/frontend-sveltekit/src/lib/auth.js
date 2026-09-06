import api, { refreshTokensSingleFlight, serverLogout } from './api.js'
import {
  isAccountDeletedError,
  isAccountDeletedHandled,
  redirectAfterAccountDeleted,
} from './auth-notices.js'
import { ensureAuthStorageReady, getAuthStorage } from './auth-storage.js'
import { writable } from 'svelte/store'
import { jwtDecode } from 'jwt-decode'

// =============================================================================
// Svelteストア: アプリ全体で共有される状態管理
// =============================================================================

/**
 * ユーザー情報を格納するストア
 * - null: 未ログイン状態
 * - オブジェクト: ログイン済みユーザーの詳細情報
 * 使用例: $user でアクセス、user.set(data) で更新
 */
export const user = writable(null)

/**
 * 認証状態を管理するストア（true/false）
 * - true: ログイン済み
 * - false: 未ログイン
 * 使用例: $isAuthenticated でアクセス
 * この値が変更されると、すべてのコンポーネントが自動的に再描画される！
 */
export const isAuthenticated = writable(false)

// =============================================================================
// AuthService: 認証に関するすべての処理を管理するクラス
// =============================================================================
class AuthService {
  constructor() {
    this.refreshTimer = null
  }

  /**
   * アクセストークンの自動リフレッシュをスケジュール
   * トークンの有効期限の85%が経過したタイミングでリフレッシュ
   */
  scheduleTokenRefresh() {
    // 既存のタイマーをクリア
    if (this.refreshTimer) {
      clearTimeout(this.refreshTimer)
    }

    const accessToken = getAuthStorage().getAccessToken()
    if (!accessToken) return

    try {
      const decoded = jwtDecode(accessToken)
      const exp = decoded.exp || 0
      const expiryTime = exp * 1000 // Convert to milliseconds
      const currentTime = Date.now()
      const timeUntilExpiry = expiryTime - currentTime

      // 85%の時点でリフレッシュ（最低でも1分前）
      const refreshTime = Math.max(timeUntilExpiry * 0.85, 60000)

      console.log(`Scheduling token refresh in ${Math.round(refreshTime / 1000 / 60)} minutes`)

      this.refreshTimer = setTimeout(async () => {
        try {
          await this.refreshToken()
          console.log('Token refreshed successfully')
        } catch (error) {
          console.error('Failed to refresh token:', error)
        }
      }, refreshTime)
    } catch (error) {
      console.error('Error scheduling token refresh:', error)
    }
  }

  /**
   * トークンをリフレッシュ
   */
  async refreshToken({ redirectOnFailure = true } = {}) {
    await ensureAuthStorageReady()
    if (!getAuthStorage().canRefresh()) {
      throw new Error('No refresh token available')
    }

    try {
      // api.js の single-flight を共有し、interceptor 経路との二重 refresh を防ぐ。
      const data = await refreshTokensSingleFlight()
      await this.finalizeAuthentication(data)
      return data
    } catch (error) {
      if (isAccountDeletedError(error)) {
        user.set(null)
        isAuthenticated.set(false)
        if (!isAccountDeletedHandled(error)) {
          await redirectAfterAccountDeleted(() => getAuthStorage().clearAuthTokens(), error)
        }
        throw error
      }
      // リフレッシュ失敗時はログアウト
      if (redirectOnFailure) {
        await this.logout()
      } else {
        await getAuthStorage().clearAuthTokens()
        user.set(null)
        isAuthenticated.set(false)
      }
      throw error
    }
  }

  /**
   * ログイン処理
   * @param {string} email - メールアドレス
   * @param {string} password - パスワード
   * @returns {Promise} - API レスポンス
   */
  async login(email, password) {
    try {
      // 1. API でログイン認証
      const response = await api.post('/auth/login', { email, password })
      await this.finalizeAuthentication(response.data)
      return response.data
    } catch (error) {
      // エラーはコンポーネント側でハンドリング
      throw error
    }
  }

  /**
   * メール確認処理
   * @param {string} token - メール確認トークン
   * @returns {Promise} - API レスポンス
   */
  async verifyEmail(token) {
    try {
      const response = await api.post(`/auth/verify-email/${token}`)
      return response.data
    } catch (error) {
      throw error
    }
  }

  /**
   * Google OAuth認証処理
   * @param {string} credential - GoogleのJWTクレデンシャル
   * @returns {Promise} - API レスポンス
   */
  async googleAuth(credential) {
    try {
      // 1. Googleクレデンシャルをバックエンドに送信
      const response = await api.post('/auth/google', { credential })
      await this.finalizeAuthentication(response.data)
      return response.data
    } catch (error) {
      throw error
    }
  }

  /**
   * 現在ログイン中のユーザー情報を取得
   * - APIからユーザー詳細を取得
   * - 取得成功時: ストアを更新してisAuthenticated = true
   * - 取得失敗時: ストアをクリアしてisAuthenticated = false
   */
  async fetchUser() {
    try {
      // 1. 認証付きでユーザー情報APIを呼び出し
      // （api.js のインターセプターが自動的にトークンを付与）
      const response = await api.get('/auth/me')

      // 2. 🎯 ここがSvelteの魔法！ストア更新
      user.set(response.data) // ユーザー情報をストアに保存
      isAuthenticated.set(true) // 認証状態をtrueに設定

      // この瞬間、アプリ全体の $user, $isAuthenticated が自動更新される！
      return response.data
    } catch (error) {
      // 3. エラー時（トークン無効など）はログアウト状態に
      user.set(null)
      isAuthenticated.set(false)
      throw error
    }
  }

  async finalizeAuthentication(data) {
    await ensureAuthStorageReady()
    const { access, refresh } = data
    await getAuthStorage().setAuthTokens(access, refresh)
    this.scheduleTokenRefresh()
    await this.fetchUser()
    return data
  }

  /**
   * ログアウト処理
   * - サーバー側で refresh トークンを失効（blacklist）させる
   * - トークンを現在の auth storage から削除
   * - ストアをクリア
   * - トップページ（ランディング）にリダイレクト
   */
  async logout() {
    // 1. リフレッシュタイマーをクリア
    if (this.refreshTimer) {
      clearTimeout(this.refreshTimer)
      this.refreshTimer = null
    }

    // 2. サーバー側で refresh を失効させる（ローカル削除前に、まだトークンがあるうちに）。
    //    ベストエフォート: 失敗してもローカルログアウトは続行する。
    await serverLogout()

    // 3. 保存されているトークンを削除
    await getAuthStorage().clearAuthTokens()

    // 4. 🎯 ストアをクリア（アプリ全体が即座に未認証状態に！）
    user.set(null)
    isAuthenticated.set(false)

    // 5. トップページ（ランディング）へ強制移動
    window.location.href = '/'
  }

  /**
   * 認証状態をチェック
   * - Cookieにトークンがあるか確認
   * - access_tokenがあれば fetchUser() でユーザー情報を取得
   * - access_tokenがなくてもrefresh_tokenがあればリフレッシュを試みる
   *
   * @returns {Promise<boolean>} - 認証状態
   *
   * 使用場面: アプリ起動時（App.svelte の onMount）
   */
  async checkAuth() {
    await ensureAuthStorageReady()

    // 1. auth storage からアクセストークンとリフレッシュトークンを取得
    const accessToken = getAuthStorage().getAccessToken()
    const canRefresh = getAuthStorage().canRefresh()

    if (accessToken) {
      try {
        // 2. アクセストークンがあれば、ユーザー情報を取得してストア更新
        await this.fetchUser()

        // 3. トークンリフレッシュをスケジュール
        this.scheduleTokenRefresh()

        return true
      } catch (error) {
        // 4. アクセストークンが無効な場合、リフレッシュトークンで試みる
        if (canRefresh) {
          try {
            await this.refreshToken({ redirectOnFailure: false })
            await this.fetchUser()
            return true
          } catch (refreshError) {
            console.error('Failed to refresh token on checkAuth:', refreshError)
            return false
          }
        }
        return false
      }
    }

    // 5. アクセストークンがないが、リフレッシュトークンがある場合
    if (canRefresh) {
      try {
        await this.refreshToken({ redirectOnFailure: false })
        await this.fetchUser()
        return true
      } catch (error) {
        console.error('Failed to refresh token on checkAuth:', error)
        return false
      }
    }

    // 6. 両方のトークンがない場合は未認証
    return false
  }
}

// =============================================================================
// シングルトンパターン: アプリ全体で同一のインスタンスを使用
// =============================================================================
export const authService = new AuthService()

// =============================================================================
// 🎯 Svelteストアの使い方まとめ
// =============================================================================
/*
コンポーネント内での使用例:

<script>
  import { user, isAuthenticated, authService } from './lib/auth.js';
  
  // ストアの値にアクセス（$マークでリアクティブ）
  $: console.log('ユーザー:', $user);
  $: console.log('認証状態:', $isAuthenticated);
</script>

{#if $isAuthenticated}
  <p>ようこそ、{$user.full_name}さん！</p>
  <button on:click={authService.logout}>ログアウト</button>
{:else}
  <p>ログインしてください</p>
{/if}

重要ポイント:
- $ マークを付けると、ストアの値が変更時に自動再描画
- user.set() や isAuthenticated.set() でストア更新
- 一箇所で更新すると、すべてのコンポーネントに即座に反映
*/
