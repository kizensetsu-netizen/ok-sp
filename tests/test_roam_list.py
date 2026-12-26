"""#169 城中漫游列表的覆盖说明与翻页。只有画面识别和输入是替身，读屏、网关、记录和回执核验都用真实代码。

列表、任务名、滚动幅度和底部表现均为虚构，不代表游戏的真实样子。"""
import hashlib
import json
from pathlib import Path
import random
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.daily import DONE, READY, TODO, UNKNOWN, Item
from src.daily_flow.actions import WindowLeaseManager, check_task_runtime
from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.frame_gate import FrameGate
from src.daily_flow.modules import roam_paging as paging
from src.daily_flow.modules.pc_ui import TODO_TRAINING, page
from src.daily_flow.modules.reward_ui import CLOSE, ESC, HOME, MENU, OVERLAY, PC, Profile, Snapshot, Target
from src.daily_flow.modules.roam import RoamModule, read_roam
from src.daily_flow.report import DailyReport, result_rows
from src.daily_flow.window_retry import blocked, hard_stop
from tests.test_detective import StageHarness, np

try:
    import cv2
except ImportError:
    cv2 = None

PITCH, FIRST, TOP, BOTTOM = 169, 364, 300, 870     # 行距、首行按钮、列表上下沿（像素）
TIER_Y = {100: 342, 80: 429, 60: 515, 40: 601, 20: 688}
DOWN, UP = paging.DOWN, paging.UP


def todo(name, points=20):
    return SimpleNamespace(name=name, points=points, state=TODO)


def ready(name, points=20):
    return SimpleNamespace(name=name, points=points, state=READY)


def todos(count, start=1):
    return [todo(f'任务{start+i:02}') for i in range(count)]


