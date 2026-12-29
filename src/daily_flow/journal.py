"""跨模块提交记录。结果不明时保留记录，任何模块都不得自动清除。"""
from dataclasses import dataclass
from datetime import datetime
import fnmatch
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time

from src.daily_flow.contracts import ActionPlan
from src.daily_flow.window_lease import LeaseBusy, acquire_window_lease
# 只读解析已拆到 journal_parse（#120）。下列原名继续从本模块导出，调用方和导入路径不变。
from src.daily_flow.journal_parse import (BLOCKER, COFFEE, DAILY, HOTEL_FREE, LEGACY_ESTATE, VINE_SHOP,
                                          ID as _ID, UNSENT_FIELDS as _UNSENT_FIELDS,
                                          is_coffee_reward_record, is_vine_shop_record, record_kind,
                                          json_record_fields as _json_record_fields,
                                          legacy_fields as _legacy_fields, valid_time as _valid_time)

DEFAULT_PENDING_PATH = Path('configs/daily-pending.json')
LEGACY_ESTATE_PENDING_PATH = Path('configs/estate-pending.txt')
BLOCKER_INFIX = '-blocked-'  # daily-pending-blocked-*.json：归档复核失败后的保护记录（#68）
GUARD_INFIX = '-archiving-'  # daily-pending-archiving-*.json：移出原记录前写下的归档进行中标记（#68）
UNLISTABLE = 'unlistable.json'  # 目录列不出时虚拟的保护记录名，不对应真实文件
BUSY_WAITS = (.05, .1, .2, .3, .4, .5)  # 记录文件被占用时，每次重试前等的秒数
BUSY = ('待核验记录一直被其他程序占用，没能更新，这一笔按结果不明保留。'
        '请在杀毒软件或网盘同步软件里排除 ok-sp 的 configs 文件夹，核对这一笔后再启动')


def _patient(step):
    """杀毒、同步软件常在文件刚写好时打开它看一会儿，Windows 这时不许换名或删除。隔一会儿再试，共约 1.5 秒。

    只重复这一步文件操作，不会重发输入；一直占着就停下，原位的记录不变。"""
    @wraps(step)
    def run(*args, **kwargs):
        for wait in (*BUSY_WAITS, None):
            try:
                return step(*args, **kwargs)
            except PermissionError as error:
                if wait is None:
                    raise PermissionError(BUSY) from error
            time.sleep(wait)
    return run


def _list_names(folder: Path) -> list[str]:
    """用 os.scandir 一次枚举目录，错误照常抛出。

    不用 Path.glob：Python 3.12 的 pathlib._WildcardSelector._select_from 在 scandir 出错时
    「except OSError: pass」，权限不足会被当成空目录。目录不存在（初装尚未创建 configs）返回空。
    """
    try:
        with os.scandir(folder) as entries:
            return [entry.name for entry in entries]
    except FileNotFoundError:
        return []


def _matching(folder: Path, names: list[str], pattern: str) -> list[Path]:
    # fnmatch 按平台规则比较大小写，与 Path.glob 在 Windows 上不区分大小写一致。
    return sorted(folder / name for name in names if fnmatch.fnmatch(name, pattern))


class PendingOperationError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


