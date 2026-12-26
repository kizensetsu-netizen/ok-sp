"""国服历练。独立入口按场数与总预算连续挑战，默认单场；一键日常不设场数，按预算、余额和预留逐场续战。"""
from dataclasses import dataclass, field, replace
from itertools import count
from time import monotonic
import re
from types import SimpleNamespace
from src.resolution import supported_size

from src.daily_flow import reward_budget, turn_rate
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.frame_gate import FrameGate
from src.daily_flow.modules import combat, energy_refill, training_combat_nav, training_targets, training_options
from src.daily_flow.modules.marker_walk import LAND, SLANT, SPEED, jump_forward
from src.daily_flow.modules.street_vision import watching
from src.daily_flow.modules.training_reward_walk import walk_reward
from src.daily_flow.modules.training_targets import EXERCISE, OFF, TARGET, TARGETS
from src.daily_flow.modules.training_vision import Scene, _balance, _read
from src.daily_flow.modules.training_reward_vision import (
    GLOW_SHAPES, glow_marker, key_inside, mark_shape, observe_reward_marker, prompt_key, take_label)
from src.daily_flow.modules.training_reward_search import (
    REREAD_SECONDS, SECONDS_CAP, STILL_CAP, TURN_CAP, SearchBudget, conflicting, steady)
from src.daily_flow.ocr import read_region_words
from src.daily_flow.template_match import Feature, unique_hit
from src.daily_flow.modules.training_entry import ALLOW, RATE, SINGLE, DOUBLE, TrainingSkip, authorized, cost


RUNS = '连续挑战上限（场）'
BUDGET = '本轮精力预算（0仅单场）'  # 已保存配置的键名，不改
RESERVE = '预留精力（0不预留）'
RESERVE_MAX = 240  # 历练余额读数的分母
NEEDS = tuple('training_'+key for key in (
    'heading', 'prep', 'book', 'go', 'target', 'exercise', 'route', 'map', 'travel',
    'clear1', 'reward_f', 'portal1', 'portal2',
    'travel_cost', 'gate', 'gate_med', 'gate_mid', 'gate_walk', 'gate_near', 'interact',
    'start', 'fee', 'enter', 'mark', 'mark_close', 'take', 'payout',
    'confirm_text', 'confirm', 'x1', 'x2', 'selected', 'clear', 'done', 'got', 'double', 'exit',
    'reward_side', 'reward_right', 'reward_arrow',
))
TURNS = {'reward_'+direction: direction for direction in ('left', 'right', 'left_small', 'right_small', 'left_edge', 'right_edge', 'left_far', 'right_far')}


# 近点对齐的合成测试取值，待实机校准（见任务交接）。
NEAR_SECONDS = 60.          # 每个阶段（开始对齐、近点补位）在近点流程内的累计用时；4K 每步要 1～2 秒，28 秒走不完 11 米
NEAR_LOST = 5.              # 单次丢标原地复核时长
NEAR_WIDE_PX = 130          # 横移跨过目标后，正前方容差放宽到此值
NEAR_GROW_PX = 20           # 横移后同侧偏差增大超过此值，不再重复该方向
ENTRANCE_WAIT = 5           # 续战退出后等入口提示的秒数；4K 录像里比大世界画面晚约 1 秒
NEAR_STALL_PX = 4           # 动作后标记位移不超过此值且距离不变，记一次无进展
NEAR_STALL_CAP = 3          # 同一键连续无进展次数
NEAR_AIM_CAP = 6            # 横移跨过目标后改用小幅对准转向（驱动只接受 0.12 秒 A/D），同一场上限
NEAR_AIM_RENEW = 2          # 对准后又前进这么多次，说明在接近目标，对准次数重新计；总转动仍受 TURN_CAP 限制
ENERGY_REGEN_MAX = 2        # 两次读数之间允许的精力自然恢复；只容许增加，减少仍停止
NEAR_AIM_DIVISOR = 2        # 对准转向的起始除数（small 转幅的一半）；换边后再减半，最小 1/16
NEAR_JUMP_M = 3             # 相邻确认之间距离变化超过此值，视为读数跳变
NEAR_REACQUIRE = (180, 140) # 同一目标须在上次确认位置附近（横、纵像素）
NEAR_HANDOFF_CAP = 4        # 同一场近点交回转向的次数


def regenerated(before, now):
    """两次精力读数相同，或只多出自然恢复的几点。"""
    return before is not None and now is not None and 0 <= now-before <= ENERGY_REGEN_MAX


def available_energy(balance, reserve, shared):
    """分组和自动选倍率都只用扣除预留后、本轮还能支付的精力。"""
    available = max(0, balance - reserve)
    if shared is not None:
        return shared.available(balance=balance, authorized=available)
    return available


@dataclass
class NearBudget:
    """同一场近点对齐的累计计数。交回转向后再进入不重置，下一场 execute 重新创建。"""
    stage: str = '开始对齐'
    steps: dict = field(default_factory=lambda: {'a': 0, 'd': 0})
    advances: int = 0
    jumps: int = 0
    jump_at: int | None = None
    spent: float = 0.
    crossings: int = 0
    aims: int = 0
    aim_walks: int = 0      # 上次对准之后的前进次数
    aim_divisor: int = NEAR_AIM_DIVISOR
    entries: int = 0
    handoffs: int = 0


class TargetUnavailable(TrainingSkip):
    """入场前确认所选副本不能直达：在本场列表核对并点击所选副本后，读到前往、追踪或最近图钉提示。

    recognize 读到这类提示即抛出；execute 只在本场列表点击之后、确认快速移动之前保留此类，
    其余时刻（来源不明的地图）改抛 TrainingSkip，文字不变。是 TrainingSkip 的子类，原调用方行为不变；
    独立队列只对这一类跳过并继续下一项。"""


class LimitReached(TrainingSkip):
    """已核实余额后，因扣费后会低于预留而不入场或不继续导航。属于正常到达上限，不是读数异常；
    一键日常在已核验的场次之后遇到它，与预计值停止一样记为完成。读数冲突、授权变化等仍用 TrainingSkip。"""


class NotFromList(TrainingSkip):
    """要求从历练列表出发，但起点是详情、入口或战斗等页面。原调用方行为不变。"""


@dataclass
class TrainingReceipt:
    entered: bool = False
    submitted: bool = False
    verified: bool = False
    exited: bool = False  # 已退出该场结算页；可回到大世界或进入已验证的新一场。
    restarted: bool = False
    energy_before: int | None = None
    # 新消耗计划（次数消耗/全部消耗）：领奖页实读余额决定的本次实扣（60 双倍 / 30 单倍），未领奖为 None。
    charged: int | None = field(default=None, compare=False)
    # 次数消耗：为下一场计划预扣的费用（独立官方路径的「再来一次」不使用此字段）。
    retry_cost: int | None = field(default=None, compare=False)
    planned_runs: int | None = 1  # 独立入口在读出策略前为 None
    later_rounds: list['TrainingReceipt'] = field(default_factory=list)
    # 已核验的场次后，因预算、预计余额或预留不足而正常停止（不是异常）。只记在首场回执上。
    limit_reached: bool = field(default=False, compare=False)
    shared_stop: str = field(default='', compare=False)
    # 进程内唯一序号，供一键日常按回执身份去重（#105）。不随对象地址变化，不参与相等比较和 repr；
    # 不能由调用方指定，replace 出的新回执另取序号。
    serial: int = field(default_factory=count(1).__next__, init=False, repr=False, compare=False)

    @property
    def rounds(self):
        return (self, *self.later_rounds)


ESTIMATE = '历练预计消耗'
EFFECTIVE = '历练有效场数'
TAKEOVER_HINT = f'若只想接手当前战斗，请关闭「{ALLOW}」'
VERIFIED = '本轮核对场数'
STOP = '历练停止原因'
AUTO_DAILY_RUNS = 999  # 一键日常不设固定场数：逐场结算后按实际余额决定是否还够下一场


def configure(task, *, daily=False):
    # 只改新配置的默认值。OK 读取已保存的 json 时保留类型和校验均通过的旧值；一键日常的旧场数由任务入口迁移。
    training_options.configure(task, daily=daily)
    task.default_config.update({ALLOW: False, RATE: SINGLE})
    task.config_type[RATE] = {'type': 'drop_down', 'options': [SINGLE, DOUBLE]}
    if daily:
        # 一键日常不设场数：按预算、实际余额、倍率和预留逐场决定是否续战。
        task.default_config[BUDGET] = 180
    else:
        # 独立入口此前没有这两个键，旧配置由 OK 补入默认值，仍为单场。
        task.default_config.update({RUNS: 1, BUDGET: 0})
        task.config_type[RUNS] = {'min': 1, 'max': 8}
    task.config_type[BUDGET] = {'min': 0, 'max': 480}
    # 旧配置没有此键，OK 补入 0，与原行为相同。
    task.default_config[RESERVE] = 0
    task.config_type[RESERVE] = {'min': 0, 'max': RESERVE_MAX}
    task.default_config[energy_refill.LIMIT] = 0
    task.config_type[energy_refill.LIMIT] = {'min': 0, 'max': energy_refill.LIMIT_MAX}
    if daily:
        task.default_config[training_options.AUTO] = False
        task.config_type[training_options.AUTO] = {'sub_configs': {True: [TARGET, ALLOW]}}
    descriptions = {
        RATE: '单倍 30 精力/场，双倍 60 精力/场。',
        RESERVE: '领奖后至少保留的精力，0 不预留。',
        energy_refill.LIMIT: '精力不够打完计划场数时用稳定剂补，一瓶 60 精力。',
    }
    tips = {
        RATE: '新配置默认单倍，双倍需手动选择。已保存的选择保持不变。',
        RESERVE: '入场前按已核实余额再限场数，扣费后余额不低于预留。',
        energy_refill.LIMIT: '每次运行分别计数，只用稳定剂，不用其他货币。用不出多一场时不用。队列暂不使用。',
    }
    if daily:
        descriptions.update({
            training_options.AUTO: '开启后选择副本；消耗精力需另行授权。',
            ALLOW: '关闭时不消耗精力。',
            BUDGET: '本轮最多消耗的精力，含首场。',
        })
        tips.update({
            ALLOW: '开启后才消耗精力：按领取倍率、本轮精力预算和预留精力逐场核对，上一场结算核验后才继续。'
                   '余额无法核实、上次领取结果不明或预算不足时停止，不再扣费。',
            BUDGET: '不设固定场数，按实际余额、领取倍率、剩余预算和预留精力续战；填 0 只打一场。'
                    '旧版的场数会在升级时折算进预算，不扩大原有上限。',
        })
    else:
        descriptions.update({
            ALLOW: '关闭时不消耗精力，只接手战斗。',
            RUNS: '默认 1 场，多场需填写预算。',
            BUDGET: '含首场；单场可填 0，多场必填。',
        })
        tips.update({
            ALLOW: '授权后才消耗精力，按场数、倍率和预算上限执行，默认单场。战斗中接手不领奖，也不续战。',
            RUNS: '上一场结算核验后才继续，达到场数或预算上限即停。',
            BUDGET: '达到场数或预算上限即停。',
        })
    if hasattr(task, 'config_description'):
        task.config_description.update(descriptions)
    task.config_tooltip = {**getattr(task, 'config_tooltip', {}), **tips}


