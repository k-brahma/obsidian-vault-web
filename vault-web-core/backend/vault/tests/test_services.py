"""``VaultService`` のパス検証・読み出し・ツリー・Inbox 追加を検証する。"""

import stat
import subprocess

import pytest
from django.utils import timezone

from vault.services import (
    VaultBusyError,
    VaultPathError,
    VaultPushError,
    decode_note_bytes,
    get_vault_service,
    reset_vault_service,
)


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
            '.obsidian/config.md',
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

    def test_missing_file_raises_file_not_found(self, service):
        """存在しないノートは FileNotFoundError になることを確認する。"""
        with pytest.raises(FileNotFoundError):
            service.read_note('00_Inbox/no-such-note.md')


class TestVaultServiceIterNotePaths:
    def test_lists_markdown_excluding_excluded_dirs(self, service):
        """`.md` だけを列挙し、除外ディレクトリと非 Markdown を外すことを確認する。"""
        paths = set(service.iter_note_paths())

        assert '40_Knowledge/sample.md' in paths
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

    def test_only_markdown_files_appear(self, service):
        """`.md` 以外がツリーに出ないことを確認する。"""
        tree = service.list_tree()
        knowledge = next(c for c in tree['root']['children'] if c['name'] == '40_Knowledge')

        assert 'data.txt' not in {c['name'] for c in knowledge['children']}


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


class TestVaultServiceChangedMdPaths:
    def test_reports_added_and_removed_markdown(self, service):
        """2 commit 間で追加・削除された .md を分けて返すことを確認する。"""
        before, _ = service.head_info()
        (service.clone_dir / '00_Inbox' / 'added.md').write_text('# 追加\n', encoding='utf-8')
        (service.clone_dir / '00_Inbox' / 'keep.md').unlink()
        service._run_git(['add', '-A'])
        service._run_git(['commit', '-m', 'change'], for_commit=True)
        after, _ = service.head_info()

        changed, removed = service.changed_md_paths(before, after)

        assert '00_Inbox/added.md' in changed
        assert '00_Inbox/keep.md' in removed

    def test_ignores_excluded_and_non_markdown(self, service):
        """除外ディレクトリと非 Markdown の変更は無視することを確認する。"""
        before, _ = service.head_info()
        (service.clone_dir / 'scripts' / 'tool.md').write_text('# 変更\n', encoding='utf-8')
        (service.clone_dir / '40_Knowledge' / 'data.txt').write_text('changed\n', encoding='utf-8')
        service._run_git(['add', '-A'])
        service._run_git(['commit', '-m', 'excluded change'], for_commit=True)
        after, _ = service.head_info()

        changed, removed = service.changed_md_paths(before, after)

        assert changed == []
        assert removed == []

    def test_returns_empty_without_before_commit(self, service):
        """before が無い（初回）ときは空を返すことを確認する。"""
        assert service.changed_md_paths(None, 'abc123') == ([], [])


class TestVaultServiceEnsureRepo:
    def test_clones_once_then_reuses(self, vault_settings):
        """初回だけ clone し、2 回目は何もしないことを確認する。"""
        service = get_vault_service()

        assert service.ensure_repo() is True
        assert service.ensure_repo() is False


class TestVaultServicePrepareSshCommand:
    def test_returns_none_without_a_key(self, vault_settings):
        """鍵が設定されていなければ GIT_SSH_COMMAND を付けないことを確認する。"""
        service = get_vault_service()

        assert service._prepare_ssh_command() is None
        assert 'GIT_SSH_COMMAND' not in service._git_env()

    def test_copies_key_and_tightens_permissions(self, vault_settings, tmp_path):
        """read-only の鍵を作業領域へコピーし 0600 にすることを確認する。

        ホスト由来のマウントは 0644 になり ssh が拒否するため、コピー側の
        パーミッションを落とす必要がある。
        """
        key = tmp_path / 'deploy_key'
        key.write_text('PRIVATE KEY PLACEHOLDER\n', encoding='utf-8')
        key.chmod(0o644)
        vault_settings.VAULT_SSH_KEY_PATH = str(key)
        reset_vault_service()
        service = get_vault_service()

        command = service._prepare_ssh_command()

        copied = service.work_root / 'ssh' / 'id_key'
        assert copied.is_file()
        assert stat.S_IMODE(copied.stat().st_mode) == 0o600
        assert f'-i {copied}' in command
        assert 'IdentitiesOnly=yes' in command
        assert 'StrictHostKeyChecking=accept-new' in command
        assert str(service.work_root / 'ssh' / 'known_hosts') in command

    def test_key_is_prepared_only_once(self, vault_settings, tmp_path):
        """2 回目以降はコピーし直さずキャッシュを返すことを確認する。"""
        key = tmp_path / 'deploy_key'
        key.write_text('FIRST\n', encoding='utf-8')
        vault_settings.VAULT_SSH_KEY_PATH = str(key)
        reset_vault_service()
        service = get_vault_service()
        service._prepare_ssh_command()

        key.write_text('SECOND\n', encoding='utf-8')
        service._prepare_ssh_command()

        copied = service.work_root / 'ssh' / 'id_key'
        assert copied.read_text(encoding='utf-8') == 'FIRST\n'

    def test_missing_key_file_is_ignored(self, vault_settings):
        """設定されたパスにファイルが無ければ鍵なしとして扱うことを確認する。"""
        vault_settings.VAULT_SSH_KEY_PATH = '/nonexistent/deploy_key'
        reset_vault_service()

        assert get_vault_service()._prepare_ssh_command() is None

    def test_env_includes_commit_identity(self, vault_settings):
        """commit 用の env に author / committer を入れることを確認する。"""
        env = get_vault_service()._git_env(for_commit=True)

        assert env['GIT_AUTHOR_NAME'] == 'vault-web-test'
        assert env['GIT_COMMITTER_EMAIL'] == 'vault-web-test@example.com'
        assert env['GIT_CONFIG_VALUE_0'] == '*'


class TestVaultServiceGetVaultService:
    def test_returns_the_same_instance(self, vault_settings):
        """シングルトンとして同じインスタンスを返すことを確認する。"""
        assert get_vault_service() is get_vault_service()

    def test_reset_creates_a_new_instance(self, vault_settings):
        """reset 後は設定を読み直した新しいインスタンスになることを確認する。"""
        first = get_vault_service()

        reset_vault_service()

        assert get_vault_service() is not first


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


class TestDecodeNoteBytes:
    def test_utf16_with_bom_is_decoded_without_nul(self):
        text = decode_note_bytes('# 見出し\n本文'.encode('utf-16'))
        assert text == '# 見出し\n本文'
        assert '\x00' not in text

    def test_utf8_bom_is_stripped(self):
        assert decode_note_bytes(b'\xef\xbb\xbf# a') == '# a'

    def test_stray_nul_is_removed(self):
        assert decode_note_bytes(b'a\x00b') == 'ab'
