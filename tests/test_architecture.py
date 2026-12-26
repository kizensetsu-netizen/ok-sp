"""只解析源码，不导入游戏、Qt 或 OK。依赖边界见 docs/architecture.md。"""
import ast
import builtins
from collections import deque
from importlib.util import resolve_name
from pathlib import Path
import symtable
import unittest


ROOT = Path(__file__).resolve().parents[1]
FLOW = 'src.daily_flow'
MODULES = FLOW + '.modules'
# modules 既有玩法，也有多个玩法共享的识别和执行组件。这里只允许后者互相引用。
SHARED = {'combat', 'fight_icon', 'finisher', 'qte', 'marker_walk', 'marker_vision'}
CORE = {FLOW + '.' + name for name in (
    'actions', 'contracts', 'frame_gate', 'journal', 'journal_parse', 'ocr', 'template_match',
    'turn_rate', 'orchestrator',
)} | {MODULES + '.' + name for name in SHARED}
PAGES = ('src.look', 'src.preview', 'src.workshop_page', 'src.axis_page', 'src.gacha.page', 'src.route_editor_page')
DATA = ('src.workshop', 'src.workshop_cloud', 'src.workshop_axis', 'src.task_registry')
FLOW_AND_READERS = (FLOW, 'src.estate_reader')


