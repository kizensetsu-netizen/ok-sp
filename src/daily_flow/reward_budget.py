"""活动共享的单笔领取预算检查；每个玩法仍自行核验页面和费用。"""
from time import monotonic


def claim_allowed(config, budget, cost, *, max_count=10):
    """只认本轮领取次数，禁止旧开关、非整笔余额或超出次数的金额触发消费。"""
    count = config.get('领取次数', 0)
    return (type(count) is int and 1 <= count <= max_count
            and type(budget) is int and 0 < budget <= count * cost and budget % cost == 0)


IDLE_MAX_CLAIMS = 15  # 每次运行最多花 300 点，每笔 20 点。


def idle_limit(config):
    # 速清的部分次数独立保存，旧版隐藏的 15 次不作为部分授权。
    mode = config.get('消耗模式', '全部')
    if mode == '全部':
        return IDLE_MAX_CLAIMS
    count = config.get('部分领取次数')
    if mode == '部分' and type(count) is int and 1 <= count <= IDLE_MAX_CLAIMS:
        return count
    return 0


# 上次读到余额后，每过这么多秒最多当作恢复 1 点。精力约 6 分钟 1 点，空闲行程的速度没有核实，按快一倍算。
REGEN_SECONDS = 180


def _points(value):
    return type(value) is int and value >= 0


