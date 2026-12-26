"""一键日常做完后接着跑勾上的单独任务。只用替身，不启动任务，不碰游戏。"""
import importlib.util
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

from src.daily_flow import daily_order, extras
from src.daily_flow.contracts import EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.failure import Failure, Kind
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
                (None, None, '', exit_, True, done), (None, None, '', exit_, False, None)):
            run.task.main_page.return_value, run.leave = page, leave
            with self.subTest(page=page, corner=corner, title=title, leave=leave), \
                 patch.object(go_home, '_button', return_value=corner), patch.object(go_home, '_text', return_value=title), \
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
