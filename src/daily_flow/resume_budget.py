"""保存进度、预览和安排剩余任务共用的只读预算核对。"""
from collections.abc import Mapping
from dataclasses import dataclass, replace

from src.daily_flow.checkpoint_fields import (
    CheckpointError, check_forbidden, clean_text, non_neg_int, optional_non_neg_int,
)
from src.daily_flow.journal import ActionJournal, affects, blocks_all_inputs, list_pending_records


SHARED_BUDGET_ENABLED_KEY = '跨任务共享预算'
SHARED_BUDGET_LIMIT_KEYS = (
    '共享精力上限',
    '共享精力预留',
    '共享空闲行程上限',
    '共享空闲行程预留',
)


@dataclass(frozen=True)
class BudgetSnapshot:
    """本轮已确认消耗与剩余预算快照（只读对接 #374 共享预算状态，不重复实现预算系统）。

    三种状态：
    1. 明确关闭共享预算：enabled=False（沿用各任务独立授权）
    2. 已启用但额度未知或已锁定：enabled=True 且 (not confirmed or locked or remaining is None)
    3. 已启用且已核实剩余额度：enabled=True, confirmed=True, not locked, remaining is not None
    """
    enabled: bool = True
    confirmed: bool = False
    energy_used: int = 0
    energy_remaining: int | None = None
    idle_trip_used: int = 0
    idle_trip_remaining: int | None = None
    locked: bool = False
    source: str = 'unconnected'

    def __post_init__(self):
        if (not isinstance(self.enabled, bool) or not isinstance(self.confirmed, bool)
                or not isinstance(self.locked, bool)):
            raise CheckpointError('corrupt', '预算启用、确认与锁定状态须为布尔值')
        non_neg_int(self.energy_used, 'energy_used')
        optional_non_neg_int(self.energy_remaining, 'energy_remaining')
        non_neg_int(self.idle_trip_used, 'idle_trip_used')
        optional_non_neg_int(self.idle_trip_remaining, 'idle_trip_remaining')
        object.__setattr__(self, 'source', clean_text(self.source, '预算来源', required=True, max_len=64))

    @classmethod
    def disabled(cls) -> 'BudgetSnapshot':
        """明确声明共享预算功能已关闭（沿用各任务原有独立授权）。"""
        return cls(enabled=False, confirmed=False, source='disabled')

    def remaining_for(self, resource_kind: str) -> int | None:
        if not self.enabled or not self.confirmed or self.locked:
            return None
        if resource_kind == 'energy':
            return self.energy_remaining
        if resource_kind == 'idle_trip':
            return self.idle_trip_remaining
        return None

    def state_for(self, resource_kind: str) -> tuple[str, int | None]:
        """返回 ('disabled' | 'unconfirmed' | 'verified', remaining)。"""
        if not self.enabled:
            return 'disabled', None
        rem = self.remaining_for(resource_kind)
        if rem is None:
            return 'unconfirmed', None
        return 'verified', rem

    def to_dict(self) -> dict:
        return {
            'enabled': self.enabled,
            'confirmed': self.confirmed,
            'energy_used': self.energy_used,
            'energy_remaining': self.energy_remaining,
            'idle_trip_used': self.idle_trip_used,
            'idle_trip_remaining': self.idle_trip_remaining,
            'locked': self.locked,
            'source': self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'BudgetSnapshot':
        if not isinstance(data, dict):
            raise CheckpointError('corrupt', 'budget 须为对象')
        check_forbidden(data, 'budget')
        return cls(
            enabled=data.get('enabled', True),
            confirmed=data.get('confirmed', False),
            energy_used=data.get('energy_used', 0),
            energy_remaining=data.get('energy_remaining'),
            idle_trip_used=data.get('idle_trip_used', 0),
            idle_trip_remaining=data.get('idle_trip_remaining'),
            locked=data.get('locked', False),
            source=data.get('source', 'checkpoint'),
        )

    @classmethod
    def from_shared_budget(cls, shared) -> 'BudgetSnapshot':
        """只读适配 #374 共享预算状态对象，不依赖其具体类名或私有实现。"""
        if shared is None:
            return cls(enabled=True, confirmed=False, source='unconnected')
        if isinstance(shared, cls):
            return shared
        if isinstance(shared, dict):
            return cls.from_dict(shared)
        return cls(
            enabled=bool(getattr(shared, 'enabled', True)),
            confirmed=bool(getattr(shared, 'confirmed', False)),
            energy_used=int(getattr(shared, 'energy_used', 0) or 0),
            energy_remaining=getattr(shared, 'energy_remaining', None),
            idle_trip_used=int(getattr(shared, 'idle_trip_used', 0) or 0),
            idle_trip_remaining=getattr(shared, 'idle_trip_remaining', None),
            locked=bool(getattr(shared, 'locked', False)),
            source='shared_budget_374',
        )


def _journal_resource_locks(
    journal: ActionJournal | None = None,
    live_pending_records=None,
) -> tuple[bool, bool]:
    """只读检查实时待核记录对精力与空闲行程的锁定状态，不迁移或修改账本文件。"""
    records = None
    if live_pending_records is not None:
        records = tuple(live_pending_records)
    elif journal is not None:
        try:
            records = tuple(list_pending_records(journal))
        except (OSError, ValueError):
            return True, True
    if not records:
        return False, False
    energy_locked = False
    trip_locked = False
    for rec in records:
        if blocks_all_inputs(rec):
            return True, True
        kind = getattr(rec, 'kind', rec)
        if not isinstance(kind, str):
            return True, True
        if affects(kind, 'training') or affects(kind, 'hotel'):
            energy_locked = True
        if affects(kind, 'coffee') or affects(kind, 'vine') or affects(kind, 'street'):
            trip_locked = True
    return energy_locked, trip_locked


def _is_resource_account(obj) -> bool:
    return all(hasattr(obj, name) for name in ('spent', 'remaining', 'reserve', 'balance', 'pending', 'journal_locked'))


def _account_effective_remaining(account) -> tuple[int, int | None, bool]:
    """从真实 ResourceBudget 账户提取 (已用, 扣减预留后的有效剩余, 是否锁定)。"""
    raw_spent = getattr(account, 'spent', 0)
    used = raw_spent if type(raw_spent) is int and raw_spent >= 0 else 0
    account_locked = bool(getattr(account, 'pending', None) or getattr(account, 'journal_locked', False))
    if account_locked:
        return used, None, True
    raw_rem = getattr(account, 'remaining', None)
    if type(raw_rem) is not int or raw_rem < 0:
        return used, None, False
    if raw_rem == 0:
        return used, 0, False
    raw_reserve = getattr(account, 'reserve', 0)
    reserve = raw_reserve if type(raw_reserve) is int and raw_reserve >= 0 else 0
    balance = getattr(account, 'balance', None)
    if type(balance) is int and balance >= 0:
        return used, max(0, min(raw_rem, balance - reserve)), False
    if reserve == 0:
        return used, raw_rem, False
    # 设定了预留但尚未实读余额：保留已用额度，剩余额度置未知直到实读余额核对预留
    return used, None, False


def _has_active_usage(budget: BudgetSnapshot | None) -> bool:
    """判断预算快照是否包含已启用且不可被静默清零的已用额度、耗尽状态或锁定。"""
    return bool(
        budget is not None
        and budget.enabled
        and (
            budget.energy_used > 0
            or budget.idle_trip_used > 0
            or budget.locked
            or budget.energy_remaining == 0
            or budget.idle_trip_remaining == 0
        )
    )


def _preserve_checkpoint_usage(
    checkpoint_budget: BudgetSnapshot | None,
    *extra_budgets: BudgetSnapshot | None,
    locked: bool = False,
    source: str = 'unconnected',
) -> BudgetSnapshot:
    """在缺少实时预算或发生配置冲突时保留各方已用与已耗尽状态，绝不清零。"""
    active = [b for b in (checkpoint_budget, *extra_budgets) if b is not None and b.enabled]
    if not active:
        return BudgetSnapshot(enabled=True, confirmed=False, locked=locked, source=source)
    return BudgetSnapshot(
        enabled=True,
        confirmed=False,
        energy_used=max(b.energy_used for b in active),
        energy_remaining=0 if any(b.energy_remaining == 0 for b in active) else None,
        idle_trip_used=max(b.idle_trip_used for b in active),
        idle_trip_remaining=0 if any(b.idle_trip_remaining == 0 for b in active) else None,
        locked=locked or any(b.locked for b in active),
        source=source,
    )


def _tighten_remaining(live_rem: int | None, cp_rem: int | None) -> int | None:
    if cp_rem == 0 or live_rem == 0:
        return 0
    if live_rem is None:
        return None
    if cp_rem is None:
        return live_rem
    return min(live_rem, cp_rem)


def snapshot_shared_budget(
    shared,
    *,
    config: Mapping | None = None,
    journal: ActionJournal | None = None,
    live_pending_records=None,
    checkpoint_budget: BudgetSnapshot | None = None,
) -> BudgetSnapshot:
    """将真实 #374 SharedBudget / 既有快照 / Mapping 与配置、实时账本和断点记录统一合并为三态 BudgetSnapshot。

    规则：
    1. SharedBudget.start(config) 在关闭时返回 None，绝不仅凭 shared is None 判定已关闭；
       只有配置中显式存在 '跨任务共享预算': False（且未传入启用中的共享预算、未丢弃断点已用/锁定/耗尽）才返回 disabled。
    2. 所有输入类型（None / BudgetSnapshot / Mapping / SharedBudget / 兼容对象）遇到显式开关矛盾或断点已用快照时，
       一律走同一套「保留已用且锁定」保护规则，绝不返回 disabled 清零已用额度或按独立授权放行。
    3. 真实 SharedBudget 结合预留（reserve）、最近实读余额（balance）与实时账本待核锁定计算有效剩余。
    4. 与断点合并时，重启后传入 None 或新建空白 SharedBudget（used < checkpoint.used）绝不把已用额度清零，
       也不允许反弹已耗尽（0）额度或误开新一轮。
    """
    cfg_flag: bool | None = None
    if isinstance(config, Mapping) and SHARED_BUDGET_ENABLED_KEY in config:
        raw_flag = config.get(SHARED_BUDGET_ENABLED_KEY)
        if type(raw_flag) is not bool:
            return _preserve_checkpoint_usage(checkpoint_budget, locked=True, source='invalid_budget_config')
        cfg_flag = raw_flag

    if shared is None:
        if cfg_flag is False:
            if _has_active_usage(checkpoint_budget):
                return _preserve_checkpoint_usage(checkpoint_budget, locked=True, source='checkpoint_preserved')
            return BudgetSnapshot.disabled()
        return _preserve_checkpoint_usage(checkpoint_budget, locked=False, source='unconnected')

    if isinstance(shared, BudgetSnapshot):
        snap = shared
    elif isinstance(shared, Mapping):
        snap = BudgetSnapshot.from_dict(dict(shared))
    else:
        # 真实 #374 SharedBudget（或兼容对象）
        check_fn = getattr(shared, 'check', None)
        if (callable(check_fn) and cfg_flag is True
                and isinstance(config, Mapping) and SHARED_BUDGET_ENABLED_KEY in config):
            try:
                check_fn(config)
            except (RuntimeError, ValueError):
                energy_acc = getattr(shared, 'energy', None)
                trip_acc = getattr(shared, 'idle_trip', None)
                e_used = int(getattr(energy_acc, 'spent', getattr(shared, 'energy_used', 0)) or 0)
                t_used = int(getattr(trip_acc, 'spent', getattr(shared, 'idle_trip_used', 0)) or 0)
                live_partial = BudgetSnapshot(
                    enabled=True, confirmed=False,
                    energy_used=max(0, e_used), idle_trip_used=max(0, t_used),
                    locked=True, source='budget_config_changed',
                )
                return _preserve_checkpoint_usage(
                    checkpoint_budget, live_partial, locked=True, source='budget_config_changed',
                )

        if getattr(shared, 'enabled', True) is False:
            snap = BudgetSnapshot.disabled()
        else:
            energy_acc = getattr(shared, 'energy', None)
            trip_acc = getattr(shared, 'idle_trip', None)
            if _is_resource_account(energy_acc) and _is_resource_account(trip_acc):
                e_used, e_rem, e_locked = _account_effective_remaining(energy_acc)
                t_used, t_rem, t_locked = _account_effective_remaining(trip_acc)
                any_locked = e_locked or t_locked or bool(getattr(shared, 'locked', False))
                confirmed = (not any_locked) and (e_rem is not None or t_rem is not None)
                snap = BudgetSnapshot(
                    enabled=True,
                    confirmed=confirmed,
                    energy_used=e_used,
                    energy_remaining=e_rem,
                    idle_trip_used=t_used,
                    idle_trip_remaining=t_rem,
                    locked=any_locked,
                    source='shared_budget_374',
                )
            else:
                snap = BudgetSnapshot.from_shared_budget(shared)

    # 统一三态冲突与断点保护门禁（覆盖 BudgetSnapshot / Mapping / SharedBudget / 兼容对象）
    if not snap.enabled:
        if cfg_flag is True:
            return _preserve_checkpoint_usage(checkpoint_budget, locked=True, source='budget_config_mismatch')
        if _has_active_usage(checkpoint_budget):
            return _preserve_checkpoint_usage(checkpoint_budget, locked=True, source='checkpoint_preserved')
        return BudgetSnapshot.disabled()

    if cfg_flag is False:
        return _preserve_checkpoint_usage(checkpoint_budget, snap, locked=True, source='budget_config_mismatch')

    # 旧快照可能只有确认标记。两项额度都没核实时，不能据此放行其他消费。
    if snap.confirmed and snap.energy_remaining is None and snap.idle_trip_remaining is None:
        snap = replace(snap, confirmed=False)

    if journal is not None or live_pending_records is not None:
        e_j_locked, t_j_locked = _journal_resource_locks(journal, live_pending_records)
        if e_j_locked or t_j_locked:
            snap = BudgetSnapshot(
                enabled=True,
                confirmed=False,
                energy_used=snap.energy_used,
                energy_remaining=None if e_j_locked else snap.energy_remaining,
                idle_trip_used=snap.idle_trip_used,
                idle_trip_remaining=None if t_j_locked else snap.idle_trip_remaining,
                locked=True,
                source=snap.source,
            )

    if checkpoint_budget is not None and checkpoint_budget.enabled:
        if snap.energy_used < checkpoint_budget.energy_used or snap.idle_trip_used < checkpoint_budget.idle_trip_used:
            return BudgetSnapshot(
                enabled=True,
                confirmed=False,
                energy_used=max(snap.energy_used, checkpoint_budget.energy_used),
                energy_remaining=0 if checkpoint_budget.energy_remaining == 0 else None,
                idle_trip_used=max(snap.idle_trip_used, checkpoint_budget.idle_trip_used),
                idle_trip_remaining=0 if checkpoint_budget.idle_trip_remaining == 0 else None,
                locked=True,
                source='restart_reset_blocked',
            )
        tight_e = _tighten_remaining(snap.energy_remaining, checkpoint_budget.energy_remaining)
        tight_t = _tighten_remaining(snap.idle_trip_remaining, checkpoint_budget.idle_trip_remaining)
        still_locked = snap.locked or (checkpoint_budget.locked and journal is None and live_pending_records is None)
        snap = BudgetSnapshot(
            enabled=True,
            confirmed=snap.confirmed and not still_locked and (tight_e is not None or tight_t is not None),
            energy_used=snap.energy_used,
            energy_remaining=None if still_locked else tight_e,
            idle_trip_used=snap.idle_trip_used,
            idle_trip_remaining=None if still_locked else tight_t,
            locked=still_locked,
            source=snap.source,
        )

    return snap
