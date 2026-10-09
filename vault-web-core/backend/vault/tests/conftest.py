"""vault テスト共通の fixture。

GitHub には一切触れず、``tmp_path`` に作った bare リポジトリを
``VaultConfig.repo_url`` に指定して git 操作を検証する。テストデータはすべて架空。

``repo_url`` にローカルパスを入れられるのは **ORM から直接作るから**で、
API 経由（``PUT /config/``）では :func:`vault.validators.validate_repo_url` が
SSH 形式以外を弾く。検証そのものは ``test_multitenancy.py`` で確認する。
"""

import subprocess
import uuid

import pytest
from django.contrib.auth import get_user_model

from accounts.auth import get_tokens_for_user
from vault.models import VaultConfig
from vault.services import VaultService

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
    # CSV の台帳（インデックス対象。frontmatter は持たない）
    '40_Knowledge/ledger.csv': (
        'id,item,status\n'
        '1,sample-item-one,open\n'
        '2,zetacell-item,closed\n'
        '3,sample-item-three,open\n'
    ),
    # 非 Markdown・非 CSV（対象外）
    '40_Knowledge/data.txt': 'not markdown\n',
}

#: テストで使う blob URL テンプレート（GitHub には出ない）。
TEST_BLOB_URL = 'https://github.com/example/vault/blob/{branch}/{path}?plain=1'

#: 既定の除外ディレクトリ（settings ではなく config が持つようになった）。
TEST_EXCLUDE_DIRS = ['scripts', 'tmp', 'logs', 'config', 'templates']


def _git(args, cwd):
    """テスト用の git 実行ヘルパー（失敗したら即座に落とす）。"""
    result = subprocess.run(
        ['git', *args], cwd=str(cwd), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, f'git {args} failed: {result.stderr}'
    return result


def make_bare_repo(root, name: str = 'origin.git', notes=None):
    """架空のノートを 1 commit 積んだ bare リポジトリを作って返す。

    ユーザーごとに別のリモートを用意したい隔離テストからも使うため、
    置き場所と中身を引数で差し替えられるようにしている。
    """
    bare = root / name
    bare.mkdir()
    _git(['init', '--bare', '--initial-branch=main', '.'], cwd=bare)

    seed = root / f'seed-{name}'
    seed.mkdir()
    _git(['init', '--initial-branch=main', '.'], cwd=seed)
    _git(['config', 'user.email', 'seed@example.com'], cwd=seed)
    _git(['config', 'user.name', 'Seed'], cwd=seed)

    for rel_path, content in (notes or SEED_NOTES).items():
        target = seed / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8', newline='\n')

    _git(['add', '-A'], cwd=seed)
    _git(['commit', '-m', 'seed'], cwd=seed)
    _git(['remote', 'add', 'origin', str(bare)], cwd=seed)
    _git(['push', 'origin', 'main'], cwd=seed)
    return bare


def make_vault_config(user, repo_url, **overrides) -> VaultConfig:
    """テスト用の :class:`~vault.models.VaultConfig` を ORM 直接で作る。

    ``clean()`` を通さないため、ローカルパスの ``repo_url`` をそのまま入れられる。
    """
    defaults = {
        'repo_url': str(repo_url),
        'branch': 'main',
        'git_author_name': 'vault-web-test',
        'git_author_email': 'vault-web-test@example.com',
        'inbox_dir': '00_Inbox',
        'index_exclude_dirs': list(TEST_EXCLUDE_DIRS),
        'github_blob_url': TEST_BLOB_URL,
    }
    defaults.update(overrides)
    return VaultConfig.objects.create(user=user, **defaults)


@pytest.fixture
def bare_repo(tmp_path):
    """架空のノートを 1 commit 積んだ bare リポジトリ。"""
    return make_bare_repo(tmp_path)


@pytest.fixture
def vault_env(settings, tmp_path):
    """clone・鍵・ロックの置き場所をテスト専用ディレクトリに向ける。

    ``VAULT_DATA_DIR`` 配下にユーザー ID ごとの作業領域と ``.locks/`` が掘られる。
    embedding と読み上げは既定で無効（OpenAI / ElevenLabs を呼ばない。開発者の
    ``.env`` にキーがあってもテスト結果が変わらないようにする）。

    ``VAULT_ALLOW_LOCAL_REPOS`` を有効にするのは ``tmp_path`` の bare リポジトリを
    ``repo_url`` に使うため。本番の既定は ``False`` で、使用時の再検証
    （:func:`vault.validators.ensure_repo_url_allowed`）がローカルパスを弾く。
    """
    settings.VAULT_DATA_DIR = str(tmp_path / 'vault-data')
    settings.VAULT_ALLOW_LOCAL_REPOS = True
    settings.OPENAI_API_KEY = ''
    settings.ELEVENLABS_API_KEY = ''
    return settings


def unique_email(prefix: str) -> str:
    """テストごとに衝突しないメールアドレスを作る。

    ``django_db(transaction=True)`` のテストはテーブルを truncate するので、
    固定アドレスだと**実行順によっては**別テストの行と衝突して
    ``IntegrityError`` になる（単体では通るのに全体実行で落ちる形）。
    """
    return f'{prefix}-{uuid.uuid4().hex[:12]}@example.com'


@pytest.fixture
def user(db):
    """テスト用のログインユーザー。"""
    return User.objects.create_user(
        email=unique_email('vault-user'),
        password='testpass123',
        full_name='Vault User',
        email_verified=True,
    )


@pytest.fixture
def other_user(db):
    """隔離の検証に使う 2 人目のユーザー。"""
    return User.objects.create_user(
        email=unique_email('vault-other'),
        password='testpass123',
        full_name='Other User',
        email_verified=True,
    )


@pytest.fixture
def vault_config(user, bare_repo, vault_env):
    """1 人目のユーザーの vault 設定（ローカル bare リポジトリを指す）。"""
    return make_vault_config(user, bare_repo)


@pytest.fixture
def service(vault_config):
    """clone 済みの :class:`~vault.services.VaultService`。"""
    svc = VaultService(vault_config)
    svc.ensure_repo()
    return svc


@pytest.fixture
def indexing_service(user, vault_env):
    """git に触らない検索テスト用のサービス（clone しない）。

    検索はインデックス（DB）だけを見るので、リモートも作業ツリーも要らない。
    ``github_url`` の組み立てに ``VaultConfig`` が必要なのでサービスは作る。
    """
    config = make_vault_config(user, 'git@example.com:owner/vault.git')
    return VaultService(config)


@pytest.fixture
def auth_headers(user):
    """``Authorization: Bearer <access>`` ヘッダ（Django test client 用）。"""
    return {'HTTP_AUTHORIZATION': f'Bearer {get_tokens_for_user(user)["access"]}'}


@pytest.fixture
def other_auth_headers(other_user):
    """2 人目のユーザーの Authorization ヘッダ。"""
    return {'HTTP_AUTHORIZATION': f'Bearer {get_tokens_for_user(other_user)["access"]}'}
