"""任务页的纯配置元信息与分组规则：不依赖 Qt、OK 或 Windows，可离线直接单测。"""
from src import task_registry as registry
from src.daily_flow import extras, roam_topup
from src.task_registry import ADVANCED


def short(key):
    """设置名去掉括号里的说明。"""
    return str(key).split('（')[0].strip()


def spec(task, key):
    found = (task.config_type or {}).get(key)
    return found if isinstance(found, dict) else {}


def _button(task, key):
    """配置里只有按钮定义、没有保存值的项（如「周本耗尽记录」）。"""
    found = spec(task, key)
    return found.get('type') == 'button' or (
        'type' not in found and ('buttons' in found or 'callback' in found))


def shown(task, keys):
    """按当前的值，把跟着出现的子项排在各自的上一级后面。"""
    out = []
    for key in keys:
        if key == ADVANCED or key in out or (key not in task.config and not _button(task, key)):
            continue
        out.append(key)
        subs = spec(task, key).get('sub_configs') or {}
        try:
            more = subs.get(task.config.get(key)) or ()
        except TypeError:
            more = ()
        out += [k for k in shown(task, [more] if isinstance(more, str) else more) if k not in out and k not in keys]
    return out


def common(task):
    """放在第一屏的设置：不在高级里，也不是跟着别的设置出现的子项。"""
    advanced = getattr(task, 'advanced_keys', ())
    nested = {k for s in (task.config_type or {}).values() if isinstance(s, dict)
              for keys in (s.get('sub_configs') or {}).values() for k in ([keys] if isinstance(keys, str) else keys or ())}
    return [k for k in task.default_config if k not in advanced and k not in nested and k != ADVANCED
            and not str(k).startswith('_') and not spec(task, k).get('hidden')]


def symbol_of(task):
    item = registry.definition(task)
    return item.icon if item and item.icon else 'dots'


# ---- 每个任务的样子：一句话、卡片图标、收起来的几组 ----
def fighting():
    from src.daily_flow.modules import combat, hotel_fight, hotel_support
    return [combat.ATTACK, combat.OPTIONAL['parry'], combat.OPTIONAL['dodge'], hotel_fight.DODGE, combat.FINISH,
            combat.LOCK_ONCE, '大招 Q', '技能 E', hotel_support.AUTO, hotel_support.ORDER]


def fight_text(task, keys):
    names = {'左键长按普攻': '普攻', '右键格挡': '格挡', 'Shift 闪避': '闪避', '红圈 F 追击': '追击',
             '开场按一次中键锁敌': '锁敌', '大招 Q': '大招', '技能 E': '技能', '自动放支援技': '支援技'}
    return '、'.join(names.get(short(k), short(k)) for k in keys if task.config.get(k) is True) or '全部关闭'


def minutes(task, keys):
    seconds = next((task.config.get(k) for k in keys if short(k) == '总超时'), None)
    return f'最长 {seconds / 60:g} 分钟' if seconds else f'{len(keys)} 项'


def summary(task, translate=None):
    item = registry.definition(task)
    if item and item.summary:
        return item.summary
    text = getattr(task, 'description', '') or ''
    return translate(text) if translate is not None else text


SYMBOL = {
    '按培养目标选副本': 'star', '历练目标': 'sword', '允许消耗精力领奖': 'bolt', '领取倍率': 'coins', '领奖倍率': 'coins',
    '体力药上限': 'plus', '旅馆层级': 'key', '旅馆难度': 'bars', '旅馆自动选人': 'star', '主 C': 'sword', '旅馆选牌策略': 'cards',
    '领取次数': 'coins', '通关后进入下一关': 'fast', '失败重挑战次数': 'cards', '消耗模式': 'fast', '部分领取次数': 'coins',
    '抓几个就停': 'wolf', '去哪些巡逻点': 'pin', '最多做几个悬赏': 'poster', '等告示板补新悬赏': 'clock',
    '刷哪种材料': 'star', '打几处就停': 'pin',
    '跳过这些悬赏': 'cards', '左键长按普攻': 'sword', '右键格挡': 'shield', 'Shift 闪避': 'fast', '红圈 F 追击': 'star',
    '谁来打': 'bars', '总超时': 'clock', '每天送几个人': 'gift', '每人送几件': 'bars', '只送给这些人': 'star',
    '不送这些人': 'minus', '不喜欢的也送': 'gift', '礼物不够就去买': 'coins', '先买哪种': 'cards', '古董币至少留多少': 'coins',
    '最多花多少古董币': 'coins', '本轮精力预算': 'bolt', '预留精力': 'bolt', '保存执行报告': 'log', '模式': 'chat'}
