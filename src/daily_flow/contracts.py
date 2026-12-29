"""统一自动化协议：只描述证据、计划和结果，不发送输入。"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from src.daily import DONE, UNKNOWN, Item


class EvidenceLevel(str, Enum):
    """模块或单项操作当前具备的验证等级。"""
    PC_TEST = 'pc_test'  # 本地实机候选，独立标注，未宣称实机通过。
    PLANNED = 'planned'
    OFFLINE_VERIFIED = 'offline_verified'
    WINDOW_VERIFIED = 'window_verified'
    LIVE_PARTIAL = 'live_partial'
    LIVE_VERIFIED = 'live_verified'
    BLOCKED = 'blocked'


# PC_TEST 仅由本地适配包启用，不修改其他证据等级。
AUTO_EVIDENCE = frozenset({EvidenceLevel.PC_TEST, EvidenceLevel.LIVE_PARTIAL, EvidenceLevel.LIVE_VERIFIED})


class ModuleStatus(str, Enum):
    PENDING = 'pending'
    NAVIGATING = 'navigating'
    EXECUTING = 'executing'
    VERIFYING = 'verifying'
    RETURNING = 'returning'
    COMPLETED = 'completed'
    SKIPPED_NO_WORK = 'skipped_no_work'
    SKIPPED_COOLDOWN = 'skipped_cooldown'
    SKIPPED_PENDING = 'skipped_pending'
    PARTIAL = 'partial'
    UNCONFIRMED = 'unconfirmed'
    NOT_IMPLEMENTED = 'not_implemented'
    NOT_AUTHORIZED = 'not_authorized'
    FAILED = 'failed'
    UNCERTAIN = 'uncertain'
    NOT_RETURNED = 'not_returned'


@dataclass(frozen=True)
class ActionPlan:
    """一次待提交动作。坐标不在此保存，必须由新鲜帧重新确认。"""
    module_id: str
    action_id: str
    expected_page: str
    target_key: str
    expected_effect: str
    timeout: float = 5.0
    mutating: bool = False
    closes: tuple[str, ...] = ('reward_close_overlay',)  # 这笔提交后可以用哪些动作关掉奖励弹层，不写进记录文件


@dataclass(frozen=True)
class ActionReceipt:
    action_id: str
    dispatched: bool
    verified: bool = False
    uncertain: bool = False
    message: str = ''
    token: str | None = None


@dataclass
class ModuleResult:
    module_id: str
    status: ModuleStatus
    title: str = ''
    evidence_level: EvidenceLevel = EvidenceLevel.PLANNED
    actions: int = 0
    verified_actions: int = 0
    returned_home: bool | None = None
    note: str = ''
    returned_menu: bool = False
    # 玩法确认只做了导航，允许按已识别的返回按钮退出。仅供本次交接，不写进报告。
    navigation_only: bool = field(default=False, kw_only=True)
    # 做完后留在与下一项共用的页面，写页面名。仅供紧接着的那一项交接，不写进报告。
    returned_page: str = field(default='', kw_only=True)
    # 子任务停下时给出的处理建议。仅供本轮展示，不写进报告。
    child_suggestion: str = field(default='', kw_only=True)

    def display_name(self) -> str:
        return self.title or self.module_id

    def to_item(self) -> Item:
        state = DONE if self.status is ModuleStatus.COMPLETED else UNKNOWN
        return Item(self.display_name(), self.status.value, self.note or '无额外说明', state, '模块')

    def as_dict(self) -> dict[str, Any]:
        return {
            'module_id': self.module_id,
            'title': self.title,
            'status': self.status.value,
            'evidence_level': self.evidence_level.value,
            'actions': self.actions,
            'verified_actions': self.verified_actions,
            'returned_home': self.returned_home,
            'returned_menu': self.returned_menu,
            'note': self.note,
        }


@runtime_checkable
class DailyModule(Protocol):
    """自动模块最小协议。计划、执行、核验和退出由模块内部实现。"""
    module_id: str
    title: str
    order: int
    evidence_level: EvidenceLevel

    def run(self, task: Any, lease: Any, gateway: Any) -> ModuleResult:
        ...
