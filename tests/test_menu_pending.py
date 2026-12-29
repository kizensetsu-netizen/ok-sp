"""#143：声望和成就停在翻页或选级时留下的记录，下次运行回到主菜单后归档。

真的一键日常任务、总调度、领奖流程、页面识别、网关和记录文件，只替换模板匹配、文字和键鼠。合成测试，不连接游戏。"""
from datetime import timedelta
import importlib.util
import json
import os
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.daily_flow import click_policy, extras
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.journal import ARCHIVE_DIR_NAME
from src.daily_flow.modules import menu_rewards
from src.daily_flow.modules.detective import DetectiveModule
from src.daily_flow.modules.menu_rewards import (ACHIEVEMENT, REPUTATION, SECOND, TURNS, AchievementModule, MenuReward,
                                                 ReputationModule)
from src.daily_flow.modules.reward_cycle import Counts
from src.daily_flow.modules.reward_types import CLOSE, ESC, HOME, MENU, OVERLAY
from src.daily_flow.window_retry import INTERRUPTIONS, hard_stop
from tests import test_roam_pending as base
from tests.test_pending_records import Fixture, Kill, daily_record

NOW, Refused, lost_focus = base.NOW, base.Refused, base.lost_focus
REP, ACH = 'reputation', 'achievement'
SWITCH = {REP: '声望奖励', ACH: '成就奖励'}
ALL = [(mode, key) for mode, turns in TURNS.items() for key in sorted(key for _, key in turns)]


class Game(base.Game):
    """主菜单两页、履迹和成就总览。"""

    def __init__(self):
        super().__init__()
        self.level = self.selected = 38
        self.unseen, self.ready, self.bulk = {37}, set(), False    # 没打勾的等级、可领的等级、成就按钮亮着
        self.back, self.twice = MENU, 0                            # 弹层关掉后回到哪页；第几次按键被游戏算成两下

    def hit(self, frame, features, spec, *_, **__):
        name = spec.name[len('sp_auto_'):]
        x, y, right, bottom = (round(v*n) for v, n in zip(spec.region, (1920, 1080)*2))
        center = (x+right)//2, (y+bottom)//2
        if self.blank:
            return None
        if name == 'menu_arrow':
            mirrored = frame.strides[1] < 0
            shown = self.page == (MENU if mirrored else SECOND) and self.entry == 'shown'
            return center if shown else None
        if name == 'rep_tick':
            level = self.selected - 1 - (698, 758, 818, 878).index(center[1])
            return center if self.page == REPUTATION and level not in self.unseen else None
        shown = {HOME: {'hud_h', 'hud_tab', 'hud_esc'}, OVERLAY: {'obtained', 'close_text'},
                 MENU: {'menu_anchor', 'pass_entry'} | ({'rep_entry'} if self.entry == 'shown' else set()),
                 SECOND: {'menu_anchor', 'achievement_entry'}, REPUTATION: {'rep_title', 'rep_current'},
                 ACHIEVEMENT: {'achievement_title', 'achievement_total'}}.get(self.page, set())
        return center if name in shown else None

    def look(self):
        return self.page in (REPUTATION, ACHIEVEMENT) and (self.page, self.selected in self.ready, self.bulk)

    def paint(self, frame):
        if self.page not in (REPUTATION, ACHIEVEMENT):
            return
        frame[51:81, 108:162] = 240
        frame[440, 0, :2], frame[440, 760, :2], frame[0, 760, :2] = (0, 1), (1, 1), (1, 0)  # 标出分区
        if self.page == REPUTATION:
            frame[960:1020, 1380:1700] = 230 if self.selected in self.ready else 40
        elif self.bulk:
            frame[960:1020, 1380:1700] = 230

    def words(self, frame, **_):
        height, width = frame.shape[:2]

        def one(text, x=None, y=None):
            return SimpleNamespace(name=str(text), x=width/2 if x is None else x, y=height/2 if y is None else y,
                                   width=0, height=0)
        if (height, width) == (640, 1160):
            x, y = 760*int(frame[0, 0, 0]), 440*int(frame[0, 0, 1])
            found = [('达成总数', 170, 955)] + ([('全部领取', 1540, 990)] if self.bulk else [])
            return [one(text, a-x, b-y) for text, a, b in found if x <= a < x+1160 and y <= b < y+640]
        if (height, width) == (89, 160):
            return [one(self.level + self.total - 60)]     # 主菜单的等级，total 跳动时跟着跳
        if (height, width) == (72, 103):
            return [one(self.level)]
        if (height, width) == (103, 130):
            return [one(self.selected)]
        if (height, width) == (56, 71):
            return [one(max((n for n in self.unseen if n < self.selected), default=1))]
        if (height, width) == (60, 320):
            return [one('全部领取' if self.page == ACHIEVEMENT else '领取' if self.selected in self.ready else '已领取')]
        return []

    def act(self, key):
        times = 2 if self.twice == len(self.sent) else 1
        for _ in range(times):
            if key == ESC:
                self.page = {HOME: MENU, MENU: HOME, SECOND: HOME, REPUTATION: MENU, ACHIEVEMENT: SECOND}.get(self.page, self.page)
            elif key == CLOSE:
                self.page = self.back
            elif key == 'rep_claim':
                self.ready.discard(self.selected)
                self.back, self.page = REPUTATION, OVERLAY
            elif key == 'achievement_claim':
                self.bulk, self.back, self.page = False, ACHIEVEMENT, OVERLAY
            elif key == 'rep_level':
                self.selected = max(n for n in self.unseen if n < self.selected)
                self.unseen.discard(self.selected)
            else:
                self.page = {'rep_entry': REPUTATION, 'menu_arrow': SECOND, 'achievement_entry': ACHIEVEMENT,
                             'menu_back': MENU, 'pass_entry': 'pass'}[key]
                if key == 'rep_entry':
                    self.selected = self.level


