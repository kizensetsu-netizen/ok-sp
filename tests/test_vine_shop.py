"""桌边服务交易测试。只用模拟点击和独立临时记录。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules.vine_plan import Strategy
from src.daily_flow.vine_engine import es_value


class VineShopTest(unittest.TestCase):
    def setUp(self):
        from src.daily_flow.modules import vine_shop
        self.shop = vine_shop
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.journal = ActionJournal(Path(root.name)/'action.json', Path(root.name)/'estate.txt').vine_shop()
        self.task = SimpleNamespace(config={vine_shop.OPTION: True}, sleep=Mock(),
                                    ocr=Mock(return_value=[]), info_set=Mock())
        self.native = Mock()
        self.lease = SimpleNamespace(assert_valid=Mock())
        self.frame = SimpleNamespace(shape=(1080,1920,3))
        self.marks = {'vine_shop','vine_refresh','vine_next','vine_shop_ledger'}
        self.balance = 30
        self.price = ('3','购买')
        self.label = ('同心拉格','提升同族等级,+15传闻+3可信度')
        self.refusal = ''
        self.static_refusal = ''
        self.enterContext(patch.object(vine_shop, '_read', side_effect=self.ocr))
        self.extra_offers = self.enterContext(patch.object(vine_shop, '_extra_offers', return_value=()))
        self.owned_count = self.enterContext(patch.object(vine_shop, '_owned_count', return_value=None))
        self.full_notice = self.enterContext(patch.object(vine_shop, '_full_notice', return_value=False))

    def ocr(self, frame, task, x, y, r, b):
        if x == 331:
            return (str(self.balance),)
        if x == 821:
            return self.price
        if x == 589:
            return self.label
        return self.banner

    def hit(self, name, x, y, r, b, threshold=.9):
        if name == 'vine_notice':
            return (960,410) if self.phase == 'notice' else None
        if self.phase == 'banner':
            return None
        if name in self.marks:
            return (1,1)
        if self.phase == 'empty':
            return (x+100,623) if name=='vine_shop_empty' and (x,y) in ((592,522),(1132,522)) else None
        return {('vine_shop_flush',582,492):(740,542), ('vine_shop_cost3',786,672):(823,697),
                ('vine_shop_buy',851,672):(894,697)}.get((name,x,y))

    def run_shop(self, *events, **kwargs):
        stream = iter(events)
        def read():
            self.phase, value = next(stream, ('empty', 27))
            self.task.ocr.return_value = ([SimpleNamespace(name=self.refusal)]
                                          if self.phase in ('notice','toast') else [])
            if self.static_refusal:
                self.task.ocr.return_value.append(SimpleNamespace(name=self.static_refusal))
            if self.phase=='banner':
                self.banner = value
            else:
                self.balance = value
            return self.frame, self.hit
        return self.shop.handle_shop(self.task,self.native,self.lease,self.journal,read,lambda:None, **kwargs)

    def test_incomplete_banner_adds_one_upgrade_to_known_values(self):
        for banner in ((), ('同族4级','95','15'), ('同族5级','110','18')):
            with self.subTest(banner=banner):
                strategy = Strategy()
                strategy.latest_levels = {'同族': (65, 9)}
                frames = [('banner', banner)] if banner else []
                updated = self.run_shop(('offer',30),('offer',30), *frames,
                                        ('empty',27),('empty',27), strategy=strategy)
                self.assertEqual(updated, {'同族': (80, 12)})
                self.assertEqual(strategy.latest_levels, updated)

    def test_complete_banner_corrects_an_earlier_estimate(self):
        strategy = Strategy()
        saved = []
        updated = self.run_shop(('offer',30),('offer',30),('empty',27),('empty',27),
                                ('offer',27),('offer',27),('banner',('同族4级','95','15')),
                                ('banner',('同族5级','110','18')),('empty',24),('empty',24),
                                strategy=strategy, on_verified=lambda: saved.append(dict(strategy.latest_levels)))
        self.assertEqual(saved, [{'同族': (65, 9)}, {'同族': (110, 18)}])
        self.assertEqual(updated, {'同族': (110, 18)})
        self.assertEqual(strategy.latest_levels, updated)
        self.assertEqual(self.native.click_client.call_count, 2)

    def test_next_lager_valuation_includes_missed_upgrade(self):
        strategy = Strategy()
        self.run_shop(('offer',30),('offer',30),('empty',27),('empty',27), strategy=strategy)
        state = dict(knowers=[], slots=5, levels=strategy.latest_levels)
        shop = es_value.ValueShop(state, strategy.money, 8, es_value.TARGETS)
        _, _, _, after, _, _ = next(shop.candidates([dict(name='同心拉格', price=3)]))
        self.assertEqual(after['levels']['同族'], [80, 12])

    def test_without_strategy_keeps_both_upgrades_when_second_banner_is_missing(self):
        updated = self.run_shop(('offer',6),('offer',6),('banner',('同族3级','80','12')),
                                ('banner',('同族4级','95','15')),('offer',3),('offer',3),
                                ('offer',3),('offer',3),('empty',0),('empty',0))
        self.assertEqual(updated, {'同族': (110, 18)})
        self.assertEqual(self.native.click_client.call_count, 2)

    def test_without_strategy_uses_previous_visit_and_returns_only_this_visit(self):
        levels = {'同族': (65, 9), '成对': (45, 4)}
        updated = self.run_shop(('offer',3),('offer',3),('empty',0),('empty',0), levels=levels)
        self.assertEqual(updated, {'同族': (80, 12)})
        self.assertEqual(levels, {'同族': (80, 12), '成对': (45, 4)})

    def test_missed_banner_needs_matching_lager_name_kind_and_delta(self):
        self.price = ('4','购买')
        for name, kind, delta, expected in (
                ('烟熏拉格', '三二互证', (25, 3), {'三二互证': (85, 9)}),
                ('双料拉格', '双发', (20, 2), {'双发': (60, 4)}),
                ('未知拉格', '双发', (20, 2), {}),
                ('双料拉格', '双发', (20, 3), {}),
                ('双料拉格', '三方', (20, 2), {})):
            with self.subTest(name=name, kind=kind, delta=delta):
                self.extra_offers.return_value = (self.shop.Offer(kind, delta, 3, (0,222), (894,697), name=name),)
                updated = self.run_shop(('offer',3),('offer',3),('empty',0),('empty',0))
                self.assertEqual(updated, expected)

    def test_verified_upgrade_single_submission(self):
        def click(key, point, guard):
            guard()
            self.assertTrue(self.journal.has_pending())
            self.assertEqual((key,point),('vine_upgrade',(894,697)))
        self.native.click_client.side_effect = click
        self.assertEqual(self.run_shop(('offer',30),('offer',30),('banner',('同族1级','50','6')),
                                      ('banner',('同族2级','65','9')),('empty',27),('empty',27)),
                         {'同族':(65,9)})
        self.native.click_client.assert_called_once()
        self.assertFalse(self.journal.has_pending())

    def test_unauthorized_low_clues_wrong_card_price_or_missing_ledger_skips(self):
        self.task.config.clear()
        self.assertEqual(self.run_shop(('offer',30),('offer',30)),{})
        self.task.config[self.shop.OPTION]=True
        self.assertEqual(self.run_shop(('offer',2),('offer',2)),{})
        self.assertEqual(self.run_shop(('offer',30),('offer',27)),{})
        self.price=('4','购买')
        self.assertEqual(self.run_shop(('offer',30),('offer',30)),{})
        self.price=('3','购买')
        self.label=('衰变','摧毁最多2张选定传闻')
        self.assertEqual(self.run_shop(('offer',30),('offer',30)),{})
        self.marks.remove('vine_shop_ledger')
        self.assertEqual(self.run_shop(('offer',30),('offer',30)),{})
        self.native.click_client.assert_not_called()
        self.assertFalse(self.journal.has_pending())

    def test_wrong_card_animation_blocks_retry(self):
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',30),('offer',30),('banner',('四家族2级','120','12')))
        self.assertTrue(self.journal.has_pending())
        with self.assertRaises(RuntimeError):
            self.run_shop(('offer',30),('offer',30))
        self.native.click_client.assert_called_once()

    def test_animation_without_expected_clue_delta_is_not_success(self):
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',27),('offer',27),('banner',('同族1级','50','6')),
                          ('banner',('同族2级','65','9')))
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_old_level_two_with_product_still_present_cannot_confirm_new_upgrade(self):
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',30),('offer',30),('banner',('同族2级','65','9')),
                          *([('offer',27)]*60))
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_refused_cap_waits_for_same_shop_without_debit_and_skips(self):
        # 通用文案合成测试，不代表已从实机确认提示原文。
        self.refusal = '购买次数已达上限，无法购买'
        strategy = Strategy()
        strategy.latest_levels = {'同族': (65, 9)}
        self.assertEqual(self.run_shop(('offer',30),('offer',30),('notice',30),
                                       ('offer',30),('offer',30), strategy=strategy), {})
        self.assertEqual(strategy.latest_levels, {'同族': (65, 9)})
        self.native.click_client.assert_called_once()
        self.assertFalse(self.journal.has_pending())
        self.task.info_set.assert_any_call('本局升级', '同族 已达上限或不可购买，继续其他商品')

    def test_refusal_with_debit_or_missing_return_keeps_pending(self):
        self.refusal = '无法购买'
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',30),('offer',30),('notice',27),
                          ('offer',30),('offer',30))
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_cap_toast_without_notice_template_must_disappear(self):
        self.refusal = '无法购买'
        self.assertEqual(self.run_shop(('offer',30),('offer',30),('toast',30),
                                       ('toast',30),('offer',30),('offer',30)), {})
        self.native.click_client.assert_called_once()
        self.assertFalse(self.journal.has_pending())

    def test_persistent_refusal_dialog_is_not_blindly_dismissed(self):
        self.refusal = '等级已满'
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',30),('offer',30),*([('notice',30)]*60))
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_unchanged_balance_without_explicit_refusal_is_not_receipt(self):
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',30),('offer',30),*([('offer',30)]*60))
        self.assertTrue(self.journal.has_pending())

    def test_preexisting_refusal_text_is_not_new_purchase_receipt(self):
        self.static_refusal = '无法购买'
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',30),('offer',30),*([('offer',30)]*60))
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_new_refusal_is_distinct_from_static_other_product_text(self):
        self.static_refusal = '无法购买'
        self.refusal = '购买次数已达上限'
        self.assertEqual(self.run_shop(('offer',30),('offer',30),('notice',30),
                                       ('offer',30),('offer',30)), {})
        self.assertFalse(self.journal.has_pending())

    def test_missing_ocr_name_is_ignored(self):
        self.task.ocr.return_value = [SimpleNamespace(name=None), SimpleNamespace(), None]
        self.assertEqual(self.shop._refusal(self.frame,self.task), '')

    def test_generic_prompt_or_question_is_not_refusal(self):
        for text in ('提示', '购买成功', '是否确认购买？', '是否无法购买', '等级尚未达到上限'):
            self.task.ocr.return_value = [SimpleNamespace(name=text)]
            self.assertEqual(self.shop._refusal(self.frame,self.task), '', text)

    def test_same_offer_can_be_bought_twice_with_each_debit_verified(self):
        self.assertEqual(self.run_shop(
            ('offer',6),('offer',6),('banner',('同族1级','50','6')),
            ('banner',('同族2级','65','9')),('offer',3),('offer',3),
            ('offer',3),('offer',3),('banner',('同族2级','65','9')),
            ('banner',('同族3级','80','12')),('empty',0),('empty',0)), {'同族':(80,12)})
        self.assertEqual(self.native.click_client.call_count, 2)
        self.assertFalse(self.journal.has_pending())

    def test_complete_upgrade_with_unaffordable_copy_in_same_slot(self):
        def offers(frame, task, hit, clues, **kw):
            if clues >= 3 and self.phase == 'offer':
                return (self.shop.Offer('同族', (15, 3), clues, (0, 222), (894, 697),
                                        name=self.label[0], description=self.label[1]),)
            return ()

        self.extra_offers.side_effect = offers
        result = self.run_shop(('offer', 4), ('offer', 4), ('banner', ('同族1级', '50', '6')),
                               ('banner', ('同族2级', '65', '9')), *([('offer', 1)]*7))
        self.assertEqual(result, {'同族': (65, 9)})
        self.native.click_client.assert_called_once()
        self.assertFalse(self.journal.has_pending())

    def test_missed_banner_and_temporary_empty_scan_continue_to_next_purchase(self):
        # 第一格从 24 扣到 21，升级动画漏读。随后几帧按钮抖动、商品暂时漏识别。
        def extra(frame, task, hit, clues, **kwargs):
            if self.phase not in ('second', 'hover'):
                return ()
            x = 1432 if self.phase == 'second' else 1434
            return (self.shop.Offer('三方',(20,2),clues,(540,222),(x,697)),)
        self.extra_offers.side_effect = extra
        original_hit = self.hit
        def hit(name, *args, **kwargs):
            if self.phase in ('second','hover') and name == 'vine_shop_flush':
                return None
            return original_hit(name, *args, **kwargs)
        self.hit = hit
        levels = self.run_shop(('offer',24),('offer',24),('empty',21),('empty',21),
                               ('empty',21),('second',21),('empty',21),('second',21),('hover',21),
                               ('banner',('三方1级','40','3')),('banner',('三方2级','60','5')),
                               ('empty',18),('empty',18))
        self.assertEqual(levels, {'同族':(65,9), '三方':(60,5)})
        self.assertFalse(self.journal.has_pending())
        self.assertEqual([c.args[1] for c in self.native.click_client.call_args_list],
                         [(894,697), (1434,697)])

    def test_missing_animation_does_not_allow_wrong_debit_or_one_empty_frame(self):
        strategy = Strategy()
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',24),('offer',24),('empty',21),*([('empty',20)]*59), strategy=strategy)
        self.assertEqual(strategy.latest_levels, {})
        self.assertTrue(self.journal.has_pending())
        self.native.click_client.assert_called_once()

    def test_shop_continues_through_remaining_white_and_red_stock(self):
        # 截图：双料拉格买完后还有奸细、衰变、生息。三个库存商品分别核对入库。
        stock = [('奸细', 8, 'white', (0,0), 0), ('衰变', 3, 'red', (540,0), 0),
                 ('生息', 2, 'red', (540,222), 1)]
        points = [(894,475), (1432,475), (1432,697)]
        def offers(frame, task, hit, clues, **kw):
            first = {21:0, 13:1, 10:2}.get(clues, 3)
            return tuple(self.shop.Offer(name, (0,0), clues, slot, points[i], price, color, name, n)
                         for i,(name,price,color,slot,n) in enumerate(stock) if i >= first)
        self.extra_offers.side_effect = offers
        self.owned_count.side_effect = lambda f,t,color: {13:1, 10:1, 8:2}.get(self.balance)
        original_hit = self.hit
        def hit(name, x, y, *args, **kwargs):
            if name == 'vine_shop_empty' and self.phase == 'empty':
                slot = {21:(0,222),13:(0,0),10:(540,0),8:(540,222)}.get(self.balance)
                return (x+100,y+100) if slot == (x-592,y-300) else None
            return original_hit(name, x, y, *args, **kwargs)
        self.hit = hit
        self.run_shop(*([('offer',24)]*2 + [('empty',21)]*4 + [('empty',13)]*4
                        + [('empty',10)]*4 + [('empty',8)]*7))
        self.assertEqual([c.args[1] for c in self.native.click_client.call_args_list],
                         [(894,697), *points])
        self.assertFalse(self.journal.has_pending())

    def test_second_purchase_with_unverified_debit_keeps_pending(self):
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',6),('offer',6),('banner',('同族1级','50','6')),
                          ('banner',('同族2级','65','9')),('offer',3),('offer',3),
                          ('offer',3),('offer',3),('banner',('同族2级','65','9')),
                          ('banner',('同族3级','80','12')),('empty',1),('empty',1))
        self.assertEqual(self.native.click_client.call_count, 2)
        self.assertTrue(self.journal.has_pending())

    def test_cap_skips_only_that_product_then_upgrades_other_offer(self):
        def extra(frame, task, hit, clues, **kwargs):
            if self.phase == 'empty':
                return ()
            return (self.shop.Offer('三方',(20,2),clues,(540,222),(1434,697)),)
        self.extra_offers.side_effect = extra
        self.refusal = '无法购买'
        self.assertEqual(self.run_shop(
            ('offer',3),('offer',3),('notice',3),('offer',3),('offer',3),
            ('offer',3),('offer',3),('banner',('三方1级','30','3')),
            ('banner',('三方2级','50','5')),('empty',0),('empty',0)), {'三方':(50,5)})
        self.assertEqual(self.native.click_client.call_count, 2)
        self.assertFalse(self.journal.has_pending())

    def test_one_clue_can_buy_one_point_inventory_good(self):
        self.extra_offers.side_effect = lambda frame,task,hit,clues,**kw: (
            () if self.phase=='empty' else
            (self.shop.Offer('献礼',(0,0),clues,(0,222),(894,697),
                             price=1, category='red', owned=1),))
        self.owned_count.return_value = 2
        self.assertEqual(self.run_shop(('offer',1),('offer',1),('empty',0),('empty',0)), {})
        self.native.click_client.assert_called_once()
        self.assertFalse(self.journal.has_pending())

    def test_inventory_purchase_requires_count_increment(self):
        self.extra_offers.side_effect = lambda frame,task,hit,clues,**kw: (
            () if self.phase=='empty' else
            (self.shop.Offer('献礼',(0,0),clues,(0,222),(894,697),
                             price=1, category='red', owned=1),))
        self.owned_count.return_value = 1
        with self.assertRaisesRegex(RuntimeError, '不重试'):
            self.run_shop(('offer',1),('offer',1),*([('empty',0)]*60))
        self.native.click_client.assert_called_once()
        self.assertTrue(self.journal.has_pending())

    def test_already_full_inventory_notice_skips_before_click(self):
        self.extra_offers.side_effect = lambda frame,task,hit,clues,**kw: (
            self.shop.Offer('献礼',(0,0),clues,(0,222),(894,697),
                             price=1, category='red', owned=1),)
        self.full_notice.return_value = True
        self.assertEqual(self.run_shop(('offer',1),('offer',1)), {})
        self.native.click_client.assert_not_called()
        self.assertFalse(self.journal.has_pending())

    def test_privilege_sets_nine_only_after_verified_inventory_receipt(self):
        self.price = ('4','购买')
        self.extra_offers.side_effect = lambda frame,task,hit,clues,**kw: (
            () if self.phase=='empty' else
            (self.shop.Offer('特权',(0,0),clues,(0,222),(894,697),
                             price=7, category='white', owned=3, effect='hand_limit'),))
        self.owned_count.return_value = 4
        self.task.vine_hand_count = 8
        self.assertEqual(self.run_shop(('offer',7),('offer',7),('empty',0),('empty',0)), {})
        self.native.click_client.assert_called_once()
        self.assertEqual(self.task.vine_hand_count, 9)
        self.assertFalse(self.journal.has_pending())

    def test_empty_slot_uses_4k_threshold(self):
        seen = {}

        def hit(name, x, y, r, b, threshold=.9):
            seen[name] = threshold
            if name == 'vine_notice':
                return None
            if name in self.marks:
                return (1, 1)
            if self.phase == 'empty' and name == 'vine_shop_empty' and (x, y) in ((592, 522), (1132, 522)):
                return (x + 100, 623) if threshold <= .78 else None
            if name == 'vine_shop_buy' and self.phase == 'empty':
                return None
            return {('vine_shop_flush', 582, 492): (740, 542), ('vine_shop_cost3', 786, 672): (823, 697),
                    ('vine_shop_buy', 851, 672): (894, 697)}.get((name, x, y))

        self.phase = 'offer'
        self.assertTrue(self.shop._shop(self.frame, hit))
        self.assertFalse(self.shop._shop(self.frame, lambda name, *a, **kw: None if name == 'vine_shop' else hit(name, *a, **kw)))

        offer = self.shop.Offer('同族', (15, 3), 30, (0, 222), (894, 697), name='同心拉格')
        stream = iter([('empty', 27), ('empty', 27)])

        def read():
            self.phase, self.balance = next(stream)
            return self.frame, hit

        bought, updated = self.shop._buy_one(self.task, self.native, self.lease, self.journal, read, lambda: None, offer, set())
        self.assertTrue(bought)
        self.assertEqual(updated, {'同族': (65, 9)})
        self.assertEqual(seen.get('vine_shop_empty'), .78)
        self.native.click_client.assert_called_once()


class VineShopPendingScopeTest(unittest.TestCase):
    def test_old_shop_record_unblocks_other_modules_but_never_replays_same_shop(self):
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.journal import ActionJournal, PendingOperationError
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import json

        with TemporaryDirectory() as td:
            root=Path(td)
            p=root/'pending.json'
            a=ActionJournal(p,root/'estate.txt')
            record={'module_id':'vine','action_id':'shop_upgrade','target_key':'vine_upgrade',
                    'expected_effect':'升级','created_at':'2026-12-19T20:00:00+08:00',
                    'expected_page':'shop','token':'vine:shop_upgrade:123','uncertain':'结果未知'}
            p.write_text(json.dumps(record),encoding='utf8')
            self.assertFalse(a.has_pending())
            self.assertFalse(p.exists())
            shop=a.vine_shop()
            self.assertTrue(shop.has_pending())
            self.assertEqual(json.loads(shop.path.read_text(encoding='utf8')),record)
            with self.assertRaises(PendingOperationError):
                shop.begin(ActionPlan('vine','shop_upgrade','shop','vine_upgrade','不复点',mutating=True))
            t=a.begin(ActionPlan('training','training_reward','double','training_confirm','精力',mutating=True))
            self.assertTrue(a.has_pending())
            a.confirm(t,'settled')
            self.assertTrue(shop.archive_vine_shop_after_new_game(shop.vine_shop_record_id()))
            self.assertFalse(shop.has_pending())
            archived=list((root/'vine-shop-history').glob('*.json'))
            self.assertEqual(len(archived),1)
            self.assertEqual(json.loads(archived[0].read_text(encoding='utf8')),record)

    def test_reward_record_and_malformed_record_still_block_globally(self):
        from src.daily_flow.contracts import ActionPlan
        from src.daily_flow.journal import ActionJournal
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as td:
            p=Path(td)/'pending.json'
            a=ActionJournal(p,Path(td)/'estate.txt')
            a.begin(ActionPlan('vine','reward','result','vine_claim','行程',mutating=True))
            self.assertTrue(a.has_pending())
            self.assertTrue(a.vine_shop().has_pending())
            p.write_text('{',encoding='utf8')
            self.assertTrue(a.has_pending())
