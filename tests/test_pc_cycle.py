from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.daily_flow.actions import ActionGateway, WindowLeaseManager
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.frame_gate import FrameGate
from src.daily_flow.window_retry import INTERRUPTIONS
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.journal import ActionJournal
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.modules.mail import MailModule
from src.daily_flow.modules.detective import DetectiveModule, TASKS, TRACK
from src.daily_flow.modules.pc_ui import TODO_TRAINING, page, read_pc
from src.daily import Item, TODO as ROAM_TODO, READY as ROAM_READY
from src.daily_flow.modules.reward_ui import (
    CLOSE, ESC, EVENTS, HOME, MAIL, MENU, OVERLAY, PC, ROAM, SIGN, Profile, Snapshot, Target,
)
from src.daily_flow.modules.roam import RoamModule
from src.daily_flow.modules.signin import DONE, READY, WAIT, SignInModule


class PcCycleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.journal = ActionJournal(root/'action.json', root/'estate.txt')
        self.task = SimpleNamespace(info_set=lambda *_: None, sleep=lambda _: None)
        self.gateway = ActionGateway(self.task, self.journal)
        self.home = page(HOME)
        self.menu = page(MENU, (Target('mail_entry', (1414, 326)),))
        self.ready = page(MAIL, (Target('mail_all', (380, 980)),), ('all_ready',))
        self.done = page(MAIL, payload=('all_done',))
        self.overlay = Snapshot(OVERLAY, (Target(CLOSE, (960, 910)),))
        self.sent = []

    def test_home_uses_esc_for_both_toolbar_states(self):
        frame = SimpleNamespace(shape=(1080, 1920, 3))
        hits = {'hud_h'}

        def find(_, features, spec, threshold):
            return (1, 1) if spec.name.removeprefix('sp_auto_') in hits else None

        module = 'src.daily_flow.modules.pc_ui'
        with patch(module+'.unique_hit', find), patch(module+'._estate_home') as confirm:
            for third in ('hud_tab', 'hud_j'):
                for icon in ('hud_alt', 'hud_esc'):
                    hits.update((third, icon))
                    for mode, blocker in (('signin', 'events_anchor'), ('mail', 'mail_anchor'), ('roam', 'roam')):
                        self.assertEqual(read_pc(frame, self.task, None, mode), self.home)
                        hits.add(blocker)
                        self.assertEqual(read_pc(frame, self.task, None, mode), Snapshot())
                        hits.remove(blocker)
                    hits.difference_update((third, icon))
            confirm.assert_not_called()
            hits.add('hud_alt')
            confirm.return_value = True
            self.assertEqual(read_pc(frame, self.task, None, 'mail'), self.home)
            confirm.assert_called_once_with(frame, self.task, None)
            confirm.return_value = False
            self.assertEqual(read_pc(frame, self.task, None, 'mail'), Snapshot())
            confirm.reset_mock()
            confirm.return_value = True
            for blocker in ('obtained', 'close_text', 'menu_anchor', 'menu_label', 'events_anchor'):
                hits.add(blocker)
                self.assertEqual(read_pc(frame, self.task, None, 'signin'), Snapshot())
                hits.remove(blocker)
            for remaining in (set(), {'mail_footer'}, {'mail_footer', 'hud_h'}):
                hits.clear()
                hits.update(remaining)
                self.assertEqual(read_pc(frame, self.task, None, 'mail'), Snapshot())
            hits.clear()
            hits.add('mail_anchor')
            self.assertEqual(read_pc(frame, self.task, None, 'mail'), Snapshot('reward_unread', payload=('邮件',)))
            confirm.assert_not_called()

    def test_tab_on_horseback_confirms_home_and_rules_out_title(self):
        import numpy as np
        from src.title_readonly import title_screen
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[:100] = 120
        seen = {'sp_auto_hud_h', 'sp_auto_hud_alt'}
        def find(_, features, spec, threshold):
            if spec.name in seen or (spec.name == 'sp_auto_hud_tab' and
                                     spec.region[1] <= 984/1080 and spec.region[3] >= 1008/1080):
                return (1842, 996)
        with patch('src.daily_flow.modules.pc_ui.unique_hit', find):
            self.assertEqual(read_pc(frame, self.task, None, 'mail'), self.home)
        seen.clear()
        self.task.executor = SimpleNamespace(feature_set=object())
        with patch('src.daily_flow.template_match.unique_hit', find):
            self.assertEqual(title_screen(frame, self.task), ('game', ()))

    def run_screens(self, module, *screens):
        state = iter(screens)
        self.current = next(state)
        def send(key, _):
            self.sent.append(key)
            self.current = next(state, self.current)
        driver = SimpleNamespace(send=send)
        with WindowLeaseManager().acquire() as lease:
            return module(Profile(execution_scope=PC)).execute(
                self.task, lease, self.gateway, driver, lambda: self.current)

    def mail(self, *screens):
        return self.run_screens(MailModule, *screens)

    def test_open_menu_direct_entry_and_home_esc(self):
        tasks = page(TASKS, (Target('pass_track_tab', (797, 64)),), ('done', 16, 200, 7200, False, False))
        track = page(TRACK, (Target('pass_tasks_tab', (888, 64)),), ('done', 16, 200, 7200, False, False))
        cases = (
            (SignInModule, 'events_entry', (page(SIGN, payload=(DONE,) * 7),)),
            (MailModule, 'mail_entry', (self.done,)),
            (RoamModule, 'roam_entry', (page(ROAM, payload=(100, (), (), (100, 80, 60, 40, 20))),)),
            (DetectiveModule, 'pass_entry', (tasks, track)),
        )
        for module, entry, path in cases:
            with self.subTest(entry=entry):
                menu = page(MENU, (Target(entry, (500, 480)),))
                for start in ((), (self.home,)):
                    self.sent.clear()
                    result = self.run_screens(module, *start, menu, *path, self.home)
                    self.assertTrue(result.returned_home)
                    self.assertEqual(self.sent[:len(start)+1], ([ESC] if start else []) + [entry])
                    self.assertEqual(self.sent.count(entry), 1)
                self.sent.clear()
                self.run_screens(module, page(MENU))
                self.assertEqual(self.sent, [])

    def test_locked_roam_hands_menu_to_mail_and_reports_skips_together(self):
        from src.daily_flow.contracts import ModuleResult
        from src.daily_flow.menu import TODO_LOCKED
        from src.daily_flow.report import result_rows
        profile = Profile(execution_scope=PC)
        roam, mail = RoamModule(profile), MailModule(profile)
        mail.order = roam.order + 1
        locked = page(MENU, payload=(TODO_LOCKED,))
        self.assertEqual(self.run_screens(RoamModule, self.home, locked, self.home).status,
                         ModuleStatus.SKIPPED_NO_WORK)
        self.assertEqual(self.sent, [ESC, ESC])
        self.sent.clear()

        def simulate(module, task, lease, gateway, **options):
            views = iter([locked] if module is roam else [self.menu, self.done, self.menu])
            self.current = next(views)
            def send(key, _):
                self.sent.append(key)
                self.current = next(views)
            return module.execute(task, lease, gateway, SimpleNamespace(send=send),
                                  lambda: self.current, **options)

        with patch('src.daily_flow.modules.reward_cycle.RewardModule.run', simulate):
            report = DailyOrchestrator(self.task, [roam, mail], self.gateway,
                                       config={'自动执行授权': True}).run()
        self.assertEqual(self.sent, ['mail_entry', ESC])
        self.assertEqual(report.overall_status, 'completed')
        self.assertTrue(report.returned_menu)
        self.assertFalse(self.journal.has_pending())
        report.modules.append(ModuleResult('training', ModuleStatus.SKIPPED_NO_WORK, '历练', note=TODO_LOCKED))
        rows = [(key, value) for key, value in result_rows(report) if '未解锁' in value]
        self.assertEqual(rows, [('结果 · 城中漫游/足迹、历练', '已跳过：' + TODO_LOCKED)])

    def test_both_calendar_orders_check_each_once(self):
        menu = page(MENU, (Target('events_entry', (449, 481)),))
        ready = (DONE, READY) + (WAIT,)*5
        taken = (DONE, DONE) + (WAIT,)*5
        first = Target('calendar_entry', (136, 212))
        second = Target('sign_entry', (124, 319))
        opening = page(SIGN, (first, Target('signin_claim', (818, 772))), ready)
        calendar = page(EVENTS, (second, Target('calendar_claim', (1275, 490))), ready)
        done_sign = page(SIGN, (first,), taken)
        done_calendar = page(EVENTS, (second,), taken)
        for screens, steps in (
            ((opening, done_sign, calendar, done_calendar), ['signin_claim', 'calendar_entry', 'calendar_claim']),
            ((calendar, done_calendar, opening, done_sign), ['calendar_claim', 'sign_entry', 'signin_claim']),
            ((done_sign, done_calendar), ['calendar_entry']),
        ):
            self.sent.clear()
            result = self.run_screens(SignInModule, self.home, menu, *screens, self.home)
            self.assertEqual(self.sent, [ESC, 'events_entry', *steps, ESC])
            self.assertEqual(result.verified_actions, len(steps)-1)
            self.assertTrue(result.returned_home)
            self.assertFalse(self.journal.has_pending())

    def test_sign_no_tab_and_unconfirmed_claim(self):
        menu = page(MENU, (Target('events_entry', (449, 481)),))
        no_tab = page(SIGN, (), (DONE,) + (WAIT,)*6)
        result = self.run_screens(SignInModule, self.home, menu, no_tab, self.home)
        self.assertEqual(self.sent, [ESC, 'events_entry', ESC])
        self.assertTrue(result.returned_home)
        self.assertEqual(result.status, ModuleStatus.PARTIAL)
        self.sent.clear()
        opening = page(SIGN, (Target('calendar_entry', (136, 212)), Target('signin_claim', (624, 772))),
                       (READY,) + (WAIT,)*6)
        result = self.run_screens(SignInModule, self.home, menu, opening, self.overlay, opening)
        self.assertEqual(self.sent, [ESC, 'events_entry', 'signin_claim', CLOSE])
        self.assertTrue(self.journal.has_pending())
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)

    def test_mail_disabled_after_one_submission(self):
        result = self.mail(self.home, self.menu, self.ready, self.overlay, self.done, self.menu, self.home)
        self.assertEqual(self.sent, [ESC, 'mail_entry', 'mail_all', CLOSE, ESC, ESC])
        self.assertEqual(result.verified_actions, 1)
        self.assertTrue(result.returned_home)
        self.assertFalse(self.journal.has_pending())

    def test_mail_uses_latest_point_after_small_shifts(self):
        def shifted(key, x, y):
            return page(MENU, (Target(key, (x, y)),)) if key == 'mail_entry' else page(
                MAIL, (Target(key, (x, y)),), ('all_ready',))

        screens = iter([self.menu, shifted('mail_entry', 1415, 326), shifted('mail_entry', 1413, 327),
                        *([Snapshot()] * 15), self.ready, shifted('mail_all', 381, 982),
                        shifted('mail_all', 382, 981), self.done, self.done, self.done, self.home, self.home])
        def send(key, targets):
            self.sent.append((key, next(t.point for t in targets if t.key == key)))

        with WindowLeaseManager().acquire() as lease:
            result = MailModule(Profile(execution_scope=PC)).execute(
                self.task, lease, self.gateway, SimpleNamespace(send=send), lambda: next(screens))
        self.assertEqual(self.sent, [('mail_entry', (1413, 327)), ('mail_all', (382, 981)), (ESC, None)])
        self.assertEqual(result.verified_actions, 1)
        self.assertFalse(self.journal.has_pending())

    def test_mail_fresh_check_blocks_changed_or_ambiguous_target(self):
        target = Target('mail_all', (380, 983))
        for changed in (self.done, self.menu, page(MAIL, (target,), self.ready.payload),
                        page(MAIL, (target, target), self.ready.payload),
                        page(MAIL, (Target('other', (380, 980)),), self.ready.payload)):
            with self.subTest(changed=changed), WindowLeaseManager().acquire() as lease:
                self.sent.clear()
                screens = iter([self.menu]*3 + [self.ready]*2 + [changed])
                driver = SimpleNamespace(send=lambda key, _: self.sent.append(key))
                result = MailModule(Profile(execution_scope=PC)).execute(
                    self.task, lease, self.gateway, driver, lambda: next(screens, self.home))
                self.assertEqual(self.sent, ['mail_entry'])
                self.assertEqual(result.status, ModuleStatus.FAILED)
                self.assertFalse(self.journal.has_pending())

    def test_pass_collects_experience_before_track_and_stops_after_receipts(self):
        menu = page(MENU, (Target('pass_entry', (1466, 460)),))
        tasks_tab = Target('pass_tasks_tab', (888, 64))
        track_tab = Target('pass_track_tab', (797, 64))
        track = page(TRACK, (tasks_tab,), ('done', 15, 400, 6400, False, True))
        tasks = page(TASKS, (track_tab, Target('pass_tasks_claim', (1404, 989))),
                     ('ready', 15, 400, 6400, False, True))
        gained = page(TASKS, (track_tab,), ('done', 16, 200, 7200, True, False))
        earned = page(TRACK, (tasks_tab, Target('pass_track_claim', (1404, 989))),
                      ('ready', 16, 200, 7200, True, False))
        done = page(TRACK, (tasks_tab,), ('done', 16, 200, 7200, False, False))
        result = self.run_screens(DetectiveModule, self.home, menu, track, tasks, gained, earned,
                                  self.overlay, done, menu, self.home)
        self.assertEqual(self.sent, [ESC, 'pass_entry', 'pass_tasks_tab', 'pass_tasks_claim',
                                     'pass_track_tab', 'pass_track_claim', CLOSE, ESC, ESC])
        self.assertEqual(result.verified_actions, 2)
        self.assertTrue(result.returned_home)
        self.assertFalse(self.journal.has_pending())

    def test_pass_unconfirmed_experience_never_advances_to_track(self):
        menu = page(MENU, (Target('pass_entry', (1466, 460)),))
        tab = Target('pass_track_tab', (797, 64))
        tasks = page(TASKS, (tab, Target('pass_tasks_claim', (1404, 989))),
                     ('ready', 15, 400, 6400, False, True))
        conflict = page(TASKS, (tab,), ('done', 16, 200, 7100, True, False))
        result = self.run_screens(DetectiveModule, self.home, menu, tasks, conflict)
        self.assertEqual(self.sent, [ESC, 'pass_entry', 'pass_tasks_claim'])
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertTrue(self.journal.has_pending())

    def test_mail_overlay_is_not_a_receipt(self):
        result = self.mail(self.home, self.menu, self.ready, self.overlay, self.ready)
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertEqual(self.sent.count('mail_all'), 1)
        self.assertTrue(self.journal.has_pending())

    def test_detective_claims_chronicle_before_record_even_when_opened_on_record(self):
        menu = page(MENU,(Target('pass_entry',(1466,460)),))
        def screen(kind, ready):
            other = TASKS if kind == TRACK else TRACK
            targets = (Target(other+'_tab',(797,64)),)
            if ready:
                targets += (Target(kind+'_claim',(1404,989)),)
            return page(kind,targets,('ready' if ready else 'done',17,200,11200,False,False,
                                      'active_bulk' if ready else 'inactive_bulk'))
        track = screen(TRACK,True)
        result = self.run_screens(DetectiveModule,menu,track,screen(TASKS,True),screen(TASKS,False),
                                  track,screen(TRACK,False),self.home)
        self.assertEqual(self.sent,['pass_entry','pass_tasks_tab','pass_tasks_claim','pass_track_tab',
                                    'pass_track_claim',ESC])
        self.assertEqual(result.verified_actions,2)
        self.assertTrue(result.returned_home)
        self.assertFalse(self.journal.has_pending())

    def test_roam_requires_exact_points_and_replaced_active_gift(self):
        before = page(ROAM, payload=(20, (('任务一', 60), ('任务二', 20)), (20,), ()))
        after = page(ROAM, payload=(100, (), (100, 80, 60, 40, 20), ()))
        self.assertTrue(RoamModule.verified(before, after))
        self.assertFalse(RoamModule.verified(before, page(ROAM, payload=(99, (), (20,), ()))))
        self.assertFalse(RoamModule.verified(after, page(ROAM, payload=(100, (), (100,), (80, 60, 40, 20)))))
        self.assertTrue(RoamModule.verified(after, page(ROAM, payload=(100, (), (), (100, 80, 60, 40, 20)))))

    def test_roam_replans_after_each_observed_receipt(self):
        menu = page(MENU, (Target('roam_entry', (559, 481)),))
        before = page(ROAM, (Target('roam_claim', (1542, 364)),),
                      (20, (('任务甲', 60), ('任务乙', 20)), (20,), ()))
        tiers = (100, 80, 60, 40, 20)
        ready = page(ROAM, (Target('footprint_claim', (328, 342)),), (100, (), tiers, ()))
        done = page(ROAM, payload=(100, (), (), tiers))
        result = self.run_screens(RoamModule, menu, before, ready, self.overlay, done, self.home)
        self.assertEqual(self.sent, ['roam_entry', 'roam_claim', 'footprint_claim', CLOSE, ESC])
        self.assertEqual(result.verified_actions, 2)
        self.assertIn('初始 20，足迹 100', result.note)
        self.assertIn('礼盒已领 5/5', result.note)
        self.assertFalse(self.journal.has_pending())

    def test_roam_70_claims_energy_task_and_final_two_gifts(self):
        done = (60,40,20)
        claimable = page(ROAM, (Target('roam_claim',(1542,365)),),
                         (70,(('累计消耗150点精力',60),),(),done))
        tier100 = page(ROAM,(Target('footprint_claim',(328,342)),),(130,(),(100,80),done))
        tier80 = page(ROAM,(Target('footprint_claim',(328,429)),),(130,(),(80,),(100,*done)))
        complete = page(ROAM,payload=(130,(),(),(100,80,*done)))
        result = self.run_screens(RoamModule,claimable,tier100,self.overlay,tier80,
                                  self.overlay,complete,self.home)
        self.assertEqual(result.status,ModuleStatus.COMPLETED)
        self.assertEqual(result.verified_actions,3)
        self.assertEqual(self.sent,['roam_claim','footprint_claim',CLOSE,'footprint_claim',CLOSE,ESC])
        self.assertIn('礼盒已领 5/5',result.note)
        self.assertFalse(self.journal.has_pending())

    def test_bad_roam_gift_can_exit_without_claim_and_report_safe_return(self):
        menu = page(MENU,(Target('roam_entry',(559,481)),))
        wrong = page(ROAM,(Target('footprint_claim',(328,688)),),(40,(),(40,20),()))
        result = self.run_screens(RoamModule,menu,wrong,menu,self.home)
        self.assertEqual(result.status,ModuleStatus.FAILED)
        self.assertTrue(result.returned_home)
        self.assertEqual(self.sent,['roam_entry',ESC,ESC])
        self.assertFalse(self.journal.has_pending())

    def test_recovery_does_not_press_again_on_same_page_or_unknown_overlay(self):
        # #103：同一邮件页持续时最多补按 3 次 Esc；恢复流程本身不再追加。弹层不按。
        for page_after, escapes in ((self.done, 4), (self.overlay, 1)):
            self.sent.clear()
            result = self.mail(self.menu,self.done,page_after)
            self.assertEqual(self.sent,['mail_entry',*[ESC]*escapes])
            self.assertFalse(result.returned_home)

    def test_roam_mismatched_gift_target_and_unfinished_deficit(self):
        menu = page(MENU, (Target('roam_entry', (559, 481)),))
        for gifts, point in (((40, 20), (328, 688)), ((20, 40), (328, 601))):
            self.sent.clear()
            state = page(ROAM, (Target('footprint_claim', point),), (40, (), gifts, ()))
            self.run_screens(RoamModule, menu, state)
            self.assertEqual(self.sent, ['roam_entry', ESC])
            self.assertFalse(self.journal.has_pending())
        self.sent.clear()
        result = self.run_screens(RoamModule, menu, page(ROAM, payload=(40, (), (), (40, 20))), self.home)
        self.assertEqual(self.sent, ['roam_entry', ESC])
        self.assertIn('距 100 档还差 60', result.note)

    def test_partial_roam_stays_on_confirmed_menu_for_next_module(self):
        # 一键日常：足迹 40 已是正常的“部分完成”，但页面明确是主菜单。
        # 保留主菜单交接，不再为了下一项先 Esc 回大世界重开菜单。
        menu = page(MENU, (Target('roam_entry', (559, 481)),))
        partial = page(ROAM, payload=(40, (), (), (40, 20)))
        screens = iter((menu, partial, menu, self.home))
        self.current = next(screens)
        def send(key, _):
            self.sent.append(key)
            self.current = next(screens, self.current)
        with WindowLeaseManager().acquire() as lease:
            result = RoamModule(Profile(execution_scope=PC)).execute(
                self.task, lease, self.gateway, SimpleNamespace(send=send), lambda: self.current,
                keep_menu=True)
        self.assertEqual(self.sent, ['roam_entry', ESC])
        self.assertEqual(result.status, ModuleStatus.PARTIAL)
        self.assertFalse(result.returned_home)
        self.assertTrue(result.returned_menu)
        self.assertIn('已回到主菜单，继续下一项', result.note)
        self.assertFalse(self.journal.has_pending())

    def test_combined_claim_never_repeats_an_already_removed_row(self):
        menu = page(MENU, (Target('roam_entry', (559, 481)),))
        tier = (100, 80, 60, 40, 20)
        def state(points, rows):
            return page(ROAM, (Target('roam_claim', (1542, 364)),), (points, rows, (), tier, ()))
        a, b, c = ('任务甲', 30), ('任务乙', 30), ('任务丙', 20)
        self.run_screens(RoamModule, menu, state(100, (a,b)), state(160, (c,)), state(180, (b,)))
        self.assertEqual(self.sent, ['roam_entry', 'roam_claim', 'roam_claim', ESC])
        self.assertFalse(self.journal.has_pending())

    def test_menu_handoff_after_combined_roam_claim(self):
        profile = Profile(execution_scope=PC)
        roam = RoamModule(profile)
        detective = DetectiveModule(profile)
        menu = page(MENU, (Target('roam_entry', (559, 481)), Target('pass_entry', (1466, 460))))
        landing = Snapshot(TODO_TRAINING, (Target('roam_tab', (378, 240)),))
        tiers = (100, 80, 60, 40, 20)
        before = page(ROAM, (Target('roam_claim', (1542, 364)),),
                      (100, (('任务甲', 30), ('任务乙', 30)), (), tiers, ()))
        after = page(ROAM, payload=(160, (), (), tiers, ()))
        self.assertFalse(RoamModule.verified(before, page(ROAM, payload=(130, (), (), tiers, ()))))
        tasks_tab = Target('pass_tasks_tab', (888, 64))
        track_tab = Target('pass_track_tab', (797, 64))
        track = page(TRACK, (tasks_tab,), ('done', 16, 200, 7200, False, True))
        tasks = page(TASKS, (track_tab, Target('pass_tasks_claim', (1404, 989))),
                     ('ready', 16, 200, 7200, False, True))
        gained = page(TASKS, (track_tab,), ('done', 17, 200, 8200, True, False))
        earned = page(TRACK, (tasks_tab, Target('pass_track_claim', (1404, 989))),
                      ('ready', 17, 200, 8200, True, False))
        done = page(TRACK, (tasks_tab,), ('done', 17, 200, 8200, False, False))
        def simulate(module, task, lease, gateway, **options):
            def send(key, _):
                self.sent.append(key)
                self.current = next(self.views, self.current)
            return module.execute(task, lease, gateway, SimpleNamespace(send=send),
                                  lambda: self.current, **options)
        for enabled in (True, False):
            self.sent.clear()
            self.current = menu
            follow = (track, tasks, gained, earned, self.overlay, done, menu) if enabled else ()
            self.views = iter((landing, before, after, menu, *follow, self.home))
            config = {'自动执行授权': True, detective.config_key: enabled}
            with patch('src.daily_flow.modules.reward_cycle.RewardModule.run', simulate):
                report = DailyOrchestrator(self.task, [roam, detective], self.gateway, config=config).run()
            self.assertEqual(report.overall_status, 'completed')
            self.assertFalse(report.returned_home)
            self.assertTrue(report.returned_menu)
            self.assertIn('返回主界面 否（停在主菜单）', report.summary())
            self.assertFalse(report.pending)
            self.assertTrue(report.modules[0].returned_menu)
            self.assertFalse(report.modules[0].returned_home)
            self.assertEqual(report.verified_count, 3 if enabled else 1)
            steps = ['pass_entry', 'pass_tasks_tab', 'pass_tasks_claim', 'pass_track_tab',
                     'pass_track_claim', CLOSE, ESC] if enabled else []
            self.assertEqual(self.sent, ['roam_entry', 'roam_tab', 'roam_claim', ESC, *steps])
            if enabled:
                self.assertTrue(report.modules[1].returned_menu)
                self.assertFalse(report.modules[1].returned_home)

    def test_training_landing_switches_once_and_requires_roam(self):
        menu = page(MENU, (Target('roam_entry', (559, 481)),))
        landing = Snapshot(TODO_TRAINING, (Target('roam_tab', (378, 240)),))
        done = page(ROAM, payload=(100, (), (), (100, 80, 60, 40, 20)))
        for path, actions, home in (
            ((landing, done, self.home), ['roam_tab', ESC], True),
            ((done, self.home), [ESC], True),
            ((landing, landing), ['roam_tab'], False),
            ((Snapshot(),), [], False),
        ):
            self.sent.clear()
            result = self.run_screens(RoamModule, self.home, menu, *path)
            self.assertEqual(self.sent, [ESC, 'roam_entry', *actions])
            self.assertEqual(result.returned_home, home)
            self.assertFalse(self.journal.has_pending())

    def test_full_roam_checks_row_replacement_without_touching_completed_gifts(self):
        menu = page(MENU, (Target('roam_entry', (559, 481)),))
        landing = Snapshot(TODO_TRAINING, (Target('roam_tab', (378, 240)),))
        tiers = (100, 80, 60, 40, 20)
        rows = (('任务甲', 30), ('任务乙', 30))
        entries = tuple(Item(n, '1/1 · 足迹 +30', '领取', ROAM_READY) for n, _ in rows)
        other = Item('未完成丙', '0/1 · 足迹 +20', '前往', ROAM_TODO)
        def state(n):
            target = (Target('roam_claim', (1542, 364)),) if n < 2 else ()
            return page(ROAM, target, (100, rows[n:], (), tiers, entries[n:] + (other,)))
        for path in ((state(1), state(2)), (state(2),)):
            self.sent.clear()
            result = self.run_screens(RoamModule, self.home, menu, landing, state(0), *path, self.home)
            self.assertEqual(self.sent, [ESC, 'roam_entry', 'roam_tab', *(['roam_claim'] * len(path)), ESC])
            self.assertTrue(result.returned_home)
            self.assertFalse(self.journal.has_pending())
        stale = page(ROAM, payload=(100, (), (), tiers, (other, Item('任务甲', '0/1', '前往', ROAM_TODO))))
        self.assertFalse(RoamModule.verified(state(0), stale))
        self.assertFalse(RoamModule.verified(state(0), page(ROAM, payload=(100, (), (), tiers, ()))))
        self.sent.clear()
        result = self.run_screens(RoamModule, self.home, menu, landing, state(0), state(0))
        self.assertEqual(self.sent, [ESC, 'roam_entry', 'roam_tab', 'roam_claim'])
        self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
        self.assertTrue(self.journal.has_pending())


