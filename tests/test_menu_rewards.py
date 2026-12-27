"""只用合成画面和模拟游戏，操作仍经过日常的复读、记录和核验。"""
import ast
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from src.daily_flow.actions import ActionGateway, WindowLeaseManager
from src.daily_flow.contracts import ActionPlan, ModuleStatus
from src.daily_flow.failure import known_cause
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import pc_ui
from src.daily_flow.modules.menu_rewards import ACHIEVEMENT, REPUTATION, SECOND, AchievementModule, ReputationModule
from src.daily_flow.modules.pc_ui import page
from src.daily_flow.modules.reward_ui import CLOSE, ESC, HOME, MENU, OVERLAY, PC, NativeReader, Profile, Snapshot, Target
from src.daily_flow.report import display_reason
from src.daily_flow.window_retry import INTERRUPTIONS, hard_stop
from src.log_overlay import translate

WORLD = page(HOME)
FIRST = page(MENU, (Target('rep_entry', (960, 210)), Target('menu_arrow', (1680, 518))), (38,))
OTHER = page(SECOND, (Target('menu_back', (240, 516)), Target('achievement_entry', (1467, 453))))
GOT = Snapshot(OVERLAY, (Target(CLOSE, (960, 910)),))
READY = page(ACHIEVEMENT, (Target('achievement_claim', (1520, 990)),), ('ready',))
GONE = page(ACHIEVEMENT, payload=('gone',))


def level(selected=38, ready=False, lower=None):
    targets = [Target('rep_claim', (1540, 990))] if ready else []
    if lower:
        targets.append(Target('rep_level', (1798, 698)))
    return page(REPUTATION, tuple(targets), ('ready' if ready else 'done', 38, selected, lower))


