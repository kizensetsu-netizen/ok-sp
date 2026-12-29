"""独立活动入口。支持大世界、主菜单或现场接手。"""
from src.tasks.BaseSPTask import BaseSPTask
from ok.ui.qt.kit import icon

from src import task_settings
from src.daily_flow import extras, stop_outcome
from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.activities import run_activity
from src.daily_flow.failure import COFFEE_RECORD, coffee_result
from src.daily_flow.journal import ActionJournal, classify_block
from src.daily_flow.modules import coffee, coffee_idle, vine


TIMEOUT = '总超时（秒）'
CLAIMS = '领取次数'
NEXT = '通关后进入下一关'
LAST = '当前关为末关'
EXTRA = '末关额外次数'
OLD_VINE_TIMEOUT = 900  # v0.0.34 及以前红藤新配置的默认值
VINE_MIGRATED = '_红藤出牌和商店已检查'


class _ActivityTask(stop_outcome.StopReport, BaseSPTask):
    show_disabled = True
    migrate_config = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.title
        self.icon = icon('scan')
        self.description = f'从大世界、主菜单、{self.start_page}启动。结算不领取消耗空闲行程的奖励。'
        self.default_config.update({CLAIMS: 0, NEXT: True, LAST: False, EXTRA: 0, TIMEOUT: 900})
        self.config_type[CLAIMS] = {'min': 0, 'max': 10}
        self.config_type[LAST] = {'sub_configs': {True: [EXTRA]}}
        self.config_type[EXTRA] = {'min': 0, 'max': 30}
        self.config_type[TIMEOUT] = {'min': 30, 'max': 7200}

    def load_config(self):
        task_settings.load(self, super().load_config, self.migrate_config)

    @property
    def will_claim(self):
        count = self.config.get(CLAIMS)
        return getattr(self, 'idle_clear', False) is True or (type(count) is int and 0 < count <= 10)

    @stop_outcome.reported
    def run(self):
        journal = ActionJournal()
        with acquire_window_lease() as lease:
            self.note_start(journal, lease)
            if self.will_claim:
                journal = journal.for_module(self.mode)
            journal.assert_clear()
            native = self.executor.interaction.foreground_input()
            try:
                extras.notify_started(self, journal)
                status = run_activity(self, native, lease, journal, self.mode,
                                      self.player, self.templates)
                self.show_outcome(status)
            finally:
                monitors = native.hwnd_window.visible_monitors
                if native in monitors:
                    monitors.remove(native)


