"""一键日常实际运行时断点落盘测试（Part of #376）。

所有用例使用独立临时目录和替身模块/模拟输入，不连接真实游戏、不使用真实账号、不花费行程或精力。
本文件与独立模块 src/daily_flow/daily_checkpoint_runtime.py 配合，不修改开放中的 #435 / #448 / #449 占用文件。
"""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from src.daily_flow import daily_order, extras
from src.daily_flow.actions import ActionGateway, WindowLeaseManager
from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.daily_checkpoint_runtime import (
    RuntimeCheckpointRecorder,
    checkpoint_path_for,
    create_recorder_for_task,
    plan_order_and_digest,
    stop_reason_for,
)
from src.daily_flow.daily_resume import (
    BudgetSnapshot,
    CheckpointStore,
    from_daily_report,
    preview_resume,
)
from src.daily_flow.failure import Failure, Kind
from src.daily_flow.journal import ActionJournal
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.report import DailyReport
from src.daily_flow.window_retry import INTERRUPTIONS, blocked, hard_stop

HAS_OK = all(importlib.util.find_spec(name) for name in ('ok', 'numpy', 'PySide6'))


class _ScriptModule:
    def __init__(self, module_id, title, config_key, order, fn):
        self.module_id = module_id
        self.title = title
        self.config_key = config_key
        self.order = order
        self.evidence_level = EvidenceLevel.LIVE_VERIFIED
        self._fn = fn

    def run(self, task, lease, gateway):
        return self._fn(task, lease, gateway)


def _ok_result(module_id, title, *, actions=1, verified=1, note='已核验'):
    return ModuleResult(
        module_id,
        ModuleStatus.COMPLETED,
        title,
        EvidenceLevel.LIVE_VERIFIED,
        actions=actions,
        verified_actions=verified,
        returned_home=True,
        note=note,
    )


