"""vault テスト共通の fixture。

GitHub には一切触れず、``tmp_path`` に作った bare リポジトリを
``VAULT_REPO_URL`` に指定して git 操作を検証する。テストデータはすべて架空。
"""

import subprocess

import pytest
from django.contrib.auth import get_user_model

from accounts.auth import get_tokens_for_user
from vault.services import get_vault_service, reset_vault_service

User = get_user_model()

#: seed リポジトリに入れる架空のノート（vault の実データは使わない）。
SEED_NOTES = {
    '00_Inbox/keep.md': '---\ntags: [inbox]\n---\n\n# Keep\n\nサンプルの受信メモ。\n',
    '40_Knowledge/sample.md': (
        '---\ntitle: サンプル知識\ntags: [demo, python]\n---\n\n'
        '# サンプル知識\n\n導入の段落。alpha という語を含む。\n\n'
        '## 使い方\n\nbeta の説明。[[別のノート]] を参照。\n\n'
        '## 注意\n\ngamma に注意する。\n'
    ),
    '40_Knowledge/別のノート.md': (
        '# 別のノート\n\nこのノートは [[サンプル知識]] から参照される。\n'
    ),
    '10_Daily/2020-01-01.md': '# 2020-01-01\n\n日次メモ。alpha と beta の両方を含む。\n',
    # 除外ディレクトリ配下（インデックスにもツリーにも出てはいけない）
    'scripts/tool.md': '# ツール\n\n除外対象。\n',
    # 非 Markdown（対象外）
    '40_Knowledge/data.txt': 'not markdown\n',
}


def _git(args, cwd):
    """テスト用の git 実行ヘルパー（失敗したら即座に落とす）。"""
    result = subprocess.run(
        ['git', *args], cwd=str(cwd), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, f'git {args} failed: {result.stderr}'
    return result


@pytest.fixture
def bare_repo(tmp_path):
    """架空のノートを 1 commit 積んだ bare リポジトリを作って返す。"""
    bare = tmp_path / 'origin.git'
    bare.mkdir()
    _git(['init', '--bare', '--initial-branch=main', '.'], cwd=bare)

    seed = tmp_path / 'seed'
    seed.mkdir()
    _git(['init', '--initial-branch=main', '.'], cwd=seed)
    _git(['config', 'user.email', 'seed@example.com'], cwd=seed)
    _git(['config', 'user.name', 'Seed'], cwd=seed)

    for rel_path, content in SEED_NOTES.items():
        target = seed / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8', newline='\n')

    _git(['add', '-A'], cwd=seed)
    _git(['commit', '-m', 'seed'], cwd=seed)
    _git(['remote', 'add', 'origin', str(bare)], cwd=seed)
    _git(['push', 'origin', 'main'], cwd=seed)
    return bare


@pytest.fixture
def vault_settings(settings, tmp_path, bare_repo, db):
    """vault の設定をローカル bare リポジトリ向けに差し替える。

    ``VAULT_SSH_KEY_PATH`` を空にすることで ``GIT_SSH_COMMAND`` を付けず、
    ローカルパスの clone がそのまま動くようにする。``list_tree`` などが
    インデックスを引くため DB も有効にしておく。
    """
    settings.VAULT_REPO_URL = str(bare_repo)
    settings.VAULT_BRANCH = 'main'
    settings.VAULT_CLONE_DIR = str(tmp_path / 'work' / 'repo')
    settings.VAULT_SSH_KEY_PATH = ''
    settings.VAULT_INBOX_DIR = '00_Inbox'
    settings.VAULT_INDEX_EXCLUDE_DIRS = ['scripts', 'tmp', 'logs', 'config', 'templates']
    settings.VAULT_GITHUB_BLOB_URL = 'https://github.com/example/vault/blob/{branch}/{path}?plain=1'
    settings.VAULT_GIT_AUTHOR_NAME = 'vault-web-test'
    settings.VAULT_GIT_AUTHOR_EMAIL = 'vault-web-test@example.com'
    settings.OPENAI_API_KEY = ''
    reset_vault_service()
    yield settings
    reset_vault_service()


@pytest.fixture
def service(vault_settings):
    """clone 済みの :class:`~vault.services.VaultService`。

    ``vault_settings`` を先に効かせてから生成する必要があるため、``reset`` 済みの
    シングルトンをここで取り直している。
    """
    svc = get_vault_service()
    svc.ensure_repo()
    return svc


@pytest.fixture
def user(db):
    """テスト用のログインユーザー。"""
    return User.objects.create_user(
        email='vault-user@example.com',
        password='testpass123',
        full_name='Vault User',
        email_verified=True,
    )


@pytest.fixture
def auth_headers(user):
    """``Authorization: Bearer <access>`` ヘッダ（Django test client 用）。"""
    return {'HTTP_AUTHORIZATION': f'Bearer {get_tokens_for_user(user)["access"]}'}
