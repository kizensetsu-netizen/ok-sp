"""待核验按操作隔离。只在临时目录落盘，恢复结果和输入驱动由测试提供。"""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.daily_flow.actions import ActionGateway
from src.daily_flow.contracts import ActionPlan, ModuleResult, ModuleStatus
from src.daily_flow.journal import (PendingArchiveError, PendingOperationError, blocking_records,
                                    list_pending_records)
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.report import format_results
from src.daily_flow.window_retry import INTERRUPTIONS, hard_stop
from tests.test_daily_flow import FakeModule
from tests.test_pending_records import Fixture, coffee_record, daily_record, vine_record


def plan(module, action, page, key):
    return ActionPlan(module, action, page, key, '等待新画面', mutating=True)


MAIL = plan('mail', 'mail-1', 'reward_mail', 'mail_all')
SIGN = plan('signin', 'signin-2', 'reward_sign', 'signin_claim')
GIFT = plan('gift', 'gift_buy', 'gift_shop', 'gift_shop_confirm')
DOUBLE = plan('training', 'training_reward', 'double', 'training_confirm')
POTION = plan('training', 'energy_potion', 'amount', 'energy_confirm')
HOTEL = plan('hotel', 'hotel_reward', 'result', '双倍领取')


class Files(Fixture):
    def test_round_locks_exclude_only_valid_in_game_records(self):
        shop = self.write('daily-pending-vine-shop.json', vine_record())
        self.write('daily-pending-coffee.json', coffee_record())
        self.journal.for_module('gift').begin(GIFT)
        before = self.tree()
        records = self.journal.scoped_records()
        self.assertEqual(set(records), {'vine_shop', 'coffee', 'gift'})
        self.assertEqual(self.journal.orchestration_locks(),
                         {key: records[key] for key in ('coffee', 'gift')})
        self.assertFalse(self.journal.has_pending())
        self.assertTrue(self.journal.vine_shop().has_pending())
        self.assertTrue(self.journal.for_module('riding').has_pending())
        self.assertEqual(self.tree(), before)

        for bad in (b'{', dict(vine_record(), expected_page='result')):
            with self.subTest(bad=type(bad)):
                raw = self.write('daily-pending-vine-shop.json', bad)
                records = self.journal.scoped_records()
                self.assertFalse(records['vine_shop'].archivable)
                self.assertEqual(self.journal.orchestration_locks(), records)
                self.assertTrue(self.journal.has_pending())
                self.assertTrue(self.journal.vine_shop().has_pending())
                self.assertEqual(self.tree(), dict(before, **{'daily-pending-vine-shop.json': raw}))
        self.write('daily-pending-vine-shop.json', shop)
        self.assertEqual(self.tree(), before)

    def test_old_records_move_intact_and_only_to_their_own_files(self):
        for claim in (MAIL, SIGN, GIFT, DOUBLE, POTION, HOTEL,
                      plan('estate', 'income', '城市地产', '当前可领取'),
                      plan('estate', 'bonus', '城市地产', '可获得奖励'),
                      plan('reputation', 'reputation-1', 'reward_reputation', 'rep_claim'),
                      plan('achievement', 'achievement-1', 'reward_achievement', 'achievement_claim'),
                      plan('hotel_weekly', 'claim', '每周报酬', 'reward'),
                      plan('hotel_points', 'claim', '积分兑换', 'reward'),
                      plan('hotel_perks', 'activate', '会员特权', '激活'),
                      plan('weekly_review', 'weekly_reward', '永恒与瞬息', 'weekly_claim_confirm'),
                      plan('weekly_review', 'weekly_reward', '告别与焚毁', 'weekly_claim_confirm'),
                      plan('mail', 'mail-2', 'reward_mail', 'mail_claim'),
                      plan('signin', 'signin-1', 'reward_events', 'calendar_claim'),
                      plan('roam', 'roam-1', 'reward_roam', 'roam_claim'),
                      plan('roam', 'roam-2', 'reward_roam', 'footprint_claim'),
                      plan('detective', 'detective-1', 'pass_tasks', 'pass_tasks_claim'),
                      plan('detective', 'detective-2', 'pass_track', 'pass_track_claim'),
                      plan('gift', 'gift_give', 'gift', 'gift_submit'),
                      plan('estate_assist', 'assist_claim', '城市地产', 'assist_claim'),
                      plan('estate_assist', 'assist_again', '协助报告', 'assist_again'),
                      plan('estate_assist', 'assist_start', '角色列表', 'assist_start'),
                      plan('training', 'training_reward', 'single', 'training_confirm'),
                      plan('training', 'training_restart', 'result', 'training_retry'),
                      plan('hotel', 'hotel_reward', 'result', '单倍领取'),
                      plan('riding', 'riding_reward', 'result', 'riding_claim'),
                      plan('street', 'street_reward', 'result', 'street_claim'),
                      plan('vine', 'vine_reward', 'result', 'vine_claim'),
                      plan('exploration', 'open-box-2', 'world', 'f')):
            with self.subTest(claim=claim):
                raw = self.write('daily-pending.json', daily_record(
                    token=f'{claim.module_id}:{claim.action_id}:123', module_id=claim.module_id,
                    action_id=claim.action_id, expected_page=claim.expected_page, target_key=claim.target_key))
                old, = list_pending_records(self.journal)
                self.assertEqual(old.kind, 'daily')
                self.assertFalse(self.journal.has_pending())
                record, = list_pending_records(self.journal)
                self.assertEqual(record.kind, claim.module_id)
                self.assertEqual(record.file_name, f'daily-pending-{claim.module_id.replace("_", "-")}.json')
                self.assertEqual((self.dir / record.file_name).read_bytes(), raw)
                self.assertIn('锁定', record.scope)
                self.archive(record)
                self.assertFalse(list_pending_records(self.journal))
                self.assertIn(raw, self.tree().values())
                self.assertEqual(old.check_hint(), record.check_hint())
                self.assertNotIn('打开对应页面', record.check_hint())

    def test_conflict_does_not_overwrite_either_record(self):
        self.journal.for_module('mail').begin(MAIL)
        self.write('daily-pending.json', daily_record(expected_page='reward_mail'))
        before = self.tree()
        self.assertTrue(self.journal.has_pending())
        self.assertTrue(self.journal.for_module('gift').has_pending())
        self.assertEqual(self.tree(), before)

    def test_replaced_record_is_not_confirmed_changed_or_archived(self):
        journal = self.journal.for_module('mail')
        token = journal.begin(MAIL)
        entry = self.record('mail')
        other = self.write(entry.file_name, daily_record(token=token, expected_page='reward_mail', uncertain=''))
        with self.assertRaises(PendingOperationError):
            journal.confirm(token, '新画面')
        with self.assertRaises(PendingOperationError):
            journal.mark_uncertain(token, '未确认')
        self.assertFalse(journal.withdraw_unsent(token))
        with self.assertRaises(PendingArchiveError):
            self.archive(entry)
        self.assertEqual(journal.path.read_bytes(), other)

    def test_energy_and_trips_only_block_their_own_spending(self):
        energy = (DOUBLE, POTION, HOTEL, plan('training', 'training_restart', 'result', 'training_retry'),
                  plan('weekly_review', 'weekly_reward', '永恒与瞬息', 'weekly_claim_confirm'),
                  plan('weekly_review', 'weekly_reward', '告别与焚毁', 'weekly_claim_confirm'))
        trips = tuple(plan(name, name + '_reward', 'result', name + '_claim')
                      for name in ('coffee', 'riding', 'vine', 'street'))
        for claim in energy + trips:
            with self.subTest(claim=claim):
                owner = self.journal.for_module(claim.module_id)
                token = owner.begin(claim)
                first = self.tree()
                self.assertFalse(self.journal.has_pending())
                self.assertFalse(self.journal.vine_shop().has_pending())
                for other in energy + trips + (MAIL, GIFT):
                    journal = self.journal.for_module(other.module_id)
                    if other in (energy if claim in energy else trips):
                        with self.assertRaises(PendingOperationError):
                            journal.begin(other)
                        self.assertEqual(blocking_records(journal.pending_message(), list_pending_records(self.journal)),
                                         [self.record(claim.module_id)])
                    else:
                        self.assertFalse(journal.has_pending())
                self.assertEqual(self.tree(), first)
                record = self.record(claim.module_id)
                owner.confirm(token, '核对成功')
                if claim in energy:
                    for name in ('历练', '稳定剂', '旅馆', '重案回顾'):
                        self.assertIn(name, record.scope)

    def test_own_file_then_damage_then_shared_trips(self):
        coffee = self.journal.coffee_reward()
        coffee.begin(plan('coffee', 'coffee_reward', 'result', 'coffee_claim'))
        vine = self.journal.for_module('vine')
        self.write('daily-pending-mail.json', b'{')
        self.write(vine.path.name, daily_record(module_id='vine', action_id='vine_reward', expected_page='result',
                                               target_key='vine_claim', token='vine:vine_reward:1'))
        before = self.tree()
        for journal, kind in ((vine, 'vine'), (coffee, 'coffee'), (self.journal, 'mail'),
                              (self.journal.for_module('street'), 'mail')):
            with self.assertRaises(PendingOperationError) as caught:
                journal.assert_clear()
            self.assertEqual(blocking_records(str(caught.exception), list_pending_records(self.journal)),
                             [self.record(kind)])
        self.assertEqual(self.tree(), before)
        self.archive(self.record('vine'))
        self.assertIn('daily-pending-mail.json', vine.pending_message())
        self.assertFalse(self.record('mail').archivable)
        self.assertEqual(coffee.path.read_bytes(), before[coffee.path.name])

    def test_shared_spending_that_starts_between_check_and_write_stops_submission(self):
        from src.daily_flow import journal
        original = journal._write_new
        hotel = self.journal.for_module('hotel')
        training = self.journal.for_module('training')

        def write(path, payload):
            if path == training.path:
                hotel.begin(HOTEL)
            original(path, payload)

        with patch.object(journal, '_write_new', write), self.assertRaises(PendingOperationError):
            training.begin(DOUBLE)
        self.assertFalse(training.path.exists())    # 没有提交过，不留待核记录
        record, = list_pending_records(self.journal)
        self.assertEqual(record.operation, 'hotel:hotel_reward')
        self.assertTrue(training.has_pending())     # 仍按旅馆那一笔拦着

    def test_wrong_item_and_partial_write_never_allow_another_claim(self):
        mail = self.journal.for_module('mail')
        with self.assertRaises(PendingOperationError):
            mail.begin(GIFT)
        self.assertFalse(self.tree())
        for payload in (b'{', daily_record(expected_page='reward_mail', target_key='gift_submit')):
            original = self.write(mail.path.name, payload)
            with self.assertRaises(PendingOperationError):
                self.journal.for_module('gift').begin(GIFT)
            self.assertEqual(self.tree(), {mail.path.name: original})
            self.assertFalse(self.record('mail').archivable)
            self.assertIn('所有', self.record('mail').scope)