def imports(tree, package):
    """包括函数内导入。from 包 import 模块 和 from 模块 import 成员均保留完整路径。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                yield node.lineno, item.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name('.' * node.level + (node.module or ''), package)
            for item in node.names:
                yield node.lineno, base + '.' + item.name


def under(name, *roots):
    return any(name == root or name.startswith(root + '.') for root in roots)


# 按职责而非包名分组：record_ui 是识别器，importer 是运行时适配器，不是 Qt 页面。
PAGES += ('src.overview', 'src.daily_resume_dialog', 'src.daily_preset_dialog',
          'src.gacha.board', 'src.gacha.paint', 'src.gacha.poster', 'src.log_overlay', 'src.task_settings')
DATA += ('src.gacha.names', 'src.gacha.sheets', 'src.gacha.records', 'src.gacha.stats')
GACHA_READER = 'src.gacha.record_ui'
GACHA_RUNTIME = 'src.gacha.importer'
FLOW_AND_READERS += (GACHA_READER,)
DRIVERS = ('src.estate_input', 'src.estate_live', FLOW + '.key_runtime', 'pyautogui', 'pynput')
GATEWAYS = ('src.start_queue', 'src.windows', 'src.child_session_runtime')

# 页面只持有任务入口和返回值类型，不在 UI 内执行识图、翻页或键鼠逻辑。
PAGE_HANDOFF = {('src.gacha.page', GACHA_RUNTIME + '.run'), ('src.gacha.page', GACHA_RUNTIME + '.Result')}
# 每个既有导入只放行一次。新调用方、其他符号及间接路径均不继承；旧引用消失要去掉记录。
LEGACY = set()


def check_edge(source, target):
    if under(source, *FLOW_AND_READERS):
        if under(target, 'src.tasks', *PAGES, 'PySide6', 'ok.ui'):
            return '流程层不导入任务入口或桌面界面，请由入口传入数据或回调'
        if source in CORE and under(target, MODULES):
            if not any(under(target, MODULES + '.' + name) for name in SHARED):
                return '公共能力不导入玩法，请在玩法侧组装识别器或策略'
        if source.startswith(MODULES + '.hotel') and under(target, MODULES + '.exploration'):
            return '旅馆没有小地图，寻路应独立于大世界探索'
    if under(source, *PAGES, GACHA_READER) and under(target, *DRIVERS):
        return '页面或只读识别器不引用游戏输入驱动，请通过任务入口运行'
    if under(source, *PAGES, *FLOW_AND_READERS) and under(target, GACHA_RUNTIME):
        return '不反向依赖抽卡执行适配器；页面只使用登记的交接入口'
    if under(source, *DATA) and under(target, *PAGES, 'PySide6', 'ok.ui', 'src.tasks',
                                     *DRIVERS, *GATEWAYS, GACHA_RUNTIME):
        return '数据、传输和登记不依赖页面、任务或游戏运行时'
    if source == GACHA_RUNTIME and under(target, *PAGES, 'PySide6', 'ok.ui', 'src.tasks'):
        return '抽卡执行适配器不依赖页面或任务类'


def module_edges(relative, code):
    parts = relative.with_suffix('').parts
    package = '.'.join(parts[:-1])
    source = package if parts[-1] == '__init__' else '.'.join(parts)
    file = relative.as_posix()
    return source, (file, tuple(imports(ast.parse(code, filename=file), package)))


def owner(name):
    return under(name, *FLOW_AND_READERS, *PAGES, *DATA, GACHA_RUNTIME)


def dependency_errors(graph, legacy=()):
    """每个受检来源单独查最短静态导入链。只追踪仓库模块，不运行源码。"""
    errors, used = [], set()
    for origin in sorted(name for name in graph if owner(name)):
        queue, seen = deque([(origin, ())]), {origin}
        while queue:
            source, trail = queue.popleft()
            file, edges = graph[source]
            for line, target in edges:
                chain = (*trail, f'{file}:{line} [{target}]')
                reason = check_edge(origin, target)
                if reason:
                    edge = (source, target)
                    if not trail and edge in PAGE_HANDOFF:
                        continue
                    if not trail and edge in legacy and edge not in used:
                        used.add(edge)
                        continue
                    errors.append(' -> '.join(chain) + '  ' + reason)
                    continue

                # from 包 import 子模块 优先找子模块；from 模块 import 符号 回到定义模块。
                module = target
                while module and module not in graph:
                    module = module.rpartition('.')[0]
                if not module or module in seen:
                    continue
                # 已分类层有自己的起点与边界，正常任务/平台交接不当成页面直接操作。
                if owner(module) or under(module, 'src.tasks', *GATEWAYS, *DRIVERS):
                    continue
                seen.add(module)
                queue.append((module, chain))
    for source, target in sorted(set(legacy) - used):
        errors.append(f'历史依赖已消失，请移除对应记录：{source} -> {target}')
    return errors


class ArchitectureTests(unittest.TestCase):
    def test_global_names_are_defined(self):
        for path in (ROOT / 'src').rglob('*.py'):
            module = symtable.symtable(path.read_text(encoding='utf-8-sig'), str(path), 'exec')
            defined = set(vars(builtins)) | {'__file__'}
            defined.update(s.get_name() for s in module.get_symbols() if s.is_local() or s.is_imported())
            scopes = [module]
            for scope in scopes:
                scopes.extend(scope.get_children())
                used = {s.get_name() for s in scope.get_symbols() if s.is_global() and s.is_referenced()}
                if missing := used - defined:
                    self.fail(f'{path.relative_to(ROOT)}:{scope.get_lineno()} {scope.get_name()} 未定义 {sorted(missing)}')

    def test_dependency_direction(self):
        graph = dict(module_edges(path.relative_to(ROOT), path.read_bytes())
                     for path in sorted((ROOT / 'src').rglob('*.py')))
        errors = dependency_errors(graph, LEGACY)
        if errors:
            self.fail('请核对 docs/architecture.md\n' + '\n'.join(errors))

    def test_combat_has_no_mode_switch(self):
        path = ROOT / 'src/daily_flow/modules/combat.py'
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        functions = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}
        args = functions['run_combat'].args
        names = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs}
        self.assertNotIn('hotel', names, '旅馆专属判断由 RoomPlayer 提供，不恢复 hotel 开关')
        self.assertNotIn('training', names, '历练自己决定何时等候战斗恢复，不恢复 training 开关')

    def test_relative_and_local_imports(self):
        code = ('import sys, src.daily_flow.modules.hotel_walk as walk\n'
                'def f():\n'
                '    from . import hotel_door as door\n'
                '    from ..modules.vine import Player\n'
                '    from src import tasks\n')
        found = [(line, target) for line, target in imports(ast.parse(code), MODULES)
                 if check_edge(MODULES + '.combat', target)]
        self.assertEqual(found, [(1, MODULES + '.hotel_walk'), (3, MODULES + '.hotel_door'),
                                 (4, MODULES + '.vine.Player'), (5, 'src.tasks')])

    def test_boundaries_and_exceptions(self):
        for source, target in [
            ('hotel_walk', MODULES + '.exploration.locate.Fix'),
            ('marker_walk', MODULES + '.hotel_walk'),
            ('combat', MODULES + '.training_run'),
            ('combat', MODULES + '.training_combat_nav'),
            ('estate', 'src.tasks.EstateTask.GameEstateTask'),
            ('estate', 'src.tasks.EstateTask.read_estate'),
            ('estate_assist', 'src.tasks.EstateTask.read_estate'),
        ]:
            self.assertTrue(check_edge(MODULES + '.' + source, target), target)
        self.assertTrue(check_edge('src.estate_reader', 'src.tasks.EstateTask.read_estate'))
        self.assertIsNone(check_edge(MODULES + '.estate', 'src.estate_reader.read_estate'))
        self.assertTrue(check_edge('src.look.desk', 'src.estate_live.LiveInput'))
        self.assertTrue(check_edge('src.workshop_cloud', 'src.workshop_page'))
        self.assertTrue(check_edge('src.task_registry', 'src.tasks.HotelTask'))
        self.assertTrue(check_edge(FLOW + '.actions', 'PySide6.QtWidgets'))
        self.assertIsNone(check_edge(MODULES + '.hotel_fight', MODULES + '.combat.Player'))
        self.assertIsNone(check_edge(MODULES + '.marker_walk', MODULES + '.marker_vision.QUEST'))
        self.assertIsNone(check_edge(MODULES + '.hotel_walk', FLOW + '.turn_rate'))
        self.assertIsNone(check_edge('src.workshop_page', 'src.workshop_cloud.Client'))

    def test_page_dialog_and_gacha_boundaries(self):
        for source in ('src.overview', 'src.daily_resume_dialog', 'src.daily_preset_dialog',
                       'src.gacha.page', 'src.gacha.board', 'src.gacha.paint', 'src.gacha.poster'):
            with self.subTest(source=source):
                self.assertTrue(check_edge(source, FLOW + '.key_runtime.send'))
                self.assertTrue(check_edge(FLOW + '.probe', source + '.Widget'))
        for source in ('src.gacha.records', 'src.gacha.sheets', 'src.gacha.names', 'src.gacha.stats'):
            self.assertTrue(check_edge(source, 'src.gacha.board.Hero'), source)
            self.assertTrue(check_edge(source, GACHA_RUNTIME + '.run'), source)
        self.assertIsNone(check_edge(GACHA_RUNTIME, GACHA_READER + '.read'))
        self.assertTrue(check_edge(GACHA_READER, 'src.estate_live.LiveInput'))
        self.assertTrue(check_edge(GACHA_RUNTIME, 'src.overview.Overview'))

    def test_package_reexport_and_local_relative_import_report_complete_chain(self):
        cases = {
            'src/overview.py': 'from .bridge import shared',
            'src/bridge/__init__.py': 'from .helper import shared',
            'src/bridge/helper.py': 'from . import shared\ndef shared():\n    from .. import estate_live',
        }
        graph = dict(module_edges(Path(file), code) for file, code in cases.items())
        error, = dependency_errors(graph)
        self.assertIn('src/overview.py:1 [src.bridge.shared] -> '
                      'src/bridge/__init__.py:1 [src.bridge.helper.shared] -> '
                      'src/bridge/helper.py:3 [src.estate_live]', error)

    def test_history_is_an_exact_direct_import_not_a_directory_exception(self):
        old = FLOW + '.daily_presets', 'src.task_settings.ADVANCED'
        origin = 'src/daily_flow/daily_presets.py'
        graph = dict([module_edges(Path(origin),
                                   'from src.task_settings import ADVANCED, install\n'
                                   'from src import bridge\nfrom src.task_settings import ADVANCED'),
                      module_edges(Path('src/bridge.py'), 'from .task_settings import ADVANCED')])
        errors = dependency_errors(graph, {old})
        self.assertEqual([line.split('  ')[0] for line in errors], [
            origin + ':1 [src.task_settings.install]', origin + ':3 [src.task_settings.ADVANCED]',
            origin + ':2 [src.bridge] -> src/bridge.py:1 [src.task_settings.ADVANCED]'])
        self.assertIn('历史依赖已消失', dependency_errors({}, {old})[0])

    def test_removed_references_cannot_reintroduce_page_or_runtime_dependencies(self):
        for source, target in (
            (FLOW + '.daily_presets', 'src.task_settings.ADVANCED'),
            (FLOW + '.stop_outcome', GACHA_RUNTIME + '.PROGRESS'),
            (MODULES + '.hotel', 'src.log_overlay'),
            (MODULES + '.hotel', 'src.log_overlay.alert'),
        ):
            with self.subTest(source=source):
                self.assertTrue(check_edge(source, target))
                self.assertNotIn((source, target), LEGACY)

    def test_gacha_handoff_exposes_only_run_and_result(self):
        graph = dict([module_edges(Path('src/gacha/page.py'), 'from .importer import Result, run, GachaRun'),
                      module_edges(Path('src/gacha/board.py'), 'from .importer import run')])
        errors = dependency_errors(graph)
        self.assertEqual([line.split('  ')[0] for line in errors],
                         ['src/gacha/board.py:1 [src.gacha.importer.run]',
                          'src/gacha/page.py:1 [src.gacha.importer.GachaRun]'])
