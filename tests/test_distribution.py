"""发布包须能在全新目录加载授权模板，保存截图不污染输入。"""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.config import build_config
from src.daily_flow.local_profile import load_local_profiles, PC
from tools.verify_release import approved_templates, verify_templates

ROOT = Path(__file__).resolve().parents[1]


class DistributionTests(TestCase):
    def test_fresh_start_registers_all_tasks_even_if_templates_are_missing(self):
        from main import register_tasks
        activities = ['CoffeeTask', 'CoffeeIdleTask', 'VineTask']
        manual = ['DailyUnifiedTask', 'CombatTask', 'WeeklyReviewTask', 'TrainingTask', *activities, 'HotelTask', 'BountyTask', 'StreetHuntTask', 'GatherTask', 'HerdTask', 'GachaTask']
        for flags, names in [({}, manual), ({'activities':True}, [*activities, 'GachaTask']), ({'combat':True}, ['CombatTask', 'GachaTask'])]:
            config = build_config('test.exe')
            with patch.object(Path, 'glob', return_value=iter(())):
                register_tasks(config, **flags)
            self.assertEqual([name for _, name in config['onetime_tasks']], names)
            self.assertNotIn('GameEstateTask', str(config['onetime_tasks']))
            self.assertNotIn('RidingTask', str(config['onetime_tasks']))
        tools = build_config('test.exe', diagnostics=True)
        expected = list(tools['onetime_tasks'])
        for flags in ({}, {'activities': True}, {'combat': True}):
            register_tasks(tools, **flags)
            self.assertEqual(tools['onetime_tasks'], expected)
        # 重复注册不会追加重复项。
        config = build_config('test.exe')
        register_tasks(config)
        register_tasks(config)
        self.assertEqual([name for _, name in config['onetime_tasks']], manual)

    def test_task_names_on_the_page(self):
        import src.config
        MANUAL_TASKS = getattr(src.config, 'MANUAL_TASKS', ())
        self.assertEqual(len(MANUAL_TASKS), 12)
        self.assertEqual(len(set(MANUAL_TASKS)), 12)

    def test_retired_riding_shortcuts_do_not_start_other_tasks(self):
        from main import resolve_task_args
        for args, flags in [(['-t', '5'], {}), (['--task=05'], {}), (['-t5'], {}),
                            (['--task', 'RidingTask'], {}), (['-t', '皇家骑术竞技赛（测试）'], {}),
                            (['--activities', '-t', '3'], {'activities': True})]:
            with self.subTest(args=args), self.assertRaisesRegex(RuntimeError, '骑术任务已移除'):
                resolve_task_args(['main.py', *args], **flags)

    def test_retired_estate_entry_does_not_start_other_tasks(self):
        from main import resolve_task_args
        for args in (['-t', '2'], ['--task=02'], ['-t2'], ['-t', 'GameEstateTask'], ['-t', '自动地产收益领取'],
                     ['-t', 'src.tasks.AutoEstateTask.GameEstateTask'], ['--task', 'AutoEstateTask'],
                     ['-t', '自动地产收益领取（独立窗口）']):
            with self.subTest(args=args), self.assertRaisesRegex(RuntimeError, '独立地产入口已移除'):
                resolve_task_args(['main.py', *args])
        for flags, expected in [({'combat': True}, ['-t', '2']), ({'activities': True}, ['--task', 'VineTask'])]:
            argv = ['main.py', '-t', '2']
            self.assertTrue(resolve_task_args(argv, **flags))
            self.assertEqual(argv[1:], expected)

    def test_legacy_task_numbers_keep_their_meaning(self):
        from main import resolve_task_args
        # v0.0.33 的默认列表：1 一键日常、2 地产、3 咖啡、4 红藤、5 骑术、6 战斗、7 历练、8 旅馆。
        for n, task in [(3, 'CoffeeTask'), (4, 'VineTask'), (6, 'CombatTask'), (7, 'TrainingTask'), (8, 'HotelTask')]:
            argv = ['main.py', '--child-session', '--task=' + str(n), '-e']
            self.assertTrue(resolve_task_args(argv))
            self.assertEqual(argv, ['main.py', '--child-session', '-e', '--task', task])
        for old, task in (('自动战斗（单场测试）', 'CombatTask'), ('自动历练（最高已解锁）', 'TrainingTask')):
            argv = ['main.py', '-t', old]
            self.assertTrue(resolve_task_args(argv))
            self.assertEqual(argv, ['main.py', '--task', task])
        for value in ('希尔伯特旅馆（实验）', 'HotelTask', 'src.tasks.TrainingTask.TrainingTask', '自动战斗', '9'):
            argv = ['main.py', '-t', value]
            self.assertTrue(resolve_task_args(argv))
            self.assertEqual(argv, ['main.py', '-t', value])
        for flags in ({}, {'combat': True}):
            argv = ['main.py', '-t', '1']
            self.assertTrue(resolve_task_args(argv, **flags))
            self.assertEqual(argv, ['main.py', '-t', '1'])
            self.assertFalse(resolve_task_args(['main.py'], **flags))
        self.assertFalse(resolve_task_args(['main.py'], activities=True))
        for n, task in [(1, 'CoffeeTask'), (2, 'VineTask')]:
            argv = ['main.py', '-t', str(n)]
            self.assertTrue(resolve_task_args(argv, activities=True))
            self.assertEqual(argv, ['main.py', '--task', task])

    def test_legacy_names_resolve_to_one_registered_task(self):
        # 用 OK 自己的匹配规则核对：旧编号和旧名换成的类名在新列表中唯一命中原任务。
        import main
        import src.config
        LEGACY_NAMES, LEGACY_NUMBERS = getattr(main, 'LEGACY_NAMES', {}), getattr(main, 'LEGACY_NUMBERS', {})
        self.assertTrue(LEGACY_NAMES and LEGACY_NUMBERS)
        MANUAL_TASKS = getattr(src.config, 'MANUAL_TASKS', ())
        classes = [name for _, name in MANUAL_TASKS]
        for name in (*LEGACY_NUMBERS.values(), *LEGACY_NAMES.values()):
            self.assertEqual(classes.count(name), 1)

    def test_approved_templates_present(self):
        folder = ROOT/'assets/templates'
        manifest = (ROOT/'assets/templates.sha256').read_bytes()
        approved = approved_templates(manifest)
        self.assertEqual({p.name for p in folder.iterdir() if p.is_file()}, set(approved))
        for filename, digest in approved.items():
            self.assertEqual(hashlib.sha256((folder/filename).read_bytes()).hexdigest(), digest)
        keys = {name.rsplit('_1920x1080_', 1)[0] for name in approved}
        for prefix in ('coffee','vine','combat','training'):
            self.assertTrue(any(k.startswith('sp_auto_'+prefix+'_') for k in keys))
        # 相邻活动标签和剧情、战斗共用的按键图保留，不再打包赛道和骑术专用按钮。
        shared = {name for name in approved if name.startswith(('sp_auto_ride_', 'sp_auto_activity_riding_'))}
        self.assertEqual(shared, {'sp_auto_activity_riding_1920x1080_414_759.png',
                                  'sp_auto_ride_nav_key_1920x1080_927_546.png'})

    def test_bundle_follows_manifest_and_rejects_missing_extra_or_changed_files(self):
        import json
        from io import BytesIO
        from zipfile import ZipFile

        def check(names, files, *, stale_update=False):
            def digest(data):
                return hashlib.sha256(data).hexdigest()

            manifest = ''.join(f'{digest(name.encode())}  {name}\n' for name in names).encode()
            managed = {'working/assets/templates/' + n: {'sha256': digest(n.encode())} for n in names}
            with ZipFile(BytesIO(), 'w') as bundle:
                bundle.writestr('working/assets/templates.sha256', manifest)
                bundle.writestr('pyappify-package.json', json.dumps({'files': {} if stale_update else managed}))
                for name, data in files.items():
                    bundle.writestr('working/assets/templates/' + name, data)
                with patch('tools.verify_release.TEMPLATE_MANIFEST', digest(manifest)):
                    verify_templates(bundle, '')

        a, b = 'sp_auto_a_1920x1080_1_1.png', 'sp_auto_b_1920x1080_2_2.png'
        files = {a: a.encode(), b: b.encode()}
        check([a], {a: a.encode()})
        check([a, b], files)
        alias = a.replace('_1_1', '_2_2')
        with self.assertRaisesRegex(ValueError, '模板识别名重复'):
            check([a, alias], {a: a.encode(), alias: alias.encode()})
        for names, supplied in [
            ([], {}), ([a, a], {a: a.encode()}),
            ([a, b], {a: a.encode()}), ([a], files), ([a, b], {**files, b: b'changed'}),
        ]:
            with self.subTest(names=names, files=list(supplied)), self.assertRaises(ValueError):
                check(names, supplied)
        with self.assertRaisesRegex(ValueError, '自动更新清单'):
            check([a, b], files, stale_update=True)
        with self.assertRaisesRegex(ValueError, '审核版本'):
            approved_templates(b'')

    def test_default_profile_without_personal_config(self):
        with TemporaryDirectory() as tmp:
            config = Path(tmp)/'missing.json'
            with patch('src.daily_flow.local_profile.DEFAULT_PROFILE_PATH', config):
                profiles = load_local_profiles()
                self.assertEqual(set(profiles), {'roam','mail','reputation','achievement','signin','detective'})
                self.assertTrue(all(p.execution_scope == PC for p in profiles.values()))
                self.assertEqual(load_local_profiles(config),{})
                config.write_text('{}',encoding='utf8')
                self.assertEqual(load_local_profiles(),{})

