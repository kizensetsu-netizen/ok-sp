"""#147 红藤商店待核记录的跨局隔离：四条进入路径、归档范围和归档失败。

仅合成测试：run_activity、vine.Player、FrameGate、handle_shop 和 ActionJournal 均为真实实现，
记录写在临时目录。画面、时钟、点击和商品读数为替身，不含真实游戏截图或玩家记录。
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.activities import run_activity
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.journal import ActionJournal, PendingOperationError
from src.daily_flow.modules import vine, vine_progress, vine_reward, vine_roles, vine_shop, vine_skip
from tests.test_vine_redeal import AFTER, H0, SCORE_BOX, Features, Scene

ROLE_RULES, ROLE_STATUS, STAGE_RULES = vine.CAROUSEL_RULE_BOX, (1500, 972, 1840, 1016), vine.STAGE_RULE_BOX
STAGE_EFFECT, WIN_TITLE = (1464, 255, 1565, 285), (880, 175, 1048, 225)
STAGE = {'stage_title': .9, 'stage_rose': .9, 'stage_rules': .9}
SHOP = {'shop': .9, 'refresh': .9, 'next': .9, 'shop_ledger': .95}
OFFER = vine_shop.Offer('同族', (15, 3), 10, (0, 0), (894, 475), name='同心拉格')
KEPT = '有旧局内购买未核清，本局不自动补买，继续牌局'


class Interrupted(BaseException):
    """模拟进程中断：不被任何业务异常处理接住。"""


def hand(selected=()):
    marks = dict(AFTER, size=.9, play=.9, a4=.93, p4=.93, d3=.9)
    scene = Scene(H0, selected, marks)
    if selected:
        scene.base[675:705, 1101:1141] = 200
    return scene


def lit(scene, y, b, x, r):
    scene.base[y:b, x:r] = 220
    return scene


def build(name):
    """每个名字对应一种由真实 Player 识别的画面。"""
    if name == 'challenge':
        return lit(Scene(marks={'title': .9, 'challenge': .9, 'rose': .95},
                         text={ROLE_RULES: '额外获得10条秘密线索', ROLE_STATUS: '已通关2/8'}), 916, 965, 1521, 1828)
    if name == 'challenge_done':
        return lit(Scene(marks={'title': .9, 'challenge': .9, 'rose': .95},
                         text={ROLE_RULES: '额外获得10条秘密线索', ROLE_STATUS: '已通关8/8'}), 916, 965, 1521, 1828)
    if name == 'challenge_resume':
        return lit(Scene(marks={'title': .9, 'challenge': .9, 'rose': .95},
                         text={ROLE_RULES: '额外获得10条秘密线索', ROLE_STATUS: '进行中:难度II3/8'}), 916, 965, 1521, 1828)
    if name == 'challenge_afu':
        return lit(Scene(marks={'title': .9, 'challenge': .9},
                         text={ROLE_RULES: '出牌次数-1', ROLE_STATUS: '已通关0/3'}), 916, 965, 1521, 1828)
    if name == 'stage_afu':
        return lit(Scene(marks={'stage_title': .9, 'stage_rules': .9, 'stage_begin': .9},
                         text={STAGE_RULES: '出牌次数-1', STAGE_EFFECT: '房间效果'}), 974, 1006, 1594, 1617)
    if name == 'stage':
        return lit(Scene(marks=dict(STAGE, stage_begin=.9)), 974, 1006, 1594, 1617)
    if name == 'resume':
        return lit(Scene(marks=dict(STAGE, stage_resume=.9, stage_progress=.9, stage_finish=.9)),
                   974, 1006, 1702, 1725)
    if name == 'round':
        return Scene(marks={'start': .9, 'goal': .9, 'blank': .9})
    if name == 'round_win':
        return Scene(marks={'win_banner': .9, 'win_clue': .9, 'blank': .9})
    if name == 'loss':                      # 失败，三按钮：中间免费重新挑战，右侧为付费领奖
        return Scene(marks={'items': .9, 'failed': .9, 'cost': .95, 'exit': .95, 'again': .9})
    if name == 'loss_paid':                 # 失败，已领奖：右侧变为重新挑战
        return Scene(marks={'items': .9, 'failed': .9, 'exit_free': .95, 'again2': .9})
    if name in ('win', 'win_paid'):
        return Scene(marks={'items': .9, 'exit_free': .95, 'again2': .9}, text={WIN_TITLE: '竞秘成功', 'result': 'exit'})
    if name in ('skip', 'exit'):
        return Scene(marks={'items': .9}, text={WIN_TITLE: '竞秘成功', 'result': name})
    if name in ('blank', 'interrupt'):
        return Scene()
    if name == 'end':
        return Scene(marks={'notice': .95})
    raise AssertionError(name)


class Game:
    """按脚本推进的牌局：点击当前画面后进入下一画面；手牌须真实选牌并提交。

    脚本项 'blank' 显示几帧过场后自动前进；'interrupt' 在取帧时中断进程。
    shops 逐次给出每次进店时购买的结果：'ok' 成交，'unknown' 点击后没有任何回执，None 无商品。
    """

    def __init__(self, journal, script, *, shops=(), **config):
        self.journal, self.script, self.shops = journal, list(script), list(shops)
        self.config = {'领取次数': 0, '当前关为末关': False, '通关后进入下一关': False, '末关额外次数': 0,
                       '总超时（秒）': 900, vine.RETRY_OPTION: 4, vine_shop.OPTION: True, **config}
        self.now, self.at, self.reads, self.selected = 0., 0, 0, ()
        self.offer, self.outcome, self.unread = None, None, False
        self.inputs, self.infos, self.frames, self.sales = [], [], {}, []
        self.claims = []        # 付费领奖的次数；claim_once 是替身，不会出现在 inputs 里
        self.window = NS(hwnd=5)
        self.executor = NS(method=NS(hwnd_window=self.window), _last_frame_time=0,
                           feature_set=Features(lambda frame: self.frames[id(frame)][1]))
        self.native = NS(hwnd_window=self.window, target=5, size=(1920, 1080), point=None,
                         check=lambda: None, click_client=self.click)
        self.task = NS(executor=self.executor, next_frame=self.capture, config=self.config, sleep=self.sleep,
                       info_set=lambda key, value: self.infos.append((key, value)), ocr=self.ocr, vine_retry={})
        self.on_capture = None

    @property
    def screen(self):
        return self.script[self.at] if self.at < len(self.script) else 'end'

    def sleep(self, seconds):
        self.now += seconds

    def advance(self):
        self.at, self.reads, self.selected = self.at+1, 0, ()

    def capture(self):
        self.executor._last_frame_time += 1
        self.reads += 1
        if self.on_capture:
            self.on_capture(self)
        if self.screen == 'interrupt':
            raise Interrupted
        if self.screen == 'blank' and self.reads > 3:
            self.advance()
        if self.screen == 'shop' and self.reads == 1:
            self.outcome = self.shops.pop(0) if self.shops else None
            self.offer, self.unread = OFFER if self.outcome else None, False
        if self.screen == 'hand':
            scene = hand(self.selected)
        elif self.screen == 'shop':
            scene = Scene(marks=dict(SHOP, **({} if self.offer else {'shop_empty': .95})))
        else:
            scene = build(self.screen)
        frame = scene.base
        self.frames = dict(list(self.frames.items())[-3:])
        self.frames[id(frame)] = frame, scene
        return frame

    def click(self, key, point, guard):
        guard()
        self.native.point = point
        try:
            guard()
        finally:
            self.native.point = None
        self.inputs.append((self.screen, key))
        if key == 'vine_upgrade':
            self.sales.append(self.outcome)
            if self.outcome == 'ok':
                self.offer = None
            else:
                self.unread = True
        elif key in ('vine_sell', 'vine_inspect_knower'):
            self.sales.append(key)      # 这些用例都不允许出售，出现即与期望的成交不符
        elif self.screen == 'hand' and point[1] != 692:
            self.selected = (0,)
        else:
            self.advance()

    def ocr(self, frame, x=0, y=0, to_x=1, to_y=1, **kwargs):
        h, w = frame.shape[:2]
        size = round((to_x-x)*w), round((to_y-y)*h)
        return [NS(name='重新挑战')] if size == (220, 68) else []

    def text(self, frame, task, box):
        scene = self.frames[id(frame)][1]
        if box[:2] == SCORE_BOX[:2]:
            return '我方0对方8000' if scene.cards else ''
        return scene.text.get(box, '')

    def player(self):
        player = vine.Player()
        player.strategy.decide = lambda *args: ('play', (0,), '散证', 30)
        return player

    def clues(self, frame, task):
        return None if self.unread else 10 if self.offer else 7

    def claim(self, *args, **kwargs):
        self.claims.append(self.screen)
        return vine_reward.COST

    def action(self, frame, task, **kwargs):
        return self.frames[id(frame)][1].text.get('result')

    def run(self):
        with patch('src.daily_flow.activities.monotonic', new=lambda: self.now), \
                patch.object(vine, '_text', new=self.text), \
                patch.object(vine_shop, '_all_offers', new=lambda *a, **k: (self.offer,) if self.offer else ()), \
                patch.object(vine_shop, '_clues', new=self.clues), \
                patch.object(vine_skip, 'result_action', new=self.action), \
                patch.object(vine_progress, 'next_stage_ready', new=lambda *a, **k: True), \
                patch.object(vine_reward, 'claim_once', new=self.claim), \
                patch.object(vine_roles, 'next_role_arrow', new=lambda frame: (1848, 533)), \
                acquire_window_lease() as lease:
            return run_activity(self.task, self.native, lease, self.journal, 'vine', self.player, ())

    def shop_notes(self):
        return [value for key, value in self.infos if key == '红藤商店']


GAME = ['blank', 'round', 'hand', 'blank', 'round_win', 'shop']     # 一局开头到第一次进店


class NewGameCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.journal = self.open()
        self.history = self.root/'vine-shop-history'

    def open(self):
        """重新打开同一目录的记录，相当于重启助手。"""
        return ActionJournal(self.root/'daily-pending.json', self.root/'estate-pending.txt')

    def leave_record(self, effect='旧局', *, sale=False):
        shop = self.journal.vine_shop()
        action = ('shop_sell', 'vine_sell') if sale else ('shop_upgrade', 'vine_upgrade')
        token = shop.begin(ActionPlan('vine', action[0], 'shop', action[1], effect, mutating=True))
        shop.mark_uncertain(token, '红藤升级待核验')
        return shop.path.read_bytes()

    @property
    def path(self):
        return self.root/'daily-pending-vine-shop.json'

    def archived(self):
        return sorted(p.read_bytes() for p in self.history.glob('*')) if self.history.is_dir() else []

    def play(self, script, **kw):
        game = Game(self.open(), script, **kw)
        game.result = game.run()
        self.assertIn('确认提示', game.result, (game.inputs, game.infos))
        self.assertEqual(game.at, len(game.script), game.inputs)       # 打牌走完整个脚本
        if not game.config['领取次数']:
            self.assertEqual(game.claims, [])
        return game

    def assert_kept(self, game, record):
        self.assertTrue(self.path.exists(), '旧记录被移走')
        self.assertEqual(self.path.read_bytes(), record)
        self.assertEqual(self.archived(), [])
        self.assertEqual(game.sales, [])
        self.assertTrue(any(KEPT in note for note in game.shop_notes()), game.infos)

    def assert_archived(self, game, record, sales=('ok',)):
        self.assertEqual(self.archived(), [record])
        self.assertFalse(self.path.exists())
        self.assertEqual(game.sales, list(sales))


class EntryPathTests(NewGameCase):
    def test_grey_refresh_still_buys_and_enters_the_next_round(self):
        game = Game(self.journal, ['shop', 'round'], shops=['ok'])

        def ocr(frame, **kwargs):
            return [NS(name='12'), NS(name='更换')] if frame.shape[:2] == (92, 374) else []

        game.task.ocr = ocr
        with patch.dict(SHOP, refresh=.723):
            self.assertIn('确认提示', game.run())
        self.assertEqual(game.inputs, [('shop', 'vine_upgrade'), ('shop', 'activity_shop'),
                                       ('round', 'activity_round')])
        self.assertFalse(self.path.exists())

    def test_role_page_start_archives_then_shops(self):
        record = self.leave_record()
        self.assert_archived(self.play(['challenge', 'stage', *GAME], shops=['ok']), record)

    def test_sale_record_is_kept_on_resume_and_archived_on_new_game(self):
        record = self.leave_record(sale=True)
        self.assert_kept(self.play(['resume', *GAME], shops=['ok']), record)
        self.assert_archived(self.play(['stage', *GAME], shops=['ok']), record)

    def test_free_retry_after_loss_archives_then_shops(self):
        record = self.leave_record()
        game = self.play(['hand', 'loss', *GAME], shops=['ok'])
        self.assert_archived(game, record)

    def test_paid_retry_archives_then_shops(self):
        for screen in ('loss_paid', 'win_paid'):
            with self.subTest(screen):
                record = self.leave_record(screen)
                game = self.play(['hand', screen, *GAME], shops=['ok'], **{'领取次数': 2})
                self.assertIn(record, self.archived())
                self.assertFalse(self.path.exists())
                self.assertEqual(game.sales, ['ok'])
                self.assertEqual(game.claims, [screen])

    def test_last_stage_repeat_after_win_archives_then_shops(self):
        record = self.leave_record()
        game = self.play(['hand', 'win', *GAME], shops=['ok'],
                         **{'当前关为末关': True, '末关额外次数': 1})
        self.assert_archived(game, record)

    def test_next_stage_after_win_archives_then_shops(self):
        record = self.leave_record()
        game = self.play(['challenge_resume', 'resume', 'hand', 'skip', 'exit', 'challenge', 'stage', *GAME],
                         shops=['ok'], **{'通关后进入下一关': True})
        self.assert_archived(game, record)

    def test_resumed_game_keeps_record_and_keeps_playing(self):
        record = self.leave_record()
        for script in (['challenge_resume', 'resume', *GAME, *GAME], ['resume', *GAME]):
            with self.subTest(script[0]):
                self.assert_kept(self.play(script, shops=['ok', 'ok']), record)

    def test_game_entered_by_hand_keeps_record_and_says_why(self):
        # 不知道这一局是玩家新开的还是旧局：首回合、0 分手牌也不单独当作新局证据。
        record = self.leave_record()
        for script in (['round', 'hand', 'blank', 'round_win', 'shop'], ['hand', 'blank', 'round_win', 'shop'],
                       ['round_win', 'shop'], ['shop', *GAME],
                       ['challenge', *GAME]):       # 进了角色页但没点过开始竞秘
            with self.subTest(script[0]):
                game = self.play(script, shops=['ok', 'ok'])
                self.assert_kept(game, record)
                self.assertTrue(any('未确认是新局' in note for note in game.shop_notes()), game.shop_notes())


class SequenceTests(NewGameCase):
    def test_each_game_archives_only_the_previous_one(self):
        first = self.leave_record()
        game = self.play(['stage', *GAME, 'round', 'hand', 'loss', *GAME, 'round', 'hand', 'loss', *GAME],
                         shops=['unknown', 'unknown', 'ok'])
        self.assertEqual(game.sales, ['unknown', 'unknown', 'ok'])     # 每局各按本局商店判断一次，没有重放
        self.assertEqual(len(self.archived()), 3)
        self.assertIn(first, self.archived())
        self.assertFalse(self.path.exists())
        self.assertEqual(sum('已确认新局' in note for note in game.shop_notes()), 3)

    def test_uncertain_purchase_blocks_later_shops_of_the_same_game(self):
        game = self.play(['stage', *GAME, *GAME, *GAME], shops=['unknown', 'ok', 'ok'])
        self.assertEqual(game.sales, ['unknown'])
        self.assertTrue(self.path.exists())
        self.assertEqual(self.archived(), [])

    def test_interrupted_before_confirmation_keeps_record_after_restart(self):
        record = self.leave_record()
        with self.assertRaises(Interrupted):
            Game(self.open(), ['stage', 'blank', 'round', 'interrupt']).run()
        self.assertEqual(self.path.read_bytes(), record)
        self.assert_kept(self.play(['challenge_resume', 'resume', *GAME], shops=['ok']), record)
        self.assert_archived(self.play(['challenge', 'stage', *GAME], shops=['ok']), record)

    def test_one_new_hand_frame_is_not_enough(self):
        record = self.leave_record()
        game = Game(self.open(), ['stage', 'blank', 'hand'])

        def stop(g):
            if g.screen == 'hand' and g.reads == 1:     # 第二张手牌帧
                raise Interrupted
        game.on_capture = stop
        with self.assertRaises(Interrupted):
            game.run()
        self.assertEqual(self.path.read_bytes(), record)
        self.assertEqual(self.archived(), [])

    def test_resuming_after_an_unfinished_start_cancels_the_evidence(self):
        # 点过开始竞秘但没见到新手牌，又从「继续游戏」进入：不能沿用前一次点击。
        record = self.leave_record()
        self.assert_kept(self.play(['stage', 'blank', 'challenge_resume', 'resume', *GAME], shops=['ok']), record)

    def test_seeing_a_resume_page_cancels_the_evidence_without_a_click_on_it(self):
        # 点过开始竞秘后又看到旧局入口（助手点「继续X旧局」直接进局，或玩家自己点了继续）。
        # 真新局里误读一帧续局页也走这条路：只是本局不购物，下一次由助手开局照常恢复。
        def skip(game):
            if game.screen == 'resume' and game.reads == 1:
                game.advance()          # 只显示一帧，助手来不及点
        for page in ('challenge_resume', 'resume'):
            with self.subTest(page):
                record = self.path.read_bytes() if self.path.exists() else self.leave_record()
                game = Game(self.open(), ['stage', 'blank', page, *GAME], shops=['ok'])
                game.on_capture = skip
                game.run()
                self.assertNotIn(('resume', 'activity_stage'), game.inputs)
                self.assert_kept(game, record)
                self.assertTrue(any('未确认是新局' in note for note in game.shop_notes()), game.shop_notes())
        game = Game(self.open(), ['stage', 'blank', 'resume', *GAME, 'round', 'hand', 'loss', *GAME],
                    shops=['ok', 'ok'])
        game.on_capture = skip
        game.run()
        self.assert_archived(game, record)

    def test_one_begin_frame_without_a_click_is_not_evidence(self):
        record = self.leave_record()
        game = Game(self.open(), ['stage', *GAME], shops=['ok'])
        game.on_capture = lambda g: g.advance() if g.screen == 'stage' and g.reads == 2 else None
        game.run()
        self.assertEqual(game.inputs[0][0], 'round')
        self.assert_kept(game, record)

    def test_record_gone_before_confirmation_leaves_no_stale_reason(self):
        self.leave_record()
        game = Game(self.open(), ['stage', *GAME, *GAME], shops=['unknown', 'ok'])

        def vanish(g):
            if g.at == 2 and self.path.exists():
                self.path.unlink()
        game.on_capture = vanish
        game.run()
        self.assertEqual(game.sales, ['unknown'])
        self.assertTrue(any(KEPT in note and '记录来自本局' in note for note in game.shop_notes()), game.shop_notes())

    def test_role_switch_alone_is_not_enough_but_its_new_game_is(self):
        record = self.leave_record()
        with self.assertRaises(Interrupted):
            Game(self.open(), ['challenge_afu', 'stage_afu', 'interrupt']).run()
        self.assertEqual(self.path.read_bytes(), record)
        options = {'通关后进入下一关': True, vine_roles.AUTO_ROLE_OPTION: True}
        with self.assertRaises(Interrupted):
            Game(self.open(), ['challenge_done', 'challenge_afu', 'interrupt'], **options).run()
        self.assertEqual(self.path.read_bytes(), record)
        game = self.play(['challenge_done', 'challenge_afu', 'stage_afu', *GAME], shops=['ok'], **options)
        self.assertIn(('challenge_done', 'vine_next_role'), game.inputs)
        self.assert_archived(game, record)


class ArchiveScopeTests(NewGameCase):
    def coffee(self):
        coffee = self.journal.coffee_reward()
        coffee.begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程', mutating=True))
        return coffee.path, coffee.path.read_bytes()

    def test_coffee_record_is_untouched(self):
        path, before = self.coffee()
        record = self.leave_record()
        self.assert_archived(self.play(['stage', *GAME], shops=['ok']), record)
        self.assertEqual(path.read_bytes(), before)

    def test_global_records_stop_the_run_and_nothing_is_archived(self):
        for module, action in (('vine', 'vine_reward'), ('training', 'training_reward')):
            with self.subTest(module):
                record = self.path.read_bytes() if self.path.exists() else self.leave_record()
                token = self.journal.begin(ActionPlan(module, action, 'result', 'claim', '领奖', mutating=True))
                before = self.journal.path.read_bytes()
                game = Game(self.open(), ['stage', *GAME])
                with self.assertRaises(PendingOperationError):
                    game.run()
                self.assertEqual(game.inputs, [])
                self.assertEqual(self.journal.path.read_bytes(), before)
                self.assertEqual(self.path.read_bytes(), record)
                self.assertEqual(self.archived(), [])
                self.journal.confirm(token, '测试清理')

    def test_foreign_or_damaged_content_at_the_shop_path_is_kept(self):
        for data in (b'{broken', b'['*200000, json.dumps({'module_id': 'coffee'}).encode()):
            with self.subTest(data[:20]):
                self.path.write_bytes(data)
                game = Game(self.open(), ['stage', *GAME], shops=['ok'])
                with self.assertRaises(PendingOperationError):
                    game.run()
                self.assertEqual((game.inputs, self.archived(), self.path.read_bytes()), ([], [], data))

    def test_record_replaced_after_the_new_game_click_is_kept(self):
        self.leave_record()
        other = json.loads(self.path.read_bytes())
        other['token'] = 'vine:shop_upgrade:42'
        other = json.dumps(other).encode()

        def replace(game):
            if game.screen == 'round':
                self.path.write_bytes(other)
        game = Game(self.open(), ['stage', *GAME], shops=['ok'])
        game.on_capture = replace
        game.run()
        self.assert_kept(game, other)
        self.assertTrue(any('未能留档' in note for note in game.shop_notes()), game.shop_notes())

    def test_archive_failure_keeps_record_says_why_and_next_game_recovers(self):
        record = self.leave_record()
        self.history.write_text('占用')      # 留档目录建不出来
        game = self.play(['stage', *GAME, 'round', 'hand', 'blank', 'round_win', 'shop'], shops=['ok', 'ok'])
        self.assertEqual(self.path.read_bytes(), record)
        self.assertEqual(game.sales, [])
        notes = game.shop_notes()
        self.assertEqual(sum('未能留档' in note and KEPT not in note for note in notes), 1, notes)
        self.assertTrue(any(KEPT in note and '未能留档' in note for note in notes), notes)
        self.history.unlink()
        self.assert_archived(self.play(['stage', *GAME], shops=['ok']), record)


class ArchiveInterfaceTests(NewGameCase):
    def test_archives_exactly_once_and_only_the_named_record(self):
        record = self.leave_record()
        shop = self.journal.vine_shop()
        name = shop.vine_shop_record_id()
        self.assertFalse(shop.archive_vine_shop_after_new_game('0'*64))
        self.assertTrue(shop.archive_problem)
        self.assertEqual(self.path.read_bytes(), record)
        self.assertTrue(shop.archive_vine_shop_after_new_game(name))
        self.assertEqual(shop.archive_problem, '')
        self.assertFalse(shop.archive_vine_shop_after_new_game(name))
        self.assertEqual(shop.archive_problem, '')
        self.assertEqual(self.archived(), [record])

    def test_record_swapped_between_check_and_move_goes_back(self):
        for links in (True, False):
            with self.subTest(links=links):
                self.path.unlink(missing_ok=True)
                self.leave_record()
                shop = self.journal.vine_shop()
                name, other, real = shop.vine_shop_record_id(), b'{"other": 1}', Path.rename

                def swapped(path, target):
                    if path == self.path:
                        self.path.write_bytes(other)
                    return real(path, target)
                link = os.link if links else Mock(side_effect=OSError('不支持硬链接'))
                with patch.object(Path, 'rename', new=swapped), patch('os.link', new=link):
                    self.assertFalse(shop.archive_vine_shop_after_new_game(name))
                self.assertIn('替换', shop.archive_problem)
                self.assertEqual(self.path.read_bytes(), other)
                self.assertEqual(self.archived(), [])

    def swap_during_archive(self, *, readable=True, creatable=True, race=None):
        """移出时记录被换成 OTHER，硬链接不可用；race 在写回原位的前一刻另写一份更新的记录。"""
        rename, opened, read = Path.rename, Path.open, Path.read_bytes

        def before_return():
            if race is not None:
                with open(self.path, 'wb') as handle:
                    handle.write(race)

        def renamed(path, target):
            if path == self.path:
                path.write_bytes(self.OTHER)
            else:
                before_return()
            return rename(path, target)

        def open_new(path, mode='r', *args, **kwargs):
            if path == self.path and mode == 'xb':
                before_return()
                if not creatable:
                    raise PermissionError('占用')
            return opened(path, mode, *args, **kwargs)

        def read_bytes(path):
            if not readable and path.parent == self.history:
                raise PermissionError('占用')
            return read(path)
        stack = ExitStack()
        for name, new in (('rename', renamed), ('open', open_new), ('read_bytes', read_bytes)):
            stack.enter_context(patch.object(Path, name, new=new))
        stack.enter_context(patch('os.link', side_effect=OSError('不支持硬链接')))
        return stack

    OTHER = b'{"other": 1}'

    def test_swapped_record_blocks_all_if_damaged_after_restart(self):
        for readable in (True, False):
            with self.subTest(readable=readable):
                self.path.unlink(missing_ok=True)
                original = self.leave_record()
                shop = self.journal.vine_shop()
                # 硬链接、改名都用不了时独占重建；移走的内容读不出就用核对过的原内容。
                rename = Path.rename

                def stuck(path, target):
                    if path != self.path:
                        raise PermissionError('占用')
                    path.write_bytes(self.OTHER)
                    return rename(path, target)
                with self.swap_during_archive(readable=readable), patch.object(Path, 'rename', new=stuck):
                    self.assertFalse(shop.archive_vine_shop_after_new_game(shop.vine_shop_record_id()))
                self.assertTrue(shop.archive_problem)
                self.assertTrue(self.path.exists(), '重启后不再阻止')
                self.assertEqual(self.path.read_bytes(), self.OTHER if readable else original)
                self.assertEqual(self.archived(), [] if readable else [self.OTHER])       # 读不出的那份留着
                restarted = self.open()
                self.assertEqual(restarted.has_pending(), readable)
                self.assertEqual(restarted.coffee_reward().has_pending(), readable)
                self.assertTrue(restarted.vine_shop().has_pending())
                if readable:  # 放回的是无法识别的替换内容
                    with self.assertRaises(PendingOperationError):
                        self.play(['resume', *GAME], shops=['ok'])
                    continue
                game = self.play(['resume', *GAME], shops=['ok'])
                self.assertEqual(game.sales, [])

    def test_putting_back_never_overwrites_a_newer_record(self):
        newer = b'{"newer": 1}'

        def linked(*args):
            with open(self.path, 'wb') as handle:
                handle.write(newer)
            raise OSError('不支持硬链接')
        for early in (False, True):         # 更新的记录在写回前一刻出现，或在尝试硬链接时就已出现
            with self.subTest(early=early):
                self.path.unlink(missing_ok=True)
                self.leave_record()
                shop = self.journal.vine_shop()
                with self.swap_during_archive(race=None if early else newer):
                    with patch('os.link', side_effect=linked if early else OSError('不支持硬链接')):
                        self.assertFalse(shop.archive_vine_shop_after_new_game(shop.vine_shop_record_id()))
                self.assertEqual(self.path.read_bytes(), newer)
                self.assertIn(self.OTHER, self.archived())

    def test_record_that_cannot_be_recreated_still_blocks_this_game(self):
        self.leave_record()
        game = Game(self.open(), ['stage', *GAME], shops=['ok'])
        with self.swap_during_archive(creatable=False):
            game.run()
        self.assertEqual(game.sales, [])
        self.assertTrue(any(KEPT in note and '未能留档' in note for note in game.shop_notes()), game.shop_notes())

    def test_expected_record_is_required(self):
        record = self.leave_record()
        shop = self.journal.vine_shop()
        with self.assertRaises(TypeError):
            shop.archive_vine_shop_after_new_game()
        self.assertFalse(shop.archive_vine_shop_after_new_game(None))
        self.assertTrue(shop.archive_problem)
        self.assertEqual(self.path.read_bytes(), record)

    def test_global_and_coffee_scopes_cannot_archive(self):
        record = self.leave_record()
        for journal in (self.journal, self.journal.coffee_reward()):
            journal.path.write_bytes(record)     # 内容相同但不在商店作用域，也不能由这里移走
            self.assertIsNone(journal.vine_shop_record_id())
            self.assertFalse(journal.archive_vine_shop_after_new_game(hashlib.sha256(record).hexdigest()))
            self.assertEqual(journal.path.read_bytes(), record)
        self.assertEqual(self.path.read_bytes(), record)
        self.assertEqual(self.archived(), [])


if __name__ == '__main__':
    unittest.main()