class DailyCheckpointRuntimeLogicTests(unittest.TestCase):
    """纯流程层逻辑测试（不依赖 OK 或 Qt，可在 Linux 与 Windows 同跑）。"""

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.store = CheckpointStore(self.tmp / 'daily-resume.json')
        self.journal = ActionJournal(self.tmp / 'daily-pending.json', self.tmp / 'estate-pending.txt')

    def _seed_existing_checkpoint(self, run_id='old-valid-run') -> dict:
        rep = DailyReport.create()
        rep.run_id = run_id
        rep.modules.append(_ok_result('estate', '城市地产'))
        rep.finish('partial')
        cp = from_daily_report(
            rep,
            ('estate', 'mail'),
            cycle_key='',
            account_digest='',
            config_digest='seed1234567890ab',
            budget=BudgetSnapshot(enabled=True, confirmed=False, source='unconnected'),
            stop_reason='f10',
        )
        self.store.save(cp)
        return json.loads(self.store.path.read_text(encoding='utf-8'))

    def test_incremental_save_dedup_clicked_vs_verified_and_privacy_scrub(self):
        """每个模块确认后增量保存、相同快照去重、区分已点击与已核验、绝不落盘原始说明/路径/UID。"""
        cfg = {'城市地产': True, '邮件': True, '城中漫游/足迹': True, '保存执行报告': False}
        order, digest = plan_order_and_digest(cfg)
        rec = RuntimeCheckpointRecorder(self.store, order, digest)
        self.assertTrue(rec.try_begin())
        self.addCleanup(rec.close)

        rep = DailyReport.create()
        # 1. 第一个模块核验完成，且 note 故意夹带本机路径、UID 和 OCR 原文
        rep.modules.append(
            _ok_result(
                'estate', '城市地产', actions=1, verified=1,
                note=r'OCR原文=某玩家 UID 1234567890 路径 C:\Users\alice\secret\file.png',
            )
        )
        self.assertTrue(rec.on_progress(rep, activated=True))
        self.assertEqual(rec.save_count, 1)
        # 重复调用同一状态不得重复写盘
        self.assertFalse(rec.on_progress(rep, activated=True))
        self.assertEqual(rec.save_count, 1)

        # 2. 第二个模块「已点击但零核验」：即使误报 COMPLETED 也绝不能记成 done
        rep.modules.append(
            ModuleResult(
                'mail', ModuleStatus.COMPLETED, '邮件', EvidenceLevel.LIVE_PARTIAL,
                actions=2, verified_actions=0, returned_home=True, note='点击了领取但未核验',
            )
        )
        self.assertTrue(rec.on_progress(rep, activated=True))
        self.assertEqual(rec.save_count, 2)

        # 3. 核查磁盘 JSON：无原始说明、无路径、无 UID、无完整配置；且缺可靠依据保持未知
        raw_text = self.store.path.read_text(encoding='utf-8')
        for forbidden in ('alice', '1234567890', 'OCR原文', '点击了领取', 'C:\\', '保存执行报告'):
            self.assertNotIn(forbidden, raw_text)
        loaded = CheckpointStore(self.store.path).load()
        self.assertEqual(loaded.cycle_key, '')
        self.assertEqual(loaded.account_digest, '')
        self.assertIsNotNone(loaded.budget)
        self.assertFalse(loaded.budget.confirmed)
        by_id = {item.module_id: item for item in loaded.items}
        self.assertEqual(by_id['estate'].state, 'done')
        self.assertEqual(by_id['estate'].note, '')
        self.assertEqual(by_id['mail'].state, 'failed')  # 已点击未核验绝不算 done
        self.assertEqual(by_id['roam'].state, 'not_started')

    def test_duplicate_launch_unactivated_and_stale_callback_never_overwrite_valid_checkpoint(self):
        """并发重复启动、未获运行权及轮次结束后的过期回写均不得覆盖有效旧断点。"""
        before = self._seed_existing_checkpoint()
        order, digest = ('estate', 'mail'), 'abcd1234abcd1234'

        # 1. 未取得运行权（activated=False）：save 拒绝覆盖
        r1 = RuntimeCheckpointRecorder(self.store, order, digest)
        self.assertTrue(r1.try_begin())
        rep_unauth = DailyReport.create().finish('not_authorized')
        self.assertFalse(r1.save(rep_unauth))
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf-8')), before)

        # 2. 并发重复启动：r1 仍在运行时 r2.try_begin() 返回 False，绝不覆盖旧断点
        r2 = RuntimeCheckpointRecorder(self.store, order, digest)
        self.assertFalse(r2.try_begin())
        r2.activate()
        self.assertFalse(r2.activated)
        self.assertFalse(r2.save(DailyReport.create().finish('completed')))
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf-8')), before)

        # 3. r1 结束关闭后，过期回调不得回写覆盖后续新断点
        r1.close()
        r3 = RuntimeCheckpointRecorder(self.store, order, digest)
        self.assertTrue(r3.try_begin())
        self.addCleanup(r3.close)
        rep_new = DailyReport.create()
        rep_new.run_id = 'fresh-run'
        rep_new.modules.append(_ok_result('estate', '城市地产'))
        rep_new.modules.append(_ok_result('mail', '邮件'))
        rep_new.finish('completed')
        self.assertTrue(r3.on_progress(rep_new, activated=True))

        # 模拟 r1 的过期回调试图回写旧进度
        rep_stale = DailyReport.create()
        rep_stale.run_id = 'stale-run'
        rep_stale.modules.append(ModuleResult('estate', ModuleStatus.FAILED, '城市地产'))
        self.assertFalse(r1.on_progress(rep_stale, activated=True))
        self.assertEqual(CheckpointStore(self.store.path).load().run_id, 'fresh-run')

    def test_atomic_write_failure_keeps_old_checkpoint_and_leaves_no_temp_files(self):
        """原子写失败（os.replace 异常）不崩任务、不覆盖有效旧断点、不留临时文件。"""
        before = self._seed_existing_checkpoint()
        errors = []
        rec = RuntimeCheckpointRecorder(self.store, ('estate', 'mail'), 'abcd1234abcd1234', on_error=errors.append)
        self.assertTrue(rec.try_begin())
        self.addCleanup(rec.close)

        rep = DailyReport.create()
        rep.run_id = 'new-run-write-fail'
        rep.modules.append(_ok_result('estate', '城市地产'))
        rep.finish('partial')

        with patch('src.daily_flow.daily_resume.os.replace', side_effect=OSError('disk full')):
            self.assertFalse(rec.on_progress(rep, activated=True))

        self.assertEqual(len(errors), 1)
        self.assertEqual(rec.save_count, 0)
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf-8')), before)
        self.assertEqual(list(self.tmp.glob('.resume_*.tmp')), [])

    def test_orchestrator_f10_window_not_recovered_pending_and_lease_busy(self):
        """结合真实 DailyOrchestrator 验证：F10、窗口未恢复、待核未决、运行中待核与已占用（LeaseBusy）。"""
        # A. 已有有效旧断点，开跑前遇 LeaseBusy（未获运行权）-> 不覆盖旧断点
        before = self._seed_existing_checkpoint()
        lease_mgr = WindowLeaseManager()
        held = lease_mgr.acquire()
        try:
            rec_busy = RuntimeCheckpointRecorder(self.store, ('estate', 'mail'), 'abcd1234abcd1234')
            self.assertTrue(rec_busy.try_begin())
            try:
                gw = ActionGateway(SimpleNamespace(), self.journal)
                rep_busy = DailyOrchestrator(
                    SimpleNamespace(), [_ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产'))],
                    gw, config={'自动执行授权': True}, lease_manager=lease_mgr,
                ).run()
                self.assertEqual(rep_busy.overall_status, 'busy')
                self.assertFalse(rec_busy.save(rep_busy))
            finally:
                rec_busy.close()
        finally:
            held.release()
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf-8')), before)

        # B. F10 硬停：第一项核验完成，第二项按住 F10 -> 保留第一项 done、stop_reason='f10'
        def f10_step(*_):
            raise hard_stop('按下 F10，停止本次前台操作')

        rec_f10 = RuntimeCheckpointRecorder(self.store, ('estate', 'mail', 'roam'), 'abcd1234abcd1234')
        self.assertTrue(rec_f10.try_begin())
        try:
            gw = ActionGateway(SimpleNamespace(), self.journal)
            rep_f10 = DailyOrchestrator(
                SimpleNamespace(),
                [
                    _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                    _ScriptModule('mail', '邮件', '邮件', 30, f10_step),
                    _ScriptModule('roam', '城中漫游/足迹', '城中漫游/足迹', 40, lambda *_: _ok_result('roam', '城中漫游/足迹')),
                ],
                gw, config={'自动执行授权': True}, lease_manager=WindowLeaseManager(),
            ).run()
            self.assertTrue(rec_f10.on_progress(rep_f10, activated=True))
        finally:
            rec_f10.close()
        cp_f10 = self.store.load()
        self.assertEqual(cp_f10.stop_reason, 'f10')
        self.assertEqual({i.module_id: i.state for i in cp_f10.items}, {'estate': 'done', 'mail': 'failed', 'roam': 'not_started'})

        # C. 窗口未恢复：弹窗遮挡且 wait_window_ready 返回 False -> stop_reason='window_not_recovered'
        INTERRUPTIONS.clear()

        def popup_step(*_):
            raise blocked('所选窗口不在前台，已停止输入。')

        rec_win = RuntimeCheckpointRecorder(self.store, ('estate', 'mail', 'roam'), 'abcd1234abcd1234')
        self.assertTrue(rec_win.try_begin())
        try:
            gw = ActionGateway(SimpleNamespace(), self.journal)
            rep_win = DailyOrchestrator(
                SimpleNamespace(wait_window_ready=lambda *_: False),
                [
                    _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                    _ScriptModule('mail', '邮件', '邮件', 30, popup_step),
                    _ScriptModule('roam', '城中漫游/足迹', '城中漫游/足迹', 40, lambda *_: _ok_result('roam', '城中漫游/足迹')),
                ],
                gw, config={'自动执行授权': True}, lease_manager=WindowLeaseManager(),
            ).run()
            self.assertTrue(rec_win.on_progress(rep_win, activated=True))
        finally:
            rec_win.close()
        cp_win = self.store.load()
        self.assertEqual(cp_win.stop_reason, 'window_not_recovered')
        self.assertEqual({i.module_id: i.state for i in cp_win.items}, {'estate': 'done', 'mail': 'failed', 'roam': 'not_started'})

        # D. 运行中提交后待核未决：estate 完成、mail 写下真实作用域待核记录后结果不明 -> mail 为 pending、待核文件不被清除
        INTERRUPTIONS.clear()

        def claim_pending(_task, _lease, gateway):
            gateway.journal.begin(ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_all', '领取全部邮件', mutating=True))
            return ModuleResult('mail', ModuleStatus.UNCERTAIN, '邮件', EvidenceLevel.LIVE_PARTIAL,
                                actions=1, verified_actions=0, returned_home=False, note='领取结果不明')

        rec_pend = RuntimeCheckpointRecorder(self.store, ('estate', 'mail', 'roam'), 'abcd1234abcd1234')
        self.assertTrue(rec_pend.try_begin())
        try:
            gw = ActionGateway(SimpleNamespace(), self.journal)
            rep_pend = DailyOrchestrator(
                SimpleNamespace(),
                [
                    _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                    _ScriptModule('mail', '邮件', '邮件', 30, claim_pending),
                    _ScriptModule('roam', '城中漫游/足迹', '城中漫游/足迹', 40, lambda *_: _ok_result('roam', '城中漫游/足迹')),
                ],
                gw, config={'自动执行授权': True}, lease_manager=WindowLeaseManager(),
            ).run()
            self.assertTrue(rec_pend.on_progress(rep_pend, activated=True))
        finally:
            rec_pend.close()
        cp_pend = self.store.load()
        self.assertEqual(cp_pend.stop_reason, 'pending_locked')
        self.assertEqual({i.module_id: i.state for i in cp_pend.items}, {'estate': 'done', 'mail': 'pending', 'roam': 'not_started'})
        self.assertTrue((self.tmp / 'daily-pending-mail.json').is_file())  # 绝不自动清除待核记录

        # E. 开跑前已有全局待核记录时再次开跑（未取得租约直接返回 uncertain）-> 不覆盖上轮断点（estate=done 保持完好）
        self.journal.begin(ActionPlan('daily', 'claim', 'HOME', 'claim', '全局待核', mutating=True))
        saved_before_retry = json.loads(self.store.path.read_text(encoding='utf-8'))
        rec_blocked = RuntimeCheckpointRecorder(self.store, ('estate', 'mail', 'roam'), 'abcd1234abcd1234')
        self.assertTrue(rec_blocked.try_begin())
        try:
            gw = ActionGateway(SimpleNamespace(), self.journal)
            rep_blocked = DailyOrchestrator(
                SimpleNamespace(),
                [_ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产'))],
                gw, config={'自动执行授权': True}, lease_manager=WindowLeaseManager(),
            ).run()
            self.assertEqual(rep_blocked.overall_status, 'uncertain')
            # 未进入租约执行，不调用 activate -> save 拒绝覆盖有效旧断点
            self.assertFalse(rec_blocked.save(rep_blocked))
        finally:
            rec_blocked.close()
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf-8')), saved_before_retry)
        self.assertTrue(self.journal.has_pending())

    def test_config_and_spending_digest_and_cross_cycle_or_unknown_evidence_block_resume(self):
        """保存端与预览端默认共用消费设置摘要；任一消费授权变动两端同步识别，未选追加不误伤，缺依据不可续跑。"""
        from src import daily_resume_dialog as rdialog

        base_cfg = {
            '城市地产': True, '邮件': True, '自动历练': True, '允许消耗精力领奖': False,
            '每日送礼': True, '每天送几个人': 1, '每人送几件': 3,
            '礼物不够就去买': False, '先买哪种': '好感加得多的',
            '古董币至少留多少': 0, '最多花多少古董币': 0,
            '只送给这些人': [], '不送这些人': [], '不喜欢的也送': False,
            '跨任务共享预算': False, '共享精力上限': 0, '共享精力预留': 0,
            '共享空闲行程上限': 0, '共享空闲行程预留': 0,
            '咖啡工坊': True, '希尔伯特旅馆': True, '速清空闲行程': True,
            '红藤秘弈': False, '自动刷狼人': True,
            '保存执行报告': False, '总超时（秒）': 600,
            # 非白名单敏感字段不得污染摘要也不得落盘
            'account': 'alice@example.com', 'uid': '99887766',
        }
        base_extras = {
            'extra_coffee': {'领取次数': 0},
            'extra_hotel': {
                '刷取次数': 1, '自动领取宝箱奖励': False, '领奖倍率': '单倍领取',
                '四层速刷': False, '自动点会员特权': True,
            },
            'extra_idle': {'消耗模式': '部分', '部分领取次数': 1},
            'extra_vine': {'领取次数': 0},
            'extra_street': {'领取次数': 0, '抓几个就停': 3},
        }

        order1, d1 = plan_order_and_digest(base_cfg, extra_configs=base_extras)
        dlg_order1, dlg_d1 = rdialog.current_order_and_digest(base_cfg, extra_configs=base_extras)
        self.assertEqual((order1, d1), (dlg_order1, dlg_d1))

        # 改变未勾选追加玩法（红藤秘弈=False；或关闭旅馆后改自动点会员特权）与非白名单字段，不得误伤本轮摘要
        _, d_unselected = plan_order_and_digest(
            {**base_cfg, 'account': 'bob@example.com', 'uid': '11223344'},
            extra_configs={**base_extras, 'extra_vine': {'领取次数': 5}},
        )
        self.assertEqual(d1, d_unselected)

        no_hotel_cfg = {**base_cfg, '希尔伯特旅馆': False}
        _, d_no_hotel_on = plan_order_and_digest(no_hotel_cfg, extra_configs=base_extras)
        _, d_no_hotel_off = plan_order_and_digest(
            no_hotel_cfg,
            extra_configs={**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '自动点会员特权': False}},
        )
        self.assertEqual(d_no_hotel_on, d_no_hotel_off)
        self.assertEqual(
            rdialog.current_order_and_digest(no_hotel_cfg, extra_configs=base_extras),
            rdialog.current_order_and_digest(
                no_hotel_cfg,
                extra_configs={**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '自动点会员特权': False}},
            ),
        )

        # 每一项消费授权、共享预算、旅馆宝箱/倍率与已选追加玩法变化，保存端与预览端必须同步改变且保持一致
        for label, changed_cfg, changed_extra in (
            ('礼物自动购买切换', {**base_cfg, '礼物不够就去买': True}, base_extras),
            ('送礼金额上限变更', {**base_cfg, '最多花多少古董币': 5000}, base_extras),
            ('送礼古董币预留变更', {**base_cfg, '古董币至少留多少': 2000}, base_extras),
            ('送礼对象名单变更', {**base_cfg, '只送给这些人': ['汀思黎']}, base_extras),
            ('历练精力领奖授权切换', {**base_cfg, '允许消耗精力领奖': True}, base_extras),
            ('共享预算开关切换', {**base_cfg, '跨任务共享预算': True}, base_extras),
            ('共享精力上限变更', {**base_cfg, '共享精力上限': 120}, base_extras),
            ('共享精力预留变更', {**base_cfg, '共享精力预留': 60}, base_extras),
            ('共享空闲行程上限变更', {**base_cfg, '共享空闲行程上限': 40}, base_extras),
            ('共享空闲行程预留变更', {**base_cfg, '共享空闲行程预留': 20}, base_extras),
            ('咖啡领取次数变更', base_cfg, {**base_extras, 'extra_coffee': {'领取次数': 2}}),
            ('旅馆自动领取宝箱切换', base_cfg, {**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '自动领取宝箱奖励': True}}),
            ('旅馆领奖倍率变更', base_cfg, {**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '领奖倍率': '双倍领取'}}),
            ('旅馆刷取次数变更', base_cfg, {**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '刷取次数': 3}}),
            ('旅馆四层速刷切换', base_cfg, {**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '四层速刷': True}}),
            ('旅馆自动点会员特权切换', base_cfg, {**base_extras, 'extra_hotel': {**base_extras['extra_hotel'], '自动点会员特权': False}}),
            ('速清消耗模式切换', base_cfg, {**base_extras, 'extra_idle': {'消耗模式': '全部', '部分领取次数': 1}}),
            ('速清部分领取次数变更', base_cfg, {**base_extras, 'extra_idle': {'消耗模式': '部分', '部分领取次数': 3}}),
            ('狼人领取次数变更', base_cfg, {**base_extras, 'extra_street': {'领取次数': 2, '抓几个就停': 3}}),
        ):
            with self.subTest(label=label):
                o_rt, d_rt = plan_order_and_digest(changed_cfg, extra_configs=changed_extra)
                o_dlg, d_dlg = rdialog.current_order_and_digest(changed_cfg, extra_configs=changed_extra)
                self.assertEqual((o_rt, d_rt), (o_dlg, d_dlg))
                self.assertNotEqual(d1, d_rt)

        # 默认保存（关闭保存执行报告、缺账号、缺周期、缺预算）-> 断点可落盘且无敏感信息，preview_resume 不可续跑
        rec = RuntimeCheckpointRecorder(self.store, order1, d1)
        self.assertTrue(rec.try_begin())
        try:
            rep = DailyReport.create()
            rep.modules.append(_ok_result('estate', '城市地产'))
            rep.finish('partial')
            self.assertTrue(rec.on_progress(rep, activated=True))
        finally:
            rec.close()
        raw_text = self.store.path.read_text(encoding='utf-8')
        for forbidden in ('alice@example.com', '99887766', '礼物不够就去买', '共享精力上限'):
            self.assertNotIn(forbidden, raw_text)
        loaded = self.store.load()
        pv = preview_resume(
            loaded,
            current_cycle_key='',
            current_account_digest='',
            current_config_digest=d1,
            current_order=order1,
            journal=self.journal,
        )
        self.assertFalse(pv.can_resume)
        self.assertEqual(pv.reason_code, 'cycle_changed')

    def test_between_task_exit_extras_and_stop_reason_classification(self):
        """模块间退出、追加任务逐项确认与中途停手原因归类。"""
        class TaskDisabledException(Exception):
            pass

        class FinishedException(Exception):
            pass

        self.assertEqual(stop_reason_for(None, exc=TaskDisabledException()), 'task_disabled')
        self.assertEqual(stop_reason_for(None, exc=FinishedException()), 'exiting')

        # 追加任务逐项确认落盘
        hotel = '希尔伯特旅馆'
        bounty = '自动悬赏'
        cfg = {'邮件': True, hotel: True, bounty: True, '保存执行报告': False}
        order, digest = plan_order_and_digest(cfg)
        rec = RuntimeCheckpointRecorder(self.store, order, digest)
        self.assertTrue(rec.try_begin())
        self.addCleanup(rec.close)

        rep = DailyReport.create().finish('completed')
        rep.modules.append(_ok_result('mail', '邮件'))
        self.assertTrue(rec.on_progress(rep, activated=True))

        # 模拟追加任务 1 完成、追加任务 2 前 F10 停手
        class DummyExtra:
            def __init__(self, key, outcome):
                self.__class__ = type(extras.TASKS[key], (DummyExtra,), {})
                self.outcome, self.within, self._end = None, None, outcome

            def run(self):
                if callable(self._end):
                    self._end(self)
                else:
                    self.outcome = self._end

        def f10_extra(t):
            INTERRUPTIONS.hard_stop = '已按 F10 停止'
            t.outcome = Failure('任务', '步骤', Kind.TAKEOVER, '已按 F10 停止')
            raise RuntimeError('已按 F10 停止')

        daily = SimpleNamespace(
            executor=SimpleNamespace(onetime_tasks=[
                DummyExtra(hotel, Failure('旅馆', '结算', Kind.FINISHED, '完成')),
                DummyExtra(bounty, f10_extra),
            ]),
            manual_daily=True, info={}, running=True, config=cfg, check_runtime=MagicMock(),
        )
        daily.info_set = daily.info.__setitem__
        daily_order.forget(daily)
        daily_order.follow(daily, rep, [SimpleNamespace(module_id='mail')])
        with patch.object(extras, 'go_home'):
            done = extras.run(daily, rep, [hotel, bounty])
        self.assertFalse(done)
        self.assertTrue(rec.on_progress(rep, activated=True))

        cp = self.store.load()
        self.assertEqual(cp.stop_reason, 'f10')
        self.assertEqual({i.module_id: i.state for i in cp.items}, {
            'mail': 'done',
            'extra_hotel': 'done',
            'extra_bounty': 'failed',
        })


