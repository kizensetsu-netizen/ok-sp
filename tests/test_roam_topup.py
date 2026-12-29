"""一键日常补足迹的离线回放。"""
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

from src.daily import DONE, TODO, Item
from src.daily_flow import daily_checkpoint_runtime, daily_presets, extras, reward_budget, roam_topup as top
from src.daily_flow.contracts import ModuleResult, ModuleStatus
from src.daily_flow.failure import Kind
from src.daily_flow.modules import energy_refill, roam_list, training_run as training
from src.daily_flow.report import DailyReport
from src.daily_flow.roam_runner import Topup
from src.daily_flow.roam_topup import ENERGY, HOTEL, IDLE, WOLF
from src.daily_flow.window_retry import INTERRUPTIONS


def row(name, value, state=TODO):
    return Item(name, value, '前往', state, '任务')


W = row('揭发并击败敌人1次', '0/1 · 足迹 +40')
H = row('通关1次希尔伯特旅馆', '0/1 · 足迹 +80')
I = row('累计消耗10点空闲行程', '0/10 · 足迹 +30')
E = row('累计消耗150点精力', '60/150 · 足迹 +60')


class TopupTests(unittest.TestCase):
    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        self.config = {**top.DEFAULTS, top.ENABLED_KEY: True, '城中漫游/足迹': True,
                       training.TARGET: '日常筹备', '日常筹备': '实战锻炼',
                       training.ALLOW: True, training.RATE: training.SINGLE,
                       training.RESERVE: 30, energy_refill.LIMIT: 4}
        self.calls, self.locked, self.saved = [], set(), []
        self.started = set()
        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹'))
        self.gateway = NS(journal=NS(for_module=lambda k: NS(has_pending=lambda: k in self.locked)))
        self.home = self.enterContext(patch.object(extras, 'go_home'))
        self.daily = NS(config=self.config, _started_extras=self.started, check_runtime=lambda: None,
                        check_exit_policy=lambda: None, shared_budget=None, info_set=lambda *a: None,
                        executor=NS(onetime_tasks=[]), topup_training=self.train, claim_again=self.claim)
        self.mode = ''
        for key in (WOLF, HOTEL, IDLE):
            def run(task, key=key):
                self.calls.append(key)
                self.settings = task.config
                if self.mode == '异常':
                    raise RuntimeError()
                if self.mode == '手动':
                    INTERRUPTIONS.hard_stop = 'F10'
                reason = '抓到 0 个' if key == WOLF and self.mode == '没人' else '已完成'
                if self.mode == '行程不足':
                    reason = '已核验领取 0/1，消耗 0 点空闲行程；剩余 10/300，已点击「退出」'
                task.outcome = NS(kind=Kind.FINISHED, pending=self.mode == '待核验', quiet=True, reason=reason)
            task = type(extras.TASKS[top.LABELS[key]], (), dict(run=run, check_exit_policy=lambda t: None))()
            task.config = {'抓几个就停': 7, '领取次数': 6, '刷取次数': 3, '自动领取宝箱奖励': True, '自动点会员特权': True,
                           '消耗模式': '全部', '部分领取次数': 8, '其他设置': '保留'}
            self.daily.executor.onetime_tasks.append(task)
            self.saved.append(task)

    def train(self, settings, report):
        self.calls.append(ENERGY)
        self.settings = settings
        return ''

    def claim(self, config, report, *, topup, roam_only):
        self.assertTrue(roam_only)
        self.calls.append('领')
        page = next(self.pages, None)
        self.assertIsNotNone(page, f'多执行了一次：{self.calls}')
        total, rows = page
        topup.total = total
        topup.steps = {step.key: step for item in rows if (step := top.step(item))}

    def play(self, total, rows, *pages):
        def saved():
            return json.dumps([self.config, *(t.config for t in self.saved)], ensure_ascii=False).encode()
        before = saved()
        self.pages = iter(pages)
        runner = Topup(self.daily, self.config, self.gateway)
        if total is not None:
            with patch.object(roam_list, 'scan', return_value=rows):
                runner.inspect(total, None)
        runner.run(self.report)
        self.assertEqual(saved(), before)
        return self.report.notes[-1] if self.report.notes else ''

    def test_catch_and_stop_at_100(self):
        line = self.play(80, [W, H], (120, [H]))
        self.assertEqual(self.calls, [WOLF, '领'])
        self.assertEqual((self.settings['抓几个就停'], self.settings['领取次数']), (1, 0))
        self.assertIn('80 → 120，抓了一个狼人', line)

    def test_unconfirmed_roam_does_not_start_same_round_topup(self):
        self.report.mark_unconfirmed('roam')
        self.assertIn('足迹本轮结果未确认', self.play(80, [W]))
        self.assertEqual(self.calls, [])

    def test_one_hotel(self):
        self.play(50, [W, H], (130, [W]))
        self.assertEqual(self.calls, [HOTEL, '领'])
        self.assertEqual(self.settings['刷取次数'], 1)
        self.assertFalse(self.settings['自动领取宝箱奖励'])
        self.assertFalse(self.settings['自动点会员特权'])   # 会员印章跨局留着，不能替玩家花
        self.assertEqual(self.settings['其他设置'], '保留')

    def test_no_wolf_then_hotel(self):
        self.mode = '没人'
        self.play(80, [H, W], (160, [W]))
        self.assertEqual(self.calls, [WOLF, HOTEL, '领'])

    def test_failed_wolf_returns_home_then_hotel(self):
        def fail(task):
            self.calls.append(WOLF)
            task.outcome = NS(kind=Kind.PARTIAL, quiet=True, pending=False, reason='没走到目标点')

        with patch.object(type(self.saved[0]), 'run', fail):
            self.assertIn('没走到目标点', self.play(80, [W]))
            self.assertFalse(self.report.round_stopped)
            self.home.assert_called_with(self.daily, False)
            self.calls.clear()
            self.play(80, [W, H], (160, [W]))
        self.assertEqual(self.calls, [WOLF, HOTEL, '领'])
        self.assertFalse(self.report.round_stopped)

    def test_both_needed_and_never_spend(self):
        self.config[IDLE] = True
        self.play(10, [I, H, W], (50, [I, H]), (130, [I]))
        self.assertEqual(self.calls, [WOLF, '领', HOTEL, '领'])

    def test_one_idle_round(self):
        self.config.update({IDLE: True, WOLF: False, HOTEL: False})
        self.play(90, [W, H, I], (120, [H]))
        self.assertEqual(self.calls, [IDLE, '领'])
        self.assertEqual((self.settings['消耗模式'], self.settings['部分领取次数']), ('部分', 1))

    def test_energy_three_rounds_and_reserve(self):
        self.config[ENERGY] = True
        self.play(60, [E], (120, []))
        self.assertEqual(self.calls, [ENERGY, '领'])
        estimate = training.estimate(self.settings, daily=True)
        self.assertEqual((estimate.max_runs, estimate.max_energy, estimate.reserve), (3, 90, 30))
        self.assertEqual(self.settings[energy_refill.LIMIT], 0)

    def test_plan_target_and_whole_double_rounds(self):
        from src.daily_flow import consumption_plan as plan
        self.config.update({ENERGY: True, plan.TRAIN_MODE_KEY: plan.MODE_ALL, training.RATE: training.DOUBLE,
                            plan.TRAIN_ALL_PLAN_KEY: plan.training_all_to_config(['燃烧实验'])})
        self.play(60, [E], (120, []))
        self.assertEqual(training.training_options.selected(self.settings, daily=True), '燃烧实验')
        self.assertEqual(training.estimate(self.settings, daily=True).max_runs, 2)
        self.assertEqual(self.settings[training.BUDGET], 120)

    def test_topup_needs_manual_target_even_when_daily_goal_has_no_fallback(self):
        from src.daily_flow import consumption_plan as plan
        opts = training.training_options
        self.config.update({ENERGY: True, opts.AUTO: True, opts.GOAL: True, opts.ONLY: True,
                            opts.DEFAULT_GROUP: opts.CHOOSE, plan.TRAIN_MODE_KEY: plan.MODE_ALL,
                            plan.TRAIN_COUNT_PLAN_KEY: '[]', plan.TRAIN_ALL_PLAN_KEY: '[]'})
        self.assertTrue(plan.training_plan(self.config).ok)
        self.assertIn('历练目标', self.play(60, [E]))
        self.assertFalse(self.calls)

    def test_topup_uses_first_manual_target_and_preserves_daily_goal(self):
        from src.daily_flow import consumption_plan as plan
        opts = training.training_options
        self.config.update({ENERGY: True, opts.AUTO: True, opts.GOAL: True, opts.ONLY: True,
                            plan.TRAIN_MODE_KEY: plan.MODE_ALL, training.RATE: plan.RATE_AUTO,
                            plan.TRAIN_ALL_PLAN_KEY: plan.training_all_to_config(['燃烧实验', '实战锻炼'])})
        self.play(60, [E], (120, []))
        self.assertEqual(self.calls, [ENERGY, '领'])
        self.assertEqual(opts.selected(self.settings, daily=True), '燃烧实验')
        self.assertFalse(self.settings[opts.GOAL])
        self.assertFalse(self.settings[opts.ONLY])
        self.assertEqual((self.settings[training.BUDGET], self.settings[energy_refill.LIMIT]), (90, 0))

    def test_no_target_or_permission(self):
        self.config[ENERGY] = True
        self.config[training.ALLOW] = False
        self.assertIn('允许消耗精力领奖', self.play(60, [E]))
        self.config[training.ALLOW] = True
        self.config['日常筹备'] = ''
        self.assertIn('历练目标', self.play(60, [E]))
        self.assertFalse(self.calls)

    def test_unknown_closed_or_incomplete(self):
        self.play(None, [W])
        self.play(90, [])
        self.play(90, [row(W.name, '1/1 · 足迹 +40', DONE), row(H.name, '0/1'), row(W.name, '0/2 · 足迹 +40')])
        self.assertFalse(self.calls)
        self.home.assert_not_called()

    def test_pending_and_timeout(self):
        self.config[IDLE] = True
        self.locked.add('coffee')
        self.play(90, [I])
        self.locked.add('roam')
        self.play(90, [H])
        self.locked.clear()
        self.report.finish('timed_out')
        self.play(90, [H])
        self.assertFalse(self.calls)

    def test_stops_in_way(self):
        for self.mode in ('手动', '异常', '待核验'):
            with self.subTest(mode=self.mode):
                INTERRUPTIONS.clear()
                self.calls.clear()
                self.report.round_stopped = False
                self.play(90, [W, H])
                self.assertEqual(self.calls, [WOLF])
        self.assertTrue(self.report.pending)

    def test_no_change_or_row_still_open(self):
        for after in (50, 60):
            self.calls.clear()
            self.assertIn('没有变化', self.play(50, [W, H], (after, [W, H])))
            self.assertEqual(self.calls, [HOTEL, '领'])

    def test_shared_cap_and_reserve(self):
        self.config[IDLE] = True
        shared = self.daily.shared_budget = reward_budget.SharedBudget({reward_budget.TRIP_LIMIT: 10})
        self.assertIn('共享额度', self.play(90, [I]))
        shared.idle_trip = reward_budget.ResourceBudget(80, 15)
        self.assertTrue(shared.idle_trip.begin('a', 20, balance=50, authorized=20))
        self.assertTrue(shared.idle_trip.confirm('a', balance=30, verified=True))
        self.assertIn('预留', self.play(90, [I]))
        self.assertFalse(self.calls)

    def test_hotel_in_session_has_priority(self):
        self.saved[1].outcome = NS(kind=Kind.VERIFIED)
        self.play(80, [W, H], (160, [W]))
        self.assertEqual(self.calls, [HOTEL, '领'])

    def test_idle_permission_removed_during_run(self):
        self.config[IDLE] = True
        idle = self.saved[2]

        def run(task):
            self.config[IDLE] = False
            try:
                task.check_runtime()
            finally:
                self.config[IDLE] = True
            self.fail('关闭授权后不应继续速清')

        with patch.object(type(idle), 'run', run):
            self.play(90, [I])
        self.assertTrue(self.report.round_stopped)
        self.assertFalse(self.calls)

    def test_idle_too_short(self):
        self.mode = '行程不足'
        self.config[IDLE] = True
        self.assertIn('空闲行程不够', self.play(90, [I]))
        self.assertEqual(self.calls, [IDLE])

    def test_extra_already_started(self):
        self.started.add('HotelTask')
        self.play(80, [W, H])
        self.assertFalse(self.calls)
        self.play(80, [W], (120, []))
        self.assertEqual(self.calls, [WOLF, '领'])

    def test_classify_by_text_and_gift_step(self):
        self.assertEqual(top.step(row('累计消耗45点精力', '15/45 · 足迹 +20')), top.Step(ENERGY, 30, 20))
        self.assertIsNone(top.step(row('收取邮件', '0/1 · 足迹 +30')))
        step = top.Step(IDLE, 5, 10)
        self.assertIsNone(top.choose(20, [step]))
        self.assertEqual(top.choose(30, [step]), step)

    def test_read_to_first_tick_and_return(self):
        dim = row('登录游戏', '1/1 · 足迹 +20', DONE)
        pages = iter([(E, H, I), (H, I, W), (I, W, dim), (E, H, I)])
        moves = []
        rows = roam_list.collect(lambda: next(pages), moves.append, lambda _: False)
        self.assertEqual(rows, (E, H, I, W, dim))
        self.assertEqual(moves, [False, False, True, True])
        pages = iter([(E, H, I), (H, I, W), (H, I, W)])
        rows = roam_list.collect(lambda: next(pages), moves.append, lambda seen: W in seen)
        self.assertIn('任务列表没读清', self.play(80, rows))
        self.assertFalse(self.calls or self.report.round_stopped)

    def test_wrong_page_takeover_and_scroll_limit(self):
        reader = MagicMock()
        reader.read_page = None
        reader.driver.gateway.journal.assert_clear = lambda: None
        reader.return_value = (E, H, I)
        with patch('src.daily_flow.player_input.PlayerInput') as person:
            person.return_value.__enter__.return_value.any_input = False
            reader.driver.native._scroll_once.return_value = 0
            self.assertFalse(roam_list.scan(reader, 50, lambda rows: False))
            self.assertFalse(INTERRUPTIONS.hard_stop)
            self.assertIsNone(reader.read_page)
            reader.driver.native._scroll_once.assert_called_once()
            def hit(name, *args, **kwargs):
                return name != 'roam_claim'

            reader.side_effect = lambda: reader.read_page(None, reader.task, hit, False, False, '')
            with patch.object(roam_list, '_footprint_total', return_value=50), \
                 patch.object(roam_list, 'read_rows', side_effect=ValueError):
                self.assertFalse(roam_list.scan(reader, 50, lambda rows: False))
            self.assertFalse(INTERRUPTIONS.hard_stop)
            person.return_value.__enter__.return_value.any_input = True
            with self.assertRaises(RuntimeError):
                roam_list.scan(reader, 50, lambda rows: False)
            self.assertTrue(INTERRUPTIONS.hard_stop)
            reader.driver.native._scroll_once.assert_called_once()

    def test_bound_and_stop_once_found(self):
        pages = [tuple(row(str(i+j), '0/1 · 足迹 +20') for j in range(3)) for i in range(13)]
        moves = []
        read = iter([*pages, pages[0]])
        self.assertEqual(len(roam_list.collect(lambda: next(read), moves.append, lambda _: False)), 15)
        self.assertEqual(moves, [False]*12 + [True]*12)
        pages = iter([(E, H, I), (H, I, W), (E, H, I)])
        moves.clear()
        self.assertIn(W, roam_list.collect(lambda: next(pages), moves.append, lambda rows: W in rows))
        self.assertEqual(moves, [False, True])

    def test_live_row_fields_and_dim_tick(self):
        import numpy as np
        frame = np.zeros((1080, 1920, 3), dtype='uint8')
        frame[336:395, 1250] = 255
        frame[504:563, 1250] = 90
        for x, dy in ((1480, 20), (1510, 40), (1570, 0), (1600, -30)):
            frame[533+dy-3:533+dy+4, x-3:x+4] = 60
        def lines(values):
            return [[(text, .99) for text in values]]
        ocr = MagicMock()
        ocr.ocr.side_effect = [lines([E.name, '进度 60/150', '+60', '前往']),
                               lines([H.name, '进度1/1', '+80', ''])]
        self.assertEqual(roam_list.read_rows(frame, ocr), (E, Item(H.name, '1/1 · 足迹 +80', DONE, DONE, '任务')))

    def test_preset_digest_and_preview(self):
        self.assertFalse(top.DEFAULTS[top.ENABLED_KEY])
        self.assertFalse(top.allowed({'城中漫游/足迹': True}))
        digest = daily_checkpoint_runtime.plan_order_and_digest
        old = {'城中漫游/足迹': True}
        self.assertEqual(digest(old), digest({**old, **top.DEFAULTS}))
        self.config.update({IDLE: True, ENERGY: True})
        self.assertEqual(top.preview(self.config), (150, 20))
        data = daily_presets.capture(self.config)
        self.assertIn('20 点空闲行程', daily_presets.preview(data))
        self.assertIn('150 点精力', daily_presets.preview(data))
        for key in top.DEFAULTS:
            other = {**self.config, key: not self.config[key]}
            self.assertNotEqual(digest(self.config), digest(other))
            updates = daily_presets.changes(other, data, daily_presets.daily_order.KEYS)
            if key in (IDLE, ENERGY):
                self.assertNotIn(key, updates)
            else:
                self.assertEqual(updates[key], self.config[key])
        old = {**data, 'options': {k: v for k, v in data['options'].items() if k in daily_presets.OPTIONS}}
        self.assertFalse(daily_presets.changes(self.config, old, daily_presets.daily_order.KEYS)[top.ENABLED_KEY])

    def test_result_view_footprint_advice_from_roam_observation_and_unconfirmed_reasons(self):
        from src.daily import DONE, READY, ROAM, TODO, UNKNOWN, Item, Observation
        from src.daily_flow.roam_topup import advise_from_observation

        # 1. 清晰读出 60/100 缺口：只列能加足迹的任务和对应开关
        obs_deficit = Observation(
            ROAM,
            (
                Item('领取城市地产收益', '0/1 · 足迹 +20', '前往', TODO, '任务'),
                Item('向任意角色送出1份礼物', '0/1 · 足迹 +20', '前往', TODO, '任务'),
                Item('累计消耗120点精力', '0/1 · 足迹 +40', '前往', TODO, '任务'),
                Item('通关1次希尔伯特旅馆', '0/1 · 足迹 +20', '前往', TODO, '任务'),
                Item('足迹 100 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 80 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 60 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                Item('足迹 40 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                Item('足迹 20 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
            ),
            '模板 + OCR',
        )
        adv = advise_from_observation(obs_deficit)
        self.assertIsNotNone(adv)
        self.assertTrue(adv.confirmed)
        self.assertEqual((adv.status, adv.current_points, adv.deficit), ('deficit_advice', 60, 40))
        joined = '\n'.join(adv.suggestions)
        self.assertIn('优先免费项：城市地产', joined)
        self.assertIn('每日送礼', joined)
        self.assertIn('补满可用精力', joined)
        self.assertIn('旅馆', joined)
        self.assertIn('足迹自动补满', adv.note)

        # 2. 有待领取已完成任务时，优先建议先领取再重算
        obs_claim = Observation(
            ROAM,
            (
                Item('登录游戏', '1/1 · 足迹 +20', '领取', READY, '任务'),
                *obs_deficit.items[4:],
            ),
            '模板 + OCR',
        )
        adv_claim = advise_from_observation(obs_claim)
        self.assertEqual((adv_claim.status, adv_claim.confirmed, adv_claim.deficit), ('claim_ready', True, 40))

        # 3. 满 100 且五档已领：提示无需补做
        obs_full = Observation(
            ROAM,
            tuple(Item(f'足迹 {t} 档', '足迹合计 100', '勾选模板', DONE, '奖励') for t in (100, 80, 60, 40, 20)),
            '模板 + OCR',
        )
        adv_full = advise_from_observation(obs_full)
        self.assertEqual((adv_full.status, adv_full.confirmed, adv_full.deficit), ('target_reached', True, 0))
        self.assertIn('无需额外补做', adv_full.summary)

        # 4. 无法确认当前足迹的各类反例：全部明确显示原因，不推测进度
        unconfirmed_cases = (
            ('无档位', Observation(ROAM, (Item('领取地产', '0/1 · 足迹 +20', '前往', TODO, '任务'),), 'OCR', '公测列表 · 奖励档位未可靠读出')),
            ('总数为问号', Observation(ROAM, tuple(Item(f'足迹 {t} 档', '足迹合计 ?', '总数缺失或标记冲突', UNKNOWN, '奖励') for t in (100, 80, 60, 40, 20)), 'OCR')),
            ('总数冲突', Observation(ROAM, (
                Item('足迹 100 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 80 档', '足迹合计 80', '勾选模板', DONE, '奖励'),
                Item('足迹 60 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                Item('足迹 40 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                Item('足迹 20 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
            ), 'OCR')),
            ('档位不全', Observation(ROAM, (
                Item('足迹 100 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 80 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 60 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
            ), 'OCR')),
            ('礼盒状态未知', Observation(ROAM, (
                Item('足迹 100 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 80 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                Item('足迹 60 档', '足迹合计 60', '未确认礼盒标记', UNKNOWN, '奖励'),
                Item('足迹 40 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                Item('足迹 20 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
            ), 'OCR')),
        )
        for label, bad_obs in unconfirmed_cases:
            with self.subTest(label=label):
                bad_adv = advise_from_observation(bad_obs)
                self.assertEqual(bad_adv.status, 'unconfirmed')
                self.assertFalse(bad_adv.confirmed)
                self.assertIsNone(bad_adv.current_points)
                self.assertIsNone(bad_adv.deficit)
                self.assertIn('不推测进度', bad_adv.summary)

        # 5. 待核验阻塞
        adv_pending = advise_from_observation(obs_deficit, pending=True)
        self.assertEqual(adv_pending.status, 'blocked_pending')
        self.assertFalse(adv_pending.confirmed)

        # 6. 非漫游/日常页面不显示足迹建议
        self.assertIsNone(advise_from_observation(Observation('城市地产', (), 'OCR')))

    def test_result_view_footprint_advice_from_daily_report_and_overview_offscreen(self):
        import importlib.util
        import os
        from src.daily_flow.contracts import ModuleResult, ModuleStatus
        from src.daily_flow.report import DailyReport
        from src.daily_flow.roam_topup import advise_from_observation

        # 1. 一键日常部分完成（还差 40 足迹）
        rep_gap = DailyReport.create()
        rep_gap.modules = [
            ModuleResult('estate', ModuleStatus.COMPLETED, '城市地产', note='已核验'),
            ModuleResult('mail', ModuleStatus.SKIPPED_NO_WORK, '邮件', note='领取全部未亮'),
            ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹',
                         note='还差 40 足迹，可见区域没有可领取的项目，已查到末尾；初始 20，足迹 60，距 100 档还差 40，礼盒已领 3/5'),
        ]
        rep_gap.finish('partial')
        obs_gap = rep_gap.to_observation()
        adv_gap = advise_from_observation(obs_gap)
        self.assertTrue(adv_gap.confirmed)
        self.assertEqual((adv_gap.status, adv_gap.current_points, adv_gap.deficit), ('deficit_advice', 60, 40))
        sug_text = '\n'.join(adv_gap.suggestions)
        self.assertNotIn('自动悬赏', sug_text)
        self.assertNotIn('城市地产', sug_text)
        self.assertNotIn('邮件', sug_text)
        self.assertIn('旅馆', sug_text)
        self.assertIn('足迹自动补满', adv_gap.note)

        # 2. 一键日常未启用/未读清/缺读数/数值冲突 -> 明确原因，不推测进度
        rep_no_roam = DailyReport.create()
        rep_no_roam.modules = [ModuleResult('estate', ModuleStatus.COMPLETED, '城市地产', note='已核验')]
        rep_no_roam.finish('completed')
        adv_no_roam = advise_from_observation(rep_no_roam.to_observation())
        self.assertEqual((adv_no_roam.status, adv_no_roam.confirmed), ('unconfirmed', False))
        self.assertIn('不推测进度', adv_no_roam.summary)

        rep_conflict = DailyReport.create()
        rep_conflict.modules = [
            ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹',
                         note='还差 20 足迹；初始 20，足迹 60，礼盒已领 3/5'),
        ]
        rep_conflict.finish('partial')
        adv_conflict = advise_from_observation(rep_conflict.to_observation())
        self.assertEqual((adv_conflict.status, adv_conflict.confirmed), ('unconfirmed', False))
        self.assertIn('不一致', adv_conflict.summary)

        # 3. 离屏 Overview 渲染验证（含一键日常与城中漫游观察页）
        if importlib.util.find_spec('PySide6') and importlib.util.find_spec('ok'):
            os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
            from PySide6.QtWidgets import QApplication
            from src.overview import Overview
            app = QApplication.instance() or QApplication([])
            view = Overview()
            self.addCleanup(view.deleteLater)
            view.show_observation(obs_gap)
            app.processEvents()
            rendered = view.toPlainText()
            self.assertIn('足迹缺口建议（只读）', rendered)
            self.assertIn('当前足迹 60/100，还差 40 足迹', rendered)
            self.assertIn('足迹自动补满', rendered)
            self.assertIn('补满可刷狼人', rendered)
            self.assertIn('补满可打旅馆', rendered)
            self.assertNotIn('自动悬赏', rendered)

            view.show_observation(rep_no_roam.to_observation())
            app.processEvents()
            rendered_unconf = view.toPlainText()
            self.assertIn('足迹缺口建议（只读）', rendered_unconf)
            self.assertIn('无法确认当前足迹，不推测进度', rendered_unconf)

            # 同步验证城中漫游单页观察在 Overview 中的只读渲染（缺口与未确认）
            from src.daily import DONE, ROAM, TODO, UNKNOWN, Item, Observation
            roam_obs = Observation(
                ROAM,
                (
                    Item('领取城市地产收益', '0/1 · 足迹 +20', '前往', TODO, '任务'),
                    Item('足迹 100 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                    Item('足迹 80 档', '足迹合计 60', '足迹不足', TODO, '奖励'),
                    Item('足迹 60 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                    Item('足迹 40 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                    Item('足迹 20 档', '足迹合计 60', '勾选模板', DONE, '奖励'),
                ),
                '模板 + OCR',
            )
            view.show_observation(roam_obs)
            app.processEvents()
            rendered_roam = view.toPlainText()
            self.assertIn('足迹缺口建议（只读）', rendered_roam)
            self.assertIn('优先免费项：城市地产', rendered_roam)

            roam_unknown = Observation(
                ROAM,
                (Item('足迹 100 档', '足迹合计 ?', '总数缺失或标记冲突', UNKNOWN, '奖励'),),
                'OCR',
            )
            view.show_observation(roam_unknown)
            app.processEvents()
            self.assertIn('足迹总数未读清', view.toPlainText())

    def test_topup_failure_surfaces_real_reason_and_advice_in_roam_headline(self):
        from src.daily_flow import minimap_lock
        from src.daily_flow.failure import Failure, known_cause
        from src.daily_flow.report import report_failure, result_rows
        from src.daily_flow.roam_topup import advise_from_observation

        roam_note = ('还差 30 足迹，可见区域没有可领取的项目，已查到末尾，初始 0，足迹 70，'
                     '距 100 档还差 30，礼盒已领 3/5，已回到主菜单，继续下一项')
        for raw, expect_reason, expect_advice in (
            (minimap_lock.STOP, '未确认小地图锁定状态', '锁定玩家视角'),
            (minimap_lock.MANUAL, '小地图已锁定方向', '锁定玩家视角'),
        ):
            with self.subTest(raw=raw[:10]):
                cause = known_cause(raw)
                self.report = DailyReport.create().finish('partial')
                self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
                outcome = Failure('自动刷狼人（实验）', '启动阶段', cause.kind, cause.reason, cause.action)
                with patch.object(type(self.saved[0]), 'run', lambda task: setattr(task, 'outcome', outcome)):
                    self.play(70, [W])
                top_fail = report_failure(self.report)
                headline = top_fail.headline()
                obs = self.report.to_observation()
                self.assertEqual(obs.headline, headline)
                self.assertIn(f'还差 30 足迹，刷狼人没做成：{expect_reason}', headline)
                self.assertIn(expect_advice, top_fail.suggestion())
                self.assertNotIn('可见区域没有可领取的项目', headline)
                self.assertNotIn('手动完成任务', top_fail.suggestion())
                row_text = dict(result_rows(self.report))['结果 · 城中漫游/足迹']
                self.assertIn(f'还差 30 足迹，刷狼人没做成：{expect_reason}', row_text)
                self.assertLessEqual(len(row_text.partition('：')[2]), 80)
                adv = advise_from_observation(obs)
                self.assertTrue(adv.confirmed)
                self.assertEqual((adv.current_points, adv.deficit), (70, 30))
                self.assertNotIn('child_suggestion', self.report.as_dict()['modules'][0])

        # 子任务已被改写过的展示原因也要保留子任务自己的建议。
        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
        hotel_fail = Failure('希尔伯特旅馆', '启动阶段', Kind.NOT_SUBMITTED, '难度 1 还没有配队',
                             '打开「旅馆自动选人」；或在登记页选中这一档，点「配置阵容」配好队伍后再启动')
        with patch.object(type(self.saved[1]), 'run', lambda task: setattr(task, 'outcome', hotel_fail)):
            self.play(50, [H])
        top_fail = report_failure(self.report)
        self.assertIn('还差 50 足迹，打旅馆没做成：难度 1 还没有配队', top_fail.headline())
        self.assertIn('打开「旅馆自动选人」', top_fail.suggestion())

        # 补满前被设置/列表/缺补法拦住、或超长原因遵守现有 80 字上限。
        self.config.update({ENERGY: True, training.ALLOW: False})
        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
        self.play(60, [E])
        top_fail = report_failure(self.report)
        self.assertIn('还差 40 足迹，补做历练没做成：未打开「允许消耗精力领奖」', top_fail.headline())
        self.assertIn('允许消耗精力领奖', top_fail.suggestion())

        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
        self.play(70, [])
        top_fail = report_failure(self.report)
        self.assertIn('还差 30 足迹，足迹补满没做成：任务列表没读清', top_fail.headline())
        self.assertIn('城中漫游', top_fail.suggestion())

        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
        self.play(70, [row('收取邮件', '0/1 · 足迹 +30')])
        top_fail = report_failure(self.report)
        self.assertIn('还差 30 足迹，足迹补满没做成：没有允许的补法', top_fail.headline())
        self.assertIn('足迹自动补满', top_fail.suggestion())

        long_reason = '，'.join(['小地图定位校验超时', '画面一直没有稳定下来'] * 5)
        long_fail = Failure('自动刷狼人（实验）', '启动阶段', Kind.TIMEOUT, long_reason, '回到大世界后再启动')
        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
        with patch.object(type(self.saved[0]), 'run', lambda task: setattr(task, 'outcome', long_fail)):
            self.play(70, [W])
        top_fail = report_failure(self.report)
        brief_reason = top_fail.brief().partition('：')[2]
        self.assertEqual(len(brief_reason), 80)
        self.assertTrue(brief_reason.endswith('…'))
        self.assertIn(long_reason, self.report.to_observation().detail)
        self.assertLessEqual(len(dict(result_rows(self.report))['结果 · 城中漫游/足迹'].partition('：')[2]), 80)

    def test_roam_headline_unchanged_when_topup_disabled_succeeded_or_unneeded(self):
        from src.daily_flow.report import report_failure

        roam_note = ('还差 30 足迹，可见区域没有可领取的项目，已查到末尾，初始 0，足迹 70，'
                     '距 100 档还差 30，礼盒已领 3/5，已回到主菜单，继续下一项')
        # 1. 没开补满：保持原样
        no_topup = DailyReport.create().finish('partial')
        no_topup.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))
        self.assertEqual(
            report_failure(no_topup).headline(),
            '一键日常 · 城中漫游/足迹｜部分完成：还差 30 足迹，可见区域没有可领取的项目，已查到末尾｜建议：需要时手动完成任务补足足迹',
        )

        # 2. 补满做成了：roam 变为已完成，保持原样
        self.report = DailyReport.create().finish('partial')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.PARTIAL, '城中漫游/足迹', note=roam_note))

        def claim_done(config, report, *, topup, roam_only):
            self.claim(config, report, topup=topup, roam_only=roam_only)
            report.modules.append(ModuleResult('roam', ModuleStatus.COMPLETED, '城中漫游/足迹',
                                               note='初始 70，足迹 110，已达 100 档，礼盒已领 5/5'))

        self.daily.claim_again = claim_done
        self.play(70, [W], (110, []))
        self.assertEqual(
            report_failure(self.report).headline(),
            '一键日常 · 本轮结束｜已核验：已核验 1 项，无可领或冷却中 0 项｜建议：无需操作',
        )

        # 3. 补满根本不用做（已达 100）：保持原样
        self.report = DailyReport.create().finish('completed')
        self.report.modules.append(ModuleResult('roam', ModuleStatus.COMPLETED, '城中漫游/足迹',
                                                note='初始 0，足迹 100，已达 100 档，礼盒已领 5/5'))
        self.assertEqual(self.play(100, [W]), '')
        self.assertEqual(
            report_failure(self.report).headline(),
            '一键日常 · 本轮结束｜已核验：已核验 1 项，无可领或冷却中 0 项｜建议：无需操作',
        )


if __name__ == '__main__':
    unittest.main()
