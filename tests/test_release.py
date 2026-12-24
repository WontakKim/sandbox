import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

from test_bottle import ASSET, METADATA, REPOSITORY, ROOT, BottleFixture


# Only these executables are on PATH. Only local Git operations reach the temporary repository.
TOOLS = '''
import argparse, json, os, shutil, subprocess, sys
from pathlib import Path

command = Path(sys.argv[0]).name
args = sys.argv[1:]
token_keys = [key for key, value in os.environ.items() if CANARY in value]
with open('calls', 'a') as log:
    print(json.dumps([command, args, 'GH_TOKEN' in os.environ, token_keys]), file=log)
if os.environ.get('GH_TOKEN') not in (None, CANARY):
    sys.exit('Unexpected credential')
if command == 'curl':
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('-f', '--fail', action='store_true')
    parser.add_argument('-L', '--location', action='store_true')
    parser.add_argument('-s', '--silent', action='store_true')
    parser.add_argument('-S', '--show-error', action='store_true')
    parser.add_argument('--proto')
    parser.add_argument('--proto-redir')
    parser.add_argument('--retry')
    parser.add_argument('-e', '--referer')
    parser.add_argument('-o', '--output', required=True)
    parser.add_argument('--url', action='append', dest='url_options', default=[])
    parser.add_argument('urls', nargs='*')
    request = parser.parse_args(args)
    if request.url_options + request.urls != [SOURCE_URL]:
        sys.exit('Expected only the tested commit archive URL')
    shutil.copy('source.tar.gz', request.output)
elif command == 'git':
    operation = args
    while operation[:1] == ['-c']:
        operation = operation[2:]
    if operation[0] in ('commit', 'rev-parse'):
        os.execv(os.environ['REAL_GIT'], ['git', *args])
    elif operation[0] == 'show':
        print(Path('before').read_text())
    elif operation[:3] == ['ls-remote', '--refs', 'origin']:
        if 'refs/heads/main' in operation:
            print(os.environ['MAIN'] + '\\trefs/heads/main')
        if Path('tag').exists():
            tag = json.loads(Path('tag').read_text())
            if tag['ref'] in operation:
                print(os.environ.get('AFTER_TAG', tag['sha']) + '\\t' + tag['ref'])
    elif operation[0] not in ('fetch', 'push'):
        sys.exit(f'Unexpected git operation: {operation}')
elif command == 'gh' and args[0] == 'api':
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('endpoint', choices=['repos/' + os.environ['GITHUB_REPOSITORY'] + '/git/refs'])
    parser.add_argument('-X', '--method', required=True, choices=['POST'])
    parser.add_argument('-f', '--raw-field', required=True, action='append')
    request = parser.parse_args(args[1:])
    tag = dict(field.split('=', 1) for field in request.raw_field)
    if len(request.raw_field) != 2 or tag.keys() != {'ref', 'sha'}:
        sys.exit('Expected one ref and one sha')
    tag['head'] = subprocess.check_output(
        [os.environ['REAL_GIT'], 'rev-parse', 'HEAD'], text=True,
        env={'HOME': os.environ['HOME'], 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ALLOW_PROTOCOL': ''},
    ).strip()
    with open('tag', 'x') as file:
        json.dump(tag, file)
elif command == 'gh' and args[:2] == ['release', 'create']:
    if os.environ.get('FAIL') in args:
        sys.exit(19)
else:
    sys.exit(f'Unexpected operation: {command} {args}')
'''