@unittest.skipUnless(HAS_OK, '需要 OK 和 Qt')
class DailyRuntimeEndToEndPreviewTests(unittest.TestCase):
    """临时目录完整链路：真实 DailyUnifiedTask 配置与入口 → 保存断点 → 重启重载 → #418 预览与 Overview。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def _checkpoint_task(self):
        from ok.util.config import Config
        from src.tasks import DailyUnifiedTask as mod

        self.enterContext(patch.object(Config, 'config_folder', str(self.tmp)))
        self.enterContext(patch.object(mod.og, 'my_app', MagicMock(), create=True))
        self.enterContext(patch.object(mod, 'ActionJournal', self._journal))
        self.enterContext(patch.object(extras, 'go_home', return_value=None))
        executor = MagicMock(exit_event=MagicMock(is_set=lambda: False), exit_after_task=False)
        task = mod.DailyUnifiedTask(executor=executor, app=None)
        task.load_config()
        for label in daily_order.KEYS.values():
            if label in task.config:
                task.config[label] = False
        for key, value in {
            '保存执行报告': False, '城市地产': True, '自动执行授权': True, '跨任务共享预算': True,
            '共享精力上限': 30, '共享精力预留': 0, '共享空闲行程上限': 40, '共享空闲行程预留': 0,
        }.items():
            task.config[key] = value
        return task

    def _journal(self):
        return ActionJournal(self.tmp / 'daily-pending.json', self.tmp / 'estate-pending.txt')

    def test_goal_checkpoint_names_the_choice_before_entry_and_afterwards(self):
        from src.daily_flow.modules import daily_training as daily, training_goal as goal, training_run as tr
        task = self._checkpoint_task()
        task.config.update({'城市地产': False, '自动历练': True, goal.GOAL: True, tr.ALLOW: True})
        store = CheckpointStore(self.tmp / 'daily-resume.json')
        titles = []

        def train(*args, target, receipt, **kwargs):
            titles.append(store.load().items[0].title)
            receipt.verified = receipt.submitted = receipt.exited = True
            return '已核验'

        def prepare(*args):
            task._daily_simple_confirmed = True

        with patch.object(task, 'prepare_daily', prepare), patch.object(daily.battle_mode, 'available', return_value=True), \
                patch.object(goal, 'choose', return_value='纯化实验'), patch.object(tr, 'run_training', train), \
                patch.object(daily, '_back_in_world', return_value=True):
            task.run()
        saved = store.load()
        preview = preview_resume(saved, current_cycle_key=saved.cycle_key, current_account_digest=saved.account_digest,
                                 current_config_digest=saved.config_digest, journal=self._journal())
        self.assertEqual(titles, ['历练 · 按培养目标 · 纯化实验'])
        self.assertEqual(preview.done[0].title, titles[0])
        self.assertEqual(task.daily_report.modules[0].title, titles[0])
        self.assertIn('纯化实验', daily_order.progress(task)['自动历练'][1])

    def test_daily_gifts_use_only_their_own_purchase_limit_and_reserve(self):
        from src.daily_flow.modules import gift, gift_plan as rules, gift_ui as ui

        task = self._checkpoint_task()
        task.config.update({'城市地产': False, rules.ENABLED: True, '共享精力上限': 0, '共享空闲行程上限': 0})
        good = rules.Good('永生花束', 10000)
        point = (3, 4)
        self.enterContext(patch.object(ui, 'find', return_value=point))
        self.enterContext(patch.object(ui, 'goods', return_value=((good, point),)))
        self.enterContext(patch.object(ui, 'order', return_value=ui.Order(good.name, 1, good.price, point)))
        self.enterContext(patch.object(ui, 'received', return_value=True))
        self.enterContext(patch.object(ui, 'companion', return_value='甲'))

        def serve(run):
            run.frame, run.back = lambda: None, lambda: None
            run.click = lambda name, point: clicks.append(name)

            def refill(name, need, notes):
                run.restock([good.name], need)

            def give(name, page, cards, want):
                run.given[name] = len(cards)
                return page

            run.give, run.refill = give, refill
            run.serve('甲', ui.GiftPage(3, 12, cards), 3, [])
            spent.append(run.spent)
            return run.summary()

        task.sleep = MagicMock()
        self.enterContext(patch.object(gift.GiftRun, 'run', serve))
        self.enterContext(patch.object(gift, 'monotonic', side_effect=iter(range(10000))))
        self.enterContext(patch.object(ui, 'coins', lambda *_: 30000 - clicks.count('buy') * good.price))
        for buy, stock, limit, reserve, purchases in (
                (False, 0, 30000, 0, 0), (True, 3, 30000, 0, 0),
                (True, 0, 10000, 0, 1), (True, 0, 30000, 20000, 1), (True, 0, 9999, 0, 0)):
            with self.subTest(buy=buy, stock=stock, limit=limit, reserve=reserve):
                clicks, spent = [], []
                cards = (ui.Card(point, True, True),) * stock
                task.config.update({rules.BUY: buy, rules.LIMIT: limit, rules.RESERVE: reserve})
                task.run()
                self.assertEqual('trade' in clicks, buy and not stock)
                self.assertEqual(clicks.count('buy'), purchases)
                self.assertEqual(spent, [purchases * good.price])
                self.assertFalse(self._journal().for_module('gift').has_pending())
                saved = CheckpointStore(self.tmp / 'daily-resume.json').load()
                self.assertEqual((saved.budget.energy_used, saved.budget.idle_trip_used), (0, 0))

    def test_hotel_chests_after_invalid_and_legacy_daily_settings(self):
        from src.daily_flow.modules import hotel_reward as reward
        from src.tasks import CombatTask, HotelTask
        from tests.test_hotel_reward import SINGLE, DOUBLE, offer, GOT

        task = self._checkpoint_task()
        task.config.update({'城市地产': False, '希尔伯特旅馆': True, '共享精力上限': -1})
        hotel = HotelTask.HotelTask(executor=task.executor, app=None)
        hotel.load_config()
        hotel.config['自动领取宝箱奖励'] = True
        task.executor.onetime_tasks = [hotel]
        self.enterContext(patch.object(CombatTask, 'ActionJournal', self._journal))
        self.enterContext(patch.object(reward, 'popup', lambda frame, task: 'energy' in frame))
        self.enterContext(patch.object(reward, '_text', lambda frame, task, box: frame.get(box, '')))
        self.enterContext(patch.object(reward, 'energy', lambda frame, task: reward.parse_balance(frame.get('energy', ''))))
        hotel.sleep = MagicMock()
        clicks, costs = [], []

        def click(label, point, guard):
            guard()
            clicks.append(label)

        def chest(native, lease, journal):
            pages = iter([page]*3 + [GOT, GOT])
            cost, note = reward.claim_once(hotel, SimpleNamespace(click_client=click), journal,
                                           lambda: next(pages, {}), lease.assert_valid)
            costs.append(cost)
            return note or '已点击退房结算页退出，住宿激励已领取 1 次，未重新挑战。'

        self.enterContext(patch.object(hotel, 'run_flow', chest))
        with self.assertRaises(ValueError):
            task.run()
        self.assertFalse(costs)
        self.assertFalse((self.tmp / 'daily-resume.json').exists())
        for limit, multiple, page, expected in (
                (120, SINGLE, offer(180, price=''), 0), (60, DOUBLE, offer(180), None),
                (60, SINGLE, offer(180), 60), (120, DOUBLE, offer(180), 120),
                (0, SINGLE, offer(180), None), (None, SINGLE, offer(180), 60)):
            with self.subTest(limit=limit, multiple=multiple, expected=expected):
                if limit is None:
                    task.config.pop('跨任务共享预算')
                else:
                    task.config['共享精力上限'] = limit
                hotel.config['领奖倍率'] = multiple
                clicks.clear()
                costs.clear()
                task.run()
                self.assertEqual(costs, [expected])
                self.assertEqual(clicks, ['hotel_' + multiple] if expected else [])
                self.assertIsNone(hotel.within)
                saved = CheckpointStore(self.tmp / 'daily-resume.json').load()
                if limit is None:
                    self.assertIsNone(task.shared_budget)
                    self.assertFalse(saved.budget.confirmed)
                    self.assertIsNone(saved.budget.energy_remaining)
                else:
                    self.assertEqual(saved.budget.energy_used, expected or 0)
                    self.assertEqual(saved.budget.energy_remaining, limit - (expected or 0))

    def test_coffee_interrupt_then_resume_vine_with_only_ten_trips(self):
        from ok.task.exceptions import FinishedException
        from src.daily_flow.daily_resume import decide_resume
        from src.daily_flow.modules import coffee_reward as coffee, vine_reward as vine
        from src.daily_flow.reward_budget import SharedBudget, ResourceBudget
        from tests.test_daily_extras import Extra, ending, COFFEE, VINE
        from tests.test_shared_activity import preview

        task = self._checkpoint_task()
        task.config.update({'城市地产': False, COFFEE: True, VINE: True, '共享空闲行程预留': 70})
        clicks, ran = [], []

        def click(name, point, guard):
            guard()
            clicks.append(name)

        native = SimpleNamespace(click_client=click)
        lease = MagicMock(spec=['assert_valid'])

        def first(extra):
            extras.notify_started(extra)
            ready = coffee.Reward('ready', 100, 300, 20, (1298, 990), 0)
            paid = coffee.Reward('paid', 80, 300, 0, None, 20000)
            read = MagicMock(side_effect=[ready]*3 + [paid]*2)
            coffee.claim_once(extra, native, lease, self._journal(), read, task.check_runtime, 20)
            extra.outcome = ending(Kind.FINISHED)

        def interrupt(extra):
            raise FinishedException()

        def second(extra):
            paid = vine.Reward('paid', '竞秘胜利', 70, 300, shares=2)
            read = MagicMock(side_effect=[preview(3)]*3 + [preview(2)]*2 + [paid]*2)
            vine.claim_once(extra, native, lease, self._journal().for_module('vine'),
                            read, task.check_runtime, 15)
            extra.outcome = ending(Kind.FINISHED)

        cafe, game = Extra(COFFEE, ran, first), Extra(VINE, ran, interrupt)
        for extra in (cafe, game):
            extra.config = {'领取次数': 3}
            extra.sleep, extra.info_set = MagicMock(), MagicMock()
        task.executor.onetime_tasks = [cafe, game]
        identity = SimpleNamespace(account_digest='account_hash', cycle_key='day')
        with patch('src.daily_checkpoint_context.read_bound_identity', return_value=identity), \
                self.assertRaises(FinishedException):
            task.run()
        saved = CheckpointStore(self.tmp / 'daily-resume.json').load()
        self.assertEqual([i.state for i in saved.items], ['done', 'not_started'])
        self.assertEqual((saved.budget.idle_trip_used, saved.budget.idle_trip_remaining), (20, 10))
        self.assertIsNone(game.within)

        # 断点只存汇总。另给已核对的逐笔记录，按续跑计划手动交给追加入口。
        records = task.shared_budget.idle_trip.snapshot()
        task.shared_budget = SharedBudget.start(task.config)
        trips = task.shared_budget.idle_trip = ResourceBudget.resume(records)
        token = records['entries'][0][0]
        self.assertFalse(trips.confirm(token, balance=80, verified=True))
        self.assertFalse(trips.begin(token, 5, balance=80, authorized=15))
        order, digest = plan_order_and_digest(task.config, daily=task)
        plan = decide_resume(saved, mode='resume', current_order=order, current_config_digest=digest,
                             current_cycle_key='day', current_account_digest='account_hash', journal=self._journal(),
                             current_budget=task.shared_budget, current_config=task.config)
        self.assertEqual(plan.runnable_module_ids, ('extra_vine',))
        self.assertEqual((plan.budget.idle_trip_used, plan.steps[-1].budget_remaining), (20, 10))
        game.end = second
        keys = [daily_order.KEYS[key] for key in plan.runnable_module_ids]
        self.assertTrue(extras.run(task, DailyReport.create().finish('completed'), keys))
        self.assertEqual(ran, [COFFEE, VINE, VINE])
        self.assertEqual(clicks, ['coffee_claim', 'vine_minus', 'vine_claim'])
        self.assertEqual((trips.spent, trips.remaining, trips.balance), (30, 10, 70))
        self.assertEqual(trips.available(balance=70, authorized=15), 0)
        self.assertFalse(task.shared_budget.locked)
        self.assertIsNone(game.within)

    def test_reentry_before_first_save_cannot_reset_the_active_budget(self):
        task = self._checkpoint_task()
        budgets = []

        def spend(t, lease, actions):
            original = t.shared_budget
            self.assertTrue(original.energy.begin('test', 30, balance=120, authorized=30))
            self.assertTrue(original.energy.confirm('test', balance=90, verified=True))
            budgets.append(original)
            t.run()
            return _ok_result('estate', '城市地产')

        module = _ScriptModule('estate', '城市地产', '城市地产', 10, spend)
        with patch.object(task, 'build_modules', return_value=[module]) as build, patch.object(task, 'log_warning') as warn:
            task.run()
        warn.assert_called_once()
        self.assertEqual(len(budgets), 1)
        saved = CheckpointStore(self.tmp / 'daily-resume.json').load()
        self.assertEqual((saved.budget.energy_used, saved.budget.energy_remaining), (30, 0))
        self.assertIs(task.shared_budget, budgets[0])
        self.assertEqual((task.shared_budget.energy_used, task.shared_budget.energy_remaining), (30, 0))
        build.assert_called_once()

    def test_initialization_error_releases_the_round_without_writing(self):
        task = self._checkpoint_task()
        with patch.object(task, 'build_modules', side_effect=RuntimeError('初始化失败')):
            with self.assertRaisesRegex(RuntimeError, '初始化失败'):
                task.run()
        self.assertFalse((self.tmp / 'daily-resume.json').exists())
        next_run = create_recorder_for_task(task, task.config)
        self.addCleanup(next_run.close)
        self.assertTrue(next_run.try_begin())

    def test_first_extra_interrupted_after_charge_preserves_budget_but_busy_preserves_file(self):
        from ok.task.exceptions import FinishedException
        from src.tasks import ActivityTask
        from src.daily_flow.actions import acquire_window_lease

        task = self._checkpoint_task()
        module = _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产'))
        with patch.object(task, 'build_modules', return_value=[module]):
            task.run()
        path = self.tmp / 'daily-resume.json'
        before = path.read_bytes()
        task.config['城市地产'] = False
        task.config['咖啡工坊'] = True
        coffee = ActivityTask.CoffeeTask(executor=task.executor, app=None)
        coffee.load_config()
        coffee.config['领取次数'] = 1
        task.executor.onetime_tasks = [task, coffee]
        self.enterContext(patch.object(task, 'build_modules', return_value=[]))
        self.enterContext(patch.object(ActivityTask, 'ActionJournal', self._journal))

        def spend_then_exit(*args):
            account = task.shared_budget.idle_trip
            self.assertTrue(account.begin('test', 10, balance=80, authorized=10))
            self.assertTrue(account.confirm('test', balance=70, verified=True))
            raise FinishedException()

        with patch.object(ActivityTask, 'run_activity', side_effect=spend_then_exit) as play:
            with self.subTest('未取得追加任务租约'), acquire_window_lease():
                task.run()
                play.assert_not_called()
                self.assertEqual(path.read_bytes(), before)
            with self.subTest('已取得租约并核验消费，中断时还未返回结果'):
                with self.assertRaises(FinishedException):
                    task.run()
                play.assert_called_once()
                saved = CheckpointStore(path).load()
                self.assertEqual((saved.budget.idle_trip_used, saved.budget.idle_trip_remaining), (10, 30))
                self.assertEqual(saved.stop_reason, 'exiting')
                self.assertEqual(saved.order, ('extra_coffee',))
                self.assertNotEqual(saved.items[0].state, 'done')

    def test_disabled_estate_record_archived_before_selected_items(self):
        from tests.test_daily_extras import Extra, IDLE, HOTEL, ending
        task = self._checkpoint_task()
        task.config.update({'城市地产': False, '邮件': True, IDLE: True, HOTEL: True})
        estate = self._journal().for_module('estate')
        estate.begin_estate('当前可领取')
        raw = estate.path.read_bytes()
        calls = []
        task.executor.onetime_tasks = [Extra(key, calls, ending(Kind.FINISHED)) for key in (IDLE, HOTEL)]
        mail = _ScriptModule('mail', '邮件', '邮件', 30, lambda *_: _ok_result('mail', '邮件'))
        with patch.object(task, 'build_modules', return_value=[mail]):
            task.run()
        self.assertEqual(calls, [IDLE, HOTEL])
        self.assertIn('完成', task.info['任务结果'])
        self.assertFalse(estate.path.exists())
        self.assertIn(raw, [p.read_bytes() for p in (self.tmp / 'pending-archive').glob('*.json')])

    def test_first_extra_covers_task_disabled_f10_pending_and_preexisting_pending_protection(self):
        """仅勾选追加任务全场景补齐：开跑前待核保旧断点、TaskDisabledException、F10、待核落盘与待核+中断及 #484 重启防清零。"""
        from ok.task.exceptions import FinishedException, TaskDisabledException
        from src import daily_resume_dialog as rdialog
        from src.daily_flow import reward_budget
        from src.tasks import ActivityTask

        task = self._checkpoint_task()
        seed_mod = _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产'))
        with patch.object(task, 'build_modules', return_value=[seed_mod]):
            task.run()
        path = self.tmp / 'daily-resume.json'
        seed_bytes = path.read_bytes()

        task.config['城市地产'] = False
        task.config['咖啡工坊'] = True
        task.config['红藤秘弈'] = True
        coffee = ActivityTask.CoffeeTask(executor=task.executor, app=None)
        coffee.load_config()
        coffee.config['领取次数'] = 1
        vine_ran = [0]

        class VineTask:
            config = {'领取次数': 1}
            will_claim = ActivityTask.VineTask.will_claim

            def run(self):
                vine_ran[0] += 1
                self.outcome = Failure('红藤秘弈', '完成', Kind.FINISHED, '完成')

        task.executor.onetime_tasks = [task, coffee, VineTask()]
        self.enterContext(patch.object(task, 'build_modules', return_value=[]))
        self.enterContext(patch.object(ActivityTask, 'ActionJournal', self._journal))

        # 1. 只选追加任务，先收起旧记录，再按本轮行程额度执行。
        coffee_plan = ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '咖啡领奖待核', mutating=True)
        pre_journal = self._journal().for_module('coffee')
        pre_journal.begin(coffee_plan)
        pre_pending_bytes = pre_journal.path.read_bytes()
        with patch.object(ActivityTask, 'run_activity', return_value='到达结算页，未领奖') as play:
            task.run()
            play.assert_called_once()
        self.assertEqual(vine_ran[0], 1)
        vine_ran[0] = 0
        self.assertFalse(task.shared_budget.locked)
        self.assertFalse(pre_journal.path.exists())
        self.assertIn(pre_pending_bytes, [p.read_bytes() for p in (self.tmp / 'pending-archive').glob('*.json')])

        # 2. 取得租约并核验消费 10/40 后抛 TaskDisabledException -> 落盘已用 10/剩 30、stop_reason=task_disabled、不为 done
        def spend_then_disable(*args):
            account = task.shared_budget.idle_trip
            self.assertTrue(account.begin('t-dis', 10, balance=80, authorized=10))
            self.assertTrue(account.confirm('t-dis', balance=70, verified=True))
            raise TaskDisabledException()

        with patch.object(ActivityTask, 'run_activity', side_effect=spend_then_disable), \
             patch.object(task, 'claim_again') as claim_mock:
            with self.assertRaises(TaskDisabledException):
                task.run()
            claim_mock.assert_not_called()
        self.assertEqual(vine_ran[0], 0)
        cp_dis = CheckpointStore(path).load()
        self.assertEqual((cp_dis.budget.idle_trip_used, cp_dis.budget.idle_trip_remaining), (10, 30))
        self.assertEqual(cp_dis.stop_reason, 'task_disabled')
        self.assertEqual({i.module_id: i.state for i in cp_dis.items}['extra_coffee'], 'not_started')

        # 联合 #484 重启防清零：重启新建空白 SharedBudget 不得清零已用 10 或放行消费
        blank_sb = reward_budget.SharedBudget.start(task.config)
        model_blank = rdialog.inspect_resume(
            CheckpointStore(path),
            current_order=cp_dis.order, current_config_digest=cp_dis.config_digest, current_config=task.config,
            current_cycle_key='2026-12-26', current_account_digest='acct_1',
            current_budget=blank_sb, journal=self._journal(),
        )
        self.assertEqual(model_blank.effective_budget.source, 'restart_reset_blocked')
        self.assertEqual(model_blank.effective_budget.idle_trip_used, 10)
        self.assertFalse(model_blank.can_execute_spending)
        self.assertFalse(model_blank.auto_start)

        # 3. 取得租约并核验消费 10/40 后触发 F10 硬停 -> 落盘已用 10/剩 30、stop_reason=f10、禁后续追加与补领
        def spend_then_f10(*args):
            account = task.shared_budget.idle_trip
            self.assertTrue(account.begin('t-f10', 10, balance=80, authorized=10))
            self.assertTrue(account.confirm('t-f10', balance=70, verified=True))
            hard_stop('按住 F10，停止本次前台操作')
            return '已按 F10 停止'

        with patch.object(ActivityTask, 'run_activity', side_effect=spend_then_f10), \
             patch.object(task, 'claim_again') as claim_mock:
            try:
                task.run()
            finally:
                INTERRUPTIONS.clear()
            claim_mock.assert_not_called()
        self.assertEqual(vine_ran[0], 0)
        cp_f10 = CheckpointStore(path).load()
        self.assertEqual((cp_f10.budget.idle_trip_used, cp_f10.budget.idle_trip_remaining), (10, 30))
        self.assertEqual(cp_f10.stop_reason, 'f10')
        self.assertNotEqual({i.module_id: i.state for i in cp_f10.items}['extra_coffee'], 'done')

        # 本次提交与预算是同一笔，确认回到大世界后，落盘扣足 20，红藤接着跑。
        def unclear_charge(t, native, lease, journal, *rest):
            token = journal.begin(coffee_plan)
            self.assertTrue(task.shared_budget.idle_trip.begin(token, 20, balance=80, authorized=20))
            journal.mark_uncertain(token, '没看清')
            return '领奖结果不明，保留待核验记录'

        with patch.object(ActivityTask, 'run_activity', side_effect=unclear_charge), patch.object(task, 'claim_again'):
            task.run()
        saved = CheckpointStore(path).load()
        self.assertEqual((vine_ran[0], saved.budget.idle_trip_used, saved.budget.idle_trip_remaining), (1, 20, 20))
        self.assertFalse(saved.budget.locked or self._journal().scoped_records())
        vine_ran[0] = 0

        # 4. 取得租约并核验消费 10/40 后写入真实待核记录（正常返回 UNCERTAIN）-> 锁预算、记 pending_locked、保留待核文件、禁后续追加与补领
        def spend_then_pending(t, native, lease, journal, *rest):
            account = task.shared_budget.idle_trip
            self.assertTrue(account.begin('t-pend', 10, balance=80, authorized=10))
            self.assertTrue(account.confirm('t-pend', balance=70, verified=True))
            journal.begin(coffee_plan)
            return '领奖结果不明，保留待核验记录'

        with patch.object(ActivityTask, 'run_activity', side_effect=spend_then_pending), \
             patch.object(task, 'claim_again') as claim_mock:
            task.run()
            claim_mock.assert_not_called()
        self.assertEqual(vine_ran[0], 0)
        pending_file = self.tmp / 'daily-pending-coffee.json'
        self.assertTrue(pending_file.is_file())
        cp_pend = CheckpointStore(path).load()
        self.assertTrue(cp_pend.budget.locked)
        self.assertFalse(cp_pend.budget.confirmed)
        self.assertEqual(cp_pend.budget.idle_trip_used, 10)
        self.assertIsNone(cp_pend.budget.idle_trip_remaining)
        self.assertEqual(cp_pend.stop_reason, 'pending_locked')
        self.assertEqual({i.module_id: i.state for i in cp_pend.items}['extra_coffee'], 'pending')

        model_pend = rdialog.inspect_resume(
            CheckpointStore(path),
            current_order=cp_pend.order, current_config_digest=cp_pend.config_digest, current_config=task.config,
            current_cycle_key='2026-12-26', current_account_digest='acct_1',
            current_budget=reward_budget.SharedBudget.start(task.config), journal=self._journal(),
        )
        self.assertFalse(model_pend.can_execute_spending)
        self.assertIn('咖啡工坊', model_pend.pending_titles)
        pending_file.unlink()

        # 5. 取得租约并核验消费 10/40 后写入真实待核记录并紧接抛 FinishedException / TaskDisabledException -> 保留已用、锁预算、保留待核文件
        for exc_cls, expected_reason in ((FinishedException, 'exiting'), (TaskDisabledException, 'task_disabled')):
            with self.subTest(exc=exc_cls.__name__):
                def spend_pending_then_raise(t, native, lease, journal, *rest, _exc=exc_cls):
                    account = task.shared_budget.idle_trip
                    self.assertTrue(account.begin('t-pr', 10, balance=80, authorized=10))
                    self.assertTrue(account.confirm('t-pr', balance=70, verified=True))
                    journal.begin(coffee_plan)
                    raise _exc()

                with patch.object(ActivityTask, 'run_activity', side_effect=spend_pending_then_raise):
                    with self.assertRaises(exc_cls):
                        task.run()
                self.assertTrue(pending_file.is_file())
                cp_pr = CheckpointStore(path).load()
                self.assertTrue(cp_pr.budget.locked)
                self.assertFalse(cp_pr.budget.confirmed)
                self.assertEqual(cp_pr.budget.idle_trip_used, 10)
                self.assertIsNone(cp_pr.budget.idle_trip_remaining)
                self.assertEqual(cp_pr.stop_reason, expected_reason)
                pending_file.unlink()

    def test_combat_extra_hotel_notifies_started_only_after_lease_and_saves_charge_on_interrupt(self):
        """CombatTask 子类（HotelTask）仅在取得窗口租约并通过待核检查后激活；消费后中断落盘，单独运行无副作用。"""
        from ok.task.exceptions import TaskDisabledException
        from src.daily_flow.actions import acquire_window_lease
        from src.tasks import CombatTask, HotelTask

        task = self._checkpoint_task()
        task.config['共享精力上限'] = 60
        seed_mod = _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产'))
        with patch.object(task, 'build_modules', return_value=[seed_mod]):
            task.run()
        path = self.tmp / 'daily-resume.json'
        seed_bytes = path.read_bytes()

        task.config['城市地产'] = False
        task.config['希尔伯特旅馆'] = True
        hotel = HotelTask.HotelTask(executor=task.executor, app=None)
        hotel.load_config()
        hotel.config['自动领取宝箱奖励'] = True
        task.executor.onetime_tasks = [task, hotel]
        self.enterContext(patch.object(task, 'build_modules', return_value=[]))
        self.enterContext(patch.object(CombatTask, 'ActionJournal', self._journal))

        def spend_energy_then_disable(native, lease, journal):
            account = task.shared_budget.energy
            self.assertTrue(account.begin('h-1', 60, balance=120, authorized=60))
            self.assertTrue(account.confirm('h-1', balance=60, verified=True))
            raise TaskDisabledException()

        with patch.object(hotel, 'run_flow', side_effect=spend_energy_then_disable) as flow:
            with self.subTest('租约被占保旧断点'), acquire_window_lease():
                task.run()
                flow.assert_not_called()
                self.assertEqual(path.read_bytes(), seed_bytes)
            with self.subTest('拿租约确认消耗 60/60 后 TaskDisabledException 落盘'):
                with self.assertRaises(TaskDisabledException):
                    task.run()
                flow.assert_called_once()
                saved = CheckpointStore(path).load()
                self.assertEqual((saved.budget.energy_used, saved.budget.energy_remaining), (60, 0))
                self.assertEqual(saved.stop_reason, 'task_disabled')
                self.assertEqual(saved.order, ('extra_hotel',))
                self.assertNotEqual(saved.items[0].state, 'done')

        # 独立运行（无父任务 within=None）调用 extras.notify_started 安全无副作用
        with patch.object(hotel, 'run_flow', return_value='旅馆完成') as solo_flow:
            hotel.within = None
            hotel.run()
            solo_flow.assert_called_once()

    def test_real_daily_unified_task_entry_writes_checkpoint_and_protects_negative_cases(self):
        """真实 DailyUnifiedTask.run 入口正反例（不手动调用 on_progress）：落盘、未核验点击、共享预算、中断/F10/待核/窗口未恢复禁追加与补领、未授权/重复启动/过期回调/写失败保旧断点。"""
        from ok.task.exceptions import FinishedException
        from ok.util.config import Config
        from src import daily_resume_dialog as rdialog
        from src.daily_flow.actions import LeaseBusy, default_lease_manager
        from src.daily_flow.failure import Failure, Kind
        from src.overview import Overview
        from src.tasks import DailyUnifiedTask as mod

        journal_factory = lambda: ActionJournal(self.tmp / 'daily-pending.json', self.tmp / 'estate-pending.txt')
        cp_path = self.tmp / 'daily-resume.json'

        with patch.object(Config, 'config_folder', str(self.tmp)), \
             patch.object(mod.og, 'my_app', MagicMock(), create=True), \
             patch.object(mod, 'ActionJournal', journal_factory), \
             patch('src.daily_flow.extras.go_home', return_value=None):
            executor = MagicMock(exit_event=MagicMock(is_set=lambda: False), exit_after_task=False)
            task = mod.DailyUnifiedTask(executor=executor, app=None)
            task.load_config()
            task.config['保存执行报告'] = False
            task.config['城市地产'] = True
            task.config['邮件'] = True
            task.config['侦探行令'] = False
            task.config['城中漫游/足迹'] = False
            for optional_key in ('声望奖励', '成就奖励'):
                if optional_key in task.config:
                    task.config[optional_key] = False
            task.config['跨任务共享预算'] = True
            task.config['共享精力上限'] = 90
            task.config['共享精力预留'] = 0
            task.config['共享空闲行程上限'] = 40
            task.config['共享空闲行程预留'] = 0

            # 1. 正例：通过真实 task.run() 入口自动保存断点（含真实 SharedBudget 消耗），且「已点击零核验」不得记成 done
            def estate_with_budget(t, lease, actions):
                self.assertIsNotNone(t.shared_budget)
                self.assertTrue(t.shared_budget.energy.begin('e-1', 30, balance=120, authorized=30))
                self.assertTrue(t.shared_budget.energy.confirm('e-1', balance=90, verified=True))
                return _ok_result('estate', '城市地产', note=r'OCR原文=账号A UID 9988776655 C:\secret\frame.png')

            mods_pos = [
                _ScriptModule('estate', '城市地产', '城市地产', 10, estate_with_budget),
                _ScriptModule('mail', '邮件', '邮件', 20, lambda *_: ModuleResult(
                    'mail', ModuleStatus.COMPLETED, '邮件', EvidenceLevel.LIVE_PARTIAL,
                    actions=2, verified_actions=0, returned_home=True, note='仅点击未核验')),
            ]
            with patch.object(task, 'build_modules', return_value=mods_pos):
                task.run()
            self.assertTrue(cp_path.is_file())
            raw_text = cp_path.read_text(encoding='utf-8')
            # 用十位数。短的数字会偶尔撞上随机的运行编号。
            for leaked in ('账号A', '9988776655', 'frame.png', self.tmp.name):
                self.assertNotIn(leaked, raw_text)
            cp1 = CheckpointStore(cp_path).load()
            self.assertEqual({i.module_id: i.state for i in cp1.items}, {'estate': 'done', 'mail': 'failed'})
            self.assertTrue(cp1.budget.enabled)
            self.assertEqual((cp1.budget.energy_used, cp1.budget.energy_remaining), (30, 60))

            # 2. 反例：未获运行权（自动执行授权=False、窗口租约被占、预检全局待核）、并发重复启动、过期回调、写失败均不破坏有效旧断点
            saved_before = cp_path.read_text(encoding='utf-8')
            task.config['自动执行授权'] = False
            with patch.object(task, 'build_modules', return_value=mods_pos):
                task.run()
            self.assertEqual(cp_path.read_text(encoding='utf-8'), saved_before)
            task.config['自动执行授权'] = True

            with patch.object(default_lease_manager(), 'acquire', side_effect=LeaseBusy('窗口正忙')), \
                 patch.object(task, 'build_modules', return_value=mods_pos):
                task.run()
            self.assertEqual(cp_path.read_text(encoding='utf-8'), saved_before)

            root_journal = journal_factory()
            root_journal.begin(ActionPlan('estate', 'estate-1', 'city_estate', 'collect_income', '地产待核锁', mutating=True))
            pending_bytes = root_journal.path.read_bytes()
            with patch.object(task, 'build_modules', return_value=mods_pos):
                task.run()
            self.assertEqual(cp_path.read_text(encoding='utf-8'), saved_before)
            self.assertEqual(root_journal.path.read_bytes(), pending_bytes)
            root_journal.path.unlink()

            holder = create_recorder_for_task(task, task.config)
            self.assertTrue(holder.try_begin())
            try:
                with patch.object(task, 'build_modules', return_value=mods_pos):
                    task.run()
                self.assertEqual(cp_path.read_text(encoding='utf-8'), saved_before)
            finally:
                holder.close()

            with patch.object(CheckpointStore, 'save', side_effect=OSError('disk full')), \
                 patch.object(task, 'build_modules', return_value=mods_pos):
                task.run()
            self.assertEqual(cp_path.read_text(encoding='utf-8'), saved_before)

            captured_cb = []
            def capture_cb(t, lease, actions):
                captured_cb.append(t._checkpoint_progress)
                return _ok_result('estate', '城市地产')
            with patch.object(task, 'build_modules', return_value=[
                _ScriptModule('estate', '城市地产', '城市地产', 10, capture_cb),
                _ScriptModule('mail', '邮件', '邮件', 20, lambda *_: _ok_result('mail', '邮件')),
            ]):
                task.run()
            self.assertEqual(len(captured_cb), 1)
            stale_before = cp_path.read_text(encoding='utf-8')
            stale_rep = DailyReport.create().finish('failed')
            stale_rep.modules.append(ModuleResult('estate', ModuleStatus.FAILED, '城市地产', EvidenceLevel.LIVE_PARTIAL))
            captured_cb[0](stale_rep, 'module_done')
            self.assertEqual(cp_path.read_text(encoding='utf-8'), stale_before)

            # 3. 反例：F10、待核未决（UNCERTAIN）、窗口未恢复（not_returned）均禁止追加任务与 claim_again 补领
            task.config['咖啡工坊'] = True
            coffee_ran = [0]

            class CoffeeTask:
                config = {'领取次数': 0}

                def run(self):
                    with default_lease_manager().acquire():
                        extras.notify_started(self)
                        coffee_ran[0] += 1
                        self.outcome = Failure('咖啡工坊', '完成', Kind.FINISHED, '完成')

            executor.onetime_tasks = [task, CoffeeTask()]

            def mail_f10(*_):
                hard_stop('按下 F10，停止本次前台操作')
                return _ok_result('mail', '邮件')

            with patch.object(task, 'build_modules', return_value=[
                _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                _ScriptModule('mail', '邮件', '邮件', 20, mail_f10),
            ]), patch.object(task, 'claim_again', wraps=task.claim_again) as claim_spy:
                try:
                    task.run()
                finally:
                    INTERRUPTIONS.clear()
            self.assertEqual(coffee_ran[0], 0)
            claim_spy.assert_not_called()
            cp_f10 = CheckpointStore(cp_path).load()
            self.assertEqual(cp_f10.stop_reason, 'f10')

            # 直接调用 claim_again 在 F10 / pending / not_returned 状态下也必须拒绝补领
            stopped_rep = DailyReport.create().finish('not_returned')
            stopped_rep.round_stopped = True
            with patch.object(mod, 'DailyOrchestrator') as orch_cls:
                task.claim_again(task.config, stopped_rep)
                orch_cls.assert_not_called()

            # 待核未决（模块写真实待核并返 UNCERTAIN）禁止追加与补领且保留待核文件
            def mail_uncertain(t, lease, actions):
                actions.journal.begin(ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_all', '领取全部邮件', mutating=True))
                return ModuleResult('mail', ModuleStatus.UNCERTAIN, '邮件', EvidenceLevel.LIVE_PARTIAL,
                                    actions=1, verified_actions=0, returned_home=False, note='结果不明')

            with patch.object(task, 'build_modules', return_value=[
                _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                _ScriptModule('mail', '邮件', '邮件', 20, mail_uncertain),
            ]), patch.object(task, 'claim_again') as claim_mock:
                task.run()
            self.assertEqual(coffee_ran[0], 0)
            claim_mock.assert_not_called()
            self.assertTrue((self.tmp / 'daily-pending-mail.json').is_file())
            cp_pend = CheckpointStore(cp_path).load()
            self.assertEqual(cp_pend.stop_reason, 'pending_locked')
            self.assertEqual({i.module_id: i.state for i in cp_pend.items}['mail'], 'pending')
            (self.tmp / 'daily-pending-mail.json').unlink()

            # 窗口未恢复（not_returned）禁止追加与补领
            with patch.object(task, 'build_modules', return_value=[
                _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                _ScriptModule('mail', '邮件', '邮件', 20, lambda *_: ModuleResult(
                    'mail', ModuleStatus.NOT_RETURNED, '邮件', EvidenceLevel.LIVE_PARTIAL,
                    actions=1, verified_actions=1, returned_home=False, note='窗口未恢复')),
            ]), patch.object(task, 'recover_daily', return_value=None), \
                patch.object(task, 'claim_again') as claim_mock:
                task.run()
            self.assertEqual(coffee_ran[0], 0)
            claim_mock.assert_not_called()
            self.assertEqual(CheckpointStore(cp_path).load().stop_reason, 'not_returned')

            # 4. 模块间抛 FinishedException 中途退出：前序已完成进度自动落盘，异常照常上抛
            def mail_exit(*_):
                raise FinishedException()

            with patch.object(task, 'build_modules', return_value=[
                _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                _ScriptModule('mail', '邮件', '邮件', 20, mail_exit),
            ]):
                with self.assertRaises(FinishedException):
                    task.run()
            cp_exit = CheckpointStore(cp_path).load()
            self.assertEqual(cp_exit.stop_reason, 'exiting')
            self.assertEqual({i.module_id: i.state for i in cp_exit.items}['estate'], 'done')

            # 5. 全链路正例（不手动调用 on_progress）：真实 task.run() → 追加任务 → claim_again → 重启读取 → 预览与 Overview
            task.config['城中漫游/足迹'] = True
            roam_runs = [0]

            def roam_script(*_):
                roam_runs[0] += 1
                if roam_runs[0] == 1:
                    return ModuleResult('roam', ModuleStatus.SKIPPED_NO_WORK, '城中漫游/足迹',
                                        EvidenceLevel.LIVE_VERIFIED, returned_home=True, note='首轮无可领')
                return _ok_result('roam', '城中漫游/足迹')

            full_mods = [
                _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                _ScriptModule('mail', '邮件', '邮件', 20, lambda *_: _ok_result('mail', '邮件')),
                _ScriptModule('roam', '城中漫游/足迹', '城中漫游/足迹', 40, roam_script),
            ]
            with patch.object(task, 'build_modules', return_value=full_mods):
                task.run()
            self.assertEqual(coffee_ran[0], 1)
            self.assertEqual(roam_runs[0], 2)  # 首轮 + claim_again 二次补领
            reloaded = CheckpointStore(cp_path).load()
            self.assertEqual({i.module_id: i.state for i in reloaded.items}, {
                'estate': 'done', 'mail': 'done', 'roam': 'done', 'extra_coffee': 'done',
            })
            order_now, digest_now = rdialog.current_order_and_digest(task.config, task=task)
            self.assertEqual((reloaded.order, reloaded.config_digest), (order_now, digest_now))
            model = rdialog.inspect_resume(
                CheckpointStore(cp_path),
                current_order=order_now, current_config_digest=digest_now,
                journal=rdialog.journal_for(cp_path),
            )
            self.assertTrue(model.has_checkpoint)
            self.assertFalse(model.auto_start)
            self.assertIn('咖啡工坊', model.done_titles)
            view = Overview()
            self.addCleanup(view.deleteLater)
            view.pending_journal = rdialog.journal_for(cp_path)
            view.resume_store = CheckpointStore(cp_path)
            view.show_observation(DailyReport.create().finish('completed').to_observation())
            self.app.processEvents()
            self.assertIn('断点恢复预览（只读 · 不自动开跑）', view.toPlainText())

            # 6. 正例：仅勾选追加任务（所有主日常模块关闭）时，追加任务执行完后同样自动保存断点
            task.config['城市地产'] = False
            task.config['邮件'] = False
            task.config['城中漫游/足迹'] = False
            cp_path.unlink()
            with patch.object(task, 'build_modules', return_value=[]):
                task.run()
            self.assertEqual(coffee_ran[0], 2)
            self.assertTrue(cp_path.is_file())
            cp_only_extra = CheckpointStore(cp_path).load()
            self.assertEqual({i.module_id: i.state for i in cp_only_extra.items}, {'extra_coffee': 'done'})

    def test_end_to_end_task_entry_save_restart_reload_and_418_preview_consistency(self):
        """完整链路：真实 DailyUnifiedTask + 模拟输入执行（含关闭保存报告与 claim_again）→ 保存 → 重启读取 → #418 预览与 Overview。"""
        from ok.util.config import Config
        from src import daily_resume_dialog as rdialog
        from src.overview import Overview
        from src.tasks import DailyUnifiedTask as mod

        with patch.object(Config, 'config_folder', str(self.tmp)):
            executor = MagicMock(exit_event=MagicMock(is_set=lambda: False), exit_after_task=False)
            task = mod.DailyUnifiedTask(executor=executor, app=None)
            task.load_config()
            task.config['保存执行报告'] = False
            task.config['城市地产'] = True
            task.config['邮件'] = True
            task.config['声望奖励'] = task.config['成就奖励'] = False
            task.config['城中漫游/足迹'] = True
            task.config['侦探行令'] = False
            task.config['自动历练'] = False

            # 验证与 #418 路径、顺序和摘要口径 100% 一致
            self.assertEqual(checkpoint_path_for(task.config.config_file), rdialog.checkpoint_path_for(task))
            rt_order, rt_digest = plan_order_and_digest(task.config)
            dlg_order, dlg_digest = rdialog.current_order_and_digest(task.config)
            self.assertEqual((rt_order, rt_digest), (dlg_order, dlg_digest))

            rec = create_recorder_for_task(task, task.config)
            self.assertTrue(rec.try_begin())
            try:
                journal = rdialog.journal_for(rec.store.path)
                gw = ActionGateway(task, journal)
                # 模拟执行：城市地产核验完成；邮件部分完成（后模拟 F10 中断）；漫游未开始
                def mail_f10(*_):
                    hard_stop('按下 F10，停止本次前台操作')
                    return ModuleResult('mail', ModuleStatus.PARTIAL, '邮件', EvidenceLevel.LIVE_PARTIAL,
                                        actions=1, verified_actions=1, returned_home=True, note='仅领部分后按 F10')

                modules = [
                    _ScriptModule('estate', '城市地产', '城市地产', 10, lambda *_: _ok_result('estate', '城市地产')),
                    _ScriptModule('mail', '邮件', '邮件', 30, mail_f10),
                    _ScriptModule('roam', '城中漫游/足迹', '城中漫游/足迹', 40, lambda *_: _ok_result('roam', '城中漫游/足迹')),
                ]
                report = DailyOrchestrator(
                    task, modules, gw, config={**task.config, '自动执行授权': True},
                    lease_manager=WindowLeaseManager(),
                ).run()
                self.assertTrue(rec.on_progress(report, activated=True))
            finally:
                rec.close()

            # 模拟重启：使用全新 CheckpointStore 重新读取断点文件，并送入 #418 inspect_resume 与 Overview
            restarted_store = CheckpointStore(self.tmp / 'daily-resume.json')
            reloaded = restarted_store.load()
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded.config_digest, dlg_digest)
            self.assertEqual(reloaded.stop_reason, 'f10')
            self.assertEqual({i.module_id: i.state for i in reloaded.items}, {
                'estate': 'done',
                'mail': 'partial',
                'roam': 'not_started',
            })

            model = rdialog.inspect_resume(
                restarted_store,
                current_order=dlg_order,
                current_config_digest=dlg_digest,
                journal=rdialog.journal_for(restarted_store.path),
            )
            self.assertTrue(model.has_checkpoint)
            self.assertFalse(model.can_resume)             # 缺周期/账号可靠依据，保持只读不可续跑
            self.assertFalse(model.can_execute_spending)   # 缺预算依据，禁止消费
            self.assertFalse(model.auto_start)
            self.assertEqual(model.done_titles, ('城市地产',))
            self.assertEqual(model.recheck_titles, ('邮件',))
            self.assertEqual(model.runnable_titles, ('城中漫游/足迹',))

            view = Overview()
            self.addCleanup(view.deleteLater)
            view.pending_journal = rdialog.journal_for(restarted_store.path)
            view.resume_store = restarted_store
            view.show_observation(report.to_observation())
            self.app.processEvents()
            rendered = view.toPlainText()
            self.assertIn('断点恢复预览（只读 · 不自动开跑）', rendered)
            self.assertIn('已完成（跳过不重做）：城市地产', rendered)
            self.assertIn('需先核清状态：邮件', rendered)
            self.assertIn('城中漫游/足迹', rendered)
            self.assertIn('不会自动开跑', rendered)

    def test_claim_again_updates_checkpoint_for_verified_partial_and_pending_outcomes(self):
        """追加任务后执行 claim_again 二次补领：新领成、部分失败与待核均准确反映到断点。"""
        from ok.util.config import Config
        from src.tasks import DailyUnifiedTask as mod

        with patch.object(Config, 'config_folder', str(self.tmp)):
            executor = MagicMock(exit_event=MagicMock(is_set=lambda: False), exit_after_task=False)
            task = mod.DailyUnifiedTask(executor=executor, app=None)
            task.load_config()
            task.config['保存执行报告'] = False
            task.config['城市地产'] = False
            task.config['邮件'] = True
            task.config['声望奖励'] = task.config['成就奖励'] = False
            task.config['城中漫游/足迹'] = True
            task.config['侦探行令'] = True

            rec = create_recorder_for_task(task, task.config)
            self.assertTrue(rec.try_begin())
            self.addCleanup(rec.close)

            rep = DailyReport.create().finish('completed')
            rep.modules += [
                _ok_result('mail', '邮件'),
                _ok_result('roam', '城中漫游/足迹'),
                ModuleResult('detective', ModuleStatus.SKIPPED_NO_WORK, '侦探行令', EvidenceLevel.LIVE_VERIFIED,
                             returned_home=True, note='首轮无可领'),
            ]
            self.assertTrue(rec.on_progress(rep, activated=True))

            # 模拟 claim_again：漫游二次补领失败降为 PARTIAL，侦探行令二次新领核验完成
            again = DailyReport.create().finish('partial')
            again.modules += [
                ModuleResult('roam', ModuleStatus.FAILED, '城中漫游/足迹', EvidenceLevel.LIVE_PARTIAL,
                             returned_home=True, note='二次补领未认出画面'),
                _ok_result('detective', '侦探行令'),
            ]
            again.returned_home = True
            again.verified_count = 1

            fake_mods = [
                _ScriptModule('roam', '城中漫游/足迹', '城中漫游/足迹', 40, lambda *_: _ok_result('roam', '城中漫游/足迹')),
                _ScriptModule('detective', '侦探行令', '侦探行令', 50, lambda *_: _ok_result('detective', '侦探行令')),
            ]
            with patch.object(task, 'build_modules', return_value=fake_mods), \
                 patch.object(mod, 'DailyOrchestrator', return_value=SimpleNamespace(run=lambda: again)), \
                 patch.object(mod, 'ActionJournal', lambda: ActionJournal(self.tmp / 'daily-pending.json', self.tmp / 'estate-pending.txt')):
                task.claim_again(task.config, rep)
            self.assertTrue(rec.save(rep))

            cp = CheckpointStore(self.tmp / 'daily-resume.json').load()
            self.assertEqual(cp.stop_reason, 'partial')
            self.assertEqual({i.module_id: i.state for i in cp.items}, {
                'mail': 'done',
                'roam': 'partial',
                'detective': 'done',
            })

    def test_real_ok_config_save_restart_preview_spending_guard_and_legacy_checkpoint(self):
        """真实 OK Config 对象（含旅馆/咖啡/速清/狼人）：保存→重启→预览两端一致、消费变动阻断旧授权、旧断点可读、待核与脱敏成立。"""
        from ok.util.config import Config
        from src import daily_resume_dialog as rdialog
        from src.tasks import ActivityTask as act_mod
        from src.tasks import DailyUnifiedTask as daily_mod
        from src.tasks import HotelTask as hotel_mod
        from src.tasks import StreetHuntTask as street_mod

        with patch.object(Config, 'config_folder', str(self.tmp)):
            def build_tasks():
                executor = MagicMock(exit_event=MagicMock(is_set=lambda: False), exit_after_task=False)
                daily = daily_mod.DailyUnifiedTask(executor=executor, app=None)
                hotel = hotel_mod.HotelTask(executor=executor, app=None)
                coffee = act_mod.CoffeeTask(executor=executor, app=None)
                idle = act_mod.CoffeeIdleTask(executor=executor, app=None)
                street = street_mod.StreetHuntTask(executor=executor, app=None)
                for t in (daily, hotel, coffee, idle, street):
                    t.load_config()
                executor.onetime_tasks = [daily, hotel, coffee, idle, street]
                return daily, hotel, coffee, idle, street

            daily, hotel, coffee, idle, street = build_tasks()
            self.assertIsInstance(daily.config, Config)
            self.assertIsInstance(hotel.config, Config)
            self.assertIsInstance(coffee.config, Config)

            # 关闭「保存执行报告」，勾选日常 + 每日送礼 + 旅馆 + 咖啡（使用真实 OK Config 持久化保存）
            daily.config['保存执行报告'] = False
            daily.config['城市地产'] = True
            daily.config['邮件'] = True
            daily.config['自动历练'] = True
            daily.config['允许消耗精力领奖'] = False
            daily.config['每日送礼'] = True
            daily.config['礼物不够就去买'] = False
            daily.config['最多花多少古董币'] = 0
            daily.config['希尔伯特旅馆'] = True
            daily.config['咖啡工坊'] = True
            daily.config['速清空闲行程'] = False
            daily.config['自动刷狼人'] = False
            hotel.config['自动领取宝箱奖励'] = False
            hotel.config['领奖倍率'] = '单倍领取'
            hotel.config['自动点会员特权'] = True
            coffee.config['领取次数'] = 0

            # 1. 保存端与预览端使用同一套逻辑，配置不变时完全一致
            rt_order, rt_digest = plan_order_and_digest(daily.config, daily=daily)
            dlg_order, dlg_digest = rdialog.current_order_and_digest(daily.config, task=daily)
            self.assertEqual((rt_order, rt_digest), (dlg_order, dlg_digest))

            rec = create_recorder_for_task(
                daily, daily.config, cycle_key='2026-12-26', account_digest='acct_ok_demo',
            )
            self.assertEqual((rec.order, rec.config_digest), (dlg_order, dlg_digest))
            self.assertTrue(rec.try_begin())
            try:
                rep = DailyReport.create()
                rep.modules.append(
                    _ok_result('estate', '城市地产', note=r'OCR原文=测试账号 UID 7766554433 C:\Users\demo\secret.png')
                )
                rep.finish('partial')
                self.assertTrue(rec.on_progress(rep, activated=True))
            finally:
                rec.close()

            # 关闭保存执行报告时仍落盘断点，且脱敏不含路径/UID/OCR原文
            cp_file = rdialog.checkpoint_path_for(daily)
            self.assertTrue(cp_file.is_file())
            raw_saved = cp_file.read_text(encoding='utf-8')
            for leaked in ('测试账号', '7766554433', 'secret.png', self.tmp.name, '礼物不够就去买'):
                self.assertNotIn(leaked, raw_saved)

            # 2. 模拟重启：重新构建真实任务并重新 load_config()，配置未变 -> 两端摘要一致、预览可识别可继续项
            daily2, hotel2, coffee2, _, _ = build_tasks()
            restarted_store = CheckpointStore(cp_file)
            journal = rdialog.journal_for(cp_file)
            o2, d2 = rdialog.current_order_and_digest(daily2.config, task=daily2)
            self.assertEqual((o2, d2), (rt_order, rt_digest))

            verified_budget = BudgetSnapshot(
                enabled=True, confirmed=True, energy_remaining=120, idle_trip_remaining=60, source='shared_budget_374',
            )
            ok_model = rdialog.inspect_resume(
                restarted_store,
                current_order=o2,
                current_config_digest=d2,
                current_cycle_key='2026-12-26',
                current_account_digest='acct_ok_demo',
                current_budget=verified_budget,
                journal=journal,
            )
            self.assertTrue(ok_model.has_checkpoint)
            self.assertTrue(ok_model.can_resume)
            self.assertTrue(ok_model.can_execute_spending)
            self.assertEqual(ok_model.done_titles, ('城市地产',))

            # 缺少预算授权依据 -> 禁止执行消费操作，且旅馆/送礼/咖啡/历练全部拦截
            no_budget_model = rdialog.inspect_resume(
                restarted_store,
                current_order=o2,
                current_config_digest=d2,
                current_cycle_key='2026-12-26',
                current_account_digest='acct_ok_demo',
                current_budget=None,
                journal=journal,
            )
            self.assertFalse(no_budget_model.can_execute_spending)
            for title in ('自动历练', '每日送礼', '希尔伯特旅馆', '咖啡工坊'):
                self.assertIn(title, no_budget_model.budget_blocked_titles)
                self.assertNotIn(title, no_budget_model.runnable_titles)

            # 3. 逐项改动消费设置：两端摘要同步变化，重启预览必须报 config_changed 且禁止沿用旧授权
            mutations = (
                ('礼物自动购买', lambda: daily2.config.__setitem__('礼物不够就去买', True), lambda: daily2.config.__setitem__('礼物不够就去买', False)),
                ('送礼金额上限', lambda: daily2.config.__setitem__('最多花多少古董币', 8000), lambda: daily2.config.__setitem__('最多花多少古董币', 0)),
                ('历练精力授权', lambda: daily2.config.__setitem__('允许消耗精力领奖', True), lambda: daily2.config.__setitem__('允许消耗精力领奖', False)),
                ('共享预算开关', lambda: daily2.config.__setitem__('跨任务共享预算', True), lambda: daily2.config.pop('跨任务共享预算', None)),
                ('共享预算上限', lambda: daily2.config.__setitem__('共享精力上限', 120), lambda: daily2.config.pop('共享精力上限', None)),
                ('共享预算预留', lambda: daily2.config.__setitem__('共享空闲行程预留', 20), lambda: daily2.config.pop('共享空闲行程预留', None)),
                ('咖啡领取次数', lambda: coffee2.config.__setitem__('领取次数', 2), lambda: coffee2.config.__setitem__('领取次数', 0)),
                ('旅馆自动领宝箱', lambda: hotel2.config.__setitem__('自动领取宝箱奖励', True), lambda: hotel2.config.__setitem__('自动领取宝箱奖励', False)),
                ('旅馆领奖倍率', lambda: hotel2.config.__setitem__('领奖倍率', '双倍领取'), lambda: hotel2.config.__setitem__('领奖倍率', '单倍领取')),
                ('旅馆自动点会员特权', lambda: hotel2.config.__setitem__('自动点会员特权', False), lambda: hotel2.config.__setitem__('自动点会员特权', True)),
            )
            for label, apply_change, revert_change in mutations:
                with self.subTest(mutation=label):
                    apply_change()
                    try:
                        mut_rt_o, mut_rt_d = plan_order_and_digest(daily2.config, daily=daily2)
                        mut_dlg_o, mut_dlg_d = rdialog.current_order_and_digest(daily2.config, task=daily2)
                        self.assertEqual((mut_rt_o, mut_rt_d), (mut_dlg_o, mut_dlg_d))
                        self.assertNotEqual(mut_dlg_d, rt_digest)
                        mut_model = rdialog.inspect_resume(
                            restarted_store,
                            current_order=mut_dlg_o,
                            current_config_digest=mut_dlg_d,
                            current_cycle_key='2026-12-26',
                            current_account_digest='acct_ok_demo',
                            current_budget=verified_budget,
                            journal=journal,
                        )
                        self.assertTrue(mut_model.has_checkpoint)
                        self.assertFalse(mut_model.can_resume)
                        self.assertFalse(mut_model.can_execute_spending)
                        self.assertEqual(mut_model.reason_code, 'config_changed')
                    finally:
                        revert_change()

            # 4. 写入真实待核验记录：预览阻断且清除旧断点不删除待核记录
            journal.for_module('mail').begin(
                ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_all', '领取全部邮件', mutating=True)
            )
            locked_model = rdialog.inspect_resume(
                restarted_store,
                current_order=o2,
                current_config_digest=d2,
                current_cycle_key='2026-12-26',
                current_account_digest='acct_ok_demo',
                current_budget=verified_budget,
                journal=journal,
            )
            self.assertFalse(locked_model.can_execute_spending)
            self.assertIn('邮件', locked_model.pending_titles)
            self.assertIn('daily-pending-mail.json', locked_model.live_pending_files)
            rdialog.clear_checkpoint_only(restarted_store)
            self.assertFalse(restarted_store.exists())
            self.assertTrue((self.tmp / 'daily-pending-mail.json').is_file())

            # 5. 旧断点可读且禁止静默沿用旧授权（使用旧版 include_spending_keys=False 摘要模拟旧断点）
            (self.tmp / 'daily-pending-mail.json').unlink()
            legacy_order, legacy_digest = plan_order_and_digest(daily2.config, daily=daily2, include_spending_keys=False)
            self.assertNotEqual(legacy_digest, d2)
            legacy_cp = from_daily_report(
                rep,
                legacy_order,
                cycle_key='2026-12-26',
                account_digest='acct_ok_demo',
                config_digest=legacy_digest,
                budget=verified_budget,
                stop_reason='manual_f10',
            )
            restarted_store.save(legacy_cp)
            legacy_loaded = restarted_store.load()
            self.assertIsNotNone(legacy_loaded)
            self.assertEqual(legacy_loaded.config_digest, legacy_digest)
            legacy_model = rdialog.inspect_resume(
                restarted_store,
                current_order=o2,
                current_config_digest=d2,
                current_cycle_key='2026-12-26',
                current_account_digest='acct_ok_demo',
                current_budget=verified_budget,
                journal=journal,
            )
            self.assertTrue(legacy_model.has_checkpoint)
            self.assertEqual(legacy_model.done_titles, ('城市地产',))
            self.assertFalse(legacy_model.can_resume)
            self.assertFalse(legacy_model.can_execute_spending)
            self.assertEqual(legacy_model.reason_code, 'config_changed')


if __name__ == '__main__':
    unittest.main()