MORE = {
    registry.manual('TrainingTask'): [('连续挑战', 'fast', ('连续挑战上限', '本轮精力预算', '预留精力', '启用历练队列', '历练队列'),
                      lambda t, k: f'最多打 {t.config[k[0]]} 场' if t.config[k[0]] > 1 else '只打 1 场')],
    registry.manual('HotelTask'): [('领奖', 'gift', ('刷取次数', '领取旅馆免费奖励', '自动领取宝箱奖励', '领奖倍率', '四层速刷'),
                   lambda t, k: f'刷 {t.config[k[0]]} 次 · {"领宝箱" if t.config[k[2]] else "不领宝箱"}'),
                  ('选人和选卡', 'cards', ('旅馆目标阵容', '选人后自动登记', '旅馆智能选卡',
                                    '自动刷新三选一', '伤害类型偏向', '优先牌名'), None)],
    registry.manual('VineTask'): [('出牌', 'cards', ('红藤出牌策略', '使用秘密线索升级牌型', '自动更换商品', 'E_s 自动出售知情者换卡'),
                  lambda t, k: str(t.config[k[0]])),
                 ('换关和换人', 'fast', ('通关后切换下一位已解锁角色', '胜利领奖后继续下一关', '通关后进入下一关', '当前关为末关'),
                  lambda t, k: '打完自动换下一位' if t.config[k[0]] else '只打当前角色')]}


def setting_keys(task, names, keys):
    """按展示简称找到任务自己的完整设置键，不能漏项或把两项当成一项。"""
    out = []
    for name in names:
        matches = [key for key in keys if short(key) == name]
        if len(matches) != 1 or matches[0] in out:
            raise ValueError(f'{type(task).__name__} 的设置「{name}」不存在或重复')
        out.append(matches[0])
    return out


def groups(task):
    """高级设置分成几组。没认出来的都进「其他」，不会漏。"""
    rest = [k for k in getattr(task, 'advanced_keys', ()) if k in task.config or _button(task, k)]
    out = []

    def take(name, symbol, keys, text):
        if keys:
            out.append((name, symbol, keys, text or (lambda t, k: f'{len(k)} 项设置')))
            rest[:] = [k for k in rest if k not in keys]

    for name, symbol, names, text in MORE.get(registry.definition(task), ()):
        take(name, symbol, setting_keys(task, names, rest), text)
    take('战斗', 'shield', [k for k in fighting() if k in rest], fight_text)
    if registry.advanced_task(task):
        take(ADVANCED, 'gear', list(rest), minutes)
    else:
        take('其他' if len(rest) > 1 else '时间限制', 'clock', list(rest), minutes)
    order = ['领奖', '出牌', '连续挑战', '选人和选卡', '换关和换人', '战斗', '其他', '时间限制', ADVANCED]
    return sorted(out, key=lambda g: order.index(g[0]) if g[0] in order else 0)


def times(task, keys, unit='领'):
    count = task.config.get(keys[0]) if keys else 0
    return f'{unit} {count} 次' if count else '不领奖'


# 接着跑的任务：一行小结、小窗里先放哪几样。其余设置在「全部设置」里，和它自己那一页是同一份。
AFTER = {
    '希尔伯特旅馆': (lambda t, k: ' · '.join(str(t.config[x]).split('（')[0] if short(x) != '刷取次数' else f'刷 {t.config[x]} 次'
                                              for x in k if short(x) in ('旅馆层级', '旅馆难度', '刷取次数')),
                   ('旅馆层级', '旅馆难度', '刷取次数', '旅馆自动选人', '主 C')),
    '咖啡工坊': (times, ('领取次数', '通关后进入下一关')),
    '速清空闲行程': (lambda t, k: '用完全部行程' if t.config[k[0]] == '全部' else times(t, k[1:]), ('消耗模式', '部分领取次数')),
    '红藤秘弈': (times, ('领取次数', '红藤出牌策略', '使用秘密线索升级牌型', '自动更换商品')),
    '自动刷狼人': (lambda t, k: f'抓 {t.config[k[0]]} 个就停' if t.config[k[0]] else '走完全部巡逻点', ('抓几个就停', '领取次数')),
    '自动悬赏': (lambda t, k: f'最多 {t.config[k[0]]} 个' if t.config[k[0]] else '做完告示板上的', ('最多做几个悬赏', '等告示板补新悬赏'))}


