"""AI コンシェルジュの読み上げ音声など、公開してはいけないファイルの保存先。

vault の内容から生成したファイルを ``MEDIA_URL`` で配信してしまわないよう、
``MEDIA_ROOT/private/`` 配下に置き、URL を持たせない。API が認可を通した
うえで本文を返す（``vault.api.speak_chat_message``）。

保存先は ``settings.STORAGES['vault_audio']`` で差し替えられる（本番で R2 /
S3 に置く場合は django-storages の S3Storage を指定する）。
"""

from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage, storages
from django.utils.functional import cached_property
from storages.backends.s3 import S3Storage

#: ``STORAGES`` のエイリアス名。
VAULT_AUDIO_STORAGE_ALIAS = 'vault_audio'

#: ``MEDIA_ROOT`` 配下で非公開ファイルを置くディレクトリ名。
PRIVATE_MEDIA_DIRNAME = 'private'


class PrivateMediaStorage(FileSystemStorage):
    """``MEDIA_ROOT/private/`` に置き、URL を返さないローカル保存。

    ``MEDIA_ROOT`` を都度参照するので、テストで設定を差し替えても追従する
    （``setting_changed`` で cached_property が消える）。
    """

    @cached_property
    def base_location(self):
        return Path(settings.MEDIA_ROOT) / PRIVATE_MEDIA_DIRNAME

    def url(self, name):
        raise ValueError('private media has no public URL')


class R2VaultAudioStorage(S3Storage):
    """Cloudflare R2 に読み上げ音声を非公開保存する storage backend。"""

    bucket_name = settings.R2_MEDIA_BUCKET_NAME
    location = settings.R2_VAULT_AUDIO_LOCATION
    access_key = settings.R2_ACCESS_KEY_ID
    secret_key = settings.R2_SECRET_ACCESS_KEY
    endpoint_url = settings.R2_ENDPOINT_URL
    region_name = settings.R2_REGION_NAME
    addressing_style = settings.R2_ADDRESSING_STYLE
    signature_version = 's3v4'
    default_acl = None
    file_overwrite = False
    querystring_auth = False
    custom_domain = None

    def url(self, name, parameters=None, expire=None, http_method=None):
        raise ValueError('private audio has no public URL')


def vault_audio_storage():
    """``FileField(storage=...)`` に渡す callable。

    インスタンスを直接渡さないのは、migration にストレージの実体ではなく
    この関数への参照を残し、設定で差し替えられるようにするため。
    """
    return storages[VAULT_AUDIO_STORAGE_ALIAS]