class World:
    """一份可滚动的虚构列表。reads 给出每帧的真实读屏结果；send 按落点生效，点空也会记下。"""
    pending = None

    def __init__(self, clock, rows, *, total=0, done=(), step=PITCH, start='menu', offset=0, vanish=True, sweep=1):
        self.clock, self.rows, self.total, self.done = clock, list(rows), total, set(done)
        self.step, self.screen, self.offset = step, start, offset
        self.vanish, self.sweep = vanish, sweep      # 领取后行是否消失；一次领取完成几行
        self.sent, self.clicks, self.missed = [], [], []
        self.motion = []                             # 滚动途中的偏移，逐帧消耗
        self.on_scroll = lambda world, count: None   # 返回 'drop' 表示本次滚动无效
        self.on_read = lambda world: None
        self.scrolls = self.reads = 0
        self.unread = set()                          # 读不出名称的行
        self.gate, self.executor = FrameGate(), SimpleNamespace(
            _last_frame_time=0, ocr_lib=lambda _: SimpleNamespace(ocr=lambda crop, det: [[(str(self.total), .99)]]))
        self.info_set = lambda *_: None

    @property
    def limit(self):
        return max(0, PITCH*(len(self.rows)-3))

    def y(self, index):
        return FIRST + PITCH*index - round(self.offset)

    def gifts(self):
        return [t for t in TIER_Y if t <= self.total and t not in self.done]

    # ---- 画面识别替身 ----
    def words(self):
        for index, row in enumerate(self.rows):
            y, full = self.y(index), row.state != TODO
            name = '' if row.name in self.unread else row.name
            label = {READY: '领取', DONE: '已领取', TODO: '前往'}[row.state]
            for text, x, cy in ((name, 650, y-32), (f'进度{int(full)}/1', 615, y+42), (f'+{row.points}', 1335, y),
                                (label, 1542, y)):
                if text and TOP <= cy <= BOTTOM:
                    yield text, x, cy

    def ocr(self, frame, **_):
        height, width = frame.shape[:2]
        return [SimpleNamespace(name=text, x=(x-516)/1129*width-5, y=(cy-285)/581*height-5, width=10, height=10)
                for text, x, cy in self.words()]

    def hit(self, name, x, y, r, b, threshold):
        if name == 'roam_claim':
            found = [self.y(i) for i, row in enumerate(self.rows) if row.state == READY
                     and max(y, TOP) <= self.y(i)-13 and self.y(i)+13 <= min(b, BOTTOM)]
            assert len(found) < 2, '模板应唯一'
            return (1542, found[0]) if found else None
        level = next(t for t, cy in TIER_Y.items() if y < cy < b)
        state = 'gift_done' if level in self.done else 'gift' if level <= self.total else 'gift_locked'
        return (328, TIER_Y[level]) if name == state else None

    def frame(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for index, row in enumerate(self.rows):
            if row.state == READY and TOP < self.y(index) < BOTTOM:
                frame[self.y(index)-13:self.y(index)+14, 1480:1510] = 200
        for level in self.gifts():
            frame[TIER_Y[level]-19:TIER_Y[level]+19, 309:347] = 200
            frame[TIER_Y[level]-29:TIER_Y[level]-13, 344:360] = (30, 30, 230)
        return frame

    def __call__(self):
        self.reads += 1
        self.clock.now += .3
        override = self.on_read(self)
        if self.motion:
            self.offset = self.motion.pop(0)
        self.executor._last_frame_time = self.clock.now
        frame = self.frame()
        self.gate.accept(frame, self.executor)
        if override is not None:
            return override
        if self.screen == 'roam':
            return read_roam(frame, self, self.hit)
        return {'menu': page(MENU, (Target('roam_entry', (559, 481)),)), 'home': page(HOME),
                'overlay': Snapshot(OVERLAY, (Target(CLOSE, (960, 910)),))}[self.screen]

    # ---- 输入替身 ----
    def send(self, action, boxes):
        check_task_runtime(self.task)
        target, = [t for t in boxes if t.key == action]
        self.sent.append(action)
        if action == 'roam_entry':
            self.screen = 'roam'
        elif action == ESC:
            self.screen = 'home'
        elif action == CLOSE:
            self.screen = 'roam'
        elif action in (DOWN, UP):
            self.scroll(1 if action == DOWN else -1)
        elif action == 'footprint_claim':
            level = next(t for t, y in TIER_Y.items() if y == target.point[1])
            assert level in self.gifts()
            self.done.add(level)
            self.screen = 'overlay'
        else:
            self.click(target.point)

    def scroll(self, sign):
        self.scrolls += 1
        if self.on_scroll(self, self.scrolls) == 'drop':
            return
        goal = min(self.limit, max(0, self.offset + sign*self.step))
        if goal != self.offset:   # 先经过两帧途中位置，再停在终点
            self.motion = [self.offset + (goal-self.offset)*part for part in (.35, .7)] + [goal]

    def click(self, point):
        hit = [row for i, row in enumerate(self.rows) if row.state == READY and abs(self.y(i)-point[1]) <= 13]
        if not hit:
            self.missed.append(point)
            return
        taken = [row for row in self.rows[self.rows.index(hit[0]):] if row.state == READY][:self.sweep]
        self.clicks.append(hit[0].name)
        self.total += sum(row.points for row in taken)
        for row in taken:
            row.state = DONE
            if self.vanish:
                self.rows.remove(row)
        self.offset = min(self.offset, self.limit)


@unittest.skipUnless(np is not None and cv2 is not None, '需要 NumPy 和 OpenCV')
class RoamListCase(StageHarness):
    enabled = True

    def setUp(self):
        super().setUp()
        if self.enabled:
            switch = patch.object(paging, 'SCROLL_ENABLED', True)
            switch.start()
            self.addCleanup(switch.stop)

    def fresh(self):
        """子用例之间换一套记录、网关和时钟。"""
        StageHarness.setUp(self)

    def world(self, rows, **options):
        world = World(self.clock, rows, **options)
        world.task = self.task
        return world

    def play(self, world):
        with WindowLeaseManager().acquire() as lease:
            result = RoamModule(Profile(execution_scope=PC)).execute(self.task, lease, self.gateway, world, world)
        self.assertEqual(world.missed, [], '有点击落在没有可领按钮的位置')
        self.assertEqual(len(world.clicks), len(set(world.clicks)), '同一任务点了两次')
        self.assertEqual(world.sent.count('roam_claim'), len(world.clicks))
        return result

    def scrolls(self, world):
        return [key for key in world.sent if key in (DOWN, UP)]

    def assertCoverage(self, result, expected):
        for text in (paging.FINISHED, paging.ENDED, paging.UNCONFIRMED):
            (self.assertIn if text == expected else self.assertNotIn)(text, result.note)


class PagingRuleTests(unittest.TestCase):
    """纯判断，不需要画面。"""

    @staticmethod
    def items(names, state=TODO):
        return tuple(Item(n, '0/1 · 足迹 +20', '前往', state) for n in names)

    def view(self, names, total=40, done=(40, 20), state=TODO, all_read=True):
        return self.roam((total, (), (), done), self.items(names, state), all_read)

    @staticmethod
    def roam(payload, items, all_read=True):
        view = page('reward_roam', paging.scroll_targets(), payload)
        return paging.RoamView(view.page, view.targets, payload, items, all_read)

    def test_switch_is_off_and_no_native_input_accepts_the_scroll_actions(self):
        self.assertIs(paging.SCROLL_ENABLED, False)
        root = Path(__file__).resolve().parents[1] / 'src'
        for name in ('estate_live.py', 'child_session_runtime.py'):
            self.assertNotIn('roam_scroll', (root / name).read_text(encoding='utf8'))

    def test_movement_needs_overlap_and_new_rows(self):
        for before, after, expected in (
                ('甲乙丙', '乙丙丁', paging.MOVED_DOWN), ('甲乙丙', '丙丁戊', paging.MOVED_DOWN),
                ('乙丙丁', '甲乙丙', paging.MOVED_UP), ('甲乙丙', '甲乙丙', paging.SAME),
                ('甲乙丙', '丁戊己', paging.UNCLEAR),     # 没有重叠，可能漏行
                ('甲乙丙', '乙丙', paging.UNCLEAR),       # 只少一行，可能是漏读
                ('甲乙丙', '甲丙乙', paging.UNCLEAR), ('甲乙丙', '丙甲乙', paging.UNCLEAR),
                ('甲乙丙', '乙丁戊', paging.UNCLEAR), ('甲乙丙', '乙乙丁', paging.UNCLEAR),
                ('', '甲', paging.UNCLEAR), ('甲', '', paging.UNCLEAR)):
            with self.subTest(before=before, after=after):
                self.assertEqual(paging.movement(self.items(before), self.items(after))[0], expected)

    def test_identity_ignores_progress_and_state_but_not_goal_or_reward(self):
        def one(value, state=TODO):
            return paging.row_ids((Item('任务甲', value, '', state),))
        base = one('0/2 · 足迹 +20')
        self.assertEqual(base, one('2/2 · 足迹 +20', READY))
        self.assertNotEqual(base, one('0/3 · 足迹 +20'))
        self.assertNotEqual(base, one('0/2 · 足迹 +30'))

    def test_coverage_never_says_done_without_evidence(self):
        full = (100, 80, 60, 40, 20)
        self.assertEqual(paging.coverage(100, full), paging.FINISHED)
        self.assertEqual(paging.coverage(130, full), paging.FINISHED)
        self.assertEqual(paging.coverage(80, full[1:]), paging.UNCONFIRMED)
        self.assertEqual(paging.coverage(100, full[1:]), paging.UNCONFIRMED)
        self.assertEqual(paging.coverage(80, full), paging.UNCONFIRMED)
        self.assertEqual(paging.coverage(80, full[1:], ended=True), paging.ENDED)

    def test_scroll_precondition(self):
        rows, plain = self.items('甲乙'), (40, (), (), (40, 20))
        self.assertTrue(paging.can_scroll(self.roam(plain, rows)))
        for label, view in (('有可领行', self.roam((40, (('甲', 20),), (), (40, 20)), rows)),
                            ('有礼盒', self.roam((40, (), (40,), (20,)), rows)),
                            ('没有缺口', self.roam((100, (), (), (100, 80, 60, 40, 20)), rows)),
                            ('没有行', self.roam(plain, ())), ('重名', self.roam(plain, self.items('甲甲'))),
                            ('待领取', self.roam(plain, self.items('甲', READY))),
                            ('未知', self.roam(plain, self.items('甲', UNKNOWN))),
                            ('有行未读', self.roam(plain, rows, all_read=False)),
                            ('普通读数', page('reward_roam', (), plain))):
            with self.subTest(label):
                self.assertFalse(paging.can_scroll(view))

    def drive(self, *pages, from_top=True, claims=0):
        state = paging.Paging(from_top=from_top, clock=lambda: 0)
        steps, current = [], self.view(pages[0])
        for names in pages[1:]:
            steps.append(state.step(current, claims))
            after = self.view(names)
            if not state.landed(current, after):
                break
            current = after
        return state, steps

    TRIP = ('甲乙丙', '乙丙丁', '乙丙丁', '乙丙丁', '甲乙丙', '乙丙丁', '乙丙丁', '乙丙丁')

    def test_end_needs_two_still_scrolls_on_both_sides_of_the_round_trip(self):
        state, steps = self.drive(*self.TRIP)
        self.assertTrue(state.ended)
        self.assertEqual(steps, [DOWN, DOWN, DOWN, UP, DOWN, DOWN, DOWN])
        self.assertIsNone(state.step(self.view('乙丙丁'), 0))
        for label, pages in (('只有不动', ('乙丙丁',)*5), ('翻回后只有一次不动', self.TRIP[:-1]),
                             ('翻回后到了别的页', (*self.TRIP[:5], '丙丁戊', '丙丁戊')),
                             ('翻回后仍能下翻', (*self.TRIP[:7], '丙丁戊')),
                             ('上翻后翻不回来', (*self.TRIP[:5], '甲乙丙'))):
            with self.subTest(label):
                self.assertFalse(self.drive(*pages)[0].ended)
        self.assertFalse(self.drive(*self.TRIP, from_top=False)[0].ended)

    def test_ambiguous_rows_void_the_end(self):
        # 只重叠一行时，重名行可以把没重叠的跳页伪装成移动；见过的行又从下方出现也说不清是不是同一行。
        jump = ('甲乙丙', '丙戊己', '丙戊己', '丙戊己', '甲乙丙', '丙戊己', '丙戊己', '丙戊己')
        self.assertFalse(self.drive(*jump)[0].ended)
        again = ('甲乙丙丁', '乙丙丁戊', '丙丁戊甲', '丙丁戊甲', '丙丁戊甲', '乙丙丁戊', '丙丁戊甲', '丙丁戊甲', '丙丁戊甲')
        self.assertFalse(self.drive(*again)[0].ended)
        beyond = ('甲乙丙丁', *['乙丙丁戊']*3, '甲乙丙丁', *['丙丁戊己']*3)     # 翻回时越过了原来的页
        self.assertFalse(self.drive(*beyond)[0].ended)

    def test_still_scrolls_must_be_consecutive(self):
        state, _ = self.drive('甲乙丙', '甲乙丙', '乙丙丁', '乙丙丁')      # 不动、移动、不动
        self.assertEqual(state.step(self.view('乙丙丁'), 0), DOWN)

    def test_change_at_the_bottom_stops_the_proof(self):
        state, _ = self.drive(*self.TRIP[:-1])
        before, after = self.view('乙丙丁'), self.view('乙丙丁', total=60, done=(60, 40, 20))
        state.step(before, 0)
        self.assertFalse(state.landed(before, after))
        self.assertEqual((state.ended, state.reason), (False, '翻页后足迹或礼盒变化'))

    def test_footprint_or_gift_change_voids_the_end_but_keeps_proved_movement(self):
        for after, usable in ((self.view('乙丙丁', total=60, done=(60, 40, 20)), True),
                              (self.view('甲乙丙', total=60, done=(60, 40, 20)), False),
                              (self.view('甲乙丙', done=(20,)), False)):
            state = paging.Paging(from_top=True, clock=lambda: 0)
            before = self.view('甲乙丙')
            state.step(before, 0)
            self.assertEqual(state.landed(before, after), usable)
            self.assertTrue(state.void)

    def test_step_refuses_unread_rows_and_used_up_claims(self):
        state = paging.Paging(from_top=True, clock=lambda: 0)
        self.assertIsNone(state.step(self.view('甲乙丙'), 12))
        self.assertIsNone(state.step(self.view('甲乙丙', all_read=False), 0))
        self.assertEqual((state.scrolls, state.reason), (0, '有任务行未读清'))


class CoverageCauseTests(unittest.TestCase):
    def test_gap_notes_are_partial_and_errors_are_not(self):
        from src.daily_flow.failure import Kind, note_cause
        for note, kind, reason in (
                ('从历练切回城中漫游，还差 60 足迹，可见区域没有可领取的项目，未确认剩余列表，初始 40，礼盒已领 2/5，已回到主菜单，继续下一项',
                 Kind.PARTIAL, '还差 60 足迹，可见区域没有可领取的项目，未确认剩余列表'),
                ('还差 60 足迹，已翻页 5 次，查看过的区域没有可领取的项目，已查到末尾，初始 40',
                 Kind.PARTIAL, '还差 60 足迹，已翻页 5 次，查看过的区域没有可领取的项目，已查到末尾'),
                ('翻页后页面未稳定，未确认剩余列表，本项已停止', Kind.UNRECOGNIZED, '翻页后页面未稳定，未确认剩余列表')):
            with self.subTest(note):
                cause = note_cause(note)
                self.assertEqual((cause.kind, cause.reason), (kind, reason))
        limit = note_cause('达到本轮领取上限，还有 3 项可领任务、60/80/100 档礼盒未领，初始 0，足迹 12，距 100 档还差 88，礼盒已领 0/5')
        self.assertEqual((limit.kind, limit.reason, limit.action),
                         (Kind.PARTIAL, '达到本轮领取上限，还有 3 项可领任务、60/80/100 档礼盒未领', '再运行一次一键日常，继续领取剩余项目'))


class DefaultOffTests(RoamListCase):
    enabled = False

    def test_one_click_takes_both_rows_above_five_checked_gifts(self):
        # 12 月 27 日：第三行「前往」移到首行，左侧五档始终打勾。
        rows = [ready('任务甲', 30), ready('任务乙', 40), todo('任务丙'), todo('任务丁')]
        rows[-1].state = DONE
        world = self.world(rows, total=250, done=TIER_Y, sweep=2)
        result = self.play(world)
        self.assertEqual(world.sent, ['roam_entry', 'roam_claim', ESC])
        self.assertEqual((world.clicks, world.total, world.rows[0].name), (['任务甲'], 320, '任务丙'))
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.COMPLETED, 1))
        self.assertIn('初始 250，足迹 320，已达 100 档，礼盒已领 5/5', result.note)
        self.assertCoverage(result, paging.FINISHED)
        self.assertFalse(self.journal.has_pending())

    def test_first_bonus_alone_cannot_confirm_two_missing_rows(self):
        world = self.world([ready('任务甲', 30), ready('任务乙', 40), todo('任务丙')],
                           total=250, done=TIER_Y, sweep=2)
        def stuck(w):
            if w.clicks:
                w.total = 280
        world.on_read = stuck
        result = self.play(world)
        self.assertEqual(world.sent, ['roam_entry', 'roam_claim'])
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.UNCERTAIN, 0))
        self.assertIn('足迹差额 +30，消失 2 行合计 +70', result.note)
        self.assertTrue(self.journal.has_pending())

    def test_no_claim_above_open_rows_needs_no_scroll(self):
        world = self.world(todos(5), total=40, done=(40, 20))
        result = self.play(world)
        self.assertEqual(world.sent, ['roam_entry', ESC])
        self.assertEqual(result.status, ModuleStatus.PARTIAL)
        self.assertCoverage(result, paging.ENDED)
        self.assertIn('还差 60 足迹，可见区域没有可领取的项目，已查到末尾', result.note)
        self.assertNotIn('翻页', result.note)

    def test_first_complete_row_or_checked_row_is_enough(self):
        for unread, checked, expected in (
                ({'任务01'}, False, paging.UNCONFIRMED),
                ({'任务02'}, False, paging.ENDED),
                ({'任务01'}, True, paging.ENDED),
                ({'任务01', '任务02', '任务03'}, False, paging.UNCONFIRMED)):
            with self.subTest(unread=unread, checked=checked):
                world = self.world(todos(3), total=40, done=(40, 20))
                world.unread = unread
                if checked:
                    world.rows[-1].state = DONE
                self.assertCoverage(self.play(world), expected)
                self.assertEqual(world.sent, ['roam_entry', ESC])

    def test_half_rows_do_not_prove_the_end(self):
        # 顶部半行缺名称或只剩进度。只看中间第一条完整行。
        for offset in (40, 75):
            for unread, expected in ((set(), paging.ENDED), ({'任务02'}, paging.UNCONFIRMED)):
                with self.subTest(offset=offset, unread=unread):
                    world = self.world(todos(4), offset=offset, total=40, done=(40, 20))
                    world.unread = unread
                    self.assertCoverage(self.play(world), expected)
                    self.assertEqual(world.sent, ['roam_entry', ESC])

    def test_missing_first_progress_does_not_promote_the_second_row(self):
        world = self.world(todos(3), total=40, done=(40, 20))
        words = list(world.words())
        world.words = lambda: [w for w in words if w[2] != FIRST+42]
        self.assertCoverage(self.play(world), paging.UNCONFIRMED)
        self.assertEqual(world.sent, ['roam_entry', ESC])

    def test_claim_below_open_row_invalidates_order_even_after_reordering(self):
        for total, done, gifts in ((0, (), ['footprint_claim', CLOSE]), (250, TIER_Y, [])):
            with self.subTest(total=total):
                world = self.world([todo('任务甲'), ready('任务乙'), todo('任务丙')], total=total, done=done)
                result = self.play(world)
                self.assertEqual(world.sent, ['roam_entry', 'roam_claim', *gifts, ESC])
                self.assertCoverage(result, paging.UNCONFIRMED)
                self.assertFalse(self.journal.has_pending())

    def test_reader_delivers_no_rows_or_scroll_targets(self):
        world = self.world(todos(5), total=40, done=(40, 20), start='roam')
        view = world()
        self.assertEqual(view.payload, (40, (), (), (40, 20)))
        self.assertEqual([t.key for t in view.targets], [ESC])
        with patch.object(paging, 'SCROLL_ENABLED', True):     # 同一画面，打开后才有
            self.assertEqual([t.key for t in world().targets], [ESC, DOWN, UP])

    def test_finished_runs_keep_their_status(self):
        cases = ((self.world(todos(3), total=100, done=TIER_Y), ModuleStatus.SKIPPED_NO_WORK),
                 (self.world([ready('可领', 20), *todos(2)], total=80, done=(80, 60, 40, 20)), ModuleStatus.COMPLETED))
        for world, status in cases:
            with self.subTest(status=status):
                result = self.play(world)
                self.assertEqual(result.status, status)
                self.assertCoverage(result, paging.FINISHED)

    def test_one_click_also_takes_finished_rows_below_the_list(self):
        # 五行可领，只看得到三行；点一次全部领走，足迹比可见行合计多 40。
        world = self.world([ready(f'可领{i}') for i in range(5)] + todos(3), total=0, sweep=9)
        result = self.play(world)
        self.assertEqual((world.clicks, world.total), (['可领0'], 100))
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.COMPLETED, 6))
        self.assertIn('列表下方的任务也一起领了（足迹多 40）', result.note)
        self.assertFalse(self.journal.has_pending())

    def test_claims_then_open_row_confirms_the_end_with_a_gap(self):
        world = self.world([ready('可领', 20), *todos(3)], total=0)
        result = self.play(world)
        self.assertEqual(world.sent, ['roam_entry', 'roam_claim', 'footprint_claim', CLOSE, ESC])
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.PARTIAL, 2))
        self.assertCoverage(result, paging.ENDED)

    def headline(self, *results):
        report = DailyReport.create()
        report.modules += results
        report.finish('partial')
        return report.to_observation().headline

    def test_claim_limit_names_what_is_left_and_says_run_again(self):
        for points, total, done, left in ((1, 0, (), '3 项可领任务'), (5, 40, (40, 20), '60/80/100 档礼盒')):
            with self.subTest(left):
                self.fresh()
                world = self.world([ready(f'可领{i:02}', points) for i in range(15 if points == 1 else 12)]
                                   + todos(4), total=total, done=done)
                result = self.play(world)
                self.assertEqual(len(world.clicks), 12)
                self.assertEqual(world.sent, ['roam_entry', *['roam_claim']*12, ESC])
                self.assertEqual(result.status, ModuleStatus.PARTIAL)
                self.assertNotIn(paging.UNCONFIRMED, result.note)
                self.assertEqual(self.headline(result), f'一键日常 · 城中漫游/足迹｜部分完成：达到本轮领取上限，还有 {left}未领'
                                 '｜建议：再运行一次一键日常，继续领取剩余项目')

    def test_limit_with_rows_and_gifts_lists_both(self):
        world = self.world([ready(f'可领{i:02}', 2) for i in range(15)], total=0)
        self.assertIn('还有 3 项可领任务、20 档礼盒未领', self.play(world).note)

    def test_real_failure_in_another_module_leads_the_headline(self):
        roam = self.play(self.world(todos(4), total=40, done=(40, 20)))
        def other(status, note, **fields):
            return ModuleResult('detective', status, '侦探行令', EvidenceLevel.PC_TEST, 1, 0, True, note, **fields)
        failed = other(ModuleStatus.FAILED, '持续未识别页面，已回主界面，可继续下一项')
        for order in ((roam, failed), (failed, roam)):
            self.assertIn('侦探行令｜页面未识别：持续未识别页面', self.headline(*order))
        doubtful = other(ModuleStatus.UNCERTAIN, '领取结果不明，未重试')
        self.assertIn('侦探行令｜提交结果不明', self.headline(roam, failed, doubtful))
        self.assertIn('城中漫游/足迹｜部分完成', self.headline(roam, other(ModuleStatus.COMPLETED, '')))
        report = DailyReport.create()                    # 真正停下整轮的项仍排第一
        report.modules += [failed, roam]
        report.notes.append('城中漫游/足迹 未确认返回主界面，停止后续自动模块。')
        report.finish('not_returned')
        self.assertIn('城中漫游/足迹｜页面未识别：未确认返回主界面', report.to_observation().headline)

    def random_run(self, seed):
        """一组可重现的随机列表。返回动作、坐标、状态、记录、读取次数和时钟的摘要，不含说明文字。"""
        self.fresh()
        pick = random.Random(seed)
        total = pick.choice([0, 20, 40, 45, 60, 80, 95, 100, 120])
        tiers = [t for t in TIER_Y if t <= total]
        rows = [pick.choice([todo, ready])(f'任务{i:02}', pick.choice([1, 5, 10, 20, 40])) for i in range(pick.randint(1, 16))]
        world = self.world(rows, total=total, done=tiers if pick.random() < .6 else tiers[1:],
                           start=pick.choice(['menu', 'roam']), offset=pick.choice([0, 0, 0, 40, 85, PITCH]),
                           vanish=pick.random() < .6, sweep=pick.choice([1, 1, 2]))
        fault, at = pick.choice(['']*5 + ['unknown', 'blocked', 'hard']), pick.randint(1, 40)
        def disturb(w):
            if fault == 'unknown' and at <= w.reads < at+4:
                return Snapshot()
            if w.reads == at and fault in ('blocked', 'hard'):
                raise (blocked if fault == 'blocked' else hard_stop)('已停止输入。')
        world.on_read = disturb
        if pick.random() < .15:
            self.gateway.deadline = self.clock() + pick.randint(3, 40)
        sent, send = [], world.send
        def spy(action, boxes):
            sent.append((action, [t.point for t in boxes if t.key == action]))
            send(action, boxes)
        world.send = spy
        with WindowLeaseManager().acquire() as lease:
            result = RoamModule(Profile(execution_scope=PC)).execute(self.task, lease, self.gateway, world, world)
        facts = (sent, result.status.value, result.actions, result.verified_actions, result.returned_home,
                 self.journal.has_pending(), world.reads, round(self.clock(), 2))
        return hashlib.sha256(repr(facts).encode()).hexdigest()[:12]

    def test_default_path_matches_the_recorded_baseline(self):
        # 基线由 #171 合入前的 main（b6270ac）生成；只比较输入和结果，不比较说明文字。
        # 只有序号 24 后来更新过：可见的最后一行可领，点一次连同看不到的下一行一起领走，原来停下，现在确认到账。
        # 有意改变漫游默认行为时，核对差异后在旧、新源码上各跑一次 random_run 再更新。
        golden = json.loads(Path(__file__).with_name('roam_list_golden.json').read_text(encoding='utf8'))
        self.assertEqual(len(golden), 80)
        self.assertEqual([i for i, digest in enumerate(golden) if self.random_run(i) != digest], [])

    def test_daily_report_shows_coverage_in_every_view(self):
        unread = self.world(todos(4), total=0, start='roam')
        unread.unread.add('任务01')
        for world, expected in ((unread, paging.UNCONFIRMED),
                                (self.world(todos(4), total=0, start='roam'), paging.ENDED),
                                (self.world(todos(3), total=100, done=TIER_Y), paging.FINISHED)):
            with self.subTest(expected):
                report = DailyReport.create()
                report.modules.append(self.play(world))
                report.finish('partial')
                self.assertIn(expected, dict(result_rows(report))['结果 · 城中漫游/足迹'])
                view = report.to_observation()
                self.assertIn(expected, view.items[0].evidence)
                self.assertIn(expected, view.detail)
                self.assertIn(expected, report.as_dict()['modules'][0]['note'])
                if expected == paging.UNCONFIRMED:      # 首行说明缺口和下一步，不写成故障
                    self.assertEqual(view.headline, '一键日常 · 城中漫游/足迹｜部分完成：还差 100 足迹，可见区域没有可领取的项目，'
                                     '未确认剩余列表｜建议：在游戏内打开城中漫游，手动下翻查看是否还有可领任务')
                elif expected == paging.ENDED:
                    self.assertIn('已查到末尾｜建议：需要时手动完成任务补足足迹', view.headline)
                else:
                    self.assertIn('已核验 0 项', view.headline)