class CoffeeTask(_ActivityTask):
    title, mode, player = '咖啡工坊', 'coffee', coffee.Player
    start_page = '营业列表或制作中'
    templates = coffee.templates(required_only=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.description = '从咖啡机、营业列表或制作中启动，可连续挑战到「理论与实践」。默认不领奖。按住 F10 停止。'
        self.instructions = ('可从咖啡机、营业列表或制作中启动。选中前置关卡后可连续挑战到「理论与实践」。'
                             '默认不领奖；领奖按结算页的价格消耗空闲行程（各关 4～20 点），须核验到账。按住 F10 停止。')
        self.default_config[TIMEOUT] = 1800
        task_settings.arrange(self, [CLAIMS, NEXT], [LAST, TIMEOUT], descriptions={
            CLAIMS: '0 不领奖，每次领取按关卡消耗 4～20 点行程。',
            NEXT: '领取次数为 0 时仍可免费连关。',
        }, tips={
            CLAIMS: '大于 0 时按已核验次数重开当前关，达到次数即停；每笔按结算页的价格消耗行程（4、6、15 或 20 点），须核验到账。',
            NEXT: '从选中的前置关开始，确认解锁后继续下一关，末关结算后停。只在不领奖时生效。',
        })

    def describe(self, outcome, info, run):
        start = {record.file_name for record in run.start}
        name = classify_block(str(outcome)).file_name
        if run.blocked_at_start(name):
            start.add(name)  # 启动后才迁移的旧记录，也可能来自共用空闲行程的其他项目。
        return coffee_result(outcome, info, start=start,
                             hard_stop=run.stop and run.stop.reason,
                             kept=any(record.file_name == COFFEE_RECORD for record in run.fresh()))


class CoffeeIdleTask(_ActivityTask):
    """满五杯后核对营收，按余额或指定次数消耗空闲行程。"""
    title, mode = '速清空闲行程', 'coffee'
    player = coffee_idle.IdlePlayer
    start_page = '大世界、主菜单或咖啡工坊'
    templates = coffee.templates(required_only=True)
    idle_clear = True
    max_claims = coffee_idle.MAX_CLAIMS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key in (CLAIMS, NEXT, LAST, EXTRA):
            self.default_config.pop(key, None)
            self.config_type.pop(key, None)
        self.default_config.update({'消耗模式': '全部', '部分领取次数': 1})
        self.config_type['消耗模式'] = {'options': ['全部', '部分'], 'sub_configs': {'部分': ['部分领取次数']}}
        self.config_type['部分领取次数'] = {'min': 1, 'max': coffee_idle.MAX_CLAIMS}
        self.config_description['消耗模式'] = '每次消耗 20 点空闲行程。全部持续到不足 20 点，部分按次数上限领取。'
        self.config_description['部分领取次数'] = '每次消耗 20 点，余额不足时提前退出。'
        self.default_config[TIMEOUT] = 3600
        self.config_type[TIMEOUT] = {'min': 30, 'max': 7200}
        self.description = '每轮做满 5 杯且营收达到 1000 后结算，最多做 8 杯。每次领奖消耗 20 点空闲行程。默认消耗全部，也可按次数领取。'
        self.instructions = ('从大世界、主菜单或咖啡工坊启动。每轮核验到账后再继续，达到指定次数或不足 20 点时退出。'
                             '按住 F10 停止。')
        self.config_description[TIMEOUT] = '整轮上限，含导航和多轮营业，默认 3600 秒。'

    def describe(self, outcome, info, run):
        start = {record.file_name for record in run.start}
        if run.blocked_at_start(COFFEE_RECORD):
            start.add(COFFEE_RECORD)
        return coffee_result(outcome, info, start=start,
                             hard_stop=run.stop and run.stop.reason,
                             kept=any(record.file_name == COFFEE_RECORD for record in run.fresh()))


class VineTask(_ActivityTask):
    title, mode = '红藤秘弈', 'vine'
    start_page = '当前已解锁挑战的关卡选择或牌局中'
    templates = ['sp_auto_'+key for key in vine.NEEDS]
    evidence = (('红藤商店', '商店'), ('牌局状态', '牌局状态'), ('重新识别', '重新识别'), ('红藤切关诊断', '切关诊断'))

    @staticmethod
    def player():
        from src.daily_flow.modules.vine_resume import Record
        return vine.Player(Record())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.description = '从大世界、主菜单或已解锁挑战启动，优先续局。默认不领奖。按住 F10 停止。'
        self.instructions = ('从大世界、主菜单或当前已解锁挑战启动，优先续局。默认不领奖；'
                             '「领取次数」按份数计，每份消耗 5 点空闲行程，一次可领多份，失败结算也会领取。购买和更换商品只用本局线索，不消耗行程。'
                             '出售知情者不可撤销。按住 F10 停止。')
        from src.daily_flow.modules.vine_plan import ES_POLICY, POLICIES, POLICY_OPTION
        from src.daily_flow.modules.vine_sale import SALE_OPTION
        from src.daily_flow.modules.vine_roles import AUTO_ROLE_OPTION
        from src.daily_flow.modules.vine_shop import OPTION as SHOP_OPTION, REFRESH_OPTION
        from src.daily_flow.modules.vine_speed import OPTION as SPEED_OPTION
        self.default_config[SPEED_OPTION] = True
        self.default_config.update({POLICY_OPTION: ES_POLICY, SHOP_OPTION: True, REFRESH_OPTION: True, SALE_OPTION: True,
                                    AUTO_ROLE_OPTION: True, vine.PAID_ADVANCE_OPTION: True, vine.RETRY_OPTION: 3,
                                    TIMEOUT: 7200, VINE_MIGRATED: True})
        self.config_type[POLICY_OPTION] = {'options': list(POLICIES)}
        self.config_type[vine.RETRY_OPTION] = {'min': 0, 'max': 4}
        task_settings.arrange(
            self, [CLAIMS, SPEED_OPTION],
            [POLICY_OPTION, SHOP_OPTION, REFRESH_OPTION, SALE_OPTION, AUTO_ROLE_OPTION, vine.PAID_ADVANCE_OPTION,
             vine.RETRY_OPTION, NEXT, LAST, TIMEOUT],
            descriptions={
                CLAIMS: '按份数计，0 不领奖，每份消耗 5 点行程。',
                SPEED_OPTION: '使用游戏自带的倍速按钮，下一局也会保留。',
                POLICY_OPTION: '默认 E_s。',
                SHOP_OPTION: '只用本局线索，不消耗行程。关闭后不买、不卖、不更换。',
                REFRESH_OPTION: '只花本局的秘密线索，每家店最多换两次。',
                SALE_OPTION: '出售不可撤销。',
                AUTO_ROLE_OPTION: '全部通关后切换下一位已解锁角色。',
                vine.PAID_ADVANCE_OPTION: '胜利到账后打下一关，没有下一关就重打，领满即停。',
                vine.RETRY_OPTION: '领取次数为 0 时生效，0 关闭。',
                NEXT: '免费模式胜利后前往下一关。',
                TIMEOUT: '整轮上限，含重挑战和购物，新配置默认 7200 秒。',
            },
            tips={
                CLAIMS: '失败结算也会领取。大于 0 时按已核验份数重开当前关，达到即停。一次可领多份，不超过剩余次数和空闲行程。',
                REFRESH_OPTION: '仅在线索商店开启时生效。上游经典和 E_s 在符合条件的 14 回合局每店最多花 9 枚线索更换商品。',
                SALE_OPTION: '仅 E_s 和「高分稳过」支持换卡，须开启线索商店。出售不可撤销。',
                vine.RETRY_OPTION: '失败后最多免费重开几次；通关后重新计数。',
                NEXT: '免费模式胜利后跳过奖励并前往下一关；付费模式由「胜利领奖后继续下一关」控制。标记末关不切关。',
                TIMEOUT: '到时即停，不因重挑战、购物或换回合延长。已保存的值不会自动改动，旧版默认是 900 秒，'
                         f'可调大到 {self.config_type[TIMEOUT]["max"]} 秒；仍不够时重新启动任务，会接着当前牌局打。'
                         '牌局长时间没有新进展会另行停止，与此项无关。',
            })

    def migrate_config(self, raw, config):
        from src.daily_flow.modules.vine_plan import CLASSIC_POLICY, POLICY_OPTION
        from src.daily_flow.modules.vine_sale import SALE_OPTION
        from src.daily_flow.modules.vine_shop import OPTION as SHOP_OPTION
        # 新配置和已有自选项的配置由 OK 补上标记，以后改回旧值也不再迁移。
        if (VINE_MIGRATED in raw or raw.get(POLICY_OPTION, CLASSIC_POLICY) != CLASSIC_POLICY
                or raw.get(SHOP_OPTION, False) is not False or raw.get(SALE_OPTION, False) is not False):
            return
        for key in (POLICY_OPTION, SHOP_OPTION, SALE_OPTION):
            config[key] = self.default_config[key]
        return '红藤秘弈换成了新默认：E_s 出牌、用本局线索升级、自动换卡。可在设置里改回'

    def describe(self, outcome, info, run):
        return stop_outcome.with_shared_end(stop_outcome.vine_result(self.title, outcome, info, run),
                                            getattr(self, 'vine_free', ''), getattr(self, 'vine_claimed', ''))

    def run(self):
        from ok import og
        from src.daily_flow.modules import vine_reward, vine_shop
        self.vine_retry = og.global_config.get_config('高级')
        if self.config.get(vine_shop.OPTION) is False:
            self.log_info('没开用线索升级牌型，后面的关容易打不过')
        if self.config.get(TIMEOUT) == OLD_VINE_TIMEOUT:
            # 分不清是旧默认还是手动设置：只提示，不改。
            self.info_set('总超时提示', f'当前 {OLD_VINE_TIMEOUT} 秒，与旧版默认相同，连续挑战可能中途到时。'
                                        '可在「高级设置 → 总超时（秒）」调整，新配置默认 7200 秒')
        self.templates = ['sp_auto_'+key for key in vine.NEEDS + (
            vine_reward.NEEDS if self.config['领取次数'] else ()) + (
            vine_shop.NEEDS if self.config.get(vine_shop.OPTION) is True else ())]
        self.vine_cut_short, self.vine_free, self.vine_claimed = False, '', ''
        super().run()
        if self.vine_cut_short and (getattr(self, 'exit_after_task', False)
                                    or getattr(self.executor, 'exit_after_task', False)
                                    or self.config.get('Exit After Task')):
            # 正常返回会让 OK 按「完成后退出」关闭游戏。到时或停滞时牌局没有打完，与战斗任务一样改为停用任务；
            # 结果已经显示，正常打完时仍会退出。
            from ok.task.exceptions import TaskDisabledException
            self.log_warning('牌局没有打完，本次不执行完成后退出。', screenshot=False)
            raise TaskDisabledException()
