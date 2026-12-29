"""#79/#90：点击「地产」后的入页确认、拒绝分类、计时与安全返回。仅合成画面和合成时钟。"""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.daily_flow.actions import ActionGateway, WindowLeaseManager
from src.daily_flow.contracts import EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.estate_runner import run_estate_cycle
from src.daily_flow.journal import NoPendingJournal
from src.daily_flow.modules.estate import EstateModule
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.window_retry import INTERRUPTIONS, blocked, hard_stop
from src.estate import CITY, ESTATE, HOME, MENU, View
import src.estate_run as estate_run
from src.estate_run import (
    DIM, ESC, INCOME, INCOME_STATE, MILESTONE, PARTIAL, PARTIAL_FRAMES, PLAN, RATE,
    REJECT, TAKEOVER, EstateRun, rejection)

READY = View(ESTATE, (33, 0), (1, 0), (90, 40), True, None, (10, 30), 1, False, False)
PAID = replace(READY, amount=(0, 0), balance=(123, 40), available=False, cooldown=299)
COOL = replace(READY, amount=(0, 0), available=False, cooldown=150)
UNKNOWN_VIEW = View()
UNKNOWN_PAGE = UNKNOWN_VIEW.page
CONFLICT = '可领取/冷却冲突'  # 字面量：旧代码没有此分类时测试按断言失败
# #90 把「标题/冲突」拆成三类。
TITLE = '标题证据缺失'
ENTRY_MISSING = '仍在城中动向但入口缺失'
MARKER = '其他页面标志冲突'
ENTRY_SECONDS, ENTRY_TOTAL = 10, 25  # 点击派发后 10 秒，加 3 轮 5 秒只读复核


def diag(reason, same, total, stage='入页确认'):
    return f'{stage}最后拒绝：{reason}，同类连续 {same} 帧，未确认连续 {total} 帧'
CADENCES = (.1, .15, .25, .55, 1.5)


def logs_for(reason):
    return [REJECT + reason] if reason else []


class Clock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t


