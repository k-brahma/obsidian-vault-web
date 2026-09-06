"""``/api/vault/`` のレート制限。

django-ninja の throttle はデコレート時にインスタンスが確定するため、レートを
import 時に読むと **設定を差し替えるテストから触れなくなる**。ここでは設定名
だけを持ち、判定のたびに現在値を読む。空文字なら素通し（PROD 以外の既定）。

``AuthRateThrottle`` の既定は scope が ``auth`` 固定で、そのままだと sync と
チャットと設定操作が**同じカウンタを共有**してしまう。用途ごとに scope を
分けてカウンタを独立させる。
"""

from django.conf import settings
from ninja.throttling import AuthRateThrottle

#: 設定が空のときに使う仮のレート（実際には判定前に素通しするので使われない）。
PLACEHOLDER_RATE = '1000/d'


class SettingsRateThrottle(AuthRateThrottle):
    """設定値を都度読むユーザー単位の throttle。

    :param setting_name: レートを持つ settings の属性名。
    :param scope: キャッシュキーの scope。エンドポイント種別ごとに変えて
        カウンタを分ける。
    """

    def __init__(self, setting_name: str, scope: str):
        self.setting_name = setting_name
        self.scope = scope
        super().__init__(rate=getattr(settings, setting_name, '') or PLACEHOLDER_RATE)

    def allow_request(self, request) -> bool:
        """現在の設定値でレート判定する（空なら制限しない）。"""
        rate = getattr(settings, self.setting_name, '') or ''
        if not rate:
            return True
        if rate != self.rate:
            self.rate = rate
            self.num_requests, self.duration = self.parse_rate(rate)
        return super().allow_request(request)
