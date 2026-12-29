"""待核验记录的只读查看和人工确认后逐笔归档（#68）。只在临时目录操作，不碰真实 configs/。"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.daily_flow.actions import WindowLeaseManager
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.journal import (ARCHIVE_DIR_NAME, BLOCKER, COFFEE, DAILY, LEGACY_ESTATE, VINE_SHOP, ActionJournal,
                                    PendingArchiveError, PendingOperationError, PendingRecord,
                                    archive_pending_record, list_pending_records)
from src.daily_flow.report import record_summary

ACCOUNT = '某玩家账号'
UID = '1234567890'
ARCHIVE, CANCEL = '已核对，归档', '取消'  # 归档确认框的两个按钮


def confirm_box():
    """正在等玩家回答的归档确认框，没有时为 None。"""
    from PySide6.QtWidgets import QApplication
    return QApplication.activeModalWidget()


def press_button(box, text):
    """点确认框里写着 text 的按钮；没有就取消，免得测试一直等下去。返回所有按钮上的字。"""
    from PySide6.QtWidgets import QPushButton
    buttons = {button.text(): button for button in box.findChildren(QPushButton)}
    buttons[text].click() if text in buttons else box.reject()
    return list(buttons)


def shown_text(window):
    from PySide6.QtWidgets import QLabel
    return '\n'.join(label.text() for label in window.findChildren(QLabel))


def daily_record(**extra):
    record = {
        # 与 reward_cycle 实际写入一致：动作名为「模块-序号」。
        'token': 'mail:mail-1:1766000000000000001',
        'module_id': 'mail', 'action_id': 'mail-1', 'target_key': 'mail_all',
        'expected_page': 'mail', 'expected_effect': f'{ACCOUNT} 邮件 {UID}',
        'created_at': '2026-12-19T20:00:00+08:00',
        'uncertain': f'发送异常：C:\\Users\\{ACCOUNT}\\x {UID}',
    }
    record.update(extra)
    return record


def coffee_record():
    return {
        'token': 'coffee:coffee_reward:1766000000000000002', 'module_id': 'coffee',
        'action_id': 'coffee_reward', 'target_key': 'coffee_claim', 'expected_page': 'result',
        'expected_effect': '空闲行程 260 → 240', 'created_at': '2026-12-19T21:00:00+08:00', 'uncertain': '',
    }


def vine_record():
    return {
        'token': 'vine:shop_upgrade:1766000000000000003', 'module_id': 'vine', 'action_id': 'shop_upgrade',
        'target_key': 'vine_upgrade', 'expected_page': 'shop', 'expected_effect': '升级',
        'created_at': '2026-12-19T22:00:00+08:00', 'uncertain': '',
    }


def pinned_clock():
    """把归档文件名用到的时钟固定住：模拟 Windows 上 time_ns 精度粗、连续两次归档拿到同一时间戳。"""
    from contextlib import ExitStack
    from datetime import datetime as real_datetime

    class FixedDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime(2026, 12, 21, 8, 0, 0, tzinfo=tz)

    stack = ExitStack()
    clock = stack.enter_context(patch('src.daily_flow.journal.time', wraps=time))
    clock.time_ns.return_value = 1766275200123456789
    stack.enter_context(patch('src.daily_flow.journal.datetime', FixedDatetime))
    return stack


def released_unreadable():
    """移出的 .released 文件被杀毒软件等锁住：read_bytes 和 open 都读不出。"""
    from contextlib import ExitStack
    real_read, real_open = Path.read_bytes, Path.open

    def read_bytes(path):
        if '.released' in path.name:
            raise PermissionError('scanner lock')
        return real_read(path)

    def open_(path, mode='r', *args, **kwargs):
        if '.released' in path.name and 'r' in mode:
            raise PermissionError('scanner lock')
        return real_open(path, mode, *args, **kwargs)
    stack = ExitStack()
    stack.enter_context(patch.object(Path, 'read_bytes', read_bytes))
    stack.enter_context(patch.object(Path, 'open', open_))
    return stack


def plan():
    return ActionPlan('mail', 'mail_all', 'mail_all', 'mail', '邮件全领')


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'configs'
        self.dir.mkdir()
        self.journal = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')
        self.leases = WindowLeaseManager()

    def isolate_preview(self):
        from src import log_overlay
        # 只测待核验入口。日志小窗会启动常驻快捷键线程，自动连接会订阅窗口变化。
        widget = log_overlay._widget
        self.addCleanup(lambda: self.assertIs(log_overlay._widget, widget))
        self.enterContext(patch.object(log_overlay, 'install'))
        self.enterContext(patch('src.axis_overlay.install'))
        try:
            import src.windows as windows
        except ImportError:
            from types import ModuleType
            windows = sys.modules['src.windows'] = ModuleType('src.windows')
            self.addCleanup(sys.modules.pop, 'src.windows', None)
        self.enterContext(patch.object(windows, 'install_game_start', create=True))
        self.enterContext(patch.object(windows, 'install_auto_connect', create=True))

    def write(self, name, payload):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False,
                                                                    indent=2).encode('utf8')
        (self.dir / name).write_bytes(data)
        return data

    def write_all(self):
        return {
            'daily-pending.json': self.write('daily-pending.json', daily_record()),
            'daily-pending-coffee.json': self.write('daily-pending-coffee.json', coffee_record()),
            'daily-pending-vine-shop.json': self.write('daily-pending-vine-shop.json', vine_record()),
            'estate-pending.txt': self.write('estate-pending.txt', '2026-12-18 08:30:00 可获得奖励'.encode('utf8')),
        }

    def tree(self):
        return {str(p.relative_to(self.dir)): p.read_bytes() for p in sorted(self.dir.rglob('*')) if p.is_file()}

    def record(self, kind):
        return next(r for r in list_pending_records(self.journal) if r.kind == kind)

    def archive(self, record, **kwargs):
        kwargs.setdefault('confirmed', True)
        return archive_pending_record(record, journal=self.journal, lease_manager=self.leases, **kwargs)

    def archived(self):
        folder = self.dir / ARCHIVE_DIR_NAME
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


class ListingTests(Fixture):
    def test_lists_four_kinds_read_only_without_migrating(self):
        files = self.write_all()
        # 主文件里还没迁移的咖啡记录：列表只读，不得触发 _scope_legacy_records 的改名。
        self.write('daily-pending.json', coffee_record())
        (self.dir / 'daily-pending-coffee.json').unlink()
        before = self.tree()
        records = list_pending_records(self.journal)
        self.assertEqual(self.tree(), before)
        self.assertEqual([r.kind for r in records], [DAILY, VINE_SHOP, LEGACY_ESTATE])
        self.assertEqual(records[0].operation, 'coffee:coffee_reward')
        self.assertEqual(records[2].operation, 'estate:bonus')
        self.assertEqual(records[2].created_at, '2026-12-18T08:30:00')
        self.assertTrue(all(r.archivable for r in records))
        self.assertEqual(records[1].digest, hashlib.sha256(files['daily-pending-vine-shop.json']).hexdigest())

    def test_summary_and_fields_hide_token_path_account_and_raw_notes(self):
        self.write_all()
        for record in list_pending_records(self.journal):
            shown = ' '.join([record_summary(record), record.title, record.status, record.scope,
                              record.check_hint(), record.refusal, record.file_name])
            for secret in (ACCOUNT, UID, '1766000000000000001', 'token', self.tmp.name, '\\', '/',
                           '260 → 240', '发送异常'):
                self.assertNotIn(secret, shown, (record.kind, secret))
            self.assertIn('记录文件 ' + record.file_name, record_summary(record))
        daily = self.record(DAILY)
        self.assertEqual(record_summary(daily), '操作 mail:mail-1 · 时间 2026-12-19T20:00:00+08:00 · '
                                                '记录文件 daily-pending.json')
        self.assertEqual(daily.status, '结果不明（运行时已标记）')

    def test_forged_fields_in_created_at_do_not_replace_file_name(self):
        self.write('daily-pending.json', daily_record(created_at='待核文件=/home/x/evil.json 操作=a:b'))
        summary = record_summary(self.record(DAILY))
        self.assertEqual(summary, '记录文件 daily-pending.json')
        self.assertFalse(self.record(DAILY).archivable)

    def test_snapshot_keeps_only_parsed_time_and_short_clean_ids(self):
        self.write('daily-pending.json', daily_record(created_at=f'C:\\Users\\{ACCOUNT} UID {UID}'))
        record = self.record(DAILY)
        self.assertEqual(record.created_at, '')
        self.assertFalse(record.archivable)  # 时间不是标准格式即不可归档
        for secret in (ACCOUNT, UID, 'Users'):
            self.assertNotIn(secret, record_summary(record) + repr(record))
        for module_id in (f'u{UID}', 'm' * 33):
            self.write('daily-pending.json', daily_record(module_id=module_id, token=f'{module_id}:mail-1:1'))
            record = self.record(DAILY)
            self.assertFalse(record.archivable, module_id)
            self.assertEqual(record.operation, '')
            self.assertNotIn(UID, record_summary(record))

    def test_abnormal_records_are_listed_but_not_archivable(self):
        cases = {
            'daily-pending.json': b'{broken',
            'daily-pending-coffee.json': json.dumps(daily_record()).encode(),  # 非咖啡记录放进咖啡文件
            'daily-pending-vine-shop.json': json.dumps([1, 2]).encode(),
        }
        for name, data in cases.items():
            self.write(name, data)
        self.write('estate-pending.txt', b'x' * (64 * 1024 + 1))
        records = list_pending_records(self.journal)
        self.assertEqual(len(records), 4)
        for record in records:
            self.assertFalse(record.archivable, record.kind)
            self.assertTrue(record.refusal)
            with self.assertRaises(PendingArchiveError):
                self.archive(record)
        self.assertEqual(self.archived(), [])
        self.assertTrue(self.journal.has_pending())

    def test_unreadable_record_is_listed_without_digest(self):
        self.write('daily-pending.json', daily_record())
        target = self.dir / 'daily-pending.json'
        real_open = Path.open

        def guarded(path, *args, **kwargs):
            if path == target:
                raise PermissionError('denied')
            return real_open(path, *args, **kwargs)

        with patch.object(Path, 'open', guarded):
            record = self.record(DAILY)
        self.assertIsNone(record.digest)
        self.assertFalse(record.archivable)
        self.assertEqual(record.status, '记录无法读取')
        with self.assertRaises(PendingArchiveError):
            self.archive(record)
        self.assertTrue(target.exists())

    def test_estate_record_only_archivable_in_the_written_format(self):
        good = {'2026-12-18 08:30:00 可获得奖励': 'estate:bonus', '2026-12-18 23:59:59 当前可领取': 'estate:income'}
        for text, operation in good.items():
            self.write('estate-pending.txt', text.encode('utf8'))
            record = self.record(LEGACY_ESTATE)
            self.assertTrue(record.archivable, text)
            self.assertEqual(record.operation, operation)
        bad = [b'', b'\xff\xfe', f'旧格式 {ACCOUNT} {UID}'.encode('utf8'), '2026-12-18 08:30:00 其他'.encode('utf8'),
               '2026-13-40 08:30:00 可获得奖励'.encode('utf8'), '2026-12-18 08:30:00 可获得奖励\n多余'.encode('utf8'),
               ' 2026-12-18 08:30:00 可获得奖励'.encode('utf8')]
        for data in bad:
            self.write('estate-pending.txt', data)
            record = self.record(LEGACY_ESTATE)
            self.assertFalse(record.archivable, data)
            self.assertIn('不能在助手内归档', record.refusal)
            self.assertEqual(record_summary(record), '记录文件 estate-pending.txt')
            with self.assertRaises(PendingArchiveError):
                self.archive(record)
            self.assertEqual((self.dir / 'estate-pending.txt').read_bytes(), data)

    def test_record_times_must_be_real_dates_in_the_format_begin_writes(self):
        invalid = ['2026-02-31T12:00:00+08:00', '2026-01-01T35:77:00+99:59', '2026-12-19T20:00+08:00',
                   '2026-12-19T20:00:00.5+08:00', '2026-12-19T20:00:00:00+08:00', '2026-12-19T20:00:00',
                   '2026-12-19T20:00:00Z', '2026-12-19T20:00:00+14:01', '2026-12-19T20:00:00-14:30',
                   '2026-12-19T24:00:00+08:00', '2026-12-19T20:00:60+08:00', '2025-02-29T12:00:00+08:00']
        valid = ['2028-02-29T12:00:00+08:00', '2026-12-19T20:00:00+14:00', '2026-12-19T20:00:00-14:00',
                 '2026-12-19T20:00:00+00:00', '2026-12-19T20:00:00+05:45']
        for value in invalid:
            for field in ('created_at', 'updated_at'):
                self.write('daily-pending.json', daily_record(**{field: value}))
                record = self.record(DAILY)
                self.assertFalse(record.archivable, (field, value))
                self.assertEqual(record.created_at, '' if field == 'created_at' else '2026-12-19T20:00:00+08:00')
        for value in valid:
            self.write('daily-pending.json', daily_record(created_at=value, updated_at=value))
            record = self.record(DAILY)
            self.assertTrue(record.archivable, value)
            self.assertEqual(record.created_at, value)
        # begin 和 mark_uncertain 实际写出的时间可核对
        self.reset_records()
        token = self.journal.begin(plan())
        self.journal.mark_uncertain(token, 'x')
        self.assertTrue(self.record(DAILY).archivable)

    def reset_records(self):
        for path in self.dir.glob('daily-pending*.json'):
            path.unlink()

    def test_json_record_missing_or_malformed_fields_is_read_only(self):
        minimal = {'module_id': 'mail', 'action_id': 'mail_all', 'token': 'mail:mail_all:', 'created_at': 'invalid'}
        full = daily_record()
        cases = [minimal, {**minimal, 'created_at': '2026-12-19T20:00:00+08:00', 'token': 'mail:mail_all:1'}]
        for key in ('token', 'target_key', 'expected_page', 'expected_effect', 'created_at', 'uncertain'):
            cases.append({k: v for k, v in full.items() if k != key})
        cases += [{**full, 'uncertain': None}, {**full, 'expected_effect': 3}, {**full, 'token': 'mail:mail-1:'},
                  {**full, 'token': 'mail:mail-1:12x'}, {**full, 'target_key': ''}, {**full, 'extra': 1},
                  {**full, 'updated_at': 'yesterday'}, {**full, 'overlay_close_attempted': 'yes'}]
        for case in cases:
            data = self.write('daily-pending.json', case)
            record = self.record(DAILY)
            self.assertFalse(record.archivable, case)
            self.assertTrue(record.refusal)
            with self.assertRaises(PendingArchiveError):
                self.archive(record)
            self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), data)
        # mark_uncertain / reserve_overlay_close 写出的后续字段仍可核对。
        self.write('daily-pending.json', {**full, 'updated_at': '2026-12-19T20:01:00+08:00',
                                          'overlay_close_attempted': True})
        self.assertTrue(self.record(DAILY).archivable)
        self.assertEqual(self.archived(), [])

    def test_scoped_journal_is_rejected_for_listing(self):
        with self.assertRaises(ValueError):
            list_pending_records(self.journal.coffee_reward())

    def test_empty_directory_lists_nothing(self):
        self.assertEqual(list_pending_records(self.journal), [])


class ArchiveTests(Fixture):
    def test_confirmed_archive_moves_only_that_record_and_keeps_content(self):
        files = self.write_all()
        record = self.record(DAILY)
        result = self.archive(record)
        self.assertFalse((self.dir / 'daily-pending.json').exists())
        names = self.archived()
        self.assertEqual(names, sorted([result.archived_name, result.result_name]))
        self.assertTrue(result.archived_name.startswith('daily-pending-'))
        self.assertEqual((self.dir / ARCHIVE_DIR_NAME / result.archived_name).read_bytes(),
                         files['daily-pending.json'])
        meta = json.loads((self.dir / ARCHIVE_DIR_NAME / result.result_name).read_text(encoding='utf8'))
        self.assertEqual(meta['status'], '已归档')
        self.assertEqual(meta['sha256'], hashlib.sha256(files['daily-pending.json']).hexdigest())
        self.assertEqual((meta['original_file'], meta['archived_file']), ('daily-pending.json', result.archived_name))
        self.assertIn('不代表游戏到账', meta['note'])
        self.assertNotIn(self.tmp.name, json.dumps(meta, ensure_ascii=False))
        # 其他三类记录原样保留，保护不变。
        for name in ('daily-pending-coffee.json', 'daily-pending-vine-shop.json', 'estate-pending.txt'):
            self.assertEqual((self.dir / name).read_bytes(), files[name])
        self.assertTrue(self.journal.has_pending())  # 旧地产记录仍阻止
        self.assertTrue(self.journal.coffee_reward().has_pending())
        self.assertTrue(self.journal.vine_shop().has_pending())

    def test_each_kind_archives_independently(self):
        files = self.write_all()
        for kind, name in ((COFFEE, 'daily-pending-coffee.json'), (VINE_SHOP, 'daily-pending-vine-shop.json'),
                           (LEGACY_ESTATE, 'estate-pending.txt'), (DAILY, 'daily-pending.json')):
            others = {n: d for n, d in self.tree().items() if n in files and n != name}
            self.archive(self.record(kind))
            self.assertFalse((self.dir / name).exists())
            for other, data in others.items():
                self.assertEqual((self.dir / other).read_bytes(), data)
        self.assertEqual(len(self.archived()), 8)
        self.assertFalse(self.journal.has_pending())
        self.assertFalse(self.journal.coffee_reward().has_pending())

    def test_archive_requires_explicit_true_confirmation(self):
        self.write_all()
        before = self.tree()
        for value in (False, None, 1, 'yes'):
            with self.assertRaises(PendingArchiveError):
                self.archive(self.record(DAILY), confirmed=value)
        self.assertEqual(self.tree(), before)

    def test_second_archive_of_same_snapshot_is_refused(self):
        self.write_all()
        record = self.record(DAILY)
        self.archive(record)
        after = self.tree()
        with self.assertRaisesRegex(PendingArchiveError, '不存在'):
            self.archive(record)
        self.assertEqual(self.tree(), after)

    def test_replaced_record_is_refused_even_with_old_snapshot(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        replaced = self.write('daily-pending.json', daily_record(token='mail:mail-1:99', uncertain=''))
        with self.assertRaisesRegex(PendingArchiveError, '变化'):
            self.archive(record)
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), replaced)
        self.assertEqual(self.archived(), [])

    def test_archive_then_new_begin_writes_fresh_record_that_blocks_again(self):
        self.write('daily-pending.json', daily_record())
        old = self.record(DAILY)
        self.archive(old)
        self.assertFalse(self.journal.has_pending())
        token = self.journal.begin(plan())
        self.assertTrue(self.journal.has_pending())
        with self.assertRaises(PendingArchiveError):
            self.archive(old)  # 旧快照不能归档新记录
        self.assertEqual(json.loads((self.dir / 'daily-pending.json').read_text(encoding='utf8'))['token'], token)
        with self.assertRaises(PendingOperationError):
            self.journal.begin(plan())

    def test_mismatched_kind_and_file_is_refused(self):
        self.write_all()
        record = self.record(DAILY)
        forged = PendingRecord(COFFEE, record.file_name, record.digest, record.operation, record.created_at,
                               record.status, True)
        before = self.tree()
        with self.assertRaisesRegex(PendingArchiveError, '不符'):
            self.archive(forged)
        self.assertEqual(self.tree(), before)

    def test_running_task_holding_window_lease_blocks_archive(self):
        self.write_all()
        before = self.tree()
        lease = self.leases.acquire()
        try:
            with self.assertRaisesRegex(PendingArchiveError, '正在操作'):
                self.archive(self.record(DAILY))
        finally:
            lease.release()
        self.assertEqual(self.tree(), before)
        self.archive(self.record(DAILY))  # 租约释放后可以归档，且归档本身会释放租约
        self.leases.acquire().release()

    def test_disk_full_flushing_copy_result_or_guard_keeps_the_original(self):
        import errno
        original = self.write('daily-pending-coffee.json', coffee_record())
        record = self.record(COFFEE)
        flush = os.fsync
        for step in (1, 2, 3):
            writes = []

            def full(fd):
                writes.append(fd)
                if len(writes) == step:
                    raise OSError(errno.ENOSPC, '磁盘空间不足')
                flush(fd)

            with self.subTest(step=step), patch.object(os, 'fsync', full), patch('src.daily_flow.journal._fsync_dir'):
                with self.assertRaises(PendingArchiveError):
                    self.archive(record)
                self.assertEqual((self.dir / record.file_name).read_bytes(), original)
                self.assertTrue(self.journal.for_module('street').has_pending())

    def test_result_write_failure_keeps_record_in_place(self):
        self.write_all()
        before = self.tree()
        with patch('src.daily_flow.journal._write_new', side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(PendingArchiveError, '原记录保留'):
                self.archive(self.record(DAILY))
        self.assertEqual({k: v for k, v in self.tree().items() if not k.startswith(ARCHIVE_DIR_NAME)}, before)
        self.leases.acquire().release()

    def result_meta(self):
        [name] = [n for n in self.archived() if n.endswith('.result.json')]
        return json.loads((self.dir / ARCHIVE_DIR_NAME / name).read_text(encoding='utf8'))

    def test_rename_failure_keeps_record_and_marks_result(self):
        files = self.write_all()
        with patch.object(Path, 'rename', side_effect=PermissionError('locked')):
            with self.assertRaisesRegex(PendingArchiveError, '原记录保留在原位，保护仍有效'):
                self.archive(self.record(DAILY))
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), files['daily-pending.json'])
        self.assertIn('未归档', self.result_meta()['status'])
        self.assertTrue(self.journal.has_pending())

    def test_final_result_write_failure_is_reported_and_keeps_protection_after_restart(self):
        files = self.write_all()
        record = self.record(DAILY)
        with patch('src.daily_flow.journal._write_new', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(PendingArchiveError, '无法写入归档结果.*保护仍有效'):
                self.archive(record)
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), files['daily-pending.json'])
        restarted = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')
        (self.dir / 'estate-pending.txt').unlink()  # 只看日常记录本身是否仍阻止
        self.assertTrue(restarted.has_pending())
        with self.assertRaises(PendingOperationError):
            restarted.begin(plan())
        self.assertFalse(any(n.endswith('.result.json') for n in self.archived()))
        self.leases.acquire().release()

    def test_status_rewrite_failure_cannot_turn_success_into_false_report(self):
        # 成功路径上结果文件只写一次（写完才移出原记录），之后不再改写，所以改写失败不会留下「归档中」。
        self.write_all()
        with patch('src.daily_flow.journal._replace_json', side_effect=OSError('disk full')):
            result = self.archive(self.record(DAILY))
        self.assertEqual(self.result_meta()['status'], '已归档')
        self.assertFalse((self.dir / 'daily-pending.json').exists())
        self.assertEqual(sorted(self.archived()), sorted([result.archived_name, result.result_name]))

    def test_crash_between_result_and_move_leaves_protection(self):
        files = self.write_all()

        class Crash(BaseException):
            pass

        with patch.object(Path, 'rename', side_effect=Crash()):
            with self.assertRaises(Crash):
                self.archive(self.record(DAILY))
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), files['daily-pending.json'])
        self.assertIn('移出未完成，保护仍有效', self.result_meta()['status_note'])
        self.assertTrue(self.journal.has_pending())
        self.assertTrue(self.record(DAILY).archivable)  # 重启后仍列出，可再次核对
        self.leases.acquire().release()  # 异常退出也释放租约

    def test_record_swapped_during_move_is_put_back_and_not_acknowledged(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        swapped = json.dumps(daily_record(token='mail:mail-1:7')).encode()
        real_rename = Path.rename

        def swap_then_rename(path, target):
            if path.name == 'daily-pending.json':
                path.write_bytes(swapped)
            return real_rename(path, target)

        with patch.object(Path, 'rename', swap_then_rename):
            with self.assertRaisesRegex(PendingArchiveError, '已放回原位，保护仍有效'):
                self.archive(record)
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), swapped)
        self.assertIn('已撤回', self.result_meta()['status'])
        self.assertTrue(self.journal.has_pending())

    def test_archive_never_confirms_begins_or_touches_temp_files(self):
        self.write_all()
        (self.dir / 'daily-pending.json.tmp').write_text('partial', encoding='utf8')
        with patch.object(ActionJournal, 'confirm', side_effect=AssertionError('confirm')), \
                patch.object(ActionJournal, 'begin', side_effect=AssertionError('begin')), \
                patch.object(ActionJournal, 'withdraw_unsent', side_effect=AssertionError('withdraw')):
            self.archive(self.record(DAILY))
        self.assertEqual((self.dir / 'daily-pending.json.tmp').read_text(encoding='utf8'), 'partial')

    @unittest.skipIf(os.name == 'nt' or (hasattr(os, 'geteuid') and os.geteuid() == 0), '需要非 root 的 POSIX 权限')
    def test_read_only_directory_refuses_without_losing_record(self):
        files = self.write_all()
        (self.dir / ARCHIVE_DIR_NAME).mkdir()
        os.chmod(self.dir / ARCHIVE_DIR_NAME, 0o500)
        self.addCleanup(os.chmod, self.dir / ARCHIVE_DIR_NAME, 0o700)
        with self.assertRaises(PendingArchiveError):
            self.archive(self.record(DAILY))
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), files['daily-pending.json'])


class RealRecordTests(Fixture):
    """用各模块真实写入的 ActionPlan 经 ActionJournal 落盘，确认可核对、提示按动作区分，且只有单类记录时也能列出。"""

    PLANS = {
        # (作用域, ActionPlan 参数) 取自各模块源码中的实际调用
        'mail': (None, ('mail', 'mail-1', 'mail', 'mail_all', '等待界面回执')),
        'signin': (None, ('signin', 'signin-2', 'signin', 'signin_claim', '等待界面回执')),
        'training_reward': (None, ('training', 'training_reward', 'reward', 'training_confirm', '核对')),
        'training_restart': (None, ('training', 'training_restart', 'result', 'training_retry', '续战')),
        'riding': (None, ('riding', 'riding_reward', 'result', 'riding_claim', '行程')),
        'vine_reward': (None, ('vine', 'vine_reward', 'result', 'vine_claim', '整局')),
        'coffee': ('coffee_reward', ('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程')),
        'vine_upgrade': ('vine_shop', ('vine', 'shop_upgrade', 'shop', 'vine_upgrade', '线索')),
        'vine_sell': ('vine_shop', ('vine', 'shop_sell', 'shop', 'vine_sell', '出售')),
    }

    def begin(self, name, uncertain=False):
        scope, args = self.PLANS[name]
        journal = getattr(self.journal, scope)() if scope else self.journal
        token = journal.begin(ActionPlan(*args, mutating=True))
        if uncertain:
            journal.mark_uncertain(token, '发送异常：RuntimeError')
        return token

    def only_record(self):
        [record] = list_pending_records(self.journal)
        return record

    def test_every_real_record_kind_is_listed_alone_and_archivable(self):
        expected_kind = {'coffee': COFFEE, 'vine_upgrade': VINE_SHOP, 'vine_sell': VINE_SHOP}
        for name in self.PLANS:
            with self.subTest(name):
                self.begin(name, uncertain=name in ('riding', 'coffee'))
                record = self.only_record()
                self.assertEqual(record.kind, expected_kind.get(name, DAILY))
                self.assertTrue(record.archivable, record.refusal)
                self.archive(record)
                self.assertEqual(list_pending_records(self.journal), [])

    def test_overlay_close_continuation_record_is_archivable(self):
        token = self.begin('mail')
        self.journal.reserve_overlay_close(token, 'mail')
        self.assertTrue(self.only_record().archivable)

    def test_old_detective_record_explains_when_to_archive(self):
        journal = self.journal.for_module('detective')
        journal.begin(ActionPlan('detective', 'detective-3', 'pass_tasks', 'pass_tasks_claim',
                                 '等待界面回执', mutating=True))
        hint = self.only_record().check_hint()
        for phrase in ('纪事', '12000/12000', '经验没变', '归档', '下周刷新后再领', '行录', '不能确认时保留记录'):
            self.assertIn(phrase, hint)
        self.assertTrue(journal.has_pending())

    def test_hints_follow_the_action_not_just_the_module(self):
        hints = {}
        for name in self.PLANS:
            self.begin(name)
            hints[name] = self.only_record().check_hint()
            self.archive(self.only_record())
        self.assertIn('整局结算', hints['vine_reward'])
        self.assertNotIn('商店', hints['vine_reward'])
        self.assertNotIn('秘密线索', hints['vine_reward'])
        self.assertIn('商店', hints['vine_upgrade'])
        self.assertIn('出售', hints['vine_sell'])
        self.assertIn('续战', hints['training_restart'])
        self.assertNotIn('续战', hints['training_reward'])
        self.assertIn('20', hints['coffee'])
        self.assertIn('骑术', hints['riding'])
        self.assertIn('邮箱', hints['mail'])
        self.assertIn('签到', hints['signin'])
        self.assertEqual(len(set(hints.values())), len(hints))


class ArchiveFailureTests(Fixture):
    """复核不符且放回失败等双重故障：必须保持保护（fail closed）并明确说明。"""

    def swap_and_block_put_back(self, swap=True):
        from contextlib import ExitStack
        real_rename = Path.rename

        def rename(path, target):
            if path.name == 'daily-pending.json' and swap:
                path.write_bytes(b'{"swapped": 1}')
            return real_rename(path, target)
        stack = ExitStack()
        stack.enter_context(patch.object(Path, 'rename', rename))
        stack.enter_context(patch('src.daily_flow.journal.os.link', side_effect=PermissionError('locked')))  # 放回失败
        return stack

    def meta(self, result_name=None):
        [name] = [n for n in self.archived() if n.endswith('.result.json')]
        return json.loads((self.dir / ARCHIVE_DIR_NAME / name).read_text(encoding='utf8'))

    def training_bytes(self):
        return json.dumps({'token': 'training:training_reward:1766000000000000009', 'module_id': 'training',
                           'action_id': 'training_reward', 'target_key': 'training_confirm',
                           'expected_page': 'reward', 'expected_effect': '核对', 'created_at': '2026-12-19T23:00:00+08:00',
                           'uncertain': ''}).encode()

    def swap_with(self, data, block_link=True):
        from contextlib import ExitStack
        real_rename = Path.rename

        def rename(path, target):
            if path.name == 'daily-pending.json' and '.released' in Path(target).name:
                path.write_bytes(data)
            return real_rename(path, target)
        stack = ExitStack()
        stack.enter_context(patch.object(Path, 'rename', rename))
        if block_link:
            stack.enter_context(patch('src.daily_flow.journal.os.link', side_effect=PermissionError('locked')))
        return stack

    def assert_globally_blocked_after_restart(self):
        restarted = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')
        for _ in range(2):  # 第一次读取可能触发旧记录迁移，迁移后也必须仍然阻止
            self.assertTrue(restarted.has_pending())
        with self.assertRaises(PendingOperationError):
            restarted.begin(plan())
        with self.assertRaises(PendingOperationError):
            restarted.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', 'x',
                                                       mutating=True))
        self.assertTrue(restarted.vine_shop().has_pending())
        from src.daily_flow.report import pending_summary
        summary = pending_summary(restarted.pending_message())
        self.assertIsNotNone(summary)
        self.assertRegex(summary, '记录文件 daily-pending-(blocked|archiving)-')
        self.assertNotIn(self.tmp.name, summary)
        return restarted

    def test_codex_p1_unmigrated_coffee_record_replaced_and_link_fails_keeps_global_block(self):
        # daily-pending.json 中还没迁移的咖啡记录在移出瞬间被替换成历练领奖记录，且 os.link 放回失败。
        self.write('daily-pending.json', coffee_record())
        record = self.record(DAILY)
        with self.swap_with(self.training_bytes()):
            with self.assertRaisesRegex(PendingArchiveError, '保护'):
                self.archive(record)
        restarted = self.assert_globally_blocked_after_restart()
        [released] = [n for n in self.archived() if '.released' in n]
        self.assertEqual((self.dir / ARCHIVE_DIR_NAME / released).read_bytes(), self.training_bytes())
        blockers = [r for r in list_pending_records(restarted) if r.kind == BLOCKER]
        self.assertEqual(len(blockers), 1)
        self.assertFalse(blockers[0].archivable)
        self.assertIn(released, blockers[0].refusal)
        self.assertNotIn(self.tmp.name, blockers[0].refusal + record_summary(blockers[0]))
        self.assertIn('daily-pending-blocked', restarted.pending_message())

    def test_new_migratable_record_at_original_place_still_leaves_global_block(self):
        # 原位出现的新记录本身会被迁走（咖啡记录），被替换的未核对内容只在 pending-archive。
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        real_rename = Path.rename
        coffee = json.dumps(coffee_record()).encode()

        def rename(path, target):
            if path.name == 'daily-pending.json' and '.released' in Path(target).name:
                path.write_bytes(self.training_bytes())
                result = real_rename(path, target)
                path.write_bytes(coffee)
                return result
            return real_rename(path, target)

        with patch.object(Path, 'rename', rename):
            with self.assertRaisesRegex(PendingArchiveError, '保护'):
                self.archive(record)
        self.assert_globally_blocked_after_restart()

    def test_unreadable_released_file_with_failed_link_leaves_global_block(self):
        self.write('daily-pending.json', coffee_record())
        record = self.record(DAILY)
        with self.swap_with(json.dumps(coffee_record()).encode(), block_link=True), released_unreadable():
            with self.assertRaisesRegex(PendingArchiveError, '保护'):
                self.archive(record)
        self.assert_globally_blocked_after_restart()

    def test_put_back_of_exact_replacement_needs_no_blocker(self):
        # 放回的就是原位当时的内容（同一文件），不写额外的保护记录。
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        with self.swap_with(self.training_bytes(), block_link=False):
            with self.assertRaisesRegex(PendingArchiveError, '已放回原位'):
                self.archive(record)
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), self.training_bytes())
        self.assertEqual([r.kind for r in list_pending_records(self.journal)], [DAILY])

    def test_swap_and_failed_put_back_writes_global_blocker(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        with self.swap_and_block_put_back():
            with self.assertRaisesRegex(PendingArchiveError, '已写入保护记录.*保护仍有效'):
                self.archive(record)
        self.assertFalse((self.dir / 'daily-pending.json').exists())  # 不再原位重建可能被迁走的旧内容
        self.assert_globally_blocked_after_restart()
        self.assertIn('已写入保护记录', self.meta()['status'])
        [moved] = [n for n in self.archived() if '.released' in n]
        self.assertEqual((self.dir / ARCHIVE_DIR_NAME / moved).read_bytes(), b'{"swapped": 1}')

    def test_unreadable_moved_file_and_failed_put_back_keeps_protection(self):
        original = self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        with self.swap_and_block_put_back(swap=False), released_unreadable():
            with self.assertRaisesRegex(PendingArchiveError, '保护仍有效'):
                self.archive(record)
        self.assert_globally_blocked_after_restart()
        self.assertEqual([r.kind for r in list_pending_records(self.journal)], [BLOCKER])

    def test_blocker_write_failure_keeps_guard_blocking(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        real_open = Path.open

        def open_(path, mode='r', *args, **kwargs):
            if path.parent == self.dir and '-blocked-' in path.name and 'x' in mode:
                raise PermissionError('read-only')  # 保护记录写不了
            return real_open(path, mode, *args, **kwargs)

        with self.swap_and_block_put_back(), patch.object(Path, 'open', open_):
            with self.assertRaisesRegex(PendingArchiveError, '保护记录也无法写入.*归档进行中标记.*仍保留') as caught:
                self.archive(record)
        self.assertNotIn(self.tmp.name, str(caught.exception))
        self.assertIn('归档进行中标记', self.meta()['status'])
        self.assert_globally_blocked_after_restart()
        self.assertEqual([r.kind for r in list_pending_records(self.journal)], [BLOCKER])

    def test_new_record_at_original_place_is_not_overwritten(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        real_rename = Path.rename

        def rename(path, target):
            if path.name == 'daily-pending.json':
                path.write_bytes(b'{"swapped": 1}')
                result = real_rename(path, target)
                path.write_bytes(b'{"newer": 1}')
                return result
            return real_rename(path, target)

        with patch.object(Path, 'rename', rename):
            with self.assertRaisesRegex(PendingArchiveError, '已写入保护记录'):
                self.archive(record)
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), b'{"newer": 1}')
        self.assertEqual(sorted(r.kind for r in list_pending_records(self.journal)), [BLOCKER, DAILY])

    def test_migration_race_reports_where_record_went(self):
        self.write('daily-pending.json', coffee_record())
        record = self.record(DAILY)
        real_rename = Path.rename

        def rename(path, target):
            if ARCHIVE_DIR_NAME in Path(target).parts and path.name == 'daily-pending.json':
                self.journal.has_pending()  # 任务线程不持租约的迁移恰好发生
            return real_rename(path, target)

        with patch.object(Path, 'rename', rename):
            with self.assertRaisesRegex(PendingArchiveError, '已被移走.*刷新列表'):
                self.archive(record)
        self.assertTrue((self.dir / 'daily-pending-coffee.json').exists())
        status = self.meta()['status']
        self.assertIn('已被移走', status)
        self.assertNotIn('原位', status)
        self.assertEqual([r.kind for r in list_pending_records(self.journal)], [COFFEE])

    def test_default_lease_manager_is_used_when_none_given(self):
        from src.daily_flow.actions import acquire_window_lease
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        lease = acquire_window_lease()
        try:
            with self.assertRaisesRegex(PendingArchiveError, '正在操作'):
                archive_pending_record(record, confirmed=True, journal=self.journal)
        finally:
            lease.release()
        self.assertTrue((self.dir / 'daily-pending.json').exists())
        archive_pending_record(record, confirmed=True, journal=self.journal)
        self.assertFalse(self.journal.has_pending())
        acquire_window_lease().release()


class Kill(BaseException):
    """模拟进程在某一步被杀：不经过任何 except/finally 之外的清理。"""


class CrashSafetyTests(Fixture):
    """归档进行中进程被杀：重启后凡有未核对记录都必须阻止，已完成的归档不能被永久锁住。"""

    PRE_MOVE = ('verified', 'copy_written', 'result_written', 'guard_tmp_written', 'guard_written')
    POST_MOVE = ('moved', 'checked', 'duplicate_removed', 'guard_released')

    def reset(self):
        import shutil
        shutil.rmtree(self.dir)
        self.dir.mkdir()

    def kill_at(self, step):
        def point(name):
            if name == step:
                raise Kill(name)
        return patch('src.daily_flow.journal._crash_point', side_effect=point)

    def restarted(self):
        return ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')

    def training_bytes(self):
        return json.dumps({'token': 'training:training_reward:1766000000000000009', 'module_id': 'training',
                           'action_id': 'training_reward', 'target_key': 'training_confirm',
                           'expected_page': 'reward', 'expected_effect': '核对', 'created_at': '2026-12-19T23:00:00+08:00',
                           'uncertain': ''}).encode()

    def assert_blocked(self, journal, everywhere=True):
        for _ in range(2):
            self.assertTrue(journal.has_pending())
        with self.assertRaises(PendingOperationError):
            journal.begin(plan())
        self.assertTrue(list_pending_records(journal))
        if not everywhere:  # 原位记录按平时规则只阻止它所在的作用域
            return
        with self.assertRaises(PendingOperationError):
            journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', 'x',
                                                     mutating=True))
        self.assertTrue(journal.vine_shop().has_pending())
        self.assertTrue(list_pending_records(journal))

    def test_maintainer_repro_kill_right_after_swapped_move(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        real_rename = Path.rename
        training = self.training_bytes()

        def rename(path, target):
            if path.name == 'daily-pending.json' and '.released' in Path(target).name:
                path.write_bytes(training)
                real_rename(path, target)
                raise Kill('killed after move')
            return real_rename(path, target)

        with patch.object(Path, 'rename', rename):
            with self.assertRaises(Kill):
                self.archive(record)
        journal = self.restarted()
        self.assert_blocked(journal)
        [entry] = list_pending_records(journal)
        self.assertEqual(entry.kind, BLOCKER)
        self.assertFalse(entry.archivable)
        [released] = [n for n in self.archived() if '.released' in n]
        self.assertIn(released, entry.refusal)
        self.assertEqual((self.dir / ARCHIVE_DIR_NAME / released).read_bytes(), training)

    def test_kill_at_every_step_of_a_normal_archive(self):
        # 固定时钟：中断后立刻重试会拿到同一时间戳（Windows CI 上 copy_written 曾因此偶发失败）。
        with pinned_clock():
            self.kill_at_every_step_of_a_normal_archive()

    def test_kill_at_every_step_of_a_normal_archive_with_real_clock(self):
        self.kill_at_every_step_of_a_normal_archive()

    def kill_at_every_step_of_a_normal_archive(self):
        for step in self.PRE_MOVE + self.POST_MOVE:
            with self.subTest(step):
                self.reset()
                self.write('daily-pending.json', daily_record())
                with self.kill_at(step), self.assertRaises(Kill):
                    self.archive(self.record(DAILY))
                journal = self.restarted()
                if step in self.PRE_MOVE:
                    self.assert_blocked(journal, everywhere=False)
                    self.assertFalse(journal.blocker_paths())
                    self.assertTrue(journal.coffee_reward().has_pending())  # 原位的全局记录仍生效
                    [entry] = list_pending_records(journal)
                    self.assertEqual(entry.kind, DAILY)  # 原记录仍在原位，可重新核对归档
                    self.archive(entry)
                else:
                    # 移出的就是核对过的内容：归档已完成，重启后不能被永久锁住。
                    self.assertFalse(journal.has_pending(), step)
                    self.assertEqual(list_pending_records(journal), [])
                    journal.begin(plan())
                    self.assertTrue(journal.has_pending())
                    self.archive(self.record(DAILY))  # 下一次归档顺带清理已解决的标记
                self.assertFalse(self.restarted().has_pending(), step)
                self.assertEqual([p.name for p in self.dir.glob('*-archiving-*')], [], step)

    def test_kill_at_every_step_after_a_swapped_move_keeps_blocking(self):
        training = self.training_bytes()
        steps = (('moved', True), ('moved', False), ('put_back', False), ('blocker_written', True))
        for step, block_link in steps:
            with self.subTest(step=step, block_link=block_link):
                self.reset()
                self.write('daily-pending.json', coffee_record())  # 未迁移、会被迁走的记录
                record = self.record(DAILY)
                real_rename = Path.rename

                def rename(path, target):
                    if path.name == 'daily-pending.json' and '.released' in Path(target).name:
                        path.write_bytes(training)
                    return real_rename(path, target)

                with patch.object(Path, 'rename', rename), self.kill_at(step), self.assertRaises(Kill):
                    if block_link:
                        with patch('src.daily_flow.journal.os.link', side_effect=PermissionError('locked')):
                            self.archive(record)
                    else:
                        self.archive(record)
                # 已原样放回时原位记录按平时规则阻止；其余情况由标记或保护记录在所有作用域阻止。
                self.assert_blocked(self.restarted(), everywhere=step != 'put_back')

    def test_kill_after_move_with_unreadable_moved_file_keeps_blocking(self):
        # 杀毒软件等在重启后锁住移出的文件：无法复核就不能当作已完成。
        self.write('daily-pending.json', daily_record())
        with self.kill_at('moved'), self.assertRaises(Kill):
            self.archive(self.record(DAILY))
        with released_unreadable():
            self.assert_blocked(self.restarted())
        self.assertFalse(self.restarted().has_pending())  # 解锁后可复核，归档已完成

    def test_guard_that_does_not_read_back_aborts_before_moving(self):
        files = self.write_all()
        real_replace, real_link = os.replace, os.link

        def corrupt_after(real):
            def publish(src, dst, *args, **kwargs):
                real(src, dst, *args, **kwargs)
                if '-archiving-' in str(dst):
                    Path(dst).write_text('{"kind": "archive_guard"}', encoding='utf8')  # 同一文件，内容与写入的不一致
            return publish

        with patch('src.daily_flow.journal.os.replace', corrupt_after(real_replace)), \
                patch('src.daily_flow.journal.os.link', corrupt_after(real_link)):
            with self.assertRaisesRegex(PendingArchiveError, '标记复核不一致.*原记录保留在原位'):
                self.archive(self.record(DAILY))
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), files['daily-pending.json'])
        self.assertFalse([n for n in self.archived() if '.released' in n])
        self.assertEqual(list(self.dir.glob('*-archiving-*.json')), [])  # 中止时移走无效标记，不额外锁住
        self.assertEqual(sorted(r.kind for r in list_pending_records(self.restarted())),
                         sorted([DAILY, COFFEE, VINE_SHOP, LEGACY_ESTATE]))

    def test_deeply_nested_archive_files_remain_visible_and_block(self):
        for tag in ('archiving', 'blocked'):
            name = f'daily-pending-{tag}-1.json'
            self.write(name, b'[' * 10000 + b']' * 10000)
            with self.subTest(tag=tag):
                record, = list_pending_records(self.journal)
                self.assertFalse(record.archivable)
                self.assertIn('维护者', record.refusal)
                self.assertIn(name, self.journal.pending_message())
            (self.dir / name).unlink()

    def test_partial_guard_file_blocks(self):
        (self.dir / 'daily-pending-archiving-20261220-000000-000000001.json').write_bytes(b'{"kind": "archive_gu')
        journal = self.restarted()
        self.assert_blocked(journal)
        [entry] = list_pending_records(journal)
        self.assertEqual(entry.kind, BLOCKER)
        self.assertFalse(entry.archivable)

    def test_duplicate_or_guard_cleanup_failure_neither_locks_forever_nor_falsely_releases(self):
        for pattern in ('.released', '-archiving-'):
            with self.subTest(pattern):
                self.reset()
                self.write('daily-pending.json', daily_record())
                real_unlink = Path.unlink

                def unlink(path, *args, **kwargs):
                    if pattern in path.name:
                        raise PermissionError('locked by scanner')
                    return real_unlink(path, *args, **kwargs)

                with patch.object(Path, 'unlink', unlink):
                    self.archive(self.record(DAILY))
                journal = self.restarted()
                self.assertFalse(journal.has_pending())
                journal.begin(plan())  # 不会永久锁住
                (self.dir / 'daily-pending.json').unlink()
                leftovers = [p for p in (self.dir / ARCHIVE_DIR_NAME).glob('*.released.json')]
                if pattern == '.released':
                    [left] = leftovers
                    left.write_bytes(self.training_bytes())  # 遗留副本之后被改动：不能当作已解决
                    self.assert_blocked(self.restarted())
                else:
                    self.assertEqual(leftovers, [])


class NameCollisionTests(Fixture):
    """归档文件名带时间戳；时钟精度粗或中断后立即重试时可能重名。重名时换名，绝不覆盖已有文件。"""

    def tree_bytes(self):
        return {str(p.relative_to(self.dir)): p.read_bytes() for p in self.dir.rglob('*') if p.is_file()}

    def test_maintainer_repro_retry_after_kill_with_same_timestamp(self):
        self.write('daily-pending.json', daily_record())
        with pinned_clock():
            with CrashSafetyTests.kill_at(self, 'copy_written'), self.assertRaises(Kill):
                self.archive(self.record(DAILY))
            before = self.tree_bytes()
            result = self.archive(self.record(DAILY))  # 同一时间戳立即重试
        after = self.tree_bytes()
        for name, data in before.items():  # 中断留下的副本原样保留
            if name != 'daily-pending.json':
                self.assertEqual(after[name], data, name)
        self.assertNotIn(f'{ARCHIVE_DIR_NAME}/{result.archived_name}', before)
        self.assertFalse(CrashSafetyTests.restarted(self).has_pending())

    def test_repeated_archives_within_one_clock_tick_get_distinct_names(self):
        names = []
        with pinned_clock():
            for index in range(5):
                self.write('daily-pending.json', daily_record(token=f'mail:mail-1:{index + 1}'))
                result = self.archive(self.record(DAILY))
                names += [result.archived_name, result.result_name]
        self.assertEqual(len(set(names)), len(names))
        self.assertEqual(len([n for n in self.archived() if n.endswith('.result.json')]), 5)

    def test_unavoidable_collision_refuses_without_overwriting_anything(self):
        # 连随机后缀也固定住：每次候选名都已存在。必须拒绝，原记录和已有归档文件逐字节不变。
        self.write('daily-pending.json', daily_record())
        from src.daily_flow import journal as J
        with pinned_clock(), patch.object(J, '_name_suffix', return_value='fixed'):
            with CrashSafetyTests.kill_at(self, 'guard_written'), self.assertRaises(Kill):
                self.archive(self.record(DAILY))
            # 把移出用的名字也占上：所有候选名都冲突
            for path in list((self.dir / ARCHIVE_DIR_NAME).iterdir()):
                if path.name.endswith('.result.json'):
                    occupied = path.with_name(path.name.replace('.result.json', '.released.json'))
                    occupied.write_bytes(b'occupied')
            before = self.tree_bytes()
            with self.assertRaisesRegex(PendingArchiveError, '文件名冲突.*原记录保留在原位'):
                self.archive(self.record(DAILY))
        self.assertEqual(self.tree_bytes(), before)
        self.assertTrue(CrashSafetyTests.restarted(self).has_pending())

    def test_released_name_taken_after_selection_is_not_overwritten(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        from src.daily_flow import journal as J

        def occupy(step):
            if step == 'guard_written':
                [result] = [p for p in (self.dir / ARCHIVE_DIR_NAME).iterdir() if p.name.endswith('.result.json')]
                result.with_name(result.name.replace('.result.json', '.released.json')).write_bytes(b'other')

        with patch.object(J, '_crash_point', side_effect=occupy):
            with self.assertRaisesRegex(PendingArchiveError, '文件名冲突.*原记录保留在原位'):
                self.archive(record)
        [other] = [p for p in (self.dir / ARCHIVE_DIR_NAME).iterdir() if '.released' in p.name]
        self.assertEqual(other.read_bytes(), b'other')
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), json.dumps(daily_record(),
                         ensure_ascii=False, indent=2).encode('utf8'))
        self.assertEqual(list(self.dir.glob('*-archiving-*')), [])

    def test_guard_and_blocker_names_never_overwrite_existing_files(self):
        from src.daily_flow import journal as J
        self.write('daily-pending.json', daily_record())
        with pinned_clock(), patch.object(J, '_name_suffix', return_value='fixed'):
            stamp_guard = self.dir / 'daily-pending-archiving-20261221-080000-123456789-fixed.json'
            stamp_blocker = self.dir / 'daily-pending-blocked-20261221-080000-123456789-fixed.json'
            stamp_guard.write_bytes(b'{"existing": "guard"}')
            stamp_blocker.write_bytes(b'{"existing": "blocker"}')
            blocker = J._write_blocker(self.journal, Path('x.released.json'), Path('x.result.json'))
            self.assertIsNone(blocker)  # 只剩冲突名：不写，不覆盖
            with self.assertRaises(PendingArchiveError):
                self.archive(self.record(DAILY))
        self.assertEqual(stamp_guard.read_bytes(), b'{"existing": "guard"}')
        self.assertEqual(stamp_blocker.read_bytes(), b'{"existing": "blocker"}')
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), json.dumps(daily_record(),
                         ensure_ascii=False, indent=2).encode('utf8'))


class CollisionReviewTests(Fixture):
    """aa63c36 独立复核：标记写失败、Windows 改名竞态、标记发布时的覆盖与归属。"""

    def result_meta(self):
        [name] = [p for p in (self.dir / ARCHIVE_DIR_NAME).iterdir() if p.name.endswith('.result.json')]
        return json.loads(name.read_text(encoding='utf8'))

    def test_guard_write_failure_marks_result_not_archived(self):
        self.write('daily-pending.json', daily_record())
        from src.daily_flow import journal as J
        real_write = J._write_new

        def write(path, payload):
            if path.name.endswith('.json.tmp'):
                raise PermissionError('denied')
            return real_write(path, payload)

        with patch.object(J, '_write_new', write):
            with self.assertRaisesRegex(PendingArchiveError, '原记录保留在原位'):
                self.archive(self.record(DAILY))
        meta = self.result_meta()
        self.assertTrue(meta['status'].startswith('未归档'), meta['status'])
        self.assertNotIn(meta['sha256'], J._verified_archive_hashes(self.dir / ARCHIVE_DIR_NAME))
        self.assertTrue((self.dir / 'daily-pending.json').exists())

    def test_windows_rename_semantics_race(self):
        # Windows：目标已存在时 rename 报 FileExistsError。移出名在检查之后被别的进程占用。
        self.write('daily-pending.json', daily_record())
        original = (self.dir / 'daily-pending.json').read_bytes()
        real_rename, real_link = Path.rename, os.link

        def occupy(target):
            target = Path(target)
            if target.name.endswith('.released.json') and not target.exists():
                target.write_bytes(b'other-process')

        def win_rename(path, target):
            occupy(target)
            if Path(target).exists():
                raise FileExistsError(str(target))
            return real_rename(path, target)

        def link(src, dst, *args, **kwargs):
            occupy(dst)
            return real_link(src, dst, *args, **kwargs)

        with patch.object(Path, 'rename', win_rename), patch('src.daily_flow.journal.os.link', link):
            with self.assertRaisesRegex(PendingArchiveError, '文件名冲突.*原记录保留在原位'):
                self.archive(self.record(DAILY))
        self.assertEqual((self.dir / 'daily-pending.json').read_bytes(), original)
        [other] = [p for p in (self.dir / ARCHIVE_DIR_NAME).iterdir() if '.released' in p.name]
        self.assertEqual(other.read_bytes(), b'other-process')
        self.assertEqual(list(self.dir.glob('*-blocked-*')), [])  # 不写永久保护记录
        self.assertEqual(list(self.dir.glob('*-archiving-*')), [])
        self.assertTrue(self.result_meta()['status'].startswith('未归档'))
        journal = CrashSafetyTests.restarted(self)
        self.assertTrue(journal.has_pending())
        self.assertTrue(journal.coffee_reward().has_pending())  # 只由原位记录按平时规则阻止

    @unittest.skipUnless(os.name == 'nt', '核对 Windows 改名时的同名保护')
    def test_guard_without_hard_links_does_not_replace_a_competing_file(self):
        from src.daily_flow import journal
        tmp, final = self.dir / 'guard.tmp', self.dir / 'guard.json'
        tmp.write_bytes(b'new')
        final.write_bytes(b'old')
        with patch.object(os, 'link', side_effect=OSError), patch.object(Path, 'exists', return_value=False):
            self.assertFalse(journal._publish_exclusive(tmp, final))
        self.assertEqual(final.read_bytes(), b'old')

    def test_guard_publish_never_overwrites_a_name_taken_in_the_window(self):
        # 检查之后、发布之前，标记的正式名被别人占用：不能覆盖。
        self.write('daily-pending.json', daily_record())
        from src.daily_flow import journal as J
        name = 'daily-pending-archiving-20261221-080000-123456789-fixed.json'
        foreign = self.dir / name
        real_exists = Path.exists

        def exists(path, *args, **kwargs):
            if path.name == name:
                return False  # 竞态：检查时还不存在
            return real_exists(path, *args, **kwargs)

        foreign.write_bytes(b'{"foreign": true}')
        with pinned_clock(), patch.object(J, '_name_suffix', return_value='fixed'), \
                patch.object(Path, 'exists', exists):
            with self.assertRaises(PendingArchiveError):
                self.archive(self.record(DAILY))
        self.assertEqual(foreign.read_bytes(), b'{"foreign": true}')
        self.assertTrue((self.dir / 'daily-pending.json').exists())

    def test_readback_mismatch_does_not_delete_a_guard_that_is_not_ours(self):
        self.write('daily-pending.json', daily_record())
        real_replace, real_link = os.replace, os.link

        def swap_after(real):
            def publish(src, dst, *args, **kwargs):
                real(src, dst, *args, **kwargs)
                if '-archiving-' in str(dst):
                    other = Path(str(dst) + '.other')
                    other.write_bytes(b'{"kind": "archive_guard", "foreign": true}')
                    real_replace(other, dst)  # 别的文件顶替了这个名字
            return publish

        with patch('src.daily_flow.journal.os.replace', swap_after(real_replace)), \
                patch('src.daily_flow.journal.os.link', swap_after(real_link)):
            with self.assertRaisesRegex(PendingArchiveError, '标记复核不一致'):
                self.archive(self.record(DAILY))
        [guard] = list(self.dir.glob('*-archiving-*.json'))
        self.assertEqual(guard.read_bytes(), b'{"kind": "archive_guard", "foreign": true}')
        self.assertTrue((self.dir / 'daily-pending.json').exists())


class ReviewFaultTests(Fixture):
    """独立复核逐个注入 os/Path 故障后发现的情形（复现脚本见 PR 讨论）。"""

    reset = CrashSafetyTests.reset
    kill_at = CrashSafetyTests.kill_at
    restarted = CrashSafetyTests.restarted
    training_bytes = CrashSafetyTests.training_bytes
    assert_blocked = CrashSafetyTests.assert_blocked

    def coffee_bytes(self):
        return json.dumps(coffee_record()).encode()

    def swap_rename(self, data, then=None):
        real_rename = Path.rename

        def rename(path, target):
            if path.name == 'daily-pending.json' and '.released' in Path(target).name:
                path.write_bytes(data)
                result = real_rename(path, target)
                if then:
                    then()
                return result
            return real_rename(path, target)
        return patch.object(Path, 'rename', rename)

    def raise_(self, error):
        raise error

    def test_rename_that_completes_but_reports_error_keeps_guard_after_swap(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        with self.swap_rename(self.training_bytes(), then=lambda: self.raise_(PermissionError('after move'))):
            with self.assertRaises(PendingArchiveError) as caught:
                self.archive(record)
        self.assertNotIn('已被移走', str(caught.exception))
        self.assertIn('保护仍有效', str(caught.exception))
        self.assert_blocked(self.restarted(), everywhere=False)  # 已放回原位，按原位记录规则阻止
        with patch('src.daily_flow.journal.os.link', side_effect=PermissionError('locked')):
            self.reset()
            self.write('daily-pending.json', daily_record())
            with self.swap_rename(self.training_bytes(), then=lambda: self.raise_(PermissionError('after move'))):
                with self.assertRaises(PendingArchiveError):
                    self.archive(self.record(DAILY))
        self.assert_blocked(self.restarted())  # 放不回时由保护记录在所有作用域阻止

    def test_rename_that_completes_but_reports_error_without_swap_finishes_archive(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        real_rename = Path.rename

        def rename(path, target):
            result = real_rename(path, target)
            if path.name == 'daily-pending.json':
                raise PermissionError('after move')
            return result

        with patch.object(Path, 'rename', rename):
            self.archive(record)  # 移出的就是核对过的内容：归档完成，不误报「已被移走」
        journal = self.restarted()
        self.assertFalse(journal.has_pending())
        self.assertEqual(list_pending_records(journal), [])

    def test_put_back_then_kill_then_record_migrates_and_is_archived_is_not_locked_forever(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        real_link = os.link

        def link_then_kill(src, dst, *args, **kwargs):
            real_link(src, dst)
            if '.released' in str(src):  # 只在放回原位时被杀；发布标记的硬链接照常
                raise Kill('after link')

        with self.swap_rename(self.coffee_bytes()), patch('src.daily_flow.journal.os.link', link_then_kill):
            with self.assertRaises(Kill):
                self.archive(record)
        journal = self.restarted()
        # 重启后第一次读取就把原位的咖啡记录迁到咖啡文件；它在咖啡作用域按平时规则阻止，标记已解决。
        self.assertFalse(journal.has_pending())
        self.assertTrue(journal.coffee_reward().has_pending())
        with patch('src.daily_flow.journal.os.getpid', return_value=os.getpid() + 1):  # 模拟重启后的新进程
            self.archive(self.record(COFFEE))
        journal = self.restarted()
        self.assertFalse(journal.has_pending())
        self.assertFalse(journal.coffee_reward().has_pending())
        self.assertEqual(list_pending_records(journal), [])

    def test_unresolved_unique_content_still_blocks_after_other_records_are_archived(self):
        # 移出的内容与任何记录、任何已完成归档都不同：始终阻止。
        self.write('daily-pending.json', daily_record())
        with self.swap_rename(self.training_bytes()), self.kill_at('moved'), self.assertRaises(Kill):
            self.archive(self.record(DAILY))
        self.write('daily-pending-coffee.json', coffee_record())
        with patch('src.daily_flow.journal.os.getpid', return_value=os.getpid() + 1):
            self.archive(self.record(COFFEE))  # 归档别的记录不解除这条标记
        self.assert_blocked(self.restarted())

    def test_stale_guard_from_other_process_survives_cleanup_while_young(self):
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        other_pid = os.getpid() + 1
        from src.daily_flow import journal as J

        def other_process(step):
            if step == 'guard_written':
                # 另一个进程：不持本进程的租约，也看不到本进程的进行中集合
                with patch('src.daily_flow.journal.os.getpid', return_value=other_pid), \
                        patch.object(J, '_IN_FLIGHT', set()):
                    J._clear_resolved_guards(self.restarted())
            if step == 'moved':
                raise Kill(step)

        with self.swap_rename(self.training_bytes()), \
                patch('src.daily_flow.journal._crash_point', side_effect=other_process):
            with self.assertRaises(Kill):
                self.archive(record)
        self.assert_blocked(self.restarted())

    def test_in_flight_guard_of_this_process_survives_cleanup(self):
        # 复核者复现 3：同一进程绕过租约调用清理（模拟并发），进行中的标记不能被当作已解决删掉。
        self.write('daily-pending.json', daily_record())
        record = self.record(DAILY)
        from src.daily_flow import journal as J

        def concurrent(step):
            if step == 'guard_written':
                J._clear_resolved_guards(self.restarted())
            if step == 'moved':
                raise Kill(step)

        with self.swap_rename(self.training_bytes()), \
                patch('src.daily_flow.journal._crash_point', side_effect=concurrent):
            with self.assertRaises(Kill):
                self.archive(record)
        self.assert_blocked(self.restarted())

    def test_old_resolved_guard_from_dead_process_is_cleared(self):
        self.write('daily-pending.json', daily_record())
        with self.kill_at('guard_written'), self.assertRaises(Kill):
            self.archive(self.record(DAILY))
        [guard] = list(self.dir.glob('*-archiving-*.json'))
        with patch('src.daily_flow.journal.os.getpid', return_value=os.getpid() + 1):
            self.archive(self.record(DAILY))  # 年轻的他进程标记保留
            self.assertTrue(guard.exists())
            old = time.time() - 3600
            os.utime(guard, (old, old))
            self.write('daily-pending.json', daily_record(token='mail:mail-1:5'))
            self.archive(self.record(DAILY))  # 超过 10 分钟且已解决：清理
        self.assertFalse(guard.exists())
        self.assertFalse(self.restarted().has_pending())

    def test_os_errors_after_move_become_archive_errors_and_stay_blocked(self):
        cases = {
            'exists': lambda: patch.object(Path, 'exists', self.exists_failing_after_move()),
            'close': lambda: patch('src.daily_flow.journal.os.close', self.close_failing_after_move()),
        }
        for name, make in cases.items():
            with self.subTest(name):
                self.reset()
                self.write('daily-pending.json', daily_record())
                record = self.record(DAILY)
                self.moved = False
                with self.swap_rename(self.training_bytes(), then=lambda: setattr(self, 'moved', True)), make():
                    with self.assertRaises(PendingArchiveError):
                        self.archive(record)
                self.assert_blocked(self.restarted(), everywhere=False)

    def close_failing_after_move(self):
        real_close = os.close
        test = self

        def close(fd):
            real_close(fd)
            if getattr(test, 'moved', False):
                raise OSError('close')
        return close

    def exists_failing_after_move(self):
        real_exists = Path.exists
        test = self

        def exists(path, *args, **kwargs):
            if path.name == 'daily-pending.json' and getattr(test, 'moved', False):
                raise PermissionError('AV')
            return real_exists(path, *args, **kwargs)
        return exists

    def deny_listing(self):
        """只拒绝目录枚举（os.scandir），按文件名读写仍可用：Path.glob 会在内部吞掉这个错误。"""
        return patch('os.scandir', side_effect=PermissionError('listing denied'))

    def assert_listing_denied_blocks_everywhere(self):
        journal = self.restarted()
        with self.deny_listing():
            self.assertTrue(journal.blocker_paths())
            self.assertTrue(journal.has_pending())
            self.assertTrue(journal.coffee_reward().has_pending())
            self.assertTrue(journal.vine_shop().has_pending())
            with self.assertRaises(PendingOperationError):
                journal.begin(ActionPlan('mail', 'mail-1', 'mail', 'mail_all', 'simulated', mutating=True))
            with self.assertRaises(PendingOperationError):
                journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', 'x',
                                                         mutating=True))
            with self.assertRaises(PendingOperationError):
                journal.vine_shop().begin(ActionPlan('vine', 'shop_upgrade', 'shop', 'vine_upgrade', 'x',
                                                     mutating=True))
            entries = list_pending_records(journal)
            unlistable = [r for r in entries if r.kind == BLOCKER and '无法列出' in r.status]
            self.assertEqual(len(unlistable), 1)
            self.assertFalse(unlistable[0].archivable)
            self.assertIn('恢复', unlistable[0].refusal)
            from src.daily_flow.report import pending_summary
            self.assertIsNotNone(pending_summary(journal.pending_message()))
        return journal

    def test_maintainer_repro_listing_denied_after_kill_still_blocks(self):
        # 维护者复现：保留 test_maintainer_repro_kill_right_after_swapped_move 中断后的文件，只拒绝目录枚举。
        self.write('daily-pending.json', daily_record())
        with self.swap_rename(self.training_bytes(), then=lambda: self.raise_(Kill('killed after move'))):
            with self.assertRaises(Kill):
                self.archive(self.record(DAILY))
        self.assertTrue(self.restarted().has_pending())
        journal = self.assert_listing_denied_blocks_everywhere()
        # 恢复权限后正常读取：仍由归档进行中标记阻止，列表显示该标记而不是「无法列出」。
        self.assert_blocked(journal)
        [entry] = list_pending_records(journal)
        self.assertEqual(entry.kind, BLOCKER)
        self.assertNotIn('无法列出', entry.status)

    def test_listing_denied_with_nothing_pending_fails_closed_then_recovers(self):
        self.assert_listing_denied_blocks_everywhere()
        journal = self.restarted()
        self.assertFalse(journal.has_pending())
        self.assertEqual(list_pending_records(journal), [])
        journal.begin(plan())

    def test_missing_config_directory_on_first_install_does_not_block(self):
        fresh = Path(self.tmp.name) / 'new-install' / 'configs'
        journal = ActionJournal(fresh / 'daily-pending.json', fresh / 'estate-pending.txt')
        self.assertEqual(journal.blocker_paths(), [])
        self.assertFalse(journal.has_pending())
        self.assertFalse(journal.coffee_reward().has_pending())
        self.assertEqual(list_pending_records(journal), [])
        journal.begin(plan())
        self.assertTrue(journal.has_pending())

    def test_other_enumeration_errors_fail_closed(self):
        for error in (OSError('io'), NotADirectoryError('not a dir'), TimeoutError('smb')):
            with self.subTest(type(error).__name__):
                with patch('os.scandir', side_effect=error):
                    journal = self.restarted()
                    self.assertTrue(journal.has_pending())
                    self.assertTrue(journal.vine_shop().has_pending())

    def test_error_while_iterating_directory_fails_closed(self):
        real_scandir = os.scandir

        class Broken:
            def __init__(self, path):
                self.inner = real_scandir(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                raise PermissionError('denied mid-listing')

        with patch('os.scandir', Broken):
            self.assertTrue(self.restarted().has_pending())

    def test_denied_archive_listing_keeps_guard_unresolved(self):
        # 放回后被杀、记录被迁走并归档：要靠已归档结果判定已解决。归档目录列不出时不能当作已解决。
        self.write('daily-pending.json', daily_record())
        real_link = os.link

        def link_then_kill(src, dst, *args, **kwargs):
            real_link(src, dst)
            if '.released' in str(src):  # 只在放回原位时被杀；发布标记的硬链接照常
                raise Kill('after link')

        with self.swap_rename(self.coffee_bytes()), patch('src.daily_flow.journal.os.link', link_then_kill):
            with self.assertRaises(Kill):
                self.archive(self.record(DAILY))
        journal = self.restarted()
        journal.has_pending()
        with patch('src.daily_flow.journal.os.getpid', return_value=os.getpid() + 1):
            self.archive(self.record(COFFEE))
        self.assertFalse(self.restarted().has_pending())
        archive_dir = self.dir / ARCHIVE_DIR_NAME
        (archive_dir / 'broken.result.json').write_bytes(b'[' * 10000 + b']' * 10000)
        self.assertFalse(self.restarted().has_pending())
        real_scandir = os.scandir

        def scandir(path='.'):
            if Path(path) == archive_dir:
                raise PermissionError('archive listing denied')
            return real_scandir(path)

        with patch('os.scandir', scandir):
            self.assertTrue(self.restarted().has_pending())
        self.assertFalse(self.restarted().has_pending())

    def test_guard_cleanup_skips_when_listing_denied(self):
        self.write('daily-pending.json', daily_record())
        with self.kill_at('guard_written'), self.assertRaises(Kill):
            self.archive(self.record(DAILY))
        [guard] = list(self.dir.glob('*-archiving-*.json'))
        from src.daily_flow import journal as J
        with self.deny_listing():
            J._clear_resolved_guards(self.restarted())  # 列不出就不清理，也不抛错
        self.assertTrue(guard.exists())

    def test_estate_record_outside_the_guard_directory_is_refused(self):
        elsewhere = self.dir / 'other'
        elsewhere.mkdir()
        data = '2026-12-18 08:30:00 可获得奖励'.encode('utf8')
        (elsewhere / 'estate-pending.txt').write_bytes(data)
        journal = ActionJournal(self.dir / 'daily-pending.json', elsewhere / 'estate-pending.txt')
        record = next(r for r in list_pending_records(journal) if r.kind == LEGACY_ESTATE)
        with self.assertRaisesRegex(PendingArchiveError, '目录'):
            archive_pending_record(record, confirmed=True, journal=journal, lease_manager=self.leases)
        self.assertEqual((elsewhere / 'estate-pending.txt').read_bytes(), data)

    def test_oversized_moved_file_blocks(self):
        self.write('daily-pending.json', daily_record())
        with self.swap_rename(b' ' * (64 * 1024 + 10) + b'{}'), self.kill_at('moved'), self.assertRaises(Kill):
            self.archive(self.record(DAILY))
        self.assert_blocked(self.restarted())

    def test_guard_listing_warns_not_to_delete_released_file(self):
        self.write('daily-pending.json', daily_record())
        with self.swap_rename(self.training_bytes()), self.kill_at('moved'), self.assertRaises(Kill):
            self.archive(self.record(DAILY))
        [entry] = list_pending_records(self.restarted())
        self.assertIn('请勿删除或移动', entry.refusal)


# 在子进程中运行，原生崩溃（double free / abort）表现为非零退出码而不是让整轮测试崩掉。
_LIFETIME_PROBE = r'''
import json, os, sys
from pathlib import Path
root, folder = sys.argv[1], Path(sys.argv[2])
sys.path.insert(0, root)
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QVBoxLayout
import shiboken6
app = QApplication([])
from src.daily_flow.actions import WindowLeaseManager
from src.daily_flow.journal import ActionJournal
from src.overview import Overview
journal = ActionJournal(folder / 'daily-pending.json', folder / 'estate-pending.txt')
leases = WindowLeaseManager()
log = {}

def result_dialog():
    # 与 Preview.show_result 相同：结果弹窗 WA_DeleteOnClose，总览放在里面。
    dialog = QDialog()
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    view = Overview()
    QVBoxLayout(dialog).addWidget(view)
    dialog.show()
    return dialog, view

def archive():
    next(b for b in QApplication.activeModalWidget().findChildren(QPushButton) if b.text() == '已核对，归档').click()

def press(key):
    target = QApplication.activeModalWidget()
    log.setdefault('boxes', []).append(target is not None)
    if target is not None:
        widget = target.focusWidget() or target
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier))

first, view = result_dialog()
manager = view.open_pending_manager(journal, leases)
manager.list.setCurrentRow(0)  # 打开时不预选（PR #153），由玩家选中
# 确认框打开期间：结果弹窗被关闭并被下一条结果替换，然后按 Esc。
QTimer.singleShot(100, first.close)
QTimer.singleShot(150, lambda: log.update(second=result_dialog()))
QTimer.singleShot(300, lambda: press(Qt.Key.Key_Escape))
manager.archive_button.click()
log['after_escape'] = (folder / 'daily-pending.json').exists()
log['manager_alive_after_result_closed'] = manager.isVisible()
log['same_manager'] = log['second'][1].open_pending_manager(journal, leases) is manager
log['second'][0].close()
# 确认框自己或详情窗口在确认期间被销毁：都当作取消，记录不动。
QTimer.singleShot(100, lambda: shiboken6.delete(QApplication.activeModalWidget()))
manager.archive_button.click()
log['after_box_destroyed'] = (folder / 'daily-pending.json').exists()
manager.destroyed.connect(lambda: QTimer.singleShot(0, archive))  # 详情窗口真的没了才点归档，和机器快慢无关
QTimer.singleShot(100, manager.close)
manager.archive_button.click()
log['manager_destroyed'] = not shiboken6.isValid(manager)
log['after_manager_destroyed'] = (folder / 'daily-pending.json').exists()
manager = log['second'][1].open_pending_manager(journal, leases, 'daily-pending.json')
QTimer.singleShot(100, archive)
manager.archive_button.click()
log['after_yes'] = (folder / 'daily-pending.json').exists()
log['status_says_not_paid'] = '不代表到账' in manager.status.text()
del log['second']
print(json.dumps(log))
sys.stdout.flush()
os._exit(0)
'''


@unittest.skipUnless(importlib.util.find_spec('PySide6'), '离屏界面测试需要 PySide6（Windows 运行环境自带）')
class ManagerLifetimeSubprocessTests(Fixture):
    def test_closing_or_replacing_result_dialog_during_confirmation_does_not_crash(self):
        self.write('daily-pending.json', daily_record())
        script = Path(self.tmp.name) / 'probe.py'
        script.write_text(_LIFETIME_PROBE, encoding='utf8')
        root = str(Path(__file__).resolve().parents[1])
        env = dict(os.environ, QT_QPA_PLATFORM='offscreen', PYTHONFAULTHANDLER='1')
        done = subprocess.run([sys.executable, str(script), root, str(self.dir)], capture_output=True,
                              text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        log = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(log, {'boxes': [True], 'after_escape': True, 'manager_alive_after_result_closed': True,
                               'same_manager': True, 'after_box_destroyed': True, 'manager_destroyed': True,
                               'after_manager_destroyed': True, 'after_yes': False, 'status_says_not_paid': True})


@unittest.skipUnless(importlib.util.find_spec('PySide6'), '离屏界面测试需要 PySide6（Windows 运行环境自带）')
class PendingRecordsOffscreenTests(Fixture):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        # 测试里没有事件循环，关掉的窗口一直排队等删除；拖到进程收尾才删，测试全过了进程也可能崩。
        cls.addClassCleanup(QCoreApplication.sendPostedEvents, None, QEvent.Type.DeferredDelete)

    def tearDown(self):
        from shiboken6 import isValid
        from PySide6.QtWidgets import QApplication, QDialog
        from src import overview
        if overview._manager is not None and isValid(overview._manager):
            overview._manager.close()
        overview._manager = None
        overview._seen.clear()  # 用例之间不带走「已经看过」
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QDialog) and widget.isVisible():
                widget.close()
        super().tearDown()

    def coffee_only(self):
        self.journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程',
                                                      mutating=True))
        self.assertFalse(self.journal.has_pending())  # 不阻止一键日常，任务不会报待核验

    def test_result_dialog_entry_appears_for_isolated_records_without_any_task_error(self):
        from PySide6.QtWidgets import QPlainTextEdit, QVBoxLayout, QWidget
        from src.overview import PENDING_ENTRY, attach_pending_entry
        host = QWidget()
        self.addCleanup(host.deleteLater)
        layout = QVBoxLayout(host)
        layout.addWidget(QPlainTextEdit('城市地产 · 游戏窗口'))
        self.assertIsNone(attach_pending_entry(layout, self.journal, self.leases))
        for name, writer in (('coffee', self.coffee_only),
                             ('vine', lambda: self.journal.vine_shop().begin(
                                 ActionPlan('vine', 'shop_upgrade', 'shop', 'vine_upgrade', '线索', mutating=True)))):
            with self.subTest(name):
                for file in self.dir.glob('daily-pending*.json'):
                    file.unlink()
                writer()
                button = attach_pending_entry(layout, self.journal, self.leases)
                self.assertIsNotNone(button)
                self.assertIn(PENDING_ENTRY + '（1 笔）', button.text())
                button.click()
                from src import overview
                self.assertEqual(overview._manager.list.count(), 1)
                self.assertIsNone(overview._manager.selected())  # 打开时不预选（PR #153）
                self.assertFalse(overview._manager.archive_button.isEnabled())
                overview._manager.list.setCurrentRow(0)
                self.assertTrue(overview._manager.archive_button.isEnabled())
                overview._manager.close()

    def test_watch_uses_the_public_lease_state(self):
        from types import SimpleNamespace
        from src.overview import PendingWatch
        lease = SimpleNamespace(held=True)
        watch = PendingWatch(None, self.journal, lease, interval_ms=3_600_000)
        self.addCleanup(watch.deleteLater)
        self.assertTrue(watch.lease_busy())
        lease.held = False
        self.assertFalse(watch.lease_busy())

    def test_watch_notifies_once_per_record_set_without_taking_focus_or_lease(self):
        from PySide6.QtCore import Qt
        from src.overview import PENDING_ENTRY, PendingWatch
        watch = PendingWatch(None, self.journal, self.leases, interval_ms=3_600_000)
        self.addCleanup(watch.deleteLater)
        self.app.processEvents()
        self.assertIsNone(watch.notice)  # 没有记录时不提示
        self.coffee_only()
        self.assertIsNone(watch.check())
        self.write('daily-pending.json', daily_record())
        notice = watch.check()
        self.assertIsNotNone(notice)
        self.assertTrue(notice.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertNotIn('咖啡工坊', shown_text(notice))
        notice.close()
        self.assertIsNone(watch.check())  # 同一批记录不重复提示
        lease = self.leases.acquire()
        try:
            self.write('estate-pending.txt', '2026-12-18 08:30:00 可获得奖励'.encode('utf8'))
            self.assertIsNone(watch.check())  # 任务运行中不弹窗
        finally:
            lease.release()
        self.leases.acquire().release()  # 检查本身不占用租约
        notice = watch.check()
        self.assertIsNotNone(notice)
        from PySide6.QtWidgets import QPushButton
        [button] = [b for b in notice.findChildren(QPushButton) if b.text() == PENDING_ENTRY]
        before = self.tree()
        button.click()
        from src import overview
        self.assertEqual(overview._manager.list.count(), 3)
        self.assertEqual(self.tree(), before)  # 只读打开

    @unittest.skipUnless(importlib.util.find_spec('ok'), '需要 ok-script 才能导入 src.preview')
    def test_preview_hook_adds_watch_and_result_entry(self):
        from types import ModuleType
        from PySide6.QtWidgets import QPushButton, QWidget
        from src import overview
        try:
            from src import preview
        except ImportError:  # WSL/Linux：截图查看器依赖 Windows 的 ctypes.windll，换成空壳只测本卡接入
            stub = ModuleType('ok.ui.qt.debug.diagnosis_page')
            stub.ScreenshotView = QWidget
            with patch.dict(sys.modules, {'ok.ui.qt.debug.diagnosis_page': stub}):
                sys.modules.pop('src.preview', None)
                from src import preview
            sys.modules.pop('src.preview', None)
        # 其他测试可能重新导入过 src.overview：始终使用 preview 实际引用的那份模块。
        used = preview.attach_pending_entry.__globals__
        real = used['list_pending_records']
        self.isolate_preview()
        with patch.dict(used, {'list_pending_records': lambda journal=None: real(journal or self.journal)}):
            window = QWidget()
            self.addCleanup(window.deleteLater)
            app = preview.Preview(None)
            app.on_show_main_window(window)
            on_notification = getattr(app, '_on_notification', None)
            if on_notification is not None:  # #143 起接入任务报错通知；测完断开，不影响其他用例
                from ok.core.events import communicate
                self.addCleanup(communicate.notification.disconnect, on_notification)
            self.assertIsInstance(app.pending_watch, preview.PendingWatch)
            app.show_result(None, '城市地产 · 游戏窗口 结果')
            self.assertFalse([b for b in app.dialog.findChildren(QPushButton)
                              if overview.PENDING_ENTRY in b.text()])
            self.coffee_only()
            app.show_result(None, '城市地产 · 游戏窗口 结果')
            self.assertTrue([b for b in app.dialog.findChildren(QPushButton)
                             if overview.PENDING_ENTRY in b.text()])
            app.dialog.close()

    def answer_box(self, dialog, key=None, button=None):
        """确认框弹出后用真实按键或按钮作答，不替换 ask_confirm。都不给时点窗口右上角的关闭。"""
        from PySide6.QtCore import QEvent, Qt, QTimer
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtWidgets import QApplication, QPushButton
        seen = {}

        def answer():
            box = confirm_box()
            seen['box'] = box is not None and box is dialog.confirm_box
            if box is None:
                return
            seen['default'] = [b.text() for b in box.findChildren(QPushButton) if b.isDefault()]
            seen['focus'] = box.focusWidget().text()
            seen['text'] = shown_text(box)
            if button is not None:
                seen['buttons'] = press_button(box, button)
                return
            if key is None:
                box.close()
                return
            widget = box.focusWidget() or box
            for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
                QApplication.sendEvent(widget, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier))

        def give_up():  # 作答失败时取消，避免测试卡死在模态循环里。
            box = confirm_box()
            if box is not None:
                seen['gave_up'] = True
                box.reject()

        # 用 QTimer 对象并在点击返回后停掉：单次定时器留到后面会去答别的用例的确认框（复核 #143）。
        timers = [QTimer(), QTimer()]
        for timer, delay, slot in zip(timers, (50, 5000), (answer, give_up)):
            timer.setSingleShot(True)
            timer.timeout.connect(slot)
            timer.start(delay)
        try:
            dialog.archive_button.click()
        finally:
            for timer in timers:
                timer.stop()
        self.assertNotIn('gave_up', seen)
        self.assertTrue(seen.get('box'), '没有找到由管理窗口持有的确认框')
        self.assertEqual((seen['default'], seen['focus']), ([CANCEL], CANCEL))
        return seen

    def test_real_confirmation_box_defaults_to_cancel_for_enter_escape_and_close(self):
        from PySide6.QtCore import Qt
        files = self.write_all()
        dialog = self.dialog()
        dialog.list.setCurrentRow(0)
        before = self.tree()
        self.answer_box(dialog, key=Qt.Key.Key_Return)
        self.assertEqual(self.tree(), before)
        self.assertIn('已取消', dialog.status.text())
        self.answer_box(dialog, key=Qt.Key.Key_Escape)
        self.assertEqual(self.tree(), before)
        self.answer_box(dialog)
        self.assertEqual(self.tree(), before)
        self.answer_box(dialog, button=CANCEL)
        self.assertEqual(self.tree(), before)
        self.answer_box(dialog, button=ARCHIVE)
        self.assertFalse((self.dir / 'daily-pending.json').exists())
        self.assertEqual((self.dir / 'daily-pending-coffee.json').read_bytes(), files['daily-pending-coffee.json'])

    def test_confirmation_names_the_record_and_says_what_each_button_does(self):
        self.write_all()
        dialog = self.dialog()
        dialog.select_record('daily-pending-coffee.json')
        seen = self.answer_box(dialog, button=CANCEL)
        self.assertEqual(seen['buttons'], [ARCHIVE, CANCEL])  # 不是系统自带的 Yes / No
        for part in ('咖啡工坊领奖记录', 'coffee:coffee_reward', 'daily-pending-coffee.json',
                     '归档后解除的保护', '锁定咖啡、红藤和刷狼人消耗空闲行程的领奖', ARCHIVE_DIR_NAME, '不代表到账',
                     '不会领取、重跑或计入已核验'):
            self.assertIn(part, seen['text'])

    def test_refresh_with_scoped_journal_shows_nothing_archivable(self):
        from src.overview import PendingRecordsDialog
        self.write_all()
        dialog = PendingRecordsDialog(None, self.journal.coffee_reward(), self.leases)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.list.count(), 0)
        self.assertFalse(dialog.archive_button.isEnabled())

    def dialog(self):
        from src.overview import PendingRecordsDialog
        dialog = PendingRecordsDialog(None, self.journal, self.leases)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def visible_text(self, dialog):
        items = [dialog.list.item(i).text() for i in range(dialog.list.count())]
        return '\n'.join([*items, dialog.detail.text(), dialog.status.text()])

    def test_dialog_lists_sanitised_records_and_cancel_keeps_everything(self):
        self.write_all()
        before = self.tree()
        dialog = self.dialog()
        self.assertEqual(dialog.list.count(), 4)
        for row in range(4):
            dialog.list.setCurrentRow(row)
            text = self.visible_text(dialog)
            for secret in (ACCOUNT, UID, '1766000000000000001', self.tmp.name, '发送异常'):
                self.assertNotIn(secret, text)
            self.assertIn('影响：', text)
            self.assertIn('核对方法：', text)
        dialog.list.setCurrentRow(0)
        with patch.object(dialog, 'ask_confirm', return_value=False):
            dialog.archive_button.click()
        self.assertIn('已取消', dialog.status.text())
        self.answer_box(dialog, button=CANCEL)
        dialog.close()
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.dialog().list.count(), 4)  # 重新打开（相当于重启后）仍在

    def test_confirmed_archive_moves_only_selected_row(self):
        files = self.write_all()
        dialog = self.dialog()
        row = [r.kind for r in dialog.records].index(COFFEE)
        dialog.list.setCurrentRow(row)
        seen = self.answer_box(dialog, button=ARCHIVE)
        self.assertIn('不代表到账', seen['text'])
        self.assertNotIn(self.tmp.name, seen['text'])
        self.assertIn('已归档 daily-pending-coffee.json', dialog.status.text())
        self.assertIn('不代表到账', dialog.status.text())
        self.assertNotIn(self.tmp.name, dialog.status.text())
        self.assertFalse((self.dir / 'daily-pending-coffee.json').exists())
        self.assertEqual([r.kind for r in dialog.records], [DAILY, VINE_SHOP, LEGACY_ESTATE])
        for name in ('daily-pending.json', 'daily-pending-vine-shop.json', 'estate-pending.txt'):
            self.assertEqual((self.dir / name).read_bytes(), files[name])

    def test_corrupt_records_give_a_way_to_get_help(self):
        dialog = self.dialog()
        for name, content in (('daily-pending-mail.json', b'{'), ('estate-pending.txt', b'?'),
                              ('daily-pending.json', b' ' * 65537)):
            with self.subTest(name=name):
                self.write(name, content)
                dialog.refresh()
                dialog.select_record(name)
                self.assertFalse(dialog.archive_button.isEnabled())
                self.assertIn('维护者', dialog.detail.text())
                self.assertNotIn('能确认结果后再归档', dialog.detail.text())
            (self.dir / name).unlink()

    def test_refusals_show_reason_and_keep_record(self):
        self.write('daily-pending.json', b'{broken')
        self.write('estate-pending.txt', '2026-12-18 08:30:00 当前可领取'.encode('utf8'))
        dialog = self.dialog()
        dialog.list.setCurrentRow(0)
        self.assertFalse(dialog.archive_button.isEnabled())
        self.assertIn('不能归档', dialog.detail.text())
        dialog.list.setCurrentRow(1)
        self.assertTrue(dialog.archive_button.isEnabled())
        lease = self.leases.acquire()
        try:
            with patch.object(dialog, 'ask_confirm', return_value=True):
                dialog.archive_button.click()
        finally:
            lease.release()
        self.assertIn('正在操作游戏窗口', dialog.status.text())
        self.assertTrue((self.dir / 'estate-pending.txt').exists())
        self.assertEqual(dialog.list.count(), 2)

    def test_blocker_is_listed_read_only_with_reason(self):
        from src.daily_flow.journal import _write_blocker
        _write_blocker(self.journal, Path('daily-pending-20261220-000000-000000001.released.json'),
                       Path('daily-pending-20261220-000000-000000001.result.json'))
        dialog = self.dialog()
        self.assertEqual(dialog.list.count(), 1)
        dialog.list.setCurrentRow(0)
        self.assertFalse(dialog.archive_button.isEnabled())
        self.assertIn('daily-pending-20261220-000000-000000001.released.json', dialog.detail.text())
        self.assertIn('助手内不能解除', dialog.detail.text())
        self.assertNotIn(self.tmp.name, dialog.detail.text())

    def test_unexpected_os_error_in_archive_is_shown_not_raised(self):
        self.write('daily-pending.json', daily_record())
        dialog = self.dialog()
        dialog.list.setCurrentRow(0)
        with patch('src.overview.archive_pending_record', side_effect=PermissionError('AV')):
            self.answer_box(dialog, button=ARCHIVE)
        self.assertIn('未归档', dialog.status.text())
        self.assertIn('PermissionError', dialog.status.text())
        self.assertEqual(dialog.list.count(), 1)

    def test_listing_denied_shows_notice_and_overview_entry(self):
        from src.daily_flow.contracts import ModuleResult, ModuleStatus
        from src.daily_flow.report import DailyReport
        from src.overview import PENDING_ENTRY, Overview, PendingWatch
        watch = PendingWatch(None, self.journal, self.leases, interval_ms=3_600_000)
        self.addCleanup(watch.deleteLater)
        self.app.processEvents()
        self.assertIsNone(watch.notice)
        with patch('os.scandir', side_effect=PermissionError('listing denied')):
            notice = watch.check()
            self.assertIsNotNone(notice)
            self.assertIn('归档异常保护记录', shown_text(notice))
            done = DailyReport.create()
            done.modules.append(ModuleResult('mail', ModuleStatus.COMPLETED, '邮件'))
            view = Overview()
            self.addCleanup(view.deleteLater)
            view.pending_journal = self.journal
            view.show_observation(done.finish('completed').to_observation())
            self.assertIn(PENDING_ENTRY, view.toPlainText())
            dialog = self.dialog()
            dialog.list.setCurrentRow(0)
            self.assertIn('无法列出配置目录', dialog.detail.text())
            self.assertFalse(dialog.archive_button.isEnabled())
        self.assertIsNone(watch.check())  # 恢复权限后没有记录，不再提示
        self.assertEqual(self.dialog().list.count(), 0)

    def test_empty_list_disables_archive(self):
        dialog = self.dialog()
        self.assertEqual(dialog.list.count(), 0)
        self.assertFalse(dialog.archive_button.isEnabled())
        self.assertIn('没有待核验记录', dialog.detail.text())

    def test_overview_entry_appears_only_for_pending_and_click_opens_manager(self):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication
        from src.daily_flow.contracts import ModuleResult, ModuleStatus
        from src.daily_flow.report import DailyReport
        from src.overview import PENDING_ENTRY, Overview, PendingRecordsDialog

        done = DailyReport.create()
        done.modules.append(ModuleResult('mail', ModuleStatus.COMPLETED, '邮件'))
        view = Overview()
        view.pending_journal = self.journal
        self.addCleanup(view.deleteLater)
        view.show_observation(done.finish('completed').to_observation())
        self.assertNotIn(PENDING_ENTRY, view.toPlainText())

        # 只有咖啡记录：一键日常全部完成，也要给出入口（Codex P2）。
        self.journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程',
                                                      mutating=True))
        self.assertFalse(self.journal.has_pending())
        view.show_observation(done.to_observation())
        self.assertIn(PENDING_ENTRY, view.toPlainText())
        (self.dir / 'daily-pending-coffee.json').unlink()

        self.write('daily-pending.json', daily_record())
        message = self.journal.pending_message()
        blocked = DailyReport.create()
        blocked.modules.append(ModuleResult('mail', ModuleStatus.UNCERTAIN, '邮件', note=message))
        blocked.pending = True
        blocked.notes.append(message)
        view.resize(700, 500)
        view.show_observation(blocked.finish('uncertain').to_observation())
        view.show()
        self.app.processEvents()
        text = view.toPlainText()
        self.assertIn(PENDING_ENTRY, text)
        self.assertNotIn(self.tmp.name, text)
        self.assertNotIn(ACCOUNT, text)

        opened = []
        view.open_pending_manager = lambda *a, **k: opened.append(True)
        cursor = view.document().find(PENDING_ENTRY)
        rect = view.cursorRect(cursor)
        # 选区光标停在链接文字末尾，向左 8 像素仍在链接上。通过视口的真实鼠标事件触发。
        point = QPointF(rect.x() - 8, rect.center().y())
        global_point = QPointF(view.viewport().mapToGlobal(point.toPoint()))
        for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            buttons = Qt.MouseButton.LeftButton if kind == QEvent.Type.MouseButtonPress else Qt.MouseButton.NoButton
            QApplication.sendEvent(view.viewport(), QMouseEvent(kind, point, global_point, Qt.MouseButton.LeftButton,
                                                                buttons, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(opened, [True])
        del view.open_pending_manager
        dialog = view.open_pending_manager(self.journal, self.leases)
        self.assertIsInstance(dialog, PendingRecordsDialog)
        self.assertEqual(dialog.list.count(), 1)
        dialog.close()
        self.assertTrue((self.dir / 'daily-pending.json').exists())



# ---- #143：受阻提示直达该笔记录、常驻入口、读取失败不显示为零笔 ----
# 新接口按名字取：旧代码上缺接口时表现为断言失败，而不是导入错误。
from src.daily_flow import journal as _journal_module


def api(test, name, module=_journal_module):
    value = getattr(module, name, None)
    test.assertIsNotNone(value, f'缺少 {getattr(module, "__name__", type(module).__name__)}.{name}')
    return value


class BlockedRecordTests(Fixture):
    def messages(self):
        """各作用域 assert_clear 实际抛出的提示，以及它应当指向的记录文件。"""
        out = {}
        for kind, writer, scope in (
                (DAILY, lambda: self.write('daily-pending.json', daily_record()), self.journal),
                (COFFEE, lambda: self.write('daily-pending-coffee.json', coffee_record()), self.journal.coffee_reward()),
                (VINE_SHOP, lambda: self.write('daily-pending-vine-shop.json', vine_record()), self.journal.vine_shop()),
                (LEGACY_ESTATE, lambda: self.write('estate-pending.txt', '2026-12-18 08:30:00 可获得奖励'.encode('utf8')),
                 self.journal)):
            for file in list(self.dir.iterdir()):
                file.unlink()
            writer()
            with self.assertRaises(PendingOperationError) as caught:
                scope.assert_clear()
            out[kind] = str(caught.exception)
        for file in list(self.dir.iterdir()):
            file.unlink()
        return out

    def test_every_block_message_is_recognised_and_unrelated_errors_are_not(self):
        is_block = api(self, 'is_pending_block')
        for kind, message in self.messages().items():
            with self.subTest(kind):
                self.assertTrue(is_block(message))
        self.write('daily-pending.json', b'{broken')
        with self.assertRaises(PendingOperationError) as caught:
            self.journal.assert_clear()
        self.assertTrue(is_block(str(caught.exception)))
        self.assertTrue(is_block('待核验记录无法读取，保留原记录并停止输入。'))
        for other in ('', None, '游戏窗口失去焦点，已停止', 'Stopped', '本次弹层关闭权限无效'):
            self.assertFalse(is_block(other), other)

    def test_block_points_to_exactly_the_record_that_blocked(self):
        blocking = api(self, 'blocking_records')
        messages = self.messages()
        self.write_all()
        records = list_pending_records(self.journal)
        self.assertEqual(len(records), 4)
        for kind, message in messages.items():
            with self.subTest(kind):
                self.assertEqual([r.kind for r in blocking(message, records)], [kind])

    def test_blocker_and_unlistable_messages_point_to_the_protection_record(self):
        from src.daily_flow.journal import _write_blocker
        blocking = api(self, 'blocking_records')
        self.write_all()
        blocker = _write_blocker(self.journal, Path('x.released.json'), Path('x.result.json'))
        message = self.journal.pending_message()
        self.assertEqual([r.file_name for r in blocking(message, list_pending_records(self.journal))],
                         [blocker.name])
        blocker.unlink()
        with patch('os.scandir', side_effect=PermissionError('denied')):
            message = self.journal.pending_message()
            records = list_pending_records(self.journal)
        self.assertEqual([r.kind for r in blocking(message, records)], [BLOCKER])

    def test_block_that_names_no_file_points_to_no_record(self):
        # 复核 #143：报错没写明记录文件时，不能把任何一笔（例如无关的咖啡记录）当成原因。
        blocking = api(self, 'blocking_records')
        self.write_all()
        records = list_pending_records(self.journal)
        scoped = [r for r in records if r.kind in (COFFEE, VINE_SHOP)]
        for message in ('有待核验记录或已超时，不再等待', '红藤升级结果不明，已停止并保留记录，不重试',
                        '已核验出售，未核验替换商品买入', '上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。'):
            with self.subTest(message):
                self.assertEqual(blocking(message, records), [])
                self.assertEqual(blocking(message, scoped), [])
        # 文件名只按完整名字匹配：daily-pending.json 不会命中 daily-pending-coffee.json。
        self.assertEqual([r.kind for r in blocking('待核文件=configs/daily-pending.json（非日志）', records)], [DAILY])
        self.assertEqual(blocking('待核文件=configs/daily-pending.json', scoped), [])

    def test_short_reason_names_task_action_time_without_private_text(self):
        self.write_all()
        for record in list_pending_records(self.journal):
            with self.subTest(record.kind):
                reason = api(self, 'short_reason', record)
                text = reason if isinstance(reason, str) else reason()
                self.assertIn(record.title, text)
                self.assertIn(record.operation, text)
                self.assertIn(record.created_at[:10], text)
                for secret in (ACCOUNT, UID, '1766000000000000001', self.tmp.name, '发送异常'):
                    self.assertNotIn(secret, text)
                self.assertLessEqual(len(text), 80)

    def test_read_error_text_is_actionable(self):
        text = api(self, 'read_error_text')
        error = text(PermissionError('denied'))
        for word in ('PermissionError', '权限', '保护仍有效'):
            self.assertIn(word, error)
        self.assertIn('保护仍有效', text(ValueError('scoped')))


# 各拦截点实际抛出的报错（原文照抄，测试会核对仍在源码里），以及受阻提示应当怎样处理。
# blocked：已有记录阻止了任务；按报错里的记录文件名直达那一笔，报错没写文件名时只说无法确定是哪一笔。
# kept：本次提交后结果不明、记录刚保留；只提示去哪里找，不引导归档。
# 空：与待核验记录无关，或是运行中的内部保护（没有记录能对应），不弹提示。
RAISE_SITES = [
    ('src/child_session_runtime.py', '上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。', 'blocked'),
    ('src/estate_live.py', '上次领取结果未核实，已阻止重复操作。请先人工核账，见 README。', 'blocked'),
    ('src/child_session_runtime.py', '上一笔提交尚未核验，未点击。', ''),
    ('src/daily_flow/actions.py', '上一笔提交尚未核验，禁止新的输入。', ''),
    ('src/daily_flow/actions.py', '非法待核验续步', ''),
    ('src/estate_local.py', '上一笔结果不明，禁止重复提交。', ''),
    ('src/game_start.py', '无法核验白银之城官方启动器的签名，未启动。请从官方入口打开游戏后重试。', ''),
    ('src/game_start.py', '未找到可核验的官方启动入口。请先从官方启动器进入游戏一次，助手会连接现有窗口。', ''),
    ('src/daily_flow/modules/coffee_reward.py', '咖啡工坊领奖记录缺失，未提交', ''),
    ('src/daily_flow/modules/coffee_reward.py', '咖啡工坊领奖结果不明，保留待核验记录，不重试', 'kept'),
    ('src/daily_flow/modules/vine_reward.py', '红藤领奖记录缺失，未提交', ''),
    ('src/daily_flow/modules/vine_shop.py', '红藤升级记录缺失，未提交', ''),
    ('src/daily_flow/modules/vine_shop.py', '红藤升级结果不明，已停止并保留记录，不重试', 'kept'),
    ('src/daily_flow/modules/vine_shop.py', '已核验出售，替换商品变更，未购买', ''),
    ('src/daily_flow/modules/vine_shop.py', '已核验出售，未核验替换商品买入', ''),
    ('src/daily_flow/modules/vine_sale.py', '无法记录出售，未提交', ''),
    ('src/daily_flow/modules/vine_sale.py', '出售派发边界未记录', ''),
    ('src/daily_flow/modules/reward_cycle.py', '领取记录缺失', ''),
    ('src/daily_flow/modules/pc_cycle.py', '存在待核验记录，未补按 Esc', 'blocked'),
    ('src/daily_flow/modules/pc_cycle.py', '漫游状态冲突或存在待核验记录，已停止', 'blocked'),
    ('src/daily_flow/modules/training_run.py', '未取得领取记录', ''),
    ('src/daily_flow/modules/training_run.py', '单倍提交后出现双倍标记，需人工核对', ''),
    ('src/daily_flow/modules/combat.py', '缺少已核验的预警模板：', ''),
    ('src/tasks/DailyUnifiedTask.py', '有待核验记录或已超时，不再等待', 'blocked'),
    ('src/daily_flow/journal.py', '待核验记录无法读取，保留原记录并停止输入。', 'blocked'),
    ('src/daily_flow/journal.py', '地产待核验记录存在', 'blocked'),
    ('src/daily_flow/journal.py', '本次弹层关闭权限无效', ''),
    ('src/daily_flow/journal.py', '待核验记录与本次回执不匹配，保留原记录。', 'kept'),
    ('src/daily_flow/journal.py', '缺少核验证据，不能清除待核验记录。', 'kept'),
    ('src/daily_flow/journal.py', '待核验记录一直被其他程序占用，没能更新，这一笔按结果不明保留。', 'kept'),
]


class RaiseSiteTests(Fixture):
    def test_every_raise_site_message_is_classified(self):
        classify = api(self, 'classify_block')
        root = Path(__file__).resolve().parents[1]
        for path, message, kind in RAISE_SITES:
            with self.subTest(message):
                self.assertIn(message, (root / path).read_text(encoding='utf8'), f'{path} 已不再写这句')
                found = classify(message)
                self.assertEqual(found.kind, kind)
                self.assertIsNone(found.file_name)  # 这些报错都没写明记录文件
                self.assertEqual(api(self, 'is_pending_block')(message), bool(kind))

    def test_composed_uncertain_messages(self):
        classify = api(self, 'classify_block')
        from src.daily_flow.modules.vine_reward import RewardUncertain
        message = str(RewardUncertain('回执与预期不符', '。此前已核验领取 1/3'))
        self.assertEqual(classify(message).kind, 'kept')
        for text in ('', None, 'Stopped', '游戏窗口失去焦点，已停止', '超过总超时，禁止新的输入。'):
            self.assertEqual(classify(text).kind, '')

    def test_assert_clear_messages_identify_their_file(self):
        classify = api(self, 'classify_block')
        cases = {
            'daily-pending.json': (lambda: self.write('daily-pending.json', daily_record()), self.journal),
            'daily-pending-coffee.json': (lambda: self.write('daily-pending-coffee.json', coffee_record()),
                                          self.journal.coffee_reward()),
            'daily-pending-vine-shop.json': (lambda: self.write('daily-pending-vine-shop.json', vine_record()),
                                             self.journal.vine_shop()),
            'estate-pending.txt': (lambda: self.write('estate-pending.txt', '2026-12-18 08:30:00 可获得奖励'.encode()),
                                   self.journal),
        }
        for name, (writer, scope) in cases.items():
            with self.subTest(name):
                for file in list(self.dir.iterdir()):
                    file.unlink()
                writer()
                with self.assertRaises(PendingOperationError) as caught:
                    scope.assert_clear()
                found = classify(str(caught.exception))
                self.assertEqual((found.kind, found.file_name), ('blocked', name))


class ReceiptRuleTests(Fixture):
    """只有同一笔的可靠回执才能核验；时间、重启、余额、清日志都不能解除（回归保护，main 上同样成立）。"""

    def begin(self):
        return self.journal.begin(ActionPlan('mail', 'mail-1', 'mail', 'mail_all', '邮件', mutating=True))

    def test_time_restart_balance_or_cleared_logs_do_not_unlock(self):
        token = self.begin()
        old = time.time() - 30 * 86400
        os.utime(self.dir / 'daily-pending.json', (old, old))
        logs = Path(self.tmp.name) / 'logs'
        logs.mkdir()
        (logs / 'ok-script.log').write_text('log', encoding='utf8')
        for file in logs.iterdir():
            file.unlink()
        logs.rmdir()
        restarted = ActionJournal(self.dir / 'daily-pending.json', self.dir / 'estate-pending.txt')
        self.assertTrue(restarted.has_pending())
        with self.assertRaises(PendingOperationError):
            restarted.confirm(token, evidence='')  # 只凭余额或时间、没有回执内容
        with self.assertRaises(PendingOperationError):
            restarted.confirm('mail:mail-1:1', evidence='同页读回')  # 别的那一笔的回执
        self.assertTrue((self.dir / 'daily-pending.json').exists())
        restarted.confirm(token, evidence='同一笔只读回执')
        self.assertFalse(restarted.has_pending())

    def test_matching_token_in_a_broken_record_cannot_unlock_after_restart(self):
        token = self.begin()
        data = self.write('daily-pending.json', {'token': token})
        restarted = ActionJournal(self.journal.path, self.journal.legacy_path)
        with self.assertRaises(PendingOperationError):
            restarted.confirm(token, '同页读回')
        self.assertEqual(self.journal.path.read_bytes(), data)

    def test_missing_receipt_cannot_be_converted_to_text_and_unlock(self):
        token = self.begin()
        before = self.tree()
        for evidence in (None, False, 0, '  '):
            with self.subTest(evidence=evidence), self.assertRaises(PendingOperationError):
                self.journal.confirm(token, evidence)
            self.assertEqual(self.tree(), before)

    def test_scoped_records_block_only_their_scope(self):
        self.journal.coffee_reward().begin(ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim', '行程',
                                                      mutating=True))
        self.assertFalse(self.journal.has_pending())  # 免费刷关、其他任务继续
        self.assertTrue(self.journal.coffee_reward().has_pending())
        self.assertFalse(self.journal.vine_shop().has_pending())
        (self.dir / 'daily-pending-coffee.json').unlink()
        self.journal.vine_shop().begin(ActionPlan('vine', 'shop_upgrade', 'shop', 'vine_upgrade', '线索',
                                                  mutating=True))
        self.assertFalse(self.journal.has_pending())  # 正常出牌不受影响
        self.assertTrue(self.journal.vine_shop().has_pending())
        self.assertFalse(self.journal.coffee_reward().has_pending())
        self.write('estate-pending.txt', '2026-12-18 08:30:00 可获得奖励'.encode('utf8'))
        for scope in (self.journal, self.journal.coffee_reward(), self.journal.vine_shop()):
            self.assertTrue(scope.has_pending())  # 全局记录各作用域都保护


@unittest.skipUnless(importlib.util.find_spec('PySide6'), '离屏界面测试需要 PySide6（Windows 运行环境自带）')
class RecoveryOffscreenTests(Fixture):
    """#143 的界面。"""
    setUpClass = classmethod(PendingRecordsOffscreenTests.setUpClass.__func__)
    dialog = PendingRecordsOffscreenTests.dialog

    def tearDown(self):
        from shiboken6 import isValid
        from PySide6.QtWidgets import QApplication, QDialog
        overview = self.overview()
        for name in ('_manager', '_prompt'):
            widget = getattr(overview, name, None)
            if widget is not None and isValid(widget):
                widget.close()
            if hasattr(overview, name):
                setattr(overview, name, None)
        overview._seen.clear()  # 用例之间不带走「已经看过」
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QDialog) and widget.isVisible():
                widget.close()
        super().tearDown()

    def write_scoped(self):
        """日常、咖啡和红藤商店三笔，不含地产：地产记录会先于作用域记录阻止所有任务。"""
        files = self.write_all()
        (self.dir / 'estate-pending.txt').unlink()
        files.pop('estate-pending.txt')
        return files

    def overview(self):
        import importlib
        return importlib.import_module('src.overview')

    def message(self, scope):
        with self.assertRaises(PendingOperationError) as caught:
            scope.assert_clear()
        return str(caught.exception)

    def prompt(self, message):
        show = api(self, 'show_blocked_prompt', self.overview())
        prompt = show(message, self.journal, self.leases)
        self.assertIsNotNone(prompt)
        self.addCleanup(lambda: prompt.close() if __import__('shiboken6').isValid(prompt) else None)
        return prompt

    prompt_text = staticmethod(shown_text)

    def buttons(self, prompt):
        from PySide6.QtWidgets import QPushButton
        return {b.text(): b for b in prompt.findChildren(QPushButton)}

    def test_prompt_shows_short_reason_and_three_actions_for_the_blocking_record(self):
        self.write_scoped()
        message = self.message(self.journal.coffee_reward())
        prompt = self.prompt(message)
        text = self.prompt_text(prompt)
        self.assertIn('咖啡工坊领奖记录', text)
        self.assertIn('coffee:coffee_reward', text)
        self.assertIn('2026-12-19', text)
        self.assertIn('影响', text)
        self.assertIn('核对', text)
        for secret in (ACCOUNT, UID, self.tmp.name, '1766000000000000002'):
            self.assertNotIn(secret, text)
        self.assertEqual(set(self.buttons(prompt)), {'查看详情', '我已核对，归档此笔', '取消'})
        self.assertEqual(prompt.target.kind, COFFEE)

    def test_cancel_or_close_keeps_every_file_and_entry_stays_findable(self):
        self.write_all()
        before = self.tree()
        prompt = self.prompt(self.message(self.journal))
        self.buttons(prompt)['取消'].click()
        self.assertEqual(self.tree(), before)
        prompt = self.prompt(self.message(self.journal))
        prompt.close()
        self.assertEqual(self.tree(), before)
        page = api(self, 'PendingPage', self.overview())(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        self.assertIn('4 笔', page.summary.text())
        self.assertTrue(self.journal.has_pending())

    def test_prompt_starts_on_cancel_and_enter_or_escape_only_closes_it(self):
        from PySide6.QtCore import Qt
        from shiboken6 import isValid
        from src.daily_flow.failure import ResultView
        self.write_scoped()
        message, before = self.message(self.journal.coffee_reward()), self.tree()
        result = ResultView('咖啡工坊', headline='咖啡工坊：提交结果不明', first='窗口失焦', detail='建议')
        for extra in (None, result):
            for key in (Qt.Key.Key_Return, Qt.Key.Key_Space, Qt.Key.Key_Escape):
                with self.subTest(key=key, diagnosis=extra is not None):
                    prompt = self.overview().show_blocked_prompt(message, self.journal, self.leases, '咖啡工坊', extra)
                    self.app.processEvents()
                    self.assertTrue(prompt.archive_button.isEnabled())
                    self.assertEqual([b.text() for b in self.buttons(prompt).values() if b.isDefault()], [CANCEL])
                    self.assertEqual(prompt.focusWidget().text(), CANCEL)
                    self.press(prompt.focusWidget(), key)
                    self.assertFalse(isValid(prompt) and prompt.isVisible())
                    self.assertIsNone(confirm_box())
                    self.assertIsNone(self.overview()._manager)  # 没有走到归档那一步
                    self.assertEqual(self.tree(), before)

    def test_view_details_opens_manager_on_that_record(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.vine_shop()))
        self.buttons(prompt)['查看详情'].click()
        manager = self.overview()._manager
        self.assertIsNotNone(manager)
        self.assertEqual(manager.selected().kind, VINE_SHOP)
        self.assertIn('红藤秘弈', manager.detail.text())

    def answer_next_box(self, button):
        from PySide6.QtCore import QTimer
        seen = {}

        def answer():
            box = confirm_box()
            seen['box'] = box is not None
            if box is not None:
                seen['text'] = shown_text(box)
                seen['center'] = box.geometry().center()
                press_button(box, button)

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(answer)
        timer.start(50)
        seen['timer'] = timer
        self.addCleanup(timer.stop)  # 没弹框时也停掉，免得它去点下一个用例的确认框
        return seen

    def settle(self):
        from PySide6.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        QTimer.singleShot(120, loop.quit)
        loop.exec()

    def test_archive_this_one_moves_only_that_record_and_refreshes(self):
        files = self.write_scoped()
        page = api(self, 'PendingPage', self.overview())(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        before = self.tree()
        seen = self.answer_next_box(CANCEL)
        self.buttons(prompt)['我已核对，归档此笔'].click()
        self.assertTrue(seen.get('box'))
        self.assertEqual(self.tree(), before)  # 二次确认选「取消」：不动任何文件
        self.assertTrue(prompt.isVisible())  # 未归档时提示留着，并说明原因
        self.assertIn('已取消', self.prompt_text(prompt))
        seen = self.answer_next_box(ARCHIVE)
        self.buttons(prompt)['我已核对，归档此笔'].click()
        self.assertIn('daily-pending-coffee.json', seen['text'])
        self.assertIn('不代表到账', seen['text'])
        self.assertFalse((self.dir / 'daily-pending-coffee.json').exists())
        for name in ('daily-pending.json', 'daily-pending-vine-shop.json'):
            self.assertEqual((self.dir / name).read_bytes(), files[name])
        archived = self.archived()
        self.assertEqual(sum(name.endswith('.result.json') for name in archived), 1)
        result = json.loads((self.dir / ARCHIVE_DIR_NAME / next(n for n in archived if n.endswith('.result.json')))
                            .read_text(encoding='utf8'))
        self.assertEqual(result['status'], '已归档')
        self.assertIn('不代表游戏到账', result['note'])
        self.assertIn('2 笔', page.summary.text())  # 立即刷新常驻入口
        self.assertIn('不代表到账', self.overview()._manager.status.text())

    def test_archive_refuses_when_record_changed_after_prompt(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        replaced = coffee_record()
        replaced['token'] = 'coffee:coffee_reward:1766000000000000099'
        data = self.write('daily-pending-coffee.json', replaced)
        seen = self.answer_next_box(ARCHIVE)
        self.buttons(prompt)['我已核对，归档此笔'].click()
        self.settle()
        self.assertFalse(seen.get('box'))  # 不对换过的那一笔弹确认
        self.assertIsNone(self.overview()._manager.selected())
        self.assertEqual((self.dir / 'daily-pending-coffee.json').read_bytes(), data)
        self.assertFalse(self.archived())
        self.assertIn('已变化', self.prompt_text(prompt))

    def assert_view_all_only(self, prompt, before):
        self.assertIsNone(prompt.target)
        self.assertEqual(set(self.buttons(prompt)), {'查看全部记录', '取消'})
        self.buttons(prompt)['查看全部记录'].click()
        manager = self.overview()._manager
        self.assertIsNone(manager.selected())  # 不预选任何一笔
        self.assertFalse(manager.archive_button.isEnabled())
        self.assertEqual(manager.list.count(), len(list_pending_records(self.journal)))
        self.assertEqual(self.tree(), before)

    def test_kept_record_after_submit_names_no_cause_and_offers_no_archive(self):
        # 复核 #143 的复现：红藤商店结果不明时，不能把无关的咖啡 20 行程记录当成原因并提供归档。
        self.write('daily-pending-coffee.json', coffee_record())
        self.write('daily-pending-vine-shop.json', vine_record())
        before = self.tree()
        prompt = self.prompt('红藤升级结果不明，已停止并保留记录，不重试')
        text = self.prompt_text(prompt)
        self.assertNotIn('咖啡', text)
        self.assertIn('已经记下，没有重复点', text)
        self.assertIn('不用手动归档', text)
        self.assert_view_all_only(prompt, before)

    def test_block_without_file_name_says_record_cannot_be_determined(self):
        self.write('daily-pending-coffee.json', coffee_record())
        before = self.tree()
        prompt = self.prompt('有待核验记录或已超时，不再等待')
        self.assertIn('无法确定', self.prompt_text(prompt))
        self.assertNotIn('咖啡', self.prompt_text(prompt))
        self.assert_view_all_only(prompt, before)

    def test_named_record_that_is_gone_is_not_replaced_by_another(self):
        self.write('daily-pending-coffee.json', coffee_record())
        before = self.tree()
        prompt = self.prompt('存在未核验的日常操作记录，禁止新的自动输入；请先人工核对（待核文件=configs/daily-pending.json）。')
        self.assertIn('没有找到', self.prompt_text(prompt))
        self.assertIn('daily-pending.json', self.prompt_text(prompt))
        self.assert_view_all_only(prompt, before)

    def test_unidentified_block_with_nothing_pending_shows_no_prompt(self):
        show = api(self, 'show_blocked_prompt', self.overview())
        self.assertIsNone(show('有待核验记录或已超时，不再等待', self.journal, self.leases))
        self.assertIsNone(show('游戏窗口失去焦点', self.journal, self.leases))
        self.write('daily-pending-coffee.json', coffee_record())
        for unrelated in ('游戏窗口失去焦点', '已核验出售，未核验替换商品买入', '上一笔提交尚未核验，禁止新的输入。'):
            self.assertIsNone(show(unrelated, self.journal, self.leases), unrelated)  # 有记录也不借题提示
        (self.dir / 'daily-pending-coffee.json').unlink()
        # 读不出时仍要提示，不当作没有记录。
        overview = self.overview()
        with patch.dict(overview.__dict__, {'list_pending_records': lambda *_a, **_k: (_ for _ in ()).throw(
                PermissionError('denied'))}):
            prompt = self.prompt('有待核验记录或已超时，不再等待')
        self.assertIn('无法读取', self.prompt_text(prompt))

    def test_notification_during_confirmation_is_shown_afterwards(self):
        from PySide6.QtCore import QTimer
        self.write_scoped()
        overview = self.overview()
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        vine_message = self.message(self.journal.vine_shop())
        during = {}

        def notify_then_answer():
            during['kept'] = overview.show_blocked_prompt(vine_message, self.journal, self.leases) is prompt
            press_button(confirm_box(), CANCEL)

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(notify_then_answer)
        timer.start(50)
        try:
            self.buttons(prompt)['我已核对，归档此笔'].click()
        finally:
            timer.stop()
        self.assertTrue(during['kept'])  # 确认期间不替换正在用的提示
        self.settle()
        latest = overview._prompt
        self.assertIsNotNone(latest)
        self.assertIsNot(latest, prompt)
        self.assertEqual(latest.target.kind, VINE_SHOP)  # 确认结束后补上最新的一条
        self.assertTrue((self.dir / 'daily-pending-coffee.json').exists())

    # ---- PR #153 复核：过期或读不出的目标不能落到别的记录上 ----
    def assert_detail_matches_selection(self, manager):
        from src.daily_flow.report import record_summary
        record = manager.selected()
        if record is None:
            self.assertFalse(manager.archive_button.isEnabled())
            self.assertNotIn('待核文件=', manager.detail.text())  # 不显示别的记录的详情
        else:
            self.assertIn(record_summary(record), manager.detail.text())
            self.assertEqual(manager.archive_button.isEnabled(), record.archivable)

    def test_link_to_record_that_is_gone_selects_nothing_in_both_opening_paths(self):
        self.write_scoped()
        overview = self.overview()
        coffee = next(r for r in list_pending_records(self.journal) if r.kind == COFFEE)
        archive_pending_record(coffee, confirmed=True, journal=self.journal, lease_manager=self.leases)
        for opened_before in (False, True):
            with self.subTest(opened_before=opened_before):
                if opened_before:
                    first = overview.open_pending_manager(self.journal, self.leases, 'daily-pending.json')
                    self.assertEqual(first.selected().kind, DAILY)
                manager = overview.open_pending_manager(self.journal, self.leases, 'daily-pending-coffee.json')
                self.assertIsNone(manager.selected())
                self.assertFalse(manager.archive_button.isEnabled())
                self.assertIn('daily-pending-coffee.json', manager.detail.text())
                self.assertIn('可能已核验或归档', manager.detail.text())
                self.assert_detail_matches_selection(manager)
                manager.close()
                self.app.processEvents()

    def test_prompt_whose_record_was_archived_meanwhile_selects_nothing(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        coffee = next(r for r in list_pending_records(self.journal) if r.kind == COFFEE)
        archive_pending_record(coffee, confirmed=True, journal=self.journal, lease_manager=self.leases)
        before = self.tree()
        self.buttons(prompt)['查看详情'].click()
        manager = self.overview()._manager
        self.assertIsNone(manager.selected())
        self.assertIn('可能已核验或归档', manager.detail.text())
        seen = self.answer_next_box(ARCHIVE)
        self.buttons(prompt)['我已核对，归档此笔'].click()
        self.settle()
        self.assertFalse(seen.get('box'))  # 不对别的记录弹确认
        self.assertEqual(self.tree(), before)

    def unreadable(self, name):
        real_open = Path.open

        def guarded(path, *args, **kwargs):
            if Path(path).name == name:
                raise PermissionError('denied')
            return real_open(path, *args, **kwargs)
        return patch.object(Path, 'open', guarded)

    def test_named_record_that_cannot_be_read_is_not_offered_as_target(self):
        self.write_scoped()
        before = self.tree()
        message = self.message(self.journal.coffee_reward())
        with self.unreadable('daily-pending-coffee.json'):
            prompt = self.prompt(message)
            text = self.prompt_text(prompt)
            self.assertIn('无法读取', text)
            self.assertIn('权限', text)
            self.assertIsNone(prompt.target)
            self.assertEqual(set(self.buttons(prompt)), {'查看全部记录', '取消'})
            self.buttons(prompt)['查看全部记录'].click()
            manager = self.overview()._manager
            self.assertIsNone(manager.selected())
            self.assertFalse(manager.archive_button.isEnabled())
            manager.select_record('daily-pending-coffee.json')
            self.assertIn('解除文件占用后刷新', manager.detail.text())
        self.assertEqual(self.tree(), before)
        # 能读但格式不对的记录仍按报错所指那一笔显示，只是不能归档。
        self.write('daily-pending-coffee.json', b'{broken')
        prompt = self.prompt(message)
        self.assertEqual(prompt.target.kind, COFFEE)
        self.assertFalse(self.buttons(prompt)['我已核对，归档此笔'].isEnabled())
        self.assertIn('查看详情', self.buttons(prompt))

    def test_same_name_replacement_requires_a_new_selection(self):
        name = 'daily-pending-coffee.json'
        self.write(name, coffee_record())
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        manager = prompt.view_details()
        self.assertEqual(manager.selected(), prompt.target)
        data = self.write(name, dict(coffee_record(), token='coffee:coffee_reward:99'))
        manager.refresh()
        self.assertIsNone(manager.selected())
        prompt.view_details()
        self.assertIsNone(manager.selected())
        self.assertIn('变化', manager.detail.text())
        self.assertFalse(manager.archive_button.isEnabled())
        self.assertEqual(self.tree(), {name: data})

    def test_manager_keeps_selection_by_name_and_never_preselects(self):
        self.write('daily-pending-coffee.json', coffee_record())
        self.write('daily-pending-vine-shop.json', vine_record())
        dialog = self.dialog()
        self.assertIsNone(dialog.selected())  # 首次打开不预选
        self.assert_detail_matches_selection(dialog)
        dialog.select_record('daily-pending-vine-shop.json')
        self.write('daily-pending.json', daily_record())  # 新记录排在前面
        dialog.refresh()
        self.assertEqual(dialog.selected().kind, VINE_SHOP)  # 按文件名保留原选择
        self.assert_detail_matches_selection(dialog)
        lease = self.leases.acquire()
        try:
            seen = self.answer_next_box(ARCHIVE)
            dialog.archive_button.click()
        finally:
            lease.release()
        self.assertTrue(seen.get('box'))
        self.assertEqual(dialog.selected().kind, VINE_SHOP)  # 被拒绝时仍是这一笔
        self.assert_detail_matches_selection(dialog)
        self.settle()
        seen = self.answer_next_box(ARCHIVE)
        dialog.archive_button.click()
        self.assertTrue(seen.get('box'))
        self.assertFalse((self.dir / 'daily-pending-vine-shop.json').exists())
        self.assertIsNone(dialog.selected())  # 归档后不自动选中下一笔
        self.assertFalse(dialog.archive_button.isEnabled())
        self.assert_detail_matches_selection(dialog)
        self.assertEqual(dialog.list.count(), 2)

    # ---- 只有玩家自己选的才算选中：列表得到焦点时 Qt 会把第一笔设为当前行，但没有高亮 ----
    def open_manager(self, select=None):
        manager = self.overview().open_pending_manager(self.journal, self.leases, select)
        self.app.processEvents()
        return manager

    def come_back(self, manager):
        """相当于切到游戏再切回来：窗口重新激活时，Qt 把焦点交还给列表。"""
        from PySide6.QtCore import Qt
        manager.activateWindow()
        self.app.processEvents()
        manager.list.clearFocus()
        manager.list.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        self.app.processEvents()
        self.assertTrue(manager.list.hasFocus())

    def press(self, widget, key):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtWidgets import QApplication
        widget.setFocus()
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier))

    def click_row(self, manager, row, ctrl=False):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication
        view = manager.list.viewport()
        at = manager.list.visualItemRect(manager.list.item(row)).center()
        keys = Qt.KeyboardModifier.ControlModifier if ctrl else Qt.KeyboardModifier.NoModifier
        left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
        for kind, held in ((QEvent.Type.MouseButtonPress, left), (QEvent.Type.MouseButtonRelease, none)):
            QApplication.sendEvent(view, QMouseEvent(kind, QPointF(at), QPointF(view.mapToGlobal(at)), left, held, keys))

    def assert_picked(self, manager, row):
        """row 为 None 时什么都没选中，也不能归档。高亮、详情和归档按钮说的必须是同一笔。"""
        self.assertEqual([manager.list.row(item) for item in manager.list.selectedItems()], [] if row is None else [row])
        self.assertEqual(manager.selected(), None if row is None else manager.records[row])
        self.assertEqual(manager.archive_button.isEnabled(), row is not None)
        self.assert_detail_matches_selection(manager)

    def test_opening_or_coming_back_picks_nothing(self):
        self.write_scoped()
        manager = self.open_manager()
        for moment in ('刚打开', '切回来'):
            with self.subTest(moment=moment):
                self.assert_picked(manager, None)
                self.assertIn('请在上面选择一笔记录', manager.detail.text())
            self.come_back(manager)

    def test_click_arrow_key_and_tab_each_pick_the_highlighted_record(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QPushButton
        self.write_scoped()

        def close_button(manager):
            return next(b for b in manager.findChildren(QPushButton) if b.text() == '关闭')
        for way, row, act in (
                ('鼠标点第二笔', 1, lambda m: self.click_row(m, 1)),
                ('方向键', 0, lambda m: self.press(m.list, Qt.Key.Key_Down)),
                ('Tab 进列表', 0, lambda m: self.press(close_button(m), Qt.Key.Key_Tab)),
                ('Shift+Tab 进列表', 0, lambda m: self.press(m.refresh_button, Qt.Key.Key_Backtab))):
            with self.subTest(way=way):
                manager = self.open_manager()
                act(manager)
                self.assert_picked(manager, row)
                self.come_back(manager)
                self.assert_picked(manager, row)  # 切回来仍是玩家选的那一笔
            manager.close()
            self.app.processEvents()

    def test_single_record_is_picked_by_arrow_key_and_dropped_with_its_highlight(self):
        from PySide6.QtCore import Qt
        self.write('daily-pending.json', daily_record())
        manager = self.open_manager()
        self.press(manager.list, Qt.Key.Key_Down)
        self.assert_picked(manager, 0)
        self.click_row(manager, 0, ctrl=True)  # 按住 Ctrl 点已选中的会取消高亮
        self.assert_picked(manager, None)

    def test_prompt_for_record_that_is_gone_keeps_saying_so(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        (self.dir / 'daily-pending-coffee.json').unlink()
        self.buttons(prompt)['查看详情'].click()
        self.app.processEvents()
        manager = self.overview()._manager
        for moment in ('刚打开', '切回来'):
            with self.subTest(moment=moment):
                self.assert_picked(manager, None)
                self.assertIn('daily-pending-coffee.json 已不在列表中', manager.detail.text())
            self.come_back(manager)

    def test_prompt_for_existing_record_highlights_it_right_away(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.vine_shop()))
        self.buttons(prompt)['查看详情'].click()
        manager = self.overview()._manager
        row = [record.kind for record in manager.records].index(VINE_SHOP)
        self.assert_picked(manager, row)
        self.app.processEvents()
        self.come_back(manager)
        self.assert_picked(manager, row)

    def test_nothing_is_picked_again_after_archiving_one(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        manager = self.open_manager()
        self.click_row(manager, 0)
        for left, button in ((2, manager.archive_button), (1, self.buttons(prompt)['我已核对，归档此笔'])):
            with self.subTest(left=left):
                seen = self.answer_next_box(ARCHIVE)
                button.click()
                self.settle()
                self.assertTrue(seen.get('box'))
                self.assertEqual(manager.list.count(), left)
                self.assertIn('已归档', manager.status.text())
                self.assert_picked(manager, None)
                self.come_back(manager)
                self.assert_picked(manager, None)

    def test_refused_archive_keeps_prompt_and_record_while_task_runs(self):
        self.write_scoped()
        prompt = self.prompt(self.message(self.journal.coffee_reward()))
        before = self.tree()
        lease = self.leases.acquire()  # 有任务正在操作游戏窗口
        try:
            seen = self.answer_next_box(ARCHIVE)
            self.buttons(prompt)['我已核对，归档此笔'].click()
        finally:
            lease.release()
        self.assertTrue(seen.get('box'))
        self.assertEqual(self.tree(), before)
        self.assertTrue(prompt.isVisible())
        self.assertIn('未归档', self.prompt_text(prompt))
        self.assertIn('正在操作游戏窗口', self.prompt_text(prompt))

    def test_unarchivable_record_disables_archive_and_says_why(self):
        self.write('daily-pending.json', b'{broken')
        before = self.tree()
        prompt = self.prompt(self.message(self.journal))
        self.assertFalse(self.buttons(prompt)['我已核对，归档此笔'].isEnabled())
        self.assertIn('不能归档', self.prompt_text(prompt))
        self.assertIn('维护者', self.prompt_text(prompt))
        self.assertNotIn('能确认结果后再归档', self.prompt_text(prompt))
        self.assertTrue(self.buttons(prompt)['查看详情'].isEnabled())
        self.assertEqual(self.tree(), before)

    def test_read_failure_is_actionable_never_zero(self):
        self.write_all()
        message = self.message(self.journal)
        overview = self.overview()
        with patch.dict(overview.__dict__, {'list_pending_records': lambda *_a, **_k: (_ for _ in ()).throw(
                PermissionError('denied'))}), \
                patch.object(_journal_module, 'list_pending_records', side_effect=PermissionError('denied')):
            prompt = self.prompt(message)
            text = self.prompt_text(prompt)
            self.assertIn('无法读取', text)
            self.assertIn('权限', text)
            self.assertNotIn('0 笔', text)
            self.assertEqual(set(self.buttons(prompt)), {'查看全部记录', '取消'})  # 读不出时不提供归档
            dialog = self.dialog()
            self.assertNotIn('没有待核验记录', dialog.detail.text())
            self.assertIn('无法读取', dialog.detail.text())
            page = api(self, 'PendingPage', overview)(self.journal, self.leases)
            self.addCleanup(page.deleteLater)
            self.assertIn('无法读取', page.summary.text())
            self.assertNotIn('0 笔', page.summary.text())
            from PySide6.QtWidgets import QVBoxLayout, QWidget
            host = QWidget()
            self.addCleanup(host.deleteLater)
            button = overview.attach_pending_entry(QVBoxLayout(host), self.journal, self.leases)
            self.assertIsNotNone(button)
            self.assertIn('无法读取', button.text())

    def test_page_tracks_records_and_opens_manager(self):
        page = api(self, 'PendingPage', self.overview())(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        self.assertIn('没有', page.summary.text())
        self.write('daily-pending.json', daily_record())
        page.refresh()
        self.assertIn('1 笔', page.summary.text())
        self.assertIn('mail:mail-1', page.records_text())
        self.assertNotIn(self.tmp.name, page.records_text())
        page.open_button.click()
        self.assertEqual(self.overview()._manager.list.count(), 1)

    def test_page_shows_each_record_and_that_the_next_run_goes_on(self):
        self.journal.for_module('mail').begin(ActionPlan('mail', 'mail-1', 'reward_mail', 'mail_all', '邮件'))
        self.journal.for_module('estate').begin_estate('当前可领取')
        page = self.overview().PendingPage(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        self.assertIn('2 笔', page.summary.text())
        for record in list_pending_records(self.journal):
            self.assertNotIn(record.scope, page.records_text())
            self.assertIn(record.operation, page.records_text())
        self.assertEqual(page.records_text().count('下次运行照常做'), 2)
        page.open_button.click()
        self.assertEqual(self.overview()._manager.list.count(), 2)

    def test_page_shows_empty_records_and_read_error_states(self):
        page = api(self, 'PendingPage', self.overview())(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        self.assertEqual((page.state.tone, page.open_button.isHidden(), page.records_text()), ('success', True, ''))
        self.write_all()
        self.write('daily-pending-coffee.json', b'{broken')
        page.refresh()
        self.assertEqual((page.state.tone, page.open_button.isHidden()), ('warning', False))
        rows = list(page.records.rows)
        self.assertEqual(len(rows), 4)
        text = page.records_text()
        for record in _journal_module.list_pending_records(self.journal):
            effect = record.scope if _journal_module.blocks_all_inputs(record) else '这一局不再买东西' if 'vine' in record.file_name else '下次运行照常做'
            for part in (record.title, effect, record.status):  # 是什么、挡不挡下次运行、什么状态都要看得到
                self.assertIn(part, text)
        self.assertEqual({row.control.property('tone') for row in rows}, {'warning', 'danger'})
        page.refresh()
        self.assertEqual(page.records.rows, rows)  # 内容没变时不重建，定时刷新不闪
        page.refresh([], '无法读取待核验记录（PermissionError）。请检查权限。')
        self.assertEqual((page.state.tone, page.open_button.isHidden(), page.records_text()), ('danger', True, ''))
        self.assertIn('请检查权限', page.hint.text())
        page.refresh()
        self.assertEqual((page.state.tone, len(page.records.rows)), ('warning', 4))

    def test_watch_refreshes_page_and_reports_read_errors(self):
        overview = self.overview()
        page = api(self, 'PendingPage', overview)(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        watch = overview.PendingWatch(None, self.journal, self.leases, interval_ms=3_600_000)
        watch.page = page
        self.addCleanup(watch.deleteLater)
        self.write('daily-pending.json', daily_record())
        watch.check()
        self.assertIn('1 笔', page.summary.text())
        with patch.dict(overview.__dict__, {'list_pending_records': lambda *_a, **_k: (_ for _ in ()).throw(
                PermissionError('denied'))}), \
                patch.object(_journal_module, 'list_pending_records', side_effect=PermissionError('denied')):
            notice = watch.check()
            self.assertIsNotNone(notice)
            self.assertIn('无法读取', shown_text(notice))
            self.assertIn('无法读取', page.summary.text())

    # ---- 提醒：页面或详情窗口开着时不弹，看过的不再弹，新的一笔照常弹 ----
    def watch(self):
        watch = self.overview().PendingWatch(None, self.journal, self.leases, interval_ms=3_600_000)
        self.addCleanup(watch.deleteLater)
        self.app.processEvents()  # 启动时的第一次检查，这时还没有记录
        return watch

    def new_estate_record(self):
        self.write('estate-pending.txt', '2026-12-18 08:30:00 可获得奖励'.encode('utf8'))

    def test_auto_review_waits_without_a_notice_but_stays_on_the_page(self):
        from datetime import datetime, timezone
        from src.daily_flow import free_claim
        watch = self.watch()
        page = watch.page = self.overview().PendingPage(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        with patch.object(free_claim, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 19, 13, tzinfo=timezone.utc)
            effect = '邮件领取全部，游戏日 cn:2026-12-19，账号 ' + 'a'*24
            self.write('daily-pending-mail.json', daily_record(expected_page='reward_mail', expected_effect=effect))
            self.assertIsNone(watch.check())
            self.assertIn('邮件', page.records_text())
            self.write('daily-pending-coffee.json', coffee_record())
            self.assertIsNone(watch.check())
            self.assertIn('不影响下次运行', page.summary.text())
            self.assertIn('咖啡', page.records_text())
            clock.now.return_value = datetime(2026, 12, 20, 13, tzinfo=timezone.utc)
            self.assertIsNone(watch.check())

    def test_notice_gets_out_of_the_way_when_a_run_starts(self):
        watch = self.watch()
        self.new_estate_record()
        notice = watch.check()
        with self.leases.acquire():
            watch.check()
            self.assertFalse(notice.isVisible())

    def test_notice_explains_the_check_and_closes_after_archiving(self):
        watch = self.watch()
        self.new_estate_record()
        notice = watch.check()
        for text in ('城市地产', '余额', '不会丢'):
            self.assertIn(text, shown_text(notice))
        self.archive(self.record(LEGACY_ESTATE))
        watch.check()
        self.assertFalse(notice.isVisible())

    def test_no_reminder_over_the_open_detail_window(self):
        watch = self.watch()
        self.write_scoped()
        manager = self.open_manager()
        self.assertIsNone(watch.check())
        self.new_estate_record()  # 详情窗口不会自己刷新，这一笔还没列出来
        self.assertIsNone(watch.check())
        manager.close()
        self.app.processEvents()
        notice = watch.check()
        self.assertIsNotNone(notice)  # 关掉详情窗口后再提醒，不会漏掉
        self.assertIn('地产领取记录', shown_text(notice))
        self.open_manager()
        watch.check()
        self.app.processEvents()
        self.assertFalse(__import__('shiboken6').isValid(notice))  # 已弹出的提醒也收起
        self.overview()._manager.close()
        self.app.processEvents()
        self.assertIsNone(watch.check())  # 四笔都在详情窗口里列过

    def test_no_reminder_while_the_page_is_open(self):
        from PySide6.QtCore import Qt
        watch = self.watch()
        page = watch.page = self.overview().PendingPage(self.journal, self.leases)
        self.addCleanup(page.deleteLater)
        page.show()
        self.write_scoped()
        self.assertIsNone(watch.check())
        self.assertIn('3 笔', page.summary.text())
        page.hide()
        self.assertIsNone(watch.check())  # 刚在页面上看过
        page.show()
        page.setWindowState(Qt.WindowState.WindowMinimized)
        self.new_estate_record()
        self.assertIsNotNone(watch.check())  # 主窗口最小化时看不到页面，照常提醒

    def test_no_second_reminder_for_the_rest_after_archiving_one(self):
        watch = self.watch()
        self.write_scoped()
        watch.check().close()
        coffee = next(r for r in list_pending_records(self.journal) if r.kind == COFFEE)
        archive_pending_record(coffee, confirmed=True, journal=self.journal, lease_manager=self.leases)
        self.assertIsNone(watch.check())
        self.new_estate_record()
        notice = watch.check()
        self.assertIsNotNone(notice)
        self.assertIn('2 笔', shown_text(notice))

    def test_read_error_is_reported_again_when_it_comes_back_but_records_are_not(self):
        watch = self.watch()
        self.write_scoped()
        watch.check().close()
        unreadable = patch.object(self.overview(), 'list_pending_records', side_effect=PermissionError('denied'))
        with unreadable:
            watch.check().close()
            self.assertIsNone(watch.check())
        self.assertIsNone(watch.check())  # 恢复读取后，那三笔早就提醒过
        with unreadable:
            self.assertIn('无法读取', shown_text(watch.check()))

    def test_popups_open_over_the_app_and_mid_screen_only_when_it_is_minimized(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QVBoxLayout, QWidget
        overview = self.overview()
        self.write_scoped()

        def assert_near(center, target):
            far = max(abs(center.x() - target.x()), abs(center.y() - target.y()))
            self.assertLessEqual(far, 45)  # Qt 会给标题栏留出 40 像素

        app = QWidget()
        self.addCleanup(app.deleteLater)
        screen = app.screen().availableGeometry()
        app.setGeometry(screen.x(), screen.y(), screen.width(), screen.height()*7//10)  # 靠上，不在屏幕正中
        with patch.object(overview, '_pages', []):
            page = overview.PendingPage(self.journal, self.leases)
            QVBoxLayout(app).addWidget(page)
            page.hide()  # 主界面停在别的页
            app.show()
            watch = self.watch()
            assert_near(watch.notice.geometry().center(), app.geometry().center())
            manager = self.open_manager()
            assert_near(manager.geometry().center(), app.geometry().center())
            manager.setGeometry(screen.x(), screen.y(), 560, 480)
            manager.list.setCurrentRow(0)
            seen = self.answer_next_box(CANCEL)
            manager.archive_button.click()
            assert_near(seen['center'], manager.geometry().center())
            manager.close()
            prompt = self.prompt(self.message(self.journal.coffee_reward()))
            assert_near(prompt.geometry().center(), app.geometry().center())
            app.setWindowState(Qt.WindowState.WindowMinimized)  # Windows 把最小化的窗口移到屏幕外很远
            self.new_estate_record()
            assert_near(watch.check().geometry().center(), screen.center())

    def test_popups_keep_every_line_at_the_smallest_size_with_one_main_button(self):
        from PySide6.QtWidgets import QLabel, QPushButton
        from ok.ui.qt.kit import Button
        from src.daily_flow.failure import ResultView
        overview = self.overview()
        self.write_scoped()
        message = self.message(self.journal.coffee_reward())
        result = ResultView('咖啡工坊', headline='咖啡工坊：提交结果不明', first='窗口失焦', detail='建议\n'*20)
        plain, explained = (overview.BlockedPrompt(message, self.journal, self.leases, '咖啡工坊', extra)
                            for extra in (None, result))
        notice = self.watch().notice
        box = overview.ConfirmBox(plain.target)
        for name, popup in (('提醒', notice), ('受阻提示', plain), ('带诊断的受阻提示', explained), ('确认框', box)):
            self.addCleanup(popup.close)
            popup.show()
            if popup is explained:
                popup.expand_button.click()
                popup.note.setText('未归档：' + '有任务正在操作游戏窗口，请先停止任务。'*4)
            for width in (popup.minimumWidth(), popup.minimumWidth() + 300):
                with self.subTest(name, width=width):
                    popup.resize(width, 0)
                    for _ in range(3):
                        self.app.processEvents()
                    for label in popup.findChildren(QLabel):
                        if label.isVisible() and label.wordWrap():
                            self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()), label.text())
                    buttons = [b for b in popup.findChildren(QPushButton) if b.isVisible()]
                    for button in buttons:
                        self.assertIsInstance(button, Button)
                        place = button.rect().translated(button.mapTo(popup, button.rect().topLeft()))
                        self.assertTrue(popup.rect().contains(place), button.text())
                    self.assertEqual([b.variant for b in buttons].count('primary'), 1)

    def test_blocked_daily_overview_links_each_blocking_record(self):
        from src.daily_flow.contracts import ModuleResult, ModuleStatus
        from src.daily_flow.report import DailyReport
        overview = self.overview()
        self.write_scoped()
        message = self.journal.pending_message()
        blocked = DailyReport.create()
        blocked.modules.append(ModuleResult('mail', ModuleStatus.UNCERTAIN, '邮件', note=message))
        blocked.pending = True
        blocked.notes.append(message)
        view = overview.Overview()
        view.pending_journal = self.journal
        self.addCleanup(view.deleteLater)
        view.show_observation(blocked.finish('uncertain').to_observation())
        html = view.toHtml()
        self.assertIn(overview.PENDING_LINK + '#daily-pending.json', html)
        self.assertNotIn(overview.PENDING_LINK + '#daily-pending-coffee.json', html)
        self.assertNotIn(self.tmp.name, view.toPlainText())
        manager = view.open_pending_manager(self.journal, self.leases, 'daily-pending.json')
        self.assertEqual(manager.selected().kind, DAILY)
        self.write('daily-pending.json', daily_record(token='mail:mail-1:2'))
        manager = view.open_pending_manager(self.journal, self.leases, 'daily-pending.json')
        self.assertIsNone(manager.selected())
        self.assertFalse(manager.archive_button.isEnabled())

    @unittest.skipUnless(importlib.util.find_spec('ok'), '需要 ok-script 才能导入 src.preview')
    def test_preview_installs_page_and_prompts_on_blocked_task_notification(self):
        from types import ModuleType
        from PySide6.QtWidgets import QWidget
        try:
            from src import preview
        except ImportError:
            stub = ModuleType('ok.ui.qt.debug.diagnosis_page')
            stub.ScreenshotView = QWidget
            with patch.dict(sys.modules, {'ok.ui.qt.debug.diagnosis_page': stub}):
                sys.modules.pop('src.preview', None)
                from src import preview
            sys.modules.pop('src.preview', None)
        self.isolate_preview()
        from ok.core.events import communicate
        used = preview.attach_pending_entry.__globals__
        real = _journal_module.list_pending_records

        class Window(QWidget):
            def __init__(self):
                super().__init__()
                self.pages = []

            def add_page(self, widget, icon, text, section=None, bottom=False):
                self.pages.append((widget, icon, text, section))
                return text

        self.write('daily-pending.json', daily_record())
        with patch.dict(used, {'list_pending_records': lambda journal=None: real(journal or self.journal)}), \
                patch.object(_journal_module, 'list_pending_records',
                             side_effect=lambda journal=None: real(journal or self.journal)):
            window = Window()
            self.addCleanup(window.deleteLater)
            app = preview.Preview(None)
            app.on_show_main_window(window)
            if hasattr(app, '_on_notification'):  # disconnect(None) 会清掉全部订阅
                self.addCleanup(communicate.notification.disconnect, app._on_notification)
            self.assertEqual([(text, icon) for _w, icon, text, _s in window.pages],
                             [('待核验记录', 'alert'), ('打轴', 'timer'),
                              ('抽卡总结', 'layers'), ('路线编辑', 'globe')])
            page = window.pages[0][0]
            self.assertIn('1 笔', page.summary.text())
            # 其他测试可能重新导入过 src.overview：用 preview 实际引用的那份模块。
            used_prompt = preview.show_blocked_prompt.__globals__
            communicate.notification.emit('游戏窗口失去焦点', '一键日常', True, True, None, None, None)
            communicate.notification.emit(self.journal.pending_message(), '一键日常', False, False, None, None, None)
            self.app.processEvents()
            self.assertIsNone(used_prompt.get('_prompt'))
            communicate.notification.emit(self.journal.pending_message(), '一键日常', True, True, None, None, None)
            self.app.processEvents()
            prompt = used_prompt.get('_prompt')
            self.assertIsNotNone(prompt)
            self.addCleanup(prompt.close)
            self.assertEqual(prompt.target.kind, DAILY)
            self.assertIn('一键日常', self.prompt_text(prompt))
            # 只给出入口：不改任何文件。
            self.assertTrue((self.dir / 'daily-pending.json').exists())
            window_without_pages = QWidget()
            self.addCleanup(window_without_pages.deleteLater)
            other = preview.Preview(None)
            other.on_show_main_window(window_without_pages)  # 旧框架没有 add_page 时不报错
            communicate.notification.disconnect(other._on_notification)


if __name__ == '__main__':
    unittest.main()
