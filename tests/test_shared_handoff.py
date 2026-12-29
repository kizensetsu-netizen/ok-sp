"""共享额度或预留用完后，追加任务按正常结束收尾，后面的任务和最后的补领照常进行（#374）。

一键日常、extras、追加任务、run_activity、领奖、待核记录、共享预算和退回大世界都是真代码；页面、文字识别、
时钟和输入是替身。不证明实机页面、扣费或到账。
"""
from contextlib import nullcontext
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from src.daily_flow import extras, failure, reward_budget, stop_outcome
from src.daily_flow.contracts import ActionPlan, ModuleResult, ModuleStatus
from src.daily_flow.daily_resume import CheckpointStore
from src.daily_flow.failure import redact
from src.daily_flow.idle_balance import Balance
from src.daily_flow.journal import ActionJournal, PendingOperationError
from src.daily_flow.modules import coffee, coffee_business, coffee_idle, coffee_reward, vine, vine_reward
from src.daily_flow.report import DailyReport
from src.daily_flow.stop_outcome import Run, vine_result
from src.daily_flow.window_retry import INTERRUPTIONS, WindowTemporarilyBlocked
from tests import test_hotel_reward as hotel_sim, test_street_hunt as street, test_vine_campaign as campaign
from tests.test_vine_reward_shares import SharesCase, preview, received
from tests.test_vine_skip import Page, row

HAS_OK = all(importlib.util.find_spec(name) for name in ('ok', 'PySide6'))
START_BUDGET = reward_budget.SharedBudget.start.__func__
COFFEE, IDLE, VINE, LATER = '咖啡工坊', '速清空闲行程', '红藤秘弈', '自动悬赏'
CLAIM, SKIP, AGAIN3, EXIT, AGAIN = (1298, 990), (622, 990), (960, 990), (705, 990), (1214, 990)


class Cafe:
    """一家合成的咖啡工坊：大世界 → 制作 → 结算 → 到账 → 列表 → 大世界。"""

    def __init__(self, balance=200, price=20):
        self.balance, self.price, self.page, self.now = balance, price, 'world', 0.
        self.clicks, self.rounds, self.cups = [], 0, 0
        self.unread = self.lost_receipt = False
        self.on_page = None
        self.window = NS(hwnd=5, visible_monitors=[])
        self.executor = MagicMock()
        self.executor.method = NS(hwnd_window=self.window)
        self.executor._last_frame_time = 0
        self.executor.exit_event.is_set.return_value = False
        self.executor.exit_after_task = self.executor.paused = False
        self.executor.current_task = None
        self.native = NS(hwnd_window=self.window, target=5, size=(1920, 1080), point=None, check=lambda: None,
                         click_client=self.click, send_reward_esc=self.esc, activity_keys=self.keys, _check_binding=lambda: None)
        self.executor.interaction.foreground_input.return_value = self.native

    def go(self, page):
        self.page, self.cups = page, 0
        if self.on_page:
            self.on_page(page)

    def sleep(self, seconds):
        self.now += seconds

    def next_frame(self):
        self.executor._last_frame_time += 1
        self.now += .02
        return np.zeros((1080, 1920, 3), np.uint8)

    def keys(self, keys, *args, **kwargs):
        assert keys == ('space',) and self.page == 'cups', keys       # 只有做咖啡时的短按

    def esc(self, guard):
        guard()
        self.go({'cups': 'pause', 'list': 'leaving', 'world': 'menu', 'menu': 'world'}[self.page])

    def click(self, name, point, guard):
        self.native.point = None
        guard()
        self.native.point = point
        guard()
        self.native.point = None
        self.clicks.append(name if name != 'activity_result' else (name, point))
        if name == 'coffee_claim':
            self.balance -= self.price
            self.go('blank' if self.lost_receipt else 'paid')
        elif self.page == 'world':
            self.rounds += 1
            self.go('cups')
        elif self.page in ('pause', 'confirm'):
            self.go({'pause': 'confirm', 'confirm': 'ready'}[self.page])
        elif self.page in ('ready', 'paid'):
            if point in (AGAIN, AGAIN3):
                self.rounds += 1
                self.go('cups')
            else:
                assert point in (SKIP, EXIT), point
                self.go('list')
        else:
            self.go({'leaving': 'world', 'list': 'world'}[self.page])

    # ---- 读画面 ----
    def step(self, player, frame, task, hit):
        if self.page == 'world':
            return {'page': 'list', 'click': (1668, 930), 'label': '开始制作'}
        if self.page == 'cups':
            self.cups += 1
            if not isinstance(player, coffee_idle.IdlePlayer) and self.cups > 3:
                self.go('ready')
            return {'page': ('beans', 'extras', 'brew', 'foam')[(self.cups-1) % 4]}
        if self.page == 'list':
            return {'page': 'list', 'click': (1668, 930)}
        return coffee_reward.result_view(frame, task, hit) or {'page': 'transition'}

    def layout(self, *_):
        if self.page == 'ready':
            return 'three', CLAIM, AGAIN3, None
        if self.page == 'paid':
            return 'paid', None, AGAIN, EXIT

    def reward(self, frame, task, hit, *, why=None):
        if self.page == 'ready' and not self.unread:
            return coffee_reward.Reward('ready', self.balance, 300, self.price, CLAIM, 0)
        if self.page == 'paid':
            return coffee_reward.Reward('paid', self.balance, 300, 0, None, self.price*1000)
        if why is not None:
            why.append('领取价格')

    def end(self, frame, task, phase):
        return {('pause', 'pause'): {'page': 'leave', 'click': (191, 985)},
                ('confirm', 'leave'): {'page': 'end', 'click': (1131, 640)},
                ('leaving', 'workshop'): {'page': 'workshop_exit', 'click': (1131, 640)}}.get((self.page, phase), {'page': 'transition'})

    def words(self, *_):
        return {'ready': [('跳过并退出', SKIP, None), ('重新挑战', AGAIN3, None), ('领取奖励', CLAIM, None)],
                'paid': [('退出', EXIT, None), ('重新挑战', AGAIN, None)]}.get(self.page, [])

    def label(self, *_, x=0, to_x=0, **__):
        middle = round((x+to_x)*960)
        return [NS(name=text) for text, point, _ in self.words() if abs(point[0]-middle) < 3]