class EntryRunTests(unittest.TestCase):
    """EstateRun 本身：合成时钟逐帧喂入 inspect 的输出（视图 + 拒绝分类日志）。"""

    def setUp(self):
        self.t = 0.0
        self.frames = 0
        self.run = EstateRun(self.t)
        self.keys = []
        for page in (HOME, HOME, MENU, MENU, CITY, CITY):
            self.frame(View(page), step=.2)
        self.assertEqual(self.keys, [ESC, CITY, '地产'])
        # 执行循环在驱动成功发送后通知；入页计时从这里开始（#90）。
        self.run.dispatched('地产', self.t)
        self.clicked = self.t

    def frame(self, view, reason=None, step=.55):
        self.frames += 1
        if self.frames > 200:
            self.fail('超过 200 帧仍未收口')
        self.t += step
        key = self.run.tick(self.run.observe(view, logs_for(reason)), self.t)
        if key:
            self.keys.append(key)
        return key

    def back(self):
        for page in (CITY, CITY, MENU, MENU, HOME, HOME):
            self.frame(View(page), step=.2)

    def test_continuous_unknown_stops_at_entry_limit_without_input(self):
        # 一直未知：10 秒后追加 3 轮只读复核，点击后 25 秒停止。不再点入口，不盲按 Esc。
        clicked = self.t
        frames = 0
        while not self.run.finished:
            self.frame(UNKNOWN_VIEW, TITLE)
            frames += 1
        self.assertEqual(self.keys, [ESC, CITY, '地产'])
        self.assertFalse(self.run.home)
        self.assertGreaterEqual(self.t - clicked, ENTRY_TOTAL)
        self.assertLess(self.t - clicked, ENTRY_TOTAL + .55 + 1e-9)
        report = self.run.report()
        self.assertIn(diag(TITLE, frames, frames), report)
        self.assertIn(f'累计 {self.t - clicked:.1f} 秒', report)
        self.assertIn('追加复核 3 轮', report)
        self.assertIn(TAKEOVER, report)
        self.assertTrue(self.run.incomplete_evidence)

    def test_unknown_stops_only_at_time_limit_for_any_cadence(self):
        # 截图快慢不改变入页时限：未知帧只受时间约束，不按帧数提前收口。
        for step in CADENCES:
            with self.subTest(step=step):
                self.setUp()
                self.frames = -1000
                clicked = self.t
                while not self.run.finished:
                    self.frame(UNKNOWN_VIEW, DIM, step=step)
                self.assertGreaterEqual(self.t - clicked, ENTRY_TOTAL)
                self.assertLess(self.t - clicked, ENTRY_TOTAL + step + 1e-9)
                self.assertEqual(self.keys, [ESC, CITY, '地产'])

    def test_eight_second_load_then_ready_claims_at_any_cadence(self):
        # 与原逻辑一致：加载 8 秒后出现可领取页，照常领取。
        for step in CADENCES[:-1]:
            with self.subTest(step=step):
                self.setUp()
                clicked = self.t
                while self.t - clicked < 8:
                    self.frame(UNKNOWN_VIEW, TITLE, step=step)
                self.assertFalse(self.run.finished)
                while INCOME not in self.keys and not self.run.finished:
                    self.frame(READY, step=step)
                self.assertEqual(self.keys, [ESC, CITY, '地产', INCOME])

    def test_full_page_on_ten_second_tick_claims_in_recheck(self):
        # 10 秒那一帧才稳定的完整读数属于充分证据：在追加复核内立即处理。
        for _ in range(10):
            self.frame(UNKNOWN_VIEW, TITLE)
        self.frame(READY, step=(self.clicked + ENTRY_SECONDS - .1) - self.t)
        self.assertEqual(len(self.keys), 3)
        self.frame(READY, step=.2)
        self.assertEqual(self.keys[3:], [INCOME])
        self.assertEqual(self.keys.count('地产'), 1)

    def test_full_page_on_final_limit_tick_returns_without_claim(self):
        # 完整读数恰在最终时限那一帧才稳定：不领取，按已确认地产页返回，说明不写“读数不全”。
        while self.t - self.clicked < ENTRY_TOTAL - 1:
            self.frame(UNKNOWN_VIEW, TITLE)
        self.frame(READY, step=(self.clicked + ENTRY_TOTAL - .1) - self.t)
        self.assertEqual(len(self.keys), 3)
        self.frame(READY, step=.2)
        self.assertEqual(self.keys[3:], [ESC])
        note = self.run.notes[-1]
        self.assertIn('入页时限已到', note)
        self.assertNotIn('读数不全', note)
        self.back()
        self.assertTrue(self.run.home)
        self.assertNotIn(INCOME, self.keys)

    def test_ready_cooldown_conflict_stops_without_input(self):
        self.assertEqual(getattr(estate_run, 'CONFLICT', None), CONFLICT)
        self.assertNotIn(CONFLICT, getattr(estate_run, 'PAGE_CONFIRMED', ()))
        while not self.run.finished:
            self.frame(UNKNOWN_VIEW, CONFLICT)
        self.assertEqual(self.keys, [ESC, CITY, '地产'])
        report = self.run.report()
        self.assertIn(f'入页确认最后拒绝：{CONFLICT}', report)
        self.assertIn(TAKEOVER, report)

    def test_popup_during_return_stops_with_takeover(self):
        while ESC not in self.keys[3:]:
            self.frame(UNKNOWN_VIEW, MILESTONE)
        while not self.run.finished:
            self.frame(UNKNOWN_VIEW, DIM)
        self.assertEqual(self.keys, [ESC, CITY, '地产', ESC])
        self.assertFalse(self.run.home)
        note = self.run.notes[-1]
        self.assertIn(f'返回最后拒绝：{DIM}', note)
        self.assertIn(TAKEOVER, note)

    def test_short_unknown_then_recovery_claims_and_records(self):
        # 短暂暗场或收益动画后恢复：照常领取并返回，诊断保留最后拒绝原因、次数和阶段。
        for _ in range(3):
            self.frame(UNKNOWN_VIEW, DIM)
        self.frame(READY)
        self.frame(READY)
        self.assertEqual(self.keys[-1], INCOME)
        self.assertTrue(self.run.diagnosis().startswith(diag(DIM, 3, 3)), self.run.diagnosis())
        self.frame(PAID)
        self.frame(PAID)
        self.back()
        self.assertTrue(self.run.home)
        self.assertEqual(self.keys, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])

    def test_streak_restarts_after_recognized_frame(self):
        for _ in range(3):
            self.frame(UNKNOWN_VIEW, DIM)
        self.frame(View(CITY))
        for _ in range(2):
            self.frame(UNKNOWN_VIEW, TITLE)
        self.assertTrue(self.run.diagnosis().startswith(diag(TITLE, 2, 2)), self.run.diagnosis())

    def test_partial_estate_never_claims_and_returns_within_bounds(self):
        for reason in (INCOME_STATE, MILESTONE, PLAN, RATE):
            with self.subTest(reason=reason):
                self.setUp()
                while ESC not in self.keys[3:]:
                    self.frame(UNKNOWN_VIEW, reason)
                    self.assertLessEqual(self.run.partial_count, PARTIAL_FRAMES)
                self.assertEqual(self.keys, [ESC, CITY, '地产', ESC])
                self.back()
                self.assertTrue(self.run.home)
                self.assertNotIn(INCOME, self.keys)
                self.assertTrue(self.run.incomplete_evidence)
                report = self.run.report()
                self.assertIn('已到城市地产但读数不全', report)
                self.assertIn(f'只读复核 {PARTIAL_FRAMES} 次', report)
                self.assertIn(reason, report)

    def test_partial_time_limit(self):
        # 帧很慢时按总时间收口，不等到入页 10 秒时限。
        clicked = self.t
        while ESC not in self.keys[3:]:
            self.frame(UNKNOWN_VIEW, MILESTONE, step=1.5)
        self.assertLess(self.run.partial_count, PARTIAL_FRAMES)
        self.assertLess(self.t - clicked, 10)

    def test_short_partial_then_ready_claims(self):
        for _ in range(3):
            self.frame(UNKNOWN_VIEW, INCOME_STATE)
        self.frame(READY)
        self.frame(READY)
        self.assertEqual(self.keys[3:], [INCOME])

    def test_partial_then_cooldown_skips(self):
        self.frame(UNKNOWN_VIEW, RATE)
        self.frame(COOL)
        self.frame(COOL)
        self.assertEqual(self.keys[3:], [ESC])
        self.assertTrue(self.run.skipped_cooldown)

    def test_page_did_not_switch_returns_without_reclicking(self):
        while ESC not in self.keys[3:]:
            self.frame(View(CITY))
            self.assertLess(len(self.keys), 5)
        self.assertEqual(self.keys, [ESC, CITY, '地产', ESC])
        self.assertIn('页面未切换', self.run.report())
        for page in (MENU, MENU, HOME, HOME):
            self.frame(View(page), step=.2)
        self.assertTrue(self.run.home)
        self.assertEqual(self.keys.count('地产'), 1)

    def test_unknown_last_frame_after_partial_does_not_press_esc(self):
        # 读数不全与无法确认交替：时限到时本帧未知，不按 Esc。
        while not self.run.finished:
            self.frame(UNKNOWN_VIEW, MILESTONE)
            if not self.run.finished:
                self.frame(UNKNOWN_VIEW, DIM)
        self.assertEqual(self.keys, [ESC, CITY, '地产'])
        self.assertIn(TAKEOVER, self.run.report())

    def test_adjacent_page_and_popup_stop_without_input(self):
        for reason in (TITLE, DIM):
            with self.subTest(reason=reason):
                self.setUp()
                while not self.run.finished:
                    self.frame(UNKNOWN_VIEW, reason)
                self.assertEqual(self.keys, [ESC, CITY, '地产'])
                self.assertFalse(self.run.home)

    def test_home_after_unknown_counts_as_returned(self):
        while not self.run.finished:
            self.frame(View(HOME))
        self.assertTrue(self.run.home)
        self.assertEqual(self.keys, [ESC, CITY, '地产'])

    # ---- #90：计时起点、追加只读复核、拆分分类 ----

    def test_split_title_categories(self):
        self.assertEqual(getattr(estate_run, 'TITLE_MISSING', None), TITLE)
        self.assertEqual(getattr(estate_run, 'ENTRY_MISSING', None), ENTRY_MISSING)
        self.assertEqual(getattr(estate_run, 'MARKER', None), MARKER)
        self.assertNotIn('标题/冲突', getattr(estate_run, 'REASONS', ()))
        for reason in (TITLE, ENTRY_MISSING, MARKER):
            self.assertEqual(rejection(logs_for(reason)), reason)
            self.assertNotIn(reason, getattr(estate_run, 'PAGE_CONFIRMED', ()))

    def test_timer_starts_after_successful_dispatch(self):
        # 发送前复读和驱动操作耗时 3 秒：期限从实际派发起算。
        self.setUp()
        sent_at = self.t
        self.t += 3
        self.run.dispatched('地产', self.t)
        clicked = self.t
        self.assertAlmostEqual(self.run.deadline, clicked + ENTRY_SECONDS)
        while not self.run.finished:
            self.frame(UNKNOWN_VIEW, TITLE)
        self.assertGreaterEqual(self.t - clicked, ENTRY_TOTAL)
        self.assertGreater(self.t - sent_at, ENTRY_TOTAL + 3 - 1e-9)

    def test_other_actions_do_not_restart_entry_timer(self):
        self.run.dispatched(ESC, self.t + 5)
        self.run.dispatched(CITY, self.t + 5)
        self.assertAlmostEqual(self.run.deadline, self.clicked + ENTRY_SECONDS)

    def test_field_failures_at_about_ten_seconds_are_not_final(self):
        # 现场三次：发送前耗时约 0.2–0.55 秒，派发后约 9.45 / 9.81 / 9.57 秒、连续 13 / 15 / 16 帧时判失败。
        for fail_at, frames in ((9.45, 13), (9.81, 15), (9.57, 16)):
            for loads_at in (12, None):
                with self.subTest(fail_at=fail_at, loads_at=loads_at):
                    self.run = EstateRun(0.0, stop_uncertain=True, income_status_only=True)
                    self.t, self.frames, self.keys = 0.0, 0, []
                    for page in (HOME, HOME, MENU, MENU, CITY, CITY):
                        self.frame(View(page), step=.2)
                    self.t += 10 - fail_at
                    self.run.dispatched('地产', self.t)
                    clicked = self.t
                    step = fail_at / frames
                    for _ in range(frames):
                        self.frame(UNKNOWN_VIEW, TITLE, step=step)
                    self.assertFalse(self.run.finished)
                    self.assertTrue(self.run.diagnosis().startswith(diag(TITLE, frames, frames)))
                    elapsed = getattr(self.run, 'last_reject', None) or ()
                    self.assertAlmostEqual(elapsed[-1], fail_at, places=6)
                    self.assertIn('累计 9.', self.run.diagnosis())
                    self.frame(UNKNOWN_VIEW, TITLE, step=step)
                    self.assertFalse(self.run.finished)
                    if loads_at:
                        while self.t - clicked < loads_at:
                            self.frame(UNKNOWN_VIEW, TITLE, step=step)
                        while INCOME not in self.keys and not self.run.finished:
                            self.frame(READY, step=step)
                        self.assertEqual(self.keys, [ESC, CITY, '地产', INCOME])
                    else:
                        while not self.run.finished:
                            self.frame(UNKNOWN_VIEW, TITLE, step=step)
                        self.assertEqual(self.keys, [ESC, CITY, '地产'])
                        self.assertGreaterEqual(self.t - clicked, ENTRY_TOTAL)

    def test_slow_frames_still_get_the_full_recheck_window(self):
        # 一次卡顿 15 秒跨过多轮：第 21 秒仍在 25 秒总期限内，稳定的页面照常处理。
        self.frame(UNKNOWN_VIEW, TITLE, step=6)
        self.frame(READY, step=15)
        self.assertFalse(self.run.finished)
        self.frame(READY, step=1)
        self.assertEqual(self.keys[3:], [INCOME])

    def test_loads_at_8_12_20_seconds_claim_once(self):
        for loads_at in (8, 12, 20):
            with self.subTest(loads_at=loads_at):
                self.setUp()
                while self.t - self.clicked < loads_at:
                    self.frame(UNKNOWN_VIEW, TITLE)
                while INCOME not in self.keys and not self.run.finished:
                    self.frame(READY)
                self.assertEqual(self.keys, [ESC, CITY, '地产', INCOME])

    def test_same_category_count_differs_from_unconfirmed_count(self):
        for _ in range(3):
            self.frame(UNKNOWN_VIEW, TITLE)
        for _ in range(2):
            self.frame(UNKNOWN_VIEW, ENTRY_MISSING)
        self.assertTrue(self.run.diagnosis().startswith(diag(ENTRY_MISSING, 2, 5)), self.run.diagnosis())
        self.assertIn(f'累计 {self.t - self.clicked:.1f} 秒', self.run.diagnosis())

    def test_city_page_still_shown_then_estate_at_12_seconds(self):
        while self.t - self.clicked < 12:
            self.frame(View(CITY))
        while INCOME not in self.keys and not self.run.finished:
            self.frame(READY)
        self.assertEqual(self.keys, [ESC, CITY, '地产', INCOME])

    def test_conflicting_markers_stop_at_ten_seconds_without_input(self):
        for reason in (MARKER, CONFLICT):
            with self.subTest(reason=reason):
                self.setUp()
                while not self.run.finished:
                    self.frame(UNKNOWN_VIEW, reason)
                self.assertEqual(self.keys, [ESC, CITY, '地产'])
                self.assertGreaterEqual(self.t - self.clicked, ENTRY_SECONDS)
                self.assertLess(self.t - self.clicked, ENTRY_SECONDS + .55 + 1e-9)
                self.assertIn(TAKEOVER, self.run.report())

    def test_menu_or_home_at_ten_seconds_acts_without_waiting(self):
        for page, keys in ((MENU, [ESC]), (HOME, [])):
            with self.subTest(page=page):
                self.setUp()
                while not self.run.finished and len(self.keys) == 3:
                    self.frame(View(page))
                self.assertEqual(self.keys[3:], keys)
                self.assertLess(self.t - self.clicked, ENTRY_SECONDS + .55 + 1e-9)

    # ---- 独立审查后续（#90）----

    def test_single_conflict_frame_on_boundary_does_not_end_wait(self):
        # 10 秒那一帧恰好是过渡中的互斥标志：不当作稳定冲突，12 秒加载完成照常处理。
        self.frame(UNKNOWN_VIEW, TITLE, step=ENTRY_SECONDS - .2)
        self.frame(UNKNOWN_VIEW, MARKER, step=.3)
        self.assertFalse(self.run.finished)
        while self.t - self.clicked < 12:
            self.frame(UNKNOWN_VIEW, TITLE)
        while INCOME not in self.keys and not self.run.finished:
            self.frame(READY)
        self.assertEqual(self.keys, [ESC, CITY, '地产', INCOME])

    def test_stable_conflict_on_boundary_stops(self):
        self.frame(UNKNOWN_VIEW, TITLE, step=ENTRY_SECONDS - .5)
        self.frame(UNKNOWN_VIEW, MARKER, step=.3)
        self.frame(UNKNOWN_VIEW, MARKER, step=.3)
        self.assertTrue(self.run.finished)
        self.assertEqual(self.keys, [ESC, CITY, '地产'])
        self.assertIn(TAKEOVER, self.run.report())

    def test_home_or_menu_mid_round_acts_when_stable(self):
        for page, keys in ((MENU, [ESC]), (HOME, [])):
            with self.subTest(page=page):
                self.setUp()
                while self.t - self.clicked < 11:
                    self.frame(UNKNOWN_VIEW, TITLE)
                stable_at = None
                while not self.run.finished and len(self.keys) == 3:
                    self.frame(View(page))
                    stable_at = stable_at or self.t + .55
                self.assertEqual(self.keys[3:], keys)
                self.assertLessEqual(self.t, stable_at + 1e-9)
                self.assertLess(self.t - self.clicked, 13)

    def test_return_stage_stop_does_not_reuse_entry_diagnosis(self):
        while ESC not in self.keys[3:]:
            self.frame(UNKNOWN_VIEW, MILESTONE)
        while not self.run.finished:
            self.frame(View(MENU))  # Esc 后停在意外的主菜单：返回阶段没有拒绝帧
        note = self.run.notes[-1]
        self.assertIn('未确认城中动向', note)
        self.assertNotIn('入页确认最后拒绝', note)
        self.assertIn(TAKEOVER, note)

    def test_rejection_parser_only_accepts_known_categories(self):
        self.assertEqual(rejection(['模板命中 · 城市地产', REJECT + PLAN]), PLAN)
        self.assertIsNone(rejection([REJECT + '玩家甲']))
        self.assertIsNone(rejection([]))
        self.assertIs(self.run.observe(UNKNOWN_VIEW, logs_for(TITLE)), UNKNOWN_VIEW)
        self.assertEqual(self.run.observe(UNKNOWN_VIEW, logs_for(PLAN)), PARTIAL)
        # 已识别页面不受日志影响。
        self.assertIs(self.run.observe(READY, logs_for(PLAN)), READY)


