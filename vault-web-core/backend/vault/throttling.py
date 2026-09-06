"""``/api/vault/`` のレート制限。

django-ninja の throttle はデコレート時にインスタンスが確定し、そのまま
**全リクエストで共有される**。ninja の ``SimpleRateThrottle`` は判定のたびに
``self.key`` / ``self.history`` を書き換えるので、gthread のように 1 プロセスで
複数リクエストを並行処理すると別ユーザーのカウンタを取り違えうる。

そこでこのクラスは判定用の状態を持たず、**判定のたびに使い捨ての throttle を
作る**。レートも都度 settings から読むので、設定を差し替えるテストからも触れる
（空文字なら素通し。PROD 以外の既定）。

``AuthRateThrottle`` の既定は scope が ``auth`` 固定で、そのままだと sync と
チャットと設定操作が**同じカウンタを共有**してしまう。用途ごとに scope を
分けてカウンタを独立させる。
"""

from contextvars import ContextVar

from django.conf import settings
from ninja.throttling import AuthRateThrottle, BaseThrottle


class SettingsRateThrottle(BaseThrottle):
    """設定値を都度読む、ユーザー単位・用途単位の throttle。

    :param setting_name: レートを持つ settings の属性名。
    :param scope: キャッシュキーの scope。エンドポイント種別ごとに変えて
        カウンタを分ける。
    """

    def __init__(self, setting_name: str, scope: str):
        self.setting_name = setting_name
        self.scope = scope
        # ninja は allow_request が False のあと、同じインスタンスの wait() を
        # 呼ぶ。使い捨て throttle の引き継ぎ先は ContextVar にする。thread local と
        # 違い、async ハンドラや同一スレッド上の別コンテキストでも取り違えない。
        self._current: ContextVar = ContextVar(f'vault_throttle_{scope}', default=None)

    def allow_request(self, request) -> bool:
        """現在の設定値でレート判定する（空なら制限しない）。"""
        self._current.set(None)
        rate = getattr(settings, self.setting_name, '') or ''
        if not rate:
            return True

        throttle = AuthRateThrottle(rate)
        throttle.scope = self.scope
        self._current.set(throttle)
        return throttle.allow_request(request)

    def wait(self):
        """直前の判定に使った throttle の推奨待ち時間（秒）を返す。"""
        throttle = self._current.get()
        return throttle.wait() if throttle is not None else None
