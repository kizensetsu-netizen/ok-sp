"""一键日常做完后接着跑勾上的单独任务。只用替身，不启动任务，不碰游戏。"""
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

from src.daily_flow import daily_order, extras
from src.daily_flow.actions import ActionGateway
from src.daily_flow.contracts import EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.failure import Failure, Kind, known_cause
from src.daily_flow.journal import ActionJournal
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.report import DailyReport, result_rows
from src.daily_flow.window_retry import INTERRUPTIONS

HAS_OK = all(importlib.util.find_spec(name) for name in ('ok', 'numpy', 'PySide6'))
COFFEE, IDLE, VINE, STREET, HOTEL, BOUNTY = extras.TASKS


def ending(kind, reason='原因', pending=False):
    return Failure('任务', '步骤', kind, reason, pending=pending)


class Extra:
    """一个单独任务的替身：run() 时记下名字，按给定的方式结束。"""
    def __init__(self, key, log, end):
        self.__class__ = type(extras.TASKS[key], (Extra,), {})
        self.key, self.log, self.end, self.outcome, self.within = key, log, end, None, None

    def run(self):
        self.log.append(self.key)
        self.seen = self.within
        if callable(self.end):
            self.end(self)
        else:
            self.outcome = self.end


class ExtraTests(unittest.TestCase):
    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        self.log, self.away, self.leaves = [], 0, []
        self.real_go_home = extras.go_home
        self.enterContext(patch.object(extras, 'go_home', self.go_home))
        self.report = DailyReport.create().finish('completed')
        self.report.modules.append(ModuleResult('mail', ModuleStatus.COMPLETED, '邮件', EvidenceLevel.LIVE_VERIFIED))

    def go_home(self, _daily, leave=True):
        self.log.append('回大世界')
        self.leaves.append(leave)
        if self.away:
            self.away -= 1
            if not self.away:
                raise RuntimeError('没有认出能退回大世界的画面')

    def daily(self, **ends):
        ends = {**dict.fromkeys(extras.TASKS, ending(Kind.FINISHED)), **ends}
        self.tasks = {key: Extra(key, self.log, end) for key, end in ends.items()}
        daily = NS(executor=NS(onetime_tasks=[NS(), *self.tasks.values()]), manual_daily=True, info={}, running=True,
                   config=dict.fromkeys(extras.TASKS, True), check_runtime=MagicMock())
        daily.info_set = daily.info.__setitem__
        daily_order.forget(daily)
        daily_order.follow(daily, self.report, [NS(module_id='mail')])
        return daily

    def rows(self):
        return {key.removeprefix('结果 · '): value for key, value in result_rows(self.report)[1:]}

    def test_each_runs_with_its_own_task_between_returns_to_the_world(self):
        daily = self.daily()
        self.assertTrue(extras.run(daily, self.report, [HOTEL, VINE]))
        self.assertEqual(self.log, ['回大世界', HOTEL, '回大世界', VINE, '回大世界'])
        self.assertEqual(self.rows(), {'邮件': '已完成', HOTEL: '已完成：原因', VINE: '已完成：原因'})     # 写明是怎么结束的
        self.assertEqual((self.report.overall_status, self.report.returned_home), ('completed', True))
        self.assertIs(self.tasks[HOTEL].seen, daily)        # 跑的时候知道自己在日常里，不单独弹窗
        self.assertIsNone(self.tasks[HOTEL].within)

    def test_recovered_window_allows_later_extra(self):
        from src.daily_flow.window_retry import WindowRetry, blocked
        def recover(task):
            def capture():
                if not retry.count:
                    raise blocked('失焦', (20, 30))
                return ending(Kind.VERIFIED)
            retry = WindowRetry(MagicMock())
            task.outcome = retry.read(capture)
            self.assertEqual(retry.count, 1)

        self.assertTrue(extras.run(self.daily(**{COFFEE: recover}), self.report, [COFFEE, VINE]))
        self.assertIn(VINE, self.log)
        self.assertFalse(extras.stopped(self.report))
        self.assertIsNone(INTERRUPTIONS.blocked_point)

    @unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
    def test_home_confirmed_after_interrupted_esc_continues_extras(self):
        from src.daily_flow.modules.go_home import HOME, MENU, HomeRun
        from src.daily_flow.window_retry import blocked, hard_stop, wait_until_ready

        for state in ('恢复', '持续失焦', 'F10', '再次遮挡'):
            with self.subTest(state=state):
                INTERRUPTIONS.clear()
                self.log.clear()
                report = DailyReport.create().finish('completed')
                daily = self.daily(**{COFFEE: ending(Kind.UNCLEAR)})
                daily.sleep = MagicMock()
                daily.main_page = lambda frame, mode: frame
                daily.executor.interaction = MagicMock()
                native = daily.executor.interaction.foreground_input.return_value

                def interrupted(guard):
                    raise blocked('所选窗口不在前台')

                def probe():
                    if now[0] == 1:
                        if state == 'F10':
                            hard_stop('F10')
                        elif state == '再次遮挡':
                            blocked('新遮挡')
                    return '失焦' if state == '持续失焦' else None

                now = [0.]
                def wait(lease, gateway):
                    return wait_until_ready(probe, check=lease.assert_valid, clock=lambda: now[0],
                                            sleep=lambda delay: now.__setitem__(0, now[0]+delay), timeout=3)

                daily.wait_window_ready = wait
                native.send_reward_esc.side_effect = interrupted
                pages = [HOME, HOME, MENU, MENU, HOME, HOME, HOME, HOME, HOME, HOME]
                with patch.object(extras, 'go_home', self.real_go_home), \
                        patch.object(HomeRun, 'frame', side_effect=pages), \
                        patch('src.daily_flow.page_run.loading_percent', return_value=None):
                    self.assertEqual(extras.run(daily, report, [COFFEE, VINE]), state == '恢复')
                native.send_reward_esc.assert_called_once()
                self.assertGreaterEqual(now[0], 2)
                self.assertEqual(self.log, [COFFEE, VINE] if state == '恢复' else [COFFEE])
                if state == '恢复':
                    self.assertEqual(report.overall_status, 'partial')
                    self.assertIsNone(INTERRUPTIONS.blocked)
                elif state == 'F10':
                    self.assertEqual(INTERRUPTIONS.hard_stop, 'F10')
                elif state == '再次遮挡':
                    self.assertEqual(INTERRUPTIONS.blocked, '新遮挡')

    def test_manual_retry_only_resolves_its_own_block(self):
        from src.daily_flow.window_retry import WindowRetry, blocked, hard_stop
        retry = WindowRetry(MagicMock())
        retry.pause(blocked('失焦'))
        retry.clear()
        self.assertFalse(extras.stopped(self.report))
        retry.pause(blocked('失焦'))
        blocked('失焦', (30, 40))
        hard_stop('F10')
        retry.clear()
        self.assertEqual(INTERRUPTIONS.blocked_point, (30, 40))
        self.assertEqual(INTERRUPTIONS.hard_stop, 'F10')

    def test_one_that_could_not_finish_does_not_hold_up_the_next(self):
        def broken(task):
            task.outcome = ending(Kind.UNRECOGNIZED, '没有认出旅馆大厅')
            raise RuntimeError('没有认出旅馆大厅')
        self.assertTrue(extras.run(self.daily(**{HOTEL: broken, COFFEE: ending(Kind.NOT_RUN, '行程不足')}), self.report,
                                   [HOTEL, COFFEE, VINE]))
        self.assertEqual([key for key in self.log if key in extras.TASKS], [HOTEL, COFFEE, VINE])
        rows = self.rows()
        self.assertIn('没有认出旅馆大厅', rows[HOTEL])
        self.assertIn('行程不足', rows[COFFEE])
        self.assertEqual((rows[VINE], self.report.overall_status), ('已完成：原因', 'partial'))
        self.assertEqual(self.leaves, [True, False, False, True])       # 没有正常结束的，停在结算页就留给用户

    def test_everything_after_a_real_stop_is_left_alone(self):
        def manual(task):
            INTERRUPTIONS.hard_stop = '已按 F10 停止'
            task.outcome = ending(Kind.TAKEOVER, '已按 F10 停止')
            raise RuntimeError('已按 F10 停止')
        for name, end in (('F10', manual), ('结果不明', ending(Kind.UNCLEAR, pending=True)),
                          ('没有结果', lambda task: None), ('说不清的错误', lambda task: 1/0)):
            with self.subTest(name):
                self.setUp()
                self.assertFalse(extras.run(self.daily(**{HOTEL: end}), self.report, [HOTEL, COFFEE, VINE]))
                self.assertEqual(self.log, ['回大世界', HOTEL])     # 没有再动画面
                rows = self.rows()
                self.assertTrue(rows[COFFEE].startswith('未开始') and rows[VINE].startswith('未开始'), rows)

    def test_unclear_needs_world_and_no_interruption(self):
        for stop in ('', '失焦', '未返回', '手动接管'):
            with self.subTest(stop=stop):
                self.setUp()
                def end(task):
                    task.outcome = ending(Kind.UNCLEAR)
                    if stop == '失焦':
                        INTERRUPTIONS.blocked = stop
                    if stop == '手动接管':
                        INTERRUPTIONS.hard_stop = stop
                self.away = 2 if stop == '未返回' else 0
                daily = self.daily(**{BOUNTY: end})
                self.assertEqual(extras.run(daily, self.report, [BOUNTY, VINE]), not stop)
                self.assertEqual(VINE in self.log, not stop)
                if not stop:
                    self.assertEqual(self.report.overall_status, 'partial')
                    self.assertIn('结果未确认', self.rows()[BOUNTY])

    def test_unclear_for_each_registered_extra_and_route_tasks(self):
        # 采集和刷怪分支尚未并入本清单，按注册后的入口模拟，同样走通用队列。
        route_tasks = {'自动采集': 'GatherTask', '自动刷怪物材料': 'MonsterTask'}
        route_ids = {'自动采集': 'extra_gather', '自动刷怪物材料': 'extra_monster'}
        with patch.dict(extras.TASKS, route_tasks), patch.dict(extras.IDS, route_ids), \
                patch.dict(daily_order.EXTRAS, {v: k for k, v in route_ids.items()}):
            for key in extras.TASKS:
                with self.subTest(key=key):
                    self.setUp()
                    daily = self.daily(**{key: ending(Kind.UNCLEAR)})
                    later = COFFEE if key != COFFEE else BOUNTY
                    self.assertTrue(extras.run(daily, self.report, [key, later]))
                    self.assertEqual([k for k in self.log if k in extras.TASKS], [key, later])
                    self.assertEqual(self.report.overall_status, 'partial')

    @unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
    def test_record_handoff_with_two_more_extras(self):
        """交接时始终是大世界，只验证记录处理。结算页和选牌页另测。"""
        from src.daily_flow.modules.go_home import HOME, HomeRun
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.stop_outcome import Run, hotel_result, hunt_result, vine_result

        actions = {
            'vine_shop': ('vine', 'shop_upgrade', 'shop', 'vine_upgrade'),
            'vine': ('vine', 'vine_reward', 'result', 'vine_claim'),
            'hotel_refresh': ('hotel_refresh', 'refresh', '催化剂选择', '刷新'),
            'hotel': ('hotel', 'hotel_reward', 'result', '单倍领取'),
            'hotel_perks': ('hotel_perks', 'activate', '会员特权', '激活'),
            'hotel_points': ('hotel_points', 'claim', '积分兑换', 'reward'),
            'hotel_weekly': ('hotel_weekly', 'claim', '每周报酬', 'reward'),
            'street': ('street', 'street_reward', 'result', 'street_claim'),
        }
        cases = (
            (VINE, ('vine_shop',), True), (VINE, ('vine',), True), (VINE, ('vine_shop', 'vine'), True),
            (HOTEL, ('hotel_refresh',), True), (HOTEL, ('hotel',), True), (HOTEL, ('hotel_refresh', 'hotel'), True),
            (STREET, ('street',), True), (HOTEL, ('hotel_perks',), False),
            (HOTEL, ('hotel_points',), False), (HOTEL, ('hotel_weekly',), False),
            (HOTEL, ('hotel_refresh', 'hotel_perks'), False), (VINE, ('vine_shop', 'hotel_refresh'), False),
        )
        for key, kinds, onward in cases:
            with self.subTest(kinds=kinds):
                self.log.clear()
                root = self.journal_in_folder()
                root.auto_file = True
                owner = extras.EXTRA_SCOPES[extras.IDS[key]]
                scope = root.for_module(owner) if owner in kinds else root
                saved = {}

                def operate(task):
                    run = Run.begin(root)
                    extras.notify_started(task, scope)
                    for kind in kinds:
                        record = scope.for_module(kind)
                        token = record.begin(ActionPlan(*actions[kind], '核对', mutating=True))
                        record.mark_uncertain(token, '未确认')
                    saved.update(root.scoped_records())
                    settle = {VINE: vine_result, HOTEL: hotel_result, STREET: hunt_result}[key]
                    task.outcome = settle(key, '未确认', {}, run)

                daily = self.daily(**{key: operate})
                self.start(daily)
                daily.sleep = MagicMock()
                daily.main_page = lambda frame, mode: frame
                daily.executor.interaction = MagicMock()
                with patch.object(extras, 'go_home', self.real_go_home), \
                        patch.object(HomeRun, 'frame', return_value=HOME) as frame, \
                        patch('src.daily_flow.page_run.loading_percent', return_value=None):
                    continued = extras.run(daily, self.report, [key, COFFEE, BOUNTY])
                self.assertEqual(set(saved), set(kinds))
                self.assertEqual(continued, onward, self.report.modules[-1].note)
                self.assertEqual([k for k in self.log if k in extras.TASKS], [key, COFFEE, BOUNTY] if onward else [key])
                if onward:
                    self.assertGreaterEqual(frame.call_count, 10)
                    self.assertEqual(self.report.overall_status, 'partial')
                    self.assertIn(extras.IDS[key], self.report.unconfirmed_modules)
                    saved.pop(owner, None)
                self.assertEqual(root.scoped_records(), saved)

    @unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
    def test_hotel_refresh_stops_on_choice_screen(self):
        from tests.test_hotel_cards import HotelCardsTests
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.modules.go_home import HOME, HomeRun
        from src.daily_flow.stop_outcome import Run, hotel_result

        choice = HotelCardsTests().screen('催化剂')
        root = self.journal_in_folder()
        root.auto_file = True
        saved = {}

        def operate(task):
            run = Run.begin(root)
            extras.notify_started(task, root)
            record = root.for_module('hotel_refresh')
            token = record.begin(ActionPlan('hotel_refresh', 'refresh', '催化剂选择', '刷新', '核对', mutating=True))
            record.mark_uncertain(token, '未确认')
            saved.update(root.scoped_records())
            task.outcome = hotel_result(HOTEL, '未确认', {}, run)

        daily = self.daily(**{HOTEL: operate})
        self.start(daily)
        daily.sleep = MagicMock()
        daily.ocr = MagicMock(return_value=[])
        daily.main_page = lambda frame, mode: HOME if frame is HOME else None
        daily.executor.interaction = MagicMock()
        with patch.object(extras, 'go_home', self.real_go_home), \
                patch.object(HomeRun, 'frame', side_effect=lambda: choice if saved else HOME), \
                patch('src.daily_flow.modules.go_home.LOADING', 0), \
                patch('src.daily_flow.page_run.loading_percent', return_value=None), \
                patch.object(HomeRun, 'send') as send:
            self.assertFalse(extras.run(daily, self.report, [HOTEL, COFFEE, BOUNTY]))
        send.assert_not_called()
        self.assertIn('hotel_refresh', saved)
        self.assertEqual(root.scoped_records(), saved)
        self.assertEqual([k for k in self.log if k in extras.TASKS], [HOTEL])
        self.assertIn('没有认出', next(m.note for m in self.report.modules if m.title == HOTEL))

    @unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
    def test_changed_old_shop_record_stops_before_unclear_return(self):
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.modules.go_home import HOME, HomeRun
        from src.daily_flow.stop_outcome import Run, vine_result

        root = self.journal_in_folder()
        shop = root.vine_shop()
        token = shop.begin(ActionPlan('vine', 'shop_upgrade', 'shop', 'vine_upgrade', '核对', mutating=True))

        def change(task):
            run = Run.begin(root)
            extras.notify_started(task, root)
            shop.mark_uncertain(token, '已变化')
            task.outcome = vine_result(VINE, '未确认', {}, run)

        daily = self.daily(**{VINE: change})
        self.start(daily)
        daily.sleep = MagicMock()
        daily.main_page = lambda frame, mode: frame
        daily.executor.interaction = MagicMock()
        with patch.object(extras, 'go_home', self.real_go_home), \
                patch.object(HomeRun, 'frame', return_value=HOME) as frame, \
                patch('src.daily_flow.page_run.loading_percent', return_value=None):
            self.assertFalse(extras.run(daily, self.report, [VINE, COFFEE, BOUNTY]))
        self.assertEqual(frame.call_count, 2)
        self.assertEqual(self.log, [VINE])
        self.assertTrue(shop.has_pending())

    def test_unclear_paid_extra_continues_with_remaining_trips_only(self):
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.reward_budget import SharedBudget, TRIP_LIMIT, ResourceBudget
        from src.daily_flow.resume_budget import snapshot_shared_budget
        root = self.journal_in_folder()
        root.auto_file = True
        def pay(task):
            scope = root.for_module('coffee')
            extras.notify_started(task, scope)
            token = scope.begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程', mutating=True))
            self.assertTrue(account.begin(token, 20, balance=100, authorized=20))
            scope.mark_uncertain(token, '没看清')
            task.outcome = ending(Kind.SUBMITTED, pending=True)
        daily = self.daily(**{IDLE: pay})
        daily.shared_budget = SharedBudget({TRIP_LIMIT: 40})
        account = daily.shared_budget.idle_trip
        daily._started_extras = set()
        self.start(daily)
        self.assertTrue(extras.run(daily, self.report, [IDLE, COFFEE, IDLE, VINE]))
        self.assertEqual([key for key in self.log if key in extras.TASKS], [IDLE, COFFEE, VINE])
        self.assertEqual(self.report.unconfirmed_modules, ['extra_idle'])
        self.assertIn('结果未确认', self.rows()[IDLE])
        self.assertIn('已完成', self.rows()[VINE])
        self.assertEqual(self.report.overall_status, 'partial')
        self.assertFalse(self.report.pending or root.scoped_records())
        self.assertEqual(snapshot_shared_budget(daily.shared_budget).idle_trip_remaining, 20)
        saved = ResourceBudget.resume(account.snapshot())
        self.assertEqual((saved.spent, saved.unverified, saved.balance, saved.remaining), (20, 20, None, 20))
        self.assertFalse(saved.begin('over', 21, balance=100, authorized=40))
        self.assertTrue(saved.begin('next', 20, balance=100, authorized=40))
        self.assertIn('已核验消耗 0', list(daily.shared_budget.summary())[1])

    def test_unclear_result_is_reported_as_pending(self):
        extras.run(self.daily(**{HOTEL: ending(Kind.SUBMITTED, pending=True)}), self.report, [HOTEL])
        self.assertTrue(self.report.pending)
        self.assertEqual(self.report.overall_status, 'uncertain')
        self.assertTrue(self.rows()[HOTEL].startswith('待核验'))

    def test_stops_when_the_world_is_not_reached(self):
        self.away = 2
        self.assertFalse(extras.run(self.daily(), self.report, [HOTEL, VINE, BOUNTY]))
        self.assertEqual(self.log, ['回大世界', HOTEL, '回大世界'])
        self.assertIn('没有认出能退回大世界的画面', self.rows()[VINE])
        self.assertIn('前面停下了', self.rows()[BOUNTY])
        self.assertEqual((self.report.overall_status, self.report.returned_home), ('not_returned', False))

    def test_the_last_one_keeps_its_result_when_the_world_is_not_reached(self):
        for kind, group in ((Kind.FINISHED, '未完成（部分完成）'), (Kind.NOT_RUN, '未完成（部分完成）'), (Kind.UNRECOGNIZED, '失败')):
            with self.subTest(kind):
                self.setUp()
                self.away = 2
                self.assertFalse(extras.run(self.daily(**{HOTEL: ending(kind)}), self.report, [HOTEL]))
                row = self.rows()[HOTEL]
                self.assertTrue(row.startswith(f'{group}：') and '原因' in row, row)
                self.assertIn('做完后没有回到大世界', row)
                self.assertEqual((self.report.overall_status, self.report.returned_home), ('not_returned', False))
                self.assertIn('未确认返回', self.report.summary())

    def test_does_not_start_after_a_daily_that_stopped(self):
        def pending(report): report.pending = True
        def waiting(report): report.modules.append(ModuleResult('roam', ModuleStatus.PENDING, '城中漫游/足迹'))
        def busy(report): report.finish('busy')
        def held(_report): INTERRUPTIONS.hard_stop = '检测到手动操作键盘或鼠标'
        for spoil in (pending, waiting, busy, held):
            with self.subTest(spoil.__name__):
                self.setUp()
                spoil(self.report)
                self.assertFalse(extras.run(self.daily(), self.report, [HOTEL]))
                self.assertEqual(self.log, [])

    def test_only_these_without_any_daily_item(self):
        self.report = DailyReport.create()
        self.report.notes.append('没有启用任何模块，未执行。')
        self.report.finish('no_work')
        self.assertTrue(extras.run(self.daily(), self.report, [STREET]))
        self.assertEqual((self.report.overall_status, self.report.notes), ('completed', []))

    def test_stop_of_the_last_round_does_not_reach_a_round_with_only_these(self):
        """日常项目一个没勾时不进逐项循环，上一轮留下的停止曾把追加任务全挡住，重启助手才好。"""
        for reason in ('手动接管：按下 F10', '检测到手动操作键盘或鼠标'):
            with self.subTest(reason):
                self.setUp()
                self.journal = self.journal_in_folder()
                INTERRUPTIONS.hard_stop = reason
                daily = self.daily()
                self.start(daily)
                self.assertTrue(extras.run(daily, self.report, [HOTEL, STREET]))
                self.assertEqual(self.log, ['回大世界', HOTEL, '回大世界', STREET, '回大世界'])

    def test_only_the_vine_task_with_a_shop_record_of_a_past_game(self):
        """只勾红藤，上一局商店留了一笔：红藤照跑，开了新局那笔自己留档。用真的记录文件和整轮编排。"""
        from tests.test_pending_records import vine_record
        journal = self.journal_in_folder()
        shop = journal.vine_shop()
        shop.path.write_text(json.dumps(vine_record(), ensure_ascii=False), encoding='utf8')

        def new_game(task):
            journal.assert_clear()
            self.assertTrue(shop.archive_vine_shop_after_new_game(shop.vine_shop_record_id()))
            task.outcome = ending(Kind.FINISHED)

        daily = self.daily(**{VINE: new_game})
        self.start(daily)
        self.assertTrue(extras.run(daily, self.report, [VINE]))
        self.assertEqual(self.log, ['回大世界', VINE, '回大世界'])
        self.assertEqual((self.report.overall_status, self.report.pending, self.report.notes), ('completed', False, []))
        self.assertFalse(shop.path.exists())

    def start(self, daily, *modules):
        daily.checkpoint_journal = self.journal
        self.report = DailyOrchestrator(daily, modules, ActionGateway(daily, self.journal),
                                        config={'自动执行授权': True}).run()

    def journal_in_folder(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.journal = ActionJournal(folder/'daily-pending.json', folder/'estate-pending.txt')
        return self.journal

    def test_estate_does_not_stop_idle_or_hotel_and_stays_in_the_result(self):
        from tests.test_daily_flow import FakeModule
        estate = self.journal_in_folder().for_module('estate')
        estate.begin_estate('当前可领取')
        raw = estate.path.read_bytes()
        daily = self.daily()
        locked, mail = FakeModule('estate', '城市地产'), FakeModule('mail', '邮件')
        self.start(daily, locked, mail)
        self.assertEqual((locked.calls, mail.calls), (0, 1))
        self.assertTrue(extras.run(daily, self.report, [IDLE, HOTEL]))
        self.assertEqual(self.log, ['回大世界', IDLE, '回大世界', HOTEL, '回大世界'])
        self.assertEqual(self.leaves, [False, False, False])
        self.assertEqual(self.report.modules[0].status, ModuleStatus.SKIPPED_PENDING)
        self.assertEqual((self.report.pending, self.report.overall_status), (True, 'uncertain'))
        view = self.report.to_observation()
        self.assertTrue(view.pending)
        self.assertEqual(view.locked_files, (estate.path.name,))
        self.assertIn('城市地产', view.headline)
        self.assertIn('分项待核记录 1 笔', view.note)
        self.assertIn('结果待核验', self.report.summary())
        self.assertEqual(estate.path.read_bytes(), raw)

    @unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
    def test_real_tasks_decide_whether_to_claim_beside_a_coffee_record(self):
        from src.tasks.ActivityTask import CoffeeIdleTask, VineTask
        from src.tasks.HotelTask import HotelTask
        from src.tasks.StreetHuntTask import StreetHuntTask
        from tests.test_pending_records import coffee_record

        coffee = self.journal_in_folder().coffee_reward()
        coffee.path.write_text(json.dumps(coffee_record()), encoding='utf8')
        keys = [STREET, HOTEL, VINE, IDLE]
        for count, chests, expected in ((0, False, keys[:3]), (1, True, []), (0, True, [STREET, VINE]),
                                        (1, False, [HOTEL]), (-1, '否', keys[:3])):
            with self.subTest(count=count, chests=chests):
                self.log.clear()
                daily = self.daily()
                tasks = []
                for cls, key in zip((StreetHuntTask, HotelTask, VineTask, CoffeeIdleTask), keys):
                    task = cls.__new__(cls)
                    task.config = {'领取次数': count, '自动领取宝箱奖励': chests}

                    def run(t=task, k=key):
                        self.log.append(k)
                        t.outcome = ending(Kind.FINISHED)

                    task.run = run
                    tasks.append(task)
                daily.executor.onetime_tasks = tasks
                self.start(daily)
                self.assertEqual(extras.run(daily, self.report, keys), bool(expected))
                self.assertEqual([k for k in self.log if k in extras.TASKS], expected)
                for key in set(keys) - set(expected):
                    self.assertIn('咖啡工坊领奖有一笔没核清', self.rows()[key])

    def test_coffee_blocks_idle_and_paid_hunt_but_not_free_hunt(self):
        from tests.test_pending_records import coffee_record
        coffee = self.journal_in_folder().coffee_reward()
        coffee.path.write_text(json.dumps(coffee_record()), encoding='utf8')
        for claims in (0, 1):
            with self.subTest(claims=claims):
                self.log.clear()
                daily = self.daily()
                self.tasks[STREET].will_claim = bool(claims)
                self.start(daily)
                self.assertEqual(extras.run(daily, self.report, [IDLE, STREET]), claims == 0)
                self.assertEqual(self.log, [] if claims else ['回大世界', STREET, '回大世界'])
                self.assertEqual(self.rows()[IDLE], '没开始：咖啡工坊领奖有一笔没核清')
                self.assertIs(known_cause(self.report.modules[0].note).kind, Kind.NOT_RUN)
                self.assertEqual(self.report.modules[0].status, ModuleStatus.PENDING)
                if claims:
                    self.assertIn('咖啡工坊', self.rows()[STREET])
                self.assertTrue(coffee.has_pending())

    def test_free_vine_can_run_after_paid_coffee_was_held(self):
        from tests.test_pending_records import coffee_record
        coffee = self.journal_in_folder().coffee_reward()
        coffee.path.write_text(json.dumps(coffee_record()), encoding='utf8')
        daily = self.daily()
        self.tasks[COFFEE].will_claim = True
        self.tasks[VINE].will_claim = False
        self.start(daily)
        self.assertTrue(extras.run(daily, self.report, [COFFEE, VINE]))
        self.assertEqual(self.log, ['回大世界', VINE, '回大世界'])
        self.assertNotIn('没有启用任何模块，未执行。', self.report.notes)
        self.assertNotIn('initial_locks', self.report.saved_dict())
        self.assertNotIn(self.journal.scoped_records()['coffee'].digest, str(self.report.saved_dict()))

    def test_two_locks_skip_own_task_and_shared_energy_without_moving_for_them(self):
        from tests.test_daily_scopes import DOUBLE
        from tests.test_pending_records import coffee_record
        journal = self.journal_in_folder()
        journal.for_module('training').begin(DOUBLE)
        journal.coffee_reward().path.write_text(json.dumps(coffee_record()), encoding='utf8')
        before = journal.orchestration_locks()
        daily = self.daily()
        self.tasks[COFFEE].will_claim = True
        self.tasks[HOTEL].will_claim = True
        self.start(daily)
        self.assertTrue(extras.run(daily, self.report, [COFFEE, BOUNTY, HOTEL]))
        self.assertEqual(self.log, ['回大世界', BOUNTY, '回大世界'])
        self.assertIn('咖啡工坊领奖', self.rows()[COFFEE])
        self.assertIn('自动历练', self.rows()[HOTEL])
        self.assertEqual(len(self.report.to_observation().locked_files), 2)
        self.log.clear()
        self.tasks[COFFEE].will_claim = False
        self.tasks[HOTEL].will_claim = False
        self.start(daily)
        self.assertTrue(extras.run(daily, self.report, [COFFEE, HOTEL]))
        self.assertEqual(self.log, ['回大世界', HOTEL, '回大世界'])
        self.assertIn('咖啡工坊领奖', self.rows()[COFFEE])
        self.assertEqual(journal.orchestration_locks(), before)

    def test_old_lock_does_not_hide_a_new_uncertain_claim_or_a_damaged_record(self):
        from tests.test_daily_scopes import Doubt, MAIL
        journal = self.journal_in_folder()
        journal.for_module('estate').begin_estate('当前可领取')
        daily = self.daily()
        self.start(daily, Doubt(MAIL, '邮件'))
        self.assertFalse(extras.run(daily, self.report, [HOTEL]))
        self.assertEqual(self.log, [])
        journal.for_module('mail').path.write_bytes(b'{')
        self.start(daily)
        self.assertFalse(extras.run(daily, self.report, [HOTEL]))
        self.assertEqual(self.log, [])
        self.assertEqual(journal.for_module('mail').path.read_bytes(), b'{')

    def test_changed_record_between_extras_stops_before_return(self):
        journal = self.journal_in_folder().for_module('estate')
        token = journal.begin_estate('当前可领取')

        def changed(task):
            journal.mark_uncertain(token, '新记录')
            task.outcome = ending(Kind.FINISHED)

        daily = self.daily(**{HOTEL: changed})
        self.start(daily)
        self.assertFalse(extras.run(daily, self.report, [HOTEL, BOUNTY]))
        self.assertEqual(self.log, ['回大世界', HOTEL])
        self.assertEqual(self.report.modules[-1].status, ModuleStatus.PENDING)

    def test_new_record_at_handoff_stops_before_any_input(self):
        from tests.test_daily_scopes import MAIL
        journal = self.journal_in_folder()
        journal.for_module('estate').begin_estate('当前可领取')
        daily = self.daily()
        self.start(daily)
        journal.for_module('mail').begin(MAIL)
        self.assertFalse(extras.run(daily, self.report, [IDLE, HOTEL]))
        self.assertEqual(self.log, [])
        self.assertTrue(self.report.pending)

    def test_switching_the_daily_off_ends_it_all(self):
        class TaskDisabledException(Exception):
            pass

        def disabled(task):
            raise TaskDisabledException
        with self.assertRaises(TaskDisabledException):
            extras.run(self.daily(**{HOTEL: disabled}), self.report, [HOTEL, VINE])
        self.assertEqual(self.log, ['回大世界', HOTEL])
        self.assertIsNone(self.tasks[HOTEL].within)

    def test_progress_follows_each_one(self):
        daily, seen = self.daily(), []
        self.tasks[HOTEL].end = lambda task: (seen.append(daily_order.progress(daily)),
                                              setattr(task, 'outcome', ending(Kind.FINISHED)))
        extras.run(daily, self.report, [HOTEL, VINE])
        self.assertEqual({key: seen[0][key][0] for key in ('邮件', HOTEL, VINE)}, {'邮件': 'done', HOTEL: 'now', VINE: 'wait'})
        daily.running = False
        self.assertEqual({key: daily_order.progress(daily)[key][:2] for key in ('邮件', HOTEL, VINE)},
                         {'邮件': ('done', '已完成'), HOTEL: ('done', '原因'), VINE: ('done', '原因')})

    def test_order_keeps_them_behind_the_daily_items(self):
        with patch.object(daily_order, 'shown', True):
            config = {}
            daily_order.save(config, [HOTEL, '侦探行令', VINE, '邮件'])
            line = daily_order.arranged(config)
            self.assertEqual(sorted(line[:len(daily_order.DAILY)]), sorted(daily_order.DAILY))
            self.assertLess(line.index('侦探行令'), line.index('邮件'))
            self.assertEqual([key for key in line if key in (VINE, HOTEL)], [HOTEL, VINE])
            self.assertEqual(sorted(line[len(daily_order.DAILY):]), sorted(extras.TASKS))
            config.update({HOTEL: True, VINE: True, COFFEE: False, IDLE: '是'})
            self.assertEqual(extras.chosen(config), [HOTEL, VINE])
        self.assertEqual(extras.chosen(config), [VINE, HOTEL])      # 原版界面按默认先后

    def test_every_one_has_an_id_and_a_task(self):
        self.assertEqual(list(extras.TASKS), list(daily_order.EXTRAS.values()))
        self.assertFalse(set(daily_order.EXTRAS) & set(daily_order.MODULES))

    def test_hunt_before_hotel_unless_the_user_reordered_them(self):
        config = {'自动刷狼人': True, '希尔伯特旅馆': True, daily_order.KEY: []}
        with patch.object(daily_order, 'shown', True):
            self.assertEqual(extras.chosen(config), ['自动刷狼人', '希尔伯特旅馆'])
            order = daily_order.arranged(config)
            order.remove('自动刷狼人')
            order.append('自动刷狼人')
            daily_order.save(config, order)
            self.assertEqual(extras.chosen(config), ['希尔伯特旅馆', '自动刷狼人'])
            self.assertEqual(config[daily_order.KEY], order)


@unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
class HomeTests(unittest.TestCase):
    """一页页退回大世界。画面用名字代替。"""
    def run_home(self, pages, leads):
        from src.daily_flow.modules import go_home
        now, sent = [pages], []

        class Home(go_home.HomeRun):
            def __init__(self):
                self.native = NS(send_reward_esc=lambda guard: press('Esc'))
                self.leave = True
                self.task, self.exit = None, (626, 988)

            def guard(self):
                pass

            def click(self, name, point):
                press(point)

            def wait(self, check, seconds, missing=None):
                value = check(now[0])
                if not value and missing:
                    raise RuntimeError(missing)
                return value

            def act(self, action, still, check, missing, *, seconds=12.):
                action()
                value = check(now[0])
                if not value:
                    raise RuntimeError(missing)
                return value

            def place(self, frame):
                return frame

        def press(what):
            sent.append((now[0], what))
            now[0] = leads.get(now[0], now[0])
        try:
            Home().run()
        except RuntimeError as error:
            return sent, str(error)
        return sent, now[0]

    def test_goes_back_page_by_page(self):
        from src.daily_flow.modules.go_home import CORNER, HOME, MENU
        level, lobby = ('back', '希尔伯特旅馆层级'), ('close', '希尔伯特旅馆')
        self.assertEqual(self.run_home(level, {level: lobby, lobby: HOME}), ([(level, CORNER), (lobby, CORNER)], HOME))
        self.assertEqual(self.run_home(MENU, {MENU: HOME}), ([(MENU, 'Esc')], HOME))
        self.assertEqual(self.run_home(HOME, {}), ([], HOME))

    def test_leaves_the_result_page_of_a_finished_round(self):
        from src.daily_flow.modules.go_home import CORNER, HOME, RESULT
        roles = 'close', '红藤秘弈'
        self.assertEqual(self.run_home(RESULT, {RESULT: roles, roles: HOME}), ([(RESULT, (626, 988)), (roles, CORNER)], HOME))

    def test_answers_the_question_of_the_coffee_shop(self):
        """普通咖啡打完停在结算页：退出、点列表的叉号、答「是否退出咖啡工坊？」，后面的才能接着跑。"""
        from src.daily_flow.modules import coffee_business, go_home
        from src.daily_flow.modules.go_home import CAFE, CORNER, HOME, RESULT
        levels = 'close', '咖啡工坊'
        self.assertEqual(self.run_home(RESULT, {RESULT: levels, levels: CAFE, CAFE: HOME}),
                         ([(RESULT, (626, 988)), (levels, CORNER), (CAFE, (626, 988))], HOME))
        run = go_home.HomeRun.__new__(go_home.HomeRun)
        run.leave, run.exit, run.task = True, None, NS(main_page=lambda *_: None)
        ask = {'page': 'workshop_exit', 'click': (1131, 640), 'label': '退出咖啡工坊'}
        for corner, step, want in ((None, ask, (CAFE, (1131, 640))), (None, {'page': 'transition'}, (None, None)),
                                   ('close', ask, (None, None))):
            with self.subTest(corner=corner, step=step['page']), \
                 patch.object(go_home, '_button', return_value=corner), patch.object(go_home, 'leave_button', return_value=None), \
                 patch.object(go_home, '_text', return_value=''), \
                 patch.object(coffee_business, 'end_step', return_value=step) as read:
                self.assertEqual((run.place(object()), run.exit), want)
                self.assertEqual(read.called, corner is None)

    def test_settlement_before_between_and_after_extras(self):
        from src.daily_flow.modules import go_home
        from tests.test_daily_scopes import plan

        for old, after in (('coffee', 0), ('vine', 1), ('coffee', 2), (None, 0)):
            with self.subTest(old=old, after=after), TemporaryDirectory() as folder:
                journal = ActionJournal(Path(folder)/'daily-pending.json', Path(folder)/'estate-pending.txt')
                if old:
                    journal.for_module(old).begin(plan(old, old+'_reward', 'result', old+'_claim'))
                before = journal.orchestration_locks()
                ran, clicked = [], []
                tasks = [Extra(key, ran, ending(Kind.FINISHED)) for key in (BOUNTY, HOTEL)]
                native = NS(hwnd_window=NS(visible_monitors=[]),
                            click_client=lambda name, point, guard: clicked.append(point))
                daily = NS(checkpoint_journal=journal, check_runtime=lambda: None, info_set=lambda *_: None,
                           sleep=lambda _: None, executor=NS(onetime_tasks=tasks, interaction=NS(foreground_input=lambda: native)),
                           main_page=lambda *_: None if len(ran) == after and not clicked else go_home.HOME)
                report = DailyOrchestrator(daily, [], ActionGateway(daily, journal), config={'自动执行授权': True}).run()
                words = [('退出', (626, 988), None), ('重新挑战', (975, 988), None)]
                with patch.object(go_home.HomeRun, 'frame', object), patch.object(go_home, '_button', return_value=None), \
                     patch.object(go_home, '_ocr_boxes', return_value=words):
                    done = extras.run(daily, report, [BOUNTY, HOTEL])
                self.assertEqual(clicked, [] if old else [(626, 988)])
                self.assertEqual(ran, [BOUNTY, HOTEL][:after] if old else [BOUNTY, HOTEL])
                self.assertEqual((done, report.returned_home), (not old, not old))
                self.assertEqual(journal.orchestration_locks(), before)
                if old:
                    message = '停在还没领的结算页，先处理这一笔'
                    self.assertIn(message, report.to_observation().headline)
                    note = report.modules[min(after, 1)].note
                    self.assertIn(message, note)
                    self.assertIs(known_cause(note).kind, Kind.STOPPED)

    def test_only_the_exit_next_to_try_again_is_pressed(self):
        from src.daily_flow.modules import go_home
        exit_, skip, again, claim = ('退出', (626, 988)), ('跳过并退出', (619, 988)), ('重新挑战', (975, 988)), ('领取奖励', (1307, 988))
        for words, want in (((exit_, again, claim), (626, 988)), ((claim, again, skip), (619, 988)),
                            ((('退出', (706, 989)), ('重新挑战', (1215, 988))), (706, 989)),
                            ((exit_,), None), ((exit_, claim), None), ((again, claim), None), ((('跳过', (705, 989)), claim), None),
                            ((('退出', (1400, 988)), again), None), ((exit_, skip, again), None), ((), None)):
            with self.subTest(words=[word for word, _ in words]), \
                 patch.object(go_home, '_ocr_boxes', return_value=[(word, at, None) for word, at in words]):
                self.assertEqual(go_home.leave_button(object(), None), want)

    def test_unknown_or_stuck_pages_are_not_clicked_through(self):
        self.assertEqual(self.run_home(None, {}), ([], '没有认出能退回大世界的画面'))
        page = ('close', '咖啡工坊')
        sent, why = self.run_home(page, {})
        self.assertEqual((len(sent), why), (1, '没有退回大世界'))
        round_trip = {('close', '甲乙'): ('back', '丙丁'), ('back', '丙丁'): ('close', '甲乙')}
        sent, why = self.run_home(('close', '甲乙'), round_trip)
        self.assertEqual((len(sent), why), (6, '退了几页还没有回到大世界'))

    def test_a_page_needs_both_the_golden_corner_and_a_title(self):
        from src.daily_flow.modules import go_home
        run = go_home.HomeRun.__new__(go_home.HomeRun)
        run.task, run.leave = MagicMock(), True
        done, exit_ = go_home.RESULT, (626, 988)
        for page, corner, title, button, leave, want in (
                ('home', 'close', '标题', exit_, True, 'home'), (None, 'close', '咖啡工坊', None, True, ('close', '咖啡工坊')),
                (None, 'close', '', exit_, True, None), (None, None, '咖啡工坊', None, True, None),
                (None, None, '', exit_, True, done), (None, None, '', exit_, False, done),
                (None, 'close', '标题', exit_, False, done)):
            run.task.main_page.return_value, run.leave = page, leave
            with self.subTest(page=page, corner=corner, title=title, leave=leave), \
                 patch.object(go_home, '_button', return_value=corner), patch.object(go_home, '_text', return_value=title), \
                 patch('src.daily_flow.modules.coffee_business.end_step', return_value={}), \
                 patch.object(go_home, 'leave_button', return_value=button):
                self.assertEqual(run.place(object()), want)


@unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
class ClaimAgainTests(unittest.TestCase):
    """都做完以后，足迹和侦探行令再领一次，结果并进同一份报告。"""
    def play(self, second, *, extras_done=True, **config):
        from src.tasks import DailyUnifiedTask as module
        INTERRUPTIONS.clear()
        task, rounds = module.DailyUnifiedTask(executor=MagicMock(), app=None), []
        task.config = {**task.default_config, HOTEL: True, '保存执行报告': False, **config}
        first = DailyReport.create().finish('completed')
        first.modules += [ModuleResult('mail', ModuleStatus.COMPLETED, '邮件'), ModuleResult('roam', ModuleStatus.COMPLETED, '城中漫游/足迹'),
                          ModuleResult('detective', ModuleStatus.SKIPPED_NO_WORK, '侦探行令', note='没有可领')]

        def orchestrator(daily, modules, *args, **kwargs):
            rounds.append(([m.module_id for m in modules], getattr(daily, 'daily_aside', False)))
            return NS(run=lambda: first if len(rounds) == 1 else second)
        with patch.object(module, 'DailyOrchestrator', orchestrator), patch.object(module.og, 'my_app', MagicMock(), create=True), \
             patch.object(module, 'ActionJournal'), patch.object(module.DailyUnifiedTask, 'check_runtime'), \
             patch.object(module.extras, 'run', return_value=extras_done):
            task.run()
        return rounds, first, dict(task.info)

    def later(self, roam, detective):
        report = DailyReport.create().finish('completed')
        report.modules += [ModuleResult('roam', roam, '城中漫游/足迹'), ModuleResult('detective', detective, '侦探行令')]
        report.returned_home, report.verified_count = True, 1
        return report

    def test_topup_is_opt_in_and_after_last_claim(self):
        from src.tasks import DailyUnifiedTask as module
        from src.daily_flow.modules import roam_list
        from tests.test_roam_topup import W
        for on in (False, True):
            INTERRUPTIONS.clear()
            calls = []
            task = module.DailyUnifiedTask(executor=MagicMock(), app=None)
            task.config = {**task.default_config, '保存执行报告': False, COFFEE: True}
            self.assertFalse(task.config['足迹自动补满'])
            self.assertEqual(task.config_type['足迹自动补满']['sub_configs'][True],
                             ['补满可刷狼人', '补满可打旅馆', '补满可用空闲行程', '补满可用精力'])
            if on:
                task.config['足迹自动补满'] = True
            hunt = Extra(STREET, calls, ending(Kind.VERIFIED))
            hunt.check_exit_policy = lambda: None
            hunt.config = {'领取次数': 3}
            task.executor.onetime_tasks = [hunt]

            def orchestrator(daily, modules, gateway, **kwargs):
                report = DailyReport.create()
                roam = next(m for m in modules if m.module_id == 'roam')
                total = 120 if STREET in calls else 80
                calls.append(total)
                if hasattr(roam, 'inspect_list'):
                    roam.inspect_list(total, None)
                status = ModuleStatus.COMPLETED if total == 120 else ModuleStatus.PARTIAL
                report.modules.append(ModuleResult('roam', status, '城中漫游/足迹'))
                return NS(run=lambda: report.finish('completed' if total == 120 else 'partial'))

            def run(daily, report, keys):
                calls.extend(keys)
                return True

            journal = MagicMock()
            journal.for_module.return_value.has_pending.return_value = False
            with patch.object(module, 'DailyOrchestrator', orchestrator), patch.object(module.og, 'my_app', MagicMock(), create=True), \
                 patch.object(module, 'ActionJournal', return_value=journal), patch.object(task, 'check_runtime'), \
                 patch.object(extras, 'run', run), patch.object(extras, 'go_home'), \
                 patch.object(roam_list, 'scan', return_value=(W,)) as scan:
                task.run()
            self.assertEqual(calls, [80, COFFEE, 80] + ([STREET, 120] if on else []))
            self.assertEqual(scan.call_count, int(on))
            self.assertEqual(hunt.config, {'领取次数': 3})
            if on:
                self.assertIn('80 → 120', task.info['结果 · 足迹补满'])

    def test_topup_only_explains_itself_while_a_claim_is_unverified(self):
        """地产待核验、其他项目照做以后：不补，写明还差多少（#548）。"""
        from src.tasks import DailyUnifiedTask as module
        from src.daily_flow.modules import roam_list
        from tests.test_roam_topup import W
        for stopped in (False, True):
            INTERRUPTIONS.clear()
            task = module.DailyUnifiedTask(executor=MagicMock(), app=None)
            task.config = {**task.default_config, '保存执行报告': False, '足迹自动补满': True}

            def orchestrator(daily, modules, gateway, **kwargs):
                roam = next(m for m in modules if m.module_id == 'roam')
                roam.inspect_list(80, None)
                report = DailyReport.create()
                report.modules += [ModuleResult('estate', ModuleStatus.UNCERTAIN, '城市地产'),
                                   ModuleResult('roam', ModuleStatus.COMPLETED, '城中漫游/足迹')]
                report.pending, report.round_stopped = True, stopped
                return NS(run=lambda: report.finish('uncertain'))

            journal = MagicMock()
            journal.for_module.return_value.has_pending.return_value = False
            with patch.object(module, 'DailyOrchestrator', orchestrator), patch.object(module.og, 'my_app', MagicMock(), create=True), \
                 patch.object(module, 'ActionJournal', return_value=journal), patch.object(task, 'check_runtime'), \
                 patch.object(extras, 'run_one', side_effect=AssertionError('待核验时不该补')), patch.object(extras, 'go_home'), \
                 patch.object(roam_list, 'scan', return_value=(W,)):
                task.run()
            self.assertEqual(task.info.get('结果 · 足迹补满'), None if stopped else '还差 20，有结果待核验，没有补')

    def test_long_extra_and_hotel_have_their_own_time_limits(self):
        from src.tasks import DailyUnifiedTask as module
        from src.daily_flow.modules import roam_list
        from tests.test_roam_topup import H
        INTERRUPTIONS.clear()
        calls, now = [], 0
        executor = MagicMock(exit_after_task=False)
        executor.exit_event.is_set.return_value = False
        task = module.DailyUnifiedTask(executor=executor, app=None)
        task.config = {**task.default_config, '保存执行报告': False, '足迹自动补满': True, COFFEE: True}

        def coffee(extra):
            nonlocal now
            now += 601
            extra.outcome = ending(Kind.FINISHED)

        def hotel(extra):
            nonlocal now
            now += 900
            extra.check_runtime()
            extra.check_exit_policy()
            extra.outcome = ending(Kind.VERIFIED)

        room = Extra(HOTEL, calls, hotel)
        room.config = {'总超时（秒）': 1800}
        room.check_exit_policy = lambda: None
        executor.onetime_tasks = [Extra(COFFEE, calls, coffee), room]

        def orchestrator(daily, modules, gateway, **kwargs):
            gateway.clock = lambda: now
            gateway.deadline = now + daily.config['总超时（秒）']
            total = 130 if HOTEL in calls else 50
            calls.append(total)
            roam = next(m for m in modules if m.module_id == 'roam')
            if hasattr(roam, 'inspect_list'):
                roam.inspect_list(total, None)
            return NS(run=lambda: self.later(ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK))

        journal = MagicMock()
        journal.for_module.return_value.has_pending.return_value = False
        with patch.object(module, 'DailyOrchestrator', orchestrator), patch.object(module.og, 'my_app', MagicMock(), create=True), \
             patch.object(module, 'ActionJournal', return_value=journal), patch.object(extras, 'go_home'), \
             patch.object(roam_list, 'scan', return_value=(H,)):
            task.run()
        self.assertEqual(calls, [50, COFFEE, 50, HOTEL, 130])
        self.assertIn('50 → 130', task.info['结果 · 足迹补满'])

    def test_roam_before_gift_rechecks_total_after_gift(self):
        from src.tasks import DailyUnifiedTask as module
        from src.daily_flow.modules import roam_list
        INTERRUPTIONS.clear()
        task = module.DailyUnifiedTask(executor=MagicMock(), app=None)
        order = ['城中漫游/足迹', *[k for k in module.daily_order.DEFAULT if k != '城中漫游/足迹']]
        task.config = {**task.default_config, '保存执行报告': False, '足迹自动补满': True,
                       '每日送礼': True, module.daily_order.KEY: order}
        totals = []

        def orchestrator(daily, modules, *args, **kwargs):
            total = 100 if totals else 80
            totals.append(total)
            roam = next(m for m in modules if m.module_id == 'roam')
            roam.inspect_list(total, None)
            return NS(run=lambda: self.later(ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK))

        with patch.object(module.daily_order, 'shown', True), patch.object(module, 'DailyOrchestrator', orchestrator), \
             patch.object(module.og, 'my_app', MagicMock(), create=True), patch.object(module, 'ActionJournal'), \
             patch.object(task, 'check_runtime'), patch.object(roam_list, 'scan') as scan:
            task.run()
        self.assertEqual(totals, [80, 100])
        scan.assert_not_called()

    def test_topup_failure_headline_matches_across_window_summary_and_log(self):
        import logging
        import os
        from src.daily_flow import minimap_lock
        from src.daily_flow.modules import roam_list
        from src.tasks import DailyUnifiedTask as module
        from tests.test_roam_topup import W

        roam_note = ('还差 30 足迹，可见区域没有可领取的项目，已查到末尾，初始 0，足迹 70，'
                     '距 100 档还差 30，礼盒已领 3/5，已回到主菜单，继续下一项')
        minimap_cause = known_cause(minimap_lock.STOP)
        wolf_fail = Failure('自动刷狼人（实验）', '启动阶段', minimap_cause.kind, minimap_cause.reason, minimap_cause.action)

        for enabled in (True, False):
            with self.subTest(topup_enabled=enabled):
                INTERRUPTIONS.clear()
                task = module.DailyUnifiedTask(executor=MagicMock(), app=None)
                task.config = {**task.default_config, '保存执行报告': False, '足迹自动补满': enabled}
                hunt = Extra(STREET, [], lambda extra: setattr(extra, 'outcome', wolf_fail))
                hunt.check_exit_policy = lambda: None
                hunt.config = {'领取次数': 0}
                task.executor.onetime_tasks = [hunt]

                def orchestrator(daily, modules, gateway, **kwargs):
                    roam = next(m for m in modules if m.module_id == 'roam')
                    if hasattr(roam, 'inspect_list'):
                        roam.inspect_list(70, None)
                    report = DailyReport.create().finish('partial')
                    report.modules += [
                        ModuleResult('mail', ModuleStatus.SKIPPED_NO_WORK, '邮件', note='领取全部未亮'),
                        ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note),
                        ModuleResult('detective', ModuleStatus.COMPLETED, '侦探行令'),
                    ]
                    return NS(run=lambda: report)

                journal = MagicMock()
                journal.for_module.return_value.has_pending.return_value = False
                app_mock = MagicMock()
                with self.assertLogs(level=logging.INFO) as logs, \
                     patch.object(module, 'DailyOrchestrator', orchestrator), \
                     patch.object(module.og, 'my_app', app_mock, create=True), \
                     patch.object(module, 'ActionJournal', return_value=journal), \
                     patch.object(task, 'check_runtime'), \
                     patch.object(extras, 'go_home'), \
                     patch.object(roam_list, 'scan', return_value=(W,)):
                    task.run()

                summary_line = task.info['结论']
                window_obs = app_mock.ready.emit.call_args.args[1]
                log_lines = [line.partition('info_set 结论 ')[2] for line in logs.output if 'info_set 结论 ' in line]
                self.assertEqual(log_lines, [summary_line])
                self.assertEqual(window_obs.headline, summary_line)

                if enabled:
                    self.assertIn('还差 30 足迹，刷狼人没做成：未确认小地图锁定状态', summary_line)
                    self.assertIn('锁定玩家视角', summary_line.partition('｜建议：')[2])
                    self.assertNotIn('手动完成任务', summary_line)
                    self.assertNotIn('可见区域没有可领取的项目', summary_line)
                    self.assertLessEqual(len(task.info['结果 · 城中漫游/足迹'].partition('：')[2]), 80)
                else:
                    self.assertEqual(
                        summary_line,
                        '一键日常 · 城中漫游/足迹｜部分完成：还差 30 足迹，可见区域没有可领取的项目，已查到末尾｜建议：需要时手动完成任务补足足迹',
                    )

                if enabled and importlib.util.find_spec('PySide6'):
                    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
                    from PySide6.QtWidgets import QApplication
                    from src.overview import Overview
                    app = QApplication.instance() or QApplication([])
                    view = Overview()
                    self.addCleanup(view.deleteLater)
                    view.show_observation(window_obs)
                    app.processEvents()
                    self.assertIn(summary_line, view.toPlainText())

    def test_training_uses_local_settings_and_checks_current_permission(self):
        from src.tasks import DailyUnifiedTask as module
        from src.daily_flow.roam_runner import training_config
        training = module.training_run
        task = module.DailyUnifiedTask(executor=MagicMock(), app=None)
        task.config = {'城中漫游/足迹': True, '足迹自动补满': True, '补满可用精力': True,
                       training.TARGET: '日常筹备', '日常筹备': '实战锻炼', training.ALLOW: True,
                       training.RATE: training.SINGLE, training.BUDGET: 180}
        task.checkpoint_journal = MagicMock()
        settings, reason = training_config(task.config, 90)
        self.assertFalse(reason)

        def orchestrator(daily, modules, *args, **kwargs):
            self.assertEqual(modules[0].target, '实战锻炼')
            self.assertEqual(daily.config[training.BUDGET], 90)
            self.assertEqual(task.config[training.BUDGET], 180)
            daily.check_exit_policy()
            task.config[training.ALLOW] = False
            with self.assertRaisesRegex(RuntimeError, '授权已变化'):
                daily.check_exit_policy()
            report = DailyReport.create().finish('completed')
            report.modules.append(ModuleResult('training', ModuleStatus.COMPLETED, '历练'))
            return NS(run=lambda: report)

        with patch.object(module, 'DailyOrchestrator', orchestrator), patch.object(task, 'check_exit_policy', lambda: None):
            self.assertFalse(task.topup_training(settings, DailyReport.create()))
        self.assertFalse(task.config[training.ALLOW])
        self.assertEqual(task.config[training.BUDGET], 180)

    def test_new_rewards_replace_the_earlier_result(self):
        rounds, report, info = self.play(self.later(ModuleStatus.SKIPPED_NO_WORK, ModuleStatus.COMPLETED))
        self.assertEqual(rounds[1], (['roam', 'detective'], True))
        self.assertEqual((info['结果 · 城中漫游/足迹'], info['结果 · 侦探行令'], info['结果 · 邮件']), ('已完成',)*3)
        self.assertEqual((report.overall_status, report.returned_home, report.verified_count), ('completed', True, 1))

    def test_a_second_claim_that_fails_is_told_next_to_the_first(self):
        for status, overall, want in ((ModuleStatus.FAILED, 'failed', 'partial'), (ModuleStatus.NOT_RETURNED, 'not_returned', 'not_returned'),
                                      (ModuleStatus.NOT_AUTHORIZED, 'not_authorized', 'partial')):
            second = self.later(status, ModuleStatus.COMPLETED).finish(overall)
            second.modules[0].note, second.returned_home = '页面没有认出来', overall != 'not_returned'
            with self.subTest(status):
                _, report, info = self.play(second)
                self.assertEqual(info['结果 · 城中漫游/足迹'], '未完成（部分完成）：前面已经领过，最后再领一次没有做成：页面没有认出来')
                self.assertEqual((info['结果 · 侦探行令'], report.overall_status, report.pending), ('已完成', want, False))
                self.assertIs(report.returned_home, overall != 'not_returned')

    def test_an_unclear_second_claim_stays_unclear(self):
        second = self.later(ModuleStatus.UNCERTAIN, ModuleStatus.SKIPPED_NO_WORK).finish('uncertain')
        second.pending = True
        _, report, info = self.play(second)
        self.assertTrue(info['结果 · 城中漫游/足迹'].startswith('待核验'), info)
        self.assertEqual((report.overall_status, report.pending), ('uncertain', True))

    def test_only_what_the_user_switched_on(self):
        rounds, _, _ = self.play(self.later(ModuleStatus.SKIPPED_NO_WORK, ModuleStatus.SKIPPED_NO_WORK), **{'侦探行令': False})
        self.assertEqual(rounds[1][0], ['roam'])
        rounds, _, _ = self.play(None, **{'侦探行令': False, '城中漫游/足迹': False})
        self.assertEqual(len(rounds), 1)

    def test_not_after_a_stop_or_without_extras(self):
        self.assertEqual(len(self.play(None, extras_done=False)[0]), 1)
        self.assertEqual(len(self.play(None, **{HOTEL: False})[0]), 1)


@unittest.skipUnless(HAS_OK, '需要 OK 和 numpy')
class ReportWindowTests(unittest.TestCase):
    def test_no_window_of_its_own_while_inside_the_daily(self):
        from src.daily_flow.stop_outcome import StopReport

        class Task(StopReport):
            name = '红藤秘弈'
            info_set = log_info = log_warning = MagicMock()

            def describe(self, outcome, info, run):
                return ending(Kind.UNRECOGNIZED, str(outcome))
        for within, shown in ((None, 1), (object(), 0)):
            task, app = Task(), MagicMock()
            task.within = within
            with self.subTest(within=within), patch('ok.og', NS(my_app=app)):
                task.show_outcome('没有认出牌桌')
            self.assertEqual(app.ready.emit.call_count, shown)
            self.assertEqual(task.outcome.reason, '没有认出牌桌')


if __name__ == '__main__':
    unittest.main()