class ActionJournal:
    """每项一份记录。共用精力或空闲行程的操作互相拦截。"""

    def __init__(self, path: Path | str = DEFAULT_PENDING_PATH,
                 legacy_path: Path | str = LEGACY_ESTATE_PENDING_PATH, *,
                 kind=DAILY):
        self._root = Path(path)
        self.kind = kind
        self.path = self._root if kind == DAILY else self._path(kind)
        self.legacy_path = Path(legacy_path)
        self._written = None
        self._writing = False
        self.describe = None
        self.archive_problem = ''  # 最近一次红藤旧局记录未能留档的原因（#147）

    auto_file = False
    filed = False
    filed_result = None

    def file_previous(self, lease, previous=None):
        """只处理新一轮开始时已存在的快照。专用核对后传回原快照，不能重新选取。"""
        lease.assert_valid()
        if self.kind != DAILY or self._writing:
            return []
        from src.daily_flow.window_retry import INTERRUPTIONS

        def clear():
            return (INTERRUPTIONS.hard_stop is None and INTERRUPTIONS.blocked is None
                    and _exists(self._root) is False and _exists(self.legacy_path) is False
                    and not self.blocker_paths()
                    and not any(blocks_all_inputs(r) for r in self.scoped_records().values()))

        filed = []
        for record in (self.scoped_records() if previous is None else previous).values():
            if blocks_all_inputs(record) or record.kind == VINE_SHOP:
                continue
            try:
                if not clear():
                    break
                archive_checked_record(
                    record, journal=self, lease=lease, can_release=clear,
                    basis='重新开始前留存上轮记录，未确认游戏到账',
                    note='没核对，按已经扣过算。不计入到账或已核验次数，不补领。',
                    status='已归档，结果未核对')
            except (OSError, PendingOperationError, PendingArchiveError):
                break  # 原件或事务保护继续生效，不在本轮重试。
            filed.append(record)
        return filed

    def resource_claim(self):
        return bool(self._written and f"{self.kind}:{self._written.get('action_id')}" in _RESOURCE_CLAIMS)

    def file_unverified(self, lease, previous=None, *, before=None, shared=None):
        """本轮扣费仅接受返回后、与开始前快照相比唯一新增的本人领奖记录。"""
        from src.daily_flow.window_retry import INTERRUPTIONS
        if (self.auto_file is not True or self.kind not in _SCOPES or self._writing
                or INTERRUPTIONS.hard_stop is not None or INTERRUPTIONS.blocked is not None):
            return False
        lease.assert_valid()
        try:
            record = _snapshot(self.kind, self.path)
            if (not record or not record.archivable or self.blocker_paths()
                    or _exists(self._root) is not False or _exists(self.legacy_path) is not False
                    or any(blocks_all_inputs(r) for r in self.scoped_records().values())):
                return False
            written = self._read()
            account = None
            if record.kind in _ENERGY | _TRIPS:
                if (before is None or previous is not None or self.kind in before
                        or record.operation not in _RESOURCE_CLAIMS):
                    return False
                if shared is not None:
                    account = shared.energy if record.kind in _ENERGY else shared.idle_trip
                    if not account.pending or account.pending != written.get('token'):
                        return False
            elif record.kind in _IN_GAME_SCOPES | {'hotel_perks'} or record.operation == 'gift:gift_buy':
                return False
            expected = None if before is None else {**before, self.kind: record}
            if expected is not None and self.scoped_records() != expected:
                return False
            # 翻页/选级不是领取；仍交给原专用核对流程，避免迟到的按键造成误操作。
            if record.kind in {'reputation', 'achievement'} and written.get('target_key') in {
                    'rep_entry', 'rep_level', 'menu_back', 'menu_arrow', 'achievement_entry'}:
                return False
            if previous is not None:
                if previous != record or self._written is not None:
                    return False
            elif not self._written or self._read() != self._written:
                return False
            root = ActionJournal(self._root, self.legacy_path)

            def can_release():
                return (INTERRUPTIONS.hard_stop is None and INTERRUPTIONS.blocked is None
                        and _exists(self._root) is False and _exists(self.legacy_path) is False
                        and not root.blocker_paths() and _snapshot(self.kind, self.path) == record
                        and (expected is None or root.scoped_records() == expected)
                        and (account is None or account.pending == written['token'])
                        and not any(blocks_all_inputs(r) for r in root.scoped_records().values()))

            filed = archive_checked_record(
                record, journal=root, lease=lease,
                basis='一键日常自动留档：确认同一份有效分项记录，未确认游戏到账',
                note='结果未确认，本轮不重发，不计入到账或已核验次数。',
                status='已归档，结果未核对', can_release=can_release)
        except (OSError, PendingOperationError, PendingArchiveError):
            return False  # 原事务的记录、归档标记或异常保护仍有效。
        if account is not None and not account.assume_spent(written['token']):
            return False
        self._written = None
        self.filed = True
        self.filed_result = filed
        return True

    def _path(self, kind):
        return self._root.with_name(self._root.stem + '-' + kind.replace('_', '-') + '.json')

    def for_module(self, module_id):
        if module_id not in _SCOPES or module_id == self.kind:
            return self
        scope = ActionJournal(self._root, self.legacy_path, kind=module_id)
        scope.auto_file = self.auto_file
        return scope

    def blocker_paths(self) -> list[Path]:
        """仍在阻止的保护记录：归档复核失败时写下的保护记录，以及未解决的归档进行中标记。

        所有作用域都认，旧记录迁移也不会碰它们。标记登记的移出文件已不存在、与核对内容一致，
        或与原位置当前的记录逐字节相同时视为已解决，不再阻止；读不出或不一致时一直阻止。
        """
        try:
            names = _list_names(self._root.parent)
        except OSError:
            # 列不出目录就无法确认没有保护记录：按有处理（fail closed）。
            return [self._root.with_name(self._root.stem + BLOCKER_INFIX + UNLISTABLE)]
        blockers = _matching(self._root.parent, names, self._root.stem + BLOCKER_INFIX + '*.json')
        guards = _matching(self._root.parent, names, self._root.stem + GUARD_INFIX + '*.json')
        return blockers + [guard for guard in guards if not _guard_resolved(guard)]

    def guard_paths(self) -> list[Path]:
        """归档进行中标记。目录列不出时抛 OSError，由调用方决定（清理时跳过）。"""
        return _matching(self._root.parent, _list_names(self._root.parent),
                         self._root.stem + GUARD_INFIX + '*.json')

    def vine_shop(self):
        self._scope_legacy_records()
        return self.for_module(VINE_SHOP)

    def coffee_reward(self):
        self._scope_legacy_records()
        return self.for_module(COFFEE)

    _is_vine_shop_record = staticmethod(is_vine_shop_record)
    _is_coffee_reward_record = staticmethod(is_coffee_reward_record)

    def legacy_kind(self):
        """只读判断旧记录能否迁移。目标已有记录时保留全局保护。"""
        entry, data = _snapshot_with_data(DAILY, self._root)
        kind = record_kind(json.loads(data)) if entry and entry.archivable else DAILY
        return kind if kind != DAILY and not self._path(kind).exists() else None

    def _scope_legacy_records(self):
        if not self._root.is_file() or not (kind := self.legacy_kind()):
            return
        target = self._path(kind)
        try:
            if os.name == 'nt':
                self._root.rename(target)  # Windows 改名不会覆盖已存在的目标。
            else:
                _put_back(target, self._root)
        except OSError:
            return  # 无法迁移时仍保留原保护。

    def vine_shop_record_id(self) -> str | None:
        """当前局内商店记录的内容摘要。没有记录返回 None，读不出返回空串（不与任何内容相符）。"""
        if self.kind != VINE_SHOP:
            return None
        try:
            return _digest(self.path.read_bytes())
        except FileNotFoundError:
            return None
        except OSError:
            return ''

    def archive_vine_shop_after_new_game(self, expected: str | None) -> bool:
        """调用方确认新局后，把旧局的局内商店记录移入留档目录，返回是否移出。

        expected 是开新局时 vine_shop_record_id() 的值：当时没有记录（None）或内容不同就不是那一笔，原样保留。
        有记录却没有移出时，原因写在 archive_problem；没有记录时为空串。
        """
        self.archive_problem = ''
        if self.kind != VINE_SHOP:
            return False
        try:
            data = self.path.read_bytes()
            if _json_record_fields(VINE_SHOP, data)[3]:
                self.archive_problem = '记录不是局内商店的购买、出售或更换'
                return False
            if expected is None or _digest(data) != expected:
                self.archive_problem = '记录在开新局后出现或有变化'
                return False
            history = self.path.parent / 'vine-shop-history'
            history.mkdir(exist_ok=True)
            moved = history / f'not-verified-new-game-{time.time_ns()}-{_name_suffix()}.json'
            self.path.rename(moved)
            try:
                taken = moved.read_bytes()
            except OSError:
                taken = None
            if taken != data:
                # 核对之后、移出之前被替换（或读不回来）：不能认定移走的是那一笔，放回原位继续保护。
                self.archive_problem = '记录在留档时被替换或无法复核'
                if not _put_back(self.path, moved):
                    self._restore_vine_shop(moved, taken, data)
                return False
            return True
        except FileNotFoundError:
            pass  # 没有记录
        except (ValueError, RecursionError):
            self.archive_problem = '记录已损坏或无法解析'
        except OSError as error:
            self.archive_problem = self.archive_problem or f'文件操作失败（{type(error).__name__}）'
        return False

    def _restore_vine_shop(self, moved: Path, taken: bytes | None, original: bytes) -> None:
        """硬链接放不回时，在原位独占重建记录，重启后仍阻止商店。绝不覆盖期间新出现的记录。

        移走的内容读不出时改用核对过的原内容，移走的那份留在留档目录。写到一半出错也留下文件继续阻止。
        """
        try:
            _write_new_bytes(self.path, original if taken is None else taken)
        except FileExistsError:
            return  # 原位已有更新的记录，由它继续阻止
        if taken is not None:
            moved.unlink(missing_ok=True)

    def has_pending(self) -> bool:
        return bool(self.pending_message())

    def _format_pending_detail(self) -> str:
        try:
            record = self._read()
        except PendingOperationError:
            return f'记录文件 {self.path} 无法读取或已损坏'
        if not isinstance(record, dict):
            return f'记录文件 {self.path} 格式异常'
        # 文件名放在操作说明前面，说明里可能引用另一笔记录。
        parts = [f'待核文件={self.path}（非日志，清空日志无效）']
        module_id = record.get('module_id')
        action_id = record.get('action_id')
        if module_id or action_id:
            parts.append(f'操作={module_id}:{action_id}')
        effect = record.get('expected_effect')
        if effect:
            parts.append(f'预期={str(effect).partition("，账号 ")[0]}')
        uncertain = record.get('uncertain')
        parts.append(f'状态={uncertain or "已提交待核验"}')
        created = record.get('created_at')
        if created:
            parts.append(f'时间={created}')
        return '；'.join(parts)

    def _item_message(self, record) -> str:
        if not record.archivable:
            return f'存在未核验的异常记录，禁止新的自动输入。记录文件 {record.file_name} 无法读取或已损坏'
        detail = self._format_pending_detail() if record.kind == self.kind else ''
        return f'存在未核验的{record.title}（{record.file_name}）。{record.scope}请先人工核对。{detail}'

    def pending_message(self) -> str:
        if not self._written and not self._writing:
            self._scope_legacy_records()
        records = self.scoped_records()
        if own := records.get(self.kind):
            return self._item_message(own)
        blockers = self.blocker_paths()
        if blockers and blockers[0].name.endswith(BLOCKER_INFIX + UNLISTABLE):
            return (f'无法列出配置目录，不能确认是否有未核验的保护记录，禁止新的自动输入；'
                    f'请恢复目录读取权限后重试：记录文件 {blockers[0].name} ')
        if blockers:
            return (f'存在未核验的归档异常保护记录，禁止新的自动输入；请人工核对：记录文件 {blockers[0].name} '
                    f'（未核对的记录在 {ARCHIVE_DIR_NAME} 中）')
        if self.legacy_path.exists():
            return '存在旧的 estate-pending.txt，禁止新的自动输入；请先人工核对并归档。'
        if self._root.exists():
            detail = ActionJournal(self._root)._format_pending_detail()
            return f'存在未核验的日常操作记录，禁止新的自动输入；请先人工核对（{detail}）。'
        for record in records.values():
            if blocks_all_inputs(record):
                return self._item_message(record)
        for record in records.values():
            if affects(record.kind, self.kind):
                return self._item_message(record)
        return ''

    def scoped_records(self):
        return {kind: record for kind in _SCOPES if (path := self._path(kind)).exists()
                and (record := _snapshot(kind, path)) is not None}

    def orchestration_locks(self):
        """整轮编排持续核对的分项锁；有效局内记录由玩法自身持有，不阻止整轮或跨局进入。

        损坏或未知记录仍保留；全局保护仍由 has_pending 检查。完整记录列表和局内交易检查不受影响。
        """
        return {kind: record for kind, record in self.scoped_records().items()
                if kind not in _IN_GAME_SCOPES or blocks_all_inputs(record)}

    def pending_claim(self, record):
        """只读同一笔完整记录的目标、预期变化和弹窗标记。"""
        current, data = _snapshot_with_data(self.kind, self.path)
        if current == record and record.archivable:
            saved = json.loads(data)
            return saved['target_key'], saved['expected_effect'], saved.get('overlay_close_attempted', False)
        return '', '', False

    def pending_effect(self, record):
        return self.pending_claim(record)[1]

    def assert_clear(self) -> None:
        message = self.pending_message()
        if message:
            raise PendingOperationError(message)

    def begin_estate(self, action):
        name = 'bonus' if action == '可获得奖励' else 'income'
        return self.begin(ActionPlan('estate', name, '城市地产', action, '核对地产收益和里程碑', mutating=True))

    def begin(self, plan: ActionPlan) -> str:
        self.assert_clear()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Windows 上连续两次领取可能读到同一时间戳，用 64 位随机数保持原有的 1～20 位十进制格式。
        token = f'{plan.module_id}:{plan.action_id}:{secrets.randbits(64)}'
        record = {
            'token': token,
            'module_id': plan.module_id,
            'action_id': plan.action_id,
            'target_key': plan.target_key,
            'expected_page': plan.expected_page,
            'expected_effect': self.describe(plan) if self.describe else plan.expected_effect,
            'created_at': _now(),
            'uncertain': '',
        }
        kind = record_kind(record)
        if self.kind != DAILY and kind != self.kind:
            raise PendingOperationError('待核验记录与本次回执不匹配，保留原记录。')
        if self.kind == DAILY and kind != DAILY:
            self.for_module(kind).assert_clear()
        self._writing = True  # 写盘出错时文件可能已经在了，不能当成旧记录搬走
        _write_new(self.path, record)
        self._written = record
        self._writing = False
        # 不同任务写不同文件，可能同时通过写前检查。写完再看共用的额度，有冲突就撤回这一笔：还没提交，不留待核记录。
        for other in _SCOPES:
            if other != kind and affects(kind, other) and (entry := _snapshot(other, self._path(other))):
                self.path.unlink()
                self._written = None
                raise PendingOperationError(self._item_message(entry))
        return token

    def _read(self) -> dict:
        try:
            record = json.loads(_patient(self.path.read_text)(encoding='utf8'))
            if self._written and record != self._written:
                raise PendingOperationError('待核验记录与本次回执不匹配，保留原记录。')
            return record
        except PermissionError as error:
            raise PendingOperationError(BUSY) from error
        except (OSError, ValueError, RecursionError) as error:
            raise PendingOperationError('待核验记录无法读取，保留原记录并停止输入。') from error

    def check_overlay_close(self, token: str, module_id: str) -> None:
        if self.legacy_path.exists():
            raise PendingOperationError('地产待核验记录存在')
        if self.kind != DAILY:
            ActionJournal(self._root, self.legacy_path).assert_clear()
        record = self._read()
        allowed = {'signin': {'signin_claim', 'calendar_claim'},
                   'reputation': {'rep_claim'}, 'achievement': {'achievement_claim'},
                   'detective': {'pass_track_claim', 'pass_tasks_claim'},
                   'mail': {'mail_claim', 'mail_all'}, 'roam': {'footprint_claim'}}
        if (not isinstance(record, dict) or record.get('token') != token
                or module_id not in allowed or record.get('module_id') != module_id
                or record.get('target_key') not in allowed[module_id]
                or record.get('overlay_close_attempted')):
            raise PendingOperationError('本次弹层关闭权限无效')

    def reserve_overlay_close(self, token: str, module_id: str) -> None:
        self.check_overlay_close(token, module_id)
        read = self._read()
        record = {**read, 'overlay_close_attempted': True}
        _replace_json(self.path, record, read)
        self._written = record

    @_patient  # 每次重试都重新核对是不是这一笔
    def confirm(self, token: str, evidence: str = '') -> None:
        if self._written:
            record = self._read()
        else:
            # 重启后没有本次写入的副本，从同一份文件内容核对格式、所属任务和令牌。
            entry, data = _snapshot_with_data(self.kind, self.path)
            if not entry or not entry.archivable:
                raise PendingOperationError('待核验记录无法读取，保留原记录并停止输入。')
            record = json.loads(data)
        if record.get('token') != token:
            raise PendingOperationError('待核验记录与本次回执不匹配，保留原记录。')
        if not isinstance(evidence, str) or not evidence.strip():
            raise PendingOperationError('缺少核验证据，不能清除待核验记录。')
        self.path.unlink()
        self._written = None

    @_patient
    def withdraw_unsent(self, token: str) -> bool:
        """撤销本次 begin 写入、且调用方能证明从未交给输入驱动的记录。

        不是到账确认：只删除字段与 begin 写入的完全一致、token 相同、未标为结果不明、
        没有续步或后续状态的记录。校验不符（记录不存在、损坏、被替换、字段不全或带后续状态）
        返回 False 并原样保留；读写文件出错时抛出 OSError（存储异常），记录同样保留。
        从不触碰旧版地产记录。
        """
        if not token:
            return False
        try:
            text = self.path.read_text(encoding='utf8')
        except FileNotFoundError:
            return False
        try:
            record = json.loads(text)
        except ValueError:
            return False
        if (not isinstance(record, dict) or set(record) != _UNSENT_FIELDS
                or record.get('token') != token or record.get('uncertain') != ''
                or self._written and record != self._written):
            return False
        self.path.unlink()
        self._written = None
        return True

    def mark_uncertain(self, token: str, reason: str) -> None:
        read = self._read()
        if read.get('token') != token:
            return
        record = {**read, 'uncertain': reason, 'updated_at': _now()}
        _replace_json(self.path, record, read)
        self._written = record


