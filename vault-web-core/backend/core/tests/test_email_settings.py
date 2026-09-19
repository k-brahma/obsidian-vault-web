import importlib
import sys

import pytest
from django.core.exceptions import ImproperlyConfigured


def reload_settings_module():
    sys.modules.pop('core.settings', None)
    settings = importlib.import_module('core.settings')
    return importlib.reload(settings)


def test_prod_defaults_to_amazon_ses(monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.delenv('EMAIL_SERVICE_PROVIDER', raising=False)
    monkeypatch.delenv('AWS_SES_REGION', raising=False)
    monkeypatch.delenv('AWS_SES_ACCESS_KEY_ID', raising=False)
    monkeypatch.delenv('AWS_SES_SECRET_ACCESS_KEY', raising=False)
    monkeypatch.delenv('AWS_SES_SESSION_TOKEN', raising=False)
    monkeypatch.delenv('AWS_REGION', raising=False)
    monkeypatch.delenv('AWS_DEFAULT_REGION', raising=False)

    settings = reload_settings_module()

    assert settings.EMAIL_SERVICE_PROVIDER == 'amazon_ses'
    assert settings.EMAIL_BACKEND == 'anymail.backends.amazon_ses.EmailBackend'
    assert 'AMAZON_SES_CLIENT_PARAMS' not in settings.ANYMAIL


def test_prod_uses_amazon_ses_region_when_present(monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.setenv('EMAIL_SERVICE_PROVIDER', 'amazon_ses')
    monkeypatch.setenv('AWS_SES_REGION', 'ap-northeast-1')
    monkeypatch.delenv('AWS_SES_ACCESS_KEY_ID', raising=False)
    monkeypatch.delenv('AWS_SES_SECRET_ACCESS_KEY', raising=False)
    monkeypatch.delenv('AWS_SES_SESSION_TOKEN', raising=False)

    settings = reload_settings_module()

    assert settings.ANYMAIL['AMAZON_SES_CLIENT_PARAMS'] == {
        'region_name': 'ap-northeast-1'
    }


def test_prod_uses_dedicated_amazon_ses_credentials_when_present(monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.setenv('EMAIL_SERVICE_PROVIDER', 'amazon_ses')
    monkeypatch.setenv('AWS_SES_REGION', 'ap-northeast-1')
    monkeypatch.setenv('AWS_SES_ACCESS_KEY_ID', 'ses-key')
    monkeypatch.setenv('AWS_SES_SECRET_ACCESS_KEY', 'ses-secret')

    settings = reload_settings_module()

    assert settings.ANYMAIL['AMAZON_SES_CLIENT_PARAMS'] == {
        'region_name': 'ap-northeast-1',
        'aws_access_key_id': 'ses-key',
        'aws_secret_access_key': 'ses-secret',
    }


def test_prod_preserves_sendgrid_config_when_selected(monkeypatch):
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.setenv('EMAIL_SERVICE_PROVIDER', 'sendgrid')
    monkeypatch.setenv('SENDGRID_API_KEY', 'test-key')

    settings = reload_settings_module()

    assert settings.EMAIL_BACKEND == 'anymail.backends.sendgrid.EmailBackend'
    assert settings.ANYMAIL['SENDGRID_API_KEY'] == 'test-key'


def test_vault_audio_storage_defaults_to_private_local_storage(monkeypatch):
    """R2 未設定では読み上げ音声を private media storage に保存することを確認する。"""
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.delenv('USE_R2_MEDIA', raising=False)

    settings = reload_settings_module()

    assert settings.STORAGES['vault_audio'] == {
        'BACKEND': 'vault.storage.PrivateMediaStorage',
    }


def test_vault_audio_storage_r2_requires_bucket_and_endpoint(monkeypatch):
    """R2 有効時に bucket か endpoint が無ければ起動時に止めることを確認する。"""
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.setenv('USE_R2_MEDIA', 'True')
    monkeypatch.setenv('R2_ACCOUNT_ID', 'account-1')
    monkeypatch.delenv('R2_MEDIA_BUCKET_NAME', raising=False)

    with pytest.raises(ImproperlyConfigured):
        reload_settings_module()


def test_vault_audio_storage_uses_r2_when_enabled(monkeypatch):
    """R2 有効時は読み上げ音声だけを R2 storage に差し替えることを確認する。"""
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('FIELD_ENCRYPTION_KEY', 'test-field-key')
    monkeypatch.setenv('ENV', 'PROD')
    monkeypatch.setenv('USE_R2_MEDIA', 'True')
    monkeypatch.setenv('R2_ACCOUNT_ID', 'account-1')
    monkeypatch.setenv('R2_ACCESS_KEY_ID', 'r2-key')
    monkeypatch.setenv('R2_SECRET_ACCESS_KEY', 'r2-secret')
    monkeypatch.setenv('R2_MEDIA_BUCKET_NAME', 'media-bucket')

    settings = reload_settings_module()

    assert settings.R2_ENDPOINT_URL == 'https://account-1.r2.cloudflarestorage.com'
    assert settings.R2_REGION_NAME == 'auto'
    assert settings.R2_ADDRESSING_STYLE == 'path'
    assert settings.R2_MEDIA_BUCKET_NAME == 'media-bucket'
    assert settings.R2_VAULT_AUDIO_LOCATION == 'private/audio'
    assert settings.STORAGES['default'] == {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    }
    assert settings.STORAGES['vault_audio'] == {
        'BACKEND': 'vault.storage.R2VaultAudioStorage',
    }
