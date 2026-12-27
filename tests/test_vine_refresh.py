"""桌边服务更换商品。只用合成画面和临时记录，不发送真实输入。"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow import stop_outcome
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import vine_plan, vine_sale, vine_shop as shop, vine_shop_goods as goods
from src.daily_flow.window_retry import WindowTemporarilyBlocked


class RefreshTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = ActionJournal(Path(folder.name)/'pending.json')
        self.journal = self.root.vine_shop()
        self.strategy = vine_plan.Strategy()
        self.strategy.policy = vine_plan.CLASSIC_POLICY
        self.strategy.role = 1
        self.strategy.round = '13/14'
        self.task = NS(config={shop.OPTION: True, '自动更换商品': True}, sleep=lambda s: None, info_set=lambda *a: None)
        self.lease = NS(assert_valid=lambda: None)
        self.native = NS(point=None, click_client=self.click, center_cursor=self.center)
        self.moves = []
        self.sent = []
        self.verified = []
        self.before = lambda: None
        self.after = self.change
        self.balance = 30
        self.price = '4'
        self.button = '更换'
        self.names = ['甲甲', '乙乙', '', '丁丁']
        self.missing = set()
        self.dialog = ''
        self.frame = np.zeros((1080, 1920, 3), np.uint8)
        icon = np.zeros((47, 41, 3), np.uint8)
        icon[5:36, 6:30] = (22, 26, 105)
        icon[14:22, 14:23] = (126, 188, 190)
        self.frame[947:986, 582:616] = cv2.resize(icon, (34, 39), interpolation=cv2.INTER_AREA)
        self.enterContext(patch.object(shop, 'template_image', new=lambda *a: icon))
        self.enterContext(patch.object(shop, '_read', new=self.words))
        self.enterContext(patch.object(shop, '_extra_offers', new=self.offers))
        self.enterContext(patch.object(shop, 'lettering_confirmed', new=lambda *a: False))
        self.enterContext(patch.object(goods, 'lettering_confirmed', new=lambda *a: False))

    def hit(self, key, x, y, *args, **kwargs):
        if key in self.missing:
            return None
        if key == 'vine_notice':
            return (960, 410) if self.dialog == '提示' else None
        if key == 'vine_refresh':
            return 747, 968
        if key in ('vine_shop', 'vine_shop_ledger', 'vine_next'):
            return 1209, 968
        for name, (dx, dy) in zip(self.names, goods.SLOTS):
            if key == 'vine_shop_empty' and (x, y) == (592+dx, 300+dy) and not name:
                return 692+dx, 401+dy
            if key == 'vine_shop_buy' and (x, y) == (851+dx, 450+dy) and name:
                return 894+dx, 475+dy

    def words(self, frame, task, x, y, r, b):
        if x == 331:
            return (str(self.balance),)
        if (x, r) == (615, 802):
            return (self.button, self.price) if self.sent else (self.price, self.button)
        for name, (dx, dy) in zip(self.names, goods.SLOTS):
            if (x, y) == (590+dx, 286+dy):
                return (name,)
        return (self.dialog,)

    def offers(self, frame, task, hit, clues, **kwargs):
        if self.names[0] == '二进之冠':
            return [shop.Offer('二进之冠', (0, 0), clues, (0, 0), (894, 475), 4, 'white', '二进之冠', 0, capacity=5)]
        if self.names[0] == '琥珀拉格':
            return [shop.Offer('成对', (15, 2), clues, (0, 0), (894, 475),
                               name='琥珀拉格', description='提升成对等级,+15传闻+2可信度')]
        return []

    def click(self, key, point, guard):
        self.native.point = None
        guard()
        self.native.point = point
        self.before()
        guard()
        self.assertTrue(self.journal.has_pending())
        self.sent.append((key, point))
        self.after()

    def change(self):
        self.balance -= int(self.price)
        self.price = '5'
        self.names[2] = '丙丙' if not self.names[2] else '戊戊'

    def center(self, units, guard):
        guard()
        self.moves.append((self.native.point, units))
        self.native.point = None

    def shop(self):
        return shop.handle_shop(self.task, self.native, self.lease, self.journal,
                                lambda: (self.frame, self.hit), lambda: None, strategy=self.strategy,
                                on_verified=lambda: self.verified.append(self.balance))

    def test_reads_each_price_twice_and_limits_each_shop(self):
        self.shop()
        self.assertEqual(self.sent, [('vine_refresh', (747, 968))]*2)
        self.assertEqual(self.verified, [26, 21])
        self.assertEqual(self.strategy.money, 21)
        self.assertFalse(self.journal.has_pending())

    def test_grey_refresh_after_payment_still_verifies_and_buys(self):
        self.balance = 8
        self.task.ocr = lambda **kw: [NS(name='更换'), NS(name='5|')]

        def act():
            if len(self.sent) == 1:
                self.change()
                self.names[0] = '琥珀拉格'
                # 悬停亮起，移开后灰色按钮仍然不够清楚。
                self.missing.add('vine_refresh')
            else:
                self.balance -= 3
                self.names[0] = ''

        self.after = act
        self.shop()
        self.assertEqual(self.sent, [('vine_refresh', (747, 968)), ('vine_upgrade', (894, 475))])
        self.assertEqual(self.moves, [((747, 968), 0), ((894, 475), 0)])
        self.assertEqual(self.verified, [4, 1])
        self.assertFalse(self.journal.has_pending())

    def test_move_uses_the_window_guard_and_keeps_the_pending_record(self):
        def stop():
            raise RuntimeError('已失焦')

        def lose_focus(units, guard):
            self.lease.assert_valid = stop
            self.center(units, guard)

        self.native.center_cursor = lose_focus
        with self.assertRaisesRegex(RuntimeError, '已失焦'):
            self.shop()
        self.assertFalse(self.moves)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.journal.has_pending())

    def test_blocked_move_verifies_grey_button_with_pointer_still_on_it(self):
        self.balance = 8
        self.task.ocr = lambda **kw: [NS(name='5'), NS(name='更换')]

        def blocked(units, guard):
            guard()
            self.missing.add('vine_refresh')
            raise WindowTemporarilyBlocked

        self.native.center_cursor = blocked
        self.shop()
        self.assertIn('vine_refresh', self.missing)
        self.assertEqual(self.native.point, (747, 968))
        self.assertEqual(self.verified, [4])
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.journal.has_pending())

    def test_text_alone_never_supplies_a_refresh_target(self):
        self.missing.add('vine_refresh')
        self.task.ocr = lambda **kw: [NS(name='4'), NS(name='更换')]
        self.assertTrue(shop._shop(self.frame, self.hit, self.task))
        self.shop()
        self.assertFalse(self.sent)

    def test_matched_grey_button_is_not_offered_even_if_strategy_would_pay(self):
        self.balance, self.price = 4, '5'
        self.strategy.should_refresh = lambda *args: True
        self.assertIsNone(shop._refresh_view(self.frame, self.task, self.hit))
        self.shop()
        self.assertFalse(self.sent)
        self.assertFalse(self.moves)
        self.assertFalse(self.journal.has_pending())

    def test_refresh_off_still_buys_cards_and_upgrades(self):
        self.task.config['自动更换商品'] = False
        self.enterContext(patch.object(shop, '_full_notice', new=lambda *a: False))
        self.enterContext(patch.object(shop, '_owned_count', new=lambda *a: 1))

        def buy():
            self.balance -= 4 if self.names[0] == '二进之冠' else 3
            self.names[0] = ''

        self.after = buy
        for name in ('二进之冠', '琥珀拉格'):
            self.names[0] = name
            self.shop()
        self.assertEqual(self.sent, [('vine_upgrade', (894, 475))]*2)
        self.assertEqual(self.verified, [26, 23])
        self.assertEqual(self.strategy.knowers[0]['name'], '二进之冠')

    def test_refresh_off_respects_sale_switch(self):
        self.task.config['自动更换商品'] = False
        self.strategy.policy = vine_plan.ES_POLICY
        wanted = shop.Offer('二进之冠', (0, 0), 30, (0, 0), (894, 475), 4, 'white', '二进之冠', 5, capacity=5)
        with patch.object(self.strategy, 'sell_pair', return_value=(wanted, 0, 2)), \
                patch.object(vine_sale, 'execute_sale', return_value=None) as sale:
            self.task.config[vine_sale.SALE_OPTION] = False
            self.shop()
            sale.assert_not_called()
            self.task.config[vine_sale.SALE_OPTION] = True
            self.shop()
            sale.assert_called_once()
        self.assertFalse(self.sent)

    def test_shop_off_blocks_purchases_and_refresh(self):
        self.task.config[shop.OPTION] = False
        for enabled in (False, True):
            self.task.config['自动更换商品'] = enabled
            for name in ('琥珀拉格', '甲甲'):
                self.names[0] = name
                self.shop()
        self.assertFalse(self.sent)

    def test_turning_refresh_off_while_hovering_cancels_click(self):
        self.before = lambda: self.task.config.update(自动更换商品=False)
        self.shop()
        self.assertFalse(self.sent)
        self.assertFalse(self.journal.has_pending())

    def test_buy_after_change_uses_new_balance_and_single_receipt(self):
        self.balance = 7
        def act():
            if len(self.sent) == 1:
                self.change()
                self.names[0] = '琥珀拉格'
            else:
                self.balance -= 3
                self.names[0] = ''
        self.after = act
        self.shop()
        self.assertEqual(self.sent, [('vine_refresh', (747, 968)), ('vine_upgrade', (894, 475))])
        self.assertEqual(self.verified, [3, 0])
        self.assertEqual(self.strategy.money, 0)

    def test_missed_upgrades_accumulate_across_refresh(self):
        self.balance = 10
        self.names[0] = '琥珀拉格'

        def act():
            if self.sent[-1][0] == 'vine_refresh':
                self.change()
                self.names[0] = '琥珀拉格'
            else:
                self.balance -= 3
                self.names[0] = ''

        self.after = act
        self.assertEqual(self.shop(), {'成对': (60, 6)})
        self.assertEqual(self.strategy.latest_levels, {'成对': (60, 6)})
        self.assertEqual(self.verified, [7, 3, 0])

    def test_only_verified_clues_button_and_complete_shelf(self):
        for field, values in [('balance', [6, None]), ('price', ['3', '5', '14', '40', '4枚', '']),
                              ('button', ['确认', '']), ('dialog', ['提示']),
                              ('missing', [{k} for k in ('vine_shop', 'vine_next', 'vine_shop_ledger',
                                                        'vine_refresh', 'vine_shop_buy', 'vine_shop_empty')])]:
            old = getattr(self, field)
            for value in values:
                with self.subTest(field=field, value=value):
                    setattr(self, field, value)
                    self.shop()
                    self.assertFalse(self.sent)
            setattr(self, field, old)
        self.frame.fill(0)
        self.shop()
        self.assertFalse(self.sent)
        self.assertFalse(self.journal.has_pending())

    def test_price_line_shown_while_hovering_is_not_a_new_price(self):
        self.before = lambda: setattr(self, 'price', '4|')

        def after():
            self.price = '4'
            self.change()
        self.after = after
        self.shop()
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.journal.has_pending())

    def test_one_unreadable_name_does_not_hide_a_finished_change(self):
        def after():
            self.change()
            self.names[1] = '?'
        self.after = after
        self.shop()
        self.assertEqual(len(self.sent), 2)  # 两次都核对成功
        self.assertFalse(self.journal.has_pending())

    def test_no_readable_new_name_stays_unknown(self):
        def after():
            self.change()
            self.names = ['?']*4
        self.after = after
        with self.assertRaises(RuntimeError):
            self.shop()
        self.assertTrue(self.journal.has_pending())

    def test_confirmation_over_shop_stops_before_hover(self):
        for self.dialog in ('是否确认', '出售'):
            with self.subTest(dialog=self.dialog), self.assertRaisesRegex(RuntimeError, '出现额外确认提示'):
                self.shop()
        self.assertFalse(self.sent)
        self.assertFalse(self.journal.has_pending())

    def test_original_policy_skips_refresh_checks(self):
        self.strategy.policy = vine_plan.LOCAL_POLICY
        with patch.object(shop, '_refresh_view') as view:
            self.shop()
            view.assert_not_called()

    def test_restart_from_round_win_needs_a_complete_hand_before_refresh(self):
        self.strategy.role = None
        self.strategy.round = '2/14'
        self.strategy.round_shape = (8, 3, 2)
        self.shop()
        self.assertFalse(self.sent)
        self.strategy.decide('aB kB 9B 6B 2B jR 4Y 3Y'.split(), 3, 4, 225, {})
        self.shop()
        self.assertEqual(self.verified, [26, 21])
        self.assertIsNone(self.strategy.role)

    def test_no_click_without_a_record(self):
        with patch.object(self.journal, 'begin', return_value=''), self.assertRaisesRegex(RuntimeError, '无法记录更换商品'):
            self.shop()
        self.assertFalse(self.sent)
        self.assertFalse(self.verified)

    def test_before_click_rechecks_shop_price_balance_stock_and_switch(self):
        for field, value in [('balance', 31), ('price', '5'), ('dialog', '提示'), ('names', ['甲甲']*4),
                             ('button', '购买'), ('missing', {'vine_shop'})]:
            old = getattr(self, field)
            self.before = lambda: setattr(self, field, value)
            with self.subTest(field=field):
                self.shop()  # 没有点，这家店不再更换，接着打牌
                self.assertFalse(self.sent)
                self.assertFalse(self.journal.has_pending())
            setattr(self, field, old)
        self.before = self.task.config.clear
        with self.assertRaises(RuntimeError):
            self.shop()
        self.assertFalse(self.sent)
        self.assertFalse(self.journal.has_pending())

    def test_unknown_result_keeps_record_and_never_retries(self):
        def change_price_only():
            self.balance -= 4
            self.price = '5'
        self.after = change_price_only
        run = stop_outcome.Run.begin(self.root)
        try:
            self.shop()
        except RuntimeError as error:
            result = stop_outcome.vine_result('红藤秘弈', error, {}, run)
            self.assertEqual(result.step, '局内商店')
            self.assertIn('更换商品', result.headline())
        else:
            self.fail('货架未变，不能确认')
        self.assertTrue(self.journal.has_pending())
        self.assertIn('shop_refresh', self.journal.path.read_text(encoding='utf8'))
        with self.assertRaises(RuntimeError):
            self.shop()
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.verified)
        self.assertTrue(self.journal.archive_vine_shop_after_new_game(self.journal.vine_shop_record_id()))

    def test_wrong_debit_or_popup_stops_before_another_press(self):
        for field, value in [('balance', 25), ('balance', 30), ('dialog', '提示'), ('dialog', '确定'),
                             ('missing', {'vine_next'}), ('names', ['乙乙', '甲甲', '', '丁丁'])]:
            def act():
                self.change()
                setattr(self, field, value)
            self.after = act
            with self.subTest(field=field, value=value), self.assertRaises(RuntimeError):
                self.shop()
            self.assertEqual(len(self.sent), 1)
            self.assertFalse(self.verified)
            self.assertTrue(self.journal.archive_vine_shop_after_new_game(self.journal.vine_shop_record_id()))
            self.sent.clear()
            self.balance, self.price, self.dialog, self.missing = 30, '4', '', set()
            self.names[2] = ''

    def test_second_price_out_of_range_stops_with_first_receipt(self):
        def act():
            self.change()
            self.price = '6'
        self.after = act
        self.shop()
        self.assertEqual(self.verified, [26])
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.journal.has_pending())

    def test_only_one_changed_frame_or_a_disappearing_item_is_not_enough(self):
        polls = 0
        def act():
            self.change()
            self.names[0] = ''
        self.after = act
        def wait(seconds):
            nonlocal polls
            if self.sent:
                polls += 1
            if polls >= 2:
                self.names[2] = ''
        self.task.sleep = wait
        with self.assertRaisesRegex(RuntimeError, '未确认新商品'):
            self.shop()
        self.assertTrue(self.journal.has_pending())
        self.assertFalse(self.verified)

    def test_sale_is_considered_on_new_shelf_only_with_permission(self):
        self.strategy.policy = vine_plan.ES_POLICY
        self.task.config[vine_sale.SALE_OPTION] = True
        wanted = shop.Offer('二进之冠', (0, 0), 26, (0, 0), (894, 475), 4, 'white', '二进之冠', 5, capacity=5)
        def sell(offers):
            if self.sent:
                return wanted, 0, 2
        actions = []
        def cancel(*args, **kwargs):
            self.missing.add('vine_refresh')
            self.task.ocr = lambda **kw: [NS(name='5'), NS(name='更换')]
            self.assertTrue(kwargs['shop'](self.frame, self.hit))
            actions.append(kwargs['offer'])
        with patch.object(self.strategy, 'sell_pair', new=sell), patch.object(vine_sale, 'execute_sale', new=cancel):
            self.shop()
            self.assertEqual(actions, [wanted])
            self.assertEqual(len(self.sent), 1)
            self.task.config[vine_sale.SALE_OPTION] = False
            self.balance, self.price = 7, '4'
            self.shop()
            self.assertEqual(actions, [wanted])

    def test_stale_balance_after_a_verified_change_blocks_next_press(self):
        def progress():
            self.verified.append(self.balance)
            self.balance += 1
        shop.handle_shop(self.task, self.native, self.lease, self.journal,
                         lambda: (self.frame, self.hit), lambda: None, strategy=self.strategy,
                         on_verified=progress)
        self.assertEqual(self.verified, [26])
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.journal.has_pending())


class ShopPlanTests(unittest.TestCase):
    def setUp(self):
        self.plan = vine_plan.Strategy()
        self.plan.policy = vine_plan.CLASSIC_POLICY
        self.plan.role = 1
        self.plan.round = '1/14'

    def test_keep_interest_early_and_at_least_one_upgrade_on_last_visit(self):
        for rnd, keep in [(1, 20), (10, 20), (11, 15), (12, 9), (13, 3)]:
            self.plan.round = f'{rnd}/14'
            for cost, count in [(4, 0), (4, 1), (5, 1)]:
                with self.subTest(rnd=rnd, cost=cost):
                    self.assertTrue(self.plan.should_refresh(keep+cost, cost, count))
                    self.assertFalse(self.plan.should_refresh(keep+cost-1, cost, count))
        for price, count in [(4, 2), (3, 0), (5, 0), (6, 1)]:
            self.assertFalse(self.plan.should_refresh(60, price, count))

    def test_requires_14_rounds_and_a_supported_policy(self):
        for policy in (vine_plan.CLASSIC_POLICY, vine_plan.ES_POLICY):
            self.plan.policy = policy
            self.assertTrue(self.plan.should_refresh(24, 4, 0))
            for rnd in (None, '1/8', '14/14', '0/14', 'x/14'):
                self.plan.round = rnd
                self.assertFalse(self.plan.should_refresh(50, 4, 0))
            self.plan.round = '1/14'
        self.plan.role = None
        self.assertFalse(self.plan.should_refresh(50, 4, 0))
        self.plan.round_shape = (8, 4, 3)
        self.plan.role = 1
        self.plan.policy = vine_plan.LOCAL_POLICY
        self.assertFalse(self.plan.should_refresh(50, 4, 0))

    def test_other_opponents_change_goods_once_interest_is_kept(self):
        """钱够吃满四档利息后，多出来的拿去换货；边沁没有利息，留够一瓶拉格就换。"""
        for role, total, least in ((2, 8, 24), (3, 14, 24), (5, 10, 24), (6, 16, 24), (4, 12, 7)):
            for policy in (vine_plan.CLASSIC_POLICY, vine_plan.ES_POLICY):
                self.plan.role, self.plan.policy = role, policy
                with self.subTest(role=role, policy=policy):
                    self.plan.round = f'1/{total}'
                    self.assertTrue(self.plan.should_refresh(least, 4, 0))
                    self.assertFalse(self.plan.should_refresh(least-1, 4, 0))
                    self.assertFalse(self.plan.should_refresh(least+1, 6, 2))
                    self.plan.round = f'{total}/{total}'
                    self.assertFalse(self.plan.should_refresh(50, 4, 0))

            self.plan.round, self.plan.policy = f'1/{total}', vine_plan.LOCAL_POLICY
            self.assertFalse(self.plan.should_refresh(50, 4, 0))

    def test_focus_before_last_shop_and_keep_old_policy_outside(self):
        other = shop.Offer('四家族', (40, 4), 20, (0, 222), (894, 697),
                           name='四彩拉格', description='提升四家族等级,+40传闻+4可信度')
        pair = replace(other, name='琥珀拉格', kind='成对', delta=(15, 2), description='提升成对等级,+15传闻+2可信度')
        flush = replace(other, name='同心拉格', kind='同族', delta=(15, 3), description='提升同族等级,+15传闻+3可信度')
        self.assertIsNone(self.plan.prefer([other]))
        for good in (pair, flush):
            self.assertEqual(self.plan.prefer([other, good]), good)
        self.plan.round = '13/14'
        last = replace(other, clues=3)
        self.assertEqual(self.plan.prefer([last]), last)
        self.plan.round = '1/8'
        self.assertEqual(self.plan.prefer([other]), other)
        self.assertIsNone(self.plan.prefer([last]))

    def test_knower_for_unscored_cards_needs_matching_text_and_free_slot(self):
        offer = shop.Offer('弃子之冠', (0, 0), 20, (540, 0), (1434, 475), 3, 'white', '弃子之冠', 0,
                           description='计分时,每有1张不计分的传闻+20传闻宿命:无法卖出或摧毁', capacity=5)
        self.assertIsNone(self.plan.prefer([replace(offer, description='普通+20传闻')]))
        self.assertIsNone(self.plan.prefer([replace(offer, description='每有2张不计分的传闻+20传闻')]))
        self.assertIsNone(self.plan.prefer([replace(offer, owned=5)]))
        self.assertEqual(self.plan.prefer([offer]), offer)
        self.plan.bought(offer)
        self.assertTrue(self.plan.knowers[0]['fated'])
        self.assertIsNone(self.plan.prefer([replace(offer, owned=1)]))
        self.plan.knowers = [dict(id='radiate', name='辐射')]
        self.assertIsNone(self.plan.prefer([replace(offer, owned=1)]))

    def test_swap_requires_a_card_that_can_be_recorded_after_purchase(self):
        self.plan.policy = vine_plan.ES_POLICY
        self.plan.round_shape = (8, 4, 3)
        self.plan.knowers = [dict(id='named', name='长风之冠', description='羽毛花色传闻计分时+3可信度',
                                  paid=5, fated=False)]
        offer = shop.Offer('二进之冠', (0, 0), 20, (0, 0), (894, 475), 4, 'white', '二进之冠', 1, capacity=1)
        with patch.object(vine_plan.es_value.ValueShop, 'choose', return_value=('swap', 0, 0)) as choose:
            self.assertIsNone(self.plan.sell_pair([replace(offer, name='互斥集')]))
            choose.assert_not_called()
            self.assertIsNone(self.plan.sell_pair([replace(offer, name='弃子之冠')]))
            self.assertEqual(self.plan.sell_pair([offer]), (offer, 0, 2))
            self.plan.role = None
            self.assertTrue(self.plan.should_refresh(24, 4, 0))
            self.assertIsNone(self.plan.sell_pair([offer]))