def _sha(data):
    return hashlib.sha256(data).hexdigest()


class PackageFixture:
    """在临时目录合成最小的 PyAppify 发布目录，不含任何真实素材、截图或配置。"""
    A, B = 'sp_auto_a_1920x1080_1_1.png', 'sp_auto_b_1920x1080_2_2.png'

    def __init__(self, folder, version='v0.0.40', **options):
        self.folder, self.version = Path(folder), version
        self.channel = options.pop('channel', 'beta' if '-beta.' in version else 'stable')
        manifest = ''.join(f'{_sha(n.encode())}  {n}\n' for n in (self.A, self.B)).encode()
        self.manifest_digest = _sha(manifest)
        self.source = {
            'main.py': b'print("ok-sp")\n',
            'licenses/ok-script.txt': b'license\n',
            'pyappify.yml': b'name: "ok-sp"\nuac: true\nprofiles:\n  - name: "Windows"\n    admin: true\n',
            'src/config.py': (f"VERSION = '{options.pop('source_version', version)}'\n\n\ndef build_config():\n"
                              f"    return {{'version': {options.pop('shown', 'VERSION')}, "
                              f"'mcp': {{'enabled': {options.pop('mcp', 'False')}}}}}\n").encode(),
            'assets/templates.sha256': manifest,
            'assets/templates/' + self.A: self.A.encode(),
            'assets/templates/' + self.B: self.B.encode(),
            'assets/chars/avatars/alpha.png': b'char-alpha',
            'assets/ok-sp.png': b'icon',
            'docs/guide.md': b'line one\nline two\n',
        }
        self.launcher = b'MZ-launcher'
        self.app = {'name': 'ok-sp', 'current_version': version, 'app_starting_version': None,
                    'update_target_version': None, 'current_profile': 'Windows', 'update_method': 'AUTO_UPDATE',
                    'profiles': [{'name': 'Windows', 'admin': True}]}
        self.meta = {'format': 1, 'app': 'ok-sp', 'profile': 'Windows', 'platform': 'win32', 'version': version,
                     'repository': 'Xicheng-Z/ok-sp', 'index_name': 'ok-sp-win32-Windows-update.json',
                     'update': {'sources': [{'type': 'github', 'repo': 'Xicheng-Z/ok-sp'}]}}
        self.extra = {}          # 包内文件 -> 内容（相对 ok-sp/）
        self.untracked = set()   # 只进包、不在发布提交里的 working 文件
        self.unmanaged = set()   # 只进包、不进受管清单的文件
        self.drop = set()        # 从包里拿掉的文件（相对 ok-sp/）
        self.crlf = options.pop('crlf', False)
        self.scripts = options.pop('scripts', False)
        assert not options, options

    def add(self, path, data, *, tracked=True, managed=True):
        """加入包内文件；working 下的文件默认同时进入发布提交和受管清单，只让被测项单独失败。"""
        self.extra[path] = data
        if path.startswith('data/apps/ok-sp/working/') and tracked:
            self.source[path[len('data/apps/ok-sp/working/'):]] = data
        elif path.startswith('data/apps/ok-sp/working/'):
            self.untracked.add(path)
        if not managed:
            self.unmanaged.add(path)

    def files(self):
        app = 'data/apps/ok-sp/'
        out = {'ok-sp.exe': self.launcher, app + 'pyappify-launcher.exe': self.launcher,
               app + 'python/pythonw.exe': b'MZ-python'}
        # 与真实内置解释器同类的文件，防止规则误伤（取自公开 v0.0.33 包的目录结构，内容为占位）。
        out.update({app + p: b'\x89PNG\r\n\x1a\n' if p.endswith(('.png', '.gif')) else b'x' for p in (
            'python/python312.dll', 'python/vcruntime140_1.dll', 'python/LICENSE.txt', 'python/__install__.json',
            'python/DLLs/_ssl.pyd', 'python/Scripts/pip.exe', 'python/Lib/site-packages/certifi/cacert.pem',
            'python/tcl/tk8.6/images/logo.png', 'python/Lib/site-packages/win32com/HTML/image/pycom.gif',
            'python/Lib/site-packages/ok/gui/icons/settings.png', 'python/Lib/site-packages/mcp/server/auth/token.py')})
        for path, data in self.source.items():
            if self.crlf and path.endswith(('.md', '.py', '.yml')):
                data = data.replace(b'\n', b'\r\n')
            out[app + 'working/' + path] = data
        out.update(self.extra)
        if self.scripts:
            out.update({'ok-sp.cmd': b'@echo off', 'ok-sp-updater.cmd': b'@echo off'})
        return {k: v for k, v in out.items() if k not in self.drop}

    def managed(self, files):
        app = 'data/apps/ok-sp/'
        return {k[len(app):]: {'size': len(v), 'sha256': _sha(v)} for k, v in files.items()
                if k.startswith(app) and k not in self.unmanaged}

    def source_tree(self):
        from tools.verify_release import git_blob
        return {path: git_blob(data) for path, data in self.source.items()}

    def write_zip(self, path):
        from zipfile import ZipFile
        import json
        files = self.files()
        meta = dict(self.meta, files=self.managed(files))
        with ZipFile(path, 'w') as bundle:
            for name, data in files.items():
                bundle.writestr('ok-sp/' + name, data)
            if 'data/apps/ok-sp/app.json' not in self.drop:
                bundle.writestr('ok-sp/data/apps/ok-sp/app.json', json.dumps(self.app))
            bundle.writestr('ok-sp/data/apps/ok-sp/pyappify-package.json', json.dumps(meta))
        return path

    def write_release(self, *, sums=True, installers=None):
        import json
        self.folder.mkdir(parents=True, exist_ok=True)
        archive = self.write_zip(self.folder/f'ok-sp-win32-Windows-full-{self.version}.zip')
        data = archive.read_bytes()
        index = {'format': 1, 'app': 'ok-sp', 'profile': 'Windows', 'platform': 'win32',
                 'version': self.version, 'notes': '',
                 'full': {'file': archive.name, 'size': len(data), 'sha256': _sha(data)}}
        (self.folder/'ok-sp-win32-Windows-update.json').write_text(json.dumps(index), encoding='utf8')
        plain = self.version.removeprefix('v')
        if installers is None:
            installers = self.channel == 'stable'
        if installers:
            for suffix in ('', '-http-update'):
                pe = bytearray(0x80)
                pe[:2], pe[0x3c:0x40], pe[0x40:0x44] = b'MZ', (0x40).to_bytes(4, 'little'), b'PE\0\0'
                (self.folder/f'ok-sp-win32-Windows-setup-{plain}{suffix}.exe').write_bytes(bytes(pe) + suffix.encode())
        if sums:
            # 与正式发布相同的顺序：两个安装包、完整 ZIP、更新索引。
            names = [n for n in (f'ok-sp-win32-Windows-setup-{plain}.exe',
                                 f'ok-sp-win32-Windows-setup-{plain}-http-update.exe') if (self.folder/n).exists()]
            names += [archive.name, 'ok-sp-win32-Windows-update.json']
            (self.folder/'SHA256SUMS.txt').write_text(
                ''.join(f'{_sha((self.folder/n).read_bytes())}  {n}\n' for n in names), encoding='ascii')
        return self.folder