def boxes():
    return [
        SimpleNamespace(name=CITY, center=lambda: (400, 580)),
        SimpleNamespace(name='地产', center=lambda: (500, 580)),
        SimpleNamespace(name=INCOME, center=lambda: (360, 112)),
    ]


class Screen:
    """模拟游戏：点击地产后按脚本给出画面（视图, 拒绝分类），脚本用完后停在最后一帧。"""

    def __init__(self, estate_script, page=HOME, start=()):
        self.view, self.reason = View(page), None
        self.script = list(estate_script)
        self.index = None
        # 起始页序列（#92）：发出第一个输入之前按顺序给出 (视图, 入口框)，用完后停在最后一帧的页面。
        self.start = list(start)
        self.reads = 0

    def read(self, *_):
        self.reads += 1
        if self.start:
            view, found = self.start.pop(0)
            if not self.start:
                self.view = view
            return view, found, logs_for(TITLE if view.page == UNKNOWN_PAGE else None)
        if self.index is not None:
            self.view, self.reason = self.script[min(self.index, len(self.script) - 1)]
            self.index += 1
        return self.view, boxes(), logs_for(self.reason)

    def advance(self, action):
        self.start = []
        page = self.view.page
        on_estate = self.index is not None
        if action == '地产':
            self.index = 0
            return
        self.index = None
        self.reason = None
        if action == INCOME:
            self.view = PAID
        elif action == CITY:
            self.view = View(CITY)
        elif action == ESC and (page == ESTATE or (on_estate and page != CITY)):
            # 按 Esc 时仍停在地产页（含读数不全的帧）。
            self.view = View(CITY)
        elif action == ESC:
            self.view = View({ESTATE: CITY, CITY: MENU, MENU: HOME, HOME: MENU}.get(page, page))


class Driver:
    def __init__(self, screen):
        self.screen = screen
        self.target = 7
        self.size = (1920, 1080)
        self.hwnd_window = SimpleNamespace(hwnd=7, visible_monitors=[])
        self.pending = None
        self.sent = []
        self.confirmations = []
        self.check = Mock(return_value=True)

    def send(self, action, _boxes):
        self.sent.append(action)
        if action == INCOME:
            self.pending = action
        self.screen.advance(action)

    def confirmed(self, action):
        self.confirmations.append(action)
        self.pending = None


class Executor:
    """遵守 #69 的新帧约定：每次新对象，捕获时间随合成时钟前进。"""

    def __init__(self, driver, clock, step):
        self.interaction = SimpleNamespace(estate_input=lambda: driver)
        self.method = SimpleNamespace(hwnd_window=driver.hwnd_window)
        self.clock, self.step = clock, step
        self._last_frame_time = clock()
        self.exit_event = Event()
        self.check_enabled = Mock()
        self.repeat = False
        self._frame = None

    def next_frame(self, time_out=6):
        self.clock.t += self.step
        self._last_frame_time = self.clock.t
        if not (self.repeat and self._frame is not None):
            self._frame = SimpleNamespace(shape=(1080, 1920, 3))
        return self._frame


class Next:
    """排在地产之后的模块，用来确认整轮是否继续。"""
    module_id, title, config_key, order = 'next', '后续', '后续', 20
    evidence_level = EvidenceLevel.LIVE_PARTIAL

    def __init__(self):
        self.runs = 0

    def run(self, task, lease, gateway, **_):
        self.runs += 1
        return ModuleResult(self.module_id, self.title, ModuleStatus.COMPLETED, self.evidence_level,
                            returned_home=True)


class ModuleHarness(unittest.TestCase):
    """一键日常地产模块：真实 FrameGate、ActionGateway、EstateRun 和共享循环。"""

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)

    def make(self, script, step=.55, start=()):
        clock = Clock()
        screen = Screen(script, start=start)
        driver = Driver(screen)
        task = SimpleNamespace(info_set=Mock(), log_info=Mock(), log_warning=Mock(), sleep=Mock(),
                               recover_daily=Mock(return_value=None))
        task.executor = Executor(driver, clock, step)
        task.next_frame = task.executor.next_frame
        self.enterContext(patch('src.daily_flow.estate_runner.monotonic', clock))
        self.enterContext(patch('src.daily_flow.modules.estate.monotonic', clock))
        self.enterContext(patch('src.daily_flow.modules.estate._read_estate', side_effect=screen.read))
        return task, driver, clock

    def run_module(self, task, total=None, clock=None):
        gateway = ActionGateway(task, NoPendingJournal())
        if total is not None:
            gateway.clock, gateway.deadline = clock, clock() + total
        lease = WindowLeaseManager().acquire()
        try:
            return EstateModule().run(task, lease, gateway)
        finally:
            lease.release()

    def run_daily(self, task, clock, estate=None):
        after = Next()
        gateway = ActionGateway(task, NoPendingJournal())
        config = {'自动执行授权': True, '城市地产': True, '后续': True}
        report = DailyOrchestrator(task, [estate or EstateModule(), after], gateway, config=config,
                                   lease_manager=WindowLeaseManager(), clock=clock).run()
        return report, after

    def diagnosis_logged(self, task):
        texts = [c.args[1] for c in task.info_set.call_args_list if c.args[0] == '地产识别诊断']
        self.assertTrue(texts)
        return texts[-1]



