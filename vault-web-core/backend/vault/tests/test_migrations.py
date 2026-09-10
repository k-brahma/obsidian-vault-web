"""vault の migration を実際に流して、データの引き継ぎを確認する。

本番には embedding 済みのチャンクが入っており、作り直しには時間がかかる。
「ユーザーが 1 人なら引き継ぐ」という分岐は :mod:`vault.migration_helpers` の
単体テストでも見ているが、**スキーマ変更と一緒に流したときに本当に行が残るか**
はここでしか分からない。

スキーマ操作は transaction で巻き戻せないため、テストの最後で必ず最新まで
戻す（戻せないと後続のテストが壊れる）。
"""

import pytest
from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from vault.migration_helpers import AmbiguousVaultOwnerError
from vault.tests.conftest import unique_email
from vault.validators import DEFAULT_GIT_AUTHOR_EMAIL

LEGACY = ('vault', '0001_initial')
BEFORE_AUTHOR_FIX = ('vault', '0003_git_author_email_default')

#: 0004 が置き換える旧既定値。
LEGACY_GIT_AUTHOR_EMAIL = 'vault-web@localhost'


def latest_target():
    """``vault`` の最新 migration を graph から取る。

    固定値で書くと migration を足すたびに古い状態へ戻すことになり、**その後の
    テストが存在しないテーブルを引いて壊れる**（ユーザー削除の cascade など）。
    追随を忘れないよう、名前ではなく leaf node から決める。
    """
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    return executor.loader.graph.leaf_nodes('vault')[0]


def _migrate(target):
    """``vault`` アプリを ``target`` の状態まで移動し、その時点の apps を返す。"""
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate([target])
    executor.loader.build_graph()
    return executor.loader.project_state([target]).apps


@pytest.fixture
def at_legacy_schema(django_db_setup, django_db_blocker):
    """0001 まで巻き戻した状態を作り、テスト後に必ず最新まで戻す。"""
    with django_db_blocker.unblock():
        yield _migrate(LEGACY)
        _migrate(latest_target())


@pytest.fixture
def before_author_fix(django_db_setup, django_db_blocker):
    """0003（author の既定値を直す前）まで戻し、テスト後に最新まで戻す。"""
    with django_db_blocker.unblock():
        yield _migrate(BEFORE_AUTHOR_FIX)
        _migrate(latest_target())


def _seed_legacy_rows(apps, *, notes: int) -> None:
    """``user`` を持たない時代の Note / NoteChunk / SyncState を作る。"""
    note_model = apps.get_model('vault', 'Note')
    chunk_model = apps.get_model('vault', 'NoteChunk')
    sync_model = apps.get_model('vault', 'SyncState')

    dimensions = settings.OPENAI_EMBEDDING_DIMENSIONS
    for index in range(notes):
        note = note_model.objects.create(
            path=f'40_Knowledge/legacy-{index}.md',
            title=f'legacy {index}',
            content_hash=f'hash-{index}',
            size=10,
        )
        chunk_model.objects.create(
            note=note,
            ordinal=0,
            heading='## 見出し',
            content=f'本文 {index}',
            embedding=[0.01] * dimensions,
        )
    sync_model.objects.create(head_commit='abc123')


def _cleanup_vault_tables() -> None:
    """vault の行を消す（スキーマ操作は transaction で巻き戻らないため手で片付ける）。"""
    with connection.cursor() as cursor:
        cursor.execute('TRUNCATE vault_notechunk, vault_note, vault_syncstate CASCADE')


@pytest.mark.django_db(transaction=True)
class TestMultitenantMigration:
    def test_keeps_notes_chunks_and_embeddings_for_a_single_user(
        self, at_legacy_schema, django_user_model
    ):
        """利用者が 1 人なら Note / NoteChunk / embedding がそのまま残ることを確認する。"""
        owner = django_user_model.objects.create_user(
            email=unique_email('legacy-owner'), password='x'
        )
        _seed_legacy_rows(at_legacy_schema, notes=3)

        apps = _migrate(latest_target())

        note_model = apps.get_model('vault', 'Note')
        chunk_model = apps.get_model('vault', 'NoteChunk')
        sync_model = apps.get_model('vault', 'SyncState')
        try:
            assert note_model.objects.count() == 3
            assert note_model.objects.filter(user_id=owner.id).count() == 3
            assert chunk_model.objects.count() == 3
            assert chunk_model.objects.filter(embedding__isnull=False).count() == 3
            assert sync_model.objects.get().user_id == owner.id
        finally:
            _cleanup_vault_tables()
            django_user_model.objects.filter(id=owner.id).delete()

    def test_stops_instead_of_dropping_rows_when_the_owner_is_ambiguous(
        self, at_legacy_schema, django_user_model
    ):
        """利用者が複数なら索引を消さずに migration が止まることを確認する。"""
        first = django_user_model.objects.create_user(email=unique_email('a'), password='x')
        second = django_user_model.objects.create_user(email=unique_email('b'), password='x')
        _seed_legacy_rows(at_legacy_schema, notes=2)
        note_model = at_legacy_schema.get_model('vault', 'Note')

        try:
            with pytest.raises(AmbiguousVaultOwnerError):
                _migrate(latest_target())

            # 例外で止まったので索引は手つかずのまま残っている
            assert note_model.objects.count() == 2
        finally:
            # 先に行を消してから最新スキーマへ。ユーザー削除は cascade で
            # vault_vaultconfig を参照するため、スキーマを戻した後に行う。
            _cleanup_vault_tables()
            _migrate(latest_target())
            django_user_model.objects.filter(id__in=[first.id, second.id]).delete()


@pytest.mark.django_db(transaction=True)
class TestLegacyGitAuthorEmailMigration:
    """``0004`` が旧既定値だけを置き換えることを確認する。

    frontend は ``GET /config/`` の値をそのまま ``PUT`` するので、
    ``vault-web@localhost`` が残っていると設定を触っていないのに保存が 400 に
    なる（ドメインにドットが無く形式チェックを通らない）。
    """

    def test_replaces_only_the_legacy_default(self, before_author_fix, django_user_model):
        """旧既定値の行だけを更新し、利用者が入れた値には触らないことを確認する。"""
        config_model = before_author_fix.get_model('vault', 'VaultConfig')
        legacy_user = django_user_model.objects.create_user(
            email=unique_email('legacy-author'), password='x'
        )
        custom_user = django_user_model.objects.create_user(
            email=unique_email('custom-author'), password='x'
        )
        legacy = config_model.objects.create(
            user_id=legacy_user.id, git_author_email=LEGACY_GIT_AUTHOR_EMAIL
        )
        custom = config_model.objects.create(
            user_id=custom_user.id, git_author_email='me@example.org'
        )

        apps = _migrate(latest_target())

        config_model = apps.get_model('vault', 'VaultConfig')
        try:
            assert config_model.objects.get(pk=legacy.pk).git_author_email == (
                DEFAULT_GIT_AUTHOR_EMAIL
            )
            assert config_model.objects.get(pk=custom.pk).git_author_email == 'me@example.org'
        finally:
            config_model.objects.filter(pk__in=[legacy.pk, custom.pk]).delete()
            django_user_model.objects.filter(
                id__in=[legacy_user.id, custom_user.id]
            ).delete()