# ---- 核对后逐笔归档（#68） ----
# 归档只把指定的那一笔记录原样移入 pending-archive，并另存一份归档结果。
# 不是到账确认：不领取、不重跑、不增加已核验次数，也不清空其他记录。

ARCHIVE_DIR_NAME = 'pending-archive'
_MAX_RECORD_BYTES = 64 * 1024
_UNREADABLE_STATUS = '记录无法读取'
_RESOURCE_CLAIMS = {'training:training_reward', 'weekly_review:weekly_reward', 'hotel:hotel_reward',
                    'coffee:coffee_reward', 'vine:vine_reward', 'street:street_reward'}
_ENERGY = {'training', 'hotel', 'weekly_review'}
# 旧版骑术的未决记录仍占用行程，须允许核对和归档。
_TRIPS = {COFFEE, 'riding', 'vine', 'street'}
# 有效的单局记录只约束玩法内部动作，不参加整轮编排的锁快照。
_IN_GAME_SCOPES = frozenset({VINE_SHOP, 'hotel_refresh'})
_SCOPES = {
    COFFEE: '咖啡工坊领奖', VINE_SHOP: '红藤秘弈局内商店',
    'estate': '城市地产', 'estate_assist': '地产协助', 'mail': '邮件', 'signin': '活动签到', 'roam': '城中漫游/足迹',
    'reputation': '声望奖励', 'achievement': '成就奖励',
    'detective': '侦探行令', 'gift': '每日送礼', 'exploration': '探索开箱', 'street': '自动刷狼人领奖',
    'training': '自动历练', 'hotel': '旅馆宝箱', 'riding': '骑术领奖', 'vine': '红藤秘弈结算领奖',
    'weekly_review': '重案回顾',
    'hotel_perks': '旅馆会员特权', 'hotel_refresh': '旅馆三选一刷新',
    **{kind: '旅馆' + name for kind, name in HOTEL_FREE.items()},
}


