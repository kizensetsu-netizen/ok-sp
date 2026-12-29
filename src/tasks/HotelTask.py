"""希尔伯特旅馆独立实验入口。"""

from src.daily_flow import battle_mode
from src import task_settings
from src.daily_flow.reconnect import monotonic
from src.daily_flow import stop_outcome
from src.tasks.CombatTask import TIMEOUT, CombatTask
from src.daily_flow.modules import combat, hotel_difficulty, hotel_fight, hotel_roster, hotel_strategy, hotel_policy, hotel_special
from src.daily_flow.modules import hotel_support
from src.daily_flow.modules.hotel import GO_ON_NOTE, HAND_NOTE, run_hotel
from src.daily_flow.modules.hotel_free import CFG_FREE
from src.daily_flow.modules.hotel_perks import CFG_PERKS
from src.daily_flow.modules.hotel_progress import HotelRound
from src.daily_flow.modules.hotel_reward import BUTTONS
from src.daily_flow.reward_budget import shared_resource

CFG_RUN_COUNT = '刷取次数'


class HotelTask(CombatTask):
    evidence = (('旅馆停止前证据', '停止前证据'), ('旅馆重试', '旅馆重试'), *CombatTask.evidence)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = '希尔伯特旅馆（实验）'
        self.description = '实验功能。从大世界任何地方开始，支持循环刷取、四层速刷与可选宝箱领奖。按住 F10 停止。'
        self.instructions = ('实验功能，宝箱领奖与四层速刷默认关闭。在大世界任何地方都能启动，停在别的页面会先退出来；请别停在选人页启动，避免登记到错误难度。'
                             '「旅馆自动选人」默认关闭。开启后按主 C 配击破、生存、辅助各一名，先看练度再看搭配。'
                             '跟随队伍时保留已有队伍，新队用灰姑娘。填了「旅馆目标阵容」就以第一位为主控。'
                             '按设置选择层级和难度，优先走战斗门，并按三档选牌策略（伤害 / 平衡 / 保守）与重塑/熔铸/跨卡联动自动选择催化剂、礼宾卡、随机事件和免费纪念品（伤害档纪念品：伤害 > 给/刷礼宾卡 > 钱；商店优先买纪念品与礼宾卡）。'
                             '补给房里先回血，再用本局的入住招待券买东西，认不准或买不起就直接去下一间。'
                             '识别到退房结算页后退出，不重新挑战。'
                             '走不进下一扇门时停手等 3 分钟，手动走进去再松开键盘鼠标，就自动接着打。'
                             '窗口失焦、遮挡、手动操作或按住 F10 时停止并松开按键。')
        for option in (combat.SINGLE, combat.FINISH, combat.OPTIONAL['dodge']):
            self.default_config.pop(option, None)
        self.default_config[hotel_support.AUTO] = True
        self.default_config[hotel_support.ORDER] = hotel_support.ORDERS[0]
        self.config_type[hotel_support.ORDER] = {'type': 'drop_down', 'options': list(hotel_support.ORDERS)}
        hotel_difficulty.configure(self)
        hotel_roster.configure(self)
        hotel_policy.configure(self)
        self.default_config[CFG_RUN_COUNT] = 1
        self.default_config[CFG_FREE] = True
        self.default_config[CFG_PERKS] = True
        self.config_type[CFG_RUN_COUNT] = {'min': 1, 'max': 99}
        self.default_config[hotel_special.CFG_CLAIM_REWARD] = False
        self.default_config[hotel_special.CFG_REWARD_MULT] = hotel_special.REWARD_MULT_SINGLE
        self.config_type[hotel_special.CFG_REWARD_MULT] = {
            'type': 'drop_down',
            'options': list(hotel_special.REWARD_MULT_OPTIONS),
        }
        self.default_config[hotel_special.CFG_FOUR_FLOOR] = False
        # 旅馆沿用专用的闪避开关和识别适配；普攻、格挡、闪避默认开启，开场锁敌默认关闭。
        self.default_config[hotel_fight.DODGE] = True
        self.default_config[hotel_strategy.CFG_SMART_CARDS] = True
        self.default_config[hotel_strategy.CFG_AUTO_REFRESH] = True
        self.default_config[combat.OPTIONAL['parry']] = True
        self.default_config['总超时（秒）'] = 1800
        self.config_type['总超时（秒）'] = {'min': 60, 'max': 5400}
        self._hotel_deadline = None
        self.arrange_settings()

    def arrange_settings(self):
        descriptions = getattr(self, 'config_description', {})
        moved = {key: descriptions[key] for key in (
            hotel_roster.CFG_LINEUP, hotel_roster.CFG_AUTO_REGISTER, hotel_policy.TRACK, hotel_policy.WISHLIST)
            if key in descriptions}
        task_settings.arrange(
            self, [hotel_difficulty.LEVEL, hotel_difficulty.MODE, hotel_roster.CFG_AUTO_ROSTER,
                   hotel_roster.CFG_LEAD, hotel_policy.MODE],
            [CFG_RUN_COUNT, CFG_PERKS, CFG_FREE, hotel_special.CFG_CLAIM_REWARD, hotel_special.CFG_REWARD_MULT,
             hotel_special.CFG_FOUR_FLOOR,
             hotel_roster.CFG_LINEUP,
             hotel_roster.CFG_AUTO_REGISTER, hotel_strategy.CFG_SMART_CARDS, hotel_strategy.CFG_AUTO_REFRESH, hotel_policy.TRACK,
             hotel_policy.WISHLIST, combat.ATTACK, combat.LOCK_ONCE, combat.OPTIONAL['parry'],
             hotel_fight.DODGE, '大招 Q', '技能 E', hotel_support.AUTO, hotel_support.ORDER, battle_mode.restore_option(self), TIMEOUT],
            descriptions={
                **combat.DESCRIPTIONS,
                hotel_roster.CFG_AUTO_ROSTER: '默认关闭。开启后按主 C 配队，跟随队伍时保留已有队伍。',
                hotel_policy.MODE: '伤害先输出与联动，平衡成型后补辅助保命，保守优先防御保命。',
                CFG_PERKS: '打完攒的会员印章自动加点，不花别的货币',
                CFG_FREE: '最后一轮退房后只领每周报酬和积分兑换，会员特权单独设置。',
                CFG_RUN_COUNT: '连续刷取次数（1~99），1 只刷一轮；中途停机则终止。',
                hotel_special.CFG_CLAIM_REWARD: '开启后按领奖倍率领取 5/12、12/12 宝箱（消耗精力）。',
                hotel_special.CFG_REWARD_MULT: '自动领奖倍率：单倍 60 精力，双倍 120 精力。',
                hotel_special.CFG_FOUR_FLOOR: '开启后在第四层精英房（5/12）自动结束本局。',
                hotel_roster.CFG_LINEUP: '按 1~4 号位填写角色名，留空则自动选人。',
                hotel_roster.CFG_AUTO_REGISTER: '关闭后选完人停在「选择角色」页。',
                hotel_strategy.CFG_SMART_CARDS: '关闭后退回默认槽位，不跑三档评分与联动。',
                hotel_strategy.CFG_AUTO_REFRESH: '默认开启，单次消耗 20 招待券（上限 3 次）；在高级设置中可关闭。',
                hotel_policy.TRACK: '偏向普攻/技能/绝技催化剂，选定后强绑定契合礼宾卡与纪念品。',
                hotel_policy.WISHLIST: '逗号分隔，置顶优先于三档策略与联动评分。',
                hotel_fight.DODGE: '核对战斗中的中央 Shift 和闪避提示。',
                hotel_support.AUTO: '战斗中轮盘显示数字时放支援技，优先格挡和闪避。',
                hotel_support.ORDER: '轮流按 2、3、4 号出招，选优先则只用该队友。',
            },
            tips={
                **combat.TIPS, **moved,
                hotel_difficulty.LEVEL: '停在某个层级的登记页或房间里启动时，就打那个层级。',
                hotel_difficulty.MODE: '最高-X 最低降到难度 I。',
                hotel_roster.CFG_LEAD: '开启自动选人后，选人页会按指定的主 C 重新配队。找不到时保留原队。'
                                       '关闭自动选人时按实际主控选牌，认不出才用指定的人。旅馆目标阵容优先。',
                hotel_policy.MODE: (
                    '伤害：催化剂先凑重塑(单卡Lv.3→T2)和熔铸(双T2→T3)，主控满 3 槽后优先升级/熔铸/协战；'
                    '礼宾卡优先伤害加成、暴击、攻击与专属输出；'
                    '纪念品优先伤害 > 给/刷礼宾卡（秘密雪克杯/警用餐盒） > 钱；商店优先买纪念品与礼宾卡。\n'
                    '平衡：前期（催化剂<2 或输出礼宾卡<3）偏伤害与联动；'
                    '核心成型后优先补 1 张保命卡，并抬高辅助打伤害的权重。\n'
                    '保守：优先防御、护盾、治疗、复活等保命卡，避开金枝之剪/藏匿的尖刺等增伤负效应，没有再选经济或输出。'
                ),
                hotel_strategy.CFG_SMART_CARDS: (
                    '开启后会记住本局已拿到的催化剂、礼宾卡和纪念品，自动计算重塑/熔铸/跨卡联动'
                    '（如点燃苦艾/弹奏竖琴↔双重灼烧、秘银重盾↔秘银鸢盾），并始终避开下行债券/贪婪之口等负面纪念品。'
                ),
                hotel_strategy.CFG_AUTO_REFRESH: (
                    '默认开启；如需关闭，请前往「高级设置 → 自动刷新三选一」取消勾选。'
                    '在三选一页面三张全避雷、低分、与伤害类型偏向不匹配，或主控满 3 槽且全是无关新主控卡时点击「刷新」'
                    '（实测单次消耗 20 入住招待券，实际费用与剩余次数以画面核验为准，每页上限 3 次）；'
                    '价格/余额/次数读不清、余额不足、持有「挥金如土」、未全识别，或命中优先牌名、重塑/熔铸/联动/催化剂绑定、专属卡、秘密雪克杯/警用餐盒时绝不刷。'
                    '点击后须核验有效新牌组、剩余次数减少与招待券扣减，结果不明时本页不再重复刷新。'
                ),
                hotel_policy.TRACK: (
                    '只作用于催化剂打分（通用 / 普攻 / 技能 / 绝技）；'
                    '一旦本局拿到某类催化剂，会自动最高优先级强绑定非常契合的礼宾卡与纪念品'
                    '（如普攻→手抄本·击打/高塔的泣声/饮鸩之鞭，技能→手抄本·秘术/炼金药·生命，'
                    '绝技→手抄本·终结/双重奇袭/幸运吊坠，护盾→加护勋章，概率→强运纸牌/延音踏板）。'
                ),
                hotel_policy.WISHLIST: (
                    '支持礼宾卡和催化剂名，逗号分隔；忽略中间点/括号噪音并兼容旧别名，命中时直接优先于三档评分。'
                ),
                CFG_RUN_COUNT: '打赢、按设置处理完宝箱并确认退出后，才算一轮并开始下一局；否则停在本局。',
                hotel_special.CFG_CLAIM_REWARD: '开启后在 5/12 与 12/12 自动靠近紫色宝箱「住宿激励」按 F 并按「领奖倍率」领取（消耗精力）；关闭时 5/12 仅借紫箱定位后跳过、12/12 直接找退房离店门。',
                hotel_special.CFG_REWARD_MULT: '开启自动领取宝箱奖励时生效：单倍领取消耗 60 精力，双倍领取消耗 120 精力。',
                hotel_special.CFG_FOUR_FLOOR: '开启后在第四层打完精英房（5/12）自动结束：开了领奖则领完再退，没开直接退出。',
                hotel_fight.DODGE: combat.TIPS[combat.OPTIONAL['dodge']],
            })

    def load_config(self):
        task_settings.load(self, super().load_config, hotel_policy.migrate_config,
                           fail_safe={hotel_strategy.CFG_AUTO_REFRESH: False})

    def describe(self, outcome, info, run):
        return stop_outcome.hotel_result(self.name, outcome, info, run)

    def run(self):
        # WGC 可能在任务排队期间换过交互实例，首次输入前重新标记绑定。
        self.executor.interaction.on_run()
        return super().run()

    def check_exit_policy(self):
        super().check_exit_policy()
        if self._hotel_deadline is not None and monotonic() >= self._hotel_deadline:
            raise RuntimeError('旅馆任务达到总超时')

    @property
    def will_claim(self):
        return self.config.get(hotel_special.CFG_CLAIM_REWARD) is True

    def task_journal(self, journal):
        selected = journal.for_module('hotel') if self.will_claim else journal
        # 已有宝箱或全局保护优先；再检查独立刷新待核记录，哪怕此次关闭了刷新也不绕过。
        selected.assert_clear()
        journal.for_module('hotel_refresh').assert_clear()
        return selected

    def shared_short(self):
        """要领奖而共享精力额度已不够一箱时的原因：不为领不了的奖励再开一轮。"""
        shared = shared_resource(self, 'energy') if self.will_claim else None
        multiple = self.config.get(hotel_special.CFG_REWARD_MULT, hotel_special.REWARD_MULT_SINGLE)
        return shared.exhausted(BUTTONS[multiple][0]) if shared is not None and multiple in BUTTONS else ''

    def run_flow(self, native, lease, journal):
        total = max(1, min(99, int(self.config.get(CFG_RUN_COUNT, 1) or 1)))
        timeout = int(self.config['总超时（秒）'])
        last_result = ''
        completed = 0
        perks_failed = False
        try:
            for idx in range(1, total + 1):
                if idx > 1 and (why := self.shared_short()):
                    return f'已完成 {completed}/{total} 轮旅馆（末轮：{last_result}）；{why}，不再开下一轮。'
                self._hotel_deadline = monotonic() + timeout
                self.info_set('旅馆轮次', f'{idx}/{total}')
                receipt = HotelRound(collect_free=idx == total and self.config.get(CFG_FREE, True) is True,
                                     between_rounds=idx > 1, perks_failed=perks_failed)
                last_result = run_hotel(self, native, lease, journal, receipt)
                perks_failed = receipt.perks_failed
                if not receipt.complete:  # 没打赢、没按设置领完或没确认退出，都停在本局，不开下一轮
                    return last_result if total == 1 else f'第 {idx}/{total} 轮中止：{last_result}'
                completed += 1
                if idx < total:
                    self.sleep(2.5)
            return last_result if total == 1 else f'已完成 {completed}/{total} 轮旅馆（末轮：{last_result}）。'
        finally:
            self._hotel_deadline = None

    @staticmethod
    def show_hotel_handoff(*, waiting):
        """等待玩家过门时持续刷新大字提示，恢复自动操作时只提示一次。"""
        from src import log_overlay
        if waiting:
            log_overlay.alert(((log_overlay.WARN, HAND_NOTE[0]), (log_overlay.INFO, HAND_NOTE[1])), 4.)
        else:
            log_overlay.alert([(log_overlay.GOOD, GO_ON_NOTE)], 5.)