@unittest.skipUnless(HAS_OK, '需要 OK')
class DailyHandoffTests(unittest.TestCase):
    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = CheckpointStore(root/'daily-resume.json')
        self.journal = lambda *a, **k: ActionJournal(root/'pending.json', root/'estate.txt')

    def play(self, key, cafe, *, limit=20, reserve=0, shared=True, stopped=False, two=False, **config):
        """跑一遍一键日常：只勾 key 和后面的一个替身任务。返回（报告，后面那个有没有跑，最后有没有补领）。"""
        from src.tasks import ActivityTask as tasks, DailyUnifiedTask as module
        from src.daily_flow.modules import go_home
        kind = {COFFEE: tasks.CoffeeTask, IDLE: tasks.CoffeeIdleTask, VINE: tasks.VineTask}[key]
        extra = kind(executor=cafe.executor, app=None)
        extra.config = {**extra.default_config, **config}
        if key == VINE:
            extra.run = lambda: self.play_vine(extra, cafe)
        ran, rounds = [], []

        class BountyTask:
            outcome = within = None
            config = {}

            def run(self):
                ran.append(cafe.page)
                self.outcome = failure.Failure(LATER, '', failure.Kind.FINISHED, '做完了')
        later = BountyTask()
        daily = module.DailyUnifiedTask(executor=cafe.executor, app=None)
        daily.checkpoint_store = self.store
        daily.config = {**daily.default_config, key: True, LATER: True, '保存执行报告': False, reward_budget.ENABLED: shared,
                        reward_budget.TRIP_LIMIT: limit, reward_budget.TRIP_RESERVE: reserve}
        cafe.executor.onetime_tasks = [extra, later]
        self.followups = ran
        if two:
            class StreetHuntTask(BountyTask):
                pass
            daily.config['自动刷狼人'] = True
            cafe.executor.onetime_tasks.append(StreetHuntTask())
        for task in (extra, daily):
            task.next_frame, task.sleep, task.ocr = cafe.next_frame, cafe.sleep, cafe.label
        daily.main_page = lambda frame, *_: {'world': go_home.HOME, 'menu': go_home.MENU}.get(cafe.page)
        first = DailyReport.create().finish('completed')
        first.round_stopped = stopped       # 日常本身已整轮停手（#449）
        first.modules.append(ModuleResult('mail', ModuleStatus.COMPLETED, '邮件'))
        again = DailyReport.create().finish('completed')
        again.returned_home = True

        def orchestrator(*args, **kwargs):
            rounds.append(cafe.page)
            return NS(run=lambda: first if len(rounds) == 1 else again)
        clock = lambda: cafe.now
        self.extra = extra
        with patch.object(module, 'DailyOrchestrator', orchestrator), patch.object(module.og, 'my_app', MagicMock(), create=True), \
                patch.object(module, 'ActionJournal', self.journal), patch.object(extras, 'ActionJournal', self.journal), \
                patch.object(tasks, 'ActionJournal', self.journal), \
                patch.object(coffee.Player, 'step', lambda player, *a: cafe.step(player, *a)), \
                patch.object(coffee_business, 'business', lambda *a: {}), patch.object(coffee_business, 'end_step', cafe.end), \
                patch.object(coffee_reward, '_layout', cafe.layout), patch.object(coffee_reward, 'read_reward', cafe.reward), \
                patch.object(coffee_reward, 'balance', lambda *a: Balance(cafe.balance, 300)), \
                patch.object(coffee_idle, 'read_region_words', lambda *a: ('跳过并退出',)), \
                patch.object(coffee_idle, '_income', lambda *_: cafe.cups // 4 * 200), \
                patch('src.daily_flow.activities.unique_hit', lambda frame, features, spec, threshold:
                      SKIP if spec.name.endswith('coffee_skip') and cafe.page == 'ready' else None), \
                patch.object(go_home, '_button', lambda frame: 'close' if cafe.page == 'list' else None), \
                patch.object(go_home, '_text', lambda *a: '咖啡工坊' if cafe.page == 'list' else ''), \
                patch.object(go_home, '_ocr_boxes', cafe.words), \
                patch('src.daily_flow.activities.monotonic', clock), patch('src.daily_flow.page_run.monotonic', clock), \
                patch.object(coffee_idle, 'monotonic', clock):
            daily.run()
        self.shared = daily.shared_budget
        self.mine = next(item for item in first.modules if item.title == key)
        return first, bool(ran), len(rounds) == 2

    def assert_handed_over(self, result, status, *said):
        report, ran, claimed = result
        self.assertEqual((self.mine.status, ran, claimed), (status, True, True), self.mine.note)
        self.assertEqual((report.overall_status, report.pending), ('completed', False))
        for text in said:
            self.assertIn(text, self.mine.note)

    def test_idle_clear_stops_after_the_last_round_the_cap_pays_for(self):
        cafe = Cafe()
        result = self.play(IDLE, cafe, limit=20)
        self.assert_handed_over(result, ModuleStatus.COMPLETED, '已核验领取 1/15，消耗 20 点', '共享额度剩余 0，不足 20', '不再开下一局')
        self.assertEqual((cafe.rounds, cafe.balance, cafe.clicks.count('coffee_claim'), cafe.page), (1, 180, 1, 'world'))
        self.assertTrue(any('共享额度剩余 0，不足 20' in note for note in result[0].notes))

    def test_slow_workshop_exit_still_starts_the_next_task(self):
        cafe = Cafe()

        def after_exit(page):
            if page == 'world' and cafe.rounds:
                cafe.page, cafe.ready = 'loading', cafe.now + 60

        def progress(*_):
            if cafe.page == 'loading':
                if cafe.now < cafe.ready:
                    return '65%'
                cafe.page = 'world'

        cafe.on_page = after_exit
        with patch('src.daily_flow.page_run.loading_percent', new=progress):
            self.assert_handed_over(self.play(IDLE, cafe), ModuleStatus.COMPLETED)
        self.assertEqual(cafe.clicks.count('activity_workshop_exit'), 1)
        self.assertEqual(cafe.page, 'world')

    def test_a_used_up_cap_hands_over_but_a_stopped_round_does_not(self):
        # 并排对照（#449）：额度用完是正常结束，后面照常；整轮停手后不再启动追加任务和补领。
        for name, stopped, late in (('额度用完', False, False), ('日常已停手', True, False), ('额度用完后按了 F10', False, True)):
            with self.subTest(name):
                self.setUp()
                cafe = Cafe()
                if late:
                    cafe.on_page = lambda page, cafe=cafe: page == 'world' and cafe.rounds and setattr(
                        INTERRUPTIONS, 'hard_stop', '已按 F10 停止')
                _, ran, claimed = self.play(IDLE, cafe, limit=20, stopped=stopped)
                self.assertEqual((self.mine.status, ran, claimed, cafe.rounds), {
                    '额度用完': (ModuleStatus.COMPLETED, True, True, 1),
                    '日常已停手': (ModuleStatus.PENDING, False, False, 0),
                    '额度用完后按了 F10': (ModuleStatus.COMPLETED, False, False, 1)}[name])

    def play_vine(self, extra, cafe):
        """真实 VineTask.run、run_activity、vine.Player 和 claim_once 打 self.pages；停在能退出的结算页时交给真实的退回大世界。

        任务对象就是一键日常里的 VineTask，少了哪个方法这里就会报错；只换掉取画面、识字、等待和输入。"""
        import tests.test_vine_reward_shares as sim
        from ok import og
        from src.daily_flow import template_match
        from src.daily_flow.modules import go_home, pc_ui
        from tests import test_vine_shop_newgame as games
        game = self.vine = sim.Settlement(None, [*sim.START, *self.pages], **{
            vine.RETRY_OPTION: 0, vine.PAID_ADVANCE_OPTION: True, '通关后进入下一关': True, '领取次数': 3})
        executor, real, seen, checks = cafe.executor, game.capture, [0], iter(())
        kept = executor.method, executor.feature_set, executor.interaction
        executor.method, executor.feature_set = game.executor.method, game.executor.feature_set
        executor.feature_set.check_size = executor.feature_set.feature_exists = lambda *_: True
        executor.interaction = NS(foreground_input=lambda: game.native)
        game.executor, game.task, game.window.visible_monitors = executor, extra, []
        game.native._check_binding = lambda: None

        def check():
            for error in checks:
                raise error
        game.native.check = check

        def capture():
            nonlocal checks
            if getattr(self, 'shop', False) and game.screen is self.pages[0] and not hasattr(self, 'original'):
                record = self.journal().for_module('vine_shop')
                token = record.begin(ActionPlan('vine', 'shop_upgrade', 'shop', 'vine_upgrade', '核对', mutating=True))
                record.mark_uncertain(token, '未确认')
                self.original = self.journal().scoped_records()['vine_shop']
            seen[0] = seen[0]+1 if self.late is not None and game.screen is self.late[0] else 0
            if self.late and seen[0] == self.late[1]:
                game.now += 1e5         # 在这一页到了总时限
                checks = iter(self.then)
            return real()
        extra.config = {**extra.config, **game.config}
        extra.next_frame, extra.sleep, extra.ocr = capture, game.sleep, game.ocr

        def words(frame, *_):
            page = game.page_of(frame)
            return [(text, (round(x), round(y)), None) for text, x, y, _ in page.words] if page else []
        try:
            with patch('src.daily_flow.activities.unique_hit', template_match.unique_hit), \
                    patch.object(games, 'acquire_window_lease', nullcontext), \
                    patch.object(games, 'run_activity', lambda *_: type(extra).run(extra)), \
                    patch.object(og, 'global_config', NS(get_config=lambda *_: {}), create=True), \
                    patch.object(pc_ui, 'read_pc', lambda *_: NS(page=None)), \
                    patch('src.daily_flow.page_run.monotonic', lambda: game.now), patch.object(go_home, '_ocr_boxes', words):
                game.play()
        finally:
            executor.method, executor.feature_set, executor.interaction = kept
            words = [(text, (round(x), round(y)), None) for text, x, y, _ in getattr(game.screen, 'words', ())]
            with patch.object(go_home, '_ocr_boxes', lambda *_: words):
                cafe.page = 'paid' if go_home.leave_button(object(), None) else 'blank'

    late, then = None, ()
    FREE = Page(*row('30'))

    def test_vine_unclear_settlement_handoff(self):
        for shop, end, limit, conflict in (
                (True, received(235), 5, ''), (True, self.FREE, 4, ''),
                (False, received(240), 5, ''), (True, received(240), 5, ''),
                (True, received(235), 5, '领取奖励'), (True, self.FREE, 4, '跳过'),
                (True, received(235), 5, '缺按钮'), (True, received(235), 5, '无反应')):
            with self.subTest(shop=shop, limit=limit, conflict=conflict, energy=getattr(end, 'energy', None)):
                self.setUp()
                self.__dict__.pop('original', None)
                self.shop = shop
                self.pages = preview('1/15', '消耗:5'), end
                cafe = Cafe()
                words = cafe.words
                exits = []

                def buttons(*_):
                    if cafe.page == 'paid':
                        if conflict == '缺按钮':
                            return words()[:1]
                        if conflict in ('领取奖励', '跳过'):
                            return words() + [(conflict, CLAIM, None)]
                    return words()

                def click(name, point, guard):
                    if cafe.page == 'paid':
                        exits.append(point)
                        if conflict == '无反应':
                            return
                    cafe.click(name, point, guard)

                cafe.words, cafe.native.click_client = buttons, click
                report, _, _ = self.play(VINE, cafe, limit=limit, two=True)
                self.assertEqual(exits, [EXIT] if conflict in ('', '无反应') else [])
                self.assertEqual(self.followups, [] if conflict else ['world', 'world'], self.mine.note)
                self.assertEqual(cafe.page, 'paid' if conflict else 'world')
                self.assertEqual(report.overall_status, 'uncertain' if conflict else 'partial')
                self.assertEqual(self.vine.keys[4:], ['skip_reward' if limit == 4 else 'vine_claim'])
                self.assertEqual(self.journal().scoped_records(), {'vine_shop': self.original} if shop else {})

    def test_vine_ends_at_the_next_settlement_and_hands_over(self):
        ready = preview('1/15', '消耗:5')
        for name, pages, limit, reserve, keys, said in (
                ('领完最后一份', (ready, received(235)), 5, 0, ['vine_claim'], ('已核验领取 1/3', '共享额度剩余 0，不足 5')),
                ('结算页才发现', (ready, self.FREE), 50, 238, ['skip_reward'], ('0/3', '余额 240 扣除 5 后低于预留 238')),
                ('开局前就不够', (ready, self.FREE), 4, 0, ['skip_reward'], ('0/3', '共享额度剩余 4，不足 5'))):
            with self.subTest(name):
                self.setUp()
                self.pages, cafe = pages, Cafe()
                self.assert_handed_over(self.play(VINE, cafe, limit=limit, reserve=reserve), ModuleStatus.COMPLETED, *said)
                self.assertEqual(self.vine.keys[4:], keys)
                self.assertEqual((cafe.page, self.shared.idle_trip.spent), ('world', 5*keys.count('vine_claim')))

    def test_vine_at_its_time_limit_needs_a_confirmed_exit(self):
        ready = preview('1/15', '消耗:5')
        blocked, exits = WindowTemporarilyBlocked('窗口不在前台'), (self.FREE, 1)
        for name, late, then, fine, said in (
                ('能退出的结算页', exits, (), True, '已到总时限，停在可以退出的页面'),
                ('奖励预览', (ready, 2), (), False, '总时限已到'), ('牌局里', ('round', 1), (), False, '总时限已到'),
                ('能退出但按了 F10', exits, (RuntimeError('按下 F10，停止本次前台操作'),), False, 'F10'),
                ('失焦后恢复', exits, (blocked,), True, '停在可以退出的页面'),
                ('失焦没有恢复', exits, (blocked,)*50, False, '')):
            with self.subTest(name):
                self.setUp()
                self.pages, self.late, self.then, cafe = (ready, self.FREE), late, then, Cafe()
                _, ran, claimed = self.play(VINE, cafe, limit=4)
                self.assertEqual((self.mine.status is ModuleStatus.COMPLETED, ran, claimed), (fine,)*3, self.mine.note)
                self.assertNotIn('vine_claim', self.vine.keys)
                self.assertIn(said, self.mine.note)

    def test_a_stall_or_a_pending_record_is_never_a_normal_end(self):
        from src.daily_flow import activities
        for expired, pending, fine in ((True, False, True), (False, False, False), (True, True, False)):
            with self.subTest(expired=expired, pending=pending):
                task, journal = NS(vine_free='共享额度剩余 4，不足 5', vine_claimed='0/3'), NS(has_pending=lambda: pending)
                with patch.object(activities, '_play', side_effect=activities.VineStop('停了', None, expired)), \
                        patch.object(activities, '_can_leave', return_value=True):
                    said = activities.run_activity(task, None, None, journal, 'vine', None, ())
                self.assertEqual(said != '停了', fine)
                self.assertTrue(task.vine_cut_short)

    def test_vine_time_limit_without_a_used_up_cap_is_unchanged(self):
        self.pages, self.late = (preview('1/15', '消耗:5'), received(235)), None
        paid = self.pages[1]
        self.late = paid, 4
        _, ran, claimed = self.play(VINE, Cafe(), limit=300)
        self.assertEqual((self.mine.status, ran, claimed), (ModuleStatus.FAILED, False, False), self.mine.note)
        self.assertIn('总时限已到', self.mine.note)

    def test_reserve_after_a_verified_round(self):
        for key, config in ((IDLE, {}), (COFFEE, {'领取次数': 3})):
            with self.subTest(key):
                self.setUp()
                cafe = Cafe(100)
                self.assert_handed_over(self.play(key, cafe, limit=300, reserve=70, **config), ModuleStatus.COMPLETED,
                                        '余额 80 扣除 20 后低于预留 70', '不再开下一局')
                self.assertEqual((cafe.rounds, cafe.balance), (1, 80))
                saved = self.store.load()
                self.assertIsNotNone(saved)
                self.assertEqual((saved.budget.idle_trip_used, saved.budget.idle_trip_remaining), (20, 10))

    def test_coffee_compares_the_price_of_the_same_stage(self):
        for price, limit, rounds in ((6, 12, 2), (6, 11, 1), (15, 40, 2)):
            with self.subTest(price=price, limit=limit):
                self.setUp()
                cafe = Cafe(price=price)
                self.assert_handed_over(self.play(COFFEE, cafe, limit=limit, 领取次数=5), ModuleStatus.COMPLETED,
                                        f'已核验领取 {rounds}/5', f'不足 {price}')
                self.assertEqual((cafe.rounds, cafe.balance), (rounds, 200-rounds*price))

    def test_first_settlement_that_cannot_be_paid_is_left_without_a_claim(self):
        # 开局前不知道余额或这一关的价格，到结算页才看清。
        for key, limit, reserve, config in ((IDLE, 300, 190, {}), (COFFEE, 300, 190, {'领取次数': 2}), (COFFEE, 19, 0, {'领取次数': 2})):
            with self.subTest(key, limit=limit):
                self.setUp()
                cafe = Cafe()
                self.assert_handed_over(self.play(key, cafe, limit=limit, reserve=reserve, **config), ModuleStatus.COMPLETED,
                                        '已核验领取 0/', '这一份没有领', '剩余 200/300')
                self.assertEqual((cafe.rounds, cafe.balance), (1, 200))
                self.assertNotIn('coffee_claim', cafe.clicks)
                self.assertEqual(cafe.clicks.count(('activity_result', SKIP)), 1)

    def spent_before(self, balance, minutes=0):
        """本轮前面的任务已核验领过一笔，扣后余额为 balance，距现在 minutes 分钟。"""
        now = [1000.]

        def start(cls, config):
            made = START_BUDGET(cls, config)
            made.idle_trip.begin('earlier', 20, balance=balance+20, authorized=20)
            self.assertTrue(made.idle_trip.confirm('earlier', balance=balance, verified=True))
            now[0] += minutes*60
            return made
        self.enterContext(patch.object(reward_budget, 'monotonic', lambda: now[0]))
        self.enterContext(patch.object(reward_budget.SharedBudget, 'start', classmethod(start)))

    def test_a_known_balance_below_cost_and_reserve_starts_nothing(self):
        cases = ((IDLE, 20, 80, 70, {}), (IDLE, 20, 10, 0, {}), (COFFEE, 4, 72, 70, {'领取次数': 2}))
        for key, price, balance, reserve, config in cases:
            with self.subTest(key, balance=balance):
                self.setUp()
                self.spent_before(balance)
                cafe = Cafe(balance)
                self.assert_handed_over(self.play(key, cafe, limit=300, reserve=reserve, **config), ModuleStatus.SKIPPED_NO_WORK,
                                        f'余额 {balance} 扣除 {price} 后低于预留 {reserve}', '没有开始')
                self.assertEqual((cafe.rounds, cafe.clicks), (0, []))

    def test_points_that_may_have_come_back_are_checked_at_the_settlement(self):
        # 差得不多，或过了很久：照常开一局，到结算页按实际余额决定。
        for known, minutes, actual, claims in ((89, 0, 89, 0), (89, 0, 90, 1), (80, 30, 90, 1), (80, 26, 90, None)):
            with self.subTest(known=known, minutes=minutes, actual=actual):
                self.setUp()
                self.spent_before(known, minutes)
                cafe = Cafe(actual)
                self.play(IDLE, cafe, limit=300, reserve=70)
                self.assertIs(self.mine.status, ModuleStatus.SKIPPED_NO_WORK if claims is None else ModuleStatus.COMPLETED)
                self.assertEqual((cafe.rounds, cafe.clicks.count('coffee_claim')), (int(claims is not None), claims or 0))

    def test_points_that_come_back_while_leaving_do_not_spoil_the_end(self):
        for change, fine in ((1, True), (2, True), (3, False), (-1, False)):
            with self.subTest(change=change):
                self.setUp()
                cafe, reads = Cafe(), []
                real = cafe.reward

                def reward(*args, **kwargs):
                    value = real(*args, **kwargs)
                    reads.append(value)
                    if len(reads) == 3:         # 领奖前三次读数刚一致
                        cafe.balance += change
                    return value
                cafe.reward = reward
                _, ran, claimed = self.play(IDLE, cafe, limit=300, reserve=190)
                self.assertEqual((self.mine.status is ModuleStatus.COMPLETED, ran, claimed), (fine,)*3, self.mine.note)
                self.assertEqual(cafe.clicks.count(('activity_result', SKIP)), int(fine))
                self.assertNotIn('coffee_claim', cafe.clicks)

    def test_nothing_is_started_with_an_empty_cap(self):
        for key, limit in ((IDLE, 0), (IDLE, 19), (COFFEE, 3)):
            with self.subTest(key, limit=limit):
                self.setUp()
                cafe = Cafe()
                self.assert_handed_over(self.play(key, cafe, limit=limit, **({'领取次数': 2} if key == COFFEE else {})),
                                        ModuleStatus.SKIPPED_NO_WORK, f'共享额度剩余 {limit}', '没有开始')
                self.assertEqual((cafe.rounds, cafe.clicks), (0, []))

    def test_without_a_shared_limit_nothing_changes(self):
        cafe = Cafe(60)
        self.assert_handed_over(self.play(IDLE, cafe, shared=False, limit=0), ModuleStatus.COMPLETED, '已核验领取 3/15', '剩余 0/300')
        self.assertNotIn('共享', self.mine.note)
        self.assertEqual((cafe.rounds, cafe.balance), (3, 0))
        self.setUp()
        cafe = Cafe()
        self.assert_handed_over(self.play(COFFEE, cafe, shared=False, 领取次数=2), ModuleStatus.COMPLETED)
        self.assertEqual((cafe.rounds, cafe.balance), (2, 160))

    def test_unread_price_stays_a_stop_and_leaves_the_page_to_the_player(self):
        cafe = Cafe()
        cafe.unread = True
        _, ran, claimed = self.play(IDLE, cafe, limit=20)
        self.assertEqual((self.mine.status, ran, claimed, cafe.page), (ModuleStatus.FAILED, False, False, 'ready'))
        self.assertIn('未提交', self.mine.note)
        self.assertEqual(cafe.balance, 200)

    def test_paid_page_without_numbers_hands_over_once(self):
        for key in (COFFEE, IDLE):
            with self.subTest(key=key):
                self.setUp()
                cafe = Cafe()
                read = cafe.reward
                cafe.reward = lambda *a, **kw: None if cafe.page == 'paid' else read(*a, **kw)
                report, ran, again = self.play(key, cafe, two=True, 领取次数=1)
                self.assertEqual((ran, again, report.overall_status), (True, True, 'partial'), self.mine.note)
                self.assertEqual((cafe.page, cafe.clicks.count('coffee_claim'), cafe.rounds), ('world', 1, 1))
                self.assertEqual(self.shared.idle_trip.unverified, 20)
                self.assertEqual(self.followups, ['world', 'world'])

    def test_paid_layout_conflicting_with_claim_text_stops(self):
        cafe = Cafe()
        read = cafe.reward
        cafe.reward = lambda *a, **kw: None if cafe.page == 'paid' else read(*a, **kw)
        words = cafe.words
        cafe.words = lambda *_: words() + ([('领取奖励', CLAIM, None)] if cafe.page == 'paid' else [])
        report, ran, again = self.play(IDLE, cafe, two=True)
        self.assertEqual((ran, again, report.pending, cafe.page), (False, False, True, 'paid'))
        self.assertEqual(cafe.clicks[-1], 'coffee_claim')

    def test_stuck_paid_exit_is_not_retried(self):
        cafe = Cafe()
        read, click = cafe.reward, cafe.click
        cafe.reward = lambda *a, **kw: None if cafe.page == 'paid' else read(*a, **kw)
        exits = []

        def stuck(name, point, guard):
            if cafe.page == 'paid':
                exits.append(point)
                return
            click(name, point, guard)

        cafe.native.click_client = stuck
        report, ran, again = self.play(IDLE, cafe, two=True)
        self.assertEqual((ran, again, report.pending, exits), (False, False, True, [EXIT]))

    def test_missing_receipt_stays_pending(self):
        cafe = Cafe()
        cafe.lost_receipt = True
        report, ran, claimed = self.play(IDLE, cafe, limit=20, two=True)
        self.assertEqual((self.mine.status, ran, claimed, report.pending), (ModuleStatus.UNCERTAIN, False, False, True))
        self.assertTrue(self.journal().for_module('coffee').has_pending())
        self.assertEqual(cafe.clicks.count('coffee_claim'), 1)

    def test_an_earlier_pending_record_does_not_continue(self):
        self.journal().for_module('coffee').begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim',
                                                             '空闲行程 220 → 200，获得道具 20000', mutating=True))
        for limit in (0, 300):
            with self.subTest(limit=limit):
                cafe = Cafe()
                _, ran, claimed = self.play(IDLE, cafe, limit=limit)
                self.assertEqual((self.mine.status, ran, claimed), (ModuleStatus.UNCERTAIN, False, False), self.mine.note)
                self.assertEqual((cafe.rounds, cafe.clicks, cafe.balance), (0, [], 200))

    def test_changed_settings_stay_a_stop(self):
        cafe = Cafe()

        def change(page):
            if page == 'paid':
                self.extra.within.config[reward_budget.TRIP_LIMIT] = 300
        cafe.on_page = change
        with self.assertRaisesRegex(RuntimeError, '共享预算设置已变更'):
            self.play(IDLE, cafe, limit=40)
        self.assertEqual((cafe.rounds, cafe.page), (1, 'paid'))

    def test_a_budget_that_gets_locked_is_not_a_normal_end(self):
        for key, config in ((IDLE, {}), (COFFEE, {'领取次数': 2})):
            with self.subTest(key):
                self.setUp()
                cafe = Cafe()

                def lock(page):
                    if page == 'ready':
                        self.extra.within.shared_budget.idle_trip.journal_locked = True
                cafe.on_page = lock
                _, ran, claimed = self.play(key, cafe, limit=20, **config)
                self.assertNotIn(self.mine.status, (ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK))
                self.assertEqual((ran, claimed, cafe.page, cafe.balance), (False, False, 'ready', 200))