class PagingFlowTests(RoamListCase):
    def test_claimable_row_below_is_claimed_at_its_new_position(self):
        world = self.world([*todos(4), ready('下方可领', 20), *todos(2, 5)], total=40, done=(40, 20))
        points, send = [], world.send
        def spy(action, boxes):
            points.extend(t.point for t in boxes if t.key == action == 'roam_claim')
            send(action, boxes)
        world.send = spy
        result = self.play(world)
        self.assertEqual(world.clicks, ['下方可领'])
        self.assertEqual(points, [(1542, 702)])
        self.assertEqual(world.sent[:4], ['roam_entry', DOWN, DOWN, 'roam_claim'])
        self.assertEqual((world.total, result.verified_actions), (60, 2))     # 一行加一档礼盒，翻页不计
        self.assertEqual(result.status, ModuleStatus.PARTIAL)
        self.assertCoverage(result, paging.UNCONFIRMED)                       # 翻页后领取过，不再认末尾
        self.assertTrue(result.returned_home)

    def test_visible_rows_and_gifts_come_before_any_scroll(self):
        world = self.world([ready('首屏可领', 20), *todos(4)], total=40, done=(20,))
        self.play(world)
        first = world.sent.index(DOWN)
        self.assertEqual(world.sent[:first], ['roam_entry', 'roam_claim', 'footprint_claim', CLOSE,
                                              'footprint_claim', CLOSE])

    def test_end_is_reported_only_after_round_trip_and_stops_scrolling(self):
        world = self.world(todos(5), total=40, done=(40, 20))
        result = self.play(world)
        self.assertEqual(world.sent, ['roam_entry', *[DOWN]*4, UP, *[DOWN]*3, ESC])
        self.assertCoverage(result, paging.ENDED)
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.PARTIAL, 0))
        self.assertTrue(result.returned_home)

    def test_taking_over_an_open_list_never_claims_the_end(self):
        world = self.world(todos(5), total=40, done=(40, 20), start='roam', offset=PITCH)
        result = self.play(world)
        self.assertEqual(self.scrolls(world), [DOWN, DOWN])
        self.assertCoverage(result, paging.UNCONFIRMED)

    def test_ineffective_scroll_is_bounded_and_unconfirmed(self):
        # 列表一开始就不动；以及动过之后滚动失效：都不能当作末尾。
        for label, working, expected in (('从未移动', 0, [DOWN, DOWN, UP]), ('中途失效', 1, [DOWN, DOWN, DOWN, UP])):
            with self.subTest(label):
                world = self.world(todos(8), total=40, done=(40, 20))
                world.on_scroll = lambda w, n: 'drop' if n > working else None
                result = self.play(world)
                self.assertEqual(self.scrolls(world), expected)
                self.assertCoverage(result, paging.UNCONFIRMED)
                self.assertIn('翻页后列表未移动', result.note)
                self.assertTrue(result.returned_home)

    def test_dropped_scrolls_do_not_hide_later_rows(self):
        for dropped, clicked in (((2,), True), ((2, 5), True), ((2, 3), True), ((2, 3, 6), True)):
            with self.subTest(dropped=dropped):
                world = self.world([*todos(6), ready('下方可领')], total=40, done=(40, 20))
                world.on_scroll = lambda w, n: 'drop' if n in dropped else None
                result = self.play(world)
                self.assertEqual(world.clicks == ['下方可领'], clicked)
                self.assertCoverage(result, paging.UNCONFIRMED)

    def test_entry_through_the_training_tab_never_claims_the_end(self):
        world = self.world([ready('上方可领'), *todos(6)], total=40, done=(40, 20), start='roam', offset=2*PITCH)
        landing = page(TODO_TRAINING, (Target('roam_tab', (380, 240)),))
        world.on_read = lambda w: None if 'roam_tab' in w.sent else landing if 'roam_entry' in w.sent else page(
            MENU, (Target('roam_entry', (559, 481)),))
        send = world.send
        world.send = lambda action, boxes: world.sent.append(action) if action == 'roam_tab' else send(action, boxes)
        result = self.play(world)
        self.assertIn(DOWN, world.sent)
        self.assertCoverage(result, paging.UNCONFIRMED)

    def test_repeated_row_with_an_oversized_scroll_never_claims_the_end(self):
        rows = [todo('甲'), todo('乙'), todo('丙'), ready('藏'), todo('丁'), todo('丙'), todo('戊'), todo('己')]
        world = self.world(rows, total=40, done=(40, 20), step=5*PITCH)
        result = self.play(world)
        self.assertCoverage(result, paging.UNCONFIRMED)

    def test_flicker_in_an_unrelated_row_does_not_affect_the_receipt(self):
        for always in (False, True):
            with self.subTest(always=always):
                self.fresh()
                other = todo('任务己')
                world = self.world([ready('可领'), other, todo('任务庚')], total=40, done=(40, 20))
                def flicker(w):
                    if always or w.clicks:
                        other.name = '任务己' if w.reads % 2 else '任务已'
                world.on_read = flicker
                result = self.play(world)
                self.assertEqual(world.sent, ['roam_entry', 'roam_claim', 'footprint_claim', CLOSE, ESC])
                self.assertEqual((result.status, result.verified_actions), (ModuleStatus.PARTIAL, 2))
                self.assertIn('还差 40 足迹，可见任务行的读数不稳定，未确认剩余列表', result.note)

    def test_rows_must_settle_again_after_a_claim(self):
        rows = [*todos(3), ready('下方可领'), *todos(4, 4)]
        world = self.world(rows, total=40, done=(40, 20))
        def flicker(w):
            if w.clicks:
                rows[2].name = '任务03' if w.reads % 2 else '任务曰3'
        world.on_read = flicker
        result = self.play(world)
        self.assertEqual(self.scrolls(world), [DOWN])
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.PARTIAL, 2))
        self.assertIn('可见任务行的读数不稳定，未确认剩余列表', result.note)

    def test_paging_rows_never_enter_equality_or_payload(self):
        world = self.world(todos(5), total=40, done=(40, 20), start='roam')
        first = world()
        world.rows[1].name = '任务已'
        second = world()
        self.assertEqual(first, second)
        self.assertNotEqual(first.listing, second.listing)
        self.assertFalse(paging.same_list(first, second))
        self.assertEqual(first.payload, (40, (), (), (40, 20)))

    def test_bounce_back_is_not_movement(self):
        # 露出可领行两帧后弹回：两帧相同不算停稳，前面途中的帧也不能凑数。
        for motion in ([80, PITCH, PITCH, 80, 0], [40, 80, PITCH, PITCH, 0]):
            with self.subTest(motion=motion):
                world = self.world([*todos(3), ready('下方可领')], total=40, done=(40, 20))
                def bounce(w, n):
                    w.motion = list(motion)
                    return 'drop'
                world.on_scroll = bounce
                result = self.play(world)
                self.assertEqual(world.clicks, [])
                self.assertEqual(self.scrolls(world), [DOWN, DOWN, UP])
                self.assertCoverage(result, paging.UNCONFIRMED)

    def test_late_bounce_after_settling_is_caught_before_the_click(self):
        world = self.world([*todos(3), ready('下方可领')], total=40, done=(40, 20))
        def bounce(w, n):
            w.motion = [PITCH]*paging.SETTLE_FRAMES + [0]
            return 'drop'
        world.on_scroll = bounce
        self.play(world)
        self.assertNotIn('roam_claim', world.sent)
        self.assertFalse(self.journal.has_pending())

    def test_half_rows_are_never_clicked(self):
        # 底部：滚动只露出可领行的一部分，进度行被截断或按钮低于允许范围。110 像素时整行可见，作为正例。
        for step, clicked in ((12, []), (30, []), (60, []), (85, []), (110, ['半行可领'])):
            with self.subTest(step=step):
                world = self.world([*todos(3), ready('半行可领'), *todos(3, 4)], total=40, done=(40, 20), step=step)
                world.on_scroll = lambda w, n: 'drop' if n > 1 else None
                result = self.play(world)
                self.assertEqual(world.clicks, clicked)
                self.assertCoverage(result, paging.UNCONFIRMED)
        # 顶部：按钮贴着上沿、只剩按钮文字，或只剩进度行。
        for offset, clicked in ((40, []), (60, []), (70, []), (0, ['半行可领'])):
            with self.subTest(offset=offset):
                world = self.world([ready('半行可领'), *todos(5)], total=40, done=(40, 20), start='roam', offset=offset)
                world.on_scroll = lambda w, n: 'drop'
                self.play(world)
                self.assertEqual(world.clicks, clicked)

    def test_half_row_with_a_visible_button_label_makes_the_page_unknown(self):
        world = self.world([ready('半行可领'), *todos(5)], total=40, done=(40, 20), start='roam', offset=60)
        self.assertEqual(world(), Snapshot())

    def test_jump_without_overlap_uses_no_coordinate(self):
        world = self.world([*todos(4), ready('下方可领'), *todos(4, 5)], total=40, done=(40, 20), step=PITCH*4)
        result = self.play(world)
        self.assertEqual((world.clicks, self.scrolls(world)), ([], [DOWN]))
        self.assertIn('翻页后列表变化无法核对', result.note)
        self.assertCoverage(result, paging.UNCONFIRMED)

    def test_row_turning_claimable_without_movement_is_left_alone(self):
        rows = todos(5)
        world = self.world(rows, total=40, done=(40, 20))
        def turn(w, n):
            rows[1].state = READY
            return 'drop'
        world.on_scroll = turn
        result = self.play(world)
        self.assertEqual((world.clicks, self.scrolls(world)), ([], [DOWN]))
        self.assertCoverage(result, paging.UNCONFIRMED)

    def test_unread_row_blocks_scrolling(self):
        world = self.world(todos(5), total=40, done=(40, 20))
        world.unread.add('任务02')
        result = self.play(world)
        self.assertEqual(self.scrolls(world), [])
        self.assertIn('有任务行未读清', result.note)

    def test_unread_last_row_never_becomes_the_end(self):
        world = self.world(todos(5), total=40, done=(40, 20))
        world.unread.add('任务05')
        self.assertCoverage(self.play(world), paging.UNCONFIRMED)

    def test_one_claim_may_finish_several_visible_rows_on_a_later_page(self):
        for vanish in (True, False):
            with self.subTest(vanish=vanish):
                world = self.world([*todos(3), ready('可领甲', 10), ready('可领乙', 10), *todos(3, 4)], total=40,
                                   done=(40, 20), sweep=2, vanish=vanish, step=2*PITCH)
                result = self.play(world)
                self.assertEqual(world.clicks, ['可领甲'])           # 乙已一并完成，不再点
                self.assertEqual((world.total, result.verified_actions), (60, 2))
                self.assertIn('footprint_claim', world.sent)         # 新亮起的 60 档随后领取
                self.assertFalse(self.journal.has_pending())

    def test_claim_that_also_finishes_unseen_rows(self):
        # 甲是可见的最后一行，乙还在画面外：足迹比可见行合计多 10，停稳后确认。
        world = self.world([*todos(3), ready('可领甲', 10), ready('可领乙', 10), *todos(3, 4)], total=40,
                           done=(40, 20), sweep=2)
        result = self.play(world)
        self.assertEqual((world.clicks, world.total, result.verified_actions), (['可领甲'], 60, 2))
        self.assertFalse(self.journal.has_pending())
        # 甲下面还看得到不可领的行，就说不清多出来的从哪来：沿用 #89 的严格核对，保留记录并停手。
        self.fresh()
        world = self.world([ready('可领甲', 10), *todos(3), ready('可领乙', 10)], total=40, done=(40, 20), sweep=2)
        result = self.play(world)
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertEqual(world.sent[-1], 'roam_claim')
        self.assertTrue(self.journal.has_pending())

    def test_claimed_row_reappearing_on_a_later_page_is_not_sent_again(self):
        world = self.world([*todos(3), ready('重现'), *todos(4, 4)], total=40, done=(40, 20), vanish=False)
        def revive(w, n):
            if w.clicks:
                next(r for r in w.rows if r.name == '重现').state = READY
        world.on_scroll = revive
        result = self.play(world)          # play 会核对同一任务只点一次
        self.assertEqual(world.clicks, ['重现'])
        self.assertIn('目标已操作，本轮不再领取', result.note)

    def test_reaching_100_stops_scrolling(self):
        world = self.world([*todos(3), ready('下方可领', 60), *todos(4, 4)], total=40, done=(40, 20))
        result = self.play(world)
        self.assertEqual(self.scrolls(world), [DOWN])
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.COMPLETED, 4))
        self.assertCoverage(result, paging.FINISHED)

    def test_claim_limit_is_shared_by_all_pages(self):
        # 每三行一项可领，领取次数跨页累计；放宽翻页上限，确保先碰到领取上限。
        rows = [row for i in range(15) for row in (todo(f'未完{i:02}', 5), todo(f'未做{i:02}', 5), ready(f'可领{i:02}', 1))]
        world = self.world(rows, total=0, vanish=False)
        with patch.object(paging, 'MAX_SCROLLS', 99), patch.object(paging, 'MAX_SECONDS', 9999):
            result = self.play(world)
        self.assertEqual(len(world.clicks), 12)
        self.assertEqual(result.verified_actions, 12)
        self.assertEqual(world.sent[-2:], ['roam_claim', ESC])     # 用完次数后不再翻页
        self.assertCoverage(result, paging.UNCONFIRMED)

    def test_scroll_count_and_time_are_bounded(self):
        world = self.world(todos(40), total=40, done=(40, 20))
        with patch.object(paging, 'MAX_SECONDS', 9999):
            result = self.play(world)
        self.assertEqual(self.scrolls(world), [DOWN]*12)
        self.assertIn('达到翻页次数上限', result.note)
        self.assertCoverage(result, paging.UNCONFIRMED)
        world = self.world(todos(40), total=40, done=(40, 20))
        with patch.object(paging, 'MAX_SECONDS', 10):
            result = self.play(world)
        self.assertTrue(1 < len(self.scrolls(world)) < 12)
        self.assertIn('达到翻页时限', result.note)

    def test_total_timeout_stops_paging_without_more_input(self):
        world = self.world(todos(40), total=40, done=(40, 20))
        self.gateway.deadline = self.clock() + 12
        result = self.play(world)
        self.assertEqual(world.sent[-1], DOWN)
        self.assertLess(len(self.scrolls(world)), 12)
        self.assertIn('总超时', result.note)
        self.assertFalse(result.returned_home)

    def test_interruption_after_scroll_sends_nothing_more(self):
        for label, error in (('失焦', lambda: blocked('所选窗口不在前台，已停止输入。')),
                             ('接管', lambda: hard_stop('检测到按键或鼠标按下，停止输入。'))):
            with self.subTest(label):
                world = self.world(todos(6), total=40, done=(40, 20))
                fired = []
                def once(w):
                    if w.scrolls and not fired:     # 之后画面照常可读，确认不是靠读不到画面才没有输入
                        fired.append(True)
                        raise error()
                world.on_read = once
                result = self.play(world)
                self.assertEqual(world.sent, ['roam_entry', DOWN])
                self.assertFalse(result.returned_home)
                self.assertNotEqual(result.status, ModuleStatus.COMPLETED)

    def test_unknown_or_covered_page_after_scroll_sends_nothing_more(self):
        for label, view in (('未识别', Snapshot()), ('弹层', Snapshot(OVERLAY, (Target(CLOSE, (960, 910)),)))):
            with self.subTest(label):
                world = self.world(todos(6), total=40, done=(40, 20))
                world.on_read = lambda w: view if w.scrolls else None
                result = self.play(world)
                self.assertEqual(world.sent, ['roam_entry', DOWN])
                self.assertIn('翻页后页面未稳定，未确认剩余列表', result.note)

    def test_pending_record_appearing_blocks_scroll_and_claim(self):
        world = self.world([*todos(3), ready('下方可领')], total=40, done=(40, 20))
        plan = ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_claim', '等待界面回执', mutating=True)
        def leave_record(w):
            if w.scrolls and not self.journal.has_pending():
                self.journal.begin(plan)
        world.on_read = leave_record
        result = self.play(world)
        self.assertEqual(world.sent, ['roam_entry', DOWN])
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertTrue(self.journal.has_pending())

    def test_change_during_scroll_reports_current_numbers_and_claims_lit_gifts(self):
        # 滚动途中别处完成了任务：足迹 60，60 档亮起。翻页本身不计领取，礼盒按原流程领。
        for drop in (False, True):
            with self.subTest(drop=drop):
                self.fresh()
                world = self.world(todos(6), total=40, done=(40, 20))
                def grow(w, n):
                    w.total = 60
                    return 'drop' if drop else None
                world.on_scroll = grow
                result = self.play(world)
                self.assertEqual(world.gifts(), [])
                self.assertEqual(world.sent.count('footprint_claim'), 1)
                self.assertEqual(result.verified_actions, 1)
                self.assertIn('还差 40 足迹', result.note)
                self.assertIn('足迹 60，距 100 档还差 40，礼盒已领 3/5', result.note)
                self.assertCoverage(result, paging.UNCONFIRMED)

    def test_rows_on_an_unproved_page_stay_unclaimed_but_numbers_are_current(self):
        for total, text in ((60, '还差 40 足迹'), (100, '翻页后足迹或礼盒变化，新出现的可领取项目未领')):
            with self.subTest(total=total):
                self.fresh()
                rows = todos(5)
                world = self.world(rows, total=40, done=(40, 20))
                def change(w, n):
                    w.total, rows[1].state = total, READY
                    return 'drop'
                world.on_scroll = change
                result = self.play(world)
                self.assertEqual(world.clicks, [])
                self.assertEqual(result.status, ModuleStatus.PARTIAL)
                self.assertIn(text, result.note)
                self.assertIn(f'足迹 {total}，', result.note)

    def test_driver_without_scroll_support_fails_closed(self):
        world = self.world(todos(6), total=40, done=(40, 20))
        send = world.send
        def native(action, boxes):
            if action in (DOWN, UP):
                raise RuntimeError('不支持的日常输入')
            send(action, boxes)
        world.send = native
        result = self.play(world)
        self.assertEqual(self.scrolls(world), [])
        self.assertEqual(result.status, ModuleStatus.FAILED)
        self.assertFalse(self.journal.has_pending())


if __name__ == '__main__':
    unittest.main()