def play(game, folder, *modes, now=NOW, **config):
    clock = SimpleNamespace(now=lambda: now, fromisoformat=menu_rewards.datetime.fromisoformat)
    with patch.object(menu_rewards, 'datetime', clock):
        return base.play(game, folder, lambda: now, **{'城中漫游/足迹': False, **{SWITCH[m]: True for m in modes}, **config})


def crash(folder, mode, target):
    """子进程入口：翻页那一下按出去，进程立刻没了。"""
    from pathlib import Path
    game = Game()

    def die(key):
        if key == target:
            os._exit(9)
    game.on_click = die
    game.page = SECOND if (mode, target) == (REP, 'menu_back') else HOME
    play(game, Path(folder), mode)
    os._exit(1)


class Cases:
    """用简单驱动和真的 LiveInput 各跑一遍。"""

    def setUp(self):
        super().setUp()
        self.addCleanup(INTERRUPTIONS.clear)

    def play(self, game, *modes, **config):
        return play(game, self.dir, *modes, **config)

    def path(self, mode):
        return self.dir / f'daily-pending-{mode}.json'

    def leave(self, mode, target, how='killed'):
        """停在 target 这一下，沿用程序实际写下的记录。返回原文。"""
        game = Game()
        game.page = SECOND if (mode, target) == (REP, 'menu_back') else HOME
        if how == 'killed':
            def die(key):
                if key == target:
                    raise Kill()
            game.on_click = die
            with self.assertRaises(Kill):
                self.play(game, mode)
        else:
            def press(key):
                if key == target:
                    game.late = {len(game.sent): None}      # 这一下没有效果
                    if how == 'f10':
                        game.on_shot = stop
                    elif how == 'error':
                        game.fail = Refused(len(game.sent), base.released_badly)

            def stop(_):
                raise hard_stop('按下 F10，停止本次前台操作')
            game.on_click = press
            report = self.play(game, mode)
            if how == 'timeout':
                self.assertFalse(self.path(mode).exists())
                self.assertFalse(report.pending)
                self.assertEqual(report.verified_count, 0)
                return
        raw = self.path(mode).read_bytes()
        self.assertEqual(json.loads(raw)['target_key'], target)
        return raw

    def settled(self, mode, raw):
        results = [json.loads(p.read_bytes()) for p in (self.dir / ARCHIVE_DIR_NAME).glob('*.result.json')]
        detail, = (d for d in results if d['kind'] == mode)
        self.assertEqual((self.dir / ARCHIVE_DIR_NAME / detail['archived_file']).read_bytes(), raw)
        self.assertEqual(detail['note'], '只是翻页/选级，未领取。不计到账，不补发动作。')
        self.assertIn('主菜单', detail['basis'])
        self.assertNotIn(raw, [p.read_bytes() for p in self.dir.glob('*.json')])

    def kept(self, mode, raw, report):
        self.assertEqual(self.path(mode).read_bytes(), raw)
        self.assertEqual(self.archived(), [])
        self.assertTrue(report.pending)
        self.assertIn(self.path(mode).name, report.locks)

    def clean(self):
        for item in sorted(self.dir.rglob('*'), reverse=True):
            item.unlink() if item.is_file() else item.rmdir()

    def test_restart_checks_turn_before_fallback(self):
        raw = self.leave(REP, 'rep_entry')
        game = Game()
        self.assertFalse(self.play(game, REP).pending)
        self.settled(REP, raw)

    def test_each_page_turn_is_archived_then_the_item_runs_as_usual(self):
        usual = {REP: [ESC, 'rep_entry', 'rep_level', ESC], ACH: [ESC, 'menu_arrow', 'achievement_entry', ESC, 'menu_back']}
        for mode, target in ALL:
            with self.subTest(mode=mode, target=target):
                raw, game = self.leave(mode, target), Game()
                report = self.play(game, mode)
                self.settled(mode, raw)
                self.assertEqual(game.sent, usual[mode])    # 和没有旧记录时一样，没有多按
                self.assertFalse(report.pending)
                self.assertEqual((report.verified_count, report.modules[0].verified_actions), (0, 0))
                self.assertIn(f'{SWITCH[mode]}的旧记录已归档：只是翻页/选级，未领取。', report.notes)
                self.clean()

    def test_turn_timeout_is_not_a_claim_but_f10_keeps_the_record(self):
        for how in ('timeout', 'f10'):
            for mode, target in ALL:
                with self.subTest(how=how, mode=mode, target=target):
                    raw = self.leave(mode, target, how)
                    if how == 'f10':
                        self.assertEqual(json.loads(raw)['uncertain'], '')
                        self.play(Game(), mode)
                        self.settled(mode, raw)
                    self.clean()

    def test_send_error_is_filed_unchecked_after_menu_confirmation(self):
        for mode, target in ALL:
            with self.subTest(mode=mode, target=target):
                raw, game = self.leave(mode, target, 'error'), Game()
                self.assertTrue(json.loads(raw)['uncertain'])
                report = self.play(game, mode)
                self.assertFalse(report.pending)
                result, = (self.dir / ARCHIVE_DIR_NAME).glob('*.result.json')
                detail = json.loads(result.read_bytes())
                self.assertEqual(detail['status'], '已归档，结果未核对')
                self.assertEqual((result.parent / detail['archived_file']).read_bytes(), raw)
                self.clean()

    def test_starting_on_the_menu_or_its_second_page(self):
        for start, first in ((MENU, 'rep_entry'), (SECOND, 'menu_back')):
            with self.subTest(start=start):
                raw, game = self.leave(REP, 'rep_entry'), Game()
                game.page = start
                self.play(game, REP)
                self.settled(REP, raw)
                self.assertEqual(game.sent[0], first)
                self.clean()

    def test_shaking_level_or_missing_entry_still_counts_as_the_menu(self):
        for mode, target in ((REP, 'rep_entry'), (ACH, 'menu_arrow')):
            with self.subTest(mode=mode):
                raw, game = self.leave(mode, target), Game()
                game.on_shot = lambda shot: setattr(game, 'total', 60 + shot % 2)
                game.entry = 'missing'
                self.play(game, mode)
                self.settled(mode, raw)
                self.clean()

    def test_f10_or_focus_loss_while_going_to_the_menu(self):
        for signal, recovers in ((lambda: hard_stop('按下 F10，停止本次前台操作'), True), (lost_focus, False), (lost_focus, True)):
            for keys in (0, 1):     # 按 Esc 前，按 Esc 后
                with self.subTest(str(signal()), recovers=recovers, keys=keys):
                    raw, game, hits = self.leave(REP, 'rep_entry'), Game(), []

                    def stop(_):
                        if len(game.sent) == keys and game.shots > 2 and not hits:
                            hits.append(1)
                            raise signal()
                    game.on_shot, game.recovers = stop, recovers
                    report = self.play(game, REP, 侦探行令=True)
                    self.assertTrue(hits)
                    if recovers and signal is lost_focus:
                        self.settled(REP, raw)
                    else:
                        self.kept(REP, raw, report)
                        self.assertTrue(report.round_stopped)
                        self.assertEqual(game.sent, [ESC] * keys)
                    self.clean()

    def test_f10_before_any_key_stops_the_round(self):
        # 核对窗口时发现，取帧没有出错。什么都没按过，也不能接着做下一项。
        raw, game, hits = self.leave(REP, 'rep_entry'), Game(), []

        def stop():
            if game.shots > 2 and not hits:
                hits.append(1)
                raise hard_stop('按下 F10，停止本次前台操作')
        game.on_check = stop
        report = self.play(game, REP, 侦探行令=True)
        self.kept(REP, raw, report)
        self.assertEqual((game.sent, len(hits), report.round_stopped), ([], 1, True))

    def test_esc_refused_before_the_press_is_pressed_once_more(self):
        raw, game = self.leave(REP, 'rep_entry'), Game()
        game.refuse, game.recovers = Refused(1, lost_focus), True
        self.play(game, REP)
        self.settled(REP, raw)
        self.assertEqual(game.sent[:2], [ESC, 'rep_entry'])

    def test_esc_that_fails_after_the_press_waits_for_the_menu(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                raw, game = self.leave(REP, 'rep_entry'), Game()
                game.fail = Refused(1, base.released_badly)
                game.late = {1: None} if lost else {}
                report = self.play(game, REP, 侦探行令=True)
                if lost:
                    self.kept(REP, raw, report)
                    self.assertEqual(game.sent, [ESC])
                    self.assertTrue(report.round_stopped)
                else:
                    self.settled(REP, raw)
                self.clean()

    def test_stop_exceptions_end_the_daily(self):
        for kind in base.stop_types():
            with self.subTest(kind=kind.__name__):
                raw, game = self.leave(REP, 'rep_entry'), Game()

                def stop(_):
                    if game.sent:
                        raise kind()
                game.on_shot = stop
                with self.assertRaises(kind):
                    self.play(game, REP)
                self.assertEqual((self.path(REP).read_bytes(), game.sent), (raw, [ESC]))
                self.clean()

    def test_without_a_record_the_same_keys_are_sent_as_before(self):
        for start, keys in ((HOME, [ESC, 'rep_entry', 'rep_claim', CLOSE, 'rep_level', ESC, 'menu_arrow', 'achievement_entry',
                                    'achievement_claim', CLOSE, ESC, 'menu_back']),
                            (MENU, ['rep_entry', 'rep_claim', CLOSE, 'rep_level', ESC, 'menu_arrow', 'achievement_entry',
                                    'achievement_claim', CLOSE, ESC, 'menu_back'])):
            with self.subTest(start=start):
                game = Game()
                game.page, game.ready, game.bulk = start, {38}, True
                report = self.play(game, REP, ACH)
                self.assertEqual((game.sent, report.verified_count, report.pending), (keys, 2, False))


@unittest.skipIf(base.np is None, '需要 NumPy')
class MenuPendingTests(Cases, Fixture):
    """加上只看记录和归档的用例，与用哪种驱动无关，只跑一遍。"""

    def test_claim_records_stay_byte_for_byte(self):
        for mode, target in ((REP, 'rep_claim'), (ACH, 'achievement_claim')):
            with self.subTest(mode=mode):
                game = Game()
                game.ready, game.bulk = {38}, True

                def die(key):
                    if key == target:
                        raise Kill()
                game.on_click = die
                with self.assertRaises(Kill):
                    self.play(game, mode, fail_unchecked=True)
                raw, game = self.path(mode).read_bytes(), Game()
                self.kept(mode, raw, self.play(game, mode, fail_unchecked=True, 侦探行令=True))
                self.assertEqual(game.sent, [ESC, 'pass_entry'])    # 没为它多按，后面的项目照常开始
                self.clean()

    def test_anything_unexpected_in_the_record_keeps_it(self):
        raw = self.leave(REP, 'rep_entry')
        entry = json.loads(raw)
        self.assertEqual({k: v for k, v in entry.items() if k not in ('token', 'created_at')}, dict(
            module_id=REP, action_id=entry['action_id'], target_key='rep_entry', expected_page=MENU,
            expected_effect='等待界面回执', uncertain=''))
        for change in ({'uncertain': '发送异常：OSError'}, {'expected_effect': '领取'}, {'expected_effect': ''},
                       {'updated_at': entry['created_at']}, {'overlay_close_attempted': True}, {'extra': 1},
                       {'target_key': 'rep_claim', 'expected_page': REPUTATION}, {'expected_page': REPUTATION},
                       {'target_key': 'menu_arrow'}, {'created_at': (NOW + timedelta(hours=1)).isoformat()},
                       {'created_at': '昨天'}, {'action_id': 'reputation-0', 'token': 'reputation:reputation-0:1'},
                       {'module_id': ACH}, {'token': 'x'}):
            with self.subTest(change=change):
                changed = self.write(self.path(REP).name, {**entry, **change})
                game = Game()
                self.assertTrue(self.play(game, REP, fail_unchecked=change.get('target_key') == 'rep_claim').pending)
                self.assertEqual((self.path(REP).read_bytes(), self.archived(), game.sent), (changed, [], []))
        def twice(name, first):
            line = f'  "{name}": '.encode()
            return raw.replace(line, line + json.dumps(first).encode() + b',\n' + line)
        self.assertEqual(json.loads(twice('target_key', 'rep_claim')), entry)   # 只看解析结果分不出来
        for data in (b'{', b'', b'[]', raw + b'x', raw + b'\n', twice('target_key', 'rep_claim'),
                     twice('uncertain', 'OSError'), json.dumps(entry).encode(),
                     json.dumps(dict(reversed(entry.items())), indent=2).encode()):
            with self.subTest(data=data[:3]):
                self.path(REP).write_bytes(data)
                game = Game()
                self.assertTrue(self.play(game, REP).pending)
                self.assertEqual((self.path(REP).read_bytes(), game.sent), (data, []))

    def test_windows_line_ends_and_the_old_shared_file_still_count(self):
        for name, ends in ((self.path(REP).name, b'\r\n'), ('daily-pending.json', b'\n'), ('daily-pending.json', b'\r\n')):
            with self.subTest(name=name, ends=ends):
                raw = self.leave(REP, 'rep_entry').replace(b'\r\n', b'\n').replace(b'\n', ends)
                self.path(REP).unlink()
                (self.dir / name).write_bytes(raw)
                self.play(Game(), REP)
                self.settled(REP, raw)
                self.clean()

    def test_menu_seen_on_one_frame_at_a_time_is_not_confirmed(self):
        raw = self.leave(REP, 'rep_entry')
        for odd in (0, 1):
            with self.subTest(odd=odd):
                game = Game()
                game.page, game.on_shot = MENU, lambda shot: setattr(game, 'blank', shot % 2 == odd)
                self.kept(REP, raw, self.play(game, REP))
                self.assertEqual(game.sent, [])

    def test_menu_is_not_confirmed_while_a_key_is_outstanding(self):
        menu = menu_rewards.MenuReturn(ReputationModule())
        menu.arrived = True
        self.assertTrue(menu.confirmed)
        menu.waiting = HOME, ESC
        self.assertFalse(menu.confirmed)

    def test_file_changed_after_it_was_listed_is_not_judged(self):
        raw = self.leave(REP, 'rep_entry')
        record, scope = self.record(REP), self.journal.for_module(REP)
        self.assertEqual(menu_rewards.page_turn(scope, record, REP), 'rep_entry')
        self.write(self.path(REP).name, {**json.loads(raw), 'token': 'reputation:reputation-2:9'})
        self.assertIsNone(menu_rewards.page_turn(scope, record, REP))

    def test_replaced_damaged_or_gone_while_checking(self):
        raw = self.leave(REP, 'rep_entry')
        other = json.dumps({**json.loads(raw), 'token': 'reputation:reputation-9:5', 'action_id': 'reputation-9'}).encode()
        for data in (other, b'{', None):
            with self.subTest(data=data and data[:5]):
                self.path(REP).write_bytes(raw)
                game = Game()
                game.on_click = lambda key: (self.path(REP).unlink(missing_ok=True) if data is None
                                             else self.path(REP).write_bytes(data))
                report = self.play(game, REP, 侦探行令=True)
                self.assertEqual((game.sent, self.archived()), ([ESC], []))
                self.assertTrue(report.round_stopped)
                self.assertEqual(self.path(REP).read_bytes() if data else None, data)

    def test_two_records_are_settled_one_by_one_and_others_stay(self):
        first = self.leave(REP, 'rep_level')
        self.path(REP).unlink()  # 分开准备两次中断，避免准备第二笔时先收走第一笔。
        second = self.leave(ACH, 'menu_back')
        self.path(REP).write_bytes(first)
        mail = self.write('daily-pending-mail.json', daily_record(expected_page='reward_mail'))
        report = self.play(Game(), REP, ACH, fail_unchecked=True)
        self.settled(REP, first)
        self.settled(ACH, second)
        self.assertEqual((self.dir / 'daily-pending-mail.json').read_bytes(), mail)
        self.assertEqual(set(report.locks), {'daily-pending-mail.json'})

    def test_page_turn_beside_a_claim_record(self):
        turn = self.leave(REP, 'rep_entry')
        claim = self.write(self.path(ACH).name, {**json.loads(turn), 'module_id': ACH, 'action_id': 'achievement-3',
                                                 'token': 'achievement:achievement-3:7', 'expected_page': ACHIEVEMENT,
                                                 'target_key': 'achievement_claim'})
        report = self.play(Game(), REP, ACH, fail_unchecked=True)
        self.settled(REP, turn)
        self.assertEqual(self.path(ACH).read_bytes(), claim)
        self.assertEqual(set(report.locks), {self.path(ACH).name})

    def test_extras_run_again_after_archiving(self):
        ran = []

        def one(daily, key, *, report=None):
            ran.append(key)
            return extras.result(key, ModuleStatus.COMPLETED, ''), True
        with patch.object(extras, 'go_home', lambda *_: None), patch.object(extras, 'run_one', one):
            raw = self.leave(REP, 'rep_entry')
            self.play(Game(), REP, fail_unchecked=True, 咖啡工坊=True)
            self.settled(REP, raw)
            self.assertEqual(ran, ['咖啡工坊'])
            ran.clear()
            self.clean()
            raw = self.leave(REP, 'rep_entry', 'error')
            report = self.play(Game(), REP, fail_unchecked=True, 咖啡工坊=True)
            self.kept(REP, raw, report)
            self.assertEqual(ran, ['咖啡工坊'])    # 声望那笔仍需核对，不挡住咖啡

    def test_killed_process_then_new_process(self):
        done = subprocess.run([sys.executable, '-c', 'import sys; from tests.test_menu_pending import crash; '
                               'crash(*sys.argv[1:])', str(self.dir), ACH, 'achievement_entry'], cwd=base.ROOT, capture_output=True)
        self.assertEqual(done.returncode, 9, done.stderr[-800:])
        raw = self.path(ACH).read_bytes()
        self.assertFalse(self.play(Game(), ACH).pending)
        self.settled(ACH, raw)

    def test_killed_while_archiving_never_loses_the_record(self):
        for step in ('copy_written', 'result_written', 'guard_written', 'moved', 'checked'):
            with self.subTest(step=step):
                raw = self.leave(REP, 'rep_entry')

                def die(now, step=step):
                    if now == step:
                        raise Kill()
                with patch('src.daily_flow.journal._crash_point', die), self.assertRaises(Kill):
                    self.play(Game(), REP)
                self.assertTrue([p for p in self.dir.rglob('daily-pending-*.json') if p.read_bytes() == raw])
                self.play(Game(), REP)
                self.assertFalse(self.path(REP).exists())
                self.clean()

    def test_cannot_archive_keeps_the_lock(self):
        raw = self.leave(REP, 'rep_entry')
        with patch('src.daily_flow.journal._write_new_bytes', side_effect=OSError):
            report = self.play(Game(), REP)
        self.assertTrue(report.pending)
        self.assertEqual(self.path(REP).read_bytes(), raw)

    def test_page_turn_targets_are_not_on_the_claim_button_of_the_same_page(self):
        areas = click_policy._REWARD_AREAS
        x0, y0, x1, y1 = areas['rep_claim']
        for key in {key for _, key in ALL}:
            a0, b0, a1, b1 = areas[key]
            self.assertTrue(a1 <= x0 or x1 <= a0 or b1 <= y0 or y1 <= b0, key)
        self.assertNotIn((ACHIEVEMENT, 'achievement_claim'), TURNS[ACH])
        self.assertFalse([turn for turns in TURNS.values() for turn in turns if turn[0] == ACHIEVEMENT])


@unittest.skipIf(base.np is None or not importlib.util.find_spec('ok'), '需要 NumPy 和 OK 输入库')
class RealDriverTests(base.RealDriver, Cases, Fixture):
    pass


@unittest.skipIf(base.np is None, '需要 NumPy')
class NextModuleTests(Fixture):
    """从哪一页开始、画面怎么跳、哪一次按键迟到、丢失或算成两下，下一项开始时都不能有还没生效的键。"""
    STARTS = {'大世界': {}, '主菜单': dict(page=MENU), '主菜单没认出入口': dict(page=MENU, entry='missing'),
              '第二页': dict(page=SECOND), '履迹': dict(page=REPUTATION), '成就': dict(page=ACHIEVEMENT),
              '奖励弹层': dict(page=OVERLAY), '认不出': dict(page='elsewhere')}

    def round(self, mode, raw, state, reads, late, twice=0):
        for item in sorted(self.dir.rglob('*'), reverse=True):
            item.unlink() if item.is_file() else item.rmdir()
        path = self.dir / f'daily-pending-{mode}.json'
        path.write_bytes(raw)
        game = Game()
        for name, value in state.items():
            setattr(game, name, value)
        shake, shown, starts = reads(game), [], []

        def shot(number):
            shake(number)
            shown.append(None if game.blank else game.page)
        game.on_shot, game.late, game.twice = shot, late, twice
        real = MenuReward.run

        def begin(module, *args, **options):
            if type(module) not in (ReputationModule, AchievementModule, DetectiveModule):
                return real(module, *args, **options)
            starts.append((type(module), list(game.sent), game.queue + game.gone, shown[-2:], path.exists()))
            return module.result(ModuleStatus.COMPLETED, Counts(), True, '')
        with patch.object(MenuReward, 'run', begin, create=True), patch.object(DetectiveModule, 'run', begin):
            report = play(game, self.dir, mode, 侦探行令=True)
        self.assertTrue(starts or report.round_stopped)
        for kind, sent, waiting, last, exists in starts:
            own = kind is not DetectiveModule
            # 归档了才轮到本项，而且正停在主菜单。没归档时一下都没按过。
            if own and (waiting or last != [MENU, MENU] or exists) or not own and exists and sent:
                self.bad.append((state, late, twice, kind.__name__, sent, waiting, last, exists))
        self.assertEqual(game.sent, [ESC, 'menu_back'][:len(game.sent)] if game.sent[:1] == [ESC] else game.sent[:1])
        return game, starts

    def test_nothing_is_on_its_way_and_the_menu_is_confirmed(self):
        self.bad, went_on, stopped = [], 0, 0
        reads = base.NextModuleTests
        for mode, module in ((REP, ReputationModule), (ACH, AchievementModule)):
            game = Game()

            def die(key):
                if key != ESC:
                    raise Kill()
            game.on_click = die
            with self.assertRaises(Kill):
                play(game, self.dir, mode)
            raw = (self.dir / f'daily-pending-{mode}.json').read_bytes()
            for name, state in self.STARTS.items():
                for read in (reads.steady, reads.early, reads.always, reads.gaps):
                    with self.subTest(mode=mode, start=name, reads=read.__name__):
                        game, starts = self.round(mode, raw, state, read, {})
                        self.assertTrue(starts)
                        # 已在主菜单时怎么跳都能确认。要先按键的，按之前画面不稳就不按，记录留到下次。
                        sure = name.startswith('主菜单') or name == '大世界' and read is not reads.gaps or (
                            name == '第二页' and read is reads.steady)
                        self.assertEqual(starts[0][0] is module, sure)
                    for number in range(1, len(game.sent) + 1):
                        for late, twice in (({number: 20}, 0), ({number: 80}, 0), ({number: None}, 0), ({}, number)):
                            with self.subTest(mode=mode, start=name, reads=read.__name__, late=late, twice=twice):
                                _, starts = self.round(mode, raw, state, read, late, twice)
                                went_on, stopped = went_on + bool(starts), stopped + (not starts)
        print(f'迟到、丢失或算成两下：接着做 {went_on} 种，停下 {stopped} 种')
        self.assertEqual(self.bad[:3], [], f'共 {len(self.bad)} 次不符合')
        self.assertTrue(went_on and stopped)


if __name__ == '__main__':
    unittest.main()