def owner(limit, reserve=0, *, energy=0):
    config = {reward_budget.ENABLED: True, reward_budget.TRIP_LIMIT: limit, reward_budget.TRIP_RESERVE: reserve,
              reward_budget.ENERGY_LIMIT: energy}
    return NS(config=config, shared_budget=reward_budget.SharedBudget.start(config))


class VineHandoffTests(SharesCase):
    PAY = {'领取次数': 3, '通关后进入下一关': True, vine.PAID_ADVANCE_OPTION: True}

    def play(self, *pages, within=None, begin=True, **config):
        import tests.test_vine_reward_shares as sim
        real = sim.Settlement.__init__

        def init(game, *args, **kwargs):
            real(game, *args, **kwargs)
            game.task.within = within
        with patch.object(sim.Settlement, '__init__', init):
            if begin:
                return self.game({**self.PAY, **config}, *pages, after=['challenge', 'stage'])
            return sim.Settlement(self.journal, [*sim.START, *pages], **{vine.RETRY_OPTION: 0, **self.PAY, **config}).play()

    def assert_normal_end(self, game, *said):
        from src.daily_flow.modules import go_home
        ended = stop_outcome.with_shared_end(vine_result('红藤秘弈', game.result, {}, Run()), game.task.vine_free, game.task.vine_claimed)
        self.assertIs(extras.STATUS.get(ended.kind), ModuleStatus.COMPLETED, game.result)
        self.assertFalse(ended.pending)
        for text in said:
            self.assertIn(text, ended.reason)
            self.assertLessEqual(len(ended.reason), 80)
        # 停在能退出的结算页，退回大世界时会点「退出」。
        words = [(text, (round(x), round(y)), None) for text, x, y, _ in game.screen.words]
        with patch.object(go_home, '_ocr_boxes', return_value=words):
            self.assertIsNotNone(go_home.leave_button(object(), None))

    FREE = Page(*row('30'))         # 跳过后的免费退出页

    def test_ends_at_the_receipt_of_the_last_paid_share(self):
        for within, said in ((owner(5), '共享额度剩余 0，不足 5'), (owner(50, 233), '余额 235 扣除 5 后低于预留 233')):
            with self.subTest(said):
                self.setUp()
                game = self.play(preview('1/15', '消耗:5'), received(235), within=within)
                self.assertEqual(game.keys, ['vine_claim'])
                self.assert_normal_end(game, '已核验领取 1/3', said, '不再开下一局')
                self.assertFalse(self.journal.has_pending())

    def test_an_empty_cap_plays_one_free_game(self):
        for quantity, fee in (('1/15', '消耗:5'), ('8/8', '消耗:40')):
            with self.subTest(quantity):
                self.setUp()
                game = self.play(preview(quantity, fee), self.FREE, within=owner(4))
                self.assertEqual((game.keys, game.claims), (['skip_reward'], []))
                self.assert_normal_end(game, '已核验领取 0/3', '共享额度剩余 4，不足 5', '跳过领奖')

    def test_a_settlement_with_its_own_exit_is_not_clicked(self):
        from src.daily_flow.modules import vine_skip
        native = NS(click_client=Mock())
        for hits, want in ((('vine_exit', 'vine_again'), ''), (('vine_exit',), '未确认「跳过」'), ((), '未确认「跳过」')):
            with self.subTest(hits), patch.object(vine_skip, 'result_action', return_value=None):
                self.assertEqual(vine_reward.leave_unpaid(NS(sleep=Mock()), native, self.journal, Mock(),
                                                          lambda frame: lambda name, *a, **k: name in hits, Mock()), want)
        native.click_client.assert_not_called()

    def test_an_unpaid_reward_is_skipped_and_it_ends(self):
        for quantity, fee, stop in (('1/15', '消耗:5', {}), ('8/8', '消耗:40', {}), ('8/8', '消耗:40', {'通关后进入下一关': False})):
            with self.subTest(quantity, stop=stop):
                self.setUp()
                game = self.play(preview(quantity, fee), self.FREE, within=owner(50, 238), **stop)
                self.assertEqual(game.keys, ['skip_reward'])
                self.assert_normal_end(game, '已核验领取 0/3', '余额 240 扣除 5 后低于预留 238', '跳过领奖')
                self.assert_nothing_spent(game)

    def test_a_page_that_changes_before_the_skip_is_not_clicked(self):
        import tests.test_vine_reward_shares as sim
        real = sim.Settlement.click

        def click(game, key, point, guard):
            if key == 'activity_skip_reward':
                game.hover = [self.FREE]
            real(game, key, point, guard)
        with patch.object(sim.Settlement, 'click', click):
            game = self.play(preview('1/15', '消耗:5'), self.FREE, within=owner(50, 238), begin=False, **{'通关后进入下一关': False})
        self.assertIn('变化，停止点击', game.result)
        self.assertNotIn('skip_reward', game.keys)
        self.assert_nothing_spent(game)

    def test_a_record_left_by_someone_else_stops_the_skip(self):
        game = NS(clicks=[])
        native = NS(point=None, click_client=lambda *args: game.clicks.append(args))
        self.journal.for_module('vine').begin(ActionPlan('vine', 'vine_reward', 'result', 'vine_claim', '空闲行程 240 → 235', mutating=True))
        from src.daily_flow.modules import vine_skip
        with patch.object(vine_skip, 'result_action', return_value='skip'), self.assertRaises(PendingOperationError):
            vine_reward.leave_unpaid(NS(sleep=Mock(), info_set=Mock()), native, self.journal.for_module('vine'), Mock(), Mock(), Mock())
        self.assertEqual(game.clicks, [])

    def test_skip_that_is_not_confirmed_is_not_a_normal_end(self):
        blank = Page(title='', heading='', left='', right='')
        game = self.play(preview('1/15', '消耗:5'), blank, within=owner(50, 238), **{'通关后进入下一关': False})
        self.assertEqual(game.keys, ['skip_reward'])
        self.assertIs(failure.known_cause(game.result).kind, failure.Kind.TIMEOUT)

    def test_a_game_taken_over_midway_ends_the_same_way(self):
        import tests.test_vine_reward_shares as sim     # 从牌局中接手，不知道是哪位角色
        paid = received(235, words=(('已领取', 960, 520),))
        with patch.object(sim, 'START', ['round', 'win_summary']):
            game = self.play(preview('1/15', '消耗:5'), paid, within=owner(5), begin=False)
        self.assertEqual(game.keys, ['round', 'win_summary', 'vine_claim'])

    def test_off_keeps_claiming(self):
        game = self.play(preview('1/15', '消耗:5'), received(235), 'challenge', 'stage', 'round', 'win_summary',
                         preview('1/15', '消耗:5', energy=235), received(230))
        self.assertEqual(game.keys.count('vine_claim'), 2)
        self.assertNotIn('skip_reward', game.keys)
        self.assertEqual((game.task.vine_free, game.task.vine_claimed), ('', ''))

    def test_unread_price_stays_a_stop(self):
        game = self.play(preview('1/15', None), within=owner(50))
        self.assertEqual(game.keys, [])
        self.assertIs(failure.known_cause(game.result).kind, failure.Kind.NOT_SUBMITTED)

    def test_locked_budget_or_a_pending_record_never_turns_into_a_free_run(self):
        shared = owner(0)
        shared.shared_budget.idle_trip.journal_locked = True
        game = self.play(preview('1/15', '消耗:5'), self.FREE, within=shared)
        self.assertEqual((game.keys, game.task.vine_free), ([], ''))
        self.assertNotIn(failure.known_cause(game.result).kind, failure.QUIET_KINDS)
        self.setUp()
        self.journal.for_module('vine').begin(ActionPlan('vine', 'vine_reward', 'result', 'vine_claim', '空闲行程 240 → 235', mutating=True))
        game = self.play(preview('1/15', '消耗:5'), self.FREE, within=owner(0), begin=False)
        self.assertEqual((game.keys, game.task.vine_free), ([], ''))
        self.assertIn('待核验', game.result)

    def test_the_reason_is_added_to_whatever_ended_the_free_run(self):
        ended = vine_result('红藤秘弈', '当前挑战已全部通关。未重复进入已通关挑战，请切换到下一位已解锁角色。', {}, Run())
        self.assertIs(stop_outcome.with_shared_end(ended, '', '1/3'), ended)
        said = stop_outcome.with_shared_end(ended, '余额 300 扣除 5 后低于预留 300', '10/10')
        self.assertEqual(said.reason, '当前挑战已全部通关；已核验领取 10/10，余额 300 扣除 5 后低于预留 300，之后跳过领奖')
        self.assertEqual((said.kind, redact(said.reason, 80)), (ended.kind, said.reason))


