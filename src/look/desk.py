"""任务页。左边是任务列表，右边是当前任务：一键日常是一页可以勾选、拖动的清单，其余任务是设置卡片。

启动、停止、读写设置都用框架原来的函数，这里只管样子和操作。框架自带的列表和详情仍在，只是藏起来。
"""
from functools import lru_cache
from itertools import groupby
from math import hypot
from time import monotonic

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetricsF, QLinearGradient, QPainter, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QFrame, QScrollArea, QTextBrowser, QWidget

from ok import og
from ok.ui.qt.kit import theme
from ok.ui.qt.tasks import tasks_page as base
from src import task_registry as registry
from src.daily_flow import daily_order, extras, roam_topup
from src.look import glass
from src.look.controls import Field, Menu, Pill, Segments, Toggle
from src.look.icons import icon
from src.look.melt import FOLD, seen
from src.look.motion import (CLOSE, DROP, FLOW, LIGHT, OUT, PAGE, POP, SLIDE, WINDOW, Spring, clock, cut, mix)
from src.look.popups import Help, Twin
from src.look.tasklist import TaskList, symbol_of
from src.task_settings import ADVANCED, assist_hint, resume_label

LIST, GAP = 270, 26
TILE, TALL, SPACE_X, SPACE_Y = 242, 64, 12, 10
TEXT = ['Segoe UI Variable Text', 'Segoe UI', 'Microsoft YaHei UI']
TITLE = ['Noto Serif SC', 'Source Han Serif SC', 'Microsoft YaHei UI']


@lru_cache(maxsize=32)
def font(px, weight=400, title=False):
    made = QFont()
    made.setFamilies(TITLE if title else TEXT)
    made.setPixelSize(px)
    made.setWeight(QFont.Weight(weight))
    return made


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


def summary(task):
    item = registry.definition(task)
    return item.summary if item and item.summary else base._app_tr(getattr(task, 'description', '') or '')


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


# ---- 画字 ----
class Roll:
    """一行字换内容：新的滑进来，旧的滑出去。连着换也只有一根弹簧。"""

    def __init__(self, heard, shift=9):
        self.now = self.old = ''
        self.way, self.shift, self.move = 1, shift, Spring(1, PAGE, .004, [heard])

    def say(self, text, way=1, still=False, start=0):
        if text == self.now:
            return
        self.old, self.now, self.way = '' if still else self.now, text, way
        self.move.jump(1 if still else start)
        if not still:
            self.move.aim(1)

    def paint(self, p, rect, face, color, align=Qt.AlignLeft):
        x, strength = cut(self.move.x), p.opacity()
        p.setFont(face)
        p.setPen(color)
        moving = x < 1
        if moving:
            p.save()
            p.setClipRect(rect.adjusted(-2, -2, 2, 2), Qt.IntersectClip)
        for text, shift, seen in ((self.old, -self.way * self.shift * x, 1 - x * 2),
                                  (self.now, self.way * self.shift * (1 - x), x * 1.4 - .4 if moving else 1)):
            if text and seen > 0:
                p.setOpacity(strength * cut(seen))
                p.drawText(rect.translated(0, shift), align | Qt.AlignVCenter | Qt.TextSingleLine,
                           QFontMetricsF(face).elidedText(text, Qt.ElideRight, rect.width() + 1))
        p.setOpacity(strength)
        if moving:
            p.restore()


def blend(a, b, t):
    return glass.color([mix(x, y, t) for x, y in zip(a.getRgbF()[:3], b.getRgbF()[:3])])


def pill_brush(rect):
    brush = QLinearGradient(0, rect.top(), 0, rect.bottom())
    brush.setColorAt(0, theme.color('pill'))
    brush.setColorAt(1, theme.color('pill_end'))
    return brush


def snapped(value, dpr):
    return round(value * dpr) / dpr


def picture(widget, area=None):
    """把控件连同子控件画成透明底的图，过渡时用。"""
    area = area or widget.rect()
    d = widget.devicePixelRatioF()
    image = QPixmap(max(1, round(area.width() * d)), max(1, round(area.height() * d)))
    image.setDevicePixelRatio(d)
    image.fill(Qt.transparent)
    widget.render(image, -area.topLeft(), widget.rect(), QWidget.DrawChildren)
    return image


class Tile:
    """清单里的一块。所有会动的量都是弹簧，半路改主意也不会跳。"""

    def __init__(self, owner, key, name, symbol, text, keys=(), every=(), task=None, *, group=0, on=None):
        self.owner, self.x, self.y, self.w, self.was = owner, None, None, TILE, None
        self.task = task or owner.task  # 设置在哪个任务上
        heard = [self.moved]
        self.key, self.name, self.symbol = key, name, symbol
        self.text, self.keys, self.every, self.group = text, tuple(keys), tuple(every), group
        self.plain = on is None
        value = 1. if on or on is None else 0.
        self.x, self.y = Spring(0, PAGE, .05, heard), Spring(0, PAGE, .05, heard)
        self.o, self.up, self.turn = Spring(1, PAGE, .002, heard), Spring(0, PAGE, .002, heard), Spring(0, PAGE, .01, heard)
        self.dive, self.on, self.badge = Spring(0, PAGE, .004, heard), Spring(value, (.50, 1.), .002, heard), Spring(value, POP, .004, heard)
        self.flow, self.glow, self.done = Spring(0, FLOW, .002, heard), Spring(0, OUT, .004, heard), Spring(0, POP, .004, heard)
        self.press, self.light = Spring(1, LIGHT, .001, heard), Spring(0, LIGHT, .004, heard)
        self.fail = Spring(0, LIGHT, .004, heard)
        self.say, self.number = Roll(self.moved), Roll(self.moved, 8)
        self.at, self.hide, self.no, self.spot, self.live = (0., 0.), 0., 0, (0., 0.), False
        self.say.say(self.words(), still=True)

    def words(self):
        return self.text(self.task, self.keys) if callable(self.text) else self.text

    def moved(self):
        """只让自己（连影子）这一片重画。"""
        if self.y is None:
            return
        now = self.rect().toAlignedRect().adjusted(-44, -40, 44, 48)
        self.owner.update(now.united(self.was) if self.was else now)
        self.was = now

    def rect(self):
        return QRectF(self.x.x, self.y.x, self.w, TALL)

    def tick(self, on, at=None):
        if at is not None:
            self.at = at
        self.on.aim(1 if on else 0, (.50, 1.) if on else (.30, 1.))
        self.badge.aim(1 if on else 0, POP if on else OUT)

    def paint(self, p, d, count=0., scene=None):
        dive = 4 * self.dive.x * (1 - self.dive.x)
        seen = cut(self.o.x) * (1 - .62 * dive) * (1 - self.hide)
        if seen < .02:
            return
        size = mix(.88, 1, self.o.x) * (1 + .04 * self.up.x) * (1 - .06 * dive) * self.press.x
        p.save()
        p.setOpacity(p.opacity() * seen)
        p.translate(snapped(self.x.x, d) + self.w / 2, snapped(self.y.x, d) + TALL / 2)
        if abs(size - 1) > 1e-4 or self.turn.x:
            p.rotate(self.turn.x)
            p.scale(size, size)
        rect = QRectF(-self.w / 2, -TALL / 2, self.w, TALL)
        if scene and self.up.x > .02:
            scene(p, rect, self)
        near = (self.spot[0] - self.w / 2, self.spot[1] - TALL / 2, self.light.x) if self.light.x > .01 else None
        glass.plate(p, rect, 'tile', d, lit=0 if self.plain else cut(self.on.x * 2.5), at=self.at, spread=self.on.x,
                    up=cut(self.up.x), go=(self.flow.x, (.34 if not glass.dark() else .40) * self.glow.x), near=near)
        self.face(p, rect, d, count)
        p.restore()

    def face(self, p, rect, d, count=0., turn=0., arrow=1.):
        """图标、名字、一行小结。小窗的抬头也用它画，所以两边一模一样。"""
        whole, on = p.opacity(), 0. if self.plain else cut(self.on.x * 1.25)
        box = QRectF(rect.left() + 12, rect.top() + 12, 40, 40)
        p.setPen(Qt.NoPen)
        p.setBrush(theme.color('tile'))
        p.drawRoundedRect(box, 15, 15)
        if on > 0:
            k = .7 + .3 * on
            inner = QRectF(0, 0, 40 * k, 40 * k)
            inner.moveCenter(box.center())
            p.setOpacity(whole * on)
            p.setBrush(pill_brush(inner))
            p.drawRoundedRect(inner, 15 * k, 15 * k)
        spot = box.topLeft() + QPointF(10, 10)
        for name, strength in (('text_secondary', 1 - on), ('ink', on)):
            if strength > .01:
                p.setOpacity(whole * strength)
                p.drawPixmap(spot, icon(self.symbol, theme.color(name).name(), 20, d))
        p.setOpacity(whole)
        self._mark(p, box, d, count, whole)
        room = 41 if self.keys else 12
        text = QRectF(box.right() + 11, rect.top() + 13, rect.right() - room - box.right() - 11, 19)
        strong, soft = theme.color('text'), theme.color('text_secondary')
        lit = 1. if self.plain else on
        p.setFont(font(14, 600))
        p.setPen(blend(soft, strong, lit))
        p.drawText(text, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine,
                   QFontMetricsF(font(14, 600)).elidedText(self.name, Qt.ElideRight, text.width() + 1))
        color = theme.color('warning') if self.live else blend(soft, strong, lit * .78 if not self.plain else 0)
        self.say.paint(p, QRectF(text.left(), rect.top() + 32, text.width(), 18), font(12), color)
        if self.keys and arrow > .01:
            p.save()
            p.setOpacity(whole * arrow)
            center = QPointF(rect.right() - 24, rect.center().y())
            p.translate(center)
            p.rotate(turn)
            p.drawPixmap(QPointF(-6, -6), icon('next', soft.name(), 12, d))
            p.restore()

    def _mark(self, p, box, d, count, whole):
        k = cut(self.badge.x, 0, 1.3)
        if self.plain or k < .02:
            return
        done, fail = cut(self.done.x), cut(self.fail.x)
        p.save()
        p.translate(box.right() - 5, box.bottom() - 5)
        p.scale(k, k)
        p.setPen(Qt.NoPen)
        p.setBrush(glass.color((0, 0, 0), .20))
        p.drawEllipse(QPointF(0, 1.4), 9.6, 9.6)
        color = blend(theme.color('track_on'), theme.color('danger') if fail > .5 else glass.color((.247, .616, .420)), max(done, fail))
        p.setBrush(color)
        p.drawEllipse(QPointF(0, 0), 9, 9)
        count *= 1 - max(done, fail)
        ink = theme.color('on_go').name() if max(done, fail) < .5 else '#ffffff' if color.lightnessF() < .7 else '#231314'
        if count < .99:
            p.setOpacity(whole * (1 - count))
            p.drawPixmap(QPointF(-5.5, -5.5), icon('bang' if fail > .5 else 'tick', ink, 11, d))
        if count > .01:
            p.setOpacity(whole * count)
            self.number.paint(p, QRectF(-9, -9.5, 18, 18), font(11, 700), theme.color('on_go'), Qt.AlignHCenter)
        p.restore()


