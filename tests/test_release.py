import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = 'Example-Org/Sandbox'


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
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('tag')
    parser.add_argument('--repo')
    parser.add_argument('--verify-tag', action='store_true')
    parser.add_argument('--title')
    parser.add_argument('--notes')
    parser.parse_args(args[2:])  # No positional assets belong in a source release.
    if os.environ.get('FAIL') in args:
        sys.exit(19)
else:
    sys.exit(f'Unexpected operation: {command} {args}')
'''


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / 'pyproject.toml'
        self.project.write_text('[project]\nversion = "1.2.9"\n')
        self.source = self.root / 'source.tar.gz'
        self.source.write_bytes(b'source archive\x00')
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.formula = self.root / 'Formula/sbx.rb'
        self.formula.parent.mkdir()
        formula = (ROOT / 'Formula/sbx.rb').read_text()
        self.initial = re.sub(r'(# Begin stable release.*?\n).*?(  # End stable release)', r'\1\2', formula, flags=re.S)
        self.formula.write_text(self.initial)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.canary = 'release-test-' + secrets.token_hex(16)
        self.temp = self.root / 'runner temp'
        self.temp.mkdir()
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
            env['SOURCE_SHA256'] = self.digest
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
                fields = dict(line.split('=', 1) for line in self.output.read_text().splitlines())
                self.assertEqual(fields['tag'], tag)
                if tag:
                    self.assertEqual(fields['source_sha256'], self.digest)
                else:
                    self.assertFalse(any(tool == 'curl' for tool, _, _ in self.commands()))
                self.assertTrue(any(tool == 'git' and before + ':pyproject.toml' in args
                                    for tool, args, _ in self.commands()))
            self.output.unlink(missing_ok=True)
        result = self.release('check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('tag=v1.2.9', self.output.read_text().splitlines())
        self.assertIn(f'source_sha256={self.digest}', self.output.read_text().splitlines())

    def expected_formula(self):
        fields = (f'  url "{self.source_url}"\n  version "1.2.9"\n  sha256 "{self.digest}"\n')
        return self.initial.replace('  # End stable release', fields + '  # End stable release')

    def test_replaces_only_the_previous_stable_source(self):
        previous = self.expected_formula().replace(self.tested_commit, 'b' * 40)
        self.formula.write_text(previous.replace('1.2.9', '1.2.8').replace(self.digest, 'a' * 64))
        result = self.release('verify')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.expected_formula())

    def test_rejects_duplicate_or_older_versions_and_ambiguous_formula_sections(self):
        previous = self.expected_formula()
        for formula in ('', self.initial * 2, previous, previous.replace('1.2.9', '1.2.10'),
                        self.initial.replace('  # End stable release', '  invalid\n  # End stable release')):
            with self.subTest(formula=formula[:150]):
                self.formula.write_text(formula)
                result = self.release('check')
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())
                self.assertEqual(self.formula.read_text(), formula)

    def test_rejects_invalid_release_coordinates_before_download(self):
        for changes in ({'GITHUB_REPOSITORY': 'owner/../other'}, {'GITHUB_REPOSITORY': 'a/#{code}'},
                        {'GITHUB_SHA': 'main'}, {'GITHUB_SHA': '0' * 40}):
            with self.subTest(changes=changes):
                self.assertNotEqual(self.release('verify', **changes).returncode, 0)
        for version in ('v1.2.9', '01.2.9', '1.2', '1.2.9-rc1', '1.２.9', '1.2.9/..'):
            with self.subTest(version=version):
                self.project.write_text(f'[project]\nversion = "{version}"\n')
                self.assertNotEqual(self.release('check').returncode, 0)
        self.assertFalse(any(tool == 'curl' for tool, _, _ in self.commands()))

    def test_push_rejects_downgrades_and_invalid_previous_versions(self):
        for version in ('1.2.10', '1.2.08', '1.2', '1.2.8-rc1'):
            with self.subTest(version=version):
                (self.root / 'before').write_text(f'[project]\nversion = "{version}"\n')
                result = self.release('check', GITHUB_EVENT_NAME='push', BEFORE='b' * 40)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())

    def test_verify_is_repeatable_and_leaves_the_checkout_alone(self):
        expected = self.expected_formula()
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
        expected = self.expected_formula()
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
        notes = release[release.index('--notes') + 1]
        self.assertIn(self.source_url, notes)
        self.assertIn(self.digest, notes)
        self.assertFalse(any(tool == 'brew' for tool, _, _ in self.commands()))
        self.assertEqual(push[push.index('push'):], ['push', 'origin', 'HEAD:refs/heads/main'])

    def test_changed_archive_stops_before_any_writes(self):
        self.source.write_bytes(b'changed')
        result = self.release('publish')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SHA-256', result.stderr)
        self.assertEqual(self.formula.read_text(), self.initial)
        self.assertFalse(any(token or tool == 'gh' or 'commit' in args or 'push' in args
                             for tool, args, token in self.commands()))

    def test_empty_download_and_moved_main_prevent_publication(self):
        result = self.release('publish', MAIN='b' * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unexpected remote', result.stderr)
        self.source.write_bytes(b'')
        self.assertNotEqual(self.release('check').returncode, 0)
        self.assertFalse(self.output.exists())
        self.assertFalse(any(tool == 'gh' or 'push' in args for tool, args, _ in self.commands()))

    def test_existing_tag_is_never_reused(self):
        (self.root / 'tag').write_text(json.dumps({'ref': 'refs/tags/v1.2.9', 'sha': self.tested_commit}))
        result = self.release('publish')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unexpected remote', result.stderr)
        self.assertFalse(any(tool == 'gh' or 'push' in args for tool, args, _ in self.commands()))

    def test_moved_tag_stops_before_release(self):
        result = self.release('publish', AFTER_TAG='c' * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unexpected remote', result.stderr)
        self.assertEqual([args[0] for tool, args, _ in self.commands() if tool == 'gh'], ['api'])
        self.assertFalse(any('push' in args for _, args, _ in self.commands()))

    def test_failed_release_does_not_push_a_formula(self):
        result = self.release('publish', FAIL='create')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(args[:2] == ['release', 'create'] for _, args, _ in self.commands()))
        self.assertFalse(any('push' in args for _, args, _ in self.commands()))