class EntryModuleTests(ModuleHarness):
    def test_round_one_continuous_unknown_stops_round(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, TITLE)])
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        estate = report.modules[0]
        self.assertEqual(estate.status, ModuleStatus.NOT_RETURNED)
        self.assertIn(f'入页确认最后拒绝：{TITLE}', estate.note)
        self.assertIn(TAKEOVER, estate.note)
        self.assertIn(TITLE, self.diagnosis_logged(task))
        task.recover_daily.assert_called_once()
        self.assertEqual(after.runs, 0)
        self.assertEqual(report.modules[1].status, ModuleStatus.PENDING)

    def test_short_unknown_then_recovery_completes_and_continues(self):
        script = [(UNKNOWN_VIEW, DIM)] * 4 + [(READY, None)]
        task, driver, clock = self.make(script)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])
        self.assertEqual(driver.confirmations, [INCOME])
        self.assertEqual(report.modules[0].status, ModuleStatus.COMPLETED)
        self.assertTrue(self.diagnosis_logged(task).startswith(diag(DIM, 4, 4)))
        self.assertEqual(after.runs, 1)

    def test_partial_estate_returns_safely_and_continues(self):
        for reason in (INCOME_STATE, MILESTONE, PLAN, RATE):
            with self.subTest(reason=reason):
                task, driver, clock = self.make([(UNKNOWN_VIEW, reason)])
                report, after = self.run_daily(task, clock)
                self.assertEqual(driver.sent, [ESC, CITY, '地产', ESC, ESC, ESC])
                self.assertNotIn(INCOME, driver.sent)
                estate = report.modules[0]
                self.assertEqual(estate.status, ModuleStatus.UNCONFIRMED)
                self.assertTrue(estate.returned_home)
                self.assertIn(reason, estate.note)
                self.assertEqual(after.runs, 1)
                task.recover_daily.assert_not_called()

    def test_partial_frames_show_incomplete_readings_in_ui(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        self.run_module(task)
        shown = [c.args for c in task.info_set.call_args_list if c.args[0] in ('普通收益', '余额')]
        self.assertTrue(shown)
        self.assertTrue(all(value == '读数不全' for _, value in shown), shown)

    def test_loads_at_8_12_20_seconds_complete_once(self):
        for loads_at in (8, 12, 20):
            with self.subTest(loads_at=loads_at):
                script = [(UNKNOWN_VIEW, TITLE)] * int(loads_at / .55) + [(READY, None)]
                task, driver, clock = self.make(script)
                result = self.run_module(task)
                self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])
                self.assertEqual(result.status, ModuleStatus.COMPLETED)

    def slow_click(self, driver, clock, latency):
        original = driver.send
        times = {}

        def send(action, found):
            if action == '地产':
                clock.t += latency  # 驱动发送前后的前台核对和按键耗时
            original(action, found)
            times.setdefault(action, clock.t)
        driver.send = send
        return times

    def test_never_loads_stops_25_seconds_after_dispatch(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, TITLE)])
        times = self.slow_click(driver, clock, 3)
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.NOT_RETURNED)
        self.assertGreaterEqual(clock.t - times['地产'], ENTRY_TOTAL)
        self.assertLess(clock.t - times['地产'], ENTRY_TOTAL + 2 * .55 + 1e-9)
        self.assertIn('追加复核 3 轮', result.note)
        self.assertIn(TAKEOVER, result.note)

    def test_total_timeout_bounds_recheck(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, TITLE)])
        start = clock()
        result = self.run_module(task, total=16, clock=clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('超过总超时', result.note)
        self.assertLess(clock.t - start, 16 + 1.2)

    def test_user_takeover_during_recheck_stops_input(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, TITLE)])
        calls = {'n': 0}

        def check():
            if driver.sent[-1:] == ['地产']:
                calls['n'] += 1
            if calls['n'] > 25:  # 10 秒后的追加复核中
                raise hard_stop('窗口失焦时检测到手动按键或鼠标，停止输入。')
        driver.check.side_effect = check
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIsNotNone(INTERRUPTIONS.hard_stop)

    def test_cooldown_after_short_partial_skips(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, INCOME_STATE), (COOL, None)])
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', ESC, ESC, ESC])
        self.assertEqual(result.status, ModuleStatus.SKIPPED_COOLDOWN)

    def test_popup_or_adjacent_page_sends_no_more_input(self):
        for reason in (DIM, TITLE):
            with self.subTest(reason=reason):
                task, driver, clock = self.make([(UNKNOWN_VIEW, reason)])
                result = self.run_module(task)
                self.assertEqual(driver.sent, [ESC, CITY, '地产'])
                self.assertEqual(result.status, ModuleStatus.NOT_RETURNED)
                self.assertFalse(result.returned_home)

    def test_page_not_switched_returns_and_continues(self):
        task, driver, clock = self.make([(View(CITY), None)])
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', ESC, ESC])
        self.assertIn('页面未切换', report.modules[0].note)
        self.assertEqual(after.runs, 1)

    def test_focus_loss_during_entry_stops_input(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, DIM)])
        calls = {'n': 0}

        def check():
            if driver.sent[-1:] == ['地产']:
                calls['n'] += 1
            if calls['n'] > 3:
                raise blocked('所选窗口不在前台，已停止输入。')
        driver.check.side_effect = check
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('不在前台', result.note)
        self.assertIn(f'入页确认最后拒绝：{DIM}', result.note)
        self.assertTrue(INTERRUPTIONS.resumable())

    def test_esc_needs_confirmed_page_on_fresh_frame(self):
        # 第 7 帧满足只读复核上限，准备按 Esc；按前新帧变暗则不按。
        script = [(UNKNOWN_VIEW, MILESTONE)] * (PARTIAL_FRAMES + 1) + [(UNKNOWN_VIEW, DIM)]
        task, driver, clock = self.make(script)
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('返回前页面变化', result.note)

    def test_rejected_fresh_frame_before_claim_is_diagnosed(self):
        # Codex（#84）：两帧可领取后，点击前复读变暗而取消；诊断须记下复读帧的分类。
        task, driver, clock = self.make([(READY, None), (READY, None), (UNKNOWN_VIEW, DIM)])
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn(f'发送前复核最后拒绝：{DIM}', result.note)
        self.assertIn(DIM, self.diagnosis_logged(task))

    def test_rejected_fresh_frame_cancelling_exit_reports_its_category(self):
        # 读数不全准备按 Esc 返回，按前复读变暗：说明写暗场，不写旧的「里程碑」。
        script = [(UNKNOWN_VIEW, MILESTONE)] * (PARTIAL_FRAMES + 1) + [(UNKNOWN_VIEW, DIM)]
        task, driver, clock = self.make(script)
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertIn(f'发送前复核最后拒绝：{DIM}', result.note)
        self.assertNotIn('最后拒绝：里程碑', result.note)

    def test_unknown_after_claim_keeps_pending_and_stops(self):
        task, driver, clock = self.make([(READY, None)])
        original = driver.screen.advance

        def advance(action):
            original(action)
            if action == INCOME:
                driver.screen.view, driver.screen.reason = UNKNOWN_VIEW, MILESTONE
        driver.screen.advance = advance
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME])
        self.assertEqual(driver.pending, INCOME)
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertFalse(result.returned_home)

    def test_repeated_frame_is_not_a_new_recheck(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, MILESTONE)])
        original = driver.send

        def send(action, found):
            original(action, found)
            if action == '地产':
                task.executor.repeat = True
        driver.send = send
        result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertIn('重复画面对象', result.note)

    def test_high_rate_real_20261228_log_completes_and_continues_daily(self):
        """2026-12-28 实机日志端到端：9 帧加载后 ~2s/帧高倍率收益递增，应顺利领取并返回，继续后续日常。"""
        base = View(ESTATE, (10339, 394), (211, 8), (44160, 801894), True, None, (50000, 30000), 6, False, False)
        amounts = (10339, 10344, 10357, 10358, 10365, 10373, 10380, 10385, 10393)
        script = [(UNKNOWN_VIEW, TITLE)] * 9 + [(replace(base, amount=(amt, 394)), None) for amt in amounts]
        task, driver, clock = self.make(script, step=.93)
        self.enterContext(patch('src.daily_flow.reconnect.wall_time', clock))
        original_read = driver.screen.read
        steps = iter((2.16, 2.13, 1.87, 1.96, 2.02, 2.20, 1.82, 1.81, 1.38))

        def read(*args):
            frame = original_read(*args)
            if driver.screen.index is not None and driver.screen.index >= 9:
                task.executor.step = next(steps, 1.8)
            return frame
        self.enterContext(patch('src.daily_flow.modules.estate._read_estate', side_effect=read))
        original_advance = driver.screen.advance

        def advance(action):
            original_advance(action)
            if action == INCOME:
                driver.screen.view = replace(base, amount=(0, 0), balance=(54504, 802288),
                                             available=False, cooldown=299)
                driver.screen.reason = None
        driver.screen.advance = advance
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])
        self.assertEqual(driver.confirmations, [INCOME])
        self.assertEqual(report.modules[0].status, ModuleStatus.COMPLETED)
        self.assertTrue(report.modules[0].returned_home)
        self.assertEqual(after.runs, 1)

    def test_continuous_unstable_full_estate_returns_safely_without_stale_title_error(self):
        """入页后连续读到完整地产页但面板读数反复变化至 25s：安全退回主界面并如实诊断，不误报标题证据缺失。"""
        from src.daily_flow.failure import Kind
        from src.daily_flow.report import module_failure
        a = replace(READY, balance=(90, 40))
        b = replace(READY, balance=(91, 40))
        script = [(UNKNOWN_VIEW, TITLE)] * 4 + [(a, None), (b, None)] * 40
        task, driver, clock = self.make(script, step=0.6)
        self.enterContext(patch('src.daily_flow.reconnect.wall_time', clock))
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', ESC, ESC, ESC])
        self.assertNotIn(INCOME, driver.sent)
        estate = report.modules[0]
        self.assertEqual(estate.status, ModuleStatus.UNCONFIRMED)
        self.assertTrue(estate.returned_home)
        self.assertIn('已到城市地产但读数持续变化未稳定', estate.note)
        self.assertNotIn(TITLE, estate.note)
        self.assertIn('读数持续变化未稳定', self.diagnosis_logged(task))
        self.assertNotIn(TITLE, self.diagnosis_logged(task))
        self.assertEqual(module_failure(report, estate).kind, Kind.NOT_SUBMITTED)
        self.assertEqual(after.runs, 1)