class MenuRun(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.root = ActionJournal(root/'daily-pending.json', root/'estate.txt')
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)

    def play(self, module, *screens, keep=False, late=0, stop=''):
        self.sent, records = [], []
        journal = self.journal = self.root.for_module(module.mode)
        task = SimpleNamespace(info_set=lambda *_: None, sleep=lambda _: None)
        screens = iter(screens)
        current = next(screens)

        def read():
            nonlocal late
            if stop and self.sent and self.sent[-1].endswith('_claim'):
                raise hard_stop(stop)
            if late and self.sent and self.sent[-1] == CLOSE:
                late -= 1
                return GOT
            return current

        def send(key, targets):
            nonlocal current
            if key != ESC:
                record = json.loads(journal.path.read_text(encoding='utf8'))
                records.append(CLOSE if record.get('overlay_close_attempted') else record['target_key'])
            self.sent.append(key)
            current = next(screens, current)

        with WindowLeaseManager().acquire() as lease:
            result = module(Profile(execution_scope=PC)).execute(
                task, lease, ActionGateway(task, journal), SimpleNamespace(send=send), read, keep_menu=keep)
        self.assertEqual(records, [key for key in self.sent if key != ESC])
        return result

    def test_nothing_and_menu_handover(self):
        rep = self.play(ReputationModule, WORLD, FIRST, level(), FIRST, keep=True)
        self.assertEqual(self.sent, [ESC, 'rep_entry', ESC])
        self.assertTrue(rep.returned_menu)
        ach = self.play(AchievementModule, FIRST, OTHER, GONE, OTHER, FIRST, WORLD)
        self.assertEqual(self.sent, ['menu_arrow', 'achievement_entry', ESC, 'menu_back', ESC])
        self.assertTrue(ach.returned_home)
        for result in (rep, ach):
            self.assertEqual(result.status, ModuleStatus.SKIPPED_NO_WORK)
            self.assertIn('没有可领的'+result.title, display_reason(result))
            self.assertEqual(result.verified_actions, 0)
            self.assertIsNotNone(known_cause(result.note.split('，')[0]))
        self.assertFalse(self.root.scoped_records())

    def test_one_and_three_levels_and_limit(self):
        for count in (1, 3, 11):
            with self.subTest(count=count):
                screens, keys = [OTHER, FIRST], ['menu_back', 'rep_entry']
                for i in range(min(10, count)):
                    if i:
                        keys.append('rep_level')
                    keys.extend(('rep_claim', CLOSE))
                    screens.extend((level(38-i, True), GOT, level(38-i, lower=37-i if i+1 < count else None)))
                result = self.play(ReputationModule, *screens, WORLD)
                self.assertEqual(self.sent, [*keys, ESC])
                self.assertEqual(result.verified_actions, min(count, 10))
                self.assertEqual(result.status, ModuleStatus.PARTIAL if count > 10 else ModuleStatus.COMPLETED)
                self.assertFalse(self.journal.has_pending())

    def test_skip_current_and_check_lower_level(self):
        result = self.play(ReputationModule, FIRST, level(lower=36), level(36, True), GOT, level(36), WORLD)
        self.assertEqual(self.sent, ['rep_entry', 'rep_level', 'rep_claim', CLOSE, ESC])
        self.assertEqual(result.verified_actions, 1)

    def test_wrong_selection_or_higher_level_stops(self):
        result = self.play(ReputationModule, FIRST, level(lower=39))
        self.assertEqual(self.sent, ['rep_entry'])
        self.assertIsNotNone(known_cause(result.note))
        result = self.play(ReputationModule, FIRST, level(lower=36), level(37, True))
        self.assertEqual(self.sent, ['rep_entry', 'rep_level'])
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertTrue(self.journal.has_pending())

    def test_late_close_and_both_achievement_receipts(self):
        for after in (GONE, page(ACHIEVEMENT, payload=('grey',))):
            result = self.play(AchievementModule, WORLD, FIRST, OTHER, READY, GOT, after, FIRST, keep=True, late=15)
            self.assertEqual(self.sent, [ESC, 'menu_arrow', 'achievement_entry', 'achievement_claim', CLOSE, ESC])
            self.assertEqual(result.verified_actions, 1)
            self.assertTrue(result.returned_menu)
            self.assertFalse(self.journal.has_pending())

    def test_unchanged_button_is_not_claimed_again(self):
        result = self.play(AchievementModule, OTHER, READY, GOT, READY)
        self.assertEqual(self.sent, ['achievement_entry', 'achievement_claim', CLOSE])
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertIsNotNone(known_cause(result.note))
        self.assertEqual(result.verified_actions, 0)
        self.assertTrue(self.journal.has_pending())

    def test_different_level_after_close_is_not_a_receipt(self):
        result = self.play(ReputationModule, FIRST, level(ready=True), GOT, level(37))
        self.assertEqual(self.sent, ['rep_entry', 'rep_claim', CLOSE])
        self.assertEqual(result.verified_actions, 0)
        self.assertTrue(self.journal.has_pending())

    def test_button_gone_without_overlay_is_not_a_receipt(self):
        result = self.play(AchievementModule, OTHER, READY, GONE)
        self.assertEqual(self.sent, ['achievement_entry', 'achievement_claim'])
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertTrue(self.journal.has_pending())

    def test_unknown_window_is_never_closed(self):
        result = self.play(ReputationModule, FIRST, level(ready=True), Snapshot())
        self.assertEqual(self.sent, ['rep_entry', 'rep_claim'])
        self.assertIn('未确认奖励弹窗', result.note)
        self.assertTrue(self.journal.has_pending())

    def test_takeover_and_f10_leave_pending(self):
        for module, start, before in ((ReputationModule, FIRST, level(ready=True)), (AchievementModule, OTHER, READY)):
            INTERRUPTIONS.clear()
            why = '用户移动鼠标' if module is ReputationModule else '按下 F10，停止本次前台操作'
            result = self.play(module, start, before, GOT, stop=why)
            self.assertEqual(INTERRUPTIONS.hard_stop, why)
            self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
            self.assertEqual(len(self.sent), 2)
            self.assertTrue(self.journal.has_pending())

    def test_yesterday_is_still_locked(self):
        for module, name, key in ((ReputationModule, REPUTATION, 'rep_claim'),
                                  (AchievementModule, ACHIEVEMENT, 'achievement_claim')):
            journal = self.root.for_module(module.mode)
            yesterday = (datetime.now().astimezone()-timedelta(days=1)).isoformat(timespec='seconds')
            with patch('src.daily_flow.journal._now', return_value=yesterday):
                journal.begin(ActionPlan(module.mode, module.mode+'-2', name, key, '核验领取', mutating=True))
            before = journal.path.read_bytes()
            result = self.play(module, FIRST)
            self.assertEqual(self.sent, [])
            self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
            self.assertEqual(journal.path.read_bytes(), before)
            record = self.root.scoped_records()[module.mode]
            self.assertTrue(record.archivable)
            self.assertIn(module.title, record.title)
            self.assertIn(module.title, record.check_hint())