def affects(kind, module):
    return kind == module or any(kind in group and module in group for group in (_ENERGY, _TRIPS))


def lock_for(locks, scope):
    """先查本项，再查共用同一资源的记录。"""
    return locks.get(scope) or next((record for kind, record in locks.items() if affects(kind, scope)), None)


def added_since_start(record, initial_digests):
    return (getattr(record, 'kind', record) not in _IN_GAME_SCOPES
            and getattr(record, 'digest', None) not in initial_digests)


def blocks_all_inputs(record) -> bool:
    """只有可归档的已知分项记录才能单独限项。旧记录、异常保护及未知来源均阻止整轮。"""
    kind = getattr(record, 'kind', record)  # 离线计划也接受已核对的分项名称。
    return not (isinstance(kind, str) and kind in _SCOPES
                and getattr(record, 'archivable', True) is True)


_TRIP_TEXT = '锁定咖啡、红藤和刷狼人消耗空闲行程的领奖。免费刷关和出牌不受影响。'
_KIND_TEXT = {
    **{kind: (name + '记录', '锁定自动历练、使用稳定剂、重案回顾和旅馆宝箱领奖。' if kind in _ENERGY else
              _TRIP_TEXT if kind in _TRIPS else f'只锁定{name}。') for kind, name in _SCOPES.items()},
    DAILY: ('日常操作记录', '阻止一键日常、自动地产、历练和活动等所有新的自动输入。'),
    VINE_SHOP: ('红藤秘弈局内商店记录', '只让红藤秘弈本局不再自动购物；确认进入新局后由红藤任务自动留档。'),
    LEGACY_ESTATE: ('地产领取记录（estate-pending.txt）', '阻止所有新的自动输入，包括子会话地产。'),
    BLOCKER: ('归档异常保护记录', '阻止所有新的自动输入，包括咖啡工坊和红藤秘弈商店。'),
}
# 按动作给核对提示；动作名取自各模块实际写入的 ActionPlan。
_ACTION_CHECK = {
    'estate:income': '城市地产：打开「城中动向」里的地产页，看普通收益是否进入冷却、余额是否增加。',
    **{kind + ':claim': f'在旅馆大厅打开「{name}」，查看奖励是否已打勾。' for kind, name in HOTEL_FREE.items()},
    'coffee:coffee_reward': '咖啡工坊领奖：查看空闲行程是否已扣减 4～20（按关卡）、奖励道具是否已到账。',
    'riding:riding_reward': '骑术领奖：查看空闲行程是否已扣减、奖励道具是否已到账。',
    'hotel:hotel_reward': '旅馆住宿激励：查看精力是否已扣减 60 或 120、宝箱是否已消失、奖励道具是否已到账。',
    'hotel_perks:activate': '在旅馆大厅打开「会员特权」，核对特权是否已激活、会员印章是否按标价扣减。',
    'hotel_refresh:refresh': '在游戏内核对本次三选一刷新前后的牌组、刷新次数和入住招待券余额，再人工处理记录。',
    'vine:vine_reward': '红藤秘弈整局结算领奖：查看结算页领奖按钮是否已变为已领取、空闲行程是否已扣减、奖励道具是否已到账。',
    'vine:shop_upgrade': '红藤秘弈局内商店升级：在本局商店查看该牌型等级是否已提升、秘密线索是否已扣减。',
    'vine:shop_sell': '红藤秘弈局内商店出售：在本局查看该牌是否已从库存移除、秘密线索是否已返还。',
    'vine:shop_refresh': '红藤秘弈更换商品：查看桌边服务是否出现新商品、秘密线索是否按标价扣减。',
    'gift:gift_give': '每日送礼：核对账号和游戏日，再看「今日可赠送」、对方剩余次数和背包里的礼物。',
    'gift:gift_buy': '每日送礼购买：打开银河商港的「内幕交换」，查看古董币是否已减少、背包里的礼物是否已增加。',
    'street:street_reward': '自动刷狼人领奖：查看空闲行程是否已扣减 10 或 20、古董币是否已到账。',
    'estate_assist:assist_start': '地产协助派遣：打开地产页右上角的协助总览，查看这处地产是否已开始计时、协助次数是否已增加。',
    'estate_assist:assist_claim': '地产协助领取：打开地产页，查看协助完成的提示是否已消失、奖励道具是否已到账。',
    'estate_assist:assist_again': '地产协助「一键协助」：打开协助总览，查看原来的地产是否又开始计时。',
    'training:training_reward': '历练领奖：查看精力是否已按标价扣减、历练奖励是否已到账。',
    'weekly_review:weekly_reward': '重案回顾领奖：查看右上角精力是否已扣减 60、本周奖励是否已到账；不能确认结果时保留记录。',
    'training:training_restart': '历练续战：查看是否已进入下一场、精力是否变化（续战本身不领奖，下一场领奖前会重新核对精力）。',
    'training:energy_potion': '查看稳定剂是否少了一瓶，精力是否增加。',
}
_MODULE_CHECK = {
    'signin': '活动签到：打开对应签到页，查看该日格子是否已领取。',
    'mail': '邮件：打开邮箱，查看邮件附件是否已领取。',
    'reputation': '声望奖励：打开履迹，查看对应等级是否显示已领取。',
    'achievement': '成就奖励：打开成就总览，看「全部领取」或「一键领取」是否消失或变灰。',
    'roam': '城中漫游/足迹：打开待办事项，查看该项礼盒和勾选是否已领取。',
    'detective': '侦探行令：核对纪事经验和行录奖励。纪事显示本周经验上限 12000/12000 时，按钮亮着也领不了。'
                 '确认当时只提示「已达本周经验上限」、经验没变，就归档这笔纪事记录，下周刷新后再领。行录奖励可照常领。',
}
_ESTATE_CHECK = '城市地产：查看地产收益和里程碑奖励是否已领取、余额是否已增加。'
_GENERIC_CHECK = '在游戏内打开对应页面，查看该笔操作是否已生效。'


def _check_text(kind: str, operation: str) -> str:
    if kind == BLOCKER:
        return (f'归档时原位置的记录被替换或无法复核。打开 configs/{ARCHIVE_DIR_NAME} 中「不能归档」一行写明的文件，'
                '按其中的操作在游戏内核对是否已生效。')
    if kind != LEGACY_ESTATE and operation in _ACTION_CHECK:
        return _ACTION_CHECK[operation]
    if kind in (LEGACY_ESTATE, 'estate') or operation in ('estate:income', 'estate:bonus'):
        return _ESTATE_CHECK
    if kind == 'exploration' or operation.startswith('exploration:open-'):
        return '查看原处的宝箱是否已打开、奖励是否到账。'
    module, _, action = operation.partition(':')
    # 菜单领奖的动作名是「模块-序号」（reward_cycle）。
    if module in _MODULE_CHECK and re.fullmatch(re.escape(module) + r'-\d{1,5}', action):
        return _MODULE_CHECK[module]
    return _GENERIC_CHECK


class PendingArchiveError(RuntimeError):
    """归档被拒绝。原记录保持原位，保护不变。"""