class RunnerEntryTests(unittest.TestCase):
    """共享执行循环 run_estate_cycle：独立入口与一键日常都经过这里（#90 审查后续）。"""

    def cycle(self, script, slow_fresh=0.0, step=.55):
        clock = Clock()
        screen = Screen(script)
        driver = Driver(screen)
        flow = EstateRun(clock(), stop_uncertain=True)  # GameEstateTask 的设置
        self.enterContext(patch('src.daily_flow.estate_runner.monotonic', clock))

        def next_image():
            clock.t += step
            if slow_fresh and flow.expected == ESTATE and '地产' not in driver.sent:
                clock.t += slow_fresh  # 点击前复读很慢
            return screen.read()
        task = SimpleNamespace(info_set=Mock(), log_info=Mock(), sleep=Mock())
        gateway = ActionGateway(task, NoPendingJournal())
        gateway.clock = clock
        lease = WindowLeaseManager().acquire()
        try:
            result = run_estate_cycle(task, flow, driver, next_image, gateway=gateway, lease=lease,
                                      live=True, scope='test')
        finally:
            lease.release()
        return result, driver, flow

    def test_standalone_flow_gets_reader_categories(self):
        result, driver, flow = self.cycle([(UNKNOWN_VIEW, MARKER)])
        self.assertEqual(driver.sent, [ESC, CITY, '地产'])
        self.assertIn(MARKER, result.report)
        self.assertNotIn('未分类', result.report)
        self.assertIn('累计 1', flow.diagnosis())  # 稳定冲突在 10 秒停止，不等 25 秒

    def test_standalone_partial_page_returns_without_claim(self):
        result, driver, flow = self.cycle([(UNKNOWN_VIEW, PLAN)])
        self.assertEqual(driver.sent, [ESC, CITY, '地产', ESC, ESC, ESC])
        self.assertTrue(result.home)
        self.assertIn('读数不全', result.report)

    def test_slow_fresh_read_reports_timeout(self):
        result, driver, flow = self.cycle([(READY, None)], slow_fresh=11)
        self.assertEqual(driver.sent, [ESC, CITY])
        self.assertIn('超时', result.error)
        self.assertNotIn('页面或目标变化', result.error)


def no_entry():
    return [b for b in boxes() if b.name != CITY]


def two_entries():
    return boxes() + [b for b in boxes() if b.name == CITY]


START_HOME = (View(HOME), boxes())
START_MENU = (View(MENU), boxes())
START_UNKNOWN = (UNKNOWN_VIEW, boxes())
MENU_NO_ENTRY = (View(MENU), no_entry())
MENU_TWO_ENTRIES = (View(MENU), two_entries())
START_FRAMES = 8  # 首次 2 帧 + 最多 3 轮、每轮 2 帧只读复核