def box(text, x, y):
    return SimpleNamespace(name=text, x=x-10, y=y-10, width=20, height=20)


class MenuVision(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((1080, 1920, 3), np.uint8)
        self.frame[51:81, 108:162] = 240
        self.marks = {}
        self.words = {}
        def ocr(frame, **_):
            if frame.shape[:2] == (640, 1160):
                x, y = 760*int(frame[0, 0, 0]), 440*int(frame[0, 0, 1])
                return [box(w.name, w.x+10-x, w.y+10-y) for w in self.words.get('overview', ())
                        if x <= w.x+10 < x+1160 and y <= w.y+10 < y+640]
            return self.words.get(frame.shape[:2], ())

        self.task = SimpleNamespace(ocr=ocr, info_set=lambda *_: None)

        def find(frame, features, spec, threshold, **part):
            name = spec.name.removeprefix('sp_auto_')
            if name == 'menu_arrow' and frame.strides[1] < 0:
                name = 'right'
            if name == 'rep_tick':
                return self.marks.get(round(spec.region[1]*1080)+17)
            return self.marks.get(name)
        self.enterContext(patch.object(pc_ui, 'unique_hit', find))

    def read(self, mode='reputation'):
        readers = {'reputation': ReputationModule, 'achievement': AchievementModule}
        read_page = readers[mode].page_reader(mode) if mode in readers else None
        return pc_ui.read_pc(self.frame, self.task, None, mode, read_page=read_page)

    def test_menu_level_filters_moving_pattern_before_ocr(self):
        self.marks.update(menu_anchor=True, events_entry=True, rep_entry=True)
        crop = self.frame[168:257, 880:1040]
        for brightness in (60, 100):
            crop[:] = brightness
            crop[10:75, 35:125] = 240
            with patch.object(self.task, 'ocr', return_value=[box('43', 80, 44)]) as ocr:
                self.assertEqual(self.read().payload, (43,))
                digits = ocr.call_args.kwargs['frame']
                self.assertEqual(digits.shape, crop.shape)
                self.assertFalse(digits[:, :30].any())
                self.assertGreater(digits[30, 80].min(), 200)
                self.assertEqual(crop[0, 0, 0], brightness)

    def test_menu_requires_page_and_target(self):
        self.marks.update(menu_anchor=True, events_entry=True, rep_entry=True, right=(239, 518))
        self.words[89, 160] = [box('38', 80, 44)]
        self.assertEqual(self.read().target('rep_entry').point, (960, 210))
        self.assertEqual(self.read('achievement').target('menu_arrow').point, (1680, 518))
        self.words.clear()
        self.assertIsNone(self.read().target('rep_entry'))
        del self.marks['right']
        self.assertIsNone(self.read('achievement').target('menu_arrow'))
        self.marks.update(menu_arrow=(240, 516), achievement_entry=(1467, 453))
        self.assertEqual(self.read('achievement'), Snapshot())
        del self.marks['events_entry']
        self.assertEqual(self.read('achievement'), OTHER)

    def test_run_and_recovery_use_the_same_menu_reader(self):
        from tests.test_daily_flow_estate import FakeDriver, load_task
        task, _ = load_task()
        native = FakeDriver()
        task.executor.method = SimpleNamespace(hwnd_window=native.hwnd_window)
        task.executor.interaction = SimpleNamespace(foreground_input=lambda: native)
        task.executor.feature_set = SimpleNamespace(check_size=lambda _: True, feature_exists=lambda _: True)
        task.executor._last_frame_time = 1
        task.ocr = self.task.ocr
        task.config['自动执行授权'] = True
        self.words[89, 160] = [box('38', 80, 44)]

        def capture():
            task.executor._last_frame_time += 1
            return self.frame.copy()

        def menu():
            self.marks = dict(menu_anchor=True, events_entry=True, rep_entry=True, right=(239, 518))

        def enter(key, point, guard):
            native.sent.append((key, point))
            self.marks.clear()
            self.rep('已领取', bright=40)

        task.next_frame = capture
        native.send_reward_point = enter
        native.send_reward_esc = lambda guard: menu()
        root = Path(self.enterContext(TemporaryDirectory()))
        journal = ActionJournal(root/'daily-pending.json', root/'estate.txt')
        gateway = ActionGateway(task, journal.for_module('reputation'))
        modules = {m.module_id: m for m in task.build_modules()}
        menu()
        with WindowLeaseManager().acquire() as lease:
            for name in ('reputation', 'achievement'):
                self.assertEqual(task.recover_daily(modules[name], lease, gateway), 'menu')
            self.assertEqual(native.sent, [])
            result = modules['reputation'].run(task, lease, gateway, keep_menu=True)
        self.assertEqual(result.status, ModuleStatus.SKIPPED_NO_WORK, result.note)
        self.assertTrue(result.returned_menu)
        self.assertEqual(native.sent, [('rep_entry', (960, 210))])
        self.assertFalse(journal.scoped_records())

    def rep(self, *labels, selected=38, bright=230):
        self.marks.update(rep_title=True, rep_current=True)
        self.words[72, 103] = [box('38', 50, 30)]
        self.words[103, 130] = [box(str(selected), 60, 50)]
        self.words[60, 320] = [box(text, 160, 30) for text in labels]
        self.frame[960:1020, 1380:1700] = bright
        return self.read()

    def test_reputation_states_and_ticks(self):
        self.assertEqual(self.rep('已领取', bright=40), level())
        self.assertEqual(self.rep('未达到该等级', selected=39).payload, ('locked', 38, 39))
        self.marks[698] = True
        self.words[56, 71] = [box('36', 35, 28)]
        for text in ('领取', '一键领取'):
            view = self.rep(text)
            self.assertEqual(view.target('rep_claim').point, (1540, 990))
            self.assertEqual(view.target('rep_level').point, (1798, 758))
        self.words[56, 71] = [box('39', 35, 28)]
        self.assertIsNone(self.rep('领取').target('rep_level'))
        del self.marks['rep_current']
        self.assertEqual(self.read(), Snapshot())

    def test_no_dim_paid_or_ambiguous_reputation_target(self):
        for labels in (('已领取',), ('未达到该等级',), ('领取', '50'), ('领取', '商城'), ('破幕领取',), ('领取', '领取')):
            self.assertEqual(self.rep(*labels), Snapshot())
        self.assertEqual(self.rep('领取', bright=50), Snapshot())
        self.assertEqual(self.rep('领取', selected=39), Snapshot())

    def ach(self, *buttons, bright=230, alone='一键领取'):
        self.marks.update(achievement_title=True, achievement_total=True)
        self.frame[440, 0, :2], self.frame[440, 760, :2], self.frame[0, 760, :2] = (0, 1), (1, 1), (1, 0)
        self.words['overview'] = [box('达成总数', 170, 955), *buttons]
        self.words[60, 320] = [box(alone, 160, 30)]
        for button in buttons:
            x, y = button.x+10, button.y+10
            self.frame[y-15:y+15, x-80:x+80] = bright
        return self.read('achievement')

    def test_achievement_only_on_overview(self):
        self.assertEqual(self.ach(), GONE)
        for x, y in ((1200, 300), (500, 900), (960, 540)):
            view = self.ach(box('一键领取', x, y))
            self.assertEqual(view.target('achievement_claim').point, (x, y))
            self.assertEqual(self.ach(box('一键领取', x, y), bright=60).payload, ('grey',))
        del self.marks['achievement_total']
        self.assertEqual(self.read('achievement'), Snapshot())

    def test_current_client_calls_the_button_claim_all(self):
        button = box('全部领取', 1752, 988)
        self.assertEqual(self.ach(button), Snapshot())  # 总览和单独看按钮读到的字不一样，不点
        self.assertEqual(self.ach(button, alone='全部领取').target('achievement_claim').point, (1752, 988))

    def test_no_paid_or_ambiguous_achievement_target(self):
        button = box('一键领取', 1500, 980)
        for label in ('领取', '已领取', '一键领取6元', '一键领取商城', '破幕一键领取'):
            self.assertEqual(self.ach(box(label, 1500, 980)), Snapshot())
        for label in ('商城', '破幕', '60', '一键领取'):
            self.assertEqual(self.ach(button, box(label, 1600, 980)), Snapshot())
        self.assertIsNone(self.ach(box('一键领取', 300, 300)).target('achievement_claim'))
        self.assertEqual(self.ach(button, bright=120), Snapshot())
        self.words.clear()
        self.assertEqual(self.read('achievement'), Snapshot())

    def test_small_price_only_seen_up_close(self):
        self.assertEqual(self.ach(box('一键领取', 1520, 990)), READY)
        self.words[60, 320].append(box('60', 260, 30))
        self.assertEqual(self.read('achievement'), Snapshot())

    def test_missing_text_with_same_bright_button_is_not_a_receipt(self):
        window = SimpleNamespace(hwnd=3)
        driver = SimpleNamespace(guard=lambda: None, native=SimpleNamespace(
            check=lambda: None, hwnd_window=window, target=3, size=(1920, 1080)))
        self.task.executor = SimpleNamespace(method=SimpleNamespace(hwnd_window=window), feature_set=None,
                                             _last_frame_time=1)

        def capture():
            self.task.executor._last_frame_time += 1
            return self.frame.copy()

        self.task.next_frame = capture
        read = NativeReader(self.task, driver, Profile(execution_scope=PC), 'achievement',
                            page_reader=AchievementModule.page_reader)
        self.ach(box('一键领取', 1520, 990))
        self.assertEqual(read(), READY)
        self.ach()
        self.assertEqual(read(), Snapshot())
        self.frame[960:1020, 1380:1700] = 30
        self.assertEqual(read(), GONE)

    def test_exact_reward_words_also_need_the_close_hint(self):
        self.marks['close_text'] = True
        self.words[204, 344] = [box('获得道具', 172, 102)]
        self.assertEqual(self.read(), GOT)
        self.assertEqual(self.read('achievement'), GOT)
        self.assertEqual(self.read('mail'), Snapshot())
        self.words[204, 344].append(box('购买', 270, 102))
        self.assertEqual(self.read(), Snapshot())

    def test_covered_title_and_conflicting_menu_block_claims(self):
        self.frame[51:81, 108:162] = 110
        self.assertEqual(self.rep('领取'), Snapshot())
        self.assertEqual(self.ach(box('一键领取', 1520, 990)), Snapshot())
        self.frame[51:81, 108:162] = 240
        self.marks['menu_anchor'] = True
        self.assertEqual(self.read('achievement'), Snapshot())
        self.assertEqual(self.read(), Snapshot())

    def test_only_complete_overlay_can_close(self):
        for mode in ('reputation', 'achievement'):
            self.marks = {'obtained': True}
            self.assertEqual(self.read(mode), Snapshot())
            self.marks['close_text'] = True
            self.assertEqual(self.read(mode), GOT)


class MenuInput(unittest.TestCase):
    def test_shared_readers_and_drivers_do_not_import_menu_rewards(self):
        from tests.test_architecture import imports, under
        root = Path(__file__).resolve().parents[1] / 'src'
        for name in ('child_session_runtime', 'estate_live', 'daily_flow/click_policy',
                     'daily_flow/modules/pc_cycle', 'daily_flow/modules/pc_ui',
                     'daily_flow/modules/reward_cycle', 'daily_flow/modules/reward_ui'):
            path = root / (name + '.py')
            tree = ast.parse(path.read_text(encoding='utf-8-sig'))
            package = '.'.join(path.parent.relative_to(root.parent).parts)
            for line, target in imports(tree, package):
                self.assertFalse(under(target, 'src.daily_flow.modules.menu_rewards'), f'{name}:{line}')

    def test_both_drivers_and_chinese_log(self):
        from src.child_session_runtime import ChildInputBase
        try:
            from src.estate_live import LiveInput
        except ImportError:
            LiveInput = None
        for cls in (ChildInputBase, LiveInput):
            if cls is None:
                continue
            driver = cls.__new__(cls)
            sent = []
            driver.click_client = lambda key, point, guard: sent.append(key)
            for target in (*FIRST.targets, *OTHER.targets, *level(ready=True, lower=37).targets, *READY.targets):
                if target.key == ESC:
                    continue
                with self.assertRaisesRegex(RuntimeError, '区域'):
                    driver.send_reward_point(target.key, (20, 20), lambda: None)
                driver.send_reward_point(target.key, target.point, lambda: None)
                self.assertEqual(sent[-1], target.key)
                self.assertIsNotNone(translate('', 'info_set 本次操作 '+target.key))