class Doubt(FakeModule):
    def __init__(self, claim, title, after=None):
        super().__init__(claim.module_id, title)
        self.claim, self.after = claim, after

    def run(self, task, lease, gateway, **options):
        journal = gateway.journal
        token = journal.begin(self.claim)
        self.calls += 1
        journal.mark_uncertain(token, '未看到到账')
        if self.after:
            self.after(journal)
        # 即使模块自称已回到大世界，编排器也要另取新画面。
        return ModuleResult(self.module_id, ModuleStatus.UNCERTAIN, self.title, self.evidence_level,
                            actions=1, returned_home=True, note='未看到到账')


class Daily(Fixture):
    def setUp(self):
        super().setUp()
        self.addCleanup(INTERRUPTIONS.clear)
        self.task = SimpleNamespace(config={'自动执行授权': True}, recover_daily=Mock(return_value='home'))
        self.gateway = ActionGateway(self.task, self.journal)
        self.mail = Doubt(MAIL, '邮件')
        self.gift = Doubt(GIFT, '每日送礼')
        self.free = FakeModule('roam', '城中漫游')

    def daily(self, *items):
        report = DailyOrchestrator(self.task, items, self.gateway, lease_manager=self.leases).run()
        self.assertIs(self.gateway.journal, self.journal)
        self.assertTrue(report.pending)
        self.assertEqual(report.overall_status, 'uncertain')
        return report

    def test_existing_lock_and_failed_first_check_do_not_claim_progress(self):
        journal = self.journal.for_module('hotel')
        journal.mark_uncertain(journal.begin(HOTEL), '等待核对')
        before = self.tree()
        estate = FakeModule('estate', '城市地产', result=ModuleResult(
            'estate', ModuleStatus.FAILED, '城市地产', returned_home=False, note='起始页未知，未发送输入'))
        self.task.recover_daily.return_value = None
        report = self.daily(estate, self.free)
        self.assertEqual((estate.calls, self.free.calls, report.action_count), (1, 0, 0))
        self.assertIn('旅馆宝箱', report.lock_note)
        self.assertNotIn('其他项目已继续', report.to_observation().headline)
        self.assertIn('城市地产', report.to_observation().headline)
        self.assertIn('分项待核记录 1 笔', format_results(report))
        self.assertEqual(self.tree(), before)

    def test_prior_lock_does_not_hide_a_successful_readonly_item(self):
        journal = self.journal.for_module('hotel')
        journal.mark_uncertain(journal.begin(HOTEL), '等待核对')
        before = self.tree()
        report = self.daily(self.free)
        self.assertEqual(report.action_count, 0)
        self.assertIn('其他项目已继续执行', report.lock_note)
        self.assertIn('分项待核记录 1 笔', format_results(report))
        self.assertEqual(self.tree(), before)

    def test_first_and_middle_doubt_next_run_and_individual_archive(self):
        report = self.daily(self.mail, self.gift, self.free)
        self.assertEqual((self.mail.calls, self.gift.calls, self.free.calls), (1, 1, 1))
        self.assertEqual(self.task.recover_daily.call_count, 2)
        self.assertEqual(report.action_count, 2)
        self.assertEqual(set(self.tree()), {'daily-pending-mail.json', 'daily-pending-gift.json'})
        before = self.tree()
        for run in (report, self.daily(self.mail, self.gift, self.free)):
            view = run.to_observation()
            for text in ('邮件', '每日送礼', '其他项目已继续', '核对'):
                self.assertIn(text, view.headline)
            self.assertIn('不用手动归档', view.note)
            self.assertIsNone(view.record)
            for name in before:
                self.assertIn(name, format_results(run))
        self.assertEqual(self.tree(), before)
        self.assertEqual((self.mail.calls, self.gift.calls, self.free.calls), (1, 1, 2))
        self.assertEqual(self.task.recover_daily.call_count, 2)
        self.archive(self.record('mail'))
        done = FakeModule('mail', '邮件')
        final = self.daily(done, self.gift, self.free)
        self.assertEqual((done.calls, self.gift.calls, self.free.calls), (1, 1, 3))
        self.assertEqual(final.to_observation().record, 'daily-pending-gift.json')
        self.assertEqual(list_pending_records(self.journal), [self.record('gift')])
        self.assertEqual(self.journal.for_module('gift').path.read_bytes(), before['daily-pending-gift.json'])

    def test_last_doubt_does_not_request_recovery(self):
        report = self.daily(self.free, self.mail)
        self.assertEqual((self.free.calls, self.mail.calls), (1, 1))
        self.task.recover_daily.assert_not_called()
        self.assertNotIn('其他项目已继续', report.to_observation().headline)
        self.daily(self.free, self.mail)
        self.assertEqual((self.free.calls, self.mail.calls), (2, 1))

    def test_recovery_skips_energy_and_uses_next_free_menu_entry(self):
        training = Doubt(DOUBLE, '自动历练')
        hotel = Doubt(HOTEL, '旅馆宝箱')
        self.free.supports_menu = True
        self.task.recover_daily.return_value = 'menu'
        report = self.daily(training, hotel, self.free)
        self.assertIs(self.task.recover_daily.call_args.args[0], self.free)
        self.assertTrue(report.modules[0].returned_menu)
        self.assertEqual(report.modules[1].status, ModuleStatus.SKIPPED_PENDING)
        self.assertIn('已跳过', format_results(report))
        self.assertIn('daily-pending-training.json', report.modules[1].note)
        self.daily(hotel, training, self.free)
        self.assertEqual((training.calls, hotel.calls, self.free.calls), (1, 0, 2))

    def test_two_energy_records_each_skip_their_own_item(self):
        self.journal.for_module('training').begin(DOUBLE)
        self.write('daily-pending-hotel.json', daily_record(module_id='hotel', action_id='hotel_reward',
                   expected_page='result', target_key='双倍领取', token='hotel:hotel_reward:1'))
        report = self.daily(Doubt(HOTEL, '旅馆宝箱'), Doubt(DOUBLE, '自动历练'))
        self.assertIsNone(report.to_observation().record)
        for item in report.modules:
            self.assertEqual(item.status, ModuleStatus.SKIPPED_PENDING)
            self.assertIn(self.record(item.module_id).file_name, item.note)

    def test_unknown_page_and_unsupported_menu_stop_this_run(self):
        for outcome in (None, 'menu', RuntimeError('页面被遮挡')):
            with self.subTest(outcome=outcome):
                self.task.recover_daily.side_effect = [outcome]
                report = self.daily(self.mail, self.free)
                self.assertFalse(report.returned_home)
                self.assertEqual(self.free.calls, 0)
                self.assertNotIn('其他项目已继续', report.to_observation().headline)
                self.archive(self.record('mail'))

    def test_stop_during_claim_or_recovery_does_not_continue(self):
        stop = '按下 F10，停止本次前台操作'
        self.mail.after = lambda journal: hard_stop(stop)
        report = self.daily(self.mail, self.free)
        self.task.recover_daily.assert_not_called()
        self.assertIn('F10', ''.join(report.notes))
        self.archive(self.record('mail'))
        self.mail.after = None
        self.task.recover_daily.side_effect = lambda *_: hard_stop(stop) and 'home'
        self.daily(self.mail, self.free)
        self.assertEqual(self.free.calls, 0)
        self.assertEqual(self.record('mail').kind, 'mail')

    def test_write_failure_never_reaches_submit_or_recovery(self):
        with patch('src.daily_flow.journal.os.fsync', side_effect=OSError('写入失败')):
            self.daily(self.gift, self.free)
        self.assertEqual((self.gift.calls, self.free.calls), (0, 0))
        self.task.recover_daily.assert_not_called()
        self.daily(self.gift, self.free)
        self.assertEqual((self.gift.calls, self.free.calls), (0, 1))

    def test_replacement_during_claim_or_recovery_stops(self):
        def replace(journal):
            self.write(journal.path.name, daily_record(expected_page='reward_mail'))
            return 'home'

        self.mail.after = replace
        self.daily(self.mail, self.free)
        self.task.recover_daily.assert_not_called()
        self.archive(self.record('mail'))
        self.mail.after = None
        self.task.recover_daily.side_effect = lambda *_: replace(self.journal.for_module('mail'))
        self.daily(self.mail, self.free)
        self.assertEqual(self.free.calls, 0)
        self.assertEqual(json.loads(self.journal.for_module('mail').path.read_bytes()), daily_record(expected_page='reward_mail'))

    def test_global_unknown_damaged_and_guards_stop_everything(self):
        for name, value in (('daily-pending.json', daily_record(expected_page='未知')),
                            ('daily-pending-gift.json', b'{'), ('estate-pending.txt', b'old'),
                            ('daily-pending-blocked-1.json', b'{}'), ('daily-pending-archiving-1.json', b'{')):
            with self.subTest(name=name):
                raw = self.write(name, value)
                self.daily(self.free)
                self.assertEqual(self.free.calls, 0)
                self.assertEqual(self.tree(), {name: raw})
                (self.dir / name).unlink()

    def test_invalid_settings_do_not_pick_the_first_of_several_global_blocks(self):
        self.task.config['自动执行授权'] = None
        self.write('daily-pending.json', daily_record())
        self.write('daily-pending-mail.json', b'{')
        report = DailyOrchestrator(self.task, [self.free], self.gateway, lease_manager=self.leases).run()
        view = report.to_observation()
        self.assertTrue(view.pending)
        self.assertIsNone(view.record)
        self.assertIn('daily-pending.json', view.note)
        self.assertIn('daily-pending-mail.json', view.note)

    def test_unselected_record_is_still_reported(self):
        self.journal.for_module('gift').begin(GIFT)
        report = self.daily()
        self.assertIn('每日送礼', report.to_observation().headline)
        self.assertNotIn('其他项目已继续', report.to_observation().headline)

    def test_shop_record_of_a_past_vine_game_does_not_mark_the_round(self):
        raw = self.write('daily-pending-vine-shop.json', vine_record())
        for items, status in ((), 'no_work'), ((self.free,), 'completed'):
            report = DailyOrchestrator(self.task, items, self.gateway, lease_manager=self.leases).run()
            self.assertEqual((report.overall_status, report.pending, report.locks), (status, False, {}))
        self.assertEqual(self.free.calls, 1)
        self.journal.for_module('gift').begin(GIFT)     # 别的记录照旧提醒
        report = self.daily(self.free)
        self.assertEqual(report.lock_note, '已锁定每日送礼，其他项目已继续执行')
        self.assertEqual((self.dir / 'daily-pending-vine-shop.json').read_bytes(), raw)

    def test_local_shop_record_does_not_hide_global_protection(self):
        for name, payload in (('daily-pending.json', daily_record(expected_page='unknown')),
                              ('daily-pending-blocked-1.json', b'{}'),
                              ('daily-pending-vine-shop.json', b'{')):
            with self.subTest(name=name):
                self.write('daily-pending-vine-shop.json', vine_record())
                self.write(name, payload)
                before = self.tree()
                report = self.daily(self.free)
                self.assertTrue(report.pending)
                self.assertEqual(self.free.calls, 0)
                self.assertEqual(self.tree(), before)
                for path in before:
                    (self.dir / path).unlink()

    def test_overlay_can_only_close_once_and_cannot_cross_a_guard(self):
        journal = self.journal.for_module('mail')
        token = journal.begin(MAIL)
        self.write('daily-pending-blocked-1.json', b'{}')
        with self.assertRaises(PendingOperationError):
            journal.reserve_overlay_close(token, 'mail')
        (self.dir / 'daily-pending-blocked-1.json').unlink()
        journal.reserve_overlay_close(token, 'mail')
        with self.assertRaises(PendingOperationError):
            journal.reserve_overlay_close(token, 'mail')
        journal.confirm(token, '回执已核对')
        self.assertFalse(list_pending_records(self.journal))


