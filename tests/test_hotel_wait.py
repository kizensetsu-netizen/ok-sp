"""#442 旅馆过门前后对照。走门替身的 w 代表走一趟，F 用来开战。"""
import unittest
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np

from src.daily_flow import failure, key_runtime, ocr, stop_outcome, turn_rate, window_retry
from src.daily_flow.modules import hotel, hotel_special as special, hotel_walk
from src.daily_flow.modules.hotel_wait import PauseWait
from tests import test_hotel_flow as flow, test_hotel_walk as walk
from tests.test_hotel_flow import scene


DOOR = scene('door', (2, 12), 'I')
START = scene('start', (3, 12), 'I')
BLANK = scene('unknown')
WRONG = scene('unknown', (6, 12), 'I')
GAP = [DOOR]*4 + [scene('dim')]
SAME = [scene('unknown', (2, 12), 'I')]*252
END = [scene('paid')]*3  # 让已接回的流程停在固定的替身页面
STOP = '非免费，停止'
CONFLICT = '房号或总数与已确认进度不符，未继续输入。'
LOADING = '等待房间进度，第 2/12 间'
STILL = '等待页面稳定，第 2/12 间，难度 I'
REENTER = '走门后没有进入下一间，准备保留进度并续订重进（第 1/1 次）'
SAVED = '已点击「保留进度」，等待返回旅馆界面'


class CornerTests(unittest.TestCase):
    room = [scene('quiet', (2, 12), 'I')]*3
    dim = scene('dim')
    covered = scene('door', (2, 12))
    turns = [('turn', 300), ('turn', -600), ('turn', 600), ('turn', -600)]

    def setUp(self):
        self.game = flow.HotelFlowTests()
        self.player = NS(any_input=False)
        self.enterContext(patch.object(hotel.player_input, 'PlayerInput', new=lambda: nullcontext(self.player)))
        self.enterContext(patch.object(turn_rate.TURN, 'value', .04))
        self.enterContext(patch.object(hotel.hotel_door, 'room_level', new=lambda f, task:
                                     '辉煌岁月' if f[0] not in ('unknown', 'loading') else None))

    def play(self, frames, **kw):
        return self.game.simulate(frames + END, count=1, **kw)

    def test_number_returns_and_walking_starts(self):
        for turns, frames in ((0, 0), (1, 37), (3, 110)):
            with self.subTest(turns=turns):
                message, actions = self.play(self.room + [self.dim]*frames + [DOOR]*5)
                self.assertEqual((message, actions), (STOP, self.turns[:turns]+['w']))
                self.assertFalse(self.game.shown)
                self.assertEqual(self.game.told().count('左上角读不清，转一点视角再看'), turns)
                if turns:
                    self.assertAlmostEqual(self.game.sent_at[0]-self.game.taken[len(self.room)], 4, delta=.15)
                    self.assertGreaterEqual(self.game.sent_at[-1]-self.game.sent_at[-2], turn_rate.SETTLE)

    def test_four_turns_then_wait_for_the_player(self):
        _, actions = self.game.simulate(self.room + [self.dim]*300, count=1)
        self.assertEqual(actions, self.turns)
        self.assertEqual(self.game.told()[-1], self.game.ASK)
        self.assertAlmostEqual(self.game.shown[0][0], 30, delta=.5)

    def test_new_room_has_its_own_turns(self):
        _, actions = self.play(self.room + [self.dim]*110 + [DOOR]*5
                               + [scene('quiet', (3, 12), 'I')]*3 + [self.dim]*75 + [START]*4)
        self.assertEqual(actions, self.turns[:3]+['w']+self.turns[:2]+['f'])

    def test_player_input_cancels_the_turn_even_after_release(self):
        for device in ('键盘', '鼠标'):
            with self.subTest(device):
                self.game.holding = lambda t: device == '键盘' and 2 < t < 3
                self.game.last_input = lambda t: int(device == '鼠标' and t > 2)
                _, actions = self.play(self.room + [self.dim]*100)
                self.assertEqual(actions, [])

    def test_mouse_during_a_split_turn_stops_the_next_part(self):
        sent = []

        def touch(action):
            sent.append(action)
            self.player.any_input = True

        with patch.object(turn_rate.TURN, 'value', .01), self.assertRaisesRegex(RuntimeError, '检测到手动操作'):
            self.play(self.room + [self.dim]*40, on_input=touch)
        self.assertEqual(sent, [('turn', 959)])

    def test_only_still_room_time_counts(self):
        self.enterContext(patch.object(hotel.hotel_entry, 'page_open', new=lambda f, task: f[0] == 'page'))
        self.enterContext(patch.object(hotel.hotel_cards, 'picking', new=lambda f, task:
                                     '礼宾卡' if f[0] == 'cards' else None))
        for name in ('moving', 'page', 'loading', 'cards', 'soon'):
            with self.subTest(name):
                before = self.room + [self.dim]*24 + [scene(name)]*55
                _, actions = self.play(before + [self.dim]*38)
                self.assertEqual(actions, self.turns[:1])
                self.assertAlmostEqual(self.game.sent_at[0]-self.game.taken[len(before)], 4, delta=.15)

    def test_no_turn_in_combat_shop_or_after_a_walk(self):
        for name, frames, expected in (
                ('战斗', [scene('battle')]*60, ['combat']),
                ('商店', [scene('shop')]*60, ['esc']),
                ('找门后等房号', [DOOR]*12 + [self.dim]*60, ['w'])):
            with self.subTest(name):
                _, actions = self.play(self.room + frames)
                self.assertEqual(actions, expected)

    def test_covered_difficulty_is_checked_again_before_walking(self):
        for mode in ('难度 I', '最高'):
            with self.subTest(mode):
                _, actions = self.play([self.covered]*40 + [DOOR]*6, config={'旅馆难度': mode})
                self.assertEqual(actions, self.turns[:1]+['w'])
                message, actions = self.play([self.covered]*300, config={'旅馆难度': mode})
                self.assertEqual(actions, self.turns)
                self.assertEqual(message, '读不清左上角的旅馆难度。请稍微转动视角或走一步，再启动任务。')
                cause = failure.known_cause(message)
                self.assertEqual(cause.kind, failure.Kind.UNRECOGNIZED)
                self.assertEqual(cause.action, '请稍微转动视角或走一步，再启动任务')