class ResourceBudget:
    """一轮中的一种资源。精力、空闲行程各持一份，跨任务沿用。

    authorized 是玩法已核实的剩余授权点数。调用方仍须检查原开关、单笔价格和待核记录。
    本对象只收紧额度。没有启用共享预算时，调用方沿用原检查，不创建本对象。
    """

    def __init__(self, limit, reserve):
        if not _points(limit) or not _points(reserve):
            raise ValueError('预算和预留须为非负整数')
        self._limit = limit
        self._reserve = reserve
        self._entries = {}
        self._pending = None
        self._spent = 0
        self._balance = None
        self.last_block = ''
        self.journal_locked = False

    @property
    def reserve(self):
        return self._reserve

    @property
    def limit(self):
        return self._limit

    def blocked(self, cost, *, balance, authorized):
        """返回本笔未能消费的原因，留在本轮摘要中。"""
        if self.pending or self.journal_locked:
            reason = '上笔消费待核验'
        elif not _points(cost) or not cost or not _points(authorized) or cost > authorized:
            reason = '单项授权不足'
        elif not _points(balance):
            reason = '余额未确认'
        else:
            return self._shortfall(cost, balance)
        self.last_block = reason
        return reason

    def _shortfall(self, cost, balance):
        reason = ''
        if cost > self.remaining:
            reason = f'共享额度剩余 {self.remaining}，不足 {cost}'
        elif balance is not None and balance - cost < self.reserve:
            reason = f'余额 {balance} 扣除 {cost} 后低于预留 {self.reserve}'
        self.last_block = reason or self.last_block
        return reason

    def exhausted(self, cost, balance=None):
        """共享额度或预留已确认不够付这一笔时返回原因，可以正常收尾；否则为空，照原来的规则处理。

        有待核记录、价格不明、余额本来就不够时都不算。没有余额读数时只看额度。"""
        if (self.pending or self.journal_locked or not _points(cost) or not cost
                or balance is not None and (not _points(balance) or balance < cost)):
            return ''
        return self._shortfall(cost, balance)

    def cannot_start(self, cost):
        """再开一局也领不了时返回原因。用上次核验的余额核对，留出读数之后可能恢复的点数；差得不多就照常开局，到结算页看实际余额。"""
        why = self.exhausted(cost)
        if why or self._balance is None or self.pending or self.journal_locked or not _points(cost) or not cost:
            return why
        regained = 1 + int((monotonic()-self._read_at) // REGEN_SECONDS)
        return self._shortfall(cost, self._balance) if self._balance + regained - cost < self.reserve else ''

    @property
    def balance(self):
        """最近一笔核验时实读的扣后余额；没有实读时为 None。"""
        return self._balance

    @property
    def spent(self):
        return self._spent

    @property
    def remaining(self):
        """账面剩余，存在待核记录时不可用于判断能否消费。"""
        return self._limit - self.spent

    @property
    def pending(self):
        return self._pending

    def available(self, *, balance, authorized):
        """当前可用点数。整笔或整份取整仍由玩法按实际价格处理。"""
        if self.pending or self.journal_locked or not _points(balance) or not _points(authorized):
            return 0
        return max(0, min(authorized, self.remaining, balance - self._reserve))

    def begin(self, token, cost, *, balance, authorized):
        """写入待核记录后、提交前绑定其唯一 token。拒绝时不得提交。"""
        if (not isinstance(token, str) or not token.strip() or token in self._entries
                or not _points(cost) or not 0 < cost <= self.available(balance=balance, authorized=authorized)):
            return False
        self._entries[token] = (cost, balance, None)
        self._pending = token
        return True

    def withdraw_unsent(self, token):
        """仅在原待核记录已确认未派发且成功撤回后，同步撤回本次占用。"""
        if self.pending and self.pending == token:
            del self._entries[token]
            self._pending = None

    def confirm(self, token, *, balance, verified):
        """只有既有流程已核验且余额精确匹配才入账。其余情况保留原锁。"""
        if not self.pending or token != self.pending or verified is not True or not _points(balance):
            return False
        cost, before, _ = self._entries[token]
        if before - balance != cost:
            return False
        self._balance, self._read_at = balance, monotonic()
        return self._record(token, balance)

    def confirm_charge(self, token, cost, *, verified):
        """玩法已核验固定费用和到账，但结算页不提供精确扣后余额。不得作为余额读数。"""
        if (not self.pending or token != self.pending or verified is not True
                or not _points(cost) or cost != self._entries[token][0]):
            return False
        self._balance = None
        return self._record(token, 'verified_charge')

    def assume_spent(self, token):
        """本轮已留档，按整笔占用额度，不推算余额或声称到账。"""
        if not self.pending or self.pending != token:
            return False
        self._balance = None
        return self._record(token, 'unverified_charge')

    @property
    def unverified(self):
        return sum(cost for cost, _, evidence in self._entries.values() if evidence == 'unverified_charge')

    def _record(self, token, evidence):
        cost, before, _ = self._entries[token]
        self._entries[token] = (cost, before, evidence)
        self._spent += cost
        self._pending = None
        return True

    def snapshot(self):
        """供续跑保存的纯数据。不能替代待核记录、账号和周期检查。"""
        return {'limit': self._limit, 'reserve': self._reserve,
                'entries': [[token, *entry] for token, entry in self._entries.items()]}

    @classmethod
    def resume(cls, data):
        """按提交顺序重算已用量。格式或余额冲突时拒绝恢复，不自动新开一轮。"""
        if (not isinstance(data, dict) or set(data) != {'limit', 'reserve', 'entries'}
                or not isinstance(data['entries'], list)):
            raise ValueError('共享预算记录格式异常')
        budget = cls(data['limit'], data['reserve'])
        for entry in data['entries']:
            if not isinstance(entry, list) or len(entry) != 4:
                raise ValueError('共享预算明细格式异常')
            token, cost, before, after = entry
            if not budget.begin(token, cost, balance=before, authorized=cost):
                raise ValueError('共享预算明细重复、超限或尚未核验')
            if after == 'unverified_charge':
                budget.assume_spent(token)
            elif after == 'verified_charge':
                budget.confirm_charge(token, cost, verified=True)
            elif after is not None and not budget.confirm(token, balance=after, verified=True):
                raise ValueError('共享预算余额变化与消耗不符')
        return budget


ENABLED = '跨任务共享预算'
ENERGY_LIMIT, ENERGY_RESERVE = '共享精力上限', '共享精力预留'
TRIP_LIMIT, TRIP_RESERVE = '共享空闲行程上限', '共享空闲行程预留'
# 这些是玩家可设置的预算和预留范围，不能用来判断画面中的余额。
MAXIMUM = {ENERGY_LIMIT: 480, ENERGY_RESERVE: 240, TRIP_LIMIT: 300, TRIP_RESERVE: 300}
DEFAULTS = {ENABLED: False, **dict.fromkeys(MAXIMUM, 0)}
CONFIG_TYPE = {ENABLED: {'sub_configs': {True: list(MAXIMUM)}},
               **{key: {'min': 0, 'max': top} for key, top in MAXIMUM.items()}}
DESCRIPTION = '上限为 0 时不消费，仍需各任务授权。预留按最新余额核对。'


class SharedBudget:
    """一键日常一轮内的两本账。属性供 daily_resume.BudgetSnapshot 读取。"""
    enabled = True

    def __init__(self, config):
        self.settings = {key: config.get(key, 0) for key in MAXIMUM}
        for key, value in self.settings.items():
            if not _points(value) or value > MAXIMUM[key]:
                raise ValueError(f'{key}须为 0 到 {MAXIMUM[key]} 的整数')
        self.energy = ResourceBudget(self.settings[ENERGY_LIMIT], self.settings[ENERGY_RESERVE])
        self.idle_trip = ResourceBudget(self.settings[TRIP_LIMIT], self.settings[TRIP_RESERVE])

    @classmethod
    def start(cls, config):
        enabled = config.get(ENABLED, False)
        if type(enabled) is not bool:
            raise ValueError('共享预算开关无效')
        return cls(config) if enabled else None

    def check(self, config):
        if (config.get(ENABLED) is not True
                or any(not _points(config.get(k, 0)) or config.get(k, 0) != v for k, v in self.settings.items())):
            raise RuntimeError('共享预算设置已变更，已停止本轮')

    @property
    def locked(self):
        return any(a.pending or a.journal_locked for a in (self.energy, self.idle_trip))

    @property
    def confirmed(self):
        return not self.locked

    @property
    def energy_used(self):
        return self.energy.spent

    @property
    def energy_remaining(self):
        return self.energy.remaining

    @property
    def idle_trip_used(self):
        return self.idle_trip.spent

    @property
    def idle_trip_remaining(self):
        return self.idle_trip.remaining

    def check_records(self, journal):
        # ActionJournal 已按资源关联同类模块，包含此前中断遗留的待核记录。
        self.energy.journal_locked = journal.for_module('training').has_pending()
        self.idle_trip.journal_locked = journal.for_module('coffee').has_pending()

    def summary(self):
        for name, account in (('精力', self.energy), ('空闲行程', self.idle_trip)):
            note = f'{name}已核验消耗 {account.spent - account.unverified}'
            if account.unverified:
                note += f'，另有 {account.unverified} 未核对，按已花费计算'
            note += f'，剩余额度 {account.remaining}，预留 {account.reserve}'
            if account.pending or account.journal_locked:
                note += '，有待核验消费，剩余额度已锁定'
            elif account.last_block:
                note += '，跳过原因：' + account.last_block
            yield note


def shared_resource(task, resource):
    """追加任务借用一键日常的账本。独立运行不继承上一轮的状态。"""
    owner = getattr(task, 'within', None) or task
    shared = getattr(owner, 'shared_budget', None)
    if not isinstance(shared, SharedBudget):
        return None
    shared.check(owner.config)
    return {'energy': shared.energy, 'idle_trip': shared.idle_trip}[resource]