class EstateExit(Fixture):
    def setUp(self):
        super().setUp()
        import numpy  # 在 load_task 临时替换模块前加载，避免重复初始化
        from src.daily_flow.modules import estate, pc_ui
        from src.estate import ESTATE, View
        from tests.test_daily_flow_estate import FakeDriver, FakeExecutor, load_task

        self.addCleanup(INTERRUPTIONS.clear)
        self.task, _ = load_task()
        self.driver = FakeDriver()
        self.task.executor = FakeExecutor(self.driver)
        self.task.executor.feature_set = None
        self.task.config = {'自动执行授权': True}
        self.task.ocr = lambda **kw: []
        self.gateway = ActionGateway(self.task, self.journal)
        self.claim = Doubt(plan('estate', 'income', ESTATE, '当前可领取'), ESTATE, self.save)
        self.claim.pending_exit_page = estate.EstateModule.pending_exit_page
        self.later = FakeModule('mail', '邮件')
        self.later.mode = 'mail'
        self.pages = [ESTATE]
        self.driver.clickable = self.driver.check
        self.driver.send_reward_esc = self.back
        self.enterContext(patch.object(estate, '_read_estate', new=lambda *_: (View(self.page), [], [])))
        self.enterContext(patch.object(pc_ui, 'unique_hit', new=self.hit))

    @property
    def page(self):
        return self.pages[min(len(self.driver.sent), len(self.pages)-1)]

    def hit(self, frame, features, spec, *args, **kwargs):
        marks = {'主界面': ('hud_h', 'hud_tab', 'hud_esc'), '主菜单': ('menu_anchor', 'pass_entry', 'mail_entry'),
                 '弹窗': ('obtained', 'close_text')}
        if spec.name.removeprefix('sp_auto_') in marks.get(self.page, ()):
            return (100, 100)

    def save(self, journal):
        self.original = journal.path.read_bytes()

    def back(self, guard):
        guard()
        self.driver.sent.append('Esc')

    def run_daily(self, presses, continued=False):
        report = DailyOrchestrator(self.task, [self.claim, self.later], self.gateway, lease_manager=self.leases,
                                   propagate_exceptions=(AssertionError, AttributeError, TypeError, ImportError)).run()
        self.assertEqual(self.driver.sent, ['Esc'] * presses)
        self.assertEqual((self.claim.calls, self.later.calls), (1, int(continued)))
        self.assertEqual(report.modules[0].status, ModuleStatus.UNCERTAIN)
        self.assertEqual(report.overall_status, 'uncertain')
        self.assertEqual(report.round_stopped, not continued)
        self.assertEqual(report.modules[1].status, ModuleStatus.COMPLETED if continued else ModuleStatus.PENDING)
        return report

    def test_home_keeps_claim_locked_and_reports_later_work(self):
        self.pages += ['城中动向', '主菜单', '主界面']
        report = self.run_daily(3, True)
        self.assertTrue(report.returned_home)
        self.assertEqual(self.tree(), {'daily-pending-estate.json': self.original})
        for text in ('城市地产', '核对', '其他项目已继续'):
            self.assertIn(text, report.to_observation().headline)

    def test_title_confirmed_but_amount_unreadable(self):
        from src.estate import View
        from src.estate_run import RATE, REJECT
        self.pages.append('主界面')
        with patch('src.daily_flow.modules.estate._read_estate', new=lambda *_: (View(), [], [REJECT + RATE])):
            self.run_daily(1, True)

    def test_menu_with_entry_is_enough(self):
        self.later.supports_menu = True
        self.pages.append('主菜单')
        self.assertTrue(self.run_daily(1, True).modules[0].returned_menu)

    def test_three_escapes_without_change_stop(self):
        self.assertFalse(self.run_daily(3).returned_home)
        self.assertEqual(self.tree(), {'daily-pending-estate.json': self.original})

    def test_unknown_stops_without_input(self):
        self.pages = ['未知']
        self.run_daily(0)

    def test_loading_screen_after_a_press_is_waited_out(self):
        self.pages += ['未知', '主菜单', '主界面']
        left = [12]

        def pause(_):
            if len(self.driver.sent) == 1:
                left[0] -= 1
                if not left[0]:
                    self.pages[1] = '城中动向'
        self.task.sleep.side_effect = pause
        self.assertTrue(self.run_daily(3, True).returned_home)
        self.assertEqual(self.tree(), {'daily-pending-estate.json': self.original})

    def test_unknown_page_after_a_press_never_gets_another_key(self):
        self.pages.append('未知')
        self.run_daily(1)

    def test_reward_popup_after_a_press_stops(self):
        self.pages.append('弹窗')
        self.run_daily(1)

    def test_reward_popup_over_estate_stops_without_input(self):
        self.pages = ['弹窗']
        with patch('src.daily_flow.modules.estate._read_estate', new=lambda *_: self.fail('弹窗挡住了地产')):
            self.run_daily(0)

    def test_mode_popup_is_never_auto_closed(self):
        with patch('src.daily_flow.mode_prompt.dialog_buttons', new=lambda _: True), \
                patch.object(self.task, 'next_frame') as automatic:
            self.run_daily(0)
            automatic.assert_not_called()

    def test_assist_report_over_estate_stops_without_input(self):
        with patch('src.daily_flow.modules.estate_assist_ui.page', new=lambda *_: '协助报告'):
            self.run_daily(0)

    def test_manual_takeover_between_presses(self):
        self.task.sleep.side_effect = lambda _: self.driver.sent and hard_stop('检测到手动操作键盘或鼠标')
        self.run_daily(1)

    def test_focus_lost_before_press(self):
        from src.daily_flow.window_retry import blocked

        def lose_focus(guard):
            blocked('所选窗口不在前台，已停止输入。')
            self.back(guard)
        self.driver.send_reward_esc = lose_focus
        self.run_daily(0)

    def test_timeout_before_press(self):
        def expire(guard):
            self.gateway.deadline = 0
            self.back(guard)
        self.driver.send_reward_esc = expire
        self.run_daily(0)

    def test_record_changed_before_press(self):
        def swap(guard):
            self.write('daily-pending-estate.json', self.original + b' ')
            self.back(guard)
        self.driver.send_reward_esc = swap
        self.run_daily(0)

    def test_second_pending_stops_before_press(self):
        def another(guard):
            self.journal.for_module('gift').begin(GIFT)
            self.back(guard)
        self.driver.send_reward_esc = another
        self.run_daily(0)
        self.assertEqual(set(self.tree()), {'daily-pending-estate.json', 'daily-pending-gift.json'})

    def test_halt_even_on_known_page(self):
        self.claim.halt_on_failure = True
        self.run_daily(0)
        self.task.executor.next_frame.assert_not_called()

    def test_child_session_stays_read_only(self):
        self.driver.is_child_session = True
        self.run_daily(0)