class ReleaseTests(BottleFixture):
    def setUp(self):
        super().setUp()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.canary = 'release-test-' + secrets.token_hex(16)
        self.temp = self.root / 'runner temp'
        self.temp.mkdir()
        self.assets = self.temp / 'assets'
        self.output = self.root / 'output'
        self.calls = self.root / 'calls'
        self.calls.touch()
        git = shutil.which('git')
        self.assertIsNotNone(git, 'Git is required for release tests')
        self.git_env = dict(PATH=str(self.bin), HOME=str(self.root), REAL_GIT=str(Path(git).resolve()),
                            GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='')
        self.git('init', '-q')
        self.git('add', 'Formula/sbx.rb', 'pyproject.toml')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Tested source')
        self.tested_commit = self.git('rev-parse', 'HEAD').strip()
        self.source_url = f'https://github.com/{REPOSITORY}/archive/{self.tested_commit}.tar.gz'
        script = f'#!{sys.executable} -I\nCANARY = {self.canary!r}\nSOURCE_URL = {self.source_url!r}\n' + TOOLS
        for name in ('git', 'gh', 'curl', 'brew'):
            tool = self.bin / name
            tool.write_text(script)
            tool.chmod(0o700)

    def git(self, *args):
        return subprocess.check_output([self.git_env['REAL_GIT'], *args], cwd=self.root, env=self.git_env, text=True)

    def release(self, command, **changes):
        env = dict(
            self.git_env, RUNNER_TEMP=str(self.temp),
            GITHUB_ACTIONS='true', GITHUB_SERVER_URL='https://github.com', GITHUB_REF='refs/heads/main',
            GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY=REPOSITORY, GITHUB_SHA=self.tested_commit,
            GITHUB_OUTPUT=str(self.output), MAIN=self.tested_commit, TAG='v1.2.9',
        )
        if command == 'publish':
            env['GH_TOKEN'] = self.canary
        return subprocess.run(
            [sys.executable, '-I', ROOT / 'scripts/release.py', command], cwd=self.root,
            capture_output=True, text=True, env=env | changes,
        )

    def commands(self):
        calls = []
        for line in self.calls.read_text().splitlines():
            tool, args, has_token, token_keys = json.loads(line)
            self.assertFalse(any(self.canary in arg for arg in args), f'{tool} received a token in argv')
            self.assertEqual(token_keys, ['GH_TOKEN'] if has_token else [], tool)
            is_github_write = tool == 'gh' and (args[:1] == ['api'] or args[:2] == ['release', 'create'])
            is_push = tool == 'git' and args[-3:] == ['push', 'origin', 'HEAD:refs/heads/main']
            self.assertEqual(has_token, is_github_write or is_push, (tool, args))
            calls.append((tool, args, has_token))
        return calls

    def test_check_compares_the_push_base_and_allows_manual_dispatch(self):
        for before, version, tag in [('b' * 40, '1.2.9', ''), ('a' * 40, '1.2.8', 'v1.2.9')]:
            with self.subTest(previous=version):
                (self.root / 'before').write_text(f'[project]\nversion = "{version}"\n')
                result = self.release('check', GITHUB_EVENT_NAME='push', BEFORE=before)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.output.read_text().strip(), f'tag={tag}')
                self.assertTrue(any(tool == 'git' and before + ':pyproject.toml' in args
                                    for tool, args, _ in self.commands()))
            self.output.unlink(missing_ok=True)
        result = self.release('check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text().strip(), 'tag=v1.2.9')

    def test_build_rejects_a_self_hosted_mac_before_touching_homebrew(self):
        result = self.release('build', RUNNER_KIND='self-hosted', RUNNER_OS='macOS', RUNNER_ARCH='ARM64')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('GitHub-hosted', result.stderr)
        self.assertFalse(any(tool == 'brew' for tool, _, _ in self.commands()))

    def get_verified_formula(self):
        expected = self.bottle('verify', self.source, self.assets, commit=self.tested_commit)
        self.assertEqual(expected.returncode, 0, expected.stderr)
        self.assertIn(self.source_url, expected.stdout)
        return expected.stdout

    def test_verify_is_repeatable_and_leaves_the_checkout_alone(self):
        self.package(commit=self.tested_commit)
        expected = self.get_verified_formula()
        for _ in range(2):
            start = len(self.commands())
            result = self.release('verify', GH_TOKEN=self.canary)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, expected)
            self.assertEqual(self.formula.read_text(), self.initial)
            self.assertTrue(any(tool == 'curl' for tool, _, _ in self.commands()[start:]))
        self.assertFalse(any(token or tool == 'gh' or 'commit' in args or 'push' in args
                             for tool, args, token in self.commands()))

    def test_publish_tags_the_tested_commit_then_releases_before_pushing(self):
        self.package(commit=self.tested_commit)
        expected = self.get_verified_formula()
        self.git('add', 'source.tar.gz')  # Unrelated staged content must stay out of the formula commit.
        result = self.release('publish')
        self.assertEqual(result.returncode, 0, result.stderr)
        head_at_tag = json.loads((self.root / 'tag').read_text())['head']
        self.assertNotEqual(head_at_tag, self.tested_commit)
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), head_at_tag)
        self.assertEqual(self.git('rev-parse', head_at_tag + '^').strip(), self.tested_commit)
        changed = self.git('diff', '--name-only', self.tested_commit, head_at_tag)
        self.assertEqual(changed.splitlines(), ['Formula/sbx.rb'])
        self.assertEqual(self.git('show', head_at_tag + ':Formula/sbx.rb'), expected)
        self.assertEqual(self.formula.read_text(), expected)
        writes = [(tool, args) for tool, args, token in self.commands() if token]
        self.assertEqual([tool for tool, _ in writes], ['gh', 'gh', 'git'])
        tag, release, push = [args for _, args in writes]
        self.assertIn(f'repos/{REPOSITORY}/git/refs', tag)
        self.assertIn('ref=refs/tags/v1.2.9', tag)
        self.assertIn('sha=' + self.tested_commit, tag)
        self.assertEqual(release[:3], ['release', 'create', 'v1.2.9'])
        self.assertIn('--verify-tag', release)
        for name in (ASSET, METADATA, 'SHA256SUMS'):
            self.assertIn(str(self.assets / name), release)
        self.assertEqual(push[push.index('push'):], ['push', 'origin', 'HEAD:refs/heads/main'])

    def test_tampered_assets_stop_before_any_writes(self):
        self.package(commit=self.tested_commit)
        (self.assets / ASSET).write_bytes(b'changed')
        result = self.release('publish')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksums', result.stderr)
        self.assertEqual(self.formula.read_text(), self.initial)
        self.assertFalse(any(token or tool == 'gh' or 'commit' in args or 'push' in args
                             for tool, args, token in self.commands()))

    def test_existing_tag_is_never_reused(self):
        self.package(commit=self.tested_commit)
        (self.root / 'tag').write_text(json.dumps({'ref': 'refs/tags/v1.2.9', 'sha': self.tested_commit}))
        result = self.release('publish')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unexpected remote', result.stderr)
        self.assertFalse(any(tool == 'gh' or 'push' in args for tool, args, _ in self.commands()))

    def test_moved_tag_stops_before_release(self):
        self.package(commit=self.tested_commit)
        result = self.release('publish', AFTER_TAG='c' * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unexpected remote', result.stderr)
        self.assertEqual([args[0] for tool, args, _ in self.commands() if tool == 'gh'], ['api'])
        self.assertFalse(any('push' in args for _, args, _ in self.commands()))

    def test_failed_release_does_not_push_a_formula(self):
        self.package(commit=self.tested_commit)
        result = self.release('publish', FAIL='create')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(args[:2] == ['release', 'create'] for _, args, _ in self.commands()))
        self.assertFalse(any('push' in args for _, args, _ in self.commands()))