class Panel(QWidget):
    """能放很多块的画布：悬停微亮、按下、点箭头，清单和「更多设置」共用。"""

    def __init__(self, desk, task, parent):
        super().__init__(parent)
        self.desk, self.task, self.tiles, self.held, self.down = desk, task, [], None, None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.focus = None

    def hit(self, pos):
        for tile in reversed(self.tiles):
            if tile.o.to and tile.rect().contains(pos):
                return tile

    def arrow(self, tile, pos):
        return bool(tile.keys) and pos.x() > tile.rect().right() - 46

    def hover(self, pos):
        found = self.hit(pos) if pos else None
        for tile in self.tiles:
            if tile is found:
                tile.spot = (pos.x() - tile.x.x, pos.y() - tile.y.x)
                tile.moved()
            if tile.light.to != float(tile is found):
                tile.light.aim(float(tile is found))
        self.setCursor(Qt.PointingHandCursor if found else Qt.ArrowCursor)

    def leaveEvent(self, _):
        self.hover(None)

    def words(self, way=1, still=False):
        for tile in self.tiles:
            if not tile.live:
                tile.say.say(tile.words(), way, still)


BRIEF = ('已跳过（无可领）', '没有可领的'), ('已跳过（冷却中）', '还在冷却')


class Board(Panel):
    """一键日常。「全部」和「已选」是同一份清单的两种看法，顺序只有一份，在哪边拖都一样。"""
    LEFT, TOP = 30, 14  # 四周留给影子的地方

    def __init__(self, desk, task, parent):
        super().__init__(desk, task, parent)
        self.only, self.back = desk.only, None
        self.count = Spring(float(self.only), PAGE, .002, [self.update])
        self.table = daily_items(task)
        self.order = daily_order.arranged(task.config)
        self.heads = []
        for group, (name, items) in enumerate(self.table):
            self.heads.append((name, Spring(0, PAGE, .05, [self.update]), Spring(float(not self.only), PAGE, .002, [self.update])))
            for key, title, *rest in items:
                self.tiles.append(Tile(self, key or title, title, *rest, group=group,
                                       on=None if key is None else bool(task.config.get(key))))
        self.tops, self.running = {}, False
        self.place(True)

    # ---- 排位置 ----
    def rank(self, tile):
        return self.order.index(tile.key) if tile.key in self.order else len(self.order)

    def picked(self, tile):
        return not tile.plain and bool(self.task.config.get(tile.key))

    def line(self):
        return sorted(self.tiles, key=self.rank)

    def columns(self):
        """一行放几块、每块多宽。窗口宽了先加宽，再多放一列。"""
        room = max(self.width() - self.LEFT - 14, 300)
        n = max(1, min(4, int((room + SPACE_X) // (TILE - 26 + SPACE_X))))
        return n, min(300., (room - SPACE_X * (n - 1)) / n) if room < n * TILE + SPACE_X * (n - 1) or n > 3 else TILE

    def place(self, still=False):
        n, wide = self.columns()
        chosen = [t for t in self.line() if self.picked(t)]
        for i, tile in enumerate(chosen):
            if tile.no != i + 1:
                tile.number.say(str(i + 1), 1 if i + 1 > tile.no else -1, still)
                tile.no = i + 1

        def move(spring, to, feel=PAGE, now=False):
            spring.jump(to) if still or now else spring.aim(to, feel)

        def put(tile, i, top):
            x, y = self.LEFT + i % n * (wide + SPACE_X), top + i // n * (TALL + SPACE_Y)
            now = tile.o.x < .05
            tile.w, tile.slot = wide, (x, y)
            if tile is self.held:
                return
            if self.held and not now and abs(y - tile.y.to) > 4 and abs(x - tile.x.to) > wide and tile.dive.x < .08:
                tile.dive.jump(1)
                tile.dive.aim(0, (.52, 1.))
            move(tile.x, x, SLIDE, now)
            move(tile.y, y, SLIDE, now)

        move(self.count, float(self.only))
        y = self.TOP
        if self.only:
            for i, tile in enumerate(chosen):
                put(tile, i, self.TOP)
            for tile in self.tiles:
                on = self.picked(tile)
                move(tile.o, float(on), PAGE if on else OUT)
            for _, _, seen in self.heads:
                move(seen, 0, OUT)
        else:
            for group, (_, top, seen) in enumerate(self.heads):
                move(top, y)
                move(seen, 1)
                y += 28
                self.tops[group] = y
                own = [t for t in self.line() if t.group == group]
                for i, tile in enumerate(own):
                    put(tile, i, y)
                    move(tile.o, 1)
                y += -(-len(own) // n) * (TALL + SPACE_Y) + 10
        self.update()

    def show_only(self, only, still=False):
        self.only = self.desk.only = only
        self.place(still)
        self.desk.hint()

    def resume(self):
        self.order = daily_order.arranged(self.task.config)
        for tile in self.tiles:
            if not tile.plain:
                tile.on.jump(self.picked(tile))
                tile.badge.jump(self.picked(tile))
        self.place(True)

    def resizeEvent(self, _):
        self.place(True)

    # ---- 画 ----
    def paintEvent(self, event):
        d = self.devicePixelRatioF()
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
            p.setClipRect(event.rect())
            for name, top, seen in self.heads:
                if seen.x > .02:
                    p.setOpacity(cut(seen.x))
                    p.setFont(font(13, 500))
                    p.setPen(theme.color('text_secondary'))
                    p.drawText(QRectF(self.LEFT + 4, top.x, 300, 20), Qt.AlignLeft | Qt.AlignVCenter, name)
            p.setOpacity(1)
            self.scene(p, d, frost=self.frosted)
            self.desk.soften(p, self)
            if self.focus in self.tiles and self.hasFocus():
                p.setPen(theme.color('link'))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(self.focus.rect().adjusted(1.5, 1.5, -1.5, -1.5), 22, 22)

    def scene(self, p, d, skip=None, frost=None):
        level = lambda t: 2 if t is self.held or t.up.x > .01 else 0 if t.dive.x > .01 else 1
        clip = p.clipBoundingRect() if p.hasClipping() else None
        for tile in sorted(self.tiles, key=level):
            if tile is not skip and (clip is None or clip.intersects(tile.rect().adjusted(-44, -40, 44, 48))):
                tile.paint(p, d, cut(self.count.x), frost)

    def frosted(self, p, rect, tile):
        """拿起来的那块，底下的字被玻璃化开。"""
        d = self.devicePixelRatioF()
        area = tile.rect()

        def under(q):
            self.desk.sky(q, self)
            self.scene(q, 1., skip=tile)

        image, source = glass.frost(under, area, d)
        p.save()
        p.setOpacity(p.opacity() * cut(tile.up.x))
        p.setClipPath(glass.shape(rect, 24), Qt.IntersectClip)
        p.drawImage(rect, image, source)
        p.restore()

    # ---- 勾选 ----
    def keep(self):
        order, values = list(self.order), {t.key: self.picked(t) for t in self.tiles}

        def back():
            self.order = order
            daily_order.save(self.task.config, order)
            for tile in self.tiles:
                if self.picked(tile) != values[tile.key]:
                    self.task.config[tile.key] = values[tile.key]
                    tile.tick(values[tile.key], (0., 0.))
            self.changed()
            self.place()
        return back

    def changed(self):
        self.words()
        self.desk.counted()

    def toggle(self, tile, at=(0., 0.)):
        if self.running:
            tile.x.v += 240
            tile.x.aim(tile.x.to, (.24, .34))
            self.desk.hint('运行中，停止后可以修改')
            return
        back, on = self.keep(), not self.picked(tile)
        self.task.config[tile.key] = on
        tile.tick(on, at)
        self.changed()
        if self.only:
            def gone():
                if self.desk.board is not self or self.isHidden():
                    return
                self.place()
                self.desk.hint(f'已拿掉「{tile.name}」', back)
            clock.after(.17, gone)
        else:
            self.place()

    # ---- 拖动 ----
    def mates(self, tile):
        return [t for t in self.line() if (self.picked(t) if self.only else t.group == tile.group)]

    def shift(self, own, start, to):
        tile = own.pop(start)
        own.insert(to, tile)
        self.order.remove(tile.key)
        if to + 1 < len(own):
            at = self.order.index(own[to + 1].key)
        else:
            at = self.order.index(own[to - 1].key) + 1
        self.order.insert(at, tile.key)
        self.order = daily_order.grouped(self.order)

    def told(self, tile, back):
        daily_order.save(self.task.config, self.order)
        self.desk.hint(f'「{tile.name}」改到第 {tile.no} 个' if self.picked(tile) else '已调整顺序', back)

    def over(self, tile):
        """明显更近才换位置，在边上来回蹭不会抖。"""
        n, wide = self.columns()
        own = self.mates(tile)
        top = self.TOP if self.only else self.tops[tile.group]
        x, y, start = tile.x.x - self.LEFT, tile.y.x - top, own.index(tile)
        cell = (cut(round(y / (TALL + SPACE_Y)), 0, -(-len(own) // n) - 1) * n + cut(round(x / (wide + SPACE_X)), 0, n - 1))
        to = min(int(cell), len(own) - 1)
        off = lambda i: hypot(x - i % n * (wide + SPACE_X), y - i // n * (TALL + SPACE_Y))
        if to == start or cell < len(own) and off(to) > off(start) - 14:
            return
        self.shift(own, start, to)
        self.place()

    def mousePressEvent(self, event):
        pos = event.position()
        tile = self.hit(pos)
        self.focus = None
        if not tile:
            return
        self.desk.stage.stop()
        if event.button() == Qt.RightButton:
            self.open(tile)
            return
        if event.button() != Qt.LeftButton or self.held:
            return
        tile.press.aim(.97, OUT)
        now = monotonic()
        self.down = dict(tile=tile, start=pos, last=pos, at=now, v=[0., 0.], arrow=self.arrow(tile, pos), up=False,
                         off=(tile.x.x - pos.x(), tile.y.x - pos.y()), order=list(self.order), back=None)

    mouseDoubleClickEvent = mousePressEvent

    def mouseMoveEvent(self, event):
        pos, hand = event.position(), self.down
        if not hand:
            self.hover(pos)
            return
        tile, now = hand['tile'], monotonic()
        if not hand['up']:
            if self.running or hypot(pos.x() - hand['start'].x(), pos.y() - hand['start'].y()) < 5:
                return
            hand.update(up=True, back=self.keep(), off=(tile.x.x - pos.x(), tile.y.x - pos.y()))
            self.held = tile
            self.desk.close_sheet()
            tile.press.aim(1, LIGHT)
            tile.light.aim(0)
            tile.up.aim(1, (.30, .70))
            self.setCursor(Qt.ClosedHandCursor)
        dt = max(now - hand['at'], .006)
        for i, move in enumerate((pos.x() - hand['last'].x(), pos.y() - hand['last'].y())):
            hand['v'][i] = mix(hand['v'][i], move / dt, .4)
        hand.update(last=pos, at=now)
        tile.x.jump(hand['off'][0] + pos.x())
        tile.y.jump(hand['off'][1] + pos.y())
        tile.turn.aim(cut(hand['v'][0] * .0022, -2.8, 2.8), (.26, .9))

        def rest():
            if self.down is hand and hand['at'] == now:
                tile.turn.aim(0, (.5, .7))
                hand['v'] = [0., 0.]
        clock.after(.07, rest)
        self.over(tile)

    def mouseReleaseEvent(self, event):
        hand, self.down = self.down, None
        if not hand or event.button() != Qt.LeftButton:
            return
        tile = hand['tile']
        tile.press.aim(1, POP)
        if hand['up']:
            self.drop(hand)
        elif self.hit(event.position()) is tile:
            if (hand['arrow'] or tile.plain) and not self.running:
                self.open(tile)
            else:
                self.toggle(tile, (event.position().x() - tile.x.x - tile.w / 2, event.position().y() - tile.y.x - TALL / 2))
        self.hover(event.position())

    def drop(self, hand, undo=False):
        tile, v = hand['tile'], hand['v'] if monotonic() - hand['at'] < .09 else [0., 0.]
        self.held = None
        if undo:
            hand['back']()
        tile.x.v, tile.y.v = cut(v[0], -2200, 2200), cut(v[1], -2200, 2200)
        tile.x.aim(tile.slot[0], DROP)
        tile.y.aim(tile.slot[1], DROP)
        tile.up.aim(0, (.44, .82))
        tile.turn.aim(0, (.55, .55))
        if not undo and self.order != hand['order']:
            self.told(tile, hand['back'])

    def cancel(self):
        """按 Esc 把正在拖的放回原处。"""
        hand, self.down = self.down, None
        if hand and hand['up']:
            self.drop(hand, True)
            return True

    def keyPressEvent(self, event):
        self.desk.stage.stop()
        key, line = event.key(), [t for t in self.line() if t.o.to]
        if not self.only:
            line.sort(key=lambda t: (t.group, self.rank(t)))
        n = self.columns()[0]
        step = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -n, Qt.Key_Down: n}.get(key)
        if key == Qt.Key_Escape and self.cancel():
            return
        if step and line:
            if self.focus not in line:
                self.focus = line[0]
            elif event.modifiers() & Qt.AltModifier and not self.running:
                own, back = self.mates(self.focus), self.keep()
                start = own.index(self.focus)
                to = int(cut(start + step, 0, len(own) - 1))
                if to != start:
                    self.shift(own, start, to)
                    self.place()
                    self.told(self.focus, back)
            else:
                self.focus = line[int(cut(line.index(self.focus) + step, 0, len(line) - 1))]
            self.update()
        elif key in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter) and self.focus in line:
            self.open(self.focus) if self.focus.plain else self.toggle(self.focus)
        elif key == Qt.Key_Menu and self.focus in line:
            self.open(self.focus)
        else:
            super().keyPressEvent(event)

    def open(self, tile):
        if self.running:
            return self.toggle(tile)
        if not tile.keys:
            return self.desk.hint('这一项没有需要改的设置')
        self.desk.open_sheet(self, tile, cut(self.count.x))

    # ---- 运行 ----
    def follow(self, active):
        """跟着这一轮的进度走：正在做的铺光，做完的打勾，没做成的标出来。"""
        if active != self.running:
            self.running = active
            if active:
                self.was = self.only
                self.desk.close_sheet()
                self.desk.choose(1)
            elif getattr(self, 'was', None) is False:
                self.desk.choose(0)
        steps = daily_order.progress(self.task)
        for tile in self.tiles:
            state, text, seconds = steps.get(tile.key, ('', '', 0))
            for label, brief in BRIEF:  # 卡片上放不下完整的话，全文在「本次进度」
                text = brief if text.startswith(label) else text
            now, over = active and state == 'now', state in ('done', 'fail', 'skip')
            if now and not tile.glow.to:
                tile.flow.jump(0)
                tile.glow.aim(1)
                tile.flow.aim(.9, (30., 1.))
            elif not now and tile.glow.to:
                tile.flow.aim(1, (.26, 1.))
                tile.glow.aim(0, (.5, 1.))
            tile.done.aim(float(state == 'done'), POP)
            tile.fail.aim(float(state == 'fail'), LIGHT)
            tile.live = now
            took = f' · {int(seconds // 60)}:{int(seconds % 60):02d}' if seconds and over else ''
            tile.say.say(text + took if (now or over) and text else tile.words())
        self.update()


class More(QWidget):
    """小窗最下面那一条「全部设置 ›」。"""
    clicked = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.over, self.held = Spring(0, LIGHT, .004, [self.update]), Spring(1, LIGHT, .001, [self.update])
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.setAccessibleName('全部设置')

    def enterEvent(self, _):
        self.over.aim(1)

    def leaveEvent(self, _):
        self.over.aim(0)

    def mousePressEvent(self, _):
        self.held.aim(.97, OUT)

    def mouseReleaseEvent(self, event):
        self.held.aim(1, POP)
        if self.rect().contains(event.position().toPoint()):
            self.clicked.emit()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, _):
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
            p.translate(QRectF(self.rect()).center())
            p.scale(self.held.x, self.held.x)
            p.translate(-QRectF(self.rect()).center())
            p.setPen(Qt.NoPen)
            p.setBrush(theme.color('tile'))
            p.setOpacity(.78 + .22 * self.over.x)
            p.drawRoundedRect(self.rect(), 17, 17)
            p.setOpacity(1)
            p.setFont(font(13))
            p.setPen(theme.color('text'))
            wide = QFontMetricsF(font(13)).horizontalAdvance('全部设置')
            x = (self.width() - wide - 18) / 2
            p.drawText(QRectF(x, 0, wide + 4, self.height()), Qt.AlignLeft | Qt.AlignVCenter, '全部设置')
            p.drawPixmap(QPointF(x + wide + 7 + 2 * self.over.x, self.height() / 2 - 5.5),
                         icon('next', theme.color('text_secondary').name(), 11, self.devicePixelRatioF()))


def deal(owner, parent, keys, kind):
    for _ in deal_rows(owner, parent, keys, kind):
        pass


def deal_rows(owner, parent, keys, kind):
    """小窗和任务卡片共用。保留原来的控件和焦点，收起一半又点开就让同一行往回走。"""
    old = {f.key: f for f in owner.fields}
    live = seen(parent)
    fields = []
    for key in keys:
        field = old.pop(key, None)
        if field is None:
            field = Field(owner.task, key, kind, SYMBOL.get(short(key), 'gear'), parent=parent)
            field.changed.connect(owner.edited)
            field.reveal = Spring(0, FOLD, .002)
            if kind == 'card':
                field.lit.heard.append(owner.update)
            yield
        fields.append(field)
    for i, field in enumerate(owner.fields):
        if field.key in old:
            fields.insert(i, field)
    owner.fields = fields
    for field in fields:
        on = field.key not in old
        field.setEnabled(on)
        spring = field.reveal
        spring.heard = []
        spring.aim(on) if live else spring.jump(on)
        spring.heard = [owner.arrange]
    owner.arrange()


def place_fields(fields, x, y, wide, gap):
    """从上方那一项下面露出来。下方的行和按钮跟着挪，露出的部分就能点。"""
    # 一起展开的几行从上往下依次露出来。
    for progress, group in groupby(fields, key=lambda f: f.reveal.x):
        rows = list(group)
        for i, field in enumerate(rows):
            field.portion = cut(len(rows) * progress - i)
    for field in fields[:]:
        k = field.portion
        if not field.reveal.x and not field.reveal.to:
            fields.remove(field)
            field.hide()
            field.deleteLater()
            continue
        high = max(field.minimumHeight(), field.preferred_height(wide))
        height = round(high * k)
        field.setGeometry(x, y + height - high, wide, high)
        if height < high:
            field.setMask(QRegion(0, high - height, wide, height))
        elif not field.mask().isEmpty():
            field.clearMask()
        field.setVisible(height > 0)
        y += height + round(gap * k)
    return y


class AdvancedRow(Field):
    """高级设置末尾的手动任务。运行和编辑都用执行器里的同一个实例。"""

    def __init__(self, sheet, task):
        super().__init__(task, task.entry_title, 'line', text=task.entry_text, parent=sheet.rows)
        self.setFixedHeight(self.control.height())
        self.go.clicked.connect(lambda: sheet.desk.play(task))
        self.settings.clicked.connect(sheet.toggle_settings)
        self.refresh()

    def _make(self):
        buttons = QWidget()
        self.go = Pill('glass', '运行', 'play', buttons)
        self.settings = Pill('soft', symbol='gear', parent=buttons)
        self.settings.setToolTip(self.name + '的设置')
        self.settings.setAccessibleName(self.settings.toolTip())
        self.settings.move(self.go.width() + 4, 4)
        buttons.setFixedSize(self.settings.x() + self.settings.width(), 64)
        return buttons

    def parts(self):
        return dict(name=QRectF(12, 0, 140, 36), text=QRectF(12, 38, self.width() - 24, 22))

    def refresh(self):
        active = base.task_active(self.task)
        self.go.set('停止' if active else '继续' if self.task.enabled and self.task.paused else '运行',
                    'stop' if active else 'play')


def limit_weekly_counts(owner, key):
    """新任务页里两个周本次数是原生 Stepper：一项改大后，自动把另一项压到合计不超过 3。"""
    from src.daily_flow import consumption_plan as cp
    keys = tuple(cp.WEEK_COUNT_KEYS.values())
    if key not in keys:
        return
    other = next((k for k in keys if k != key), None)
    field = next((f for f in getattr(owner, 'fields', ()) if getattr(f, 'key', None) == other), None)
    control = getattr(field, 'control', None)
    if other is None or not hasattr(control, 'turn'):
        return
    value = owner.task.config.get(key, 0)
    allowed = max(0, cp.WEEKLY_MAX_COUNT - value) if type(value) is int else 0
    if control.value > allowed:
        control.turn(allowed - control.value, 1)


class Sheet(QWidget):
    """点箭头：这一块自己展开成设置，改完收回去。最上面一行就是它本身，小结跟着设置变；半路再点会原路折返。"""
    PAD, WIDE, HEAD = 60, 316, 64

    def __init__(self, desk, owner, tile, count):
        self.host = desk.window()
        super().__init__(self.host)
        self.desk, self.owner, self.tile, self.count = desk, owner, tile, count
        self.task, self.on, self.ready, self.images, self.fields = tile.task, False, False, [], []
        self.plan, self.plain_keys, self.plan_after = None, [], None
        from src import daily_extended_ui as extended
        self.WIDE = extended.sheet_width(self.task, tile)
        self.back = None
        self.grow = Spring(0, WINDOW, .002, [self.follow])
        self.rows = QWidget(self)
        self.rows.hide()
        self.keys = tile.keys
        task = registry.advanced_task(self.task) if tile.key == ADVANCED else None
        self.action = AdvancedRow(self, task) if task else None
        self.all = None
        if (tile.task is not owner.task
                or extended.has_full_settings(self.task, tile)
                or len(shown(self.task, tile.every)) > len(shown(self.task, tile.keys))):
            self.all = More(self.rows)
            self.all.clicked.connect(lambda: desk.unfold(self))
        self.build()
        self.setMouseTracking(True)
        QApplication.instance().installEventFilter(self)
        self.turn(True)
        self.ready = True
        self.follow()
        self.shoot()
        self.show()
        self.raise_()

    def build(self):
        from src import daily_extended_ui as extended
        from src.daily_flow import consumption_plan as cp
        if self.plan is not None:
            self.plan.hide()
            self.plan.setParent(None)
            self.plan.deleteLater()
            self.plan = None
        keys = extended.sheet_field_keys(self.task, shown(self.task, self.keys))
        if type(self.task).__name__ == 'DailyUnifiedTask' and cp.EDIT_TRAIN_PLAN_KEY in keys:
            # 内嵌清单编辑器：不进 deal 的 Field 列表，由 arrange 按自身高度排在原生字段后面。
            from src.consumption_ui import InlineTrainingPlanEditor
            keys = [k for k in keys if k != cp.EDIT_TRAIN_PLAN_KEY]
            self.plan = InlineTrainingPlanEditor(self.task)
            self.plan.setParent(self.rows)
            self.plan.value_changed.connect(self.plan_edited)
            self.plan.show()
            self.WIDE = max(316, min(500, self.plan.preferred_width() + 16))
        self.plain_keys = list(keys)
        deal(self, self.rows, keys, 'card' if roam_topup.ENABLED_KEY in keys else 'line')

    def toggle_settings(self):
        # 同名设置也不能复用常驻的控件，它们写入不同的配置文件。
        for field in self.fields:
            field.hide()
            field.deleteLater()
        self.fields = []
        if self.plan is not None:
            self.plan.hide()
            self.plan.setParent(None)
            self.plan.deleteLater()
            self.plan = None
        editing = self.task is self.tile.task
        self.task = self.action.task if editing else self.tile.task
        self.keys = [*common(self.task), *self.task.advanced_keys] if editing else self.tile.keys
        self.action.settings.set(symbol='back' if editing else 'gear')
        self.action.settings.setToolTip('返回常驻设置' if editing else self.action.name + '的设置')
        self.action.settings.setAccessibleName(self.action.settings.toolTip())
        self.build()

    def arrange(self):
        editing = self.task is not self.tile.task
        y = place_fields(self.fields, 0, self.action.height() if editing else 0, self.WIDE - 16, 0)
        if self.action:
            self.action.setGeometry(0, 0 if editing else y, self.WIDE - 16, self.action.height())
            self.action.show()
            if not editing:
                y += self.action.height()
        if self.plan is not None:
            high = max(44, self.plan.fit_height(self.WIDE - 16))
            self.plan.setGeometry(0, y, self.WIDE - 16, high)
            self.plan.show()
            y += high
        if self.all:
            self.all.setGeometry(0, y, self.WIDE - 16, 38)
            self.all.show()
            y += 38
        self.rows.setFixedSize(self.WIDE - 16, y + 12)
        self.high = self.HEAD + y + (8 if self.all else 12)
        self.follow()

    def edited(self, key):
        limit_weekly_counts(self, key)
        from src import daily_extended_ui as extended
        if [f.key for f in self.fields if f.reveal.to] != extended.sheet_field_keys(self.task, shown(self.task, self.keys)):
            self.build()
        elif self.plan is not None:
            QTimer.singleShot(0, self, lambda: (self.arrange(), self.follow()))
        self.tile.say.say(self.tile.words())
        self.desk.edited(self)

    def plan_edited(self, *_):
        """清单行变化后立即更新小结，并在本轮事件结束后重新量高度。"""
        self.tile.say.say(self.tile.words())
        self.desk.edited(self)
        QTimer.singleShot(0, self, lambda: (self.arrange(), self.follow()))

    def turn(self, on=None):
        on = not self.on if on is None else on
        if on == self.on:
            return
        self.on = on
        if self.rows.isVisible() or not self.images:
            rows = [*self.fields, self.plan, self.all, self.action]
            self.images = [picture(f) for f in sorted(filter(None, rows), key=lambda f: f.y())]
        self.rows.hide()
        self.shoot()
        self.grow.aim(float(on), WINDOW if on else CLOSE)

    def shoot(self):
        """开合的时候底下是静止的：拍下来垫着，不用每帧重画。底下正在动就不拍，照实画。"""
        self.back = None
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        if not self.ready or any(s in clock.moving for t in self.owner.tiles for s in (t.x, t.y, t.on, t.o)):
            return
        if any(twin.moving for twin in self.host.findChildren(Twin, options=Qt.FindDirectChildrenOnly)):
            return  # 说明或面板正在收回去，拍下来会停在半路
        area, d = self.geometry(), self.devicePixelRatioF()
        shown, self.tile.hide = self.isVisible(), 1.
        self.hide()
        back = self.host.grab(area)
        self.setVisible(shown)
        self.tile.hide = cut(self.grow.x * 3.5)

        def under(q):
            q.drawPixmap(area.topLeft(), back)

        self.back = back, area, glass.frost(under, QRectF(area), d, 24)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

    def close_now(self):
        self.ready, self.tile.hide = False, 0.
        self.owner.update()
        QApplication.instance().removeEventFilter(self)
        if self.desk.sheet is self:
            self.desk.sheet = None
        self.hide()
        self.deleteLater()

    def small(self):
        corner = self.owner.mapTo(self.host, self.tile.rect().topLeft())
        return QRectF(corner.x(), corner.y(), self.tile.w, TALL)

    def big(self):
        a, w, h = self.small(), self.host.width(), self.host.height()
        return QRectF(cut(a.x(), 14, w - self.WIDE - 14), cut(a.y(), 14, max(14, h - self.high - 16)), self.WIDE, self.high)

    def follow(self):
        x = self.grow.x
        if not self.ready:
            return None
        if not self.on and x < .012:
            return self.close_now()
        a, b = self.small(), self.big()
        self.plate = QRectF(mix(a.x(), b.x(), x), mix(a.y(), b.y(), x), mix(a.width(), b.width(), x), mix(a.height(), b.height(), x))
        area = self.plate.united(b).toAlignedRect().adjusted(-self.PAD, -self.PAD, self.PAD, self.PAD)
        if self.geometry() != area:
            self.setGeometry(area)
        hide = cut(x * 3.5)
        if self.tile.hide != hide:
            self.tile.hide = hide
            if self.back is None:
                self.owner.update()
        still = self.on and x == 1 and not self.grow.v
        if still:
            corner = self.plate.topLeft() - QPointF(self.pos())
            self.rows.move(round(corner.x() + 8), round(corner.y() + self.HEAD))
            if not self.rows.isVisible():
                self.back = None
                self.setAttribute(Qt.WA_OpaquePaintEvent, False)
                self.owner.update()
            self.rows.show()
        self.update()

    def under(self, q):
        self.desk.host_sky(q)
        corner = self.owner.mapTo(self.host, QPointF(0, 0))
        q.translate(corner)
        self.owner.scene(q, 1., skip=self.tile)
        q.translate(-corner)

    def paintEvent(self, _):
        d, x = self.devicePixelRatioF(), self.grow.x
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
            p.translate(-self.pos())
            rect = QRectF(snapped(self.plate.x(), d), snapped(self.plate.y(), d), self.plate.width(), self.plate.height())

            if self.back and self.back[1] == self.geometry():
                shot, area, (image, whole) = self.back
                p.drawPixmap(area.topLeft(), shot)
                k = whole.width() / area.width()
                source = QRectF(whole.x() + (rect.x() - area.x()) * k, whole.y() + (rect.y() - area.y()) * k, rect.width() * k, rect.height() * k)
            else:
                image, source = glass.frost(self.under, rect, d, 24)
            p.save()
            p.setClipPath(glass.shape(rect, 25))
            p.drawImage(rect, image, source)
            p.restore()
            glass.plate(p, rect, 'window', d)
            head = QRectF(rect.x(), rect.y(), rect.width(), TALL)
            self.tile.face(p, head, d, self.count, 90 * cut(x))
            if self.rows.isVisible():
                return
            p.setClipPath(glass.shape(rect, 25))
            y = rect.y() + self.HEAD
            for i, image in enumerate(self.images):
                high = image.height() / d
                seen = cut((x - .26 - i * .05) * 2.4)
                if seen > 0:
                    p.setOpacity(seen)
                    p.drawPixmap(QPointF(rect.x() + 8, y - (1 - cut(x)) * (12 + 7 * i)), image)
                y += high

    def mousePressEvent(self, event):
        pos = event.position() + QPointF(self.pos())
        if not self.plate.contains(pos):
            return self.turn(False)
        if pos.y() < self.plate.y() + self.HEAD:
            self.turn()
        elif not self.rows.isVisible() and self.on:
            self.grow.jump(1)  # 还没展开完就点：直接到位，这一下照样算数
            child = self.rows.childAt(self.rows.mapFrom(self, event.position().toPoint()))
            if child:
                again = event.__class__(event.type(), QPointF(child.mapFrom(self, event.position().toPoint())), event.globalPosition(),
                                        event.button(), event.buttons(), event.modifiers())
                QApplication.sendEvent(child, again)

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.MouseButtonPress and isinstance(obj, QWidget) and obj is not self:
            if obj.window() is self.host and not self.isAncestorOf(obj) and not inside(obj, Menu):
                self.turn(False)
        elif kind == QEvent.KeyPress and event.key() == Qt.Key_Escape and isinstance(obj, QWidget) and self.on:
            if not any(m.isVisible() for m in self.host.findChildren(Menu)):
                self.turn(False)
                return True
        return False


def inside(widget, kind):
    while widget is not None:
        if isinstance(widget, kind):
            return True
        widget = widget.parentWidget()
    return False


class Cards(QScrollArea):
    """设置卡片，加上「更多设置」的几组。"""
    LEFT = 30

    def __init__(self, desk, task, keys, more, parent):
        super().__init__(parent)
        self.setFrameShape(QFrame.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setStyleSheet('QScrollArea, QWidget#cards {background: transparent; border: none}')
        self.viewport().setAutoFillBackground(False)
        self.body = CardsBody(desk, task, keys, more, self)
        self.body.setObjectName('cards')
        self.setWidget(self.body)


class CardsBody(Panel):
    def __init__(self, desk, task, keys, more, area):
        super().__init__(desk, task, None)
        self.area, self.keys, self.fields = area, keys, []
        self.config_type = task.config_type
        self.plan, self.plain_keys = None, []
        self.tiles = [Tile(self, name, name, symbol, text, own, own) for name, symbol, own, text in more]
        self.title = 0
        self.build()

    def build(self):
        from src import daily_extended_ui as extended
        from src.daily_flow import consumption_plan as cp
        if self.plan is not None:
            self.plan.hide()
            self.plan.setParent(None)
            self.plan.deleteLater()
            self.plan = None
        keys = extended.sheet_field_keys(self.task, shown(self.task, self.keys))
        self.plan_after = None
        if type(self.task).__name__ == 'DailyUnifiedTask' and cp.EDIT_TRAIN_PLAN_KEY in keys:
            from src.consumption_ui import InlineTrainingPlanEditor
            self.plan_after = keys.index(cp.EDIT_TRAIN_PLAN_KEY)
            keys = [k for k in keys if k != cp.EDIT_TRAIN_PLAN_KEY]
            self.plan = InlineTrainingPlanEditor(self.task)
            self.plan.setParent(self)
            self.plan.value_changed.connect(self.plan_edited)
            self.plan.show()
        self.plain_keys = list(keys)
        deal(self, self, keys, 'card')
        self.arrange()

    def edited(self, key):
        limit_weekly_counts(self, key)
        from src import daily_extended_ui as extended
        if [f.key for f in self.fields if f.reveal.to] != extended.sheet_field_keys(self.task, shown(self.task, self.keys)):
            self.build()
        self.dims()
        self.desk.edited(self)

    def plan_edited(self, *_):
        """整页里改清单后也立即重新排卡，避免下面的原生字段被遮挡。"""
        self.arrange()
        self.desk.edited(self)

    def dims(self):
        """前一项没开时，跟着它才有用的那几项先变淡。"""
        config = self.task.config
        allow = next((config.get(f.key) for f in self.fields if short(f.key) == '允许消耗精力领奖'), None)
        for field in self.fields:
            if short(field.key) in ('领取倍率', '体力药上限', '本轮精力预算', '预留精力'):
                field.set_dim(allow is False)

    def arrange(self):
        x, wide = Cards.LEFT, min(max(self.width() - Cards.LEFT - 14, 280), 900)
        if self.plan is not None and self.plan_after is not None:
            # 「全部设置」和卡片小窗同序：消耗方式下面紧接着清单，不再藏在整页最后。
            before, after = self.fields[:self.plan_after], self.fields[self.plan_after:]
            y = place_fields(before, x, 8, wide, 10)
            high = max(44, self.plan.fit_height(wide))
            self.plan.setGeometry(x, y, wide, high)
            self.plan.show()
            y += high + 10
            y = place_fields(after, x, y, wide, 10)
            self.fields = [*before, *after]
        else:
            y = place_fields(self.fields, x, 8, wide, 10)
        self.title, reset = y + 10, self.desk.reset
        if reset.parent() is self:
            reset.move(int(x + wide - reset.width()), y + 4)
        if self.tiles:
            y += 40
            n = max(1, min(4, int((wide + SPACE_X) // (TILE - 26 + SPACE_X))))
            each = (wide - SPACE_X * (n - 1)) / n if wide < n * TILE + SPACE_X * (n - 1) else TILE
            for i, tile in enumerate(self.tiles):
                tile.w = each
                tile.x.jump(x + i % n * (each + SPACE_X))
                tile.y.jump(y + i // n * (TALL + SPACE_Y))
            y += -(-len(self.tiles) // n) * (TALL + SPACE_Y)
        elif reset.parent() is self:
            y += 36
        self.setMinimumHeight(int(y + 24))
        self.dims()
        self.update()

    def resizeEvent(self, _):
        self.arrange()

    def scene(self, p, d, skip=None, frost=None):
        clip = p.clipBoundingRect() if p.hasClipping() else None
        if clip is not None:
            m = glass.MARGIN
            clip.adjust(-m, -m, m, m)
        for field in self.fields:
            box = QRectF(field.geometry())
            k = field.portion
            box.setTop(box.bottom() - round(box.height() * k))
            if box.height() > 1 and (clip is None or clip.intersects(box)):
                p.save()
                p.setOpacity(p.opacity() * k)
                glass.plate(p, box, 'card', d, lit=.8 * cut(field.lit.x))
                p.restore()
        for tile in self.tiles:
            if tile is not skip and (clip is None or clip.intersects(tile.rect())):
                tile.paint(p, d)

    def paintEvent(self, event):
        d = self.devicePixelRatioF()
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
            p.setClipRect(event.rect())
            if self.tiles:
                p.setFont(font(13, 500))
                p.setPen(theme.color('text_secondary'))
                p.drawText(QRectF(Cards.LEFT + 4, self.title, 300, 20), Qt.AlignLeft | Qt.AlignVCenter, '更多设置')
            self.scene(p, d)
            self.desk.soften(p, self)

    def mousePressEvent(self, event):
        tile = self.hit(event.position())
        if tile and event.button() in (Qt.LeftButton, Qt.RightButton):
            tile.press.aim(.97, OUT)
            self.down = tile

    mouseDoubleClickEvent = mousePressEvent

    def mouseMoveEvent(self, event):
        self.hover(event.position())

    def mouseReleaseEvent(self, event):
        tile, self.down = self.down, None
        if tile:
            tile.press.aim(1, POP)
            if self.hit(event.position()) is tile:
                self.desk.open_sheet(self, tile, 0)


class Stage(QWidget):
    """过渡只盖住要换的部分。拍新内容时挡住它，拍完才开始滑入。"""

    def __init__(self, desk):
        super().__init__(desk.right)
        self.desk, self.movers, self.springs = desk, [], []
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.ground = self.old = self.out = self.job = self.after = self.last = None
        self.cover = 1.
        self.hide()

    def base(self, top):
        right, d = self.desk.right, self.devicePixelRatioF()
        self.setGeometry(right.rect().adjusted(0, top, 0, 0))
        self.ground = QPixmap(self.size() * d)
        self.ground.setDevicePixelRatio(d)
        with QPainter(self.ground) as p:
            p.translate(0, -top)
            self.desk.sky(p, right)
        if top:
            # 页签和按钮的影子有一截落在内容区，跟底一起留在原处。
            right.render(self.ground, QPoint(), QRegion(self.geometry()), QWidget.RenderFlag(0))

    def play(self, movers, springs):
        self.stop()
        self.base(0)
        self.start(movers, springs)

    def start(self, movers, springs):
        self.movers, self.springs = movers, springs
        for spring in springs:
            spring.heard.append(self.follow)
        self.show()
        self.raise_()

    def leave(self, top, view=None, before=None):
        """切任务时先在旧内容上淡入底色，首帧不用拍照。"""
        self.stop()
        self.base(top)
        self.old, self.before, self.before_y = view, before, top
        if view:
            if view.focusWidget():
                view.focusWidget().clearFocus()
            self.setAttribute(Qt.WA_OpaquePaintEvent, False)
            self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self.out = Spring(1, OUT, .01, [self.update])
        self.start([], [])
        self.out.aim(0)

    def clear_old(self):
        if self.old:
            self.old.hide()
            if self.old not in self.desk.cache.values():
                self.old.deleteLater()
            self.old = None
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def take(self, view):
        """只拍内容。按行滑入时，行间露出的渐变底色和页签阴影不跟着动。"""
        image = QPixmap(self.ground.size())
        image.setDevicePixelRatio(self.ground.devicePixelRatio())
        image.fill(Qt.transparent)
        area = view.geometry()
        tall = max(4, int(100_000 / max(1, area.width()) / image.devicePixelRatio() ** 2) // 4 * 4)
        for y in range(area.y(), area.bottom() + 1, tall):
            if self.isHidden() or view is self.old and self.out.x < .02:
                return
            part = QRect(area.x(), y, area.width(), min(tall, area.bottom() + 1 - y))
            view.render(image, part.topLeft() - self.pos(), QRegion(part.translated(-view.pos())), QWidget.DrawChildren)
            yield
        return image

    def enter(self, view, way):
        self.raise_()
        self.job = self.fill(view, way)
        clock.work(self.job)

    def fill(self, view, way):
        # 滚动条要等排版完成才会出现，出现后卡片会变窄。
        QApplication.sendPostedEvents(view, QEvent.MetaCall)
        self.after = yield from self.take(view)
        springs, movers = [], []
        for i, band in enumerate(self.desk.bands()):
            spring = Spring(0, PAGE, .004)
            springs.append(spring)
            movers.append(self.desk.slide(self.after, band, spring, way * (16 + 4 * i)))
        self.start(movers, springs)
        for i, spring in enumerate(springs):
            if i:
                clock.after(i * .024, lambda s=spring: s in self.springs and s.aim(1))
            else:
                spring.aim(1)

    def follow(self):
        if not any(s in clock.moving for s in self.springs):
            # 只留当前设置页的一张，离开时直接用。改值、滚动、换色和缩放都会清掉它。
            last = self.after if self.y() == 88 else None
            self.stop()
            self.last = last
            return
        if self.after:
            # 快停稳时把最后一点交给真的控件。分数缩放下，照片和窗口的像素起点可能差半格。
            cover = cut((.99 - self.springs[-1].x) * 40)
            if cover < 1 and self.cover == 1:
                with QPainter(self.ground) as p:
                    p.drawPixmap(0, 0, self.after)
                self.setAttribute(Qt.WA_OpaquePaintEvent, False)
            self.cover = cover
        self.update()

    def stop(self):
        clock.drop(self.job)
        self.clear_old()
        for spring in self.springs:
            clock.moving.pop(spring, None)
        clock.moving.pop(self.out, None)
        self.cover = 1.
        self.ground = self.before = self.after = self.last = self.job = None
        self.movers, self.springs = [], []
        self.hide()

    def paintEvent(self, _):
        d = self.devicePixelRatioF()
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
            if self.cover < 1:
                p.setOpacity(self.cover)
                p.drawPixmap(0, 0, self.ground)
                return
            if self.old:
                p.setOpacity(1 - cut(self.out.x))
            p.drawPixmap(0, 0, self.ground)
            if self.before and self.out.x > .01:
                p.setOpacity(cut(self.out.x))
                p.drawPixmap(0, self.before_y - self.y(), self.before)
            p.setOpacity(1)
            for mover in self.movers:
                p.save()
                mover(p, d)
                p.restore()


class Desk(QWidget):
    """整个任务页。"""

    def __init__(self, page):
        super().__init__(page)
        self.page, self.task, self.trigger, self.only = page, None, False, False
        self.cache, self.job, self.making = {}, None, None
        self.board = self.cards = self.info = self.sheet = self.came = self.note = None
        self.list = TaskList(page)
        self.list.setParent(self)
        self.list.picked.connect(page.select_task)
        self.list.play.connect(self.play)
        self.list.switched.connect(self.switch)
        self.list.resumed.connect(self.resume)
        self.right = QWidget(self)
        self.right.installEventFilter(self)

        def head():
            self.right.update(0, 0, self.right.width(), 88)

        self.title, self.sub, self.tip = Roll(head, 26), Roll(head, 12), Roll(self.right.update)
        self.tabs = Segments(['全部', '已选', '本次进度'], 0, 42, parent=self.right)
        self.tabs.picked.connect(self.tab)
        self.back = Pill('glass', '一键日常', 'back', self.right)
        self.help = Pill('round', symbol='info', parent=self.right)
        self.presets = Pill('glass', '日常方案', parent=self.right)
        self.presets.setToolTip('保存当前清单，或预览并切换日常方案')
        self.presets.hide()
        self.presets.clicked.connect(self.open_presets)
        self.resume_preview = Pill('glass', '恢复预览', parent=self.right)
        self.resume_preview.setToolTip('只读预览上轮中断进度与可继续项目（不自动开跑）')
        self.resume_preview.hide()
        self.resume_preview.clicked.connect(self.open_resume_preview)
        self.hold = Pill('round', symbol='pause', parent=self.right)
        self.go = Pill('go', '运行', 'play', self.right)
        self.power = Toggle(parent=self.right)
        self.undo = Pill('soft', '撤销', parent=self.right)
        self.reset = Pill('soft', '恢复默认', 'reset', self.right)
        self.schedule = Pill('soft', '定时开始', 'clock', self.right)
        self.schedule.hide()
        self.schedule.clicked.connect(self.open_schedule)
        for widget in (self.back, self.hold, self.power, self.undo):
            widget.hide()
        self.help.setToolTip('使用说明')
        self.hold.setToolTip('暂停')
        self.back.clicked.connect(self.fold)
        self.help.clicked.connect(self.explain)
        self.hold.clicked.connect(lambda: self.task and self.task.pause())
        self.go.clicked.connect(lambda: self.play(self.task))
        self.power.toggled.connect(lambda on: self.task and self.switch(self.task, on))
        self.undo.clicked.connect(self.take_back)
        self.reset.clicked.connect(self.restore)
        self.stage = Stage(self)
        self.said, self.undone, self.strip, self.busy, self.moved = 0, None, None, False, []
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.setMinimumSize(0, 0)
        theme.changed.connect(self.repaint_all)

    # ---- 排版 ----
    def resizeEvent(self, _):
        self.list.setGeometry(0, 0, LIST, self.height())
        self.right.setGeometry(LIST, 0, max(self.width() - LIST, 0), self.height())
        self.stage.stop()
        self.arrange()

    def arrange(self):
        w = self.right.width()
        x = w - 14
        if not self.power.isHidden():
            self.power.move(w - 14 - self.power.width(), 24)
            x = w - 24 - self.power.width()
        for widget in (self.go, self.hold, self.help, self.presets, self.resume_preview, self.back):
            if not widget.isHidden():
                x -= widget.width()
                widget.move(int(x), 14 + (44 - widget.height()) // 2)
                x -= 10
        self.room = x - GAP
        top = 90
        self.tabs.move(GAP, top)
        if self.reset.parent() is self.right:
            self.reset.move(w - 14 - self.reset.width(), top + 7)
            self.schedule.move(self.reset.x() - self.schedule.width() - 8, top + 7)
        head = self.tabs.isVisibleTo(self.right)
        if self.board:
            y = 146 - Board.TOP
            self.board.setGeometry(GAP - Board.LEFT, y, w - GAP + Board.LEFT, self.height() - y)
        for view in (self.cards, self.info):
            if view:
                y = 138 if head else 88
                view.setGeometry(GAP - Cards.LEFT, y, w - GAP + Cards.LEFT, self.height() - y)
        self.place_undo()

    def place_undo(self):
        if not self.undo.isHidden():
            wide = QFontMetricsF(font(13)).horizontalAdvance(self.tip.now)
            self.undo.move(int(self.tabs.geometry().right() + 14 + wide + 12), 90 + 7)

    def eventFilter(self, obj, event):
        if obj is self.right and event.type() == QEvent.Paint:
            self.paint_head()
        return False

    def paint_head(self):
        with QPainter(self.right) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
            wide = max(getattr(self, 'room', 300), 80)
            self.title.paint(p, QRectF(GAP, 10, wide, 44), font(32, 900, True), theme.color('text'))
            self.sub.paint(p, QRectF(GAP + 1, 55, wide, 20), font(13), theme.color('text_secondary'))
            if self.board and not self.board.isHidden():
                x = self.tabs.geometry().right() + 14
                end = self.reset.x() if self.schedule.isHidden() else self.schedule.x()
                self.tip.paint(p, QRectF(x, 101, max(10, end - x - 10), 20), font(13), theme.color('text_secondary'))
            self.soften(p, self.right)

    # ---- 底图 ----
    def host_sky(self, p):
        paint = getattr(self.window(), 'look_paint', None)
        if paint:
            paint(p)
        else:
            p.fillRect(self.window().rect(), theme.color('window'))

    def sky(self, p, widget):
        corner = widget.mapTo(self.window(), QPointF(0, 0))
        p.save()
        p.translate(-corner)
        self.host_sky(p)
        p.restore()

    def soften(self, p, widget):
        """影子和光晕到右边缘时淡出，看不出被切断。"""
        side, d, size = 14, self.devicePixelRatioF(), self.right.size()
        key = size, d, glass.look(), glass.dark(), self.window().size()
        if self.strip is None or self.strip[0] != key:
            image = QPixmap(round(side * d), max(1, round(size.height() * d)))
            image.setDevicePixelRatio(d)
            image.fill(Qt.transparent)
            with QPainter(image) as q:
                q.translate(side - size.width(), 0)
                self.sky(q, self.right)
                q.resetTransform()
                q.setCompositionMode(QPainter.CompositionMode_DestinationIn)
                brush = QLinearGradient(0, 0, side, 0)
                brush.setColorAt(0, Qt.transparent)
                brush.setColorAt(1, Qt.black)
                q.fillRect(QRectF(0, 0, side, size.height()), brush)
            self.strip = key, image
        corner = widget.mapTo(self.right, QPointF(0, 0)) if widget is not self.right else QPointF(0, 0)
        p.drawPixmap(QPointF(size.width() - side, 0) - corner, self.strip[1])

    def repaint_all(self):
        self.strip = None
        self.stage.stop()
        for widget in (self.right, self.board, self.cards and self.cards.body, self.list):
            if widget:
                widget.update()
        if self.info:
            self.info.refresh()

    # ---- 选任务 ----
    def rebuild(self):
        self.list.rebuild(self.page.onetime_tasks, self.page.trigger_tasks)
        self.list.select(self.page.selected_task)
        for view in self.cache.values():
            if view is not self.stage.old:
                view.deleteLater()
        self.cache.clear()

    def cancel_build(self):
        clock.drop(self.job)
        self.job = None
        if self.making:
            self.making.deleteLater()
            self.making = None

    def put_away(self, target):
        """只留最近三页。进度、展开的子页和带定时器的控件不留。"""
        self.close_sheet(True)
        self.cancel_build()
        self.reset.setParent(self.right)
        self.reset.hide()
        main = self.board or self.cards
        if self.board and self.board.running:
            for tile in self.board.tiles:
                tile.flow.jump(0)
                tile.glow.jump(0)
        if main and not any(timer.isActive() for timer in main.findChildren(QTimer)):
            self.cache[self.task] = main
            if len(self.cache) > 3:
                oldest = next(t for t in self.cache if t is not target)
                self.cache.pop(oldest).deleteLater()
        for view in (self.board, self.cards, self.info):
            if view and view is not self.stage.old:
                view.hide()
                if view not in self.cache.values():
                    view.deleteLater()
        self.board = self.cards = self.info = self.came = None
        self.said += 1
        self.undone = None
        for button in (self.tabs, self.back, self.undo):
            button.hide()

    def show_task(self, task, trigger):
        detail = self.page.detail
        detail.task, detail.is_trigger = task, trigger
        if task is self.task and self.came is None:
            self.trigger = trigger
            return self.refresh()
        self.list.select(task)
        animate = self.task is not None and task is not None and seen(self.right)
        stage = self.stage
        if not animate:
            stage.stop()
        elif not stage.isHidden() and not stage.old:
            top = stage.y()
            stage.leave(88, before=stage.after if stage.cover < 1 else stage.grab())
            stage.before_y = top
        elif stage.isHidden():
            old = self.info if self.info and not self.info.isHidden() else self.cards or self.board
            stage.leave(88, None if stage.last else old, stage.last)
        self.put_away(task)
        self.task, self.trigger = task, trigger
        if task is None:
            return
        self.title.say(base.display_name(task).replace('（实验）', ''), still=not animate, start=.6)
        self.sub.say(summary(task), still=not animate, start=.6)
        self.help.setVisible(bool(getattr(task, 'instructions', None)))
        self.busy = bool(base.task_active(task))
        # 单独的重案回顾借用一键日常的执行和收尾，没有日常那张清单，按普通任务显示自己的设置。
        self.daily = bool(getattr(task, 'manual_daily', False)) and not getattr(task, 'weekly_only', False)
        self.words = ['全部', '已选', '本次进度'] if self.daily else ['设置', '本次进度']
        self.refresh()
        cached = self.cache.get(task)
        ready = cached and not stage.old
        if ready and not self.daily:
            ready = shown(task, cached.body.keys) == [f.key for f in cached.body.fields]
        if animate and not ready:
            self.job = self.build()
            clock.work(self.job)
        else:
            for _ in self.build():
                pass

    def build(self):
        stage, task = self.stage, self.task
        if stage.old:
            stage.before = yield from stage.take(stage.old)
            stage.clear_old()
        view = self.cache.pop(task, None)
        if self.daily:
            self.board = view or Board(self, task, self.right)
            if view:
                view.resume()
            self.board.show()
        else:
            if view:
                self.making = view
                for field in view.body.fields:
                    field.refresh()
                view.body.words(still=True)
            else:
                view = self.making = Cards(self, task, [], groups(task), self.right)
                view.verticalScrollBar().valueChanged.connect(self.stage.stop)
                yield
            body = view.body
            body.resize(self.right.width() - GAP + Cards.LEFT, body.height())
            body.keys = common(task)
            yield from deal_rows(body, body, shown(task, body.keys), 'card')
            self.making = None
            self.cards = view
            self.reset.setParent(body)
        self.job = None
        self.counted()
        self.tabs.set_current(int(self.only) if self.daily else 0, False)
        self.hint()
        self.refresh()
        if self.info and not self.info.isHidden():
            return
        if self.cards:
            self.cards.show()
            self.cards.body.arrange()
        if not stage.isHidden():
            top = 88 if self.tabs.isHidden() else 132
            stage.base(top)
            stage.enter(self.board or self.cards, 1)

    def swap(self, change, way=1):
        """只换页签下方。连点时从眼前这一帧接着走。"""
        stage = self.stage
        top = 132
        if not seen(self.right):
            stage.stop()
            return change()
        area = self.right.rect().adjusted(0, top, 0, 0)
        win = self.right.window()
        area.translate(self.right.mapTo(win, QPoint()))
        before = win.grab(area) if stage.isHidden() or stage.cover < 1 else stage.grab()
        stage.stop()
        view = change()
        stage.leave(top, before=before)
        stage.enter(view, way)

    @staticmethod
    def slide(image, band, spring, far):
        def draw(p, d):
            if spring.x > .01:
                p.setOpacity(cut(spring.x * 1.5 - .22))
                y = round(band.y() * d)
                p.drawPixmap(QPointF(0, y / d + snapped(far * (1 - spring.x), d)), image,
                             QRectF(0, y, image.width(), round(band.bottom() * d) - y))
        return draw

    def bands(self):
        """按卡片的行把画面切成几条，进场时依次晚一点点。"""
        w, h, start = self.stage.width(), self.stage.height(), self.stage.y()
        cuts = [start]
        if self.board and not self.board.isHidden():
            cuts += [self.board.y() + t for t in sorted({s.y.to - 5 for s in self.board.tiles if s.o.to})[1:]]
        elif self.cards and not self.cards.isHidden():
            body = self.cards.body
            top = self.cards.y() - self.cards.verticalScrollBar().value()
            cuts += [top + f.y() - 5 for f in body.fields[1:]] + ([top + body.title - 4] if body.tiles else [])
        cuts = sorted({round(c - start) for c in cuts if start <= c < h + start}) + [h]
        return [QRectF(0, a, w, b - a) for a, b in zip(cuts, cuts[1:]) if b > a]

    # ---- 页签 ----
    def tab(self, index):
        name = self.words[index]
        self.close_sheet()
        if name == '本次进度':
            return self.swap(lambda: self.show_info(True))
        if self.info and not self.info.isHidden():
            return self.swap(lambda: self.show_info(False, name == '已选'), -1)
        if self.board:
            self.stage.stop()
            self.board.show_only(name == '已选')

    def choose(self, index):
        self.tabs.set_current(index)
        self.tab(index)

    def show_info(self, on, only=False):
        if on and not self.info:
            self.info = Info(self, self.right)
        view = self.board or self.cards
        if self.info:
            self.info.setVisible(on)
            if on:
                self.info.refresh()
        if not on and self.board:
            self.board.show_only(only, still=True)
        view.setVisible(not on)
        self.arrange()
        self.right.update()
        return self.info if on else view

    def counted(self):
        """页签上的数目；有进度可看时才有第三个页签。"""
        info = bool(self.task.info) or base.task_active(self.task) and not self.trigger
        names = self.words if info else self.words[:-1]
        if self.board:
            names = ['全部', f'已选 {sum(self.board.picked(t) for t in self.board.tiles)}', *names[2:]]
        if self.tabs.options != names:
            if (self.stage.job or self.stage.last) and len(self.tabs.options) != len(names):
                self.stage.stop()
            self.tabs.set_options(names)
        return info

    # ---- 一句话提示 ----
    def hint(self, text=None, back=None):
        if not self.board:
            self.undo.hide()
            return
        board = self.board
        rest = (f'做完一项打一个勾，{registry.STOP_TIP}' if board.running else '点一下加进日常，点箭头改设置' if not board.only
                else '按编号的顺序做，按住可以拖动' if any(board.picked(t) for t in board.tiles)
                else '还没有选，到「全部」里点一下就能加进来')
        self.said += 1
        mine, self.undone = self.said, back
        self.tip.say(text or rest)
        self.undo.setVisible(back is not None)
        self.place_undo()
        if text:
            clock.after(4.6, lambda: self.said == mine and self.hint())

    def take_back(self):
        if self.undone:
            self.undone()
        self.hint()

    def open_schedule(self):
        from src.daily_timer_ui import show_settings
        show_settings(self)

    def open_presets(self):
        if self.daily and self.came is None:
            from src.daily_preset_dialog import show_presets
            show_presets(self)

    def open_resume_preview(self):
        if self.board and self.came is None and self.task is self.board.task:
            from src.daily_resume_dialog import show_resume_preview
            show_resume_preview(self)

    def restore(self):
        task = self.task
        if task is None or base.task_active(task):
            return
        before = dict(task.config)
        task.config.reset_to_default()

        def back():
            for key, value in before.items():
                if key != ADVANCED and task.config.get(key) != value:
                    task.config[key] = value
            self.reload()
        self.reload()
        if self.board:
            self.hint('已恢复默认设置', back)

    def reload(self):
        self.stage.stop()
        if self.board:
            self.board.order = daily_order.arranged(self.task.config)
            for tile in self.board.tiles:
                tile.tick(self.board.picked(tile), (0., 0.))
            self.board.changed()
            self.board.place()
        if self.cards:
            for field in self.cards.body.fields:
                field.refresh()
            self.cards.body.build()
            self.cards.body.words()

    def explain(self):
        """「i」：说明从按钮里长出来，再点一下收回去。"""
        if self.note is None:
            self.note = Help(self)
        if not self.note.isVisible():
            self.note.tell(self.task)
        self.note.toggle(self.help, above=False)

    # ---- 小窗和整页 ----
    def open_sheet(self, owner, tile, count):
        self.stage.stop()
        if self.sheet and self.sheet.tile is tile:
            return self.sheet.turn()
        self.close_sheet()
        self.sheet = Sheet(self, owner, tile, count)

    def close_sheet(self, now=False):
        if self.sheet:
            self.sheet.close_now() if now else self.sheet.turn(False)
            self.sheet = None

    def edited(self, source):
        """小窗和整页改的是同一份设置，改完把另一处也刷新。"""
        self.stage.stop()
        for view in (self.cards.body if self.cards else None, self.board):
            if view and view is not source:
                view.words()
        if self.cards and self.cards.body is not source:
            for field in self.cards.body.fields:
                field.refresh()

    def unfold(self, sheet):
        """「全部设置」：小窗里的每一行各自展开，变成那一页上的一张卡，标题从小窗里长大。"""
        tile, corner = sheet.tile, self.right.mapTo(self.window(), QPointF(0, 0))
        at = sheet.plate.translated(-corner)
        rows = {f.key: QRectF(f.mapTo(self.window(), QPointF(0, 0)) - corner, f.size()) for f in sheet.fields}
        board = self.board
        sheet.close_now()
        self.came = tile
        self.schedule.hide()
        self.presets.hide()
        self.resume_preview.hide()
        board.hide()
        self.tabs.hide()
        self.reset.hide()
        self.undo.hide()
        self.cards = Cards(self, tile.task, list(tile.every), groups(tile.task) if tile.task is not self.task else [], self.right)
        self.cards.show()
        self.title.say(tile.name, still=True)
        self.sub.say('改完直接生效，返回后继续选', still=True)
        self.back.show()
        self.arrange()
        self.cards.body.arrange()
        if seen(self.right):
            self.grow_cards(at, rows, tile)

    def grow_cards(self, at, rows, tile):
        body, d = self.cards.body, self.devicePixelRatioF()
        top = QPointF(self.cards.x(), self.cards.y())
        ghost, head = Spring(1, (.24, 1.), .01), Spring(0, (.46, .86), .002)
        movers, springs = [], [ghost, head]

        def shade(p, _):
            if ghost.x > .02:
                p.setOpacity(cut(ghost.x))
                glass.plate(p, at, 'window', d)

        movers.append(shade)
        for i, field in enumerate(body.fields):
            end = QRectF(field.geometry()).translated(top)
            start = rows.get(field.key)
            known = start is not None
            start = start or QRectF(at.x() + 12, at.bottom() - 52, at.width() - 24, 40)
            spring = Spring(0, (.48, .85), .002)
            springs.append(spring)
            movers.append(self.card_mover(field, picture(field), start, end, spring, known))
            clock.after(i * .016 if known else .06 + i * .018, lambda s=spring: s.aim(1))
        buttons = picture(self.right, QRect(int(self.back.x()) - 6, 0, self.right.width() - int(self.back.x()) + 6, 86))

        def chrome(p, _):
            p.setOpacity(cut(head.x * 1.6))
            p.drawPixmap(QPointF(self.back.x() - 6, 0), buttons)

        def title(p, _):
            x = head.x
            size = mix(.44, 1, x)
            p.translate(mix(at.x() + 63, GAP, x), mix(at.y() + 13, 10, x))
            p.scale(size, size)
            p.setFont(font(32, 900, True))
            p.setPen(theme.color('text'))
            p.drawText(QRectF(0, 0, 600, 44), Qt.AlignLeft | Qt.AlignVCenter, tile.name)

        def note(p, _):
            p.setOpacity(cut((head.x - .5) * 2.4))
            p.setFont(font(13))
            p.setPen(theme.color('text_secondary'))
            p.drawText(QRectF(GAP + 1, 55, 500, 20), Qt.AlignLeft | Qt.AlignVCenter, self.sub.now)

        movers += [chrome, title, note]
        self.stage.play(movers, springs)
        ghost.aim(0)
        head.aim(1)

    @staticmethod
    def card_mover(field, image, start, end, spring, known):
        def draw(p, d):
            x = spring.x
            if x <= 0 and not known:
                return
            box = QRectF(mix(start.x(), end.x(), x), mix(start.y(), end.y(), x),
                         max(40, mix(start.width(), end.width(), x)), max(30, mix(start.height(), end.height(), x)))
            p.setOpacity(cut(x * 3 + .25) if known else cut((x - .12) * 2.4))
            glass.plate(p, box, 'card', d, lit=.8 * cut(field.lit.x) * cut(x))
            p.setClipPath(glass.shape(box, min(26, box.height() / 2)))
            p.setOpacity(cut((x - .35) * 2.2))
            w, h = image.width() / d, image.height() / d
            half = w * .5
            y = box.center().y() - h / 2
            p.drawPixmap(QRectF(box.x(), y, half, h), image, QRectF(0, 0, half * d, h * d))
            p.drawPixmap(QRectF(box.right() - (w - half), y, w - half, h), image, QRectF(half * d, 0, (w - half) * d, h * d))
        return draw

    def fold(self):
        """返回：几张卡收回那一块，清单跟着浮出来。"""
        tile, cards = self.came, self.cards
        if not tile or not self.board:
            return
        self.close_sheet(True)
        d, top = self.devicePixelRatioF(), QPointF(cards.x(), cards.y() - cards.verticalScrollBar().value())
        live = seen(self.right)
        parts = [(QRectF(f.geometry()).translated(top), picture(f), cut(f.lit.x)) for f in cards.body.fields] if live else []
        self.came = self.cards = None
        cards.hide()
        cards.deleteLater()
        self.board.show()
        self.tabs.show()
        self.back.hide()
        self.board.words()
        self.title.say(base.display_name(self.task), -1)
        self.sub.say(summary(self.task), -1)
        self.hint()
        self.refresh()
        self.arrange()
        self.stage.stop()
        if not live:
            return
        goal = tile.rect().translated(self.board.x(), self.board.y())
        whole, show = picture(self.right), Spring(0, PAGE, .004)
        movers, springs = [self.slide(whole, QRectF(self.right.rect()), show, -14)], [show]
        for i, (start, image, lit) in enumerate(parts):
            spring = Spring(0, (.36, 1.), .004)
            springs.append(spring)

            def draw(p, d, start=start, image=image, lit=lit, spring=spring):
                x = spring.x
                if x > .98:
                    return
                box = QRectF(mix(start.x(), goal.x(), x), mix(start.y(), goal.y(), x),
                             mix(start.width(), goal.width(), x), mix(start.height(), goal.height(), x))
                p.setOpacity(cut((1 - x) * 1.7))
                glass.plate(p, box, 'card', d, lit=.8 * lit)
                p.setOpacity(cut(1 - x * 3.4))
                p.drawPixmap(QPointF(box.x(), box.center().y() - image.height() / d / 2), image)
            movers.append(draw)
            clock.after(i * .009, lambda s=spring: s.aim(1))
        self.stage.play(movers, springs)
        show.aim(1)

    # ---- 启动、停止、刷新 ----
    def resume(self):
        """接着看画面。和右上角的按钮是同一件事。"""
        if base.og.executor.exclusive_owner is None:
            base.og.app.start_controller.start()

    def play(self, task):
        if task is None:
            return
        if task in self.page.trigger_tasks:
            return self.resume()
        base.stop_task(task) if base.task_active(task) else base.start_task(task, self)
        self.refresh()

    def switch(self, task, on):
        if bool(task.enabled) != on:
            base.set_trigger_enabled(task, on)

    def refresh(self):
        self.list.refresh()
        action = self.sheet.action if self.sheet else None
        if action:
            action.refresh()
        task = self.task
        if task is None:
            return
        active = base.task_active(task)
        if self.trigger:
            hint = assist_hint(task)
            self.sub.say(hint or summary(task), still=True)
            self.go.setVisible(bool(hint) and task.executor.connected())
            self.go.set(resume_label(), 'play', 'go')
            self.hold.hide()
            self.power.show()
            if self.power.isChecked() != bool(task.enabled):
                self.power.blockSignals(True)
                self.power.setChecked(bool(task.enabled))
                self.power.blockSignals(False)
        else:
            self.power.hide()
            waiting = self.came is not None
            self.go.setVisible(True)
            self.hold.setVisible(bool(task.enabled and task.running and not task.paused) and not waiting)
            self.go.set('停止' if active else '继续' if task.enabled and task.paused else '运行',
                        'stop' if active else 'play', 'stop' if active else 'go')
        if self.cards and self.cards.body.config_type is not self.cards.body.task.config_type:
            # 运行后多选项变了，旧控件里还是建表时的那一份。
            body = self.cards.body
            body.config_type = body.task.config_type
            for field in body.fields:
                field.hide()
                field.deleteLater()
            body.fields = []
            body.build()
        ready = self.board is not None or self.cards is not None
        self.reset.setVisible(ready and bool(task.default_config) and not (active and not self.trigger)
                              and (self.came is None or self.board is None))
        self.presets.setVisible(self.daily and self.came is None and not active)
        self.schedule.setVisible(self.daily and self.came is None and not active)
        self.resume_preview.setVisible(self.daily and self.came is None and not active)
        if self.came is None and ready:
            info = self.counted()
            if not info and self.info and not self.info.isHidden():
                self.stage.stop()
                self.tabs.set_current(int(self.only) if self.board else 0, False)
                self.show_info(False, self.only)
            self.tabs.setVisible(info or self.board is not None)
        if self.cards and self.came is None and not self.trigger and active != self.busy:
            self.busy = active
            if active and (self.info is None or self.info.isHidden()):
                self.choose(1)  # 单独任务一开始就看进度，想改设置随时切回去
        if self.board and not self.trigger:
            self.board.follow(active)
        if self.info and not self.info.isHidden():
            self.info.refresh()
        self.arrange()
        self.right.update()
        tasks = [*self.page.onetime_tasks, *self.page.trigger_tasks]
        if action:
            tasks.append(action.task)
        busy = any(base.task_active(t) for t in tasks if not getattr(t, 'paused', False))
        if busy and self.isVisible() and not self.window().isMinimized():
            if not self.timer.isActive():
                self.timer.start()
        else:
            self.timer.stop()

    def showEvent(self, _):
        self.refresh()

    def hideEvent(self, _):
        self.timer.stop()
        self.stage.stop()
        self.close_sheet(True)


    def settle(self):
        """进了主窗口以后：盯着最小化；框架原来的列表和详情挪到看不见的地方，换颜色时不用陪着重刷。"""
        if vars(self.page).get('desk') is not self:
            return  # 已经退回原来的界面
        self.window().installEventFilter(self.watcher)
        self.attic = QWidget(self.window())
        self.attic.hide()
        body = self.page.layout().itemAt(1).layout()
        for widget in (self.page.list_holder, self.page.detail):
            self.moved.append((widget, body, body.stretch(body.indexOf(widget))))
            widget.setParent(self.attic)

    def unsettle(self):
        for widget, body, share in self.moved:
            widget.setParent(self.page)
            body.addWidget(widget, share)
        self.moved = []


class Info(QTextBrowser):
    """这一轮的进度和结果，字可以选中复制。"""

    def __init__(self, desk, parent):
        super().__init__(parent)
        self.desk, self.last = desk, None
        self.setObjectName('runInfo')
        self.setFrameShape(QFrame.NoFrame)
        self.setOpenLinks(False)
        self.setFont(font(13))
        self.document().setDocumentMargin(0)
        self.setViewportMargins(Cards.LEFT + 22, 22, 36, 22)
        self.setStyleSheet('QTextBrowser#runInfo {background: transparent; border: none}')
        self.viewport().setAutoFillBackground(False)
        self.installEventFilter(self)

    def refresh(self):
        from html import escape
        from ok.ui.qt.widget.UpdateConfigWidgetItem import value_to_string
        info = dict(self.desk.task.info or {}) if self.desk.task else {}
        soft, strong = theme.color('text_secondary').name(), theme.color('text').name()
        rows = ''.join(
            f'<tr><td width="150" style="color:{soft}; padding:7px 22px 7px 0">{escape(str(base._app_tr(k)))}</td>'
            f'<td style="color:{strong}; padding:7px 0">{escape(str(base._app_tr(value_to_string(v))))}</td></tr>'
            for k, v in info.items())
        html = f'<table width="100%">{rows}</table>' if rows else f'<p style="color:{soft}">开始运行后，进度会显示在这里。</p>'
        if html != self.last:
            bar = self.verticalScrollBar()
            keep = bar.value()
            self.last = html
            self.setHtml(html)
            bar.setValue(keep)

    def eventFilter(self, obj, event):
        if obj is self and event.type() == QEvent.Paint:
            with QPainter(self) as p:
                p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
                high = min(self.height() - 30, max(76, self.document().size().height() + 38))
                glass.plate(p, QRectF(Cards.LEFT, 6, self.width() - Cards.LEFT - 14, high), 'card', self.devicePixelRatioF())
        return False


class Watcher(QObject):
    """窗口最小化时停表，还原后立刻补一次。"""

    def __init__(self, desk):
        super().__init__(desk)
        self.desk = desk

    def eventFilter(self, obj, event):
        if event.type() == QEvent.WindowStateChange and self.desk.isVisible():
            self.desk.refresh()
        return False


def attach(page):
    """接到框架的任务页上。返回 False 或出错时，调用者保留原来的页面。"""
    if not page.has_tasks():
        return False
    desk = Desk(page)
    desk.list.rebuild(page.onetime_tasks, page.trigger_tasks)
    detail = page.detail
    kept = detail.show_task, detail.refresh, page._apply_filter
    try:
        detail.show_task, detail.refresh, page._apply_filter = desk.show_task, desk.refresh, lambda: None
        desk.show_task(page.selected_task, page.rows[page.selected_task].is_trigger)
    except Exception:
        detail.show_task, detail.refresh, page._apply_filter = kept
        desk.setParent(None)
        desk.deleteLater()
        raise
    page.timer.stop()
    layout = page.layout()
    desk.before = layout.contentsMargins(), layout.spacing(), [layout.stretch(i) for i in range(layout.count())]
    for widget in (page.title_label, page.filter_tabs, page.list_holder, detail):
        widget.hide()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    for i in range(layout.count()):
        layout.setStretch(i, 0)
    layout.addWidget(desk, 1)
    page.desk = desk
    base.communicate.task_list_updated.connect(desk.rebuild)
    desk.watcher = watcher = Watcher(desk)
    QTimer.singleShot(0, desk, desk.settle)
    return True


def detach(page):
    """已经接好、后面别处又出错时，把原来的任务页放回去。"""
    desk = vars(page).pop('desk', None)
    if desk is None:
        return
    for signal, call in ((theme.changed, desk.repaint_all), (base.communicate.task_list_updated, desk.rebuild)):
        signal.disconnect(call)
    desk.close_sheet(True)
    if desk.note:
        desk.note.deleteLater()
    desk.cancel_build()
    desk.stage.stop()
    desk.timer.stop()
    for owner, name in ((page.detail, 'show_task'), (page.detail, 'refresh'), (page, '_apply_filter')):
        vars(owner).pop(name, None)
    layout, (margins, space, shares) = page.layout(), desk.before
    layout.removeWidget(desk)
    layout.setContentsMargins(margins)
    layout.setSpacing(space)
    for i, share in enumerate(shares):
        layout.setStretch(i, share)
    desk.window().removeEventFilter(desk.watcher)
    desk.unsettle()
    desk.hide()
    desk.setParent(None)
    desk.deleteLater()
    for widget in (page.title_label, page.filter_tabs, page.list_holder, page.detail):
        widget.show()
    page._apply_filter()
    page.timer.start()
    page.select_task(page.selected_task)