def migrate_daily(raw, config):
    """#142 前的一键日常按「连续挑战上限」和预算取较小值；新版只留预算。迁移只会收紧，不会打开历练或消费。

    - 有「自动历练」键：新格式，不迁移。
    - 没有「自动历练」也没有场数键：不当旧版折算（可能是手工删了开关的新文件，或更早的版本），
      「自动历练」与「允许消耗精力领奖」都关闭，等用户重新选择和授权。
    - 有场数键（#142 前的文件）：「不刷」→ 开关关闭，同时关闭授权，避免以后打开开关时沿用旧授权直接扣费；
      选了分类 → 开关打开，原授权保留。按旧版 RunPolicy 复算上限（类型不符时按 OK 补入的旧默认 3 场、预算 180）：
      - 旧设置有效：新预算 = min(预算, 场数 × 当时倍率的单场费用)；旧预算 0 仍是只打一场，不解释为不限量。
      - 旧预算低于单场：保留原值，仍不入场。
      - 旧设置无效（场数或预算越界、多场却预算 0）：旧版不入场；关闭授权，等用户重新确认。
      - 倍率无效：旧版不扣费；按单倍折算预算，倍率保持无效，仍不扣费。
    迁移结果由任务入口在 OK 加载前整份写回，写入「自动历练」键后不再重做。
    """
    AUTO = training_options.AUTO
    if AUTO in raw:
        return []
    notes = []

    def disallow(reason):
        if config.get(ALLOW) is not False:
            dict.__setitem__(config, ALLOW, False)
        notes.append(f'{reason}，已关闭「{ALLOW}」，请重新确认')

    if RUNS not in raw:
        dict.__setitem__(config, AUTO, False)
        if config.get(TARGET) not in training_options.GROUPS:
            dict.__setitem__(config, TARGET, training_options.DEFAULT_GROUP)
        disallow(f'缺少「{AUTO}」开关，不按旧版折算，已关闭历练')
        return notes
    notes += training_options.migrate_daily(raw, config)
    if config.get(AUTO) is not True:
        disallow('旧版历练为不刷')
    runs = raw[RUNS] if isinstance(raw[RUNS], int) else 3  # OK 对类型不符的值补旧默认
    budget = raw.get(BUDGET, 180)
    budget = budget if isinstance(budget, int) else 180
    rate = raw.get(RATE)
    fee = 30 if rate == SINGLE else 60 if rate == DOUBLE else None

    def revoke(reason):
        disallow(f'旧版历练场数 {runs!r}、预算 {budget!r} {reason}')

    if type(runs) is not int or not 1 <= runs <= 8 or type(budget) is not int or not 0 <= budget <= 480:
        revoke('设置无效，旧版不会入场')
        return notes
    if not budget:
        if runs != 1:
            revoke('为多场却未填预算，旧版不会入场')
        else:
            dict.__setitem__(config, BUDGET, 0)
            notes.append('旧版单场、预算 0，新版仍只打一场')
        return notes
    rounds = min(runs, budget // (fee or 30))
    if not rounds:
        dict.__setitem__(config, BUDGET, budget)
        notes.append(f'旧版预算 {budget} 低于单场费用，保持不入场')
        return notes
    new = rounds * (fee or 30)
    dict.__setitem__(config, BUDGET, new)
    notes.append(f'旧版最多 {runs} 场、预算 {budget}，按{"单倍" if (fee or 30) == 30 else "双倍"}折算为新预算 {new}')
    return notes


def new_plan_active(config):
    """新消耗计划（次数消耗 / 全部消耗）只在「自动历练」已开启时生效。

    「未选择」「旧版预算」都不是新计划：分别沿用原提示与官方旧的单目标预算策略
    （旧配置迁移后为「旧版预算」，旧预算/倍率/预留/授权原样生效）。
    兼容旧式普通设置（尚未迁移的内存配置或旧版本保存的配置）：自动历练开启、
    仍选了具体的旧目标、而两种新清单都还是空的，就继续按旧倍率/预算/预留/授权执行。"""
    from src.daily_flow import consumption_plan as consumption
    return consumption.new_plan_active(config)


@dataclass(frozen=True)
class RunPolicy:
    cost: int | None
    runs: int
    budget: int | None
    reserve: int = 0  # 每场扣费后须保留的精力；0 与原行为相同
    # 结算页读不到余额。一键日常只按实际余额续战，因此不在结算页原地续战，每场退回入口核实。
    verify_each: bool = field(default=False, compare=False)

    @classmethod
    def read(cls, task, *, daily=False):
        from src.daily_flow import consumption_plan as consumption
        if daily and new_plan_active(task.config):
            # 新的消耗计划：实际场次与扣费序列由 run_training / 逐场余额决定；
            # 这里只给出不触发官方旧「预算/倍率」校验的宽松策略（预留仍按真实设置校验）。
            fee = cost(task)
            reserve = cls._reserve(task)
            mode = task.config.get(consumption.TRAIN_MODE_KEY)
            if mode == consumption.MODE_COUNT:
                entries = consumption.training_count_entries_from_config(task.config) or ()
                planned = sum(energy for _target, energy in entries)
                return cls(fee, AUTO_DAILY_RUNS, planned, reserve, True)
            if mode == consumption.MODE_ALL:
                return cls(30, AUTO_DAILY_RUNS, 30 * AUTO_DAILY_RUNS, reserve, True)
            return cls(fee, 1, fee, reserve, True)
        fee = cost(task)
        if not daily and not authorized(task):
            return cls(fee, 1, fee)  # 未授权不消费；场数设置不影响原有的战斗接手。
        if daily:
            # 一键日常不设场数：预算 0 只打一场，否则按预算能付的场数为上限，再由实际余额和预留逐场限制。
            budget = task.config.get(BUDGET, 180)
            if type(budget) is not int or not 0 <= budget <= 480:
                raise TrainingSkip('本轮精力预算设置无效')
            reserve = cls._reserve(task)
            if not budget:
                return cls(fee, 1, fee, reserve, True)
            return cls(fee, max(1, budget // fee) if fee else 1, budget, reserve, True)
        runs = task.config.get(RUNS, 1)
        budget = task.config.get(BUDGET, 0)
        if type(runs) is not int or not 1 <= runs <= 8 or type(budget) is not int or not 0 <= budget <= 480:
            raise TrainingSkip('连续挑战场数或精力预算设置无效')
        reserve = cls._reserve(task)
        if not budget:
            if runs != 1:
                raise TrainingSkip('连续挑战须填写本轮总精力预算')
            budget = fee
        return cls(fee, runs, budget, reserve)

    @staticmethod
    def _reserve(task):
        reserve = task.config.get(RESERVE, 0)
        if type(reserve) is not int or not 0 <= reserve <= RESERVE_MAX:
            raise TrainingSkip(f'预留精力设置无效（应为 0～{RESERVE_MAX}）')
        return reserve

    def allows(self, paid_rounds):
        return self.cost is not None and self.budget is not None and (paid_rounds+1)*self.cost <= self.budget

    def keeps_reserve(self, balance):
        """余额 balance 付本场费用后仍不低于预留。balance 须是已核实读数；预计值只能用来停止。"""
        return self.cost is not None and balance is not None and balance-self.cost >= self.reserve

    def remaining(self, paid_rounds, balance):
        """已付 paid_rounds 场、当前余额 balance 时，本轮从当前一场起最多还能付费的场数（场数、预算、预留取最严）。

        balance 为 None（未读到）时：预留为 0 只按场数和预算计；预留大于 0 时无法判断，返回 0。"""
        count = 0
        while paid_rounds+count < self.runs and self.allows(paid_rounds+count):
            if balance is None:
                if self.reserve:
                    break
            elif not self.keeps_reserve(balance-count*self.cost):
                break
            count += 1
        return count


@dataclass(frozen=True)
class CostEstimate:
    """运行前展示的消耗上限，不代表实际扣除。reason 非空时不作任何消费承诺。"""
    rate: str | None = None
    cost: int | None = None
    runs: int | None = None
    budget: int | None = None
    max_runs: int = 0
    max_energy: int = 0
    reason: str | None = None
    reserve: int = 0
    daily: bool = False  # 一键日常不设场数，只按预算显示
    summary: str | None = None

    def text(self):
        if self.summary:
            return self.summary
        if self.reason:
            return f'不消耗精力：{self.reason}'
        rate = '单倍' if self.rate == SINGLE else '双倍'
        if self.runs == 1 and self.budget == self.cost:
            plan = '单场'
        else:
            plan = f'预算 {self.budget}' if self.daily else f'计划 {self.runs} 场 · 预算 {self.budget}'
        tail = ('按实际余额、预算和预留逐场核对，每场结算核验后才继续' if self.daily
                else '实际以每场结算核对为准')
        text = (f'{rate} {self.cost} 精力/场 · {plan} · 本轮预计最多 {self.max_runs} 场、{self.max_energy} 精力'
                f'（上限，不是实际扣除；{tail}）')
        if self.reserve:
            text += f' · 预留 {self.reserve} 精力：入场前按已核实余额再限场数，扣费后余额不低于预留'
        return text


def estimate(config, *, daily=False):
    """按与实际执行相同的 RunPolicy 计算本轮最多付费场数和精力；只读配置，不触碰游戏。"""
    if daily:
        from src.daily_flow import consumption_plan as consumption
        if new_plan_active(config):
            mode = config.get(consumption.TRAIN_MODE_KEY)
            if mode == consumption.MODE_NONE:
                return CostEstimate(reason='未选择精力消耗方式；未选择不会自动历练。')
            if mode not in (consumption.MODE_COUNT, consumption.MODE_ALL):
                return CostEstimate(reason='历练精力消耗方式无效；请重新选择。')
            plan = consumption.training_plan(config)
            if not plan.ok:
                return CostEstimate(reason=plan.error or plan.text)
            return CostEstimate(reason=plan.text, summary=plan.text)
    target = training_options.selected(config, daily=daily)
    if daily and target == OFF:
        return CostEstimate(reason='历练未启用')
    if target not in TARGETS:
        return CostEstimate(reason='重案回顾目前不自动进入编队' if target == '永恒与瞬息' else '未选择可执行的分类和副本')
    if config.get(ALLOW) is not True:
        return CostEstimate(reason='未授权消耗精力（「允许消耗精力领奖」未开启）')
    holder = SimpleNamespace(config=config)
    if cost(holder) is None:
        return CostEstimate(reason='领取倍率无效，请重新选择')
    try:
        policy = RunPolicy.read(holder, daily=daily)
    except TrainingSkip as error:
        return CostEstimate(config.get(RATE), cost(holder), reason=str(error))
    rounds = 0
    while rounds < policy.runs and policy.allows(rounds):
        rounds += 1
    if not rounds:
        return CostEstimate(config.get(RATE), policy.cost, policy.runs, policy.budget,
                            reason='本轮精力预算低于单场费用，不入场' + ('' if daily else '；'+TAKEOVER_HINT))
    return CostEstimate(config.get(RATE), policy.cost, policy.runs, policy.budget, rounds, rounds*policy.cost,
                        reserve=policy.reserve, daily=daily)


def locked_detail(frame, hit):
    # 锁定原因会随危情等级和关卡条件变化，只核对详情版式与底部红色提示。
    if not (hit('training_return_enemy', 1415,306,1614,405,.86)
            and hit('training_return_preview', 1415,779,1607,860,.86)):
        return False
    b, g, r = frame[947:1025,1439:1884,:3].astype('int16').transpose(2,0,1)
    return ((r > 148) & (r-g > 78) & (r-b > 75)).sum() >= 120


def _difficulty(frame, task, hit, target, enter):
    from src.daily_flow.modules.training_level import read_levels, level_point
    levels = read_levels(frame, hit)
    if not levels:
        return Scene()
    selected, highest = levels
    if not (1 <= selected <= 6 and 1 <= highest <= 6):
        return Scene()
    if (selected > highest) != (enter is None):
        return Scene()
    def text(box):
        return ''.join(w.text for w in _read(task, frame, box)).replace(' ', '')
    if text((97,37,292,98)) != target:
        return Scene()
    expected = target+'·'+'一二三四五六'[selected-1]+'阶'
    if text((1432,88,1720,157)) != expected:
        return Scene()
    energy = _balance(task,frame,1623)
    if selected != highest:
        return Scene('difficulty',level_point(highest),energy,highest)
    return Scene('enter',enter,energy,highest)


def _entry_fee_ocr(frame, task):
    # 只在入场按钮已认准且原标价模板漏读时，用实际标价行补读。
    try:
        words = read_region_words(frame, task, 1587, 906, 1777, 956)
    except (RuntimeError, AttributeError):
        return False
    return re.fullmatch(r'消耗[:：]?[-−×x]?30', ''.join(words)) is not None


def _marker_readout(evidence):
    return ', '.join(f'{source}=({x},{y}),dx={x-960:+d}' for source, (x,y) in sorted(evidence.items())) or '无'


def _turn_tiles(frame):
    # Only scene background; no minimap, UID, chat or default character position.
    import cv2
    return tuple(cv2.resize(cv2.cvtColor(frame[y:b, x:r, :3], cv2.COLOR_BGR2GRAY),
                            ((r-x)//4, (b-y)//4), interpolation=cv2.INTER_AREA)
                 for x,y,r,b in ((390,155,770,395),(775,155,1155,395),(1160,155,1540,395)))


def _turn_witness(before, after):
    # Diagnostic only. Independent patches must agree before calling it movement.
    import cv2
    import numpy as np
    offsets = []
    if before is None or after is None:
        return '缺少可比较画面'
    for a,b in zip(before,after):
        if min(a.std(),b.std()) < 6:
            continue
        window = cv2.createHanningWindow((a.shape[1], a.shape[0]), cv2.CV_32F)
        (x,y), confidence = cv2.phaseCorrelate(a.astype('float32'), b.astype('float32'), window)
        if confidence >= .38 and abs(y) <= 3:
            offsets.append(4*x)
    if len(offsets) < 2:
        return '画面位移不确定（背景纹理或匹配不足）'
    center = float(np.median(offsets))
    agreeing = sum(abs(x-center) <= 8 for x in offsets)
    if agreeing < 2:
        return '画面位移不确定（各区域不一致）'
    if agreeing == len(offsets) and max(abs(x) for x in offsets) <= 4:
        return f'未见明显横移（估计 {center:+.0f}px，{agreeing} 区一致）'
    return f'画面横移估计 {center:+.0f}px（{agreeing} 区一致，不等同相机角度）'


def _same_view(before, after):
    # 只有无消费的导航按钮可容许少量位移，第三帧使用最新坐标。
    # 奖励标记坐标不参与 Scene 比较；同名指引的标记跳到别处时不算同一画面（#91）。
    if before is not None and after is not None and before.page == after.page and not steady(before, after):
        return False
    return before == after or bool(
        before and before.page in ('prep','list','travel') and before.point and after.point
        and replace(before, point=after.point) == after
        and max(abs(a-b) for a,b in zip(before.point,after.point)) <= 4)


def _retry_cta(frame, task):
    # 已由调用方确认「历练成功／获得／退出历练」；OCR只扫右侧按钮和其费用行。
    if frame[978:1005, 1092:1133, :3].mean() < 140:
        return None, None
    try:
        text = ''.join(read_region_words(frame, task, 1142,969,1288,1010))
        fee = ''.join(read_region_words(frame, task, 1138,918,1291,954))
    except (RuntimeError, AttributeError):
        return None, None
    if text == '再来一次' and re.fullmatch(r'消耗:?[-−]?30', fee):
        return (1214, 989), 30
    return None, None


def recognize(frame, task, hit, in_run=False, target=EXERCISE, *, edge_hit=None, marker_evidence=None, near_hint=None, glow=None, bright_key=None, plain_key=None,
              shape=None):
    if training_targets.indirect(hit):
        raise TargetUnavailable('没有副本直达按钮，未前往或追踪')

    def mark(name, x, y, r, b, threshold=.90):
        return hit('training_'+name, x, y, r, b, threshold)

    unknown = Scene()
    if target not in TARGETS:
        return unknown
    if mark('done', 838,185,1090,296,.84):
        leave = mark('exit', 601,936,809,1037,.83)
        if leave and mark('got', 895,253,1033,333):
            retry_point, label_cost = _retry_cta(frame, task) if in_run else (None, None)
            return Scene('result', leave, double_badge=bool(mark('double', 575,410,687,492,.84)),
                         retry_point=retry_point, retry_label_cost=label_cost)
        return unknown
    if mark('payout', 438,246,701,351):
        confirm = mark('confirm', 1040,711,1223,813,.83)
        if not (confirm and mark('confirm_text', 513,337,1039,415)
                and mark('x1', 673,439,963,521,.85) and mark('x2', 669,567,1004,669,.85)):
            return unknown
        texts = [tuple(w.text.lower() for w in _read(task, frame, roi))
                 for roi in ((761,451,941,508),(763,585,1013,640))]
        if texts != [('x30获取奖励',),('x60获取2倍奖励',)]:
            return unknown
        energy = _balance(task, frame, 1742)
        if energy is None or frame[746:780, 1028:1070, :3].mean() < 165:
            return unknown
        def radio(key, y):
            return mark(key, 1284,y-26,1345,y+26,.91)
        one, two = radio('selected',477), radio('selected',611)
        # 亮暗空圈取决于悬停位置，不由行号决定。每行仍要求模板与圆心状态一致。
        empty1 = radio('clear1',477) or radio('clear',477)
        empty2 = radio('clear',611) or radio('clear1',611)
        # 模板之外核对圆心亮点。切换动画中两行同时亮或都暗时不给出确认目标。
        def dots(y):
            return (frame[y-5:y+6, 1309:1320, :3].min(axis=2) > 93).sum()
        if one and not two and empty2 and not empty1 and dots(477) >= 45 and dots(611) < 10:
            return Scene('single', confirm, energy, alternate=empty2)
        if two and not one and empty1 and not empty2 and dots(611) >= 45 and dots(477) < 10:
            return Scene('double', confirm, energy, alternate=empty1)
        return unknown

    if hit('combat_clock',870,140,999,214,.74):
        # 计时器仍在而目标或右侧 HUD 暂时漏检，不接管交互。
        return Scene('battle') if combat.training_visible(frame, hit) else unknown
    key = (mark('interact', 896,504,986,628,.81) or mark('reward_f',896,504,986,628,.85)
           or plain_key is not None and plain_key())
    if key and mark('take', 1021,505,1223,630,.84):
        return Scene('reward_prompt')
    if in_run:
        if key:
            return unknown
        view = observe_reward_marker(frame, hit, edge_hit, marker_evidence, near_hint=near_hint, glow=glow,
                                     bright_key=bright_key, shape=shape)
        if view.reward_marker is not None:
            x, y = view.reward_marker
            try:
                words = read_region_words(frame, task, x-40, y+14, x+40, y+54)
                distance = re.fullmatch(r'([0-9]{1,3})m', ''.join(words), re.IGNORECASE)
                if distance:
                    if int(distance[1]) >= 100:  # 同屏的远处任务也标着米数
                        return Scene()
                    view = replace(view, reward_distance=int(distance[1]))
            except (RuntimeError, AttributeError):
                pass  # 无距离读数时仍复核标记，不将未知判定为近点。
        if view.reward_distance is not None and view.reward_distance > 5 and watching(frame):
            return unknown
        return view
    if key and mark('start', 1021,505,1223,630,.86):
        return Scene('open_prompt')
    fee = mark('fee',1553,877,1808,964)
    enter = mark('enter',1525,950,1817,1035,.83)
    if fee or (enter and _entry_fee_ocr(frame, task)):
        return _difficulty(frame,task,hit,target,enter) if enter else unknown
    if locked_detail(frame, hit):
        return _difficulty(frame,task,hit,target,None)
    return unknown if key else training_targets.recognize(frame, task, hit, target, bright_key=bright_key)


def wait_for_clock(hit):
    """演出中也要看倒计时，避免提前去找奖励。"""
    if hit('combat_clock', 870, 140, 999, 214, .74):
        return '计时仍在，已松键等候战斗提示恢复'


def _confirm_reward(journal, receipt, plan, label, *, check_budget, submit, wait, hold=None, charge=None):
    """Submit one already validated choice; an unknown result keeps the pending record.

    hold 在提交前按记录标识占用共享额度，charge 在核验到账后入账（#374）；都只在有共享预算时起作用。"""
    token = journal.begin(plan)
    if not token:
        raise RuntimeError('未取得领取记录')
    try:
        check_budget()
        if hold is not None:
            hold(token)
        receipt.submitted = True
        submit()
        result = wait({'result'}, 14)
        if charge is not None:
            charge(token)
        journal.confirm(token, f'{label}提交后连续两帧历练成功、获得和退出按钮，未核对库存或剩余精力')
        receipt.verified = True
    except Exception:
        journal.mark_uncertain(token, f'{label}领取结果未明，不重试')
        raise
    return result


def execute(task, native, lease, journal, sample, guard, *, target=EXERCISE, receipt=None,
            direct_only=False, turn_probe=None, measure_turn=None, expected_energy=None, from_restart=False,
            retry_next=False, reserve=0, on_entry=None, remaining_authorization=None, auto_rate=False, single_only=False,
            charge_limit=None, reentered=False):
    if target not in TARGETS:
        raise RuntimeError('未选择可执行的历练目标')
    if receipt is None:
        receipt = TrainingReceipt()
    if receipt.submitted:
        raise RuntimeError('本轮已有历练领奖提交，不再重复')
    picked = [False]
    raw_sample = sample

    def sample(reward=False):
        try:
            return raw_sample(reward)
        except TargetUnavailable as error:
            if picked[0]:
                raise
            raise TrainingSkip(str(error)) from error  # 未在本项列表点击后出现：来源不明，不算本项不可用
    # 入场只要求能付最低倍率。次数消耗另有每场上限，战后仍需核对入场时的余额。
    limit = 30 if auto_rate else cost(task)
    if charge_limit is not None and not auto_rate:
        limit = charge_limit
    all_energy = auto_rate and charge_limit is None
    allowed = authorized(task)
    shared = reward_budget.shared_resource(task, 'energy') if direct_only else None
    if remaining_authorization is None:
        remaining_authorization = 60 if auto_rate and not single_only else limit

    reward = False
    search_pages = {'reward_world', 'reward_search_world'}
    search = SearchBudget()  # 本场战后补找共用；下一场重新调用 execute 时重算
    near = NearBudget()  # 本场近点对齐共用；重入近点不重置，下一场重算

    def wait(accepted, timeout=10, *, allow_final_step=False, search_fallback=False, search_edge=None, allow_unread_search=False,
             reason='未确认历练下一步，停止操作'):
        until = monotonic()+timeout
        last = None
        stable_world = False
        while monotonic() < until:
            guard()
            view = sample(reward)
            if view.page == 'result' and 'result' in accepted:
                # 成功过场中角标可能稍晚出现。缺少角标本身不能证明单倍到账。
                if limit == 30 and view.double_badge:
                    raise RuntimeError('单倍提交后出现双倍标记，需人工核对')
                if limit == 60 and not view.double_badge:
                    view = Scene()
            if view.page in accepted and _same_view(last, view):
                return view
            stable_world = ((view.page in (search_pages if search_fallback else {'reward_world'})
                             or (search_fallback and view.page == search_edge))
                            and _same_view(last, view))
            last = view
            task.sleep(.08)
        if (allow_final_step or search_fallback) and stable_world:
            return last
        if allow_unread_search and last is not None and (last.page in search_pages | {'unknown', search_edge}
                                                         or last.page in accepted):
            # 未读清，或指引只出现一帧（如转向后由屏边变为画内）：仅交给原地重读，不授权输入。
            return Scene()
        if direct_only and not receipt.entered:
            raise TrainingSkip(reason)
        raise RuntimeError(reason)

    def can_pay():
        # 次数消耗的 60 场和自动倍率下一场的 60/30 都按实读余额改 limit；不拿旧配置费率再比一次。
        return allowed and authorized(task) and (auto_rate or charge_limit is not None or cost(task) == limit)

    def check_budget():
        guard()
        if not can_pay():
            raise RuntimeError('未授权消耗精力或领取倍率变化，已停止')

    def check_shared(balance):
        if shared is None or not can_pay():
            return
        if reward_budget.shared_resource(task, 'energy') is not shared:
            raise RuntimeError('共享精力预算已变化，已停止历练')
        if shared.available(balance=balance, authorized=remaining_authorization) < limit:
            reason = shared.blocked(limit, balance=balance, authorized=remaining_authorization)
            if receipt.entered:
                raise RuntimeError(reason)
            raise LimitReached(reason)

    def skip(reason, kind=TrainingSkip):
        if direct_only:
            raise kind(reason)
        return reason

    def below_reserve(energy):
        # 只在余额够付单场、扣费后低于预留时成立；预留 0 时恒为否，原有判断不变。
        return bool(reserve) and energy is not None and limit <= energy < limit+reserve

    def reserve_reason(energy, action, kind='读到余额'):
        return f'{kind} {energy}，扣除本场 {limit} 后低于预留 {reserve}，{action}'

    def send(view, paid=False):
        check = check_budget if paid else guard
        check()
        journal.assert_clear()
        fresh = sample(reward)
        if view.page == fresh.page == 'result':
            fresh = replace(fresh, retry_point=None, retry_label_cost=None)
        if not _same_view(view, fresh):
            raise RuntimeError('历练目标已变化，未发送')
        view = fresh
        if view.page == 'scroll':
            if target != '腐化实验':
                raise TrainingSkip('列表与所选目标不符')
            native.training_scroll(view.point, check)
            task.sleep(.40)
        elif view.page in ('single', 'double'):
            y = 477 if limit == 30 else 611
            if not view.alternate or not (1284 <= view.alternate[0] <= 1345 and abs(view.alternate[1]-y) <= 12):
                raise RuntimeError('未确认目标倍率的未选中圆点')
            native.click_client('training_'+view.page, view.alternate, check)
        elif view.point:
            native.click_client('training_'+view.page, view.point, check)
        elif view.page in ('open_prompt','reward_prompt'):
            native.activity_keys(('f',), .06, check)
        else:
            raise RuntimeError('没有可执行的历练动作')
        task.sleep(.06)

    calibrated = turn_rate.TURN.known if measure_turn is None else None

    def check_turn(check):
        """本场头一次要转视角前，站着核对转角。刚核对过返回 True：过了几秒，手上的画面旧了，要重新看过再决定转不转。"""
        nonlocal calibrated
        if calibrated is not None:
            return False
        calibrated = bool(measure_turn(check))
        return True

    def search_limit(last, why=None):
        why = why or search.exhausted() or f'累计补找达到 {SECONDS_CAP:.0f} 秒'
        summary = search.summary(last.page)
        task.info_set('历练补找', f'{why}；{summary}')
        return RuntimeError(f'原地补找达到上限（{why}），未找到奖励；{summary}，未移动或领奖')

    def search_reward(view, routes, direction, *, initial=False, turn_cap=None):
        # Same-direction, stationary bounded search. Relative mouse units are
        # not a heading; reaching the limit does not prove a full revolution.
        # 同一场的首次搜索和退回搜索共用 search 的转向、回中、轮次和累计用时上限。
        side = 'left' if direction.startswith('left') else 'right'
        fallback_edge = 'reward_' + side + '_edge'
        candidates = routes if initial else routes - {fallback_edge}
        fallback = search_pages if initial else search_pages | {fallback_edge}
        sweep_direction = side + ('_small' if direction.endswith('_small') else '_far')
        divisor = 1
        if turn_cap:
            suffix, divisor = turn_cap
            sweep_direction = side + suffix
        start = monotonic()
        until = start + max(0., SECONDS_CAP - search.spent)
        previous = view
        rereading = False
        last = view
        try:
            while not search.exhausted() and monotonic() < until:
                check_budget()
                journal.assert_clear()
                fresh = sample(reward)
                last = fresh
                search.saw(fresh.page)
                if monotonic() >= until:
                    break
                if fresh.page in candidates and _same_view(previous, fresh):
                    search.reason = f'连续两帧确认 {fresh.page}，交给接近流程'
                    task.info_set('历练导航', f'累计补找 {search.turns} 次后看到宝箱')
                    return fresh
                if fresh.page not in candidates | fallback | {'unknown'}:
                    search.reason = f'离开战后画面：{fresh.page}'
                    task.info_set('历练补找', search.summary(fresh.page))
                    raise RuntimeError(f'补找期间离开战后画面：{fresh.page}，未继续转动')
                # 未知画面不发输入，等待重新确认；两种已识别大世界属于同一状态，
                # 不因边缘提示闪现就在补找前中断。
                if fresh.page not in fallback or previous.page not in fallback:
                    if conflicting(previous, fresh):
                        search.reason = '相邻两帧奖励方向相反，原地补读'
                    elif fresh.page in candidates:
                        search.reason = f'{fresh.page} 仅一帧，等待复现'
                    elif fresh.page == 'unknown':
                        search.reason = '画面未读清，原地补读'
                    if fresh.page == 'unknown' and not rereading:
                        task.info_set('历练导航', '转动后暂未读清，原地补读，不退出搜寻')
                        rereading = True
                    previous = fresh
                    task.sleep(.08)
                    continue
                if rereading:
                    task.info_set('历练导航', '已重新确认战后画面，沿原方向继续搜寻')
                    rereading = False
                began = monotonic()
                if check_turn(check_budget):
                    took = monotonic()-began        # 核对的几秒不算补找用时
                    start, until, previous = start+took, until+took, Scene()
                    continue
                search.before_turn(fresh, divisor)
                if search.exhausted():
                    break
                search.reason = f'{fresh.page}，沿 {sweep_direction} 原地补找'
                outcome = (native.training_turn(sweep_direction, check_budget, divisor=divisor)
                           if divisor > 1 else native.training_turn(sweep_direction, check_budget))
                search.after_turn(outcome)
                if initial and outcome == 'turned':
                    task.info_set('历练导航', f"未见奖励标记，原地向右搜索 {search.turns}/{TURN_CAP}")
                if turn_probe is not None:
                    turn_probe(f"第 {search.rounds} 轮补找 · 累计 {search.turns}/{TURN_CAP} {sweep_direction} {outcome}")
                previous = Scene()
                task.sleep(.16 if outcome == 'turned' else .06)
        finally:
            search.spent += monotonic() - start
        raise search_limit(last)

    def nearby_reward(view):
        # 只跟踪当前帧可见的同一个领奖标记。A、D 分别计数，近点独立计数。
        # 同一场重入沿用 near 的次数与用时；锚点、阻断与丢标计时只属于本次进入。
        near.entries += 1

        def movement(v):
            if v.page not in ('reward_walk','reward_adjacent') or v.reward_marker is None:
                return None
            dx = v.reward_marker[0]-960
            if abs(dx) < (NEAR_WIDE_PX if near.crossings else 65):
                return 'w'
            if abs(dx) <= 295:
                return 'd' if dx > 0 else 'a'
            return None

        def close(a, b, limit):
            return max(abs(p-q) for p,q in zip(a,b)) <= limit

        def continuous(v):
            # 与本次进入最近一次连续确认的位置比对；跳到别处的标记不授权移动或转向。
            # 只有刚做过横移或对准转向、其后每帧都看得到标记时，才容许横坐标大幅变化；
            # 前进之后或中间丢过标记都要核对横纵两向。无标记的屏边提示无法比对。
            if anchor is None or v.reward_marker is None:
                return True
            dx, dy = (abs(a-b) for a,b in zip(v.reward_marker, anchor))
            return dy <= NEAR_REACQUIRE[1] and (lateral_shift or dx <= NEAR_REACQUIRE[0])

        def same_target(v):
            return movement(v) if continuous(v) else None

        def jump():
            """按住 W 跳，途中丢标、偏离或靠近就松键。交互仍由外层重新确认。"""
            first = True

            def release():
                nonlocal first
                journal.assert_clear()
                if first:
                    first = False
                    jump_forward(native, check_budget, task.log_info, SLANT if near.jumps else 0)
                    near.jump_at = distance
                    near.jumps += 1
                    return False
                seen = sample(True)
                return (same_target(seen) != 'w' or seen.reward_recovered or seen.reward_distance is None
                        or not 5 < seen.reward_distance <= distance)
            native.activity_keys(('w',), min(LAND, (distance-3)/SPEED), check_budget, release_when=release)

        active_pages = {'reward_walk','reward_adjacent','reward_prompt','reward_world',
                        'reward_search_world','unknown',*TURNS}
        start = monotonic()
        next_step = start
        previous = view
        last = view
        lost_since = None
        anchor = view.reward_marker if movement(view) else None
        anchor_distance = view.reward_distance if anchor else None
        nearest = None
        pending = None      # 上一个移动：(键, 移动前标记, 移动前距离)，待新帧核验
        lateral_shift = False   # 刚横移或对准转向且其后未丢标：容许横坐标跳动
        blocked = {}        # 本次进入内不再重复的键及原因
        stalls = {'a': 0, 'd': 0, 'w': 0, 'turn': 0}
        exit_reason = '达到阶段时限'
        try:
            while near.spent + monotonic() - start < NEAR_SECONDS:
                check_budget()
                journal.assert_clear()
                fresh = sample(True)
                last = fresh
                if fresh.reward_marker is None:
                    lateral_shift = False  # 中间丢标：重现的标记须回到原位附近
                if fresh.page == 'reward_prompt':
                    if previous.page == 'reward_prompt':
                        return fresh  # 交给已有交互流程，发送 F 前还会再核对一帧
                    # 单帧提示只中断移动，不按 F，也不据此继续走。
                    task.info_set('历练导航', f'{near.stage}：交互提示仅一帧，暂停移动复核')
                    lost_since = None
                    previous = fresh
                    task.sleep(.10)
                    continue
                if fresh.page not in active_pages:
                    exit_reason = '战后页面已变化'
                    break
                if (fresh.page in TURNS and previous.page == fresh.page
                        and continuous(fresh) and continuous(previous)
                        and (fresh.reward_marker is None) == (previous.reward_marker is None)
                        and (fresh.reward_marker is None or close(fresh.reward_marker, previous.reward_marker, 42))):
                    # 连续两帧同一方向提示：目标已离开近点范围，交回对准转向与有界补找。
                    if near.handoffs >= NEAR_HANDOFF_CAP:
                        exit_reason = f'已交回转向 {near.handoffs} 次，目标仍反复离开近点'
                        break
                    near.handoffs += 1
                    task.info_set('历练导航', f'{near.stage}：宝箱已离开近处，重新对准')
                    return fresh
                direction = same_target(fresh) if movement(fresh) else None
                if direction:
                    lost_since = None
                elif lost_since is None:
                    lost_since = monotonic()
                    task.info_set('历练导航', f'{near.stage}：暂未确认同一领奖标记，原地补读')
                elif monotonic()-lost_since >= NEAR_LOST:
                    exit_reason = f'连续 {NEAR_LOST:.0f} 秒未重获同一领奖标记'
                    break
                if not (direction and direction == movement(previous)
                        and close(fresh.reward_marker, previous.reward_marker, 42)):
                    previous = fresh  # 丢标、歧义、换位或 F 仅出现一帧时只补读，不走。
                    task.sleep(.10)
                    continue
                marker, distance = fresh.reward_marker, fresh.reward_distance
                pair_jump = (distance is not None and previous.reward_distance is not None
                             and abs(distance-previous.reward_distance) > NEAR_JUMP_M)
                anchor_jump = (distance is not None and anchor_distance is not None
                               and abs(distance-anchor_distance) > NEAR_JUMP_M)
                if pair_jump or anchor_jump:
                    # 读数跳变不作近点或越过的证据，本对帧不移动，以新读数重新起算。
                    task.info_set('历练导航', f'{near.stage}：距离读数跳变 {anchor_distance}→{distance} 米，暂停复核')
                    anchor_distance = None if pair_jump else distance
                    nearest = None
                    previous = fresh
                    task.sleep(.10)
                    continue
                if pending is not None:
                    key, before, before_distance = pending
                    pending = None
                    dx0, dx1 = before[0]-960, marker[0]-960
                    flipped = direction in ('a','d') and dx0*dx1 < 0
                    if key in ('a','d') and flipped:
                        near.crossings += 1
                        task.info_set('历练导航', f'{near.stage}：横移跨过目标，改为放宽正前方容差并小幅对准转向')
                    elif key == 'turn' and flipped:
                        near.aim_divisor = min(16, near.aim_divisor*2)
                    elif key in ('a','d','turn') and abs(dx1) > abs(dx0)+NEAR_GROW_PX:
                        blocked[key] = f'{key} 后偏差由 {dx0:+d} 增至 {dx1:+d}'
                    elif key == 'w' and None not in (distance, nearest) and distance > nearest:
                        blocked[key] = f'前进后距离由 {nearest} 增至 {distance} 米，疑似越过目标'
                    # 前进时标记本就可能原位不动，只有两次都读到且相同的距离才算无进展；
                    # 横移以标记横坐标为证据，距离缺失不额外作证。
                    same_distance = (distance == before_distance if key in ('a','d','turn')
                                     else None not in (distance, before_distance) and distance == before_distance)
                    if close(marker, before, NEAR_STALL_PX) and same_distance:
                        stalls[key] += 1
                        if stalls[key] >= NEAR_STALL_CAP:
                            blocked[key] = f'{key} 连续 {stalls[key]} 次无进展'
                    else:
                        stalls[key] = 0
                if distance is not None:
                    nearest = distance if nearest is None else min(nearest, distance)
                    if near.jump_at is not None and distance == previous.reward_distance and distance <= near.jump_at-5:
                        near.jumps, near.jump_at = 0, None
                anchor, anchor_distance = marker, distance
                lateral_shift = False
                if (near.stage == '开始对齐' and distance is not None
                        and previous.reward_distance is not None
                        and max(distance, previous.reward_distance) <= 5):
                    near.stage = '近点补位'
                    near.steps = {'a': 0, 'd': 0}
                    near.crossings = 0
                    near.spent, start = 0., monotonic()
                    task.info_set('历练导航', '已确认距奖励点不超过 5 米，左右次数独立重新计数')
                    direction = movement(fresh)
                # 跨过目标后不再同幅度来回横移，改用已有的小幅视角转向把标记拉回正前方。
                action = 'turn' if direction in ('a','d') and near.crossings else direction
                jumping = (action == 'w' and action in blocked and stalls['w'] >= NEAR_STALL_CAP and near.jumps < 2
                           and near.stage == '开始对齐' and not fresh.reward_recovered and not previous.reward_recovered
                           and distance is not None and distance == previous.reward_distance == nearest and distance > 5)
                if action in blocked and not jumping:
                    exit_reason = f'{blocked[action]}，停止重复原方向'
                    break
                if (action == 'w' and near.advances >= 36 or action in near.steps and near.steps[action] >= 5
                        or action == 'turn' and near.aims >= NEAR_AIM_CAP):
                    exit_reason = f'{action} 已达本场上限'
                    break
                if monotonic() >= next_step:
                    if action == 'turn' and check_turn(check_budget):
                        previous = Scene()
                        continue
                    pending = (action, marker, distance)
                    lateral_shift = action != 'w'
                    if action == 'turn':
                        side = 'right' if marker[0] > 960 else 'left'
                        divisor = near.aim_divisor
                        search.before_turn(fresh, divisor)
                        outcome = native.training_turn(side+'_small', check_budget, divisor=divisor)
                        search.after_turn(outcome, aimed=True)
                        if outcome == 'turned':
                            near.aims += 1
                            near.aim_walks = 0
                            task.info_set('历练导航', f'{near.stage}：小幅对准转向 {near.aims}/{NEAR_AIM_CAP}'
                                                      f'（1/{divisor}）')
                        else:
                            pending, lateral_shift = None, False  # 只移动了鼠标，画面比较基准不变
                        if search.exhausted():
                            exit_reason = f'补找预算已用尽：{search.exhausted()}'
                            break
                        next_step = monotonic()+.24
                    elif action == 'w':
                        if jumping:
                            jump()
                            del blocked['w']
                        else:
                            native.activity_keys(('w',), .12, check_budget)
                        near.advances += 1
                        near.aim_walks += 1
                        if near.aim_walks >= NEAR_AIM_RENEW:
                            near.aims = 0
                        next_step = monotonic()+.24
                        if near.advances == 1 or near.advances % 5 == 0:
                            task.info_set('历练导航', f'{near.stage}：对齐后向前 {near.advances}/36；距离 {distance} 米')
                    else:
                        native.activity_keys((direction,), .12, check_budget)  # 驱动只接受 0.12 秒单键 A/D
                        near.steps[direction] += 1
                        task.info_set('历练导航', f'{near.stage}：{"右" if direction == "d" else "左"}移 '
                                                  f'{near.steps[direction]}/5；等待 F 领取')
                        next_step = monotonic()+2
                    previous = Scene()
                    task.sleep(.10)
                    continue
                previous = fresh
                task.sleep(.10)
        finally:
            near.spent += monotonic() - start
        raise RuntimeError(f'近点横移或前进未确认领奖：{near.stage}，末帧={last.page}，'
                           f'原因={exit_reason}，标记={last.reward_marker}，距离={last.reward_distance}，'
                           f'左={near.steps["a"]}/5，右={near.steps["d"]}/5，向前={near.advances}/36，'
                           f'跨过={near.crossings}，对准转向={near.aims}/{NEAR_AIM_CAP}，进入近点={near.entries} 次，交回转向={near.handoffs} 次；未领奖')

    def approach(view, walk, prompt):
        routes = {walk,prompt}
        if reward:
            routes.update(TURNS)
            routes.add('reward_adjacent')
        if view.page not in routes:
            return view
        moves = turns = recentered = 0
        last_walk = None
        turned_after_walk = False
        # 战后第一次接近前还没有转过：下一帧丢标时，也按指引所在一侧原地重读、继续补找。
        recent_turn = (TURNS.get(view.page, 'right_far'), monotonic()) if reward else None
        last_motion = None
        turn_cap = None
        overshoots = 0
        last_edge, edge_streak = None, 0
        settling = reward  # 当前 view 是战后首读、补找、转向后窗口或重读确认的，确认后尚未发输入

        def reread(seed=None):
            # 转向后的短窗口内没有连续两帧同一指引（短暂丢标、屏边转入画面、方向切换只得一帧），
            # 或确认后的下一帧又变了（seed 为该新帧，计作第一帧）。
            # 只原地取新帧，不发输入；连续两帧同一指引且标记位置相近才交回接近流程。
            # 不开新轮、不沿旧方向转动，用时计入同一场补找累计用时；指引反复变化时重读到该时限为止。
            # 自第一帧丢标起持续 REREAD_SECONDS 以上，才交给同一场有界补找。
            search.rereads += 1
            search.reason = '转向后指引未连续确认，原地重读'
            task.info_set('历练导航', '转向后指引未连续确认，原地重读，不转动')
            start = monotonic()
            until = start + max(0., SECONDS_CAP - search.spent)
            previous = fresh = Scene()
            lost, lost_since = 0, None
            if seed is not None:
                previous = fresh = seed
                if seed.page in search_pages | {'unknown'}:
                    lost, lost_since = 1, start
            try:
                while not search.exhausted() and monotonic() < until:
                    check_budget()
                    journal.assert_clear()
                    fresh = sample(reward)
                    search.saw(fresh.page)
                    if monotonic() >= until:
                        # 取帧在时限前开始、时限后才返回：该帧不再算确认，按同场时限停手（PR #96 审查）。
                        search.reason = '同场补找时限内未连续确认指引'
                        break
                    if fresh.page in routes and _same_view(previous, fresh):
                        search.reason = f'转向后原地重读，连续两帧确认 {fresh.page}'
                        task.info_set('历练导航', '转向后重新看到宝箱')
                        return fresh
                    if fresh.page not in routes | search_pages | {'unknown'}:
                        search.reason = f'重读时离开战后画面：{fresh.page}'
                        task.info_set('历练补找', search.summary(fresh.page))
                        raise RuntimeError(f'转向后重读时离开战后画面：{fresh.page}，未继续移动')
                    if fresh.page in search_pages | {'unknown'}:
                        lost += 1
                        if lost == 1:
                            lost_since = monotonic()
                    else:
                        lost = 0
                    if lost >= 2 and monotonic() - lost_since >= REREAD_SECONDS:
                        search.reason = '转向后持续丢标，交给原地补找'
                        return Scene()
                    if fresh.page in routes:
                        search.reason = (f'{previous.page}→{fresh.page}，相邻两帧方向相反，原地重读'
                                         if conflicting(previous, fresh) else
                                         f'{fresh.page} 未连续确认，原地重读')
                    previous = fresh
                    task.sleep(.08)
            finally:
                search.spent += monotonic() - start
            raise search_limit(fresh)

        for _ in range(42):
            turned_direction = None
            if reward and (view.page in ('reward_world','reward_adjacent')
                           or (view.page == walk and view.reward_marker is not None)):
                view = nearby_reward(view)
                if view.page == prompt:
                    return view
                # 近点交回稳定的方向提示。画内目标沿用过冲记录，换边时按已有规则减半回转；
                # 只剩屏边提示说明已走过或偏离较多，旧转幅不再适用。
                # 记下交回方向：下一帧短暂丢标时走原地补读与有界补找，而不是判为页面变化。
                last_walk, turned_after_walk = None, False
                settling = False
                recent_turn = (TURNS[view.page], monotonic())
                if view.page.endswith('_edge'):
                    last_motion = turn_cap = None
                last_edge, edge_streak = None, 0
                continue
            if view.page == prompt:
                return view
            check = check_budget if reward else guard
            check()
            journal.assert_clear()
            fresh = sample(reward)
            if not _same_view(view, fresh):
                # 接近过程中 F 提示可能恰好出现，取消原移动，先确认新状态。
                if (reward and settling and recent_turn and fresh.page != prompt
                        and fresh.page in routes | search_pages | {'unknown'}):
                    # 转向后刚确认的指引在下一帧又变了（丢标、屏边与画内来回、标记跳位）：回到原地重读。
                    # 已由新帧确认的方向取代转向前的旧方向，持续丢标后的补找也朝确认的一侧。
                    if view.page in TURNS:
                        recent_turn = (TURNS[view.page], recent_turn[1])
                    view = reread(fresh)
                    if view.page in search_pages | {'unknown'}:
                        search.open_round('确认指引后持续丢标')
                        task.info_set('历练导航', f'确认指引后持续丢标，第 {search.rounds} 轮原地补找')
                        view = search_reward(view, routes, recent_turn[0], turn_cap=turn_cap)
                        last_motion = None
                        last_edge, edge_streak = None, 0
                    continue
                if reward and fresh.page in search_pages | {'unknown'} and recent_turn:
                    search.open_round('接近前短暂丢标')
                    task.info_set('历练导航', '接近前短暂丢标，继续原地补找')
                    view = search_reward(fresh, routes, recent_turn[0], turn_cap=turn_cap)
                    last_motion = None
                    last_edge, edge_streak = None, 0
                    continue
                if fresh.page not in routes and fresh.page not in ('unknown','world'):
                    raise RuntimeError('接近目标时页面变化，停止移动')
                view = wait({prompt} if fresh.page == prompt else routes, 3)
                continue
            if reward and search.spent >= SECONDS_CAP:
                # 补找与重读的用时已达同场上限：不再按此前确认的指引前进或转向。
                search.reason = '同场补找时限已到，未继续移动'
                raise search_limit(fresh)
            if view.page == walk and moves < 18:
                native.activity_keys(('w',), .12, check)
                if moves == 0:
                    task.info_set('历练导航', '走向奖励' if reward else '走向历练入口')
                moves += 1
                last_edge, edge_streak = None, 0
                last_walk = monotonic()
                turned_after_walk = False
            elif reward and view.page in TURNS and turns < 12:
                if check_turn(check):
                    continue
                requested = TURNS[view.page]
                side = requested.split('_', 1)[0]
                marker = fresh.reward_marker
                confirmed = (view.reward_marker is not None and marker is not None
                             and max(abs(a-b) for a,b in zip(view.reward_marker,marker)) <= 64)
                if last_motion is not None and last_motion[0] != side:
                    if not confirmed:
                        # 一帧换边或仅屏边提示不能证明真实目标越过中心。
                        if marker is not None:
                            view = fresh
                        task.sleep(.08)
                        continue
                    if overshoots >= 4:
                        raise RuntimeError('已完成 4 次过冲回转，目标仍不稳定，未领奖')
                    overshoots += 1
                    turn_cap = (last_motion[1], last_motion[2]*2)
                    last_motion = None  # 回中或边缘重试不重复累计同一次过冲。
                    task.info_set('历练导航', f'奖励标记确认换边，过冲 {overshoots}/4，按上一转幅度的一半回转')
                divisor = 1
                actual = requested
                if turn_cap is not None:
                    suffix, divisor = turn_cap
                    actual = side + suffix
                search.before_turn(fresh, divisor)
                if search.stills >= STILL_CAP:
                    search.reason = f'{view.page} 持续不变'
                    raise search_limit(fresh)
                outcome = (native.training_turn(actual, check, divisor=divisor)
                           if divisor > 1 else native.training_turn(actual, check))
                if outcome in ('turned', 'recentered', 'edge_retry'):
                    search.after_turn(outcome, aimed=True)
                if outcome == 'turned':
                    turns += 1
                    turned_direction = actual
                    if confirmed:
                        last_motion = (side, actual[len(side):], divisor)
                    elif last_motion is not None and last_motion[0] == side:
                        last_motion = (side, actual[len(side):], divisor)
                    recent_turn = (turned_direction, monotonic())
                    if view.page.endswith('_edge'):
                        edge_streak = edge_streak + 1 if last_edge == view.page else 1
                        last_edge = view.page
                    else:
                        last_edge, edge_streak = None, 0
                    if turn_probe is not None:
                        turn_probe(f'{turns}/12 {actual} turned · 步幅 1/{divisor}')
                elif outcome == 'recentered':
                    recentered += 1
                    if turn_probe is not None:
                        turn_probe(f'回中 {recentered} 次 · 转向 {turns}/12 {actual} recentered · 步幅 1/{divisor}')
                if outcome == 'turned':
                    if turned_after_walk:
                        last_walk = None
                    turned_after_walk = True
                else:
                    last_walk = None
                if outcome == 'edge_retry':
                    task.info_set('历练导航', f'鼠标已到边缘，重新识别奖励方向 {turns}/12')
                elif outcome == 'recentered':
                    task.info_set('历练导航', f'鼠标回中 {recentered} 次，独立计数；已转向 {turns}/12')
                else:
                    direction = '右' if 'right' in TURNS[view.page] else '左'
                    mode = ('屏边大转向' if view.page.endswith('_edge') else
                            '远端大转向' if view.page.endswith('_far') else '对准微调')
                    task.info_set('历练导航', f'奖励在{direction}侧，{mode} {turns}/12')
            else:
                break
            task.sleep(.06)
            can_step = (reward and last_walk is not None and monotonic()-last_walk <= 2)
            direction = turned_direction
            if direction is None and recent_turn and monotonic() - recent_turn[1] <= 2:
                direction = recent_turn[0]
            # Keep the short final approach from a just-confirmed centered box.
            # An off-center target lost after a turn uses in-place reacquisition.
            can_search = reward and direction is not None and (turned_direction is not None or not can_step)
            view = wait(routes, .64 if can_search else 3, allow_final_step=can_step,
                        search_fallback=can_search, allow_unread_search=can_search,
                        reason='未确认目标指引或交互提示，停止移动')
            if can_search and view.page in search_pages | {'unknown'}:
                view = reread()
            settling = can_search
            same_edge_stalled = edge_streak >= 4 and view.page == last_edge
            if can_search and (view.page in search_pages | {'unknown'} or same_edge_stalled):
                last_walk = None
                reason = '同侧屏边提示持续，未找到画内奖励' if same_edge_stalled else '转向后丢失奖励指引'
                search.open_round(reason)
                task.info_set('历练导航', f"{reason}，第 {search.rounds} 轮原地补找")
                view = search_reward(view, routes, direction, turn_cap=turn_cap)
                last_motion = None
                last_edge, edge_streak = None, 0
        raise RuntimeError('接近目标未完成，未继续移动')

    journal.assert_clear()
    starts = {'prep','scroll','list','travel','gate_walk','open_prompt','difficulty','enter','battle'}
    if expected_energy is not None:
        starts.add('world')
    view = wait({'battle'} if from_restart else starts, 6)
    until = monotonic()+ENTRANCE_WAIT
    while view.page == 'world' and monotonic() < until:  # 只有续战接受大世界：退出后先看到它，入口提示随后才出现
        view = wait(starts, 6)
    if direct_only and expected_energy is None and view.page not in ('prep', 'scroll', 'list'):
        raise NotFromList('一键日常需从历练列表核对直达传送，未接管现场')
    baseline = expected_energy if from_restart else view.energy
    start_page = view.page  # 直接从入场页起步时，入场读数与基线是同一帧
    if from_restart:
        # 防御：run_rounds 在预留大于 0 时不原地续战，此处不可达；保留给直接调用 execute 的代码（如 #63）。
        if below_reserve(baseline):
            return skip(reserve_reason(baseline, '未领奖', '预计余额（未核实）'))
        if not can_pay() or baseline is None or baseline < limit:
            return skip('已续战，但预计剩余精力或授权不足，未领奖')
        receipt.energy_before = baseline
    if expected_energy is not None and not from_restart and view.page not in ('gate_walk', 'open_prompt', 'difficulty', 'enter'):
        # reentered：本场已经由 run_rounds 用 prepare 正常导航重新入场，起点可能是历练列表/分类/滚动页；
        # 既有的 prep/list→travel→entry 分支会继续核对目标、余额与授权。未经导航的入口接续仍按旧白名单拒绝。
        if not (reentered and view.page in ('prep', 'scroll', 'list')):
            return skip('连续挑战未回到本副本入口，不重新传送或接管战斗')
    if view.page in ('prep', 'scroll', 'list'):
        check_shared(view.energy)
    if view.page == 'prep':
        if below_reserve(baseline):
            return skip(reserve_reason(baseline, '未切换历练分类'), LimitReached)
        if not can_pay() or baseline is None or baseline < limit:
            return skip('精力或授权不足，未切换历练分类')
        send(view, True)
        view = wait({'list','scroll'})
        if view.energy is None or (view.energy < baseline if all_energy else not regenerated(baseline, view.energy)):
            return skip('切换历练分类时精力读数变化，未前往')
        baseline = view.energy
    if view.page == 'scroll':
        if below_reserve(baseline):
            return skip(reserve_reason(baseline, '未翻动列表'), LimitReached)
        if not can_pay() or baseline is None or baseline < limit:
            return skip('精力或授权不足，未翻动列表')
        send(view, True)
        view = wait({'list'}, 4, reason='下翻一次后未确认副本按钮')
        if view.energy is None or (view.energy < baseline if all_energy else not regenerated(baseline, view.energy)):
            return skip('翻页时精力读数变化，未前往')
        baseline = view.energy
    if view.page == 'list':
        if below_reserve(baseline):
            return skip(reserve_reason(baseline, '未从历练列表出发'), LimitReached)
        if not can_pay() or baseline is None or baseline < limit:
            return skip('精力或授权不足，未从历练列表出发')
        send(view, True)
        picked[0] = True  # 已核对本项副本卡片并点击；此后到确认快速移动前的不可直达提示属于本项
        if direct_only:
            view = wait({'travel'}, reason='未确认所选历练支持直接快速移动，未执行跑图或追踪')
        else:
            view = wait({'travel','open_prompt','difficulty','enter'})
        picked[0] = False
    if view.page == 'travel':
        if not can_pay():
            return '未授权精力，未确认快速移动'
        send(view, True)
        view = wait({'gate_walk','open_prompt','difficulty','enter'}, 32)
    view = approach(view, 'gate_walk', 'open_prompt')
    if view.page == 'open_prompt':
        send(view)
        view = wait({'difficulty','enter'}, 5, reason='未确认最高已解锁难度或标价')
    if expected_energy is not None and view.page in ('difficulty', 'enter'):
        if auto_rate or charge_limit is not None:
            # 自动倍率/固定倍率的次数消耗都按领奖页实读余额记基线；局间自然恢复只允许少量增加（保守上界
            # ENERGY_REGEN_MAX），少读则说明上场扣减不符。固定倍率下本场仍按 charge_limit 扣费，
            # 回复量不会放宽可支付判断（run_rounds 仍按未回血的预计值停止）。
            if view.energy is None or view.energy < expected_energy:
                return skip(f'精力读数低于上场扣减后的预计余额（应至少剩 {expected_energy}），不继续挑战')
            if view.energy > expected_energy + ENERGY_REGEN_MAX:
                return skip(f'上场扣减不符：预计至少剩 {expected_energy}，实读 {view.energy}，不继续挑战')
        elif view.energy != expected_energy:
            return skip(f'精力读数和上场扣减不符（应剩 {expected_energy}），不继续挑战')
    if view.page == 'difficulty':
        if (not can_pay() or view.energy is None or view.energy < limit
                or (baseline is not None and (view.energy < baseline if all_energy else not regenerated(baseline, view.energy)))):
            return skip('切换难度前精力或授权不足')
        if below_reserve(view.energy):  # 读数冲突已在上面按原因停止
            return skip(reserve_reason(view.energy, '未切换难度'), LimitReached)
        check_shared(view.energy)
        wanted, baseline = view.level, view.energy
        send(view, True)
        view = wait({'enter'}, 5, reason='最高档选择后未确认难度')
        if view.level != wanted:
            return skip('选中难度与最高已解锁档不符')
    if view.page == 'enter':
        if (not can_pay() or view.energy is None or view.energy < limit
                or (baseline is not None and (view.energy < baseline if all_energy else not regenerated(baseline, view.energy)))):
            return skip('入场前未确认精力与授权，未进入')
        # 与先前读数（列表、难度页或上场扣减后的预计值）一致，或只比列表、难度页多出自然恢复，才称核实；直接从入场页起步只是单次读数。
        confirmed = baseline is not None and (start_page != 'enter' or expected_energy is not None)
        if below_reserve(view.energy):
            return skip(reserve_reason(view.energy, '未进入', '入场前核实余额' if confirmed else '入场页读到余额'), LimitReached)
        check_shared(view.energy)
        baseline = view.energy
        task.info_set('最高已解锁难度', f'第 {view.level} 阶')
        receipt.energy_before = baseline
        if on_entry is not None:
            on_entry(baseline, confirmed)
        receipt.entered = True
        send(view, True)
        view = wait({'battle'}, 32)
    if view.page != 'battle':
        raise RuntimeError('未确认限时战斗')
    receipt.entered = True
    task.info_set('历练', combat.run_combat(task, native, lease, journal, wait_reason=wait_for_clock,
                                          resume_wait=12, watch=training_combat_nav.recorder(task)))
    if not can_pay() or baseline is None:
        return '无入场前精力基线或未授权，战斗已停止，未领取或放弃奖励'
    reward = True
    reward_routes = {'reward_walk','reward_adjacent','reward_prompt',*TURNS}
    view = wait(reward_routes | search_pages, 14,
                reason='未确认战后大世界或奖励指引，未转动或领奖')
    if view.page in search_pages:
        # 已确认战斗结束且回到可安全原地转动的画面。先向一个方向扫描，
        # 每次重新看画面；方向只在稳定找到奖励提示后才交给接近流程。
        search.open_round('战后未见奖励标记')
        view = search_reward(view, reward_routes, 'right', initial=True)

    def check_walk():
        check_budget()
        journal.assert_clear()

    marker = view.reward_marker or view.reward_edge
    if marker:
        check_walk()
        check_turn(check_walk)
    if marker and calibrated:
        view = walk_reward(task, native, sample, check_walk, measure_turn, search, monotonic, marker)
    else:
        # 没量到转角时仍按原来的小步和上限逐次核对。
        view = approach(view, 'reward_walk', 'reward_prompt')
    send(view, True)
    view = wait({'single','double'})
    if view.energy is None:
        return '领奖页未读清当前精力，未提交领取'
    if not all_energy:
        # 官方行为：战后只容许自然恢复的 +1/+2，其他任何精力出入都停止。
        if view.energy != baseline and regenerated(baseline, view.energy):
            task.info_set('历练精力', f'战斗期间自然恢复 {view.energy-baseline} 点，按 {view.energy} 核对')
            baseline = receipt.energy_before = view.energy
        if view.energy != baseline:
            return f'战后精力与预算基线不一致（应剩 {baseline}，实读 {view.energy}），未提交领取'
    else:
        # 全部消耗按领奖页实读余额重新核对预留和倍率。
        baseline = view.energy
        receipt.energy_before = baseline
        if baseline < 30:
            raise RuntimeError(f'领奖页当前精力 {baseline}，不足单倍 30，已停止')
    if auto_rate:
        available = min(remaining_authorization, available_energy(baseline, reserve, shared))
        limit = 60 if not single_only and charge_limit != 30 and available >= 60 else 30
        if below_reserve(baseline):
            raise RuntimeError(reserve_reason(baseline, '未领奖'))
        check_shared(baseline)
    desired, label = ('single', '单倍') if limit == 30 else ('double', '双倍')
    if view.page != desired:
        send(view, True)
        view = wait({desired})
        if view.energy is not None and regenerated(baseline, view.energy):
            baseline = receipt.energy_before = view.energy
    check_budget()
    if ((view.energy is None or (view.energy < baseline if all_energy else view.energy != baseline))
            or not view.point
            or not (1040 <= view.point[0] < 1223 and 711 <= view.point[1] < 813)
            or sample(reward) != view):
        raise RuntimeError(f'领奖前未确认精力、{label}选项和领取按钮')
    check_budget()
    check_shared(baseline)
    plan = ActionPlan('training','training_reward',desired,'training_confirm',
                      f'{target}，入场前精力 {baseline}，{label}标价 {limit}，核对历练成功及获得页面',mutating=True)
    held = None

    def hold(token):
        """先占用共享精力额度，占不到就不提交。"""
        nonlocal held
        if shared is None:
            return
        if not shared.begin(token, limit, balance=baseline, authorized=remaining_authorization):
            raise RuntimeError(shared.blocked(limit, balance=baseline, authorized=remaining_authorization)
                               or '历练共享预算记录未建立，未提交领取')
        held = token

    def confirm_guard():
        check_budget()
        if shared is not None and (reward_budget.shared_resource(task, 'energy') is not shared or shared.pending != held):
            raise RuntimeError('共享精力预算已变化，已停止历练')

    def charge(token):
        if shared is not None and not shared.confirm_charge(token, limit, verified=True):
            raise RuntimeError('历练共享预算扣费未核验，不重试')

    def submit_reward():
        if auto_rate or charge_limit is not None:
            receipt.charged = limit
        native.click_client('training_confirm', view.point, confirm_guard)

    result = _confirm_reward(
        journal, receipt, plan, label, check_budget=check_budget, wait=wait, hold=hold, charge=charge,
        submit=submit_reward,
    )
    # 结算页读不到余额：独立历练只在预计余额还够下一场最低单倍 30 时原地续战；全部消耗允许按下一场实际门槛 30 继续。
    next_floor = 30 if auto_rate else limit
    retry_price_ok = result.retry_label_cost == 30
    if (retry_next and shared is None and not reserve and baseline-limit >= next_floor
            and result.retry_point and retry_price_ok):
        check_budget()
        journal.assert_clear()
        if sample(True) != result:
            raise RuntimeError('再来一次按钮或结算页已变化，未提交续战')
        retry_token = journal.begin(ActionPlan(
            'training','training_restart','result','training_retry',
            f'{target}：在已核验结算页续战一次；界面标价 30，下一场领奖前再次核对实际精力',
            mutating=True))
        try:
            native.click_client('training_retry', result.retry_point, check_budget)
            reward = False
            wait({'battle'}, 32, reason='点再来一次后未确认进入战斗，未重复点击')
            journal.confirm(retry_token,'再来一次后两张新帧确认限时战斗；实际精力将在下一次领奖前复核')
        except Exception:
            journal.mark_uncertain(retry_token,'续战结果未明，未重复点击；请核对实际精力和游戏状态')
            raise
        receipt.restarted = receipt.exited = True
        if not auto_rate:
            receipt.retry_cost = result.retry_label_cost
        task.info_set('历练导航','已通过再来一次原地续战')
        return f'已核验{label}奖励，通过「再来一次」进入下一场'
    reward = False
    send(replace(result, retry_point=None, retry_label_cost=None))
    wait({'open_prompt','gate_walk','world'}, 20)
    receipt.exited = True
    if limit == 30:
        return '已按单倍提交，确认历练成功、获得和退出。未核实实际倍率、数量或剩余精力'
    return '历练成功，已显示双倍奖励并退出。未核对库存或剩余精力'


def open_session(task, native, lease, *, target, settings, navigable=False, auto_rate=False):
    """一次连续挑战的取帧与守卫。settings() 在设置变化时抛出；队列每项各开一次，识别与守卫不复制。

    返回的 sample(reward=False, *, leaving=False)：leaving 只供独立队列在每次换副本（含第 1 项）和读培养目标列表的导航阶段使用，
    把副本入口的交互提示或靠近画面改按大世界导航识别，不对该入口做任何操作；其他调用方不传。"""
    gate = FrameGate()
    deadline = monotonic()+min(900, max(10, int(task.config['总超时（秒）'])))
    features = task.executor.feature_set
    checked = False

    def guard():
        lease.assert_valid()
        check_key_runtime(task)
        task.check_exit_policy()
        settings()
        native.check()
        if monotonic() >= deadline:
            raise RuntimeError('历练任务达到总超时')

    turn_last = None
    turn_pending = None
    marker_last = None
    near_hint = None

    def arm_turn_probe(label):
        nonlocal turn_pending
        if turn_last is not None:
            turn_pending = (label, turn_last, marker_last, [])

    def measure_turn(check):
        """站着核对转角。认不出战后的大世界就不量，照原来的比例转，不因此停下。"""
        def picture():
            view, frame = sample(True, with_frame=True)
            return frame if view.page in (*TURNS, 'reward_world', 'reward_search_world', 'reward_walk', 'reward_adjacent') else None
        return turn_rate.ready(native, picture, check, task.sleep)

    def sample(reward=False, *, leaving=False, with_frame=False):
        nonlocal checked, turn_last, turn_pending, marker_last, near_hint
        guard()
        frame = gate.accept(task.next_frame(), task.executor, client_size=native.size)
        if (frame.shape[:2] != (1080,1920) or not supported_size(native.size)
                or task.executor.method.hwnd_window is not native.hwnd_window
                or native.hwnd_window.hwnd != native.target):
            raise RuntimeError('历练窗口或客户区变化')
        if not checked:
            from src.daily_flow.modules.training_level import NEEDS as LEVEL_NEEDS
            if not features.check_size(frame) or not all(
                    features.feature_exists('sp_auto_'+k) for k in (*NEEDS,*combat.NEEDS,*LEVEL_NEEDS)):
                raise TrainingSkip('本地历练或战斗模板不完整')
            checked = True

        def hit(name,x,y,r,b,threshold=.90):
            point = unique_hit(frame,features,Feature('sp_auto_'+name, (x/1920,y/1080,r/1920,b/1080)),threshold)
            if not point and reward and name == 'training_take' and plain_key():
                return take_label(frame, features.feature_dict['sp_auto_training_take'].mat)
            return point

        def edge_hit(name,x,y,r,b,threshold):
            return unique_hit(frame,features,Feature('sp_auto_'+name, (x/1920,y/1080,r/1920,b/1080)),
                              threshold, gray=True)

        def glow():
            names = ['sp_auto_'+k for k in GLOW_SHAPES]
            if not all(features.feature_exists(k) for k in names):  # 同时触发模板加载
                return None
            return glow_marker(frame, [features.feature_dict[k].mat for k in names])

        def shape(box):
            return (features.feature_exists('sp_auto_training_mark')
                    and mark_shape(frame, features.feature_dict['sp_auto_training_mark'].mat, box))

        def bright_key():
            return (features.feature_exists('sp_auto_hud_h')
                    and key_inside(frame, features.feature_dict['sp_auto_hud_h'].mat))

        def plain_key():
            return (features.feature_exists('sp_auto_training_reward_f')
                    and prompt_key(frame, features.feature_dict['sp_auto_training_reward_f'].mat))

        evidence = {} if reward else None
        if not reward:
            near_hint = None
        view = recognize(frame, task, hit, reward, target, edge_hit=edge_hit if reward else None,
                         marker_evidence=evidence, near_hint=near_hint, glow=glow if reward else None,
                         shape=shape if reward else None,
                         bright_key=bright_key, plain_key=plain_key)
        if (reward and view.page in ('reward_walk','reward_adjacent') and view.reward_marker is not None
                and not view.reward_recovered):
            near_hint = view.reward_marker
        if navigable and not reward and (view.page == 'unknown'
                                         or leaving and view.page in ('open_prompt', 'gate_walk')):
            from src.daily_flow.modules.training_nav import navigation_scene
            view = navigation_scene(frame, task, features, hit, bright_key)
        guard()
        if reward:
            try:
                traceable = view.page in TURNS or view.page in {'reward_world', 'reward_search_world'}
                if turn_pending is not None or traceable:
                    tiles = _turn_tiles(frame)
                    current_marker = view.page + ' [' + _marker_readout(evidence) + ']'
                    if turn_pending is not None:
                        label, before, before_marker, results = turn_pending
                        results.append(_turn_witness(before, tiles) + ' · ' + current_marker)
                        if len(results) == 2:
                            task.info_set('历练转向诊断', f'{label} · 转向前 {before_marker} · 转向后 ' + ' / '.join(results))
                            turn_pending = None
                    turn_last = tiles if traceable else None
                    marker_last = current_marker if turn_last is not None else None
                else:
                    turn_last = None
            except Exception as exc:
                turn_last = turn_pending = None
                task.info_set('历练转向诊断', f'画面比对不可用（{type(exc).__name__}）')
        if reward and (view.reward_marker or view.reward_edge):
            view = replace(view, picture=frame)
        return (view, frame) if with_frame else view

    return SimpleNamespace(sample=sample, guard=guard, turn_probe=arm_turn_probe, measure_turn=measure_turn)



def run_training(task, native, lease, journal, prepare=None, *, target=EXERCISE, receipt=None, direct_only=False,
                 chosen=None, potions=None, auto_rate=False, planned_runs=None, all_plan_targets=None,
                 single_only=False, single_last=False, charge_limits=None):
    """chosen()：副本不来自下拉框时（如按培养目标选择），返回当前仍有效的目标，供运行中核对设置。
    potions：本次运行已用的体力药，换副本再调用时传同一份。
    charge_limits：次数消耗清单为本次连续挑战预设的逐场扣费序列（30/60）。
    all_plan_targets：全部消耗首次分组时传入所选副本；随后各分组只传 planned_runs/single_last。"""
    if target not in TARGETS:
        raise RuntimeError('当前历练目标未适配，未执行')
    task.info_set(TARGET, target)
    charges = tuple(charge_limits) if charge_limits is not None else None
    if charges is not None and (not charges or auto_rate
                                or any(type(fee) is not int or fee not in (30, 60) for fee in charges)):
        raise TrainingSkip('历练限次扣费计划无效')
    explicit = planned_runs is not None or all_plan_targets is not None or charges is not None

    shared = reward_budget.shared_resource(task, 'energy') if direct_only else None

    def plan_settings():
        # 自动和单倍的入场门槛都是 30，仅比较门槛看不出玩家改了倍率或调低了单项预算。
        from src.daily_flow import consumption_plan as consumption
        read = (consumption.training_count_entries_from_config if charges is not None
                else consumption.training_all_targets_from_config)
        return (task.config.get(training_options.AUTO), task.config.get(consumption.TRAIN_MODE_KEY),
                task.config.get(RATE), RunPolicy._reserve(task), read(task.config))

    def settings():
        if shared is not None and reward_budget.shared_resource(task, 'energy') is not shared:
            raise RuntimeError('共享精力预算已变化，已停止历练')
        chosen_target = chosen() if chosen else training_options.selected(task.config, daily=direct_only)
        if not explicit and chosen_target != target:
            raise RuntimeError('历练目标已变化，本轮停止')
        if (cost(task) != original_rate or authorized(task) != original_allow
                or explicit and plan_settings() != original_plan):
            raise RuntimeError('历练倍率或授权变化，本轮停止')
        if not explicit and RunPolicy.read(task, daily=direct_only) != policy:
            raise RuntimeError('历练配置已变化，本轮停止' if direct_only else '历练场数、预算或预留精力变化，本轮停止')

    # 与拆分前相同的顺序：先取总超时和模板集，再读策略。
    open_kwargs = {'navigable': prepare is not None}
    if auto_rate:  # 旧路径不传新参数，保持已有替身/调用方签名兼容
        open_kwargs['auto_rate'] = True
    session = open_session(task, native, lease, target=target, settings=settings, **open_kwargs)
    original_rate = cost(task)
    original_allow = authorized(task)
    original_plan = plan_settings() if explicit else None
    policy = RunPolicy.read(task, daily=direct_only)
    if all_plan_targets is None and charges is None:
        if receipt is not None:
            receipt.planned_runs = policy.runs
        if original_allow and not policy.allows(0):
            raise TrainingSkip('当前实际精力不足以支付单场，未入场' if direct_only
                               else '本轮精力预算低于单场费用，未入场；'+TAKEOVER_HINT)
    if prepare:
        prepare(task, native, lease, journal, session.sample, session.guard)
    if all_plan_targets is not None:
        # 全部消耗的体力药只能在首次分组前使用一次：补到余额能支付更多场（每瓶+60＝多2份），
        # 之后按更新后的余额分配；后续分组 potions=None。
        if original_allow and potions is not None:
            refill_policy = policy
            if shared is not None:
                runs = 0 if shared.pending or shared.journal_locked else min(policy.runs, shared.remaining // policy.cost)
                refill_policy = replace(policy, runs=runs)
            if refill_policy.runs:
                energy_refill.before_training(task, native, journal, session.sample, session.guard,
                                              refill_policy, potions, all_energy=True,
                                              shared_reserve=shared.reserve if shared is not None else 0)
        # 全部消耗：在真正开始历练、拿到第一手余额后才分配；不足30不进场。
        from src.daily_flow import consumption_plan as consumption
        view = session.sample()
        energy = getattr(view, 'energy', None)
        if energy is None:
            raise TrainingSkip('未读到当前精力，未安排全部消耗场次')
        available = available_energy(energy, policy.reserve, shared)
        if available < 30 <= energy:
            if shared is not None:
                reason = shared.blocked(30, balance=energy, authorized=30)
                if reason:
                    raise LimitReached(reason)
            raise LimitReached(f'读到余额 {energy}，扣除本场 30 后低于预留 {policy.reserve}，未进入')
        allocations = consumption.split_training_runs(tuple(all_plan_targets), available)
        battles = tuple((name, (count + 1) // 2, bool(count % 2)) for name, count in allocations)
        schedule = tuple(name for name, count, _odd in battles for _ in range(count))
        task._daily_all_allocations = allocations
        task._daily_all_battles = battles
        task._daily_all_schedule = schedule
        parts = []
        for name, count in allocations:
            detail = f'{count // 2} 次双倍' + ('＋1 次单倍' if count % 2 else '') if count else '0 场'
            parts.append(f'{name} {detail}')
        task.info_set('历练分配', '；'.join(parts)
                      + f'（开始任务时精力 {energy}，可用 {available}，共 {available // 30} 份单倍等效次数）')
        if schedule:
            task.info_set('历练顺序', ' → '.join(schedule))
        if not schedule:
            raise TrainingSkip(f'当前精力 {energy}，不足单倍 30，未安排全部消耗场次')
        # 同一副本的场次连续成组，由结算页「再来一次」接续；只有切换副本时才回到历练列表重新选目标。
        planned_runs = next((count for _target, count, _odd in battles if count), 0)
        # 末场是否强制单倍只属于本次分配出的这一组，不写到 task 上按目标名复用。
        single_last = next((odd for name, count, odd in battles if name == target and count), False)
    if charges is not None:
        # 次数消耗：逐场按该副本的扣费序列执行；固定倍率每场同价，自动选择可为 60/30 序列。
        planned_runs = len(charges)
        policy = RunPolicy(max(charges), planned_runs, sum(charges), policy.reserve, True)
    elif planned_runs is not None:
        if type(planned_runs) is not int or planned_runs < 0:
            raise TrainingSkip('历练分配场次无效')
        policy = RunPolicy(30, planned_runs, 30 * planned_runs, policy.reserve, True)
    if receipt is not None:
        receipt.planned_runs = policy.runs  # 入场前停止时也显示计划场数
    if original_allow and not policy.allows(0):
        raise TrainingSkip('当前实际精力不足以支付单场，未入场' if direct_only
                           else '本轮精力预算低于单场费用，未入场；'+TAKEOVER_HINT)
    if all_plan_targets is None and original_allow:
        refill_policy = policy
        if shared is not None:
            # 自动倍率末场可能只扣 30，按剩余点数限制补药，不能按最高单价折算场数。
            budget = 0 if shared.pending or shared.journal_locked else min(policy.budget, shared.remaining)
            refill_policy = replace(policy, budget=budget)
        if refill_policy.budget >= (charges[0] if charges else policy.cost):
            kwargs = {'costs': charges} if charges is not None else {}
            energy_refill.before_training(task, native, journal, session.sample, session.guard, refill_policy, potions,
                                          shared_reserve=shared.reserve if shared is not None else 0, **kwargs)
    return run_rounds(policy, task, native, lease, journal, session.sample, session.guard, target=target,
                      receipt=receipt, direct_only=direct_only, auto_rate=auto_rate, single_only=single_only,
                      single_last=single_last, charge_limits=charges,
                      turn_probe=session.turn_probe, measure_turn=session.measure_turn,
                      prepare=prepare)


def run_rounds(policy, task, native, lease, journal, sample, guard, *,
               target, receipt=None, direct_only=False, turn_probe=None, measure_turn=None, expected_energy=None,
               auto_rate=False, prepare=None, single_only=False, single_last=False, charge_limits=None):
    """expected_energy：队列中相邻同一副本接续时，上一项末场入场前余额减本场费用；首场即按退回入口再进核对。"""
    from src.daily_flow import consumption_plan as consumption
    if receipt is not None:
        receipt.planned_runs = policy.runs
    shared = reward_budget.shared_resource(task, 'energy') if direct_only else None
    flexible = auto_rate or (charge_limits is not None and task.config.get(RATE) == consumption.RATE_AUTO)
    limits = charge_limits
    if auto_rate:
        limits = tuple(30 if single_only or (single_last and i == policy.runs - 1) else 60
                       for i in range(policy.runs))
    minimum = 30 if flexible else policy.cost
    spent = 0
    results = []
    expected = expected_energy
    from_restart = False
    shown = [None]  # 最近一次「历练有效场数」给出的场数
    played = []  # 本轮各场回执；已核验按 receipt.verified 计，与独立入口「本轮核对场数」一致

    def show_effective(balance, confirmed, paid):
        if limits is not None:
            available = available_energy(balance, policy.reserve, shared)
            count, total = paid, spent
            for maximum in limits[paid:]:
                fee = 30 if flexible and available < 60 else maximum
                if fee > available:
                    break
                available -= fee
                total += fee
                count += 1
        else:
            count = paid + policy.remaining(paid, balance)
            total = count * policy.cost
        shown[0] = count
        task.info_set(EFFECTIVE, f'{count} 场 · 预计最多消耗 {total} 精力（第 {paid+1} 场入场前'
                                 f'{"核实" if confirmed else "读到"}余额 {balance}，预留 {policy.reserve}；'
                                 '预计值，实际以每场结算核对为准）')
    try:
        for index in range(policy.runs):
            guard()
            journal.assert_clear()
            new_ui = new_plan_active(task.config)
            if index and not (authorized(task) and (cost(task) == policy.cost or (direct_only and new_ui))):
                results.append('精力授权或倍率已变化，未开始下一场')
                break
            this_limit = charge_limits[index] if charge_limits is not None else None
            if index and ((charge_limits is None and not policy.allows(index)) or expected < minimum):
                results.append('剩余精力不足以领取下一场，已停止' if (auto_rate or charge_limits is not None)
                               else '预算或剩余精力不足以领取下一场，已停止')
                if receipt is not None:
                    receipt.limit_reached = True
                break
            if index and expected - minimum < policy.reserve:
                # 预计值只用来停止；继续时下一场入场前还会核实实际余额。
                results.append(f'预计剩余精力 {expected}（未核实）扣除下一场 {minimum} 后低于预留 {policy.reserve}，已停止')
                if receipt is not None:
                    receipt.limit_reached = True
                break
            reentered = False
            if index and not from_restart and prepare is not None and limits is not None:
                # 退出结算页后可能已回到大世界或主菜单，按正常导航重新入场。
                prepare(task, native, lease, journal, sample, guard)
                reentered = True
            current = receipt if index == 0 and receipt is not None else TrainingReceipt()
            if index and receipt is not None:
                receipt.later_rounds.append(current)
            played.append(current)
            on_entry = (lambda balance, confirmed, paid=index: show_effective(balance, confirmed, paid)) if policy.reserve else None
            # 全部消耗按本场可能领取的最高倍率授权。次数消耗和旧预算只减去已核验的费用。
            remaining = limits[index] if auto_rate else (policy.budget or 0) - spent
            try:
                message = execute(task, native, lease, journal, sample, guard, target=target, receipt=current,
                                  direct_only=direct_only, auto_rate=flexible, single_only=single_only,
                                  charge_limit=this_limit, expected_energy=expected, turn_probe=turn_probe,
                                  from_restart=from_restart, measure_turn=measure_turn, reentered=reentered,
                                  retry_next=bool(shared is None and charge_limits is None and index+1 < policy.runs
                                                  and policy.allows(index+1) and not policy.reserve
                                                  and (auto_rate or not policy.verify_each)),
                                  reserve=policy.reserve, on_entry=on_entry,
                                  remaining_authorization=remaining)
            except TrainingSkip as error:
                if not index or current.entered or current.submitted:
                    raise
                results.append(f'第 {index+1} 场未入场：{error}')
                if isinstance(error, LimitReached) and receipt is not None:
                    receipt.limit_reached = True  # 核实余额后的预留停止与预计值停止同样是正常上限
                break
            done = current.submitted and current.verified and current.exited and current.energy_before is not None
            if policy.runs == 1:
                return message
            results.append(f'第 {index+1} 场：{message}')
            if not done:
                break
            charged = current.charged if current.charged is not None else policy.cost
            spent += charged
            if auto_rate or charge_limits is not None:
                # 一键日常以每场领奖页的实读精力为准，不把「再来一次」的标价预扣。
                expected = current.energy_before - charged
            else:
                # 独立入口保持官方估计：领奖后点「再来一次」已预付下一场费用（policy.cost）。
                expected = current.energy_before - policy.cost
            from_restart = current.restarted
            task.info_set(VERIFIED, index+1)
            if shared is not None and index+1 < policy.runs:
                # 本场双倍后，下一场仍可能只需单倍。预计余额只用于提前停止。
                current.shared_stop = shared.exhausted(minimum, expected)
            if current.shared_stop and index+1 < policy.runs:
                results.append(f'未继续历练：{current.shared_stop}')
                if receipt is not None:
                    receipt.limit_reached = True
                break
        return '\n'.join(results)
    finally:
        verified = sum(r.verified for r in played)  # 领奖回执已核验即计入，不论是否已退出结算页
        if shown[0] is not None and verified < shown[0]:
            # 提前停止（含异常）时不保留旧的有效场数。
            task.info_set(EFFECTIVE, f'已核验 {verified} 场后停止（入场时预计最多 {shown[0]} 场），原因见停止原因或结果')