class PauseTests(unittest.TestCase):
    menu = {(40, 40, 380, 160): '暂停中', (100, 770, 360, 845): '继续',
            (100, 855, 360, 935): '保留进度', (100, 945, 360, 1020): '退出战斗'}
    room = (5, 12)

    def setUp(self):
        self.frame = NS(shape=(1080, 1920, 3))
        self.task = NS(ocr=self.fail)
        self.enterContext(patch.object(special, '_read', new=lambda f, t, *box: (self.words[box],) if box in self.words else ()))

    def look(self, now, words, room=None):
        self.words = words
        action = self.wait.step(lambda: now, self.frame, self.task, room).action
        if action == 'esc':
            self.wait.pressed(now)
        elif action:
            self.wait.last_action = now
        return action

    def test_missing_or_only_one_item_blocks_esc_until_all_four_are_read_together(self):
        for gap in (.1, .2, .3, .4, .5, .6):
            for box, label in self.menu.items():
                with self.subTest(gap=gap, label=label):
                    self.wait = PauseWait(0., special.pause_quit_action)
                    self.assertEqual(self.look(0., {}, self.room), 'esc')
                    self.assertIsNone(self.look(gap, {}))
                    now = gap
                    for _ in range(round(5/gap)):
                        now += gap
                        self.assertIsNone(self.look(now, {k: v for k, v in self.menu.items() if k != box}, self.room))
                    self.assertEqual(self.look(now+gap, self.menu), ('退出战斗', (210, 987)))
                    self.wait = PauseWait(0., special.pause_quit_action)
                    self.assertIsNone(self.look(0., {box: label}, self.room))
                    self.assertIsNone(self.look(gap, {}, self.room))
                    self.assertIsNone(self.look(2*gap, {}, self.room))

    def test_cover_over_room_or_menu(self):
        bottom = (560, 840, 1360, 1060)
        for text, seen in (('战斗教学', '教学提示'), ('解锁', '解锁提示'), ('已获得', '奖励展示')):
            with self.subTest(text):
                self.wait = PauseWait(0., special.pause_quit_action)
                cover = {special.BATTLE_TITLE: text}
                self.assertIsNone(self.look(1., cover, self.room))
                self.assertEqual(self.wait.last, seen)
                self.assertIsNone(self.look(2., {**self.menu, **cover}))
                if text == '已获得':
                    cover[bottom] = '点击空白处关闭'
                    self.assertIsNone(self.look(3., cover))
                    self.assertEqual(self.look(3.2, cover), special.BLANK_CONTINUE)
                self.assertIsNone(self.look(4., {}, self.room))

    def test_ignored_esc_is_repeated_only_after_a_quiet_while(self):
        for gap in (.1, .2, .3, .4, .5, .6):
            for menu_at in (None, 2.):
                with self.subTest(gap=gap, menu_at=menu_at):
                    self.wait, sent, seen = PauseWait(0., special.pause_quit_action), [], False
                    for i in range(int(10/gap)):
                        now = i*gap
                        words, room = {}, self.room if i % 3 else None
                        if menu_at and not seen and now >= menu_at:
                            words, seen, menu_at_real = {(40, 40, 380, 160): '暂停中'}, True, now
                        if self.look(now, words, room) == 'esc':
                            self.assertIsNotNone(room)
                            sent.append(now)
                    self.assertGreaterEqual(len(sent), 2)
                    for before, after in zip(sent, sent[1:]):
                        self.assertGreaterEqual(round(after-before, 6), 3.5)
                    if menu_at:
                        self.assertGreaterEqual(round(sent[1]-menu_at_real, 6), 3.5)
                    else:
                        self.assertLess(sent[1]-sent[0], 3.5+2*gap+.01)

    def test_slow_reading_does_not_shorten_the_gap_between_two_presses(self):
        """第一张画面认了很久才按 Esc，接着来了快的新画面。间隔从按完算起，不能把刚打开的菜单又关掉。"""
        for reading in (.1, 1., 3.2, 5.):
            with self.subTest(reading=reading):
                self.wait, self.words, clock = PauseWait(0., special.pause_quit_action), {}, [0.]

                def step(read):
                    ticks = iter((clock[0], clock[0]+read, clock[0]+read))
                    action = self.wait.step(lambda: next(ticks), self.frame, self.task, self.room).action
                    clock[0] += read
                    if action == 'esc':
                        clock[0] += .06
                        self.wait.pressed(clock[0])
                    return action
                self.assertEqual(step(reading), 'esc')
                sent = clock[0]
                while clock[0] - sent < 3.5:
                    self.assertIsNone(step(.1))
                    clock[0] += .15
                self.assertEqual(step(.1), 'esc')

    def test_late_gift_and_fading_menu_at_different_frame_rates(self):
        gift = {special.BATTLE_TITLE: '已获得', (560, 840, 1360, 1060): '点击空白处关闭'}
        for gap in (.1, .2, .3, .4, .5, .6):
            with self.subTest(gap=gap):
                self.wait = PauseWait(0., special.pause_save_action)
                pages = [{}, gift, gift, {}]
                self.assertEqual([self.look(i*gap, words, self.room) for i, words in enumerate(pages)],
                                 ['esc', None, special.BLANK_CONTINUE, 'esc'])
                now = 4*gap
                while now - 3*gap < .6:
                    self.assertIsNone(self.look(now, self.menu))
                    now += gap
                self.assertEqual(self.look(now, self.menu), ('保留进度', (210, 898)))

    def test_reading_the_menu_counts_towards_the_deadline(self):
        wait = PauseWait(0., special.pause_quit_action)
        self.words = self.menu
        times = iter((14.9, 15.1))
        decision = wait.step(lambda: next(times), self.frame, self.task, None)
        self.assertTrue(decision.timeout)
        self.assertIsNone(decision.action)
        self.assertEqual(wait.last, '暂停菜单')

    def test_unreadable_picture_waits_out_a_load(self):
        """过门后画面读不清多半是在读盘。认不出菜单的 15 秒不能把这一轮停掉。"""
        self.words = {}
        for pressed in (False, True):
            with self.subTest(pressed=pressed):
                wait = PauseWait(0., special.pause_save_action, 75.)
                if pressed:
                    wait.pressed(0.)
                for now, timeout in ((14., False), (28., False), (42., False), (56., False), (70., False),
                                     (84.99, False), (85., True)):
                    decision = wait.step(lambda: now, self.frame, self.task, None)
                    self.assertEqual((decision.timeout, decision.action), (timeout, None), now)
                    self.assertEqual(wait.last, '画面读不清')