class LossHandoffTests(unittest.TestCase):
    click, simulate, capture, run_reads, ready = (
        campaign.CampaignTests.click, campaign.CampaignTests.simulate, campaign.RewardReasonCampaignTests.capture,
        campaign.RewardReasonCampaignTests.run_reads, campaign.RewardReasonCampaignTests.ready)

    def test_a_loss_that_took_the_last_share_ends_there(self):
        campaign.RewardReasonCampaignTests.setUp(self)
        self.settings['领取次数'] = 3
        self.task.within = owner(5)
        before, after = self.ready(False)
        paid = dict(self.end, again=(1214, 989))
        with patch.object(vine_reward, 'read_reward', Mock(side_effect=[before]*4+[after]*2)):
            outcome = self.simulate([self.start]*2+[paid]*6)
        self.assertEqual([key for key, _ in self.inputs], ['activity_round', 'vine_claim'])
        self.assertIn('已核验领取 1/3，消耗 5 点空闲行程；共享额度剩余 0，不足 5', outcome)
        self.assertIs(failure.known_cause(outcome).kind, failure.Kind.VERIFIED)
        self.assertFalse(self.journal.has_pending())


class HotelHandoffTests(unittest.TestCase):
    def test_a_chest_the_budget_cannot_pay_ends_the_stay_normally(self):
        why = '共享额度剩余 0，不足 60，未领取住宿激励'
        for text in (f'已点击退房结算页退出，未操作奖励或重新挑战。{why}。', f'已点击退房结算页退出，住宿激励已领取 1 次，未重新挑战。{why}。',
                     f'四层速刷完成：{why}，已退出结算页。', f'第 1/3 轮中止：已点击退房结算页退出，未操作奖励或重新挑战。{why}。'):
            with self.subTest(text):
                cause = failure.known_cause(text)
                self.assertIs(cause.kind, failure.Kind.FINISHED)
                self.assertIn(why, cause.reason)

    def test_only_a_confirmed_shortage_gives_the_chest_up(self):
        case = hotel_sim.ClaimOnceTests()
        for limit, locked, want in ((59, False, None), (300, True, 0)):
            with self.subTest(limit=limit):
                case.setUp()
                self.addCleanup(case.doCleanups)
                shared = reward_budget.ResourceBudget(limit, 0)
                shared.journal_locked = locked
                with patch.object(reward_budget, 'shared_resource', return_value=shared):
                    cost, note = case.claim(*[hotel_sim.offer()]*4)
                self.assertIs(cost if cost is None else int(cost), want)
                self.assertTrue(note.endswith('未领取住宿激励'))
                self.assertFalse(case.pressed)

    @unittest.skipUnless(HAS_OK, '需要 OK')
    def test_next_round_is_not_started_without_budget(self):
        from src.tasks import HotelTask as module
        from src.daily_flow.modules import hotel_special as special
        for claim, limit, within, rounds in ((True, 60, True, 1), (True, 120, True, 2), (True, 60, False, 3), (False, 0, True, 3)):
            with self.subTest(claim=claim, limit=limit, within=within):
                task = module.HotelTask(executor=MagicMock(), app=None)
                task.config = {**task.default_config, module.CFG_RUN_COUNT: 3, special.CFG_CLAIM_REWARD: claim}
                task.sleep = Mock()
                task.within = shared = owner(0, energy=limit) if within else None
                played = []

                def run(task, native, lease, journal, receipt):
                    played.append(receipt)
                    receipt.left = True
                    receipt.won.add((12, 12))
                    receipt.claimed[(12, 12)] = 60
                    if shared and claim:
                        budget = shared.shared_budget.energy
                        budget.begin(str(len(played)), 60, balance=240, authorized=60)
                        budget.confirm_charge(str(len(played)), 60, verified=True)
                    return '已点击退房结算页退出，住宿激励已领取 1 次，未重新挑战。'
                with patch.object(module, 'run_hotel', run):
                    result = task.run_flow(None, None, None)
                self.assertEqual(len(played), rounds)
                self.assertIs(failure.known_cause(result).kind, failure.Kind.FINISHED)
                self.assertEqual('不再开下一轮' in result, rounds < 3)


