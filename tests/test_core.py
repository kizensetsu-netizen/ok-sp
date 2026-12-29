import ast
import json
import os
from pathlib import Path
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.config import GAME_CLASS, GAME_EXE, GAME_TITLE_RE, build_config, config_from_env, game_window
from src.vision import recognized_text

ROOT = Path(__file__).resolve().parents[1]


class CoreTests(unittest.TestCase):
    def test_connect_only_to_unique_client_and_keep_title(self):
        game = (12, 'SilverPalace  ', GAME_EXE, GAME_EXE)
        other = [(1, 'SilverPalace  ', 'Launcher.exe', 'Launcher.exe'),
                 (2, 'SilverPalace', GAME_EXE, GAME_EXE),
                 (3, 'SilverPalace Helper', GAME_EXE, GAME_EXE)]
        def window_class(hwnd):
            return 'Launcher' if hwnd == 2 else GAME_CLASS
        self.assertEqual(game_window(other + [game], window_class), game)
        for windows in ([], other, [game, (13, *game[1:])]):
            with self.assertRaises(RuntimeError):
                game_window(windows, window_class)

    def test_target_required(self):
        for invalid in ('', 'game', '.exe', 'C:\\game.exe', 'foo/game.exe', '*.exe', 'a?.exe', 'a"b.exe'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                build_config(invalid)

    def test_manual_task_registration(self):
        config = build_config(' test.EXE ')
        self.assertEqual(config['windows']['exe'], ['test.EXE'])
        self.assertFalse(config['windows']['start_exe'])
        self.assertFalse(config['custom_tasks'])
        self.assertTrue(config['plugin'])
        self.assertFalse(build_config('test.exe', diagnostics=True)['plugin'])
        self.assertFalse(config['mcp']['enabled'])
        self.assertEqual(config['trigger_tasks'], [['src.tasks.FramePumpTask', 'FramePumpTask'],
                                                   ['src.tasks.AssistTask', 'CombatAssist'],
                                                   ['src.tasks.AssistTask', 'AxisTask'],
                                                   ['src.tasks.AssistTask', 'StoryAssist'],
                                                   ['src.tasks.AssistTask', 'TravelAssist']])
        # #142：普通手动任务按首屏顺序；独立地产入口已移除。最后一项由「抽卡总结」页启动，不在列表里。
        self.assertEqual(config['onetime_tasks'], [
            ['src.tasks.DailyUnifiedTask', 'DailyUnifiedTask'],
            ['src.tasks.CombatTask', 'CombatTask'],
            ['src.tasks.WeeklyReviewTask', 'WeeklyReviewTask'],
            ['src.tasks.TrainingTask', 'TrainingTask'],
            ['src.tasks.ActivityTask', 'CoffeeTask'],
            ['src.tasks.ActivityTask', 'CoffeeIdleTask'],
            ['src.tasks.ActivityTask', 'VineTask'],
            ['src.tasks.HotelTask', 'HotelTask'],
            ['src.tasks.BountyTask', 'BountyTask'],
            ['src.tasks.StreetHuntTask', 'StreetHuntTask'],
            ['src.tasks.GatherTask', 'GatherTask'],
            ['src.tasks.HerdTask', 'HerdTask'],
            ['src.tasks.GachaTask', 'GachaTask']])
        self.assertEqual(build_config('test.exe', diagnostics=True)['onetime_tasks'], [
            ['src.tasks.ConnectionCheckTask', 'ConnectionCheckTask'],
            ['src.tasks.PreviewTask', 'PreviewTask'], ['src.tasks.ScreenReadTask', 'ScreenReadTask'],
                          ['src.tasks.DailyReadTask', 'DailyReadTask'],
                          ['src.tasks.DailyRoundTask', 'DailyRoundTask'],
                          ['src.tasks.SignInTask', 'SignInTask'],
                          ['src.tasks.MailReadTask', 'MailReadTask'],
                          ['src.tasks.TrainingReadTask', 'TrainingReadTask'],
                          ['src.tasks.DailyInspectionTask', 'DailyInspectionTask'],
                          ['src.tasks.EstateTask', 'EstateTask']])

    def test_optional_class(self):
        self.assertNotIn('hwnd_class', build_config('test.exe')['windows'])
        self.assertEqual(build_config('test.exe', ' Example ')['windows']['hwnd_class'], 'Example')

    def test_game_title_regex_and_pattern_title(self):
        for title in ('SilverPalace', 'SilverPalace ', 'SilverPalace  '):
            self.assertTrue(GAME_TITLE_RE.match(title), title)
        self.assertFalse(GAME_TITLE_RE.match('SilverPalace Helper'))
        pattern = re.compile(r'^\s*SilverPalace\s*\Z')
        self.assertIs(build_config('test.exe', GAME_CLASS, pattern)['windows']['title'], pattern)

    def test_environment(self):
        with patch.dict(os.environ, {'OK_SP_GAME_EXE': 'test.exe', 'OK_SP_WINDOW_TITLE': '测试 1',
                                      'OK_SP_WINDOW_CLASS': 'Example'}):
            cfg = config_from_env()
        self.assertFalse({'DailyUnifiedTask', 'GameEstateTask'} & {name for _, name in cfg['onetime_tasks']})
        self.assertEqual(cfg['windows']['title'], '测试 1')
        self.assertEqual(cfg['windows']['hwnd_class'], 'Example')
        self.assertEqual(cfg['windows']['capture_method'][0], 'WGC')
        self.assertTrue(cfg['ocr']['default']['params']['use_openvino'])

    def test_no_game_templates(self):
        path = build_config('test.exe')['template_matching']['coco_feature_json']
        self.assertFalse(json.loads((ROOT / path).read_text())['annotations'])

    def test_no_input_calls_in_tasks(self):
        for file in (ROOT / 'src/tasks').glob('*.py'):
            tree = ast.parse(file.read_text(encoding='utf-8'))
            calls = {n.func.attr for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
            self.assertFalse(calls & {'click', 'send_key', 'swipe', 'move', 'input_text', 'scroll'})

    def test_shared_runtime_does_not_import_from_gameplay(self):
        moves = {
            'src.daily_flow.estate_runner': {'FrameGate'},
            'src.daily_flow.modules.coffee_reward': {'_read', 'claim_allowed'},
            'src.daily_flow.activities': {'check_key_runtime', 'hold_keys'},
        }
        for file in (ROOT / 'src').rglob('*.py'):
            for node in ast.walk(ast.parse(file.read_text(encoding='utf-8'))):
                if isinstance(node, ast.ImportFrom) and node.module in moves:
                    stale = {alias.name for alias in node.names} & moves[node.module]
                    self.assertFalse(stale, f'{file}:{node.lineno}: {stale}')

    def test_empty_ocr(self):
        self.assertEqual(recognized_text(None), [])
        self.assertEqual(recognized_text([]), [])

    def test_ocr_text(self):
        boxes = [SimpleNamespace(name=' 任务 '), SimpleNamespace(name=''), object(), SimpleNamespace(name='12')]
        self.assertEqual(recognized_text(boxes), ['任务', '12'])


if __name__ == '__main__':
    unittest.main()