# NativeReader 原文：截图未取得独立新帧时抛出，属于可再读的暂时失败。
CAPTURE_ERROR = '无独立新帧证据'


class MailEscRetryTests(unittest.TestCase):
    """#103：邮件首次 Esc 未生效时，经真实 FrameGate 的独立新帧确认仍在原页后有限补按。"""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.journal = ActionJournal(root/'action.json', root/'estate.txt')
        self.task = SimpleNamespace(info_set=lambda *_: None, sleep=lambda _: None)
        self.gateway = ActionGateway(self.task, self.journal)
        self.home = page(HOME)
        self.menu = page(MENU, (Target('mail_entry', (1414, 326)),))
        self.bare_menu = page(MENU)
        self.ready = page(MAIL, (Target('mail_all', (380, 980)),), ('all_ready',))
        self.done = page(MAIL, payload=('all_done',))
        self.overlay = Snapshot(OVERLAY, (Target(CLOSE, (960, 910)),))
        self.sent = []
        self.reads = 0
        self.after_send = None
        self.addCleanup(INTERRUPTIONS.clear)

    def run_phases(self, *phases, keep_menu=False, frozen_after=None, module=None, gateway=None):
        """phases[i] 为第 i 次发送后依次出现的画面，末帧持续；每次读取都生成新帧对象、
        捕获时间递增，并经过真实 FrameGate。frozen_after=n：第 n 次发送后截图后端重复返回同一帧。"""
        gate = FrameGate()
        executor = SimpleNamespace(_last_frame_time=1000.0)
        queue = [list(phases[0])]
        rest = iter(phases[1:])
        frozen = []

        def read():
            self.reads += 1
            fail = getattr(self, 'fail_read', None)
            if self.reads == fail or (isinstance(fail, (set, frozenset)) and self.reads in fail):
                raise getattr(self, 'fail_error', lambda: RuntimeError(CAPTURE_ERROR))()
            view = queue[0].pop(0) if len(queue[0]) > 1 else queue[0][0]
            if frozen:
                frame = frozen[0]
            else:
                frame = SimpleNamespace(view=view)
                if frozen_after is not None and len(self.sent) >= frozen_after:
                    frozen.append(frame)
            executor._last_frame_time += .2
            return gate.accept(frame, executor).view

        def send(key, _):
            self.sent.append(key)
            following = next(rest, None)
            if following is not None:
                queue[0] = list(following)
            if self.after_send:
                self.after_send(key)

        with WindowLeaseManager().acquire() as lease:
            return (module or MailModule(Profile(execution_scope=PC))).execute(
                self.task, lease, gateway or self.gateway, SimpleNamespace(send=send), read, keep_menu=keep_menu)

    def assert_clean(self, result, sent, *, home=True):
        self.assertEqual(self.sent, sent)
        self.assertEqual(result.returned_home, home)
        self.assertFalse(self.journal.has_pending())

    def test_first_exit_succeeds_without_retry(self):
        result = self.run_phases((self.menu,), (self.done,), (self.home,))
        self.assert_clean(result, ['mail_entry', ESC])
        self.assertEqual(result.status, ModuleStatus.SKIPPED_NO_WORK)

    def test_retry_after_first_exit_ignored(self):
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,))
        self.assert_clean(result, ['mail_entry', ESC, ESC])
        self.assertEqual(result.status, ModuleStatus.SKIPPED_NO_WORK)
        self.assertIn('Esc 后未及时切页，补按 1 次后返回', result.note)

    def test_verified_claim_then_ignored_exit_never_repeats_claim(self):
        result = self.run_phases((self.menu,), (self.ready,), (self.done,), (self.done,), (self.home,))
        self.assert_clean(result, ['mail_entry', 'mail_all', ESC, ESC])
        self.assertEqual(result.status, ModuleStatus.COMPLETED)
        self.assertEqual(result.verified_actions, 1)

    def test_retry_landing_on_menu_follows_original_handoff(self):
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.bare_menu,), (self.home,))
        self.assert_clean(result, ['mail_entry', ESC, ESC, ESC])
        result = self.run_phases((self.menu,), (self.ready,), (self.done,), (self.done,), (self.bare_menu,),
                                 keep_menu=True)
        self.assertEqual(self.sent[4:], ['mail_entry', 'mail_all', ESC, ESC])
        self.assertTrue(result.returned_menu)
        self.assertEqual(result.status, ModuleStatus.COMPLETED)

    def test_delayed_switch_inside_settle_window_is_not_retried(self):
        for path in ((self.done,)*14 + (self.home,),
                     (self.done, Snapshot(), Snapshot(), self.done, Snapshot(), self.bare_menu, self.home),
                     (self.done,)*8 + (self.overlay,)*4 + (self.home,)):
            with self.subTest(len=len(path)):
                self.sent.clear()
                result = self.run_phases((self.menu,), (self.done,), path, (self.home,))
                self.assertEqual(self.sent, ['mail_entry', ESC])
                self.assertTrue(result.returned_home)

    def test_switch_at_presend_recheck_withholds_retry(self):
        # 原页持续到补按前的复读帧才换页：网关复读不一致，补按不发送，随后按回执返回。
        from src.daily_flow.modules import pc_cycle
        settle = getattr(pc_cycle, '_ESC_SETTLE', 16)
        result = self.run_phases((self.menu,), (self.done,), (self.done,)*(settle+2) + (self.home,))
        self.assert_clean(result, ['mail_entry', ESC])
        self.assertEqual(result.status, ModuleStatus.SKIPPED_NO_WORK)

    def test_switch_after_settle_window_returns_without_retry(self):
        from src.daily_flow.modules import pc_cycle
        settle = getattr(pc_cycle, '_ESC_SETTLE', 16)
        for target in (self.home, self.bare_menu):
            with self.subTest(page=target.page):
                self.sent.clear()
                result = self.run_phases((self.menu,), (self.done,), (self.done,)*(settle+1) + (target,),
                                         (self.home,))
                self.assertEqual(self.sent, ['mail_entry', ESC] + [ESC]*(target is self.bare_menu))
                self.assertTrue(result.returned_home)
                self.assertEqual(result.status, ModuleStatus.SKIPPED_NO_WORK)

    def test_never_responding_stops_after_three_retries(self):
        for start, claims, status in (((self.done,), [], ModuleStatus.FAILED),
                                      ((self.ready, self.done), ['mail_all'], ModuleStatus.PARTIAL)):
            with self.subTest(status=status):
                self.sent.clear()
                self.reads = 0
                result = self.run_phases((self.menu,), *((v,) for v in start))
                self.assertEqual(self.sent, ['mail_entry', *claims, ESC, ESC, ESC, ESC])
                self.assertEqual(result.status, status)
                self.assertFalse(result.returned_home)
                self.assertFalse(self.journal.has_pending())
                self.assertLess(self.reads, 150)  # 共用 96 次读取，另加入口与补按后恢复守候
                self.assertIn('已补按 3 次', result.note)  # 共用总时限，不为每次补按重新计满

    def test_overlay_unknown_or_changed_mail_is_never_pressed(self):
        for after in (self.overlay, Snapshot(), self.ready, page(MAIL, payload=('unknown',))):
            with self.subTest(page=after.page, payload=after.payload):
                self.sent.clear()
                result = self.run_phases((self.menu,), (self.done,), (after,))
                self.assertEqual(self.sent, ['mail_entry', ESC])
                self.assertFalse(result.returned_home)
                self.assertFalse(self.journal.has_pending())

    def test_pending_record_or_interruption_blocks_retry(self):
        def pending(key):
            if key == ESC:
                self.journal.begin(ActionPlan('other', 'x', MAIL, 'mail_all', '外部记录', mutating=True))
        def blocked(key):
            if key == ESC:
                INTERRUPTIONS.blocked = '窗口失焦'
        def taken(key):
            if key == ESC:
                INTERRUPTIONS.hard_stop = '用户接管'
        for hook in (pending, blocked, taken):
            with self.subTest(hook=hook.__name__):
                INTERRUPTIONS.clear()
                self.sent.clear()
                self.after_send = hook
                result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,))
                self.assertEqual(self.sent, ['mail_entry', ESC])
                self.assertFalse(result.returned_home)
                self.assertIn('未补按 Esc', result.note)
                if hook is not pending:
                    self.assertIn('窗口失焦或用户接管，未补按 Esc 返回，本项已停止', result.note)
                if hook is pending:
                    self.assertEqual(result.status, ModuleStatus.UNCERTAIN)
                    self.journal.path.unlink()

    def test_repeated_capture_is_not_independent_evidence(self):
        result = self.run_phases((self.menu,), (self.done,), (self.home,), frozen_after=2)
        self.assertEqual(self.sent, ['mail_entry', ESC])
        self.assertFalse(result.returned_home)

    def test_card_repro_with_advance_on_send_fake(self):
        cycle = PcCycleTests('test_mail_disabled_after_one_submission')
        cycle.setUp()
        self.addCleanup(cycle.doCleanups)
        menu, ready, done, home = cycle.menu, cycle.ready, cycle.done, cycle.home
        for screens, sent, status in (
            ((menu, done, home), ['mail_entry', ESC], ModuleStatus.SKIPPED_NO_WORK),
            ((menu, done, done, home), ['mail_entry', ESC, ESC], ModuleStatus.SKIPPED_NO_WORK),
            ((menu, ready, done, done, home), ['mail_entry', 'mail_all', ESC, ESC], ModuleStatus.COMPLETED),
        ):
            with self.subTest(sent=sent):
                cycle.sent.clear()
                result = cycle.mail(*screens)
                self.assertEqual(cycle.sent, sent)
                self.assertEqual(result.status, status)
                self.assertTrue(result.returned_home)
                self.assertEqual(cycle.sent.count('mail_all'), 'mail_all' in sent)

    def run_lagged(self, lags, *, keep_menu=False, mail_exit=MENU, fail_at=(), raise_on_esc=None):
        """输入延迟模型（复审 sim.py）：第 i 次发送的按键在 lags[i] 次读取后才生效；Esc 按
        邮件→mail_exit（主菜单或主界面）、主菜单→主界面、主界面→主菜单切换。读取经真实 FrameGate；
        fail_at 中的读取序号模拟一次截图失败。返回结果、游戏最终页面与未生效按键。"""
        gate, executor = FrameGate(), SimpleNamespace(_last_frame_time=1.0)
        menu = self.menu
        state = {'view': menu, 'reads': 0, 'queue': []}

        def apply(key):
            view = state['view']
            if key == 'mail_entry' and view.page == MENU:
                state['view'] = self.done
            elif key == ESC:
                state['view'] = {MAIL: menu if mail_exit == MENU else self.home,
                                 MENU: self.home, HOME: menu}.get(view.page, view)

        def read():
            state['reads'] += 1
            due = [k for at, k in state['queue'] if at <= state['reads']]
            state['queue'] = [(at, k) for at, k in state['queue'] if at > state['reads']]
            for key in due:
                apply(key)
            if state['reads'] in fail_at:
                raise RuntimeError(CAPTURE_ERROR)
            executor._last_frame_time += .2
            return gate.accept(SimpleNamespace(view=state['view']), executor).view

        def send(key, _):
            lag = lags[len(self.sent)] if len(self.sent) < len(lags) else 0
            self.sent.append(key)
            if lag:
                state['queue'].append((state['reads'] + lag, key))
            else:
                apply(key)
            if key == ESC and self.sent.count(ESC) == raise_on_esc:
                raise OSError('按键松开失败')  # 按下已到达游戏，驱动随后出错

        with WindowLeaseManager().acquire() as lease:
            result = MailModule(Profile(execution_scope=PC)).execute(
                self.task, lease, self.gateway, SimpleNamespace(send=send), read, keep_menu=keep_menu)
        self.reads_used = state['reads']
        return result, state['view'].page, [k for _, k in state['queue']]

    def test_late_first_exit_reports_the_page_actually_shown(self):
        # 首次 Esc 在补按发出后才生效，两次 Esc 都落地：报告的页面须与游戏最终页面一致，
        # 结束时不留未生效的按键给下一项。
        for lag in range(17, 26):
            for keep in (False, True):
                with self.subTest(lag=lag, keep_menu=keep):
                    self.sent.clear()
                    result, final, queued = self.run_lagged([0, lag, lag], keep_menu=keep)
                    self.assertEqual(queued, [])
                    self.assertEqual(result.returned_home, final == HOME)
                    self.assertEqual(result.returned_menu, final == MENU)
                    self.assertLessEqual(self.sent.count(ESC), 4)
                    self.assertFalse(self.journal.has_pending())

    def test_no_retry_without_reads_left_to_verify_it(self):
        from src.daily_flow.modules import pc_cycle
        total = getattr(pc_cycle, '_ESC_TOTAL', 80)
        # 原页在共用次数将尽时才重新出现：剩余读取不足以核验补按，不补按，只等待后停止。
        result = self.run_phases((self.menu,), (self.done,), (Snapshot(),)*(total-4) + (self.done,))
        self.assertEqual(self.sent, ['mail_entry', ESC])
        self.assertFalse(result.returned_home)
        self.assertFalse(self.journal.has_pending())
        self.assertLess(self.reads, total + 20)

    def test_capture_error_during_hold_never_reports_a_page_with_esc_outstanding(self):
        # Codex（#113）：首次 Esc 落到主界面后、补按生效前截图出错，普通恢复不得凭两帧主界面
        # 报告已返回，让下一项在补按仍未生效时开始。
        for mail_exit in (HOME, MENU):
            for fail in range(20, 70, 3):
                with self.subTest(mail_exit=mail_exit, fail_at=fail):
                    self.sent.clear()
                    result, final, queued = self.run_lagged([0, 25, 25], mail_exit=mail_exit,
                                                            fail_at={fail})
                    self.assertLessEqual(self.sent.count(ESC), 4)
                    if result.returned_home or result.returned_menu:
                        self.assertEqual(queued, [])
                    self.assertEqual(result.returned_home, result.returned_home and final == HOME)
                    self.assertEqual(result.returned_menu, result.returned_menu and final == MENU)
                    self.assertFalse(self.journal.has_pending())

    def test_codex_replay_mail_to_home_with_both_esc_late(self):
        from src.daily_flow.modules import pc_cycle
        settle = getattr(pc_cycle, '_ESC_SETTLE', 16)
        # 首次 Esc 约第 4 次读取发出、延迟 25 次落到主界面；补按约第 23 次发出、第 48 次落地。
        result, final, queued = self.run_lagged([0, 25, 25], mail_exit=HOME, fail_at={settle + 18})
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC])
        self.assertFalse(result.returned_home and final != HOME)
        self.assertFalse(result.returned_home and queued)

    def test_error_without_extra_press_recovers_as_before(self):
        # 对照：没有补按时截图出错，恢复仍凭两帧主界面确认，不额外守候。
        result, final, queued = self.run_lagged([0, 0], mail_exit=HOME, fail_at={4})
        self.assertEqual(self.sent, ['mail_entry', ESC])
        self.assertTrue(result.returned_home)
        self.assertEqual((final, queued), (HOME, []))
        self.assertEqual(result.status, ModuleStatus.FAILED)
        reads = self.reads_used
        self.assertEqual(reads, 9)  # 与 main 相同：恢复只读两帧主界面

    def test_recovery_after_extra_press_holds_before_reporting(self):
        def fail_soon(key):
            if self.sent.count(ESC) == 2:
                self.fail_read = self.reads + 3  # 补按后守候中截图出错
        for after, home in (((self.home,), True), ((self.home, self.bare_menu)*30 + (self.home,), False),
                            ((self.bare_menu, self.home)*30 + (self.home,), False),
                            ((self.home,)*4 + (self.bare_menu,)*60, False)):
            with self.subTest(home=home, frames=len(after)):
                self.sent.clear()
                self.reads = 0
                self.after_send, self.fail_read = fail_soon, None
                result = self.run_phases((self.menu,), (self.done,), (self.done,), after)
                self.assertEqual(self.sent, ['mail_entry', ESC, ESC])
                self.assertEqual(result.returned_home, home)
                self.assertEqual(result.status, ModuleStatus.FAILED)
                self.assertFalse(self.journal.has_pending())

    def test_recovery_is_unchanged_once_hold_completed_or_in_a_new_run(self):
        # 补按后守候已完成，之后主菜单返回主界面时截图出错：恢复照旧凭两帧确认，不再守候。
        def fail_on_menu_esc(key):
            if self.sent.count(ESC) == 3:
                self.fail_read = self.reads + 1
        self.after_send, self.fail_read = fail_on_menu_esc, None
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.bare_menu,), (self.home,))
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC, ESC])
        self.assertTrue(result.returned_home)
        after_menu_esc = self.reads - self.fail_read
        self.assertLessEqual(after_menu_esc, 2)
        # 上一轮遗留的标记不影响新一轮：没有补按时恢复照旧。
        module = MailModule(Profile(execution_scope=PC))
        module._esc_unsettled = True
        self.sent.clear()
        self.reads, self.after_send, self.fail_read = 0, None, 8
        result = self.run_phases((self.menu,), (self.done,), (self.home,), module=module)
        self.assertEqual(self.sent, ['mail_entry', ESC])
        self.assertTrue(result.returned_home)
        self.assertLessEqual(self.reads, 10)

    def test_driver_error_after_extra_esc_still_holds_recovery(self):
        # 复审：补按的按下已到达游戏、驱动随后出错（如松开失败）。不能走两帧恢复报告已返回。
        for first in range(15, 40):
            for mail_exit in (HOME, MENU):
                with self.subTest(lag=first, mail_exit=mail_exit):
                    self.sent.clear()
                    result, final, queued = self.run_lagged([0, first, 25], mail_exit=mail_exit, raise_on_esc=2)
                    if result.returned_home or result.returned_menu:
                        self.assertEqual(queued, [])
                    self.assertFalse(result.returned_home and final != HOME)
                    self.assertFalse(self.journal.has_pending())

    def test_capture_errors_inside_recovery_hold_keep_holding(self):
        # 复审：恢复守候中再遇暂时截图失败，继续在同一上限内守候，守满后按实际页面报告。
        def fail_soon(key):
            if self.sent.count(ESC) == 2:
                self.fail_read = {self.reads + 3, self.reads + 5, self.reads + 20}
        self.after_send, self.fail_read = fail_soon, None
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,))
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC])
        self.assertTrue(result.returned_home)
        # 上限内一直失败：不确认。
        self.sent.clear()
        self.reads = 0
        def always(key):
            if self.sent.count(ESC) == 2:
                self.fail_read = set(range(self.reads + 3, self.reads + 200))
        self.after_send, self.fail_read = always, None
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,))
        self.assertFalse(result.returned_home)
        self.assertLess(self.reads, 160)

    def test_lagged_capture_errors_in_hold_and_recovery(self):
        for mail_exit in (HOME, MENU):
            for second in range(35, 60):
                with self.subTest(mail_exit=mail_exit, second=second):
                    self.sent.clear()
                    result, final, queued = self.run_lagged([0, 25, 25], mail_exit=mail_exit,
                                                            fail_at={34, second})
                    self.assertEqual(queued, [])
                    self.assertEqual(result.returned_home, final == HOME)

    def test_other_errors_in_recovery_stop_at_once(self):
        from src.daily_flow.window_retry import blocked
        def fail_soon(key):
            if self.sent.count(ESC) == 2:
                self.fail_read = {self.reads + 3, self.reads + 5}
        for error in (lambda: RuntimeError('窗口操作租约已失效，禁止输入。'), lambda: blocked('窗口失焦')):
            with self.subTest(error=error):
                INTERRUPTIONS.clear()
                self.sent.clear()
                self.reads = 0
                # 补按后第 3 次读取暂时失败（守候中断、进入恢复），第 5 次读取为非暂时错误。
                self.fail_error = lambda: RuntimeError(CAPTURE_ERROR) if self.reads < self.second else error()
                self.second, self.fail_read = 10 ** 6, None
                self.after_send = lambda key: (fail_soon(key), setattr(self, 'second', self.reads + 4))
                result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,))
                self.assertFalse(result.returned_home)
                self.assertLess(self.reads, 40)  # 恢复在第二次（非暂时）出错时立即停止
        del self.fail_error

    def test_resume_in_same_run_keeps_recovery_hold(self):
        from src.daily_flow.window_retry import blocked
        module = MailModule(Profile(execution_scope=PC))
        def fail_soon(key):
            if self.sent.count(ESC) == 2:
                self.fail_read = {self.reads + 3, self.reads + 4}
        # 第一次：补按后守候出错，恢复首读即失焦，未完成守候。
        self.fail_error = lambda: RuntimeError(CAPTURE_ERROR) if self.reads < self.cut else blocked('窗口失焦')
        self.cut = 10 ** 6
        self.after_send = lambda key: (fail_soon(key), setattr(self, 'cut', self.reads + 4))
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,), module=module)
        self.assertFalse(result.returned_home)
        del self.fail_error
        # 同一轮恢复后接着做：入口仍在主界面且 Esc 不生效 → 失败后恢复须守候。
        for gateway, held in ((self.gateway, True), (ActionGateway(self.task, self.journal), False)):
            with self.subTest(same_run=held):
                INTERRUPTIONS.clear()
                self.sent.clear()
                self.reads, self.after_send, self.fail_read = 0, None, None
                if not held:
                    module._esc_unsettled = self.gateway  # 上一轮遗留
                result = self.run_phases((self.home,), module=module, gateway=gateway)
                self.assertEqual(self.sent, [ESC])
                self.assertTrue(result.returned_home)
                if held:
                    self.assertGreaterEqual(self.reads, 52 + 32)
                else:
                    self.assertLess(self.reads, 52 + 12)

    def test_rejected_retry_keeps_marker_only_if_an_earlier_retry_was_sent(self):
        from src.daily_flow.modules import pc_cycle
        settle = getattr(pc_cycle, '_ESC_SETTLE', 16)
        # 补按在复读时被拒（未发送），随后截图出错：恢复按此前是否发过补按决定是否守候。
        for earlier, held in ((False, False), (True, True)):
            with self.subTest(earlier_retry=earlier):
                self.sent.clear()
                self.reads = 0
                count = 2 if earlier else 1
                def fail_after_reject(key, count=count):
                    if key == ESC and self.sent.count(ESC) == count:
                        self.fail_read = self.reads + settle + 4  # 复读拒绝后的下一读
                self.after_send, self.fail_read = fail_after_reject, None
                after = (self.done,)*(settle + 2) + (self.bare_menu,)
                phases = ((self.menu,), (self.done,), *(((self.done,),) if earlier else ()), after)
                result = self.run_phases(*phases)
                self.assertEqual(self.sent, ['mail_entry', *[ESC]*count])
                self.assertFalse(result.returned_home)
                recovery = self.reads - self.fail_read
                if held:
                    self.assertGreaterEqual(recovery, 32)
                else:
                    self.assertLess(recovery, 10)

    def test_capture_error_breaks_recovery_streak(self):
        # 恢复守候中每 4 次读取失败一次：从未取得连续 4 帧相同，报未确认。
        def periodic(key):
            if self.sent.count(ESC) == 2:
                self.fail_read = {self.reads + 3} | set(range(self.reads + 7, self.reads + 300, 4))
        self.after_send, self.fail_read = periodic, None
        result = self.run_phases((self.menu,), (self.done,), (self.done,), (self.home,))
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC])
        self.assertFalse(result.returned_home)

    def run_clocked(self, *, failures, extra_delay=2.0, first_delay=3.0):
        """按时钟计的游戏模型：task.sleep 推进时钟，读取不耗时。邮件 Esc 直达主界面，主界面 Esc
        打开主菜单。首次 Esc first_delay 秒后生效，补按 extra_delay 秒后生效，其后的 Esc 立即生效。
        补按后第 3 张主界面帧起连续 failures 次截图暂时失败（快速失败，不经 sleep）。"""
        clock = [0.0]
        task = SimpleNamespace(info_set=lambda *_: None, sleep=lambda dt: clock.__setitem__(0, clock[0] + dt))
        gateway = ActionGateway(task, self.journal)
        gate, executor = FrameGate(), SimpleNamespace(_last_frame_time=1.0)
        menu = self.menu
        state = {'view': menu, 'queue': [], 'homes': 0, 'fail': 0}

        def apply(key):
            view = state['view']
            if key == 'mail_entry' and view.page == MENU:
                state['view'] = self.done
            elif key == ESC:
                state['view'] = {MAIL: self.home, MENU: self.home, HOME: menu}.get(view.page, view)

        def read():
            due = [k for at, k in state['queue'] if at <= clock[0]]
            state['queue'] = [(at, k) for at, k in state['queue'] if at > clock[0]]
            for key in due:
                apply(key)
            if self.sent.count(ESC) >= 2 and state['view'].page == HOME and state['homes'] >= 0:
                state['homes'] += 1
                if state['homes'] == 3:
                    state['fail'], state['homes'] = failures, -1
            if state['fail'] > 0:
                state['fail'] -= 1
                raise RuntimeError(CAPTURE_ERROR)
            executor._last_frame_time += .2
            return gate.accept(SimpleNamespace(view=state['view']), executor).view

        def send(key, _):
            self.sent.append(key)
            escs = self.sent.count(ESC)
            delay = first_delay if key == ESC and escs == 1 else extra_delay if key == ESC and escs == 2 else 0
            if delay:
                state['queue'].append((clock[0] + delay, key))
            else:
                apply(key)

        with WindowLeaseManager().acquire() as lease:
            result = MailModule(Profile(execution_scope=PC)).execute(
                task, lease, gateway, SimpleNamespace(send=send), read)
        return result, state['view'].page, [k for _, k in state['queue']], clock[0]

    def test_recovery_hold_counts_paced_reads_not_failed_captures(self):
        # Codex（#122）：补按 2 秒后才生效；恢复中 28 次快速截图失败后只读到 4 张主界面帧，
        # 不能据此报告已回主界面。守候须由成功读取（各经 0.15 秒间隔）累计满 32 次。
        result, final, queued, _ = self.run_clocked(failures=29)
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC])
        self.assertEqual(queued, [])
        self.assertFalse(result.returned_home and final != HOME)
        self.assertFalse(result.returned_home)

    def test_clocked_controls(self):
        # 对照一：没有截图失败，补按后守候看到迟到的 Esc 打开主菜单，按原规则再按 Esc 回主界面。
        result, final, queued, _ = self.run_clocked(failures=0)
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC, ESC])
        self.assertTrue(result.returned_home)
        self.assertEqual((final, queued), (HOME, []))
        # 对照二：首次 Esc 丢失、补按很快生效，恢复中有快速截图失败：守满成功读取后确认主界面。
        self.sent.clear()
        result, final, _, elapsed = self.run_clocked(failures=29, extra_delay=.1, first_delay=10 ** 6)
        self.assertEqual(self.sent, ['mail_entry', ESC, ESC])
        self.assertTrue(result.returned_home)
        self.assertEqual(final, HOME)
        self.assertGreaterEqual(elapsed, 2.4 + 32 * .15)  # 切页等待 16 次、恢复守候 32 次成功读取
