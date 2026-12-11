"""``VaultService`` のパス検証・読み出し・ツリー・Inbox 追加を検証する。

鍵と clone は ``VaultConfig`` が指すユーザー専用ディレクトリに置かれるため、
SSH 周りのテストは DB に保存した鍵から書き出されることを確認する。
"""

import os
import shutil
import stat
import subprocess

import pytest
from django.utils import timezone

from vault import services
from vault.models import ChatThread, Note, NoteChunk, SyncState
from vault.services import (
    VaultBusyError,
    VaultNotConfiguredError,
    VaultPathError,
    VaultPushError,
    VaultService,
    decode_note_bytes,
    generate_deploy_key,
    get_vault_service,
    indexable_suffix,
    reset_data,
    ssh_fingerprint,
)
from vault.tests.conftest import make_vault_config
from vault.validators import VaultConfigError


def _bare_file_list(bare_repo) -> list[str]:
    """bare リポジトリの main に含まれるファイル一覧を返す。

    ``core.quotePath=false`` を付けないと非 ASCII のパスが 8 進エスケープされ、
    日本語ファイル名の比較ができない。
    """
    result = subprocess.run(
        ['git', '-c', 'core.quotePath=false', 'ls-tree', '-r', '--name-only', 'main'],
        cwd=str(bare_repo),
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.stdout.splitlines()


class TestVaultServiceValidatePath:
    @pytest.mark.parametrize(
        'bad_path',
        [
            '../outside.md',
            '40_Knowledge/../../escape.md',
            '/etc/passwd.md',
            'C:/windows/system.md',
            '40_Knowledge\\sample.md',
            '40_Knowledge/sample.txt',
            '40_Knowledge/data.txt',
            '40_Knowledge/ledger.csv.txt',
            '.obsidian/config.md',
            'scripts/ledger.csv',
            '.git/config.md',
            'scripts/tool.md',
            'templates/base.md',
            '',
            '   ',
        ],
    )
    def test_rejects_unsafe_paths(self, service, bad_path):
        """相対外・拡張子違い・ドット始まり・除外ディレクトリを拒否することを確認する。"""
        with pytest.raises(VaultPathError):
            service.validate_path(bad_path)

    def test_accepts_normal_note_path(self, service):
        """通常のノートパスは clone 配下の絶対パスに解決されることを確認する。"""
        resolved = service.validate_path('40_Knowledge/sample.md')

        assert resolved.is_file()
        assert str(resolved).startswith(str(service.clone_dir))

    def test_accepts_csv_path(self, service):
        """`.csv` も読み出し対象として clone 配下に解決されることを確認する。"""
        resolved = service.validate_path('40_Knowledge/ledger.csv')

        assert resolved.is_file()
        assert str(resolved).startswith(str(service.clone_dir))

    def test_error_message_names_allowed_suffixes(self, service):
        """対象外の拡張子のエラー文に `.md / .csv` が示されることを確認する。"""
        with pytest.raises(VaultPathError, match=r'only \.md / \.csv files are accessible'):
            service.validate_path('40_Knowledge/data.txt')

    def test_rejects_symlink(self, service, tmp_path):
        """symlink 経由の読み出しを拒否することを確認する。"""
        target = tmp_path / 'secret.md'
        target.write_text('# secret\n', encoding='utf-8')
        link = service.clone_dir / '40_Knowledge' / 'link.md'
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')

        with pytest.raises(VaultPathError):
            service.validate_path('40_Knowledge/link.md')


class TestVaultServiceReadNote:
    def test_splits_frontmatter_and_body(self, service):
        """frontmatter を dict に、残りを body に分けて返すことを確認する。"""
        note = service.read_note('40_Knowledge/sample.md')

        assert note['frontmatter']['title'] == 'サンプル知識'
        assert note['frontmatter']['tags'] == ['demo', 'python']
        assert note['body'].startswith('# サンプル知識')
        assert '---' not in note['body']
        assert note['content'].startswith('---')

    def test_uses_frontmatter_title_when_present(self, service):
        """frontmatter の title を優先し、無ければファイル名を使うことを確認する。"""
        assert service.read_note('40_Knowledge/sample.md')['title'] == 'サンプル知識'
        assert service.read_note('40_Knowledge/別のノート.md')['title'] == '別のノート'

    def test_broken_yaml_falls_back_to_whole_body(self, service):
        """YAML が壊れていても例外にせず frontmatter を空にすることを確認する。"""
        broken = service.clone_dir / '00_Inbox' / 'broken.md'
        broken.write_text('---\ntitle: [unclosed\n---\n\n# 壊れたノート\n', encoding='utf-8')

        note = service.read_note('00_Inbox/broken.md')

        assert note['frontmatter'] == {}
        assert '# 壊れたノート' in note['body']

    def test_csv_returns_raw_body_without_frontmatter(self, service):
        """CSV は frontmatter を解析せず、全文を body・ファイル名をタイトルにすることを確認する。"""
        note = service.read_note('40_Knowledge/ledger.csv')

        assert note['frontmatter'] == {}
        assert note['body'] == note['content']
        assert note['body'].startswith('id,item,status\n')
        assert note['title'] == 'ledger'
        assert note['github_url'].endswith('40_Knowledge/ledger.csv?plain=1')

    def test_csv_starting_with_dashes_is_not_parsed_as_frontmatter(self, service):
        """先頭が `---` の CSV でも frontmatter として削らないことを確認する。"""
        odd = service.clone_dir / '00_Inbox' / 'odd.csv'
        odd.write_text('---\ntitle: x\n---\na,b\n', encoding='utf-8')

        note = service.read_note('00_Inbox/odd.csv')

        assert note['frontmatter'] == {}
        assert note['body'].startswith('---\ntitle: x')
        assert note['title'] == 'odd'

    def test_missing_file_raises_file_not_found(self, service):
        """存在しないノートは FileNotFoundError になることを確認する。"""
        with pytest.raises(FileNotFoundError):
            service.read_note('00_Inbox/no-such-note.md')


class TestVaultServiceIterNotePaths:
    def test_lists_markdown_and_csv_excluding_excluded_dirs(self, service):
        """`.md` と `.csv` を列挙し、除外ディレクトリとそれ以外の拡張子を外すことを確認する。"""
        (service.clone_dir / 'scripts' / 'hidden.csv').write_text('a,b\n', encoding='utf-8')
        paths = set(service.iter_note_paths())

        assert '40_Knowledge/sample.md' in paths
        assert '40_Knowledge/ledger.csv' in paths
        assert 'scripts/hidden.csv' not in paths
        assert '00_Inbox/keep.md' in paths
        assert 'scripts/tool.md' not in paths
        assert '40_Knowledge/data.txt' not in paths


class TestVaultServiceListTree:
    def test_orders_directories_before_files_by_name(self, service):
        """children がディレクトリ→ファイルの順、かつ名前順であることを確認する。"""
        tree = service.list_tree()
        root_children = tree['root']['children']

        assert [c['type'] for c in root_children] == ['dir'] * len(root_children)
        assert [c['name'] for c in root_children] == ['00_Inbox', '10_Daily', '40_Knowledge']

    def test_excludes_excluded_directories(self, service):
        """除外ディレクトリがツリーに出ないことを確認する。"""
        names = {c['name'] for c in service.list_tree()['root']['children']}

        assert 'scripts' not in names

    def test_file_nodes_carry_metadata_and_github_url(self, service):
        """ファイルノードが title / size / github_url を持つことを確認する。"""
        tree = service.list_tree()
        knowledge = next(c for c in tree['root']['children'] if c['name'] == '40_Knowledge')
        sample = next(c for c in knowledge['children'] if c['name'] == 'sample.md')

        assert sample['type'] == 'file'
        assert sample['title'] == 'サンプル知識'
        assert sample['size'] > 0
        assert sample['github_url'].endswith('40_Knowledge/sample.md?plain=1')

    def test_only_indexable_files_appear(self, service):
        """`.md` / `.csv` だけがツリーに出て、それ以外の拡張子は出ないことを確認する。"""
        tree = service.list_tree()
        knowledge = next(c for c in tree['root']['children'] if c['name'] == '40_Knowledge')
        names = {c['name'] for c in knowledge['children']}

        assert 'ledger.csv' in names
        assert 'data.txt' not in names

    def test_directory_with_only_csv_appears(self, service):
        """`.csv` だけのディレクトリもツリーに出て、タイトルは拡張子抜きになることを確認する。"""
        (service.clone_dir / '50_Ledgers').mkdir()
        (service.clone_dir / '50_Ledgers' / 'log.csv').write_text('a,b\n1,2\n', encoding='utf-8')

        tree = service.list_tree()
        ledgers = next(c for c in tree['root']['children'] if c['name'] == '50_Ledgers')

        assert [c['name'] for c in ledgers['children']] == ['log.csv']
        assert ledgers['children'][0]['title'] == 'log'



class TestVaultServiceGithubUrl:
    def test_encodes_path_segments(self, service):
        """パスが URL エンコードされ、branch が埋め込まれることを確認する。"""
        url = service.github_url('40_Knowledge/別のノート.md')

        assert '/blob/main/' in url
        assert '別のノート' not in url
        assert url.endswith('?plain=1')


class TestVaultServiceBuildInboxFilename:
    def test_replaces_forbidden_characters(self, service):
        """ファイル名に使えない文字を `-` に置換することを確認する。"""
        now = timezone.localtime()
        base, title = service.build_inbox_filename('a/b:c*d?e"f<g>h|i', now)

        assert base == f'{now.strftime("%Y-%m-%d")}-a-b-c-d-e-f-g-h-i'
        assert title == 'a-b-c-d-e-f-g-h-i'

    def test_empty_title_uses_timestamp_memo(self, service):
        """空タイトルは YYYY-MM-DD-HHMM-memo になることを確認する。"""
        now = timezone.localtime()
        base, title = service.build_inbox_filename('   ', now)

        assert base == title == now.strftime('%Y-%m-%d-%H%M-memo')


class TestVaultServiceCreateInboxNote:
    def test_writes_frontmatter_heading_and_body(self, service):
        """frontmatter・見出し・本文を含むファイルを作ることを確認する。"""
        result = service.create_inbox_note('新しいメモ', '本文の中身')

        content = (service.clone_dir / result['path']).read_text(encoding='utf-8')
        assert content.startswith('---\ndate: ')
        assert 'source: vault-web' in content
        assert '# 新しいメモ' in content
        assert '本文の中身' in content

    def test_pushes_commit_to_remote(self, service, bare_repo):
        """commit が bare リポジトリまで push されることを確認する。"""
        result = service.create_inbox_note('共有メモ', '内容')

        assert result['pushed'] is True
        assert result['commit']
        assert result['path'] in _bare_file_list(bare_repo)

    def test_never_overwrites_existing_file(self, service):
        """同名ファイルがあれば -2, -3 と連番を付けることを確認する。"""
        first = service.create_inbox_note('同じ名前', '1 番目')
        second = service.create_inbox_note('同じ名前', '2 番目')
        third = service.create_inbox_note('同じ名前', '3 番目')

        assert first['path'].endswith('-同じ名前.md')
        assert second['path'].endswith('-同じ名前-2.md')
        assert third['path'].endswith('-同じ名前-3.md')
        assert '1 番目' in (service.clone_dir / first['path']).read_text(encoding='utf-8')

    def test_empty_body_is_allowed(self, service):
        """本文が空でもノートを作れることを確認する。"""
        result = service.create_inbox_note('タイトルのみ', '')

        assert (service.clone_dir / result['path']).exists()

    def test_push_failure_keeps_commit_and_raises(self, service):
        """push に失敗しても commit を残し VaultPushError を投げることを確認する。"""
        service._run_git(['remote', 'set-url', 'origin', '/nonexistent/remote.git'])

        with pytest.raises(VaultPushError):
            service.create_inbox_note('送れないメモ', '内容')

        log = service._run_git(['log', '-1', '--format=%s'], check=False)
        assert 'Add inbox note: 送れないメモ' in log.stdout


class TestVaultServiceInboxSafety:
    """Inbox 経由で clone の外へ書けないことを確認する。

    リポジトリの中身は GitHub 側から自由に変えられるので、``00_Inbox`` が
    他テナントの領域を指す symlink に差し替えられている状況を想定する。
    """

    def _symlink_inbox_to(self, service, target) -> None:
        """clone の ``00_Inbox`` を ``target`` を指す symlink に置き換える。"""
        inbox = service.clone_dir / '00_Inbox'
        shutil.rmtree(inbox)
        target.mkdir(parents=True, exist_ok=True)
        try:
            inbox.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')

    def test_rejects_inbox_that_is_a_symlink_to_another_tenant(
        self, service, other_user, vault_env
    ):
        """他ユーザーの領域を指す Inbox symlink への書き込みを拒否することを確認する。"""
        victim = make_vault_config(other_user, 'git@github.com:example/other.git')
        victim_inbox = victim.clone_dir / '00_Inbox'
        self._symlink_inbox_to(service, victim_inbox)

        with pytest.raises(VaultPathError):
            service.create_inbox_note('侵入', '本文')

        assert list(victim_inbox.iterdir()) == []

    def test_rejects_inbox_symlink_pointing_outside_the_clone(self, service, tmp_path):
        """clone の外を指す Inbox symlink を拒否することを確認する。"""
        outside = tmp_path / 'outside-inbox'
        self._symlink_inbox_to(service, outside)

        with pytest.raises(VaultPathError):
            service.create_inbox_note('外へ', '本文')

        assert list(outside.iterdir()) == []

    def test_rejects_inbox_ancestor_that_is_a_symlink(self, service, tmp_path):
        """途中のディレクトリが symlink でも拒否することを確認する。"""
        outside = tmp_path / 'nested-target'
        outside.mkdir()
        link = service.clone_dir / 'nested'
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')
        service.inbox_dir = 'nested/inbox'

        with pytest.raises(VaultPathError):
            service.create_inbox_note('入れ子', '本文')

        assert not (outside / 'inbox').exists()

    def test_does_not_follow_a_symlinked_target_file(self, service, tmp_path):
        """作成先が symlink でも実体を上書きしないことを確認する。"""
        outside = tmp_path / 'victim.md'
        outside.write_text('# 元の内容\n', encoding='utf-8')
        now = timezone.localtime()
        base, _ = service.build_inbox_filename('狙われたメモ', now)
        link = service.clone_dir / '00_Inbox' / f'{base}.md'
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')

        result = service.create_inbox_note('狙われたメモ', '新しい本文')

        assert outside.read_text(encoding='utf-8') == '# 元の内容\n'
        assert result['path'].endswith('-2.md')

    def test_creates_the_note_normally_when_inbox_is_a_real_directory(self, service):
        """通常のディレクトリなら従来どおり作成できることを確認する。"""
        result = service.create_inbox_note('普通のメモ', '本文')

        assert (service.clone_dir / result['path']).is_file()


class TestVaultServiceCaptureTitleLimits:
    def test_rejects_a_title_over_the_limit(self, service):
        """上限を超えるタイトルは VaultPathError になることを確認する。"""
        with pytest.raises(VaultPathError, match='title too long'):
            service.build_inbox_filename('あ' * 101, timezone.localtime())

    def test_accepts_a_title_at_the_limit(self, service):
        """上限ちょうどのタイトルは通ることを確認する。"""
        base, title = service.build_inbox_filename('あ' * 100, timezone.localtime())

        assert title == 'あ' * 100
        assert base

    def test_truncates_the_filename_to_a_byte_budget(self, service):
        """日本語タイトルでもファイル名がバイト長上限に収まることを確認する。

        日本語は 1 文字 3 バイトなので、文字数だけ見ていると ENAMETOOLONG で
        ファイル作成に失敗する。
        """
        base, _ = service.build_inbox_filename('あ' * 100, timezone.localtime())

        assert len(base.encode('utf-8')) <= 200

    def test_long_japanese_title_still_creates_a_file(self, service):
        """長い日本語タイトルでも実際にファイルを作れることを確認する。"""
        result = service.create_inbox_note('あ' * 100, '本文')

        assert (service.clone_dir / result['path']).is_file()


class TestVaultServicePull:
    def test_pulls_new_commit_from_remote(self, service, bare_repo, tmp_path):
        """リモートに積まれた commit を取り込むことを確認する。"""
        clone = tmp_path / 'other'
        subprocess.run(
            ['git', 'clone', str(bare_repo), str(clone)], capture_output=True, timeout=60
        )
        subprocess.run(['git', 'config', 'user.email', 'o@example.com'], cwd=clone, timeout=60)
        subprocess.run(['git', 'config', 'user.name', 'Other'], cwd=clone, timeout=60)
        (clone / '00_Inbox' / 'from-remote.md').write_text('# 追加\n', encoding='utf-8')
        subprocess.run(['git', 'add', '-A'], cwd=clone, capture_output=True, timeout=60)
        subprocess.run(['git', 'commit', '-m', 'add'], cwd=clone, capture_output=True, timeout=60)
        subprocess.run(
            ['git', 'push', 'origin', 'main'], cwd=clone, capture_output=True, timeout=60
        )

        result = service.pull()

        assert result['pulled'] is True
        assert result['before'] != result['after']
        assert (service.clone_dir / '00_Inbox' / 'from-remote.md').exists()

    def test_no_change_reports_not_pulled(self, service):
        """リモートに変更が無ければ pulled=False になることを確認する。"""
        result = service.pull()

        assert result['pulled'] is False
        assert result['before'] == result['after']


class TestVaultServiceHeadInfo:
    def test_returns_sha_and_committed_at(self, service):
        """HEAD の sha と commit 日時を返すことを確認する。"""
        sha, committed_at = service.head_info()

        assert sha and len(sha) == 40
        assert committed_at is not None


class TestVaultServiceHasCommit:
    def test_true_for_head(self, service):
        """clone にある commit なら True を返すことを確認する。"""
        sha, _ = service.head_info()

        assert service.has_commit(sha) is True

    def test_false_for_unknown_or_empty(self, service):
        """clone に無い sha と空値は False を返すことを確認する。"""
        assert service.has_commit('0' * 40) is False
        assert service.has_commit(None) is False
        assert service.has_commit('') is False


class TestVaultServiceChangedNotePaths:
    def test_reports_added_and_removed_markdown(self, service):
        """2 commit 間で追加・削除された .md を分けて返すことを確認する。"""
        before, _ = service.head_info()
        (service.clone_dir / '00_Inbox' / 'added.md').write_text('# 追加\n', encoding='utf-8')
        (service.clone_dir / '00_Inbox' / 'keep.md').unlink()
        service._run_git(['add', '-A'])
        service._run_git(['commit', '-m', 'change'], for_commit=True)
        after, _ = service.head_info()

        changed, removed = service.changed_note_paths(before, after)

        assert '00_Inbox/added.md' in changed
        assert '00_Inbox/keep.md' in removed

    def test_handles_non_ascii_and_renamed_paths(self, service):
        """日本語名の追加・rename も拾うことを確認する（git の引用エスケープ対策）。"""
        before, _ = service.head_info()
        (service.clone_dir / '30_Areas').mkdir(exist_ok=True)
        target = service.clone_dir / '30_Areas' / '職務経歴書（英語）.md'
        target.write_text('# 新規\n', encoding='utf-8')
        service._run_git(['mv', '00_Inbox/keep.md', '00_Inbox/残す.md'])
        service._run_git(['add', '-A'])
        service._run_git(['commit', '-m', 'japanese names'], for_commit=True)
        after, _ = service.head_info()

        changed, removed = service.changed_note_paths(before, after)

        assert '30_Areas/職務経歴書（英語）.md' in changed
        assert '00_Inbox/残す.md' in changed
        assert '00_Inbox/keep.md' in removed

    def test_ignores_excluded_and_non_markdown(self, service):
        """除外ディレクトリと非 Markdown の変更は無視することを確認する。"""
        before, _ = service.head_info()
        (service.clone_dir / 'scripts' / 'tool.md').write_text('# 変更\n', encoding='utf-8')
        (service.clone_dir / '40_Knowledge' / 'data.txt').write_text('changed\n', encoding='utf-8')
        service._run_git(['add', '-A'])
        service._run_git(['commit', '-m', 'excluded change'], for_commit=True)
        after, _ = service.head_info()

        changed, removed = service.changed_note_paths(before, after)

        assert changed == []
        assert removed == []

    def test_picks_up_csv_with_non_ascii_name(self, service):
        """日本語名の `.csv` の追加・削除も拾い、`.txt` は無視することを確認する。"""
        before, _ = service.head_info()
        (service.clone_dir / '30_Areas').mkdir(exist_ok=True)
        ledger = service.clone_dir / '30_Areas' / '台帳（サンプル）.csv'
        ledger.write_text('a,b\n1,2\n', encoding='utf-8')
        (service.clone_dir / '30_Areas' / 'メモ.txt').write_text('x\n', encoding='utf-8')
        (service.clone_dir / '40_Knowledge' / 'ledger.csv').unlink()
        service._run_git(['add', '-A'])
        service._run_git(['commit', '-m', 'csv change'], for_commit=True)
        after, _ = service.head_info()

        changed, removed = service.changed_note_paths(before, after)

        assert changed == ['30_Areas/台帳（サンプル）.csv']
        assert removed == ['40_Knowledge/ledger.csv']

    def test_returns_empty_without_before_commit(self, service):
        """before が無い（初回）ときは空を返すことを確認する。"""
        assert service.changed_note_paths(None, 'abc123') == ([], [])


class TestVaultServiceEnsureRepo:
    def test_clones_once_then_reuses(self, vault_config):
        """初回だけ clone し、2 回目は何もしないことを確認する。"""
        service = VaultService(vault_config)

        assert service.ensure_repo() is True
        assert service.ensure_repo() is False


class TestVaultServicePrepareSshCommand:
    def test_returns_none_without_a_key(self, vault_config):
        """鍵が保存されていなければ GIT_SSH_COMMAND を付けないことを確認する。"""
        service = VaultService(vault_config)

        assert service._prepare_ssh_command() is None
        assert 'GIT_SSH_COMMAND' not in service._git_env()

    def test_writes_key_from_the_database_with_tight_permissions(self, vault_config):
        """DB の鍵をユーザー専用ディレクトリへ 0600 で書き出すことを確認する。

        ssh は緩いパーミッションの鍵を「too open」として拒否するため、
        書き出し側で必ず 0600 に落とす必要がある。
        """
        generate_deploy_key(vault_config)
        vault_config.save()
        service = VaultService(vault_config)

        command = service._prepare_ssh_command()

        written = vault_config.ssh_dir / 'id_key'
        assert written.is_file()
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
        assert stat.S_IMODE(vault_config.ssh_dir.stat().st_mode) == 0o700
        assert 'BEGIN OPENSSH PRIVATE KEY' in written.read_text(encoding='utf-8')
        assert f'-i {written}' in command
        assert 'IdentitiesOnly=yes' in command
        assert 'StrictHostKeyChecking=accept-new' in command
        assert 'ConnectTimeout=5' in command
        assert str(vault_config.ssh_dir / 'known_hosts') in command

    def test_key_is_never_world_readable_even_under_a_loose_umask(self, vault_config):
        """umask が緩くても 0600 以外にならないことを確認する。

        ``write_text`` してから ``chmod`` する実装だと、この umask で一瞬
        group / other から読める窓ができる。
        """
        generate_deploy_key(vault_config)
        vault_config.save()
        previous = os.umask(0o000)
        try:
            VaultService(vault_config)._prepare_ssh_command()
        finally:
            os.umask(previous)

        key_path = vault_config.ssh_dir / 'id_key'
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(vault_config.ssh_dir.stat().st_mode) == 0o700

    def test_tightens_the_mode_of_a_pre_existing_loose_file(self, vault_config):
        """既存が 0644 でも、更新後は 0600 になることを確認する。

        既存ファイルを ``O_TRUNC`` で開き直すとモードは 0644 のままなので、
        後から ``chmod`` するまでの間に読まれうる。新しい一時ファイルへ書いて
        ``os.replace`` で差し替えることでその窓を作らない。
        """
        generate_deploy_key(vault_config)
        vault_config.save()
        vault_config.ssh_dir.mkdir(parents=True, exist_ok=True)
        key_path = vault_config.ssh_dir / 'id_key'
        key_path.write_text('OLD CONTENT\n', encoding='utf-8')
        key_path.chmod(0o644)
        old_inode = key_path.stat().st_ino

        VaultService(vault_config)._prepare_ssh_command()

        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert 'BEGIN OPENSSH PRIVATE KEY' in key_path.read_text(encoding='utf-8')
        # 既存 inode を開き直すのではなく、新しいファイルへ差し替えている
        assert key_path.stat().st_ino != old_inode

    def test_leaves_no_temporary_file_behind(self, vault_config):
        """差し替え用の一時ファイルを残さないことを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()

        VaultService(vault_config)._prepare_ssh_command()

        assert list(vault_config.ssh_dir.glob('.id_key.*')) == []

    def test_removes_the_temporary_file_when_replace_fails(self, vault_config, monkeypatch):
        """差し替えに失敗しても秘密鍵入りの一時ファイルを残さないことを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()

        def _boom(src, dst):
            raise OSError('replace failed')

        monkeypatch.setattr(services.os, 'replace', _boom)

        with pytest.raises(OSError):
            VaultService(vault_config)._prepare_ssh_command()

        assert list(vault_config.ssh_dir.glob('.id_key.*')) == []

    def test_cleans_up_leftovers_from_a_previous_crash(self, vault_config):
        """前回の中断で残った一時ファイル（秘密鍵入り）を次回に片付けることを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        ssh_dir = vault_config.ssh_dir
        ssh_dir.mkdir(parents=True, exist_ok=True)
        stale = ssh_dir / '.id_key.crashed'
        stale.write_text('LEAKED PRIVATE KEY\n', encoding='utf-8')

        VaultService(vault_config)._prepare_ssh_command()

        assert not stale.exists()
        assert list(ssh_dir.glob('.id_key.*')) == []

    def test_work_root_is_private(self, vault_config):
        """作業領域そのものが 0700 で作られることを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()

        VaultService(vault_config)._prepare_ssh_command()

        assert stat.S_IMODE(vault_config.data_dir.stat().st_mode) == 0o700

    def test_replaces_a_symlinked_key_path(self, vault_config, tmp_path):
        """鍵の置き場が symlink に差し替えられていても実体を書き換えないことを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        outside = tmp_path / 'attacker-target'
        outside.write_text('untouched\n', encoding='utf-8')
        vault_config.ssh_dir.mkdir(parents=True, exist_ok=True)
        key_path = vault_config.ssh_dir / 'id_key'
        try:
            key_path.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')

        VaultService(vault_config)._prepare_ssh_command()

        assert outside.read_text(encoding='utf-8') == 'untouched\n'
        assert not key_path.is_symlink()
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert 'BEGIN OPENSSH PRIVATE KEY' in key_path.read_text(encoding='utf-8')

    def test_rewrites_the_key_only_when_the_content_changes(self, vault_config):
        """内容が同じなら書き直さず、変わったら反映することを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        key_path = vault_config.ssh_dir / 'id_key'
        VaultService(vault_config)._prepare_ssh_command()
        first_mtime = key_path.stat().st_mtime_ns
        first_content = key_path.read_text(encoding='utf-8')

        VaultService(vault_config)._prepare_ssh_command()
        assert key_path.stat().st_mtime_ns == first_mtime

        generate_deploy_key(vault_config)
        vault_config.save()
        VaultService(vault_config)._prepare_ssh_command()

        assert key_path.read_text(encoding='utf-8') != first_content

    def test_env_includes_commit_identity(self, vault_config):
        """commit 用の env に author / committer を入れることを確認する。"""
        env = VaultService(vault_config)._git_env(for_commit=True)

        assert env['GIT_AUTHOR_NAME'] == 'vault-web-test'
        assert env['GIT_COMMITTER_EMAIL'] == 'vault-web-test@example.com'
        assert env['GIT_CONFIG_VALUE_0'] == '*'


class TestVaultServiceGetVaultService:
    def test_builds_a_service_for_the_user(self, vault_config, user):
        """設定があればそのユーザー用のサービスを返すことを確認する。"""
        service = get_vault_service(user)

        assert service.user == user
        assert service.clone_dir == vault_config.clone_dir

    def test_raises_when_the_user_has_no_config(self, user, vault_env):
        """設定が無いユーザーでは VaultNotConfiguredError になることを確認する。"""
        with pytest.raises(VaultNotConfiguredError):
            get_vault_service(user)

    def test_raises_when_repo_url_is_empty(self, user, vault_env):
        """repo_url が空なら未設定として扱うことを確認する。"""
        make_vault_config(user, '')

        with pytest.raises(VaultNotConfiguredError):
            get_vault_service(user)


class TestVaultServiceTestConnection:
    def test_reports_connected_and_branch_found(self, vault_config):
        """到達できる bare リポジトリでは ok / branch_found が真になることを確認する。"""
        result = VaultService(vault_config).test_connection()

        assert result == {'ok': True, 'message': 'connected', 'branch_found': True}

    def test_reports_missing_branch(self, vault_config):
        """リモートに無い branch では branch_found が偽になることを確認する。"""
        vault_config.branch = 'no-such-branch'

        result = VaultService(vault_config).test_connection()

        assert result['ok'] is True
        assert result['branch_found'] is False

    def test_unreachable_remote_returns_a_canned_message(self, vault_config, tmp_path):
        """到達できないリモートでは定型文だけを返すことを確認する。

        git の生出力（鍵のパスなどを含みうる）を message に載せない。
        """
        vault_config.repo_url = str(tmp_path / 'missing.git')

        result = VaultService(vault_config).test_connection()

        assert result['ok'] is False
        assert result['message'] in {'repository not found', 'error', 'authentication failed'}
        assert str(tmp_path) not in result['message']

    def test_requires_repo_url(self, vault_config):
        """repo_url が空なら VaultConfigError になることを確認する。"""
        vault_config.repo_url = ''

        with pytest.raises(VaultConfigError):
            VaultService(vault_config).test_connection()


class TestVaultServiceGenerateDeployKey:
    def test_stores_an_ed25519_pair_and_fingerprint(self, vault_config, user):
        """ed25519 の鍵ペアと fingerprint を保存することを確認する。"""
        result = generate_deploy_key(vault_config)

        assert result['deploy_key_public'].startswith('ssh-ed25519 ')
        assert result['deploy_key_public'].endswith(f'vault-web ({user.email})')
        assert result['deploy_key_fingerprint'].startswith('SHA256:')
        assert not result['deploy_key_fingerprint'].endswith('=')
        assert vault_config.has_deploy_key is True

    def test_private_key_is_stored_encrypted(self, vault_config):
        """秘密鍵が平文で保存されないことを確認する。"""
        generate_deploy_key(vault_config)

        stored = vault_config.deploy_key_private_encrypted
        assert 'BEGIN OPENSSH PRIVATE KEY' not in stored
        assert 'BEGIN OPENSSH PRIVATE KEY' in vault_config.get_deploy_key_private()

    def test_regenerating_replaces_the_previous_key(self, vault_config):
        """作り直すと以前の鍵を置き換えることを確認する。"""
        first = generate_deploy_key(vault_config)['deploy_key_fingerprint']

        second = generate_deploy_key(vault_config)['deploy_key_fingerprint']

        assert first != second


class TestSshFingerprint:
    def test_matches_the_openssh_format(self):
        """SHA256: 付き・末尾のパディング無しで返すことを確認する。"""
        public_raw = (
            'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMBmWWjXKPGqTgTZQpEbYcNmv7XG5wZlOEyDXCpCPzcM'
        )

        fingerprint = ssh_fingerprint(public_raw)

        assert fingerprint.startswith('SHA256:')
        assert '=' not in fingerprint


class TestVaultServiceResetData:
    def test_removes_clone_index_and_keys_but_keeps_chat(self, service, vault_config, user):
        """clone・鍵・索引を消し、チャット履歴は残すことを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        VaultService(vault_config)._prepare_ssh_command()
        note = Note.objects.create(user=user, path='a.md', title='A', content_hash='1')
        NoteChunk.objects.create(note=note, ordinal=0, content='x')
        SyncState.load(user)
        thread = ChatThread.objects.create(user=user, title='残る')

        result = reset_data(vault_config)

        assert result['notes'] == 1
        assert not vault_config.clone_dir.exists()
        assert not vault_config.ssh_dir.exists()
        assert Note.objects.filter(user=user).count() == 0
        assert NoteChunk.objects.count() == 0
        assert SyncState.objects.filter(user=user).count() == 0
        assert ChatThread.objects.filter(id=thread.id).exists()

    def test_is_safe_when_nothing_exists(self, vault_config):
        """clone も索引も無い状態で呼んでも落ちないことを確認する。"""
        assert reset_data(vault_config) == {'notes': 0, 'sync_states': 0, 'moved': []}


class TestVaultServiceLock:
    def test_second_acquisition_raises_busy(self, service):
        """ロック保持中に再取得すると VaultBusyError になることを確認する。"""
        with service.lock():
            with pytest.raises(VaultBusyError):
                with service.lock():
                    pass

    def test_lock_is_released_after_use(self, service):
        """with を抜けた後は再度ロックを取れることを確認する。"""
        with service.lock():
            pass

        with service.lock():
            pass


class TestServicesIndexableSuffix:
    @pytest.mark.parametrize(
        ('path', 'expected'),
        [
            ('40_Knowledge/sample.md', '.md'),
            ('30_Areas/台帳.csv', '.csv'),
            ('notes/file.txt', None),
            ('notes/file.csv.bak', None),
            ('notes/file.CSV', None),
            ('.md', None),
            ('', None),
        ],
    )
    def test_returns_suffix_only_for_indexable_files(self, path, expected):
        """`.md` / `.csv` で終わるパスだけ拡張子を返し、それ以外は None になることを確認する。"""
        assert indexable_suffix(path) == expected


class TestDecodeNoteBytes:
    def test_utf16_with_bom_is_decoded_without_nul(self):
        text = decode_note_bytes('# 見出し\n本文'.encode('utf-16'))
        assert text == '# 見出し\n本文'
        assert '\x00' not in text

    def test_utf8_bom_is_stripped(self):
        assert decode_note_bytes(b'\xef\xbb\xbf# a') == '# a'

    def test_stray_nul_is_removed(self):
        assert decode_note_bytes(b'a\x00b') == 'ab'


class TestVaultServiceListDir:
    def test_lists_root_directories_without_excluded_ones(self, service):
        """ルート直下は対象を含むディレクトリだけで、除外ディレクトリは出さないことを確認する。"""
        entries = service.list_dir('')

        assert [(e['name'], e['type']) for e in entries] == [
            ('00_Inbox', 'dir'),
            ('10_Daily', 'dir'),
            ('40_Knowledge', 'dir'),
        ]

    @pytest.mark.parametrize('root', ['/', '.', '  '])
    def test_treats_slash_and_dot_as_root(self, service, root):
        """'/' や '.' や空白はルートとして扱うことを確認する。"""
        assert service.list_dir(root) == service.list_dir('')

    def test_lists_files_with_relative_paths(self, service):
        """直下のファイルをルートからのパス付きで返し、対象外の拡張子は出さないことを確認する。"""
        entries = service.list_dir('40_Knowledge/')

        assert entries == [
            {'name': 'ledger.csv', 'path': '40_Knowledge/ledger.csv', 'type': 'file'},
            {'name': 'sample.md', 'path': '40_Knowledge/sample.md', 'type': 'file'},
            {'name': '別のノート.md', 'path': '40_Knowledge/別のノート.md', 'type': 'file'},
        ]

    @pytest.mark.parametrize(
        'path', ['..', '40_Knowledge/../..', 'scripts', '.git', '/etc', 'C:/x', 'a\\b']
    )
    def test_rejects_unsafe_paths(self, service, path):
        """validate_path と同じ規則に反するディレクトリは VaultPathError になることを確認する。"""
        with pytest.raises(VaultPathError):
            service.list_dir(path)

    def test_missing_directory_raises_not_found(self, service):
        """インデックス対象を含まないディレクトリは FileNotFoundError になることを確認する。"""
        with pytest.raises(FileNotFoundError):
            service.list_dir('no_such_dir')


class TestVaultServiceReadConciergeGuide:
    def _write(self, service, content, *, name='concierge.md'):
        directory = service.clone_dir / '.vault-web'
        directory.mkdir(exist_ok=True)
        target = directory / name
        target.write_text(content, encoding='utf-8')
        return target

    def test_returns_none_when_the_file_is_missing(self, service):
        """案内ファイルが無ければ None を返すことを確認する。"""
        assert service.read_concierge_guide() is None

    def test_returns_none_without_a_clone(self, vault_config):
        """clone がまだ無いときも例外にせず None を返すことを確認する。"""
        assert VaultService(vault_config).read_concierge_guide() is None

    def test_reads_the_body(self, service):
        """本文を前後の空白を除いて返すことを確認する。"""
        self._write(service, '\n台帳の正本は 40_Knowledge/ledger.csv。\n\n')

        assert service.read_concierge_guide() == '台帳の正本は 40_Knowledge/ledger.csv。'

    def test_drops_frontmatter(self, service):
        """frontmatter は落として本文だけを返すことを確認する。"""
        self._write(service, '---\ntags: [guide]\n---\n\n本文だけ。\n')

        assert service.read_concierge_guide() == '本文だけ。'

    def test_empty_file_is_treated_as_missing(self, service):
        """空白だけのファイルは None として扱うことを確認する。"""
        self._write(service, '  \n\n')

        assert service.read_concierge_guide() is None

    def test_reads_at_most_the_byte_cap(self, service, monkeypatch):
        """先頭 CONCIERGE_GUIDE_MAX_BYTES バイトまでしか読まないことを確認する。"""
        monkeypatch.setattr(services, 'CONCIERGE_GUIDE_MAX_BYTES', 10)
        self._write(service, 'a' * 50)

        assert service.read_concierge_guide() == 'a' * 10

    def test_refuses_a_symlinked_file(self, service, tmp_path):
        """concierge.md が symlink なら辿らずに None を返すことを確認する。"""
        outside = tmp_path / 'outside.md'
        outside.write_text('外の秘密', encoding='utf-8')
        directory = service.clone_dir / '.vault-web'
        directory.mkdir()
        (directory / 'concierge.md').symlink_to(outside)

        assert service.read_concierge_guide() is None

    def test_refuses_a_symlinked_directory(self, service, tmp_path):
        """.vault-web が symlink なら辿らずに None を返すことを確認する。"""
        outside = tmp_path / 'outside-dir'
        outside.mkdir()
        (outside / 'concierge.md').write_text('外の秘密', encoding='utf-8')
        (service.clone_dir / '.vault-web').symlink_to(outside, target_is_directory=True)

        assert service.read_concierge_guide() is None

    def test_refuses_a_non_regular_file(self, service):
        """concierge.md がディレクトリなど通常ファイルでなければ None を返すことを確認する。"""
        (service.clone_dir / '.vault-web' / 'concierge.md').mkdir(parents=True)

        assert service.read_concierge_guide() is None

    def test_the_guide_stays_unreadable_through_read_note(self, service):
        """案内ファイルは read_note（API・AI ツールの経路）からは読めないことを確認する。"""
        self._write(service, '案内')

        with pytest.raises(VaultPathError):
            service.read_note('.vault-web/concierge.md')
