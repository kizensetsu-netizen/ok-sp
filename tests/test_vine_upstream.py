import unittest
from unittest.mock import patch
from types import SimpleNamespace

from src.daily_flow.modules import vine_plan, vine_shop_goods
from src.daily_flow.modules.vine_shop import Offer
from src.daily_flow.vine_engine import strategy, es_play, es_value
from src.daily_flow.vine_engine.target_guard import confirmed_target


class UpstreamVineTest(unittest.TestCase):
    CARDS = tuple('aR kR qR jR 9R 8B 4B 3G'.split())

    def test_classic_uses_upstream_choice_not_local_five_color_override(self):
        st = vine_plan.Strategy()
        st.policy = vine_plan.CLASSIC_POLICY
        st.target = 19000
        st.decide(self.CARDS, 1, 1, 19000, {})
        self.assertEqual(st.decision_trace['path'], 'upstream_classic')
        expected = strategy.plan(list(map(vine_plan.convert, self.CARDS)), dict(
            plays=1, disc=1, last_play=True, levels={}, knowers=[], seen=[], money=None,
            cur_round=None), 19001)
        action, chosen, kind, estimate = st.decide(self.CARDS, 1, 1, 19000, {})
        self.assertEqual((action, chosen, kind, estimate),
            (expected[0], tuple(sorted(i-1 for i in expected[1])), expected[2]['牌型'], expected[2]['分数']))

    def test_es_mode_invokes_upstream_engine_and_preserves_real_indices(self):
        st = vine_plan.Strategy()
        st.policy = vine_plan.ES_POLICY
        with patch.object(es_play, 'choose', wraps=es_play.choose) as run:
            action, idx, _, _ = st.decide(self.CARDS, 0, 1, 100, {})
            self.assertEqual(st.decision_trace['path'], 'upstream_es')
            self.assertEqual(run.call_count, 1)
            self.assertEqual(action, 'play')
            self.assertTrue(set(idx) <= set(range(8)))
            st.role = 6
            st.decide(self.CARDS, 0, 1, 100, {})
            self.assertEqual(run.call_count, 1)

    def test_verified_capacity_uses_visible_fraction(self):
        with patch.object(vine_shop_goods, '_read', return_value=('知情者5/6',)):
            self.assertEqual(vine_shop_goods.stock(None,None,'white'), (5,6))
        with patch.object(vine_shop_goods, '_read', return_value=('知情者7/6',)):
            self.assertIsNone(vine_shop_goods.stock(None,None,'white'))

    def test_shop_uses_only_supported_round_and_never_sends_refresh_or_swap(self):
        st = vine_plan.Strategy()
        st.policy,st.role,st.round,st.round_shape = vine_plan.ES_POLICY,1,'2/14',(8,3,3)
        offer = Offer('苦修',(0,0),24,(0,0),(894,475),price=5,category='white',name='苦修',
                      owned=0,description='按剩余弃牌次数增加可信度',capacity=6)
        with patch.object(es_value.ValueShop,'choose',return_value=('buy',0,None)):
            self.assertEqual(st.prefer([offer]), offer)
        for action in ('swap','reroll','leave'):
            with patch.object(es_value.ValueShop,'choose',return_value=(action,0,0)):
                self.assertIsNone(st.prefer([offer]))
        st.round = '2/8'
        with patch.object(es_value.ValueShop,'choose',side_effect=AssertionError):
            st.prefer([offer])

    def test_target_guard_requires_independent_agreement(self):
        self.assertEqual(confirmed_target(1500, iter((1500,)).__next__), 1500)
        self.assertIsNone(confirmed_target(1500, iter((15000,15000,15000,None)).__next__,
                                           previous=1500))


    def test_eleven_card_visual_fixtures_if_available(self):
        import os
        import cv2,numpy as np
        from pathlib import Path
        from src.daily_flow.modules import vine_recog as r
        fixture=os.getenv('OKSP_VINE_FIXTURE')
        if not fixture:
            self.skipTest('上游公开截图只读回放，不随包分发')
        cards=tuple('kY jR jG tR tB 9Y 9R 7Y 7G 4Y 3G'.split())
        for name, selected in (('hand11_before.png',()),('hand11_raised.png',(6,7,8,9,10))):
            frame=cv2.imdecode(np.fromfile(Path(fixture)/name,dtype=np.uint8),1)
            self.assertEqual(r._scan(frame,None,11), (cards,selected))
            if selected:
                prior=dict(page='hand', cards=cards, hand_size=11, action='play',
                           selected=(6,7,8,9), choice=selected, click=(1370,965),
                           scores=(0,2000), plays=3, discards=2)
                self.assertTrue(r.selection_matches(frame,prior,dict(prior,selected=selected)))
                self.assertFalse(r.selection_matches(frame,dict(prior,click=(1290,965)),dict(prior,selected=selected)))


    def test_paid_exit_requires_verified_receipt_and_never_skips_charged_preview(self):
        from src.daily_flow.modules import vine,vine_skip
        task=SimpleNamespace(config={'领取次数':2, '通关后进入下一关':True, '当前关为末关':False,
                                      vine.PAID_ADVANCE_OPTION:True},vine_paid_receipt=False)
        with patch.object(vine,'_text',return_value='竞秘成功'), patch.object(vine_skip,'result_action',return_value='exit'):
            self.assertEqual(vine._result(None,task,lambda *a,**k:None)['page'],'result')
            task.vine_paid_receipt=True
            self.assertEqual(vine._result(None,task,lambda *a,**k:None)['page'],'exit_win')
            vine_skip.result_action.return_value='skip'
            self.assertEqual(vine._result(None,task,lambda *a,**k:None)['page'],'transition')
            task.config[vine.PAID_ADVANCE_OPTION]=False
            self.assertEqual(vine._result(None,task,lambda *a,**k:None)['page'],'result')

    def test_sell_requires_option_confirmed_identity_and_two_receipts(self):
        from src.daily_flow.modules import vine_sale as s
        from unittest.mock import Mock
        offer=Offer('默契之冠',(0,0),25,(0,0),(894,475),price=5,category='white',
                    name='默契之冠',owned=5,description='补足同类牌型可信度',capacity=5)
        cards=[{'name':str(i),'description':'所有出牌在满足条件时增加可信度'} for i in range(5)]
        pos=SimpleNamespace(center=lambda: (320,229),name='知情者5/5')
        class Frame(str):
            def __getitem__(self, item):
                return self if isinstance(item,tuple) else super().__getitem__(item)
        def simulate(enabled, popup=True, receipt=True):
            stage=['shop']
            ops=[]
            task=SimpleNamespace(config={'使用秘密线索升级牌型':True,s.SALE_OPTION:enabled,
                                         vine_plan.POLICY_OPTION:vine_plan.ES_POLICY},
                                 ocr=lambda *a,**k:[pos],sleep=lambda _:None)
            journal=SimpleNamespace(assert_clear=Mock(),begin=Mock(return_value='sale'),
                                    confirm=Mock(),mark_uncertain=Mock())
            native=SimpleNamespace(point=None)
            def click(label,point,guard):
                native.point=None
                guard()
                native.point=point
                try:
                    guard()
                    ops.append(label)
                    stage[0]='popup' if label=='vine_inspect_knower' else 'paid' if receipt else 'popup'
                finally:
                    native.point=None
            native.click_client=click
            lease=SimpleNamespace(assert_valid=lambda:None)
            with patch.object(s,'stock',side_effect=lambda frame,task,category:(4,5) if frame=='paid' else (5,5)),                 patch.object(s,'read_sale',return_value=s.Sale((511,280),3) if popup else None):
                def run():
                    return s.execute_sale(task,native,lease,journal,lambda:(Frame(stage[0]),None),lambda:None,
                              offer=offer,index=0,held=cards,all_offers=lambda *a,**k:[offer],
                              shop=lambda *a:True,clues=lambda frame,task:28 if frame=='paid' else 25,refund=3)
                if enabled and (not popup or not receipt):
                    with self.assertRaises(RuntimeError):
                        run()
                else:
                    self.assertEqual(run(),28 if enabled else None)
                return ops,journal
        ops,j=simulate(False)
        self.assertEqual(ops,[])
        j.begin.assert_not_called()
        ops,j=simulate(True,popup=False)
        self.assertEqual(ops,['vine_inspect_knower'])
        j.begin.assert_not_called()
        ops,j=simulate(True,receipt=False)
        self.assertEqual(ops,['vine_inspect_knower','vine_sell'])
        j.mark_uncertain.assert_called_once()
        j.confirm.assert_not_called()
        ops,j=simulate(True)
        self.assertEqual(ops,['vine_inspect_knower','vine_sell'])
        j.confirm.assert_called_once()


    def test_role_switch_waits_for_arrow_and_two_independent_successor_reads(self):
        from src.daily_flow.modules.vine_roles import RoleAdvance
        a=RoleAdvance()
        def page(role,cap,won):
            return dict(page='challenge',chapter=(role,cap),chapter_progress=(won,cap))
        old=page(1,8,8)
        target=(1847,533)
        self.assertIsNone(a.propose(old,None,1))
        self.assertIsNone(a.propose(page(1,8,7),target,2))
        self.assertIsNone(a.propose(old,target,3))
        self.assertIsNone(a.propose(old,(1855,533),3.2))        # 差得多，不是同一处
        self.assertIsNone(a.propose(old,target,3.4))
        self.assertEqual(a.propose(old,(1848,534),4),((1,8),(1848,534)))
        a.dispatch((1,8),4)
        self.assertIsNone(a.observe(old))
        self.assertIsNone(a.observe(page(3,3,0)))
        self.assertIsNone(a.observe(page(2,3,0)))
        self.assertIsNone(a.observe(dict(page='unknown')))
        self.assertIsNone(a.observe(page(2,3,0)))
        self.assertEqual(a.observe(page(2,3,0)),(2,3))
        self.assertIsNone(a.propose(page(6,3,3),target,6))

    def test_role_arrow_is_the_same_when_the_picture_gets_a_little_brighter_or_darker(self):
        """落点按亮度定：画面稍亮稍暗，箭头边上一排像素就会进出门槛，落点差一个像素。"""
        import cv2
        import numpy as np
        from src.daily_flow.modules.vine_roles import next_role_arrow, same_arrow
        big = np.full((2160,3840,3),60,np.uint8)
        cv2.fillPoly(big,[np.array([(3688,1046),(3712,1066),(3688,1086)])],(230,230,230))
        looks = []
        for shift in range(-12,13,4):
            frame = cv2.resize(cv2.GaussianBlur(big,(0,0),4),(1920,1080),interpolation=cv2.INTER_AREA)
            looks.append(next_role_arrow(np.clip(frame.astype(int)+shift,0,255).astype(np.uint8)))
        self.assertNotIn(None,looks)
        self.assertGreater(len(set(looks)),1)
        self.assertTrue(all(same_arrow(looks[0],other) for other in looks),looks)
        for other in (None,(looks[0][0]+4,looks[0][1])):
            self.assertFalse(same_arrow(looks[0],other))

    def test_public_role_arrow_crop_if_available(self):
        import os
        import cv2,numpy as np
        from src.daily_flow.modules.vine_roles import next_role_arrow
        p=os.getenv('OKSP_ROLE_ARROW_REPLAY')
        if not p:
            self.skipTest('只用公开箭头裁图回放，不分发裁图')
        bank=np.load(p,allow_pickle=False)
        x,y=bank['xy_role_next']
        crop=bank['role_next']
        frame=np.zeros((720,1280,3),np.uint8)
        frame[y:y+crop.shape[0],x:x+crop.shape[1]]=crop[...,None]
        enlarged=cv2.resize(frame,(1920,1080),interpolation=cv2.INTER_CUBIC)
        target=next_role_arrow(enlarged)
        self.assertIsNotNone(target)
        self.assertLessEqual(max(abs(target[0]-1848),abs(target[1]-533)),8)
        self.assertIsNone(next_role_arrow(np.zeros_like(enlarged)))


    def test_new_style_reward_never_pays_more_than_one_unit(self):
        import numpy as np
        from src.daily_flow.modules import vine_reward, vine_skip
        frame=np.zeros((1080,1920,3),np.uint8)
        slot=(899,574,1026,628)
        count,fee=['1/3'],[('消耗:5',)]
        def read(_f,_t,*box):
            return (count[0],) if box==slot else fee[0] if box==vine_skip.FEE else ('竞秘成功',)
        def hit(name,*a,**k):
            return (1,1) if name=='vine_items' else None
        with patch('src.daily_flow.ocr.read_region_words',side_effect=read), \
             patch.object(vine_reward,'_energy',return_value=17), \
             patch.object(vine_skip,'page_preview',side_effect=lambda *a: vine_skip.parse_preview(count[0],'消耗:5')), \
             patch.object(vine_skip,'result_action',return_value='skip'):
            expected=vine_reward.Reward('ready','竞秘成功',17,(1330,989),total=3)
            self.assertEqual(vine_reward.read_reward(frame,SimpleNamespace(ocr=lambda **k: ()),hit),expected)
            for fee[0] in ((),('消耗:10',),('5',)):      # 没读到标价，或和份数对不上，都不能领
                self.assertIsNone(vine_reward.read_reward(frame,SimpleNamespace(ocr=lambda **k: ()),hit),fee)
            count[0],fee[0]='2/3',('消耗:10',)
            self.assertIsNone(vine_reward.read_reward(frame,SimpleNamespace(ocr=lambda **k: ()),hit))