@dataclass(frozen=True)
class PendingRecord:
    """一笔待核验记录的只读快照。只含可展示的结构化字段，不含路径、令牌或原始说明。"""
    kind: str
    file_name: str
    digest: str | None
    operation: str
    created_at: str
    status: str
    archivable: bool
    refusal: str = ''

    @property
    def title(self) -> str:
        return _KIND_TEXT[self.kind][0]

    @property
    def scope(self) -> str:
        if self.kind in _SCOPES and not self.archivable:
            return '记录异常，阻止所有新的自动输入。'
        return _KIND_TEXT[self.kind][1]

    @property
    def restart_note(self):
        paid = self.kind in _ENERGY | _TRIPS | {'hotel_perks', 'hotel_refresh'} or self.operation == 'gift:gift_buy'
        return f'上次{_SCOPES[self.kind]}那一笔没看清，已收起来，' + ('按已经扣过算，' if paid else '') + '不计到账。'

    def check_hint(self) -> str:
        return _check_text(self.kind, self.operation) + '能确认结果后再归档；不能确认时保留记录。'

    @property
    def unreadable(self) -> bool:
        """文件在但读不出（被占用或没有权限）。与能读出但格式不对的记录不同。"""
        return self.digest is None and self.status == _UNREADABLE_STATUS

    @property
    def short_reason(self) -> str:
        """受阻提示的一行原因：记录类型、操作和时间。只用解析校验过的字段（#143）。"""
        when = self.created_at.replace('T', ' ')[:16] if self.created_at else '时间不明'
        return f'{self.title}：{self.operation or self.status} · {when}'


@dataclass(frozen=True)
class ArchiveResult:
    file_name: str
    archived_name: str
    result_name: str


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot(kind: str, path: Path) -> PendingRecord | None:
    """只读：不迁移、不改名、不创建任何文件。文件不存在返回 None。"""
    return _snapshot_with_data(kind, path)[0]


def _snapshot_with_data(kind: str, path: Path) -> tuple[PendingRecord | None, bytes | None]:
    try:
        with path.open('rb') as handle:
            data = handle.read(_MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        return None, None
    except OSError:
        return PendingRecord(kind, path.name, None, '', '', _UNREADABLE_STATUS, False,
                             '记录无法读取（可能被占用或没有权限），不能核对，保留原记录。'), None
    if len(data) > _MAX_RECORD_BYTES:
        return PendingRecord(kind, path.name, None, '', '', '记录格式异常', False,
                             '记录文件异常过大，不能在助手内归档。'), None
    fields = _legacy_fields(data) if kind == LEGACY_ESTATE else _json_record_fields(kind, data)
    operation, created, status, refusal = fields
    return PendingRecord(kind, path.name, _digest(data), operation, created, status, not refusal, refusal), data


def _record_paths(journal: 'ActionJournal') -> list[tuple[str, Path]]:
    base = journal.path
    if journal.kind != DAILY:
        raise ValueError('请从默认日常记录列出全部待核验记录')
    return [(DAILY, base), *((kind, journal._path(kind)) for kind in _SCOPES),
            (LEGACY_ESTATE, journal.legacy_path)]


def list_pending_records(journal: 'ActionJournal | None' = None) -> list[PendingRecord]:
    """只读列出各项记录和保护标记，不触发旧记录迁移。"""
    journal = journal or ActionJournal()
    records = [record for kind, path in _record_paths(journal)
               if (record := _snapshot(kind, path)) is not None]
    return records + [_blocker_snapshot(path) for path in journal.blocker_paths()]


# ---- 受阻提示定位到具体记录（#143）。只读，不迁移、不改名、不解除任何保护。 ----
# 只有报错本身写明了记录文件名，才把那一笔当作原因；否则只说无法确定是哪一笔（复核 #143）。
_RECORD_FILE = re.compile(r'(?<![A-Za-z0-9_.-])(daily-pending[A-Za-z0-9_.-]*\.json|estate-pending\.txt)'
                          r'(?![A-Za-z0-9_.-])')
# 已有记录阻止了任务，但报错没写文件名的拦截点（见 tests/test_pending_records.py 的 RAISE_SITES）。
_BLOCK_PHRASES = ('待核验记录无法读取', '地产待核验记录存在', '上次领取结果未核实', '存在待核验记录', '有待核验记录')
# 本次提交后结果不明、刚保留了记录。
_KEPT_PHRASES = ('与本次回执不匹配', '缺少核验证据')
BLOCKED, KEPT = 'blocked', 'kept'


@dataclass(frozen=True)
class BlockInfo:
    kind: str  # BLOCKED、KEPT，或空串（与待核验记录无关）
    file_name: str | None = None  # 报错写明的记录文件名


def classify_block(message) -> BlockInfo:
    """按各拦截点实际写出的报错判断：已有记录阻止（能否认出是哪个文件）、本次刚保留记录，或无关。"""
    if not isinstance(message, str) or not message:
        return BlockInfo('')
    named = _RECORD_FILE.search(message)
    if named:
        return BlockInfo(BLOCKED, named.group(1))
    if ('结果不明' in message and '保留' in message) or any(word in message for word in _KEPT_PHRASES):
        return BlockInfo(KEPT)
    if any(word in message for word in _BLOCK_PHRASES):
        return BlockInfo(BLOCKED)
    return BlockInfo('')


def is_pending_block(message) -> bool:
    """任务是否因待核验记录停止（已有记录阻止，或本次结果不明而保留了记录）。"""
    return bool(classify_block(message).kind)


def blocking_records(message: str, records: list[PendingRecord]) -> list[PendingRecord]:
    """报错写明的那一笔记录。报错没写文件名，或写明的文件已不在列表里时返回空，不拿别的记录顶替。"""
    found = classify_block(message)
    if found.kind != BLOCKED or not found.file_name:
        return []
    return [record for record in records if record.file_name == found.file_name]


def read_error_text(error: BaseException) -> str:
    """列出记录失败时给玩家的可操作说明。"""
    if isinstance(error, OSError):
        return (f'无法读取待核验记录（{type(error).__name__}）。请检查 configs 目录有没有读取权限、'
                '是否被其他程序或杀毒软件占用，处理后刷新。记录保持原样，保护仍有效。')
    return (f'无法读取待核验记录（{type(error).__name__}）：请从默认日常记录查看。'
            '记录保持原样，保护仍有效。')


def _blocker_snapshot(path: Path) -> PendingRecord:
    """保护记录只读列出，助手内不能解除。只展示其中登记的归档文件名。"""
    if path.name.endswith(BLOCKER_INFIX + UNLISTABLE):
        return PendingRecord(BLOCKER, path.name, None, '', '', '无法列出配置目录，不能确认是否有保护记录', False,
                             '配置目录无法枚举（权限不足、被占用或网络盘异常），无法确认是否存在保护记录，'
                             '已阻止所有新的自动输入。请恢复 configs 目录的读取权限后刷新。')
    created, released = '', ''
    try:
        data = json.loads(path.read_bytes()[:_MAX_RECORD_BYTES].decode('utf8'))
        if isinstance(data, dict):
            value = data.get('created_at')
            created = value if _valid_time(value) else ''
            value = data.get('unverified_file')
            released = value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,120}', value) else ''
    except (OSError, ValueError, RecursionError):
        pass
    where = f'{ARCHIVE_DIR_NAME} 中的 {released}' if released else f'{ARCHIVE_DIR_NAME} 中带 .released 的文件'
    if GUARD_INFIX in path.name:
        return PendingRecord(BLOCKER, path.name, None, '', created, '归档中途中断，移出的记录未经核对', False,
                             f'这是归档进行中的标记：归档中途中断，移出的记录与核对内容不一致或无法读取。'
                             f'助手内不能解除。请人工核对 {where}；处理完毕后联系维护者再移走本文件。'
                             '请勿删除或移动该 .released 文件：删除后这条保护会被解除。')
    return PendingRecord(BLOCKER, path.name, None, '', created, '归档复核失败，未核对的记录只在归档目录', False,
                         f'这是归档复核失败时写下的保护记录，助手内不能解除。请人工核对 {where}；'
                         '处理完毕后联系维护者再移走本文件。')