class InitialPageTests(ModuleHarness):
    """#92：点击「城中动向」之前的起始页确认。"""

    def start(self, frames, step=.55):
        task, driver, clock = self.make([(READY, None)], step=step, start=frames)
        screen, original = driver.screen, driver.screen.advance
        self.started_after = None

        def advance(action):
            if self.started_after is None:
                # 去掉共享循环确认稳定的 2 帧和发送前复读 1 帧
                self.started_after = screen.reads - 3
            original(action)
        screen.advance = advance
        result = self.run_module(task)
        return result, driver, driver.screen

    def test_short_unknown_then_home(self):
        result, driver, _ = self.start([START_UNKNOWN, START_HOME, START_HOME])
        self.assertEqual(driver.sent[:3], [ESC, CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.COMPLETED)

    def test_home_switching_to_menu(self):
        result, driver, _ = self.start([START_HOME, START_MENU, START_MENU])
        self.assertEqual(driver.sent[:2], [CITY, '地产'])
        self.assertEqual(result.status, ModuleStatus.COMPLETED)

    def test_menu_entry_arrives_late(self):
        result, driver, _ = self.start([MENU_NO_ENTRY, MENU_NO_ENTRY, START_MENU, MENU_TWO_ENTRIES,
                                        START_MENU, START_MENU])
        self.assertEqual(driver.sent[:2], [CITY, '地产'])
        # 入口缺失或重复的帧不能与前后帧拼成两帧确认：第 5、6 帧才满足。
        self.assertEqual(self.started_after, 6)

    def test_last_allowed_round_still_counts(self):
        frames = [START_UNKNOWN] * (START_FRAMES - 2) + [START_HOME, START_HOME]
        result, driver, screen = self.start(frames)
        self.assertEqual(driver.sent[:3], [ESC, CITY, '地产'])

    def test_slow_start_frames_do_not_eat_the_run_deadline(self):
        # 每帧约 3 秒：第 7、8 帧才确认主界面，之后导航仍有完整时限。
        # （每帧超过约 3.3 秒时，导航单步 10 秒时限本身不够，与本卡无关。）
        for step in (2.5, 3, 3.2):
            with self.subTest(step=step):
                frames = [START_UNKNOWN] * (START_FRAMES - 2) + [START_HOME, START_HOME]
                result, driver, _ = self.start(frames, step=step)
                self.assertEqual(driver.sent[:3], [ESC, CITY, '地产'])
                self.assertEqual(result.status, ModuleStatus.COMPLETED)

    def test_slow_start_failure_keeps_gap(self):
        result, driver, _ = self.start([START_UNKNOWN] * 20, step=4)
        self.assertEqual(driver.sent, [])
        self.assertIn('起始页未知', result.note)

    def test_never_confirmed_keeps_zero_input_with_gap(self):
        cases = {
            '起始页未知': [START_UNKNOWN] * 20,
            '主界面与主菜单切换中': [START_HOME, START_MENU] * 10,
            '主菜单未读到唯一城中动向入口': [MENU_NO_ENTRY] * 20,
            '当前为城中动向': [(View(CITY), boxes())] * 20,
            '仅一帧确认起始页': [START_UNKNOWN] * (START_FRAMES - 1) + [START_HOME] * 5,
        }
        for gap, frames in cases.items():
            with self.subTest(gap=gap):
                result, driver, screen = self.start(frames)
                self.assertEqual(driver.sent, [])
                self.assertEqual(result.status, ModuleStatus.FAILED)
                self.assertFalse(result.returned_home)
                self.assertEqual(screen.reads, START_FRAMES)
                self.assertIn(gap.strip(), result.note)
                self.assertIn(f'读取 {START_FRAMES} 帧', result.note)
                self.assertIn('只读复核 3 轮', result.note)
                self.assertIn('未发送输入', result.note)

    def test_duplicate_menu_entries_never_confirm(self):
        result, driver, _ = self.start([MENU_TWO_ENTRIES] * 20)
        self.assertEqual(driver.sent, [])
        self.assertIn('主菜单未读到唯一城中动向入口', result.note)

    def test_focus_loss_or_takeover_during_recheck_stops_without_input(self):
        for make_error, resumable in ((lambda: blocked('所选窗口不在前台，已停止输入。'), True),
                                      (lambda: hard_stop('窗口失焦时检测到手动按键或鼠标，停止输入。'), False)):
            with self.subTest(resumable=resumable):
                INTERRUPTIONS.clear()
                task, driver, clock = self.make([(READY, None)], start=[START_UNKNOWN] * 20)
                calls = {'n': 0}

                def check():
                    calls['n'] += 1
                    if calls['n'] > 3:
                        raise make_error()
                driver.check.side_effect = check
                result = self.run_module(task)
                self.assertEqual(driver.sent, [])
                self.assertEqual(result.status, ModuleStatus.FAILED)
                self.assertEqual(driver.screen.reads, 3)
                # 打断后立即停止：不再继续复核，也不把打断写成起始页缺口。
                self.assertEqual(calls['n'], 4)
                self.assertIn('停止输入', result.note)
                self.assertNotIn('只读复核', result.note)
                self.assertEqual(INTERRUPTIONS.resumable(), resumable)


class ReturnResumeTests(ModuleHarness):
    """#104：已决定不领取并进入返回阶段后被可恢复中断打断，恢复后只完成返回，不再进入地产。"""

    def interrupt(self, driver, when, make_error=None, then=None):
        """when(screen, sent) 首次为真时让 driver.check 抛出一次中断，并把下次地产脚本换成可领取。"""
        screen, fired = driver.screen, []

        def check():
            if not fired and when(screen, driver.sent):
                fired.append(len(driver.sent))
                screen.script = [(READY, None)]
                if then:
                    then(screen)
                raise (make_error or (lambda: blocked('所选窗口不在前台，已停止输入。')))()
        driver.check.side_effect = check
        return fired

    @staticmethod
    def returning_at(page):
        return lambda screen, sent: ESC in sent[3:] and screen.view.page == page

    def test_interrupt_during_return_resumes_return_only(self):
        for page, rest in ((CITY, [ESC, ESC]), (MENU, [ESC]), (HOME, [])):
            with self.subTest(page=page):
                INTERRUPTIONS.clear()
                task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
                task.wait_window_ready = Mock(return_value=True)
                fired = self.interrupt(driver, self.returning_at(page))
                report, after = self.run_daily(task, clock)
                self.assertTrue(fired)
                self.assertEqual(driver.sent.count('地产'), 1)
                self.assertNotIn(INCOME, driver.sent)
                self.assertEqual(driver.sent[fired[0]:], rest)
                estate = report.modules[0]
                self.assertTrue(estate.returned_home)
                self.assertEqual(estate.status, ModuleStatus.UNCONFIRMED)
                self.assertIn('读数不全', estate.note)
                self.assertEqual(after.runs, 1)
                task.wait_window_ready.assert_called_once()

    def test_second_interrupt_while_confirming_resume_page(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=True)
        screen, fired = driver.screen, []

        def check():
            # 返回到主菜单时打断一次；恢复后确认页面的第 1 帧再打断一次。
            if ESC in driver.sent[3:] and screen.view.page == MENU and len(fired) < 2:
                fired.append(len(driver.sent))
                screen.script = [(READY, None)]
                raise blocked('所选窗口不在前台，已停止输入。')
        driver.check.side_effect = check
        report, after = self.run_daily(task, clock)
        self.assertEqual(len(fired), 2)
        self.assertEqual(driver.sent.count('地产'), 1)
        self.assertNotIn(INCOME, driver.sent)
        self.assertTrue(report.modules[0].returned_home)
        self.assertEqual(after.runs, 1)

    def test_resume_from_estate_page_steps_back_through_city(self):
        run = EstateRun(0.0, stop_uncertain=True)
        run.resume_return(ESTATE, 0.0)
        keys, t = [], 0.0
        for view, reason in [(UNKNOWN_VIEW, PLAN)] * 2 + [(View(CITY), None)] * 2 + [(View(MENU), None)] * 2 \
                + [(View(HOME), None)] * 2:
            t += .5
            key = run.tick(run.observe(view, logs_for(reason)), t)
            if key:
                keys.append(key)
        self.assertEqual(keys, [ESC, ESC, ESC])
        self.assertTrue(run.home)

    def test_resume_page_needs_two_matching_frames(self):
        # 恢复后第一帧闪过主菜单、随后稳定在城中动向：按城中动向返回，不按单帧判断。
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=True)

        def flash(screen):
            screen.start = [(View(MENU), boxes()), (View(CITY), boxes())]
        fired = self.interrupt(driver, self.returning_at(CITY), then=flash)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent[fired[0]:], [ESC, ESC])
        self.assertTrue(report.modules[0].returned_home)

    def test_resume_first_step_uses_ten_second_limit(self):
        # 恢复后确认主菜单，随后画面一直未知：按单步 10 秒收口，不沿用首轮 30 秒。
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=True)
        marks = {}

        def freeze(screen):
            screen.start = [(View(MENU), boxes()), (View(MENU), boxes()), (UNKNOWN_VIEW, boxes())]
            marks['at'] = clock()
        fired = self.interrupt(driver, self.returning_at(MENU), then=freeze)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent[fired[0]:], [])
        self.assertFalse(report.modules[0].returned_home)
        self.assertLess(clock() - marks['at'], 10 + 6 * .55)

    def test_resume_page_check_respects_total_timeout(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        self.interrupt(driver, self.returning_at(MENU))
        estate, gateway = EstateModule(), ActionGateway(task, NoPendingJournal())
        lease = WindowLeaseManager().acquire()
        try:
            estate.run(task, lease, gateway)
            self.assertIsNotNone(estate._resume)
            gateway.clock, gateway.deadline = clock, clock()  # 总时限已到
            reads, sent = driver.screen.reads, len(driver.sent)
            result = estate.run(task, lease, gateway)
        finally:
            lease.release()
        self.assertEqual(driver.screen.reads, reads)
        self.assertEqual(len(driver.sent), sent)
        self.assertIn('总超时', result.note)

    def test_unconfirmable_page_after_resume_stops_input(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=True)

        def hide(screen):
            screen.view, screen.reason = UNKNOWN_VIEW, DIM
        fired = self.interrupt(driver, self.returning_at(CITY), then=hide)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent[fired[0]:], [])
        self.assertEqual(driver.sent.count('地产'), 1)
        self.assertFalse(report.modules[0].returned_home)
        self.assertEqual(after.runs, 0)

    def test_control_claimable_page_without_interrupt(self):
        task, driver, clock = self.make([(READY, None)])
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])
        self.assertEqual(report.modules[0].status, ModuleStatus.COMPLETED)

    def test_control_occlusion_before_entering_runs_normal_round(self):
        # 进入地产之前短暂遮挡：尚未决定任何事，恢复后照常进入并领取一次。
        task, driver, clock = self.make([(READY, None)])
        task.wait_window_ready = Mock(return_value=True)
        self.interrupt(driver, lambda screen, sent: sent == [ESC] and screen.view.page == MENU)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent.count('地产'), 1)
        self.assertEqual(driver.sent.count(INCOME), 1)
        self.assertEqual(report.modules[0].status, ModuleStatus.COMPLETED)

    def test_control_occlusion_before_return_decision_does_not_resume_as_return(self):
        # 读数不全复核中（尚未按 Esc）被遮挡：不当作返回阶段，恢复后不在地产页盲按。
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=True)
        fired = self.interrupt(driver, lambda screen, sent: sent[-1:] == ['地产'] and screen.index == 3)
        report, after = self.run_daily(task, clock)
        self.assertTrue(fired)
        self.assertEqual(driver.sent[fired[0]:], [])
        self.assertNotIn(INCOME, driver.sent)

    def test_control_user_stop_during_return_does_not_resume(self):
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=True)
        fired = self.interrupt(driver, self.returning_at(MENU),
                               make_error=lambda: hard_stop('窗口失焦时检测到手动按键或鼠标，停止输入。'))
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent[fired[0]:], [])
        task.wait_window_ready.assert_not_called()
        self.assertEqual(after.runs, 0)

    def test_control_pending_claim_is_not_resumed(self):
        task, driver, clock = self.make([(READY, None)])
        task.wait_window_ready = Mock(return_value=True)

        def after_claim(screen, sent):
            return sent[-1:] == [INCOME]
        self.interrupt(driver, after_claim)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent.count(INCOME), 1)
        self.assertEqual(driver.pending, INCOME)
        self.assertEqual(report.modules[0].status, ModuleStatus.UNCERTAIN)
        task.wait_window_ready.assert_not_called()

    def test_new_round_does_not_inherit_old_return_state(self):
        estate = EstateModule()
        task, driver, clock = self.make([(UNKNOWN_VIEW, PLAN)])
        task.wait_window_ready = Mock(return_value=False)  # 第一轮窗口未恢复，整轮停止
        fired = self.interrupt(driver, self.returning_at(MENU))
        self.run_daily(task, clock, estate=estate)
        self.assertTrue(fired)
        # 全新一轮：用户已回到主界面，地产可领取。应照常进入并领取，而不是只做返回。
        INTERRUPTIONS.clear()
        driver.screen.view, driver.screen.reason, driver.screen.index = View(HOME), None, None
        driver.screen.script = [(READY, None)]
        driver.check.side_effect = None
        before = len(driver.sent)
        report, after = self.run_daily(task, clock, estate=estate)
        self.assertEqual(driver.sent[before:], [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])
        self.assertEqual(report.modules[0].status, ModuleStatus.COMPLETED)


