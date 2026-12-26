"""发布时只打一次包，四组包内测试都通过后才发布。"""
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import release_cache as cache


TESTS = Path(__file__).resolve().parent
WORKFLOW = (TESTS.parent / '.github/workflows/release.yml').read_text(encoding='utf-8')


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.build, rest = WORKFLOW.split('\n  parts:\n')
        self.parts, self.publish = rest.split('\n  publish:\n')

    def test_build_once_and_verify_before_upload(self):
        self.assertEqual(WORKFLOW.count('uses: ok-oldking/pyappify-action@'), 1)
        steps = ['--preflight', 'actions/cache@', 'release_cache.py" restore', 'pyappify-action@',
                 'verify_release.py pyappify_dist', 'Get-FileHash', 'release_cache.py" save', 'upload-artifact@']
        places = [self.build.index(step) for step in steps]
        self.assertEqual(places, sorted(places))
        self.assertIn("build_setup: ${{ env.RELEASE_CHANNEL == 'stable' }}", self.build)
        self.assertIn('package_update: true', self.build)
        for asset in ('full-${{ env.RELEASE_TAG }}.zip', 'setup-*.exe', 'update.json',
                      'SHA256SUMS.txt', 'pyappify_release_notes.md'):
            self.assertIn(asset, self.build)

    def test_rehearsal_uses_the_requested_tag_and_current_rules(self):
        for item in ('inputs.tag || github.ref_name', 'app_version: ${{ env.RELEASE_TAG }}',
                     'git switch --detach "refs/tags/$env:RELEASE_TAG"', 'if ($LASTEXITCODE)'):
            self.assertIn(item, self.build)
        switch = self.build.index('git switch')
        for item in ('stable-versions.txt', 'Copy-Item tools/release_cache.py', 'BUILD_RULES='):
            self.assertLess(self.build.index(item), switch)
        self.assertLess(switch, self.build.index('--preflight'))
        self.assertIn("ref: ${{ inputs.tag && format('refs/tags/{0}', inputs.tag) || '' }}", self.publish)
        # 演练也走到下载和复核，只有两个往外发的步骤限定推送标签时才运行。
        head, *steps = re.split(r'\n(?=      - )', self.publish)
        self.assertNotIn('if:', head)
        limited = [step for step in steps if "\n        if: github.event_name == 'push' && github.ref_type == 'tag'\n" in step]
        self.assertEqual(limited, steps[-2:])
        self.assertEqual([step for step in steps if 'GH_TOKEN:' in step], limited)

    def test_attachments_and_notes_are_downloaded_to_fixed_places(self):
        def places(action, field):
            return dict(re.findall(rf'uses: actions/{action}-artifact@\S+\n        with:\n          {field}\n'
                                   r'          path: (\|\n(?: {12}.+\n)+|.+\n)', self.publish if action == 'download' else self.build))
        got = places('download', r'artifact-ids: \$\{\{ needs\.package\.outputs\.(\w+) \}\}')
        self.assertEqual({k: v.strip() for k, v in got.items()}, {'portable': 'pyappify_dist', 'extra': 'pyappify_dist', 'notes': '.'})
        sent = places('upload', r'name: (\w+)-\$\{\{ github\.run_attempt \}\}')
        self.assertEqual(set(sent), set(got))
        for name, lines in sent.items():  # 同一份里的文件都在同一个文件夹，下载后不会多套一层
            with self.subTest(name):
                folders = {str(Path(line.strip()).parent) for line in lines.strip('|\n').splitlines()}
                self.assertEqual(folders, {got[name].strip()})

    @unittest.skipUnless(shutil.which('pwsh'), '本机没有 PowerShell 7')
    def test_misplaced_or_missing_files_stop_before_publishing(self):
        script = re.search(r'- name: 核对附件和说明的位置\n        shell: pwsh\n        run: \|\n((?: {10}.*\n)+)', self.publish)[1]
        script = "$ErrorActionPreference = 'stop'\n" + re.sub(r'(?m)^ {10}', '', script)
        name = 'pyappify_dist/ok-sp-win32-Windows-'
        beta = [name + 'full-v1.2.3-beta.1.zip', name + 'update.json', 'pyappify_dist/SHA256SUMS.txt', 'pyappify_release_notes.md']
        stable = [name + 'full-v1.2.3.zip', *beta[1:], name + 'setup-1.2.3.exe', name + 'setup-1.2.3-http-update.exe']
        cases = {'stable': (stable, 'v1.2.3', True), 'beta': (beta, 'v1.2.3-beta.1', True),
                 'nested': (stable[:1] + ['pyappify_dist/' + item for item in stable[1:]], 'v1.2.3', False),
                 'no notes': ([item for item in stable if 'notes' not in item], 'v1.2.3', False),
                 'no installer': (stable[:-1], 'v1.2.3', False), 'extra': ([*stable, 'pyappify_dist/other.txt'], 'v1.2.3', False)}
        def run(files, tag):
            with TemporaryDirectory() as folder:
                for item in files:
                    path = Path(folder, item)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('x', encoding='utf-8')
                return subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-Command', script], cwd=folder, capture_output=True,
                                      env={**os.environ, 'RELEASE_TAG': tag, 'RELEASE_CHANNEL': 'beta' if 'beta' in tag else 'stable'}).returncode == 0
        with ThreadPoolExecutor() as pool:
            results = dict(zip(cases, pool.map(lambda case: run(*case[:2]), cases.values())))
        self.assertEqual(results, {name: case[2] for name, case in cases.items()})

    def test_only_publish_can_write_and_requires_all_tests(self):
        self.assertIn('permissions:\n  contents: read', self.build)
        self.assertIn('needs: package', self.parts)
        self.assertIn('fail-fast: false', self.parts)
        self.assertIn('needs: [package, parts]', self.publish)
        for item in ('actions: write', 'contents: write', 'GH_TOKEN:', 'gh release create', 'gh workflow run'):
            self.assertNotIn(item, self.build + self.parts)
            self.assertIn(item, self.publish)
        for item in ('always()', 'persist-credentials: true'):
            self.assertNotIn(item, WORKFLOW)
        self.assertEqual(WORKFLOW.count('continue-on-error:'), 1)
        self.assertIn('id: cache\n        continue-on-error: true', self.build)
        for action in re.findall(r'uses: (\S+)', WORKFLOW):
            self.assertRegex(action, r'@[0-9a-f]{40}$')
        self.assertLess(self.publish.index('--check-only'), self.publish.index('gh release create'))
        self.assertIn('--prerelease --latest=false', self.publish)
        self.assertIn('--verify-tag --latest ', self.publish)

    def test_tested_and_published_zip_matches_build(self):
        self.assertIn('sha256: ${{ steps.verified.outputs.sha256 }}', self.build)
        self.assertIn('portable: ${{ steps.portable.outputs.artifact-id }}', self.build)
        self.assertIn('artifact-ids: ${{ needs.package.outputs.extra }}', self.publish)
        for job, use in ((self.parts, 'python -m zipfile'), (self.publish, '--check-only')):
            self.assertIn('artifact-ids: ${{ needs.package.outputs.portable }}', job)
            self.assertIn('EXPECTED: ${{ needs.package.outputs.sha256 }}', job)
            compare = job.index('if ((Get-FileHash -Algorithm SHA256 $archive).Hash -ne $env:EXPECTED) { throw')
            self.assertLess(job.index('actions/download-artifact@'), compare)
            self.assertLess(compare, job.index(use))

    def test_all_files_run_once_with_packaged_python(self):
        patterns = re.findall(r"^ +pattern: '([^']+)'$", self.parts, re.M)
        self.assertEqual(len(patterns), 5)
        self.assertIn('PATTERN: ${{ matrix.pattern }}', self.parts)
        self.assertIn('Set-Location "$app/working"', self.parts)
        self.assertIn('& "$app/python/python.exe"', self.parts)
        self.assertIn('assert pyappify.is_package_install()', self.parts)
        self.assertIn("discover('tests', pattern=os.environ['PATTERN'])", self.parts)
        self.assertIn('sys.exit(not r.wasSuccessful() or not r.testsRun)', self.parts)
        for path in TESTS.glob('test*.py'):
            self.assertEqual(sum(fnmatch(path.name, p) for p in patterns), 1, path.name)

    def test_cache_requires_exact_build_inputs(self):
        key, = re.findall(r'^ +key: (.+)$', self.build, re.M)
        for part in ('windows-2022', 'runner.os', 'runner.arch', 'py3.12.10', 'pyappify-v2.0.1',
                     'env.TOOLCHAIN', 'env.RELEASE_CHANNEL', 'env.BUILD_RULES',
                     "hashFiles('requirements.txt', 'pyappify.yml', 'icons/**')"):
            self.assertIn(part, key)
        for part in ("hashFiles('.github/workflows/release.yml', 'tools/release_cache.py')",
                     'rustc --version', 'node --version', 'ImageVersion', "vars.RELEASE_NO_CACHE != 'true'",
                     "if: steps.cache.outcome == 'success' && steps.cache.outputs.cache-hit == 'true'", 'path: ${{ runner.temp }}/release-cache'):
            self.assertIn(part, self.build)
        self.assertNotIn('restore-keys:', self.build)


class CacheTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.build = root / 'p'
        self.cache = root / 'release-cache'
        self.nsis = root / 'tauri/NSIS'
        source = root / 'original'
        for name in (*cache.FILES, 'src-tauri/tauri.conf.json', 'cache/pip/wheel', 'dist/index.html',
                     'src-tauri/data/apps/old', f'{cache.RELEASE}/bundle/nsis/old.exe', '.git/config'):
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'abc')
        (root / 'NSIS').mkdir()
        (root / 'NSIS/makensis.exe').write_bytes(b'abc')
        cache.save(self.cache, source, root / 'NSIS')
        env = patch.dict(os.environ, RUNNER_TEMP=str(root), LOCALAPPDATA=str(root), RELEASE_CHANNEL='stable')
        env.start()
        self.addCleanup(env.stop)

    def test_reuses_only_build_tools_and_downloads(self):
        with patch.object(cache.shutil, 'which', return_value=None), patch.object(cache.subprocess, 'run') as run:
            cache.main(cache.restore)
        self.assertEqual(run.call_count, 2)
        run.assert_called_with(['pnpm.cmd', 'install', '--frozen-lockfile'], cwd=self.build, check=True)
        self.assertEqual((self.nsis / 'makensis.exe').read_bytes(), b'abc')
        for name in (*cache.FILES, 'cache/pip/wheel', 'src-tauri/tauri.conf.json'):
            self.assertEqual((self.build / name).read_bytes(), b'abc')
        for name in ('src-tauri/data', f'{cache.RELEASE}/bundle', '.git'):
            self.assertFalse((self.build / name).exists())

    def test_missing_changed_or_extra_file_leaves_build_directory_free(self):
        for name, data in (('p/cache/pip/wheel', None), (f'p/{cache.RELEASE}/ok-sp.exe', b'bad'),
                           ('p/extra', b'old'), ('NSIS/makensis.exe', b'bad')):
            path = self.cache / 'files' / name
            with self.subTest(name=name), patch.object(cache.subprocess, 'run') as run:
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                cache.main(cache.restore)
                run.assert_not_called()
                self.assertFalse(self.build.exists())
                self.assertFalse(self.nsis.exists())
                if name == 'p/extra':
                    path.unlink()
                else:
                    path.write_bytes(b'abc')

    def test_failed_tool_setup_falls_back_to_full_build(self):
        with patch.object(cache.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'pnpm')):
            cache.main(cache.restore)
        self.assertFalse(self.build.exists())
        self.assertFalse(self.nsis.exists())

    def test_beta_needs_no_installer_tools(self):
        with patch.dict(os.environ, RELEASE_CHANNEL='beta'), patch.object(cache.subprocess, 'run') as run:
            cache.main(cache.restore)
        run.assert_not_called()
        self.assertTrue((self.build / cache.RELEASE / 'ok-sp.exe').is_file())
        self.assertFalse(self.nsis.exists())


if __name__ == '__main__':
    unittest.main()