def after_items(task):
    """日常做完后可以接着跑的任务，设置就是它们自己的。"""
    out = []
    for key in extras.TASKS:
        text, names = AFTER[key]
        other = extras.task_of(task, key)
        if other is not None:
            keys = setting_keys(other, names, other.default_config)
            out.append((key, key, symbol_of(other), text, keys, common(other), other))
    return out


def daily_items(task):
    """一键日常的清单：(组, [(开关键, 名字, 图标, 一行小结, 小窗里的几样, 全部设置, 设置在哪个任务上)])。

    没有开关键的只放设置；最后一样不写就是一键日常自己。"""
    from src.daily_flow.modules import energy_refill, estate_assist, gift_plan as gift, training_run as run
    auto = run.training_options.AUTO
    config = task.config

    def giving(t, _):
        return f'{config[gift.PEOPLE]} 人 · 每人 {config[gift.EACH]} 件'

    from src import daily_extended_ui as extended

    def training(t, _):
        return extended.training_summary(t)

    fight = [k for k in fighting() if k in getattr(task, 'advanced_keys', ())]
    from src.daily_flow import consumption_plan as cp
    from src.daily_flow import reward_budget
    from src.daily_flow.modules import weekly_review_runner
    weekly_keys = (cp.WEEK_MODE_KEY, *cp.WEEK_COUNT_KEYS.values(),
                   weekly_review_runner.STAGE_KEY, weekly_review_runner.ASSEMBLE_KEY)
    training_keys = (cp.GOAL, cp.TRAIN_MODE_KEY, cp.EDIT_TRAIN_PLAN_KEY, cp.RATE_KEY, run.ALLOW,
                     energy_refill.LIMIT, reward_budget.ENABLED, run.BUDGET, run.RESERVE, *fight)
    return [
        ('每日领取', [
            ('城市地产', '城市地产', 'home', '收取地产收益', (), ()),
            (estate_assist.ENABLED, '地产协助', 'pin', '到期领取，再次协助', (), ()),
            ('邮件', '邮件', 'mail', '领取全部附件', (), ()),
            ('声望奖励', '声望奖励', 'star', '领取已达到的等级奖励', (), ()),
            ('成就奖励', '成就奖励', 'trophy', '一键领取成就奖励', (), ()),
            ('城中漫游/足迹', '足迹', 'foot', '领取足迹奖励',
             (roam_topup.ENABLED_KEY,), (roam_topup.ENABLED_KEY,)),
            ('侦探行令', '侦探行令', 'star', '领取行令奖励', (), ()),
            (gift.ENABLED, '每日送礼', 'gift', giving, (gift.PEOPLE, gift.EACH, gift.BUY),
             (gift.PEOPLE, gift.EACH, gift.BUY, gift.ANY, gift.ONLY, gift.SKIP))]),
        ('消耗精力', [
            (auto, '自动历练', 'sword', training, (cp.GOAL, cp.TRAIN_MODE_KEY, run.ALLOW), training_keys),
            ('自动重案回顾', '重案回顾', 'star', extended.weekly_summary,
             (cp.WEEK_MODE_KEY, *cp.WEEK_COUNT_KEYS.values()), weekly_keys)]),
        *([('日常做完接着跑', after)] if (after := after_items(task)) else []),
        ('更多设置', [(None, '运行', 'clock', minutes, *[tuple(
            k for k in getattr(task, 'advanced_keys', ()) if short(k) in ('总超时', '保存执行报告', '跨任务共享预算'))] * 2)])]


BRIEF = ('已跳过（无可领）', '没有可领的'), ('已跳过（冷却中）', '还在冷却')