class ReleaseCheckTests(TestCase):
    """#150：正式发布目录、本地便携测试包和发布前源码检查共用同一组校验函数。"""

    def setUp(self):
        import tools.verify_release as verify
        self.verify = verify
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.addCleanup(self._created_paths_are_windows_safe)
        # 打包后的测试会继承发布步骤设置的 RELEASE_CHANNEL，用例不能受它影响。
        environ = patch.dict('os.environ')
        environ.start()
        self.addCleanup(environ.stop)
        import os
        for key in ('RELEASE_CHANNEL', 'GITHUB_STEP_SUMMARY'):
            os.environ.pop(key, None)

    def _created_paths_are_windows_safe(self):
        """测试也在 windows-2022 上跑：临时目录里建出的路径不能含 Windows 禁止的字符、保留名或符号链接。"""
        import re
        bad = [str(p.relative_to(self.root)) for p in self.root.rglob('*')
               if re.search(r'[<>:"|?*\x00-\x1f\\]', p.name) or p.name[-1] in '. ' or p.is_symlink()
               or re.fullmatch(r'(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?', p.name, re.I)]
        self.assertEqual(bad, [])

    def fixture(self, name='dist', **options):
        return PackageFixture(self.root/name, **options)

    def release(self, fix, channel=None, **write):
        folder = fix.write_release(**write)
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            return self.verify.inspect_release(folder, fix.version, channel or fix.channel,
                                               source=fix.source_tree(), exe_manifest=False)

    def portable(self, fix, path=None):
        path = path or fix.write_zip(self.root/f'ok-sp-{fix.version}.zip')
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            return self.verify.inspect_portable(path, fix.version, source=fix.source_tree(), exe_manifest=False)

    def assertFails(self, report, check, *fragments):
        failed = {name: detail for name, _, detail in report.failures}
        self.assertIn(check, failed, report.text())
        for fragment in fragments:
            self.assertIn(fragment, failed[check], report.text())
        return failed

    def assertOnlyFails(self, report, check, *fragments):
        failed = self.assertFails(report, check, *fragments)
        self.assertEqual(list(failed), [check], report.text())

    # ---- 正例 ----

    def test_good_stable_beta_and_portable_packages_pass(self):
        report = self.release(self.fixture(version='v0.0.40'))
        self.assertTrue(report.ok, report.text())
        self.assertIn('[跳过] EXE 管理员清单', report.text())
        self.assertTrue(self.release(self.fixture('beta', version='v0.0.40-beta.2')).ok)
        fix = self.fixture('local', version='v0.0.40-beta.4', scripts=True)
        self.assertTrue(self.portable(fix).ok, self.portable(fix).text())

    def test_windows_checkout_crlf_text_still_matches_release_commit(self):
        fix = self.fixture(crlf=True)
        self.assertTrue(self.release(fix).ok, self.release(fix).text())

    def test_extracted_portable_directory_is_checked_read_only(self):
        from zipfile import ZipFile
        fix = self.fixture(version='v0.0.40-beta.4')
        archive = fix.write_zip(self.root/'pkg.zip')
        target = self.root/'ok-sp-v0.0.40-beta.4'
        with ZipFile(archive) as bundle:
            bundle.extractall(target)
        self.assertTrue(self.portable(fix, target).ok)
        self.assertTrue(self.portable(fix, target/'ok-sp').ok)
        # 玩家用过的目录带着配置，检查失败但配置原样保留。
        config = target/'ok-sp/data/apps/ok-sp/working/configs/daily-pending.json'
        config.parent.mkdir()
        config.write_bytes(b'{"pending": 1}')
        report = self.portable(fix, target)
        self.assertFails(report, '拒绝个人数据', 'configs/daily-pending.json')
        self.assertEqual(config.read_bytes(), b'{"pending": 1}')

    def test_read_only_modes_change_no_file(self):
        fix = self.fixture(scripts=True)
        folder = fix.write_release()
        before = {p: p.read_bytes() for p in folder.iterdir()}
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            self.verify.inspect_release(folder, fix.version, 'stable', source=fix.source_tree(), exe_manifest=False)
            self.verify.inspect_portable(folder/f'ok-sp-win32-Windows-full-{fix.version}.zip', fix.version,
                                         source=fix.source_tree(), exe_manifest=False)
        self.assertEqual({p: p.read_bytes() for p in folder.iterdir()}, before)

    # ---- 版本与通道 ----

    def test_historic_mismatch_beta4_label_beta3_launcher_and_v0033_source_fails(self):
        fix = self.fixture(version='v0.0.33-beta.4', source_version='v0.0.33', shown='VERSION')
        fix.app['current_version'] = 'v0.0.33-beta.3'
        fix.meta['version'] = 'v0.0.33-beta.3'
        self.assertOnlyFails(self.portable(fix), '版本一致', '目标 v0.0.33-beta.4', 'app.json 为 v0.0.33-beta.3',
                             'pyappify-package.json 为 v0.0.33-beta.3', '打包源码 VERSION 为 v0.0.33')
        # 包名与目标不同也要报出。
        fix = self.fixture('b', version='v0.0.33-beta.4')
        report = self.portable(fix, fix.write_zip(self.root/'ok-sp-v0.0.33-beta.3.zip'))
        self.assertOnlyFails(report, '版本一致', '标为 v0.0.33-beta.3')

    def test_each_version_source_is_compared(self):
        cases = [('shown', {'shown': "'v0.0.39'"}, '界面显示版本为 v0.0.39'),
                 ('source', {'source_version': 'v0.0.39'}, 'VERSION 为 v0.0.39')]
        for name, options, fragment in cases:
            with self.subTest(options=options):
                self.assertOnlyFails(self.release(self.fixture(name, **options)), '版本一致', fragment)
        for key in ('app_starting_version', 'update_target_version'):
            fix = self.fixture(key)
            fix.app[key] = 'v0.0.39'
            self.assertOnlyFails(self.release(fix), '版本一致', key)
        fix = self.fixture('index')
        folder = fix.write_release()
        index = folder/'ok-sp-win32-Windows-update.json'
        index.write_text(index.read_text(encoding='utf8').replace('"version": "v0.0.40"', '"version": "v0.0.39"'),
                         encoding='utf8')
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            report = self.verify.inspect_release(folder, fix.version, 'stable', source=fix.source_tree(),
                                                 exe_manifest=False)
        self.assertFails(report, '更新索引与 ZIP', 'version 为 v0.0.39')

    def test_beta_never_enters_stable_channel(self):
        report = self.release(self.fixture(version='v0.0.40-beta.1'), channel='stable')
        self.assertOnlyFails(report, '发布通道', '不能进入稳定通道')
        self.assertOnlyFails(self.release(self.fixture('s', version='v0.0.40'), channel='beta'), '发布通道')
        fix = self.fixture('pre', version='v0.0.40')
        fix.app['update_method'] = 'AUTO_UPDATE_PRE_RELEASE'
        self.assertOnlyFails(self.release(fix), '版本一致', '跟随测试版')
        self.assertFails(self.release(self.fixture('setup', version='v0.0.40-beta.1'), installers=True),
                             '安装包', '测试版不应生成安装包')
        for bad in ('0.0.40', 'v0.0.40-rc.1', 'v0.0.40-beta'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.verify.channel_of(bad)

    def test_labels(self):
        self.assertEqual(self.verify.label_versions('ok-sp-v0.0.33-beta.4.zip'), ['v0.0.33-beta.4'])
        self.assertEqual(self.verify.label_versions('ok-sp-0.0.33-beta.4'), ['v0.0.33-beta.4'])
        self.assertEqual(self.verify.label_versions('ok-sp-win32-Windows-full-v0.0.33.zip'), ['v0.0.33'])
        self.assertEqual(self.verify.label_versions('ok-sp/ok-sp'), [])
        self.assertEqual(self.verify.label_versions('ok-sp-2026.12.22'), [])
        parse = self.verify.parse_labels
        for label, found in [('ok-sp测试版v0.0.40-beta.3', ['v0.0.40-beta.3']), ('v0.0.40-beta.3测试版', ['v0.0.40-beta.3']),
                             ('ok_sp_v0.0.40-beta.3', ['v0.0.40-beta.3']), ('ok-sp-v0.0.40-beta3', ['v0.0.40-beta.3']),
                             ('ok-sp-V0.0.40-Beta.3', ['v0.0.40-beta.3']), ('ok-sp-v0.0.40_beta_3', ['v0.0.40-beta.3']),
                             ('ok-sp-beta.3', ['beta.3']), ('ok-sp-BETA3', ['beta.3']), ('ok-sp-0.0.33', ['v0.0.33']),
                             ('ok-sp-2026-12-22-v0.0.40', ['v0.0.40'])]:
            with self.subTest(label=label):
                self.assertEqual(parse(label), (found, []))
        self.assertEqual(parse('ok-sp-v0.0.33.1'), ([], ['v0.0.33.1']))
        self.assertEqual(parse('ok-sp-v0.33'), ([], ['v0.33']))

    def test_package_name_mismatch_fails_with_any_spelling(self):
        fix = self.fixture(version='v0.0.40-beta.4')
        for i, label in enumerate(['ok-sp测试版v0.0.40-beta.3', 'v0.0.40-beta.3测试版', 'ok_sp_v0.0.40-beta.3', 'ok-sp-beta.3',
                                   'ok-sp-v0.0.40-beta3', 'ok-sp-V0.0.40-beta.3', 'ok-sp-0.0.33', 'ok-sp-v0.0.40_beta.3',
                                   'ok-sp-v0.0.33.1']):
            with self.subTest(label=label):
                report = self.portable(fix, fix.write_zip(self.root/f'{label}.zip'))
                self.assertOnlyFails(report, '版本一致', '包名')
        for label in ('ok-sp测试版v0.0.40-beta.4', 'OK-SP-V0.0.40-BETA4', 'ok-sp-beta.4', 'ok-sp-2026.12.22'):
            with self.subTest(label=label):
                self.assertTrue(self.portable(fix, fix.write_zip(self.root/f'{label}.zip')).ok)

    # ---- 模板、角色图、受管清单、源码 ----

    def test_templates_follow_reviewed_manifest_not_a_count(self):
        app = 'data/apps/ok-sp/working/assets/templates/'
        fix = self.fixture('missing')
        fix.drop.add(app + fix.B)
        self.assertFails(self.release(fix), '通用模板', '缺 ' + fix.B)
        fix = self.fixture('old')
        fix.add(app + 'sp_auto_old_1920x1080_3_3.png', b'old')
        self.assertOnlyFails(self.release(fix), '通用模板', '多 sp_auto_old_1920x1080_3_3.png')
        fix = self.fixture('changed')
        fix.source['assets/templates/' + fix.A] = b'changed'
        self.assertOnlyFails(self.release(fix), '通用模板', '模板内容与审核版本不符：' + fix.A)
        fix = self.fixture('unreviewed')
        folder = fix.write_release()
        report = self.verify.inspect_release(folder, fix.version, 'stable', source=fix.source_tree(),
                                             exe_manifest=False)
        self.assertOnlyFails(report, '通用模板', '审核版本')

    def test_character_images_match_release_commit_and_update_manifest(self):
        app = 'data/apps/ok-sp/working/assets/chars/'
        fix = self.fixture('missing')
        fix.drop.add(app + 'avatars/alpha.png')
        self.assertFails(self.release(fix), '旅馆角色图', '缺少角色图 assets/chars/avatars/alpha.png')
        fix = self.fixture('old')
        fix.add(app + 'avatars/retired.png', b'old', tracked=False)
        self.assertFails(self.release(fix), '旅馆角色图', '混入未登记的角色图 assets/chars/avatars/retired.png')
        fix = self.fixture('none')
        fix.source = {k: v for k, v in fix.source.items() if not k.startswith('assets/chars/')}
        self.assertOnlyFails(self.release(fix), '旅馆角色图', '缺少旅馆角色识别图')

    def test_package_identity_and_update_source(self):
        for key, value in (('app', 'other'), ('platform', 'linux'), ('profile', 'Mac'), ('index_name', 'x.json')):
            fix = self.fixture(key)
            fix.meta[key] = value
            with self.subTest(key=key):
                self.assertOnlyFails(self.release(fix), '包标识与更新源', f'{key} 为 {value}')
        fix = self.fixture('source')
        fix.meta['update'] = {'sources': [{'type': 'github', 'repo': 'someone/fork'}]}
        self.assertOnlyFails(self.release(fix), '包标识与更新源', '未启用项目 GitHub 源')

    def test_managed_manifest_matches_every_packaged_file(self):
        fix = self.fixture('unmanaged')
        fix.add('data/apps/ok-sp/python/DLLs/stale.pyd', b'old', managed=False)
        self.assertOnlyFails(self.release(fix), '受管文件清单', '清单未登记 python/DLLs/stale.pyd')
        fix = self.fixture('missing')
        fix.drop.add('data/apps/ok-sp/python/pythonw.exe')
        self.assertFails(self.release(fix), '包结构', 'pythonw.exe')

        class Tamper(PackageFixture):
            def managed(self, files):
                out = super().managed(files)
                out['working/main.py']['sha256'] = '0' * 64
                out['python/pythonw.exe']['size'] += 1
                out['working/configs/settings.json'] = {'size': 1, 'sha256': '0' * 64}
                out['app.json'] = {'size': 1, 'sha256': '0' * 64}
                return out
        report = self.release(Tamper(self.root/'tamper'))
        self.assertOnlyFails(report, '受管文件清单', '大小或摘要与清单不符', 'python/pythonw.exe、working/main.py',
                             '清单有、包内缺 working/configs/settings.json',
                             '接管了玩家数据或启动器状态 app.json、working/configs/settings.json', '升级会覆盖用户设置')

    def test_working_tree_must_equal_release_commit(self):
        fix = self.fixture('extra')
        fix.add('data/apps/ok-sp/working/src/retired_module.py', b'old', tracked=False)
        self.assertOnlyFails(self.release(fix), '源码与发布提交一致', '混入发布提交以外的文件 src/retired_module.py')
        fix = self.fixture('missing')
        fix.drop.add('data/apps/ok-sp/working/docs/guide.md')
        self.assertFails(self.release(fix), '源码与发布提交一致', '缺少发布提交中的文件 docs/guide.md')
        fix = self.fixture('changed')
        source = fix.source_tree()
        fix.source['docs/guide.md'] = b'edited after commit\n'
        folder = fix.write_release()
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            report = self.verify.inspect_release(folder, fix.version, 'stable', source=source, exe_manifest=False)
        self.assertOnlyFails(report, '源码与发布提交一致', '内容不同 docs/guide.md')

    # ---- ZIP、索引、附件 ----

    def test_zip_index_installers_and_sums(self):
        fix = self.fixture()
        folder = fix.write_release()
        index = folder/'ok-sp-win32-Windows-update.json'
        good = index.read_text(encoding='utf8')
        import json
        for change, fragment in [({'size': 1}, '大小 1'), ({'sha256': '0' * 64}, '摘要'),
                                 ({'file': 'ok-sp-win32-Windows-full-v0.0.39.zip'}, '指向')]:
            data = json.loads(good)
            data['full'].update(change)
            index.write_text(json.dumps(data), encoding='utf8')
            with self.subTest(change=change), patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
                report = self.verify.inspect_release(folder, fix.version, 'stable', source=fix.source_tree(),
                                                     exe_manifest=False)
                self.assertFails(report, '更新索引与 ZIP', fragment)
        index.write_text(good, encoding='utf8')
        (folder/'ok-sp-win32-Windows-full-v0.0.39.zip').write_bytes(b'old')
        self.assertFails(self.release(fix), '更新索引与 ZIP', '混有其他版本的 ZIP')
        fix = self.fixture('sums')
        fix.write_release()
        (fix.folder/'SHA256SUMS.txt').write_text('0  x\n', encoding='ascii')
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            report = self.verify.inspect_release(fix.folder, fix.version, 'stable', source=fix.source_tree(),
                                                 exe_manifest=False)
        self.assertOnlyFails(report, '校验和文件', '不符')
        self.assertOnlyFails(self.release(self.fixture('nosums'), sums=False), '校验和文件', '缺少')
        self.assertFails(self.release(self.fixture('noinst'), installers=False), '安装包', '实际 无')
        fix = self.fixture('same')
        folder = fix.write_release(sums=False)
        setup = folder/'ok-sp-win32-Windows-setup-0.0.40.exe'
        (folder/'ok-sp-win32-Windows-setup-0.0.40-http-update.exe').write_bytes(setup.read_bytes())
        self.assertFails(self._reinspect(fix), '安装包', '内容相同')
        setup.write_bytes(b'MZ' + bytes(0x3a) + (0x40).to_bytes(4, 'little') + b'NE\0\0')
        self.assertFails(self._reinspect(fix), '安装包', '缺少 PE 文件头')
        setup.write_bytes(b'XX')
        self.assertFails(self._reinspect(fix), '安装包', '格式错误')
        fix = self.fixture('badzip')
        folder = fix.write_release()
        archive = folder/'ok-sp-win32-Windows-full-v0.0.40.zip'
        archive.write_bytes(b'not a zip')
        report = self._reinspect(fix)
        self.assertFalse(report.ok)

    def _reinspect(self, fix):
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            return self.verify.inspect_release(fix.folder, fix.version, fix.channel, source=fix.source_tree(),
                                               exe_manifest=False)

    def test_local_portable_package_does_not_need_installers_or_index(self):
        fix = self.fixture(version='v0.0.40', scripts=True)
        self.assertTrue(self.portable(fix).ok)
        # 正式发布复核不允许上游多生成的脚本。
        report = self.release(self.fixture('final', scripts=True))
        self.assertOnlyFails(report, '包结构', 'ok-sp.cmd')
        fix = self.fixture('stray')
        fix.add('notes.txt', b'x')
        self.assertOnlyFails(self.portable(fix), '包结构', '未知位置的条目 ok-sp/notes.txt')

    # ---- 个人数据 ----

    def test_rejects_personal_data_even_when_tracked_and_managed(self):
        working = 'data/apps/ok-sp/working/'
        cases = [
            (working + 'configs/settings.json', '个人配置'),
            (working + 'logs/ok-sp.log', '日志或录像'),
            (working + 'screenshots/frame.png', '个人配置、日志、截图'),
            (working + 'reports/daily.json', '个人配置'),
            (working + 'daily-pending-coffee.json', '待核验或归档记录'),
            (working + 'data/estate-pending.txt', '待核验或归档记录'),
            (working + 'x/pending-archive/2026.json', '待核验或归档记录'),
            (working + 'tasks/150-x/LOG.md', '本地任务日志'),
            (working + 'tasks/150-x/local/clip.png', '本地任务日志'),
            (working + 'docs/full-frame.png', '未授权原始素材或截图'),
            (working + 'assets/raw.jpg', '未授权原始素材或截图'),
            (working + 'tools/demo.mp4', '日志或录像'),
            (working + '.env', '凭据'),
            (working + 'keys/signing.pfx', '凭据'),
            ('data/apps/ok-sp/update-settings.json', '凭据或本机设置'),
            ('data/apps/ok-sp/python/.git-credentials', '凭据'),
            (working + '.git/config', '仓库元数据'),
        ]
        for path, reason in cases:
            with self.subTest(path=path):
                fix = self.fixture(path.replace('/', '_'))
                fix.add(path, b'private')
                report = self.release(fix)
                self.assertFails(report, '拒绝个人数据', reason, path.rsplit('/', 1)[-1])
        self.assertIsNone(self.verify.private_reason('ok-sp/data/apps/ok-sp/python/Lib/site-packages/certifi/cacert.pem'))
        self.assertIsNone(self.verify.private_reason('ok-sp/data/apps/ok-sp/working/tests/test_pending_records.py'))
        self.assertIsNone(self.verify.private_reason('ok-sp/data/apps/ok-sp/working/assets/ok-sp.png'))

    # ---- 运行要求 ----

    def test_keeps_mcp_off_admin_and_launcher_rules(self):
        self.assertOnlyFails(self.release(self.fixture('mcp', mcp='True')), '运行要求', 'MCP')
        fix = self.fixture('yml')
        fix.source['pyappify.yml'] = fix.source['pyappify.yml'].replace(b'admin: true', b'admin: false')
        self.assertOnlyFails(self.release(fix), '运行要求', '管理员')
        fix = self.fixture('app')
        fix.app['profiles'][0]['admin'] = False
        self.assertOnlyFails(self.release(fix), '运行要求', 'app.json')

        class Swap(PackageFixture):
            def files(self):
                out = super().files()
                out['ok-sp.exe'] = b'MZ-other'
                return out
        self.assertOnlyFails(self.release(Swap(self.root/'swap')), '运行要求', '原生启动器')
        fix = self.fixture('exe')
        folder = fix.write_release()
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                patch.object(self.verify, 'verify_admin_launcher', side_effect=ValueError('启动器未声明管理员权限')):
            report = self.verify.inspect_release(folder, fix.version, 'stable', source=fix.source_tree(),
                                                 exe_manifest=True)
        self.assertOnlyFails(report, '运行要求', '启动器未声明管理员权限')

    # ---- CI 发布流程与命令行 ----

    def test_ci_check_strips_upstream_scripts_then_rechecks_read_only(self):
        fix = self.fixture(scripts=True)
        folder = fix.write_release(sums=False)
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                patch.object(self.verify, 'verify_admin_launcher') as exe:
            report = self.verify.check(folder, fix.version, 'stable', source=fix.source_tree())
            self.assertTrue(report.ok)
            self.assertEqual(exe.call_count, 2)
            from zipfile import ZipFile
            with ZipFile(folder/'ok-sp-win32-Windows-full-v0.0.40.zip') as bundle:
                self.assertFalse({'ok-sp/ok-sp.cmd', 'ok-sp/ok-sp-updater.cmd'} & set(bundle.namelist()))
            self.assertEqual(len((folder/'SHA256SUMS.txt').read_text(encoding='ascii').splitlines()), 4)
            self.assertTrue(self.verify.inspect_release(folder, fix.version, 'stable', source=fix.source_tree(),
                                                        exe_manifest=False).ok)
        bad = self.fixture('bad', version='v0.0.40')
        bad.app['current_version'] = 'v0.0.39'
        folder = bad.write_release(sums=False)
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', bad.manifest_digest), \
                patch.object(self.verify, 'verify_admin_launcher'), \
                self.assertRaisesRegex(ValueError, '版本一致'):
            self.verify.check(folder, bad.version, 'stable', source=bad.source_tree())
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                patch.dict('os.environ', {'RELEASE_CHANNEL': 'stable'}), \
                self.assertRaisesRegex(ValueError, '稳定通道'):
            self.verify.check(self.fixture('b', version='v0.0.40-beta.1').write_release(), 'v0.0.40-beta.1',
                              source=fix.source_tree())
        with patch.object(self.verify, 'source_tree') as tree, self.assertRaisesRegex(ValueError, '稳定通道'):
            self.verify.check(self.root/'unused', 'v0.0.40-beta.1', 'stable')
        tree.assert_not_called()

    def test_command_line_exit_codes_and_summary(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        fix = self.fixture(version='v0.0.40-beta.4')
        good = fix.write_zip(self.root/'ok-sp-v0.0.40-beta.4.zip')
        bad = fix.write_zip(self.root/'ok-sp-v0.0.40-beta.3.zip')
        summary = self.root/'summary.md'
        for path, code in ((good, 0), (bad, 1)):
            out = io.StringIO()
            with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                    patch.object(self.verify, 'source_tree', return_value=fix.source_tree()), \
                    patch.object(self.verify.sys, 'platform', 'linux'), \
                    patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary)}), redirect_stdout(out):
                self.assertEqual(self.verify.main(['--portable', str(path), '--version', fix.version]), code)
            self.assertIn('本地便携测试包 v0.0.40-beta.4', out.getvalue())
        self.assertIn('结果：失败', summary.read_text(encoding='utf8'))
        with patch.object(self.verify, 'source_tree', side_effect=RuntimeError('无法读取源码提交 x')), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(self.verify.main(['--portable', str(good), '--version', fix.version]), 2)

    def test_preflight_on_this_checkout_and_on_bad_sources(self):
        import shutil
        from src.config import VERSION
        report = self.verify.preflight(ROOT, VERSION, self.verify.channel_of(VERSION))
        self.assertTrue(report.ok, report.text())
        fix = self.fixture(version='v0.0.40')
        repo = self.root/'repo'
        for path, data in fix.source.items():
            (repo/path).parent.mkdir(parents=True, exist_ok=True)
            (repo/path).write_bytes(data)
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest):
            self.assertTrue(self.verify.preflight(repo, 'v0.0.40', 'stable').ok)
            self.assertOnlyFails(self.verify.preflight(repo, 'v0.0.41', 'stable'), '源码版本', 'VERSION 为 v0.0.40')
            self.assertOnlyFails(self.verify.preflight(repo, 'v0.0.40', 'beta'), '发布通道')
            (repo/'assets/templates'/fix.A).write_bytes(b'changed')
            (repo/'assets/templates/sp_auto_old_1920x1080_3_3.png').write_bytes(b'old')
            self.assertOnlyFails(self.verify.preflight(repo, 'v0.0.40', 'stable'), '通用模板',
                                 '多 sp_auto_old_1920x1080_3_3.png', '内容与审核版本不符 ' + fix.A)
        shutil.rmtree(repo/'assets/chars')
        self.assertFails(self.verify.preflight(repo, 'v0.0.40', 'stable'), '旅馆角色图', '缺少')
        (repo/'src/config.py').write_text("VERSION = 'v0.0.40'\nC = {'version': VERSION, 'mcp': {'enabled': True}}\n",
                                          encoding='utf8')
        self.assertFails(self.verify.preflight(repo, 'v0.0.40', 'stable'), 'MCP 关闭')