@unittest.skipIf(street.hunt is None, '需要 NumPy 与 OpenCV')
class StreetHandoffTests(street.Records):
    def hunt(self, city, within, claims=3):
        task = NS(config={street.hunt.CLAIMS: claims, street.hunt.LIMIT: 0}, sleep=city.sleep, info_set=lambda *_: None,
                  log_info=lambda *_: None, executor=NS(feature_set=None), within=within,
                  main_page=lambda frame, *_: street.pc_ui.read_pc(frame).page, in_world=lambda frame, *_: frame.page == 'world')

        with street.stage(city) as native:
            return street.hunt.HuntRun(task, native, NS(), self.journal, street.hunt.settings(task.config), person=city).run()

    def assert_normal_end(self, result, reason):
        self.assertTrue(result.startswith(reason+'，不再领奖。选了'), result)
        self.assertIs(failure.known_cause(result).kind, failure.Kind.FINISHED)
        self.assertFalse(self.journal.for_module('street').has_pending())

    def test_ends_once_the_cap_is_spent(self):
        city = street.Street(*[street.wolf(spot) for spot in street.SPOTS[:3]])
        self.assert_normal_end(self.hunt(city, owner(20)), '共享额度剩余 0，不足 10')
        self.assertEqual((city.trips, city.log.count('claim'), city.page), (242, 1, 'world'))

    def test_an_offer_above_the_cap_is_declined_once(self):
        city = street.Street(*[street.wolf(spot) for spot in street.SPOTS[:3]])
        self.assert_normal_end(self.hunt(city, owner(15)), '共享额度剩余 15，不足 20')
        self.assertEqual((city.trips, city.log.count('claim'), city.log.count('giveup')), (262, 0, 1))

    def test_reserve_is_seen_in_the_city_page_before_any_chase(self):
        city = street.Street(*[street.wolf(spot) for spot in street.SPOTS[1:3]])
        self.assert_normal_end(self.hunt(city, owner(300, 255)), '余额 262 扣除 10 后低于预留 255')
        self.assertEqual((city.trips, city.visited), (262, []))

    def test_a_window_that_changes_is_not_clicked(self):
        city = street.Street(street.wolf(street.SPOTS[0]))
        real = city.click

        def click(name, point, guard):
            def moved():
                if name == 'street_giveup' and city.native.point is not None:
                    city.page = 'world'
                guard()
            return real(name, point, moved)
        city.click = click
        with self.assertRaisesRegex(RuntimeError, '窗口变了'):
            self.hunt(city, owner(15))
        self.assertNotIn('giveup', city.log)

    def test_an_unread_balance_is_neither_paid_nor_declined(self):
        city = street.Street(street.wolf(street.SPOTS[0]))
        real = street.street_ui.balance
        with patch.object(street.hunt.HuntRun, 'exhausted', lambda *a: ''):      # 只看窗口里的这一次
            def play():
                with patch.object(street.Street, 'readers', self.blind_purse):
                    return self.hunt(city, owner(15))
            with self.assertRaisesRegex(RuntimeError, '余额未确认'):
                play()
        self.assertIs(street.street_ui.balance, real)
        self.assertEqual((city.trips, city.log.count('claim'), city.log.count('giveup')), (262, 0, 0))

    @staticmethod
    def blind_purse(city, real=street.Street.readers if street.hunt else None):
        found = real(city)
        for module, readers in found:
            if module is street.street_ui:
                readers['balance'] = lambda frame, task, area=None: Balance(city.trips, 300) if not area and frame.page == 'city' else None
        return found

    def test_locked_budget_still_stops(self):
        shared = owner(300)
        city = street.Street(street.wolf(street.SPOTS[0]))
        shared.shared_budget.idle_trip.journal_locked = True
        with self.assertRaisesRegex(RuntimeError, '待核验'):
            self.hunt(city, shared)
        self.assertEqual(city.trips, 262)

    def test_off_is_unchanged(self):
        city = street.Street(*[street.wolf(spot) for spot in street.SPOTS[:3]])
        self.assertTrue(self.hunt(city, None).startswith('已领到设定的次数'))
        self.assertEqual(city.trips, 202)