class LostEscTests(ModuleHarness):
    """12-29 实机：从地产退到城中动向后按的 Esc 没有反应，画面停在原页，后面的日常全停。"""

    def lose(self, driver, page, count):
        """在 page 上按的前 count 次 Esc 游戏没有理会。"""
        original, lost = driver.screen.advance, []

        def advance(action):
            if (action == ESC and '地产' in driver.sent and driver.screen.index is None
                    and driver.screen.view.page == page and len(lost) < count):
                lost.append(len(driver.sent))
                return
            original(action)
        driver.screen.advance = advance
        return lost

    def test_lost_esc_after_a_claim_is_pressed_again_and_the_daily_goes_on(self):
        for step in CADENCES:
            for page in (CITY, MENU):
                with self.subTest(step=step, page=page):
                    task, driver, clock = self.make([(READY, None)], step=step)
                    lost = self.lose(driver, page, 1)
                    report, after = self.run_daily(task, clock)
                    self.assertEqual(len(lost), 1)
                    self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC, ESC])
                    self.assertEqual(driver.screen.view.page, HOME)
                    self.assertEqual(report.modules[0].status, ModuleStatus.COMPLETED)
                    self.assertEqual(after.runs, 1)

    def test_same_page_waits_before_the_second_press(self):
        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 1)
        times, send = [], driver.send

        def timed(action, found):
            times.append((action, clock()))
            send(action, found)
        driver.send = timed
        self.run_module(task)
        first, second, third = (t for _, t in times[5:8])
        self.assertGreaterEqual(second - first, estate_run.ESC_WAIT)
        # 补按过也要再看一会儿，确认停稳了才按下一页的 Esc。
        self.assertGreaterEqual(third - second, estate_run.ESC_WAIT)

    def test_page_that_never_leaves_stops_and_names_the_page(self):
        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 99)
        report, after = self.run_daily(task, clock)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC] + [ESC] * 3)
        note = report.modules[0].note
        self.assertEqual(report.modules[0].status, ModuleStatus.NOT_RETURNED)
        self.assertIn('未确认主菜单（一直停在城中动向，补按 2 次 Esc 没有反应）', note)
        self.assertNotIn('最后拒绝', note)
        self.assertEqual(after.runs, 0)

    def test_both_presses_take_effect(self):
        # 第一次 Esc 只是晚到，补按后连退两页：已经在主界面，不能再按出主菜单。
        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 1)
        send = driver.send

        def late(action, found):
            send(action, found)
            if len(driver.sent) == 7:
                driver.screen.view = View(HOME)
        driver.send = late
        result = self.run_module(task)
        self.assertEqual(len(driver.sent), 7)
        self.assertTrue(result.returned_home)

    def test_page_that_moves_right_before_the_second_press(self):
        # 补按前的复读看到已经退到主菜单：这次不发送，也不当成出错。
        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 1)
        reads, send = [], driver.send

        def count(action, found):
            reads.append(driver.screen.reads)
            send(action, found)
        driver.send = count
        self.run_module(task)
        before_second = reads[6]

        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 1)
        read = driver.screen.read

        def moved(*args):
            if driver.screen.reads == before_second - 1:
                driver.screen.view = View(MENU)
            return read(*args)
        with patch('src.daily_flow.modules.estate._read_estate', side_effect=moved):
            result = self.run_module(task)
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC, ESC, ESC])
        self.assertEqual(result.status, ModuleStatus.COMPLETED)

    def flicker(self, driver, clock, times):
        """补按决定发出时，下一张复读改成另一页，读完回到原页。没发出去的那一下不占次数。"""
        original_back = estate_run.EstateRun._back
        original_read = driver.screen.read
        state = {'left': times, 'armed': False, 'page': CITY}
        sent_on_city = []

        def back(flow, stable, now):
            stuck = stable == estate_run.LAST_PAGE.get(flow.expected)
            action = original_back(flow, stable, now)
            if action == ESC and stuck and state['left'] > 0:
                state['left'] -= 1
                state['armed'] = True
                state['page'] = stable
                driver.screen.view = View(MENU if stable == CITY else CITY)
            return action

        def read(*args):
            if sent_on_city and clock() - sent_on_city[0] > 25:
                raise RuntimeError('返回这一步超过时限还在看画面')
            result = original_read(*args)
            if state['armed']:
                state['armed'] = False
                driver.screen.view = View(state['page'])
            return result

        real_send = driver.send

        def timed(action, found):
            if action == ESC and driver.screen.view.page == CITY:
                sent_on_city.append(clock())
            real_send(action, found)

        driver.send = timed
        self.enterContext(patch.object(estate_run.EstateRun, '_back', back))
        self.enterContext(patch('src.daily_flow.modules.estate._read_estate', side_effect=read))
        return sent_on_city

    def test_cancelled_reread_does_not_use_a_retry(self):
        # 第一次补按的复读看到已经离开原页，这次不发送。回来以后仍可真正补按两次。
        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 99)
        sent_on_city = self.flicker(driver, clock, 1)
        report, after = self.run_daily(task, clock)
        self.assertEqual(len(sent_on_city), 3)  # 原来的一次，加上真正发出去的两次
        self.assertEqual(driver.sent, [ESC, CITY, '地产', INCOME, ESC] + [ESC] * 3)
        note = report.modules[0].note
        self.assertIn('未确认主菜单（一直停在城中动向，补按 2 次 Esc 没有反应）', note)
        self.assertEqual(report.modules[0].status, ModuleStatus.NOT_RETURNED)
        self.assertEqual(after.runs, 0)

    def test_page_that_keeps_jumping_stops_on_the_step_limit(self):
        # 每次补按前画面都先变了，一下都没发出去：不占次数，到这一步的时限就停，不一直看下去。
        task, driver, clock = self.make([(READY, None)])
        self.lose(driver, CITY, 99)
        sent_on_city = self.flicker(driver, clock, 99)
        report, after = self.run_daily(task, clock)
        self.assertEqual(len(sent_on_city), 1)
        self.assertGreaterEqual(clock() - sent_on_city[0], estate_run.ESC_WAIT)
        self.assertLess(clock() - sent_on_city[0], 13)
        note = report.modules[0].note
        self.assertIn('未确认主菜单（一直停在城中动向，补按 0 次 Esc 没有反应）', note)
        self.assertNotIn('补按 1 次', note)
        self.assertNotIn('补按 2 次', note)
        self.assertEqual(report.modules[0].status, ModuleStatus.NOT_RETURNED)
        self.assertEqual(after.runs, 0)


class StandaloneEntryTests(unittest.TestCase):
    """AutoEstateTask / GameEstateTask 不调用 observe：入页时限到时的新行为（#79 共用改动）。"""

    def entry(self, stop_uncertain):
        run = EstateRun(0, stop_uncertain=stop_uncertain)
        t, keys = 0.0, []
        for page in (HOME, HOME, MENU, MENU, CITY, CITY):
            t += .2
            key = run.tick(View(page), t)
            if key:
                keys.append(key)
        self.assertEqual(keys, [ESC, CITY, '地产'])
        return run, t, keys

    def drive(self, run, t, keys, page, limit=60):
        for _ in range(limit):
            if run.finished:
                break
            t += .55
            key = run.tick(page, t)
            if key:
                keys.append(key)
                break
        return t

    def walk(self, run, t, keys, pages):
        for page in pages:
            for _ in range(2):
                t += .2
                key = run.tick(View(page), t)
                if key:
                    keys.append(key)
        return t

    def test_stable_city_or_menu_at_time_limit_returns(self):
        for stop_uncertain in (False, True):
            for page, rest in ((CITY, (MENU, HOME)), (MENU, (HOME,))):
                with self.subTest(stop_uncertain=stop_uncertain, page=page):
                    run, t, keys = self.entry(stop_uncertain)
                    t = self.drive(run, t, keys, View(page))
                    self.assertEqual(keys[3:], [ESC])
                    self.walk(run, t, keys, rest)
                    self.assertTrue(run.home)
                    self.assertEqual(keys[3:], [ESC] * len(rest))
                    self.assertTrue(run.incomplete_evidence)
                    self.assertNotIn(INCOME, keys)

    def test_home_at_time_limit_counts_as_returned(self):
        for stop_uncertain in (False, True):
            with self.subTest(stop_uncertain=stop_uncertain):
                run, t, keys = self.entry(stop_uncertain)
                self.drive(run, t, keys, View(HOME))
                self.assertTrue(run.finished and run.home)
                self.assertEqual(keys, [ESC, CITY, '地产'])

    def test_unknown_at_time_limit_stops_without_input(self):
        for stop_uncertain in (False, True):
            with self.subTest(stop_uncertain=stop_uncertain):
                run, t, keys = self.entry(stop_uncertain)
                self.drive(run, t, keys, UNKNOWN_VIEW)
                self.assertTrue(run.finished)
                self.assertFalse(run.home)
                self.assertEqual(keys, [ESC, CITY, '地产'])
                self.assertIn('未分类', run.report())
                self.assertIn(TAKEOVER, run.report())