def _write_new(path: Path, payload: dict) -> None:
    with path.open('x', encoding='utf8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())


def _replace_json(path: Path, payload: dict, read: dict | None = None) -> None:
    """写满、落盘，再换名。read 是改之前读到的那一笔：每次换名前都重新核对，变了或没了就停，留着现有的文件。"""
    tmp = path.with_name(path.name + '.tmp')
    with _patient(tmp.open)('w', encoding='utf8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())

    @_patient
    def swap():
        if read is not None:
            try:
                same = json.loads(path.read_text(encoding='utf8')) == read
            except PermissionError:
                raise       # 只是被占着，隔一会儿再核对
            except (OSError, ValueError, RecursionError):
                same = False
            if not same:
                tmp.unlink(missing_ok=True)
                raise PendingOperationError('待核验记录与本次回执不匹配，保留原记录。')
        tmp.replace(path)
    swap()


def archive_pending_record(record: PendingRecord, *, confirmed: bool,
                           journal: 'ActionJournal | None' = None, lease_manager=None) -> ArchiveResult:
    """玩家确认已人工核对后，归档 record 所指的那一笔记录。

    原记录留在原位直到最后一步，期间任何失败或进程中断都保持保护（fail closed）：
    1. 取得窗口租约（与任务互斥），重读并比对内容摘要；
    2. 把核对过的原内容写成 pending-archive 中的副本并复核；
    3. 写归档结果（状态「已归档」，说明以原位置是否仍有记录为准）——这是最后一次写结果，失败即中止；
    4. 把原文件改名移出到 pending-archive（*.released），复核与核对内容一致后删除这份重复件。
    第 4 步复核不符时放回原位或用核对过的内容重建，放不回时明确报告保护失效。
    """
    if confirmed is not True:
        raise PendingArchiveError('未经玩家确认，不归档。')
    try:
        lease = acquire_window_lease(lease_manager)
    except LeaseBusy as error:
        raise PendingArchiveError('有任务正在操作游戏窗口，请等任务结束后再归档。') from error
    with lease:
        return archive_checked_record(record, journal=journal or ActionJournal(), lease=lease,
                                      basis='玩家在助手内确认已人工核对',
                                      note='人工归档不代表游戏到账，未领取、未重跑、未计入已核验次数。')


def archive_checked_record(record: PendingRecord, *, journal: ActionJournal, lease, basis: str, note: str,
                           status='已归档', can_release=None) -> ArchiveResult:
    """持有窗口租约的调用方提供归档依据。副本和结果写好后才移出原件。"""
    lease.assert_valid()
    if not basis.strip():
        raise PendingArchiveError('缺少核验证据，不能清除待核验记录。')
    if not record.archivable or not record.digest:
        raise PendingArchiveError(record.refusal or '该记录不能在助手内归档。')
    paths = dict(_record_paths(journal))
    path = paths.get(record.kind)
    if path is None or path.name != record.file_name:
        raise PendingArchiveError('记录类型与文件不符，保留原记录。')
    try:
        same_folder = path.parent.resolve() == journal._root.parent.resolve()
    except (OSError, RuntimeError):
        same_folder = False
    if not same_folder:  # 归档进行中标记按自身目录找原记录，目录不同就无法在中断后判断
        raise PendingArchiveError('记录文件与日常记录不在同一目录，不能在助手内归档；保留原记录。')
    guard = None
    try:
        current, verified = _snapshot_with_data(record.kind, path)
        if current is None:
            raise PendingArchiveError('记录已不存在（可能已被核验或迁移），请刷新列表。')
        if current.digest != record.digest or not current.archivable or verified is None:
            raise PendingArchiveError('记录内容已变化或无法读取，未归档；请刷新后重新核对。')
        _clear_resolved_guards(journal)
        _crash_point('verified')
        folder = path.parent / ARCHIVE_DIR_NAME
        keep = '原记录保留在原位，保护仍有效。'
        try:
            folder.mkdir(exist_ok=True)
            # 时间戳加随机后缀，副本用独占创建占名：重名就换名重试，绝不覆盖已有文件。
            for _ in range(_NAME_ATTEMPTS):
                stamp = _new_stamp()
                target = folder / f'{path.stem}-{stamp}{path.suffix}'
                released = folder / f'{path.stem}-{stamp}.released{path.suffix}'
                result_path = folder / f'{path.stem}-{stamp}.result.json'
                if any(p.exists() for p in (target, released, result_path)):
                    continue
                try:
                    _write_new_bytes(target, verified)
                except FileExistsError:
                    continue
                break
            else:
                raise PendingArchiveError('归档文件名冲突，未归档，请稍后重试。' + keep)
            if _digest(target.read_bytes()) != record.digest:
                raise PendingArchiveError('归档副本复核不一致，未归档。' + keep)
        except OSError as error:
            raise PendingArchiveError(f'无法写入归档副本（{type(error).__name__}），未归档。' + keep) from error
        result = {
            'original_file': path.name,
            'archived_file': target.name,
            'kind': record.kind,
            'operation': current.operation,
            'created_at': current.created_at,
            'sha256': record.digest,
            'archived_at': _now(),
            'basis': basis,
            'note': note,
            'status': status,
            'status_note': f'本文件写入后才移出原记录；若 configs 中仍有 {path.name} 且内容相同，说明移出未完成，保护仍有效。',
        }
        _crash_point('copy_written')
        try:
            _write_new(result_path, result)
        except OSError as error:
            raise PendingArchiveError(f'无法写入归档结果（{type(error).__name__}），未归档。' + keep) from error
        _crash_point('result_written')
        # 移出原记录前先落盘归档进行中标记：之后任何时刻进程被杀，重启时都由它判断是否仍需阻止。
        try:
            guard = _write_guard(journal, path, released, target, result_path, record.digest)
        except PendingArchiveError:
            # 归档未完成，必须先更正结果再报错。
            _mark_result(result_path, result, '未归档：无法写入归档进行中标记，原记录保留在原位')
            raise
        _IN_FLIGHT.add(guard.name)
        _crash_point('guard_written')
        if can_release is not None and not can_release():
            _release_guard(guard)
            _mark_result(result_path, result, '未归档：本轮停止或待核记录状态变化，原记录保留在原位')
            raise PendingArchiveError('本轮停止或记录状态变化，未归档。' + keep)
        if released.exists():  # 选名之后被占用：POSIX 的 rename 会覆盖，所以不移动
            _release_guard(guard)  # 原记录未移动，标记无意义
            _mark_result(result_path, result, '未归档：移出用的文件名已被占用，原记录保留在原位')
            raise PendingArchiveError('归档文件名冲突，未归档，请稍后重试。' + keep)
        try:
            path.rename(released)
        except OSError as error:
            original, moved_out = _exists(path), _exists(released)
            if isinstance(error, FileExistsError) and original is True:
                # Windows：目标名在检查之后被占用，rename 拒绝执行，没有移动任何文件。
                _release_guard(guard)
                _mark_result(result_path, result, '未归档：移出用的文件名已被占用，原记录保留在原位')
                raise PendingArchiveError('归档文件名冲突，未归档，请稍后重试。' + keep) from error
            # 网络盘或过滤驱动可能在改名已完成后仍报错：原位已空、移出文件已在，才按已移出继续复核。
            if not (original is False and moved_out is True):
                if original is True and moved_out is True:
                    raise PendingArchiveError(f'无法确认原记录是否已移出（{type(error).__name__}）。归档进行中标记 '
                                              f'{guard.name} 保留，由它判断是否继续阻止；请刷新后核对。') from error
                if original is True:
                    _release_guard(guard)  # 没有移动任何文件，标记已无意义
                    _mark_result(result_path, result, '未归档：无法移出原记录，原记录保留在原位')
                    raise PendingArchiveError(f'无法移出原记录（{type(error).__name__}），未归档。' + keep) from error
                if original is False and moved_out is False:
                    # 改名前一刻原文件被移走（如任务线程把旧记录迁移到咖啡或红藤文件），本次没有移动任何文件。
                    _release_guard(guard)
                    _mark_result(result_path, result, '未归档：原文件已被移走（可能迁移到对应类型的记录文件），本次未移动')
                    raise PendingArchiveError('记录在归档前已被移走（可能迁移到对应类型的记录文件），本次未归档；'
                                              '请刷新列表查看它现在的位置。') from error
                raise PendingArchiveError(f'无法确认原记录是否已移出（{type(error).__name__}）。归档进行中标记 {guard.name} '
                                          '保留，由它判断是否继续阻止；请刷新后核对。') from error
        _fsync_dir(path.parent)
        _fsync_dir(folder)
        _crash_point('moved')
        moved_bytes = _read_capped(released)
        moved = _digest(moved_bytes) if moved_bytes is not None else None
        if moved != record.digest:
            # 原位置的记录在移出瞬间被替换，或移出的文件无法复核。
            if _put_back(path, released):
                # 放回的是原位置当时的那个文件本身，原样恢复，迁移规则与平时相同。
                _crash_point('put_back')
                _release_guard(guard)
                _mark_result(result_path, result, '已撤回：记录在归档瞬间被替换或无法复核，已放回原位')
                raise PendingArchiveError('记录在归档瞬间发生变化或无法复核，已放回原位，保护仍有效；'
                                          '请刷新后重新核对。')
            # 放不回：未核对的内容只在归档目录。原位重建旧内容或原位的新记录都可能被迁走，
            # 所以写一份所有作用域都认、迁移不会碰的保护记录。
            blocker = _write_blocker(journal, released, result_path)
            if blocker is not None:
                _crash_point('blocker_written')
                _release_guard(guard)
                _mark_result(result_path, result, f'异常：未核对的记录只在 {released.name}，'
                                                  f'已写入保护记录 {blocker.name}')
                raise PendingArchiveError(f'记录在归档瞬间发生变化或无法复核，未能放回原位。已写入保护记录 {blocker.name}，'
                                          f'所有自动输入暂停，保护仍有效。{ARCHIVE_DIR_NAME} 中的 {released.name} 未经核对，'
                                          '请勿删除，人工核对后联系维护者处理。')
            # 保护记录写不了：归档进行中标记仍在，且移出文件与核对内容不符，它会一直阻止。
            _mark_result(result_path, result, f'异常：未核对的记录只在 {released.name}，'
                                              f'由归档进行中标记 {guard.name} 阻止')
            raise PendingArchiveError(f'记录在归档瞬间发生变化或无法复核，未能放回原位，保护记录也无法写入。'
                                      f'归档进行中标记 {guard.name} 仍保留并阻止所有新的自动输入，保护仍有效。'
                                      f'{ARCHIVE_DIR_NAME} 中的 {released.name} 未经核对，请勿删除，人工核对后联系维护者处理。')
        _crash_point('checked')
        try:
            released.unlink()  # 与已复核的归档副本逐字节相同，删除的只是重复件。
            removed = True
        except OSError:
            removed = False
        _crash_point('duplicate_removed')
        if removed:
            _release_guard(guard)
        # 重复件删不掉时保留标记：它与核对内容一致，标记视为已解决、不阻止；之后若被改动则重新阻止。
        _crash_point('guard_released')
        return ArchiveResult(path.name, target.name, result_path.name)
    except OSError as error:
        # 兜底：任何未预料的文件错误都不直接抛给界面。已写下的归档进行中标记不会被释放。
        raise PendingArchiveError(f'归档过程中出现文件错误（{type(error).__name__}）。保护以原位记录和归档进行中标记为准，'
                                  '未核对的内容不会被放行；请刷新后核对。') from error
    finally:
        if guard is not None:
            _IN_FLIGHT.discard(guard.name)


def _write_new_bytes(path: Path, data: bytes) -> None:
    with path.open('xb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


_NAME_ATTEMPTS = 8


def _name_suffix() -> str:
    return secrets.token_hex(3)


def _new_stamp() -> str:
    """归档相关文件名的时间戳。Windows 上 time_ns 精度粗，连续两次可能相同，所以再加随机后缀；
    真正防覆盖靠独占创建和存在检查，后缀只是让重名极少发生。"""
    return (datetime.now().strftime('%Y%m%d-%H%M%S') + f'-{time.time_ns() % 1_000_000_000:09d}'
            + '-' + _name_suffix())


def _file_id(path: Path):
    """(设备, inode/文件索引)，用来确认某个名字上的文件就是本次写的那一个。读不到返回 None。"""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _publish_exclusive(tmp: Path, final: Path) -> bool:
    """把临时文件发布到正式名且绝不覆盖：先用 os.link（目标已存在即失败），再删临时名。
    不支持硬链接时，Windows 用不覆盖的改名。返回 False 表示正式名已被占用。"""
    try:
        os.link(tmp, final)
    except FileExistsError:
        return False
    except OSError:
        if os.name == 'nt':
            try:
                os.rename(tmp, final)
            except FileExistsError:
                return False
            return True
        if final.exists():
            return False
        os.replace(tmp, final)
        return True
    try:
        tmp.unlink()
    except OSError:
        pass  # 遗留的临时名不参与判断，下次归档清理
    return True


def _crash_point(step: str) -> None:
    """测试注入点：模拟进程在这一步之后被杀。正常运行时什么也不做。"""


def _fsync_dir(folder: Path) -> None:
    """POSIX 上让新建、改名的目录项落盘；Windows 不支持打开目录，跳过。"""
    if os.name == 'nt':
        return
    try:
        handle = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        try:
            os.close(handle)
        except OSError:
            pass


_GUARD_NAME = re.compile(r'[A-Za-z0-9_.-]{1,120}')


def _write_guard(journal: 'ActionJournal', path: Path, released: Path, target: Path, result_path: Path,
                 digest: str) -> Path:
    """写入并复核归档进行中标记。失败时抛 PendingArchiveError，此时原记录尚未移动。"""
    guard = journal._root.with_name(journal._root.stem + GUARD_INFIX + _new_stamp() + '.json')
    payload = {'kind': 'archive_guard', 'created_at': _now(), 'pid': os.getpid(), 'original_file': path.name,
               'record_files': [p.name for _, p in _record_paths(journal)],
               'unverified_file': released.name, 'archived_file': target.name, 'result_file': result_path.name,
               'sha256': digest,
               'note': '归档进行中：移出的记录与 sha256 一致即视为完成；不一致或无法读取时阻止所有新的自动输入。'}
    keep = '原记录保留在原位，保护仍有效。'
    owner = None
    try:
        # 先写临时文件再原子改名：标记要么完整存在，要么不存在（临时名不匹配 *.json，不参与判断）。
        for _ in range(_NAME_ATTEMPTS):
            tmp = guard.with_name(guard.name + '.tmp')
            if guard.exists():
                guard = guard.with_name(journal._root.stem + GUARD_INFIX + _new_stamp() + '.json')
                continue
            try:
                _write_new(tmp, payload)
            except FileExistsError:
                guard = guard.with_name(journal._root.stem + GUARD_INFIX + _new_stamp() + '.json')
                continue
            break
        else:
            raise PendingArchiveError('归档进行中标记文件名冲突，未归档。' + keep)
        _crash_point('guard_tmp_written')
        owner = _file_id(tmp)  # 本次写的文件身份；之后只删身份相同的标记
        if not _publish_exclusive(tmp, guard):  # 正式名已被占用：不替换已有标记
            if owner is not None and _file_id(guard) == owner:
                _release_guard(guard)
            _release_guard(tmp)
            raise PendingArchiveError('归档进行中标记文件名冲突，未归档。' + keep)
        _fsync_dir(guard.parent)
        written = json.loads(guard.read_bytes().decode('utf8'))
    except (OSError, ValueError, RecursionError) as error:
        if owner is not None and _file_id(guard) == owner:
            _release_guard(guard)  # 原记录尚未移动，标记无意义；删不掉时它按未解决处理，只会多阻止
        raise PendingArchiveError(f'无法写入归档进行中标记（{type(error).__name__}），未归档。' + keep) from error
    if written != payload:
        if owner is not None and _file_id(guard) == owner:
            _release_guard(guard)  # 是本次发布的文件（内容损坏）才删；被别人顶替的名字不动
        raise PendingArchiveError('归档进行中标记复核不一致，未归档。' + keep)
    return guard


def _read_capped(path: Path) -> bytes | None:
    """读记录类文件，超过上限或读不出时返回 None（按无法复核处理）。文件不存在时抛 FileNotFoundError。"""
    try:
        with path.open('rb') as handle:
            data = handle.read(_MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError:
        return None
    return data if len(data) <= _MAX_RECORD_BYTES else None


def _exists(path: Path) -> bool | None:
    try:
        return path.exists()
    except OSError:
        return None


def _guard_data(guard: Path) -> dict | None:
    try:
        data = json.loads(guard.read_bytes()[:_MAX_RECORD_BYTES].decode('utf8'))
    except (OSError, ValueError, RecursionError):
        return None
    names = data.get('record_files', []) if isinstance(data, dict) else None
    if not (isinstance(data, dict) and data.get('kind') == 'archive_guard'
            and isinstance(data.get('sha256'), str) and re.fullmatch(r'[0-9a-f]{64}', data['sha256'])
            and all(isinstance(data.get(key), str) and _GUARD_NAME.fullmatch(data[key])
                    for key in ('original_file', 'unverified_file'))
            and isinstance(names, list) and all(isinstance(n, str) and _GUARD_NAME.fullmatch(n) for n in names)):
        return None
    return data


def _verified_archive_hashes(folder: Path) -> set[str]:
    """只认核对后归档的内容摘要，未核对的留档不能解除其他保护。"""
    hashes = set()
    try:
        results = _matching(folder, _list_names(folder), '*.result.json')
    except OSError:
        return hashes  # 列不出归档目录：不据此判定已解决，标记继续阻止
    for result in results:
        try:
            data = json.loads(result.read_bytes()[:_MAX_RECORD_BYTES].decode('utf8'))
        except (OSError, ValueError, RecursionError):
            continue
        if (isinstance(data, dict) and data.get('status') == '已归档' and isinstance(data.get('sha256'), str)
                and re.fullmatch(r'[0-9a-f]{64}', data['sha256'])):
            hashes.add(data['sha256'])
    return hashes


def _guard_resolved(guard: Path) -> bool:
    """标记是否已不再需要阻止。任何读不出、格式不对或内容不符都按未解决处理。

    已解决：移出的文件不存在；或与核对摘要一致；或与任一记录文件（日常、咖啡、红藤商店、地产）
    当前内容逐字节相同（已放回或已迁移，由该记录按平时规则保护）；或与某次已完成归档的内容相同
    （这份内容已经核对过）。注意：手动删除 .released 文件会让标记视为已解决。
    """
    data = _guard_data(guard)
    if data is None:
        return False
    released = guard.parent / ARCHIVE_DIR_NAME / data['unverified_file']
    try:
        moved = _read_capped(released)
    except FileNotFoundError:
        return True  # 从未移出（原记录仍在原位或被正常迁移），或已放回、已清理重复件
    if moved is None:
        return False
    digest = _digest(moved)
    if digest == data['sha256']:
        return True  # 移出的就是核对过的内容，归档已完成
    for name in dict.fromkeys([data['original_file'], *data.get('record_files', [])]):
        try:
            current = _read_capped(guard.parent / name)
        except FileNotFoundError:
            continue
        if current == moved:
            return True
    return digest in _verified_archive_hashes(guard.parent / ARCHIVE_DIR_NAME)


def _release_guard(guard: Path) -> None:
    try:
        guard.unlink()
    except OSError:
        pass  # 留下的标记按上面的规则判断，已解决的不会阻止


_STALE_GUARD_SECONDS = 600
_IN_FLIGHT: set[str] = set()  # 本进程正在进行的归档写下的标记名


def _clear_resolved_guards(journal: 'ActionJournal') -> None:
    """持租约时清理已解决的旧标记；未解决的保留。

    租约只在本进程内互斥。别的进程的归档可能正处于「写完标记、尚未移出」（此时看起来已解决），
    所以只清理本进程写的、且不在进行中的标记，或写入超过 10 分钟的标记。
    """
    try:
        guards = journal.guard_paths()
        names = _list_names(journal._root.parent)
    except OSError:
        return  # 列不出目录就不清理，标记原样保留
    for guard in guards:
        data = _guard_data(guard)
        if data is None or guard.name in _IN_FLIGHT or not _guard_resolved(guard):
            continue
        try:
            stale = time.time() - guard.stat().st_mtime > _STALE_GUARD_SECONDS
        except OSError:
            continue
        if data.get('pid') == os.getpid() or stale:
            _release_guard(guard)
    # 改名前中断留下的临时标记从未生效，可直接清理
    for tmp in _matching(journal._root.parent, names, journal._root.stem + GUARD_INFIX + '*.json.tmp'):
        _release_guard(tmp)


def _put_back(path: Path, moved: Path) -> bool:
    """把移出的文件原样放回。用 os.link，目标已存在即失败，不会覆盖期间新出现的记录。"""
    if _exists(path) is not False:
        return False
    try:
        os.link(moved, path)
    except OSError:
        return False
    try:
        moved.unlink()
    except OSError:
        pass
    return True


def _write_blocker(journal: 'ActionJournal', released: Path, result_path: Path) -> Path | None:
    """写全局保护记录；has_pending() 在所有作用域都认它，_scope_legacy_records 不会迁移它。"""
    payload = {'kind': 'archive_blocker', 'created_at': _now(), 'unverified_file': released.name,
               'result_file': result_path.name,
               'note': '归档复核失败时写下，阻止所有新的自动输入；人工核对未核对的记录后由维护者移走。'}
    for _ in range(_NAME_ATTEMPTS):
        blocker = journal._root.with_name(journal._root.stem + BLOCKER_INFIX + _new_stamp() + '.json')
        try:
            _write_new(blocker, payload)  # 独占创建：已有同名保护记录时换名，不覆盖
        except FileExistsError:
            continue
        except OSError:
            return None
        return blocker
    return None

def _mark_result(path: Path, result: dict, status: str) -> None:
    try:
        _replace_json(path, {**result, 'status': status})
    except OSError:
        pass  # 只在失败路径上调用；保护由原位置是否有记录决定，结果文件的 status_note 已说明这一点。


def file_for_return(gateway, lease):
    """只在一键日常当前提交已留档、允许导航时恢复返回。"""
    from src.daily_flow.window_retry import INTERRUPTIONS
    journal = gateway.journal
    return (isinstance(journal, ActionJournal) and journal.auto_file is True
            and not gateway.expired() and INTERRUPTIONS.hard_stop is None
            and INTERRUPTIONS.blocked is None
            and journal.file_unverified(lease) and not journal.has_pending()
            and not gateway.expired() and INTERRUPTIONS.hard_stop is None
            and INTERRUPTIONS.blocked is None)


class NoPendingJournal:
    """独立回放窗口不读取真实游戏 pending，由 LocalInput 自己管理回执。"""

    def for_module(self, module_id):
        return self

    def has_pending(self) -> bool:
        return False

    def pending_message(self) -> str:
        return ''

    def assert_clear(self) -> None:
        return None