@unittest.skipIf(street.hunt is None, '需要 NumPy 与 OpenCV')
class GiveUpReadingTests(unittest.TestCase):
    setUp, ocr, light = street.ReadingTests.setUp, street.ReadingTests.ocr, street.ReadingTests.light

    def test_only_in_the_exact_window(self):
        window = [('可消耗空闲行程领取对应的奖励，是否确认领取？', 960, 420), ('放弃领取', 777, 776), ('领取奖励', 1164, 776), ('x20', 1041, 776)]
        for words, want in ((window, (777, 776)), (window[:3], None), (window+[('放弃', 500, 776)], None),
                            ([window[0], ('放弃领取', 777, 500), *window[2:]], None)):
            self.words = words
            self.assertEqual(street.street_ui.give_up(self.frame, self.task), want)


class ExhaustedTests(unittest.TestCase):
    def test_only_confirmed_shortages_count(self):
        def budget(limit=30, reserve=0, **kw):
            made = reward_budget.ResourceBudget(limit, reserve)
            made.__dict__.update(kw)
            return made
        for made, cost, balance, want in (
                (budget(30), 20, 100, ''), (budget(19), 20, 100, '共享额度剩余 19，不足 20'), (budget(19), 20, None, '共享额度剩余 19，不足 20'),
                (budget(30, 81), 20, 100, '余额 100 扣除 20 后低于预留 81'), (budget(30, 80), 20, 100, ''), (budget(30, 81), 20, None, ''),
                (budget(0), None, 100, ''), (budget(0), 0, 100, ''), (budget(0), 20, 19, ''), (budget(0), 20, '100', ''),
                (budget(0, journal_locked=True), 20, 100, ''), (budget(0, _pending='x'), 20, 100, '')):
            with self.subTest(cost=cost, balance=balance, want=want):
                self.assertEqual(made.exhausted(cost, balance), want)

    def test_start_leaves_room_for_points_that_may_have_come_back(self):
        now = [0.]
        with patch.object(reward_budget, 'monotonic', lambda: now[0]):
            budget = reward_budget.ResourceBudget(300, 70)
            self.assertEqual(budget.cannot_start(20), '')           # 还没读过余额：只看额度
            self.assertEqual(budget.cannot_start(301), '共享额度剩余 300，不足 301')
            budget.begin('a', 20, balance=100, authorized=20)
            budget.confirm('a', balance=80, verified=True)
            for cost, minutes, want in ((20, 0, False), (11, 0, True), (12, 0, False), (12, 2.9, False), (12, 3, True), (20, 26.9, False),
                                        (20, 27, True)):
                now[0] = minutes*60
                with self.subTest(cost=cost, minutes=minutes):
                    self.assertEqual(budget.cannot_start(cost), '' if want else f'余额 80 扣除 {cost} 后低于预留 70')
            now[0] = 0
            self.assertEqual(budget.cannot_start(None), '')
            budget.journal_locked = True
            self.assertEqual(budget.cannot_start(20), '')

    def test_balance_is_the_last_one_really_read(self):
        budget = reward_budget.ResourceBudget(100, 0)
        self.assertIsNone(budget.balance)
        budget.begin('a', 20, balance=100, authorized=20)
        budget.confirm('a', balance=80, verified=True)
        self.assertEqual(budget.balance, 80)
        budget.begin('b', 20, balance=80, authorized=20)
        budget.confirm_charge('b', 20, verified=True)
        self.assertIsNone(budget.balance)


if __name__ == '__main__':
    unittest.main()