class Estate(Fixture):
    def test_both_drivers_write_before_click_and_confirm_only_the_matching_record(self):
        from src.estate_input import EstateInput
        from src.estate_run import BONUS, INCOME
        from tests.test_child_session_runtime import make_adapter

        adapter, client, _ = make_adapter()
        front = SimpleNamespace(check=Mock(), size=(1920, 1080), _settle_cursor=Mock(), _cursor_tol=lambda: 0)
        for driver, methods, action in ((front, EstateInput, BONUS), (adapter.estate_input(), None, INCOME)):
            with self.subTest(action=action):
                methods = methods or type(driver)
                driver.journal = self.journal.for_module('estate')
                seen = []

                def click(*args, **kwargs):
                    seen.append(self.record('estate').operation)

                front.click = client.on_click = click
                point = (110, 400) if action == BONUS else (330, 110)
                methods.send(driver, action, (SimpleNamespace(name=action, center=lambda: point),))
                self.assertEqual(seen, ['estate:bonus' if action == BONUS else 'estate:income'])
                self.assertFalse(self.journal.has_pending())
                self.assertTrue(driver.journal.has_pending())
                with self.assertRaises(RuntimeError):
                    methods.confirmed(driver, INCOME if action == BONUS else BONUS)
                self.assertTrue(driver.journal.has_pending())
                methods.confirmed(driver, action)
                self.assertFalse(list_pending_records(self.journal))
