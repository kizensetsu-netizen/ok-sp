"""合成重连提示，沿用牌桌、商店、领奖和咖啡的离线替身。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow import activities, failure
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import coffee
from src.daily_flow.reconnect import is_reconnecting
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from src.resolution import normalize_frame
from tests.test_vine_receipt import H0, H1, NOTICE, PLAY1, PLAY_KEY, Table, select
from tests.test_vine_redeal import TABLE, Scene
from tests.test_vine_reward_shares import PAY, START, Settlement, preview, received
from tests.test_vine_shop_newgame import Game

WAIT = '网络重新连接中，等它恢复'
STOP = '网络一直在重新连接，已停下'


def dim():
    scene = Scene(marks=dict(TABLE, size=.9))
    scene.base[:] = 20
    scene.base[630:653, 865:1055:5] = 180
    scene.base[630:653, 866:1055:5] = 180
    return scene


def words(frame, **kwargs):
    return [NS(name='网络重新连接中…')] if frame.shape[:2] == (96, 476) else []


class RecognitionTests(unittest.TestCase):
    def test_text_and_brightness(self):
        frame = dim().base
        for size in ((3840, 2160), (2560, 1440), (1280, 720), (1920, 1080)):
            sample = normalize_frame(cv2.resize(frame, size))
            for text in ('网络重新连接中', '网络重新连接中…', '网络重新连接中...', '网络重新连接中：', '', '桌边服务',
                         '回合开始', '竞秘成功', '竞秘失败', '网络重新连接失败', '请等待网络重新连接中'):
                with self.subTest(size=size, text=text):
                    task = NS(ocr=lambda **kw: [NS(name=text)])
                    self.assertEqual(is_reconnecting(sample, task), text.startswith('网络重新连接中'))
        lit = frame.copy()
        lit[800:980, 520:1420] = 230    # 没压暗的牌面
        for sample in (np.zeros_like(frame), np.full_like(frame, 200), lit):
            self.assertFalse(is_reconnecting(sample, NS(ocr=lambda **kw: self.fail('不应读字'))))


class NetworkTests(unittest.TestCase):
    def table(self, fault, **kw):
        t = Table([H0, H1], {H0: ('play', (0, 1), '散证', 30), H1: PLAY1},
                  max_inputs=4, fault=fault, **kw)
        t.task.ocr = words
        t.task.vine_retry = {'红藤重新识别次数': 1}
        t.native.center_cursor = lambda *a: self.fail('重连时不应移动鼠标')
        return t

    def test_hand_and_receipt(self):
        screen = dim()
        for duration in (3, 40):
            for phase in ('首张前', '两张之间', '出牌前', '补读时', '出牌后', '新手牌'):
                with self.subTest(duration=duration, phase=phase):
                    start = None
                    hovering = 0

                    def fault(t):
                        nonlocal start, hovering
                        point = getattr(t.native, 'point', None)
                        if point == PLAY_KEY[1]:
                            hovering += 1
                        if start is None:
                            if phase == '补读时' and hovering == 1:
                                return Scene(marks=dict(TABLE, size=.9))
                            if not {'首张前': not t.inputs, '两张之间': len(t.inputs) == 1,
                                    '出牌前': hovering == 1, '补读时': hovering == 2,
                                    '出牌后': t.phase == 'anim', '新手牌': t.hand_frame == 3}[phase]:
                                return
                            start = t.clock.now
                        if t.clock.now < start + duration:
                            return screen

                    t = self.table(fault)
                    current = t.current
                    t.current = lambda: screen if start is not None and t.clock.now < start + duration else current()
                    self.assertIn('确认提示', t.run())
                    self.assertEqual(t.inputs, [select(0), select(1), PLAY_KEY, select(0)])
                    self.assertEqual(t.receipts, 1)
                    self.assertEqual(t.rereads_seen(), 0)
                    self.assertEqual([c.args[1] for c in t.task.info_set.call_args_list].count(WAIT), 1)
                    if phase in ('出牌前', '补读时'):
                        self.assertEqual([c.args[1] for c in t.native.click_client.call_args_list].count(PLAY_KEY[1]), 2)

    def test_readable_hand_skips_network_check(self):
        t = self.table(None)
        t.max_inputs = 3
        with patch.object(activities, 'is_reconnecting', new=lambda *a: self.fail('手牌已读全')):
            t.run()
        self.assertEqual(t.inputs, [select(0), select(1), PLAY_KEY])

    def test_drop_prepared_play_if_page_changed(self):
        screen = dim()

        def fault(t):
            if getattr(t.native, 'point', None) == PLAY_KEY[1] and t.clock.now < 3:
                return screen
            if t.clock.now >= 3:
                return NOTICE

        t = self.table(fault)
        self.assertIn('确认提示', t.run())
        self.assertEqual(t.inputs, [select(0), select(1)])

    def test_no_text_keeps_original_stop(self):
        screen = dim()
        t = self.table(lambda t: screen if getattr(t.native, 'point', None) == PLAY_KEY[1] else None)
        t.task.ocr = lambda **kw: []
        with self.assertRaisesRegex(RuntimeError, '等了 1.5 秒仍有牌没停稳'):
            t.run()
        self.assertEqual(t.inputs, [select(0), select(1)])

    def test_timeout_and_interrupts(self):
        screen = dim()
        for event in ('重连超时', '总时限', 'F10', '手动接管', '失焦'):
            with self.subTest(event=event):
                t = self.table(lambda t: screen if t.clock.now < 60 else None,
                               timeout=2 if event == '总时限' else 90)
                t.task.vine_cut_short = False

                def check():
                    if t.clock.now >= 1:
                        if event == '失焦':
                            raise WindowTemporarilyBlocked(event)
                        if event in ('F10', '手动接管'):
                            raise RuntimeError(event)

                if event == '手动接管':
                    t.native.clickable = check
                else:
                    t.native.check = check
                if event == '重连超时':
                    self.assertEqual(t.run(), STOP)
                    self.assertEqual(t.clock.now, 60)
                    self.assertTrue(t.task.vine_cut_short)
                    cause = failure.known_cause(STOP)
                    self.assertEqual(cause.kind, failure.Kind.TIMEOUT)
                    self.assertIn('检查网络', cause.action)
                elif event == '总时限':
                    self.assertIn('总时限已到', t.run())
                    self.assertEqual(t.clock.now, 2)
                elif event == '失焦':
                    self.assertIn('失焦仍未恢复', t.run())
                    self.assertLess(t.clock.now, 10)
                else:
                    with self.assertRaisesRegex(RuntimeError, event):
                        t.run()
                    self.assertLess(t.clock.now, 10)
                self.assertEqual(t.inputs, [])
                t.native.click_client.assert_not_called()

    def interrupt_read(self, game, when, duration):
        start = None
        capture = game.task.next_frame

        def read():
            nonlocal start
            if start is None and when():
                start = game.now
            if start is not None and game.now < start + duration:
                game.executor._last_frame_time += 1
                scene = Scene()
                game.frames = dict(list(game.frames.items())[-3:])
                game.frames[id(scene.base)] = scene.base, scene
                return scene.base
            return capture()

        game.task.next_frame = read
        return patch.object(activities, 'is_reconnecting',
                            new=lambda frame, task: start is not None and game.now < start + duration)

    def test_shop_and_settlement(self):
        for duration in (3, 40):
            for phase in ('商店', '购买后', '下一回合', '结算', '领取前', '领取悬停', '领取后'):
                with self.subTest(duration=duration, phase=phase), TemporaryDirectory() as folder:
                    root = Path(folder)
                    journal = ActionJournal(root/'pending.json', root/'estate.txt')
                    if phase in ('商店', '购买后', '下一回合'):
                        g = Game(journal, ['round', 'shop', 'round'], shops=['ok'])
                        when = lambda: g.screen == 'shop' and {
                            '商店': g.reads == 0, '购买后': bool(g.sales),
                            '下一回合': g.native.point is not None}[phase]
                        with self.interrupt_read(g, when, duration):
                            self.assertIn('确认提示', g.run())
                        self.assertEqual([key for _, key in g.inputs],
                                         ['activity_round', 'vine_upgrade', 'activity_shop', 'activity_round'])
                        self.assertFalse(journal.vine_shop().has_pending())
                    else:
                        g = Settlement(journal, [*START, preview('1/8', '消耗:5'), received(235)], **PAY)
                        when = lambda: {'结算': g.at == 3, '领取前': bool(g.claims),
                                        '领取悬停': g.at == 4 and g.native.point is not None,
                                        '领取后': g.at == 5}[phase]
                        with (self.interrupt_read(g, when, duration),
                              patch.object(g.native, 'click_client', wraps=g.click) as clicks):
                            g.play()
                        self.assertEqual(sum(c.args[0] == 'vine_claim' for c in clicks.call_args_list),
                                         2 if phase == '领取悬停' else 1)
                        self.assertEqual(g.keys, START + ['vine_claim'])
                        self.assertIn('已核验领取 1/1', g.result)
                        self.assertFalse(journal.for_module('vine').has_pending())
                    self.assertEqual([msg for _, msg in g.infos].count(WAIT), 1)

    def test_reconnect_during_unsteady_reward_restarts_the_comparison(self):
        from src.daily_flow.modules import vine_reward
        with TemporaryDirectory() as folder:
            root = Path(folder)
            journal = ActionJournal(root/'pending.json', root/'estate.txt')
            game = Settlement(journal, [*START, preview('1/8', '消耗:5'), received(235)], **PAY)
            read = vine_reward.read_reward
            checks = []

            def reward(frame, task, hit, **kwargs):
                if kwargs.get('why') is not None and game.native.point is None:
                    checks.append(len(game.claims))
                    if len(checks) == 2:
                        kwargs['why'].append('unstable')
                        return None
                return read(frame, task, hit, **kwargs)

            with self.interrupt_read(game, lambda: len(checks) == 3, 8), \
                    patch.object(vine_reward, 'read_reward', new=reward):
                game.play()
            self.assertIn(('网络', '已恢复，重新核对画面'), game.infos)
            self.assertEqual(checks, [1]*4 + [2]*3)
            self.assertEqual(game.keys, START + ['vine_claim'])
            self.assertIn('已核验领取 1/1', game.result)
            self.assertFalse(journal.for_module('vine').has_pending())

    def test_timeout_after_claim_keeps_the_record(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            journal = ActionJournal(root/'pending.json', root/'estate.txt')
            g = Settlement(journal, [*START, preview('1/8', '消耗:5'), received(235)], **PAY)
            with self.interrupt_read(g, lambda: g.at == 5, 65):
                g.play()
            self.assertEqual(g.result, STOP)
            self.assertEqual(g.keys.count('vine_claim'), 1)
            self.assertTrue(journal.for_module('vine').has_pending())

    def test_coffee_order_survives_hover_and_unknown_page(self):
        for duration in (3, 40):
            for hover in (True, False):
                with self.subTest(duration=duration, hover=hover):
                    t = self.table(None)
                    player = coffee.Player()
                    player.order, player.order_until = ('milk',), 10
                    player.entered = True
                    start = None

                    def capture():
                        nonlocal start
                        if t.inputs:
                            raise StopIteration
                        if start is None and (not hover or getattr(t.native, 'point', None)):
                            start = t.clock.now
                        t.executor._last_frame_time += 1
                        if start is not None and t.clock.now < start + duration:
                            return dim().base
                        frame = np.zeros((1080, 1920, 3), np.uint8)
                        # 提示消失后再有一小段空白，仍按断线前剩下的时间等。
                        if start is None or t.clock.now >= start + duration + .4:
                            frame[337:352, 1446:1471] = 220
                        return frame

                    def find(frame, fs, spec, threshold):
                        if frame[337, 1446, 0] == 220 and spec.name in ('sp_auto_coffee_extras', 'sp_auto_coffee_syrup'):
                            return 100, 100

                    t.task.next_frame = capture
                    with (patch.object(activities, 'monotonic', new=lambda: t.clock.now),
                          patch.object(coffee, 'monotonic', new=lambda: t.clock.now),
                          patch.object(activities, 'unique_hit', new=find),
                          patch.object(coffee, '_selections', new=lambda *a: set()),
                          self.assertRaises(StopIteration)):
                        activities.run_activity(t.task, t.native, NS(assert_valid=lambda: None),
                                                NS(assert_clear=lambda: None), 'coffee', lambda: player, ())
                    self.assertEqual(t.inputs, [('activity_extras', (1506, 277))])
                    self.assertEqual([c.args[1] for c in t.task.info_set.call_args_list].count(WAIT), 1)