class DoorWaitTests(unittest.TestCase):
    def test_deadlines(self):
        run = hotel.HotelProgress()
        wait = hotel.DoorWait(run)
        run.room = (2, 12)
        run.door_walked = True
        wait.walked(hotel_walk.GONE)
        for raw, limit in ((None, 75.), (run.room, 30.)):
            with self.subTest(raw=raw):
                wait.observe(raw, None)
                self.assertFalse(wait.step(lambda: limit, raw, 0, raw is None, self.fail, self.fail).timeout)
                self.assertTrue(wait.step(lambda: limit+.01, raw, 0, raw is None, self.fail, self.fail).timeout)
        wait.wait_by_hand(flow.NO_DOOR)
        self.assertEqual(wait.step(lambda: 179.99, run.room, 0, False, lambda: False, self.fail).delay, .12)
        self.assertEqual(wait.step(lambda: 180., run.room, 0, False, lambda: False, self.fail).stop, flow.NO_DOOR)

    def test_review_shows_only_known_room_and_difficulty(self):
        for room, tier, text in ((None, None, '等待页面稳定'), (None, 'II', '等待页面稳定，难度 II'),
                                 ((9, 12), None, '等待页面稳定，第 9/12 间'),
                                 ((9, 12), 'II', '等待页面稳定，第 9/12 间，难度 II')):
            with self.subTest(room=room, tier=tier):
                game = flow.HotelFlowTests()
                game.simulate([scene('unknown', room, tier), scene('paid')], config={'旅馆难度': '难度 II'})
                self.assertEqual(game.told('旅馆复核'), [text])

    def test_frames(self):
        cases = (
            ('加载三帧', GAP + [BLANK]*3 + [START]*4, ['w', 'f'], .89, [LOADING]),
            ('误读一次', GAP + [WRONG] + [START]*4, ['w', 'f'], .65, []),
            ('只见一次新房号又回原房', GAP + [START] + GAP + [START]*4, ['w', 'w', 'f'], 1.74, []),
            ('走门时见过新房号', [DOOR]*4 + [BLANK]*2 + [START]*3, ['w', 'f'], .53, []),
            ('进门就开打', GAP + [scene('battle')]*3, ['w', 'combat'], .53, []),
        )
        for name, frames, actions, elapsed, status in cases:
            with self.subTest(name):
                game = flow.HotelFlowTests()
                self.assertEqual(game.simulate(frames + END, count=1), (STOP, actions))
                self.assertEqual(game.rooms(), ['2/12', '3/12'])
                self.assertEqual(game.told('旅馆复核'), status)
                self.assertAlmostEqual(game.taken[-1]-game.walked[0], elapsed)
                self.assertIs(game.walkers[0], game.walkers[-1])  # 原房号回来时接着走同一趟

    def test_timeout_and_reentry(self):
        pause = [scene('pause')]*5
        back = pause + [scene('renew')]*5
        self.enterContext(patch.object(hotel.hotel_special, 'pause_save_action', new=lambda f, *a:
                                       ('保留进度', (210, 898)) if f[0] == 'pause' else None))
        self.enterContext(patch.object(hotel.hotel_entry, 'renew_action', new=lambda f, *a, **kw:
                                       ('续订客房', (1742, 988)) if f[0] == 'renew' else None))
        cases = (
            ('连续两次错房', GAP + [WRONG]*2, [], .12, CONFLICT, [], []),
            ('一直读不到房号', GAP + [BLANK]*700, [], 164.97,
             '未确认完整暂停菜单，无法保留进度重进，已停止输入。最后画面：画面读不清。', [LOADING], [REENTER]),
            ('原房停住后续订', GAP + SAME + back + [START]*6,
             [('esc', 30.), ('hotel_保留进度', 30.7), ('hotel_续订客房', 31.51), ('f', 33.35)], 33.79, STOP, [STILL],
             [REENTER, SAVED, '已点击「续订客房」，等待回到房间', '已重新进入 3/12，重新开始寻路']),
            ('保留后一直加载', GAP + SAME + pause + [BLANK]*600, [('esc', 30.), ('hotel_保留进度', 30.7)], 120.79,
             '保留进度重进超时，已停止输入。', [STILL], [REENTER, SAVED]),
            ('末房', [scene('door', (11, 12), 'I')]*4 + [scene('dim')] + [scene('unknown', (12, 12), 'I')]*260,
             [], 30.12, '已读到末房，未核实成功结算或领奖。请检查当前界面。', ['等待页面稳定，第 12/12 间，难度 I'], []),
        )
        for name, frames, sent, elapsed, stop, status, reentry in cases:
            with self.subTest(name):
                game = flow.HotelFlowTests()
                message, actions = game.simulate(frames + END, count=1)
                self.assertEqual((message, game.told('旅馆停止')), (stop, [stop]))
                self.assertEqual(game.told('旅馆复核'), status)
                self.assertEqual(game.told('旅馆重进'), reentry)
                self.assertEqual(actions, ['w'] + [a for a, _ in sent])
                self.assertEqual([round(t-game.walked[0], 2) for t in game.sent_at[1:]], [t for _, t in sent])
                self.assertAlmostEqual(game.taken[-1]-game.walked[0], elapsed)

    def test_room_11_unreadable_does_not_stop_before_room_12(self):
        """反馈里的状态：确认房号 (11, 12)，这一帧读不出，难度读不出。菜单没确认也不能停在这一轮。"""
        game = flow.HotelFlowTests()
        gone = [scene('door', (11, 12), 'I')]*4 + [scene('dim')]
        frames = gone + [BLANK]*800 + [scene('unknown', (12, 12), 'I')]*280 + END
        message, actions = game.simulate(frames, count=1)
        self.assertEqual(actions, ['w'])  # 已经到了下一间，不再按 Esc 重进
        self.assertIn('保留进度重进；确认房号=(11, 12)，本帧=None，本帧难度=未读到；',
                      game.told('旅馆定位'))
        self.assertNotIn('未确认完整暂停菜单', message)
        self.assertEqual(game.rooms(), ['11/12', '12/12'])
        self.assertIn('已读到末房', message)

    def test_room_changes_after_esc_and_the_picture_is_unreadable(self):
        """按下 Esc 时人正好被带进下一间：读图超过 15 秒也不停，读到新房号后接着重进。"""
        game = flow.HotelFlowTests()
        with (patch.object(hotel.hotel_special, 'pause_save_action', new=lambda f, *a:
                           ('保留进度', (210, 898)) if f[0] == 'pause' else None),
              patch.object(hotel.hotel_entry, 'renew_action', new=lambda f, *a, **kw:
                           ('续订客房', (1742, 988)) if f[0] == 'renew' else None)):
            message, actions = game.simulate(
                GAP + SAME + [BLANK]*200 + [START]*3 + [scene('pause')]*5 + [scene('renew')]*5 + [START]*6 + END,
                count=1)
        self.assertEqual((message, actions),
                         (STOP, ['w', 'esc', 'esc', 'hotel_保留进度', 'hotel_续订客房', 'f']))
        self.assertEqual(game.rooms(), ['2/12', '3/12'])

    def test_fight_starts_in_the_next_room_while_waiting_for_the_menu(self):
        game = flow.HotelFlowTests()
        message, actions = game.simulate(GAP + [BLANK]*650 + [scene('battle')]*3 + END, count=1)
        self.assertIn(REENTER, game.told('旅馆重进'))
        self.assertEqual((message, actions), (STOP, ['w', 'combat']))
        self.assertEqual(game.rooms(), ['2/12', '3/12'])

    def test_disk_load_does_not_use_up_the_pause_menu_wait(self):
        """主线「读盘时不计时」要管到等暂停菜单。加载超过 15 秒，菜单出来仍要点保留进度。"""
        game = flow.HotelFlowTests()
        pages = [scene('loading')]*200 + [scene('pause')]*5 + [scene('renew')]*5
        with (patch.object(hotel, 'loading_percent', new=lambda f, _: '40%' if f[0] == 'loading' else None),
              patch.object(hotel.hotel_special, 'pause_save_action', new=lambda f, *a:
                           ('保留进度', (210, 898)) if f[0] == 'pause' else None),
              patch.object(hotel.hotel_entry, 'renew_action', new=lambda f, *a, **kw:
                           ('续订客房', (1742, 988)) if f[0] == 'renew' else None)):
            message, actions = game.simulate(GAP + SAME + pages + [START]*6 + END, count=1)
        self.assertNotIn('未确认完整暂停菜单', message)
        self.assertEqual(actions, ['w', 'esc', 'hotel_保留进度', 'hotel_续订客房', 'f'])

    def test_renew_waits_through_gift_and_partial_menu(self):
        game = flow.HotelFlowTests()
        pages = [scene('gift')]*5 + [DOOR]*5 + [scene('partial')]*30 + [DOOR]*5
        with (patch.object(hotel.hotel_special, 'blank_overlay_action', new=lambda f, *a:
                           hotel.hotel_special.BLANK_CONTINUE if f[0] == 'gift' else None),
              patch.object(hotel.hotel_special, 'pause_texts', new=lambda f, *a: (f[0] == 'partial',))):
            _, actions = game.reenter(pages + [scene('pause')]*5 + [scene('renew')]*5)
        self.assertEqual(actions, ['w', 'esc', 'hotel_点击空白处关闭', 'esc', 'hotel_保留进度', 'hotel_续订客房', 'w'])

    def test_menu_appears_while_moving_to_the_blank(self):
        game = flow.HotelFlowTests()
        pages = [scene('gift')]*2 + [scene('partial')] + [DOOR]*5 + [scene('pause')]*5 + [scene('renew')]*5
        with (patch.object(special, 'blank_overlay_action', new=lambda f, *a:
                           special.BLANK_CONTINUE if f[0] == 'gift' else None),
              patch.object(special, 'pause_texts', new=lambda f, *a: (f[0] == 'partial',))):
            _, actions = game.reenter(pages)
        self.assertIn('页面或目标发生变化，未点击，重新识别', game.told('旅馆复核'))
        self.assertEqual(actions, ['w', 'esc', 'hotel_保留进度', 'hotel_续订客房', 'w'])

    def test_by_hand(self):
        cases = (
            ('松手后继续', [START]*15, STOP, ['f'], 1.97),
            ('原房等满三分钟', [DOOR]*1600, flow.NO_DOOR, [], 180.),
            ('进门但一直按键', [START]*1600, '检测到手动按键，停止活动输入。', [], 180.24),
        )
        for name, frames, stop, sent, elapsed in cases:
            with self.subTest(name):
                game = flow.HotelFlowTests()
                game.holding = lambda now: name == '进门但一直按键' or now-game.walked[-1] < .4
                self.assertEqual(game.by_hand(*frames, *END), (stop, sent))
                self.assertEqual(game.told()[-2:] if sent else game.told()[-1:],
                                 [game.ASK, game.GO_ON] if sent else [game.ASK])
                self.assertAlmostEqual(game.taken[-1]-game.walked[-1], elapsed)
                if sent:
                    self.assertAlmostEqual(game.sent_at[-1]-game.walked[-1], 1.53)

    def test_ocr_and_release(self):
        # 用真实走门和持键函数。房号消失后松开方向键，后面的新画面走原来的局部 OCR。
        for event in ('游戏窗口不在前台', '按下 F10，停止本次前台操作', '检测到按键或鼠标按下，停止输入。', None):
            with self.subTest(event):
                self.check_walk(event)

    def test_stop_while_walking(self):
        for event, kind in (('目标被遮挡，停止点击。', '窗口失焦'),
                            ('所选窗口不在前台，已停止输入。', '窗口失焦'),
                            ('按下 F10，停止本次前台操作', '手动接管'),
                            ('检测到按键或鼠标按下（鼠标左键），停止输入。', '手动接管'),
                            (window_retry.UNCLEAR_INPUT, '提交结果不明')):
            with self.subTest(event):
                self.check_walk(event, holding=kind)

    def check_walk(self, event, holding=None):
        game = walk.InputTest()
        game.setUp()
        game.keyboard.release = Mock(wraps=game.keyboard.release)
        native = game.native
        native.hwnd_window, native.target, native.size = NS(hwnd=17), 17, (1920, 1080)
        native.check = lambda: None
        executor = NS(feature_set=None, method=NS(hwnd_window=native.hwnd_window), check_enabled=lambda **kw: None)
        now, calls, rooms = 0., [], []
        numbers = [2, 2, 2, None, None, None, 3, 3, 6, 6]

        def sleep(seconds):
            nonlocal now
            now += seconds

        def interrupt():
            if game.keyboard.down:
                self.assertEqual(game.keyboard.down, {'w'})
                stopped.append((now, len(game.turned)))
                if holding == '窗口失焦':
                    raise window_retry.blocked(event)
                raise window_retry.hard_stop(event)

        def check():
            if event and len(calls) == 6:
                if event == '游戏窗口不在前台':
                    raise window_retry.blocked(event)
                raise window_retry.hard_stop(event)

        def capture():
            self.assertFalse(game.keyboard.down)
            calls.append(0)
            self.assertLessEqual(len(calls), len(numbers))
            return np.full((1080, 1920, 3), len(calls), np.uint8)

        def read(frame, **kwargs):
            calls[-1] += 1
            n = numbers[len(calls)-1]
            if n and frame.shape[:2] == (346, 730):
                return [NS(name=f'进度{n}/12'), NS(name='辉煌岁月层级难度III')]
            if n == 2 and frame.shape[:2] == (110, 980):
                return [NS(name=hotel.hotel_door.PROMPT)]
            return []

        def eyes(capture, task, *, shop=None, ahead=None):
            looks = game.ahead('战斗门')
            if not ahead:
                see = lambda: next(looks)
                see.shop = False
                return see
            return game.feed([next(looks), next(looks)] + [hotel_walk.Look(n*.13, n, here=False) for n in range(3, 7)])

        task = NS(config={'旅馆难度': '难度 III'}, executor=executor, next_frame=capture, sleep=sleep, ocr=read,
                  check_exit_policy=check, info_set=lambda k, v: rooms.append(v) if k == '旅馆房间' else None)
        stopped = []
        if holding:
            native.check = interrupt
        log = window_retry.InterruptionLog()
        with (patch.object(hotel, 'monotonic', new=lambda: now),
              patch.object(key_runtime, 'monotonic', new=lambda: now), patch.object(key_runtime, 'sleep', new=sleep),
              patch.object(ocr, '_kept', (None, {}, {})),
              patch.object(window_retry, 'INTERRUPTIONS', log), patch.object(stop_outcome, 'INTERRUPTIONS', log),
              patch.object(hotel, 'FrameGate', new=lambda: NS(accept=lambda f, *a, **kw: f)),
              patch.object(hotel, 'DoorEyes', new=eyes),
              patch.object(hotel, 'walk_through', new=lambda *a: hotel_walk.walk_through(*a, wait=sleep)),
              patch.object(hotel.hotel_team.Team, 'entered_room', new=lambda *a: None),
              patch.object(hotel.hotel_fight.RoomPlayer, 'step', new=lambda *a: {'page': 'unknown'}),
              patch.object(hotel.fight_icon, 'visible', new=lambda f: False)):
            args = task, native, NS(assert_valid=lambda: None), NS(assert_clear=lambda: None)
            if event:
                run = stop_outcome.Run.begin(args[-1])
                with self.assertRaises(RuntimeError) as caught:
                    hotel.run_hotel(*args)
                self.assertEqual(str(caught.exception), event)
                if holding:
                    shown = stop_outcome.hotel_result('旅馆', caught.exception, {}, run)
                    self.assertIn(f'{holding}：{event.rstrip("。")}', shown.headline())
            else:
                self.assertEqual(hotel.run_hotel(*args), CONFLICT)
        self.assertEqual(rooms, ['2/12'] if event else ['2/12', '3/12'])
        self.assertEqual((game.keyboard.presses, game.keyboard.down), (1, set()))
        game.keyboard.release.assert_called_once_with('w')
        if holding:
            self.assertEqual(stopped, [(now, len(game.turned))])
            self.assertEqual(game.held, [False])
            return
        self.assertEqual(game.held, [False, True, True, False, False, False])
        self.assertEqual(calls, [5, 6, 6, 5, 5, 5] + ([] if event else [5, 12, 5, 1]))