class ReleaseCheckHardeningTests(TestCase):
    """#150 独立审查后补的反例：路径别名、包根与解释器目录、损坏包、包名写法和清单细节。"""
    setUp = ReleaseCheckTests.setUp
    _created_paths_are_windows_safe = ReleaseCheckTests._created_paths_are_windows_safe
    fixture = ReleaseCheckTests.fixture
    release = ReleaseCheckTests.release
    portable = ReleaseCheckTests.portable
    assertFails = ReleaseCheckTests.assertFails
    assertOnlyFails = ReleaseCheckTests.assertOnlyFails
    _reinspect = ReleaseCheckTests._reinspect

    def raw(self, fix, entries, name='raw'):
        """写出测试包后直接追加 ZIP 条目：None 为目录条目，('link', 目标) 为符号链接。

        条目名原样写入：Windows 上 ZipInfo 会把反斜杠换成 / 并在 NUL 处截断，这里写完再改回原名。
        """
        import stat
        from zipfile import ZipFile, ZipInfo
        path = fix.write_zip(self.root/f'{name}-{fix.version}.zip')
        with ZipFile(path, 'a') as bundle:
            for entry, data in entries.items():
                info = ZipInfo(entry)
                info.filename = entry
                if isinstance(data, tuple):
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    data = data[1]
                bundle.writestr(info, b'' if data is None else data)
        raw = path.read_bytes()
        for entry in entries:
            self.assertIn(entry.encode(), raw)
        return path

    def test_realistic_interpreter_files_pass(self):
        self.assertTrue(self.release(self.fixture()).ok)

    def test_private_files_outside_working_are_rejected(self):
        base = 'data/apps/ok-sp/'
        cases = ['configs/settings.json', 'screenshot.png', 'daily-pending-coffee.json', 'logs/run.txt', 'signing.pfx',
                 'recordings/a.ts', '.update/state.json', 'update-settings.json', 'python/shot.png',
                 'python/configs/user.json', 'python/.env.local', 'python/backup.zip',
                 'python/Lib/site-packages/x/daily-pending.json', 'python/Lib/site-packages/x/run.log',
                 'python/Lib/site-packages/x/server.key', 'python/Lib/site-packages/x/.env', 'python/Lib/x/clip.mp4']
        for i, rel in enumerate(cases):
            with self.subTest(rel=rel):
                fix = self.fixture(f'case{i}')
                fix.add(base + rel, b'uid=1', tracked=False)
                report = self.release(fix)
                self.assertFalse(report.ok, report.text())
                self.assertIn(rel.rsplit('/', 1)[-1], report.text())
        for rel, reason in [('python/Lib/site-packages/x/daily-pending.json', '待核验'),
                            ('python/Lib/site-packages/x/run.log', '日志'), ('python/Lib/site-packages/x/server.key', '凭据'),
                            ('python/.env.local', '凭据'), ('configs/settings.json', '个人配置'),
                            ('python/shot.png', '截图'), ('screenshot.jpg', '截图'), ('python/backup.zip', '压缩包')]:
            self.assertIn(reason, self.verify.private_reason('ok-sp/' + base + rel) or '', rel)

    def test_path_aliases_and_symlinks_cannot_bypass_source_check(self):
        top = 'ok-sp/data/apps/ok-sp/'
        cases = {'Working/src/config.py': b'x', 'WORKING/uid-notes.txt': b'x', 'working./src/config.py': b'x',
                 'working /src/config.py': b'x', './working/src/config.py': b'x', 'working//src/config.py': b'x',
                 'working/src\\config.py': b'x', 'working/main.py:evil': b'x', 'working/con.txt': b'x',
                 'working/Main.py': b'x', 'Working/': None,
                 'python/link.dll': ('link', b'../../../../evil'), 'working/docs/link.md': ('link', b'/etc/passwd')}
        reasons = {'working./src/config.py': '以点或空格结尾', 'working /src/config.py': '以点或空格结尾',
                   './working/src/config.py': '. 或 ..', 'working//src/config.py': '. 或 ..',
                   'working/src\\config.py': '反斜杠', 'working/main.py:evil': '不允许的字符',
                   'working/con.txt': '保留名', 'working/Main.py': '大小写', 'python/link.dll': '符号链接',
                   'Working/src/config.py': '未知位置'}
        for i, (rel, data) in enumerate(cases.items()):
            with self.subTest(rel=rel):
                report = self.portable(self.fixture(f'a{i}'), self.raw(self.fixture(f'a{i}'), {top + rel: data}, f'a{i}'))
                self.assertFails(report, '包结构', reasons.get(rel, ''))
        fix = self.fixture('abs')
        self.assertFails(self.portable(fix, self.raw(fix, {'/abs.txt': b'x'}, 'abs')), '包结构', '绝对路径')
        fix = self.fixture('pyroot')
        self.assertFails(self.portable(fix, self.raw(fix, {top + 'python/notes.txt': b'x'}, 'pyroot')),
                             '包结构', '未知位置的条目 ' + top + 'python/notes.txt')
        for i, entry in enumerate(['elsewhere/', 'C:/evil/', 'ok-sp/extra/', 'ok-sp/data/other/x.txt']):
            with self.subTest(entry=entry):
                fix = self.fixture(f'o{i}')
                self.assertFails(self.portable(fix, self.raw(fix, {entry: None if entry.endswith('/') else b'x'}, f'o{i}')),
                                 '包结构')
        fix = self.fixture('privdir')
        self.assertOnlyFails(self.portable(fix, self.raw(fix, {top + 'working/configs/': None}, 'privdir')),
                             '拒绝个人数据', 'working/configs/')
        fix = self.fixture('dirs')
        ok = self.raw(fix, {'ok-sp/': None, 'ok-sp/data/': None, top: None, top + 'working/': None,
                            top + 'working/src/': None, top + 'python/Lib/': None}, 'dirs')
        self.assertTrue(self.portable(fix, ok).ok, self.portable(fix, ok).text())

    def test_raw_backslash_and_nul_are_reported_the_same_way_on_windows(self):
        """Windows 的 zipfile 读取时把反斜杠换成 /、在 NUL 处截断；必须按条目原名判断，结果与 Linux 一致。"""
        top = 'ok-sp/data/apps/ok-sp/'
        for i, (rel, reason) in enumerate([('working/src\\config.py', '反斜杠'),
                                           ('working/main.py\x00.txt', '不允许的字符'),
                                           ('python\\..\\..\\evil.dll', '反斜杠')]):
            fix = self.fixture(f'w{i}')
            path = self.raw(fix, {top + rel: b'x'}, f'w{i}')
            for sep in ('/', '\\'):
                with self.subTest(rel=rel, sep=sep), patch('os.sep', sep):
                    report = self.portable(fix, path)
                    self.assertFails(report, '包结构', reason, rel.split('\x00')[0].replace('\\', '/').rsplit('/', 1)[-1])

    def test_extracted_directory_reports_files_beside_the_package(self):
        from zipfile import ZipFile
        fix = self.fixture(version='v0.0.40-beta.4')
        target = self.root/'ok-sp-v0.0.40-beta.4'
        with ZipFile(fix.write_zip(self.root/'pkg.zip')) as bundle:
            bundle.extractall(target)
        (target/'configs').mkdir()
        (target/'configs/settings.json').write_bytes(b'{}')
        (target/'screenshot.png').write_bytes(b'x')
        (target/'ok-sp.log').write_bytes(b'x')
        report = self.portable(fix, target)
        self.assertOnlyFails(report, '包结构', 'configs/', 'screenshot.png', 'ok-sp.log')
        self.assertEqual((target/'configs/settings.json').read_bytes(), b'{}')

    def test_symlink_inside_extracted_directory_is_reported(self):
        import os
        from zipfile import ZipFile
        fix = self.fixture()
        target = self.root/'pkg'
        with ZipFile(fix.write_zip(self.root/'pkg.zip')) as bundle:
            bundle.extractall(target)
        link = target/'ok-sp/data/apps/ok-sp/working/docs/link.md'
        try:
            os.symlink(target/'ok-sp/data/apps/ok-sp/working/main.py', link)
        except (OSError, NotImplementedError):
            self.skipTest('当前系统不允许创建符号链接')
        try:
            self.assertFails(self.portable(fix, target), '包结构', '符号链接')
        finally:
            link.unlink()

    def test_corrupt_packages_are_reported_not_crashed(self):
        import io, json
        from contextlib import redirect_stdout, redirect_stderr
        from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
        fix = self.fixture()
        path = fix.write_zip(self.root/'good.zip')
        out = io.BytesIO()
        with ZipFile(path) as src, ZipFile(out, 'w', ZIP_DEFLATED) as dst:
            for info in src.infolist():
                dst.writestr(info.filename, src.read(info.filename))
            victim = [i for i in dst.infolist() if i.filename.endswith('working/main.py')][0]
            offset = victim.header_offset + 30 + len(victim.filename.encode())
        data = bytearray(out.getvalue())
        data[offset:offset + 2] = b'\xff\xff'
        broken = self.root/'broken.zip'
        broken.write_bytes(bytes(data))
        report = self.portable(fix, broken)
        self.assertFalse(report.ok)
        self.assertIn('拒绝个人数据', [row[0] for row in report.rows], report.text())
        self.assertIn('main.py', report.text())
        # zipfile 写入时会清掉加密标志，直接改本地头和中央目录里的标志位。
        data = bytearray(path.read_bytes())
        with ZipFile(path) as src:
            victim = [i for i in src.infolist() if i.filename.endswith('working/main.py')][0]
        data[victim.header_offset + 6] |= 1
        central = data.index(b'PK\x01\x02')
        while data[central + 46:central + 46 + len(victim.filename)] != victim.filename.encode():
            central = data.index(b'PK\x01\x02', central + 4)
        data[central + 8] |= 1
        encrypted = self.root/'encrypted.zip'
        encrypted.write_bytes(bytes(data))
        with ZipFile(encrypted) as check, self.assertRaises(RuntimeError):
            check.read(victim.filename)
        report = self.portable(fix, encrypted)
        self.assertFails(report, '包结构', '无法读取', 'main.py')
        notzip = self.root/'ok-sp-v0.0.40.zip'
        notzip.write_bytes(b'not a zip')
        self.assertFalse(self.portable(fix, notzip).ok)
        with patch.object(self.verify, 'source_tree', return_value=fix.source_tree()), \
                patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for target in (broken, encrypted, notzip):
                self.assertEqual(self.verify.main(['--portable', str(target), '--version', 'v0.0.40']), 1)
        folder = self.fixture('idx').write_release()
        index = folder/'ok-sp-win32-Windows-update.json'
        good = json.loads(index.read_text(encoding='utf8'))
        for i, value in enumerate([[], dict(good, full=[]), dict(good, full=None), 'text']):
            with self.subTest(index=value if i else 'list'):
                index.write_text(json.dumps(value), encoding='utf8')
                fixture = PackageFixture(folder, version='v0.0.40')
                self.assertFails(self._reinspect(fixture), '更新索引与 ZIP', '不是 JSON 对象')
        for key, value in (('update', None), ('update', {'sources': None}), ('files', [])):
            with self.subTest(meta=key):
                fix = self.fixture(f'meta-{key}-{value is None}')
                fix.meta[key] = value
                if key == 'files':
                    class Listed(PackageFixture):
                        def managed(self, files):
                            return []
                    fix = Listed(self.root/'listed')
                report = self.release(fix)
                self.assertFalse(report.ok)
        report = self.verify.Report('x')
        report.run('读取', lambda: (_ for _ in ()).throw(OSError('设备未就绪')))
        report.run('后续', lambda: '仍会执行')
        self.assertEqual([row[1] for row in report.rows], ['失败', '通过'])
        self.assertIn('设备未就绪', report.rows[0][2])

    def test_committed_raw_assets_are_rejected_by_content_and_extension(self):
        working = 'data/apps/ok-sp/working/'
        png = b'\x89PNG\r\n\x1a\n data'
        for i, (rel, data) in enumerate([('docs/frame.dat', png), ('docs/note.txt', b'\xff\xd8\xff\xe0jpeg'),
                                         ('docs/clip.bin', b'\0\0\0\x18ftypmp42'), ('docs/raw.zip', b'PK\x03\x04'),
                                         ('docs/frame.heic', b'x'), ('docs/x.jfif', b'x'), ('docs/run.log.1', b'x'),
                                         ('docs/clip.ts', b'x'), ('k.ppk', b'x'), ('docs/archive.7z', b'x')]):
            with self.subTest(rel=rel):
                fix = self.fixture(f'r{i}')
                fix.add(working + rel, data)
                self.assertOnlyFails(self.release(fix), '拒绝个人数据', rel.rsplit('/', 1)[-1])

    def test_managed_record_needs_size_and_digest(self):
        class NoSize(PackageFixture):
            def managed(self, files):
                out = super().managed(files)
                out['working/main.py'].pop('size')
                out['python/pythonw.exe'] = 'not a record'
                return out
        self.assertOnlyFails(self.release(NoSize(self.root/'nosize')), '受管文件清单', 'working/main.py',
                             'python/pythonw.exe')

    def test_launcher_update_method_must_be_known(self):
        for i, method in enumerate(['auto_update_pre_release', 'NIGHTLY', 3]):
            with self.subTest(method=method):
                fix = self.fixture(f'm{i}')
                fix.app['update_method'] = method
                self.assertOnlyFails(self.release(fix), '版本一致', 'update_method')
        fix = self.fixture('beta', version='v0.0.40-beta.1')
        fix.app['update_method'] = 'AUTO_UPDATE_PRE_RELEASE'
        self.assertTrue(self.release(fix).ok)

    def test_ci_check_default_channel_follows_version_like_the_docs(self):
        fix = self.fixture(version='v0.0.40-beta.1')
        folder = fix.write_release(sums=False)
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                patch.object(self.verify, 'verify_admin_launcher'), patch.dict('os.environ', {'RELEASE_CHANNEL': ''}):
            self.assertTrue(self.verify.check(folder, fix.version, source=fix.source_tree()).ok)

    def test_portable_mode_honours_selected_or_environment_channel(self):
        import io
        from contextlib import redirect_stdout
        fix = self.fixture(version='v0.0.40-beta.1')
        path = fix.write_zip(self.root/'ok-sp-v0.0.40-beta.1.zip')

        def run(args, env):
            out = io.StringIO()
            with patch.object(self.verify, 'source_tree', return_value=fix.source_tree()), \
                    patch.object(self.verify, 'TEMPLATE_MANIFEST', fix.manifest_digest), \
                    patch.object(self.verify.sys, 'platform', 'linux'), \
                    patch.dict('os.environ', {'RELEASE_CHANNEL': env, 'GITHUB_STEP_SUMMARY': ''}), redirect_stdout(out):
                return self.verify.main(['--portable', str(path), '--version', fix.version, *args]), out.getvalue()
        code, text = run(['--channel', 'stable'], '')
        self.assertEqual(code, 1)
        self.assertIn('[失败] 发布通道：测试版 v0.0.40-beta.1 不能进入稳定通道', text)
        code, text = run([], 'stable')
        self.assertEqual(code, 1)
        self.assertIn('不能进入稳定通道', text)
        self.assertEqual(run([], '')[0], 0)
        self.assertEqual(run(['--channel', 'beta'], '')[0], 0)
        fix2 = self.fixture('stable', version='v0.0.40')
        with patch.object(self.verify, 'TEMPLATE_MANIFEST', fix2.manifest_digest):
            report = self.verify.inspect_portable(fix2.write_zip(self.root/'ok-sp-v0.0.40.zip'), 'v0.0.40', 'beta',
                                                  source=fix2.source_tree(), exe_manifest=False)
        self.assertOnlyFails(report, '发布通道', '不能按测试通道发布')
        # --preflight 与 --check-only 同样使用所选通道。
        out = io.StringIO()
        with redirect_stdout(out), patch.dict('os.environ', {'RELEASE_CHANNEL': '', 'GITHUB_STEP_SUMMARY': ''}):
            self.assertEqual(self.verify.main(['--preflight', '--version', 'v0.0.40-beta.1', '--channel', 'stable']), 1)
        self.assertIn('不能进入稳定通道', out.getvalue())
        folder = self.fixture('rel', version='v0.0.40-beta.1').write_release()
        out = io.StringIO()
        with redirect_stdout(out), patch.object(self.verify, 'source_tree', return_value=fix.source_tree()), \
                patch.dict('os.environ', {'RELEASE_CHANNEL': '', 'GITHUB_STEP_SUMMARY': ''}):
            self.assertEqual(self.verify.main(['--check-only', str(folder), '--version', 'v0.0.40-beta.1',
                                               '--channel', 'stable']), 1)
        self.assertIn('不能进入稳定通道', out.getvalue())

    def test_build_portable_prints_chinese_summary_on_a_legacy_console(self):
        import io, sys
        sys.path.insert(0, str(ROOT/'tools'))
        self.addCleanup(sys.path.remove, str(ROOT/'tools'))
        import build_portable
        console = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
        report = self.verify.Report('正式发布目录 v0.0.33（stable）')
        with patch.object(build_portable.sys, 'platform', 'win32'), patch.object(build_portable.shutil, 'which',
                                                                                return_value='npx'), \
                patch.object(build_portable.subprocess, 'run'), patch.object(build_portable, 'check', return_value=report), \
                patch.object(sys, 'stdout', console):
            build_portable.build()
            console.flush()
        self.assertIn('正式发布目录'.encode('utf8'), console.buffer.getvalue())