class InspectRejectionTests(unittest.TestCase):
    """estate_reader.inspect：合成 16:9 画面和按区域应答的 OCR 替身。"""

    REGIONS = {
        'panel': (16, 32, 490, 251, 2, False), 'buttons': (238, 385, 811, 660, 1.4, False),
        'left': (20, 10, 380, 230, 2, False), 'right': (1700, 0, 1915, 150, 2, False),
        'side': (22, 246, 482, 512, 1.65, False), 'plan': (810, 10, 1120, 215, 2, False),
        'wallet': (1420, 25, 1740, 110, 2.5, False),
    }

    @classmethod
    def setUpClass(cls):
        try:
            import cv2
            import numpy as np
            from src.estate_reader import inspect
        except ModuleNotFoundError as error:
            if error.name not in ('numpy', 'cv2', 'ok'):
                raise
            raise unittest.SkipTest(f'需要本机 OK 识别环境：{error.name}')
        cls.cv2, cls.np, cls.inspect = cv2, np, staticmethod(inspect)

    def shape(self, region):
        x, y, r, b, zoom, pad = region
        part = self.np.zeros((b - y + (10 if pad else 0), r - x + (20 if pad else 0), 3), self.np.uint8)
        return self.cv2.resize(part, None, fx=zoom, fy=zoom, interpolation=self.cv2.INTER_CUBIC).shape[:2]

    def words(self, **changes):
        words = {
            'panel': [('城市地产', 40, 50, 120, 30), ('当前可领取', 330, 100, 90, 20),
                      ('33', 120, 140, 40, 25), ('0', 350, 140, 20, 25),
                      ('+1/分钟', 110, 180, 80, 20), ('+0/分钟', 330, 180, 80, 20),
                      ('玩家甲UID123456', 300, 40, 150, 20)],
            'side': [('里程碑', 40, 260, 60, 20), ('可获得奖励', 100, 400, 70, 20)],
            'plan': [('计划阶段', 880, 130, 100, 25), ('1', 950, 70, 20, 30)],
            'wallet': [('90', 1500, 50, 40, 22), ('40', 1650, 50, 40, 22)],
        }
        words.update(changes)
        return words

    def image(self, dark=False, flying=False):
        image = self.np.zeros((1080, 1920, 3), self.np.uint8)
        if not dark:
            image[42:88, 107:227] = 255
            image[139:160, 145:221] = 255
        if flying:
            image[165:187, 48:210] = 255
        return image

    def read(self, words):
        table = {}
        for key, region in self.REGIONS.items():
            table[self.shape(region)] = (region, words.get(key, ()))

        def read(part):
            region, found = table.get(part.shape[:2], (None, ()))
            if region is None:
                return []
            x, y, _, _, zoom, _ = region
            return [SimpleNamespace(name=t, x=(ax - x) * zoom, y=(ay - y) * zoom, width=w * zoom,
                                    height=h * zoom, confidence=.99) for t, ax, ay, w, h in found]
        return read

    def check(self, image, words, hits=()):
        features = None
        if hits:
            features = SimpleNamespace(
                check_size=lambda _: True, feature_exists=lambda key: key in hits,
                find_feature=lambda _image, key, **_: [object()] if key in hits else [])
        view, found, logs = self.inspect(image, features, self.read(words))
        for line in logs:
            self.assertNotIn('玩家甲', line)
            self.assertNotIn('UID', line)
        return view, rejection(logs), logs

    def test_ready_and_cooldown_pages_have_no_rejection(self):
        view, reason, logs = self.check(self.image(), self.words())
        self.assertEqual((view.page, view.amount, view.rate, view.stage), (ESTATE, (33, 0), (1, 0), 1))
        self.assertTrue(view.ready)
        self.assertIsNone(reason)
        self.assertEqual(logs, [])
        panel = self.words()['panel']
        cool = [w for w in panel if w[0] != '当前可领取'] + [('04:59后可领取收益', 330, 100, 150, 20)]
        view, reason, _ = self.check(self.image(), self.words(panel=cool))
        self.assertEqual((view.page, view.cooldown, reason), (ESTATE, 299, None))

    def test_each_rejection_category(self):
        panel = self.words()['panel']
        no_ready = [w for w in panel if w[0] != '当前可领取']
        cool_no_rate = [w for w in no_ready if '分钟' not in w[0]] + [('04:59后可领取收益', 330, 100, 150, 20)]
        cases = {
            '相邻非地产页面': (self.image(), self.words(panel=[('其他页面', 40, 50, 120, 30)]), TITLE),
            '标题冲突': (self.image(), self.words(panel=panel + [(CITY, 170, 50, 100, 30)]), MARKER),
            '城中动向无地产入口': (self.image(), self.words(panel=[(CITY, 40, 50, 120, 30)]), ENTRY_MISSING),
            '暗场或弹窗': (self.image(dark=True), self.words(), DIM),
            '收益动画': (self.image(flying=True), self.words(), DIM),
            '无可领取或冷却': (self.image(), self.words(panel=no_ready), INCOME_STATE),
            '可领取与冷却冲突': (self.image(), self.words(
                panel=panel + [('04:59后可领取收益', 330, 120, 150, 10)]), CONFLICT),
            '两个冷却计时': (self.image(), self.words(panel=no_ready + [
                ('04:59后可领取收益', 330, 100, 150, 10), ('03:00后可领取收益', 330, 115, 150, 10)]), CONFLICT),
            '里程碑标题缺失': (self.image(), self.words(side=[('可获得奖励', 100, 400, 70, 20)]), MILESTONE),
            '里程碑重排': (self.image(), self.words(side=[('里程碑', 40, 260, 60, 20)]), MILESTONE),
            '计划阶段缺失': (self.image(), self.words(plan=[('1', 950, 70, 20, 30)]), PLAN),
            '冷却时速率缺失': (self.image(), self.words(panel=cool_no_rate), RATE),
        }
        for name, (image, words, expected) in cases.items():
            with self.subTest(name):
                view, reason, logs = self.check(image, words)
                self.assertEqual(view, UNKNOWN_VIEW)
                self.assertEqual(reason, expected)
                self.assertEqual(logs, [REJECT + expected])

    def test_navigation_markers_conflict(self):
        city_title = self.words(panel=[(CITY, 40, 50, 120, 30)], buttons=[('地产', 470, 570, 60, 20)])
        self.assertEqual(self.check(self.image(), city_title, hits=('estate_menu',))[1], MARKER)
        self.assertEqual(self.check(self.image(), self.words(), hits=('estate_hud',))[1], MARKER)
        self.assertEqual(self.check(self.image(), self.words(), hits=('sp_estate',))[1], None)

    def test_non_16_9_frame(self):
        view, reason, _ = self.check(self.np.zeros((1000, 1000, 3), self.np.uint8), {})
        self.assertEqual((view, reason), (UNKNOWN_VIEW, '画面比例'))

    def test_navigation_pages_unchanged(self):
        city = self.words(panel=[(CITY, 40, 50, 120, 30)], buttons=[('地产', 470, 570, 60, 20)])
        self.assertEqual(self.check(self.image(), city)[:2], (View(CITY), None))
        menu = self.words(panel=[], buttons=[(CITY, 300, 570, 80, 20), ('待办事项', 500, 450, 80, 20),
                                             ('背包', 650, 450, 40, 20)])
        self.assertEqual(self.check(self.image(), menu)[:2], (View(MENU), None))

    def test_menu_with_bag_in_first_row_still_needs_two_other_labels(self):
        buttons = [(CITY, 408, 585, 80, 20), ('背包', 740, 468, 60, 20)]
        words = self.words(panel=[], buttons=buttons)
        self.assertNotEqual(self.check(self.image(), words)[0], View(MENU))
        buttons.append(('城中大事', 408, 468, 80, 20))
        self.assertEqual(self.check(self.image(), words)[0], View(MENU))


if __name__ == '__main__':
    unittest.main()
