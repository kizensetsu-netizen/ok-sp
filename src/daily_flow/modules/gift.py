"""每日送礼：选人 → 走到他面前，看今天还收得下几件 → 送背包里有的 → 还差几件才去内幕交换买，回来送完。

默认按角色列表从前往后；设置里点了名字就只送给他们。人和礼物都按画面上的名字认，不认图。
点「赠礼」没弹出提示的人跳过（多半是被任务占用），默认由列表里后面的人补上；任务追踪从不改动。
买之前核对名字、件数、总价和余额，余额正好少了这么多才算买到；送出后剩余次数正好少了这么多才算送出。
没看到就留待核记录，不重做。"""
from datetime import datetime, timedelta, timezone
import re
from time import monotonic

from src.daily_flow.checkpoint_identity import account_mark
from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.frame_gate import FrameGate
from src.daily_flow.journal import archive_checked_record
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.modules import gift_ui as ui
from src.daily_flow.modules.gift_plan import DAILY_LIMIT, ENABLED, MAX_PEOPLE, alike, budget, purchase, settings
from src.daily_flow.modules.reward_ui import HOME
from src.daily_flow.ocr import uid
from src.daily_flow.window_retry import INTERRUPTIONS
from src.resolution import supported_size

COMPANIONS = 'companions'
BEIJING = timezone(timedelta(hours=8))


def game_day(when):
    """足迹按 4 点，旧送礼逻辑按 5 点。两种算法有分歧时不自动核对。"""
    local = when.astimezone(BEIJING)
    return None if local.hour == 4 else (local - timedelta(hours=5)).date().isoformat()


def release(native):
    monitors = native.hwnd_window.visible_monitors
    if native in monitors:
        monitors.remove(native)


def same(a, b):
    """两帧结果相同。位置允许差几个像素。"""
    if all(isinstance(value, tuple) and len(value) == 2 and all(isinstance(n, int) for n in value) for value in (a, b)):
        return max(abs(x - y) for x, y in zip(a, b)) <= 4
    return a == b


class GiftRun:
    """一轮送礼。每一步都等到画面确认才走下一步；等不到就抛出，由模块报告停在哪里。"""

    def __init__(self, task, native, lease, gateway, plan):
        self.task, self.native, self.lease, self.gateway, self.plan = task, native, lease, gateway, plan
        self.gate = FrameGate()
        self.given, self.bought, self.spent, self.short = {}, {}, 0, False
        self.refused = {}  # 名字 → 为什么没能去送
        self.full = False  # 人数送够了，或今天的次数用完了
        self.actions = 0  # 买和送各算一次
        self.cells = {}  # 名字 → 在角色列表的第几格

    def guard(self):
        self.lease.assert_valid()
        check_key_runtime(self.task)
        self.task.check_exit_policy()
        self.native.check()
        if self.gateway.expired():
            raise RuntimeError('超过总超时，停止送礼')
        if self.task.config.get(ENABLED) is not True:
            raise RuntimeError('每日送礼已关闭，停止送礼')
        window = self.task.executor.method.hwnd_window
        if (not supported_size(self.native.size) or window is not self.native.hwnd_window
                or window.hwnd != self.native.target):
            raise RuntimeError('送礼时窗口或客户区变化')

    def frame(self):
        self.guard()
        return self.gate.accept(self.task.next_frame(), self.task.executor, client_size=self.native.size)

    def previous_counts(self, name, account):
        """仅凭送礼页的次数认不出是谁，重新选人并核对「向某某赠送礼物」的提示。"""
        self.open_companions()
        if self.pick(lambda other: other == name, name) != name:
            return None
        page = self.visit(name)
        if page is None:
            return None
        executor = self.task.executor

        def read():
            self.guard()
            frame = self.gate.accept(executor.next_frame(time_out=3), executor, client_size=self.native.size)
            now = ui.gift_page(frame, self.task)
            if now and account_mark(self.gateway.journal, uid(frame, self.task)) == account:
                return now.today, now.left

        first = read()
        self.task.sleep(.15)
        second = read()
        self.guard()
        return first if first == second == (page.today, page.left) else None

    def wait(self, check, seconds, missing=None):
        """连续两帧结果相同才算数。超时返回 None；给了 missing 就抛出。"""
        end, previous = monotonic() + seconds, None
        while monotonic() < end:
            value = check(self.frame())
            if value and previous and same(value, previous):
                return value
            previous = value
            self.task.sleep(.15)
        if missing:
            raise RuntimeError(missing)
        return None

    def click(self, name, point):
        self.native.click_client('gift_' + name, point, self.guard)

    def back(self):
        self.native.send_reward_esc(self.guard)

    def act(self, action, check, missing=None, *, seconds=3., tries=3):
        """做一次动作并等结果。刚切页时游戏会吞掉点击，没反应再做。只用于不花东西的导航。

        一直没等到时返回 None；给了 missing 就抛出。"""
        for _ in range(tries):
            action()
            value = self.wait(check, seconds)
            if value:
                return value
        if missing:
            raise RuntimeError(missing)
        return None

    def say(self, text):
        self.task.info_set('送礼进度', text)

    def place(self, frame):
        """现在在哪：大世界、主菜单或同谋页，其他画面为 None。"""
        page = self.task.main_page(frame, 'detective')
        if page:
            return page
        return COMPANIONS if ui.companion(frame, self.task) else None

    def open_companions(self):
        """从送礼页开始时先退回大世界，再按设置重新选人。"""
        task = self.task
        entry = lambda frame: task.in_menu(frame, 'detective') and ui.find(frame, task, ui.ENTRY_AREA, '同谋')
        start = lambda frame: self.place(frame) or ('gift' if ui.gift_page(frame, task) else None)
        place, missing = self.wait(start, 10, '没有回到大世界或主菜单，没去送礼'), '主菜单里没找到「同谋」'
        if place == 'gift':
            self.leave()
            place = HOME
        if place == COMPANIONS:
            return
        point = self.act(self.back, entry, missing, seconds=5) if place == HOME else self.wait(entry, 5, missing)
        self.act(lambda: self.click('companions', point), lambda frame: ui.companion(frame, task),
                 '没有打开同谋页', seconds=12, tries=2)

    def leave(self):
        """回到大世界。从同谋页要退两次，中间经过主菜单。"""
        for _ in range(3):
            self.back()
            if self.wait(lambda frame: self.task.main_page(frame, 'detective'), 8) == HOME:
                return
        raise RuntimeError('送礼后没有回到大世界')

    def retreat(self):
        """中途停下后一页页退回大世界，后面的领足迹才能照常进行。退不回去时返回 False。

        本步骤里只要有过接管、急停或操作结果不明，就算现在按键已松开也不再按键；窗口被遮挡的交给总调度等它恢复。"""
        try:
            for _ in range(8):
                if INTERRUPTIONS.hard_stop is not None or INTERRUPTIONS.blocked is not None:
                    return False
                if self.wait(self.place, 2) == HOME:
                    return True
                self.back()
        except RuntimeError:
            pass
        return False

    def person(self, cell, seen):
        """点角色列表的一格，返回名字；这一格没人时返回 None。"""
        def fresh(frame):
            name = ui.roster_name(frame, self.task)
            return name if name and name not in seen else None
        for _ in range(2):
            self.click('person', cell)
            if not seen:
                self.task.sleep(1)  # 刚点第一个人时，名字可能还是上次看的那个
            name = self.wait(fresh, 1.5)
            if name:
                return name
        return None

    def pick(self, accept, target=None):
        """在角色列表里从前往后找第一个符合的人，选中后回到同谋页。没有时返回 None。

        target 是要找的名字，见过就先点他上次在的那一格。"""
        task, seen, found = self.task, [], None
        self.act(lambda: self.click('roster', ui.ROSTER), lambda frame: ui.roster(frame, task), '没有打开角色列表')
        for index in dict.fromkeys([self.cells.get(target, 0), *range(len(ui.CELLS))]):
            name = self.person(ui.CELLS[index], seen)
            if name is None:
                break
            seen.append(name)
            self.cells[name] = index
            if accept(name):
                found = name
                break
        self.act(lambda: self.click('back', ui.BACK),
                 lambda frame: (name := ui.companion(frame, task)) and (found is None or name == found),
                 '没有从角色列表回到同谋页')
        return found

    def likes(self, name):
        """「记录」页的送礼指南：他喜欢的每种礼物和背包里的件数。看完停在道具说明上。"""
        task = self.task
        self.act(lambda: self.click('record', ui.RECORD), lambda frame: ui.guide(frame, task),
                 f'没有打开{name}的送礼指南')
        found = [self.act(lambda: self.click('liked', ui.LIKED), lambda frame: ui.stock(frame, task),
                          '没有打开礼物说明')]

        def turned(frame):
            item = ui.stock(frame, task)
            return item if item and item.name != found[-1].name else None
        while True:
            item = None
            for _ in range(2):
                self.click('next', ui.NEXT)
                if item := self.wait(turned, 1.5):
                    break
            if item is None or item.name in [other.name for other in found]:
                return found  # 翻回第一件，或只有一件
            found.append(item)

    def close_likes(self, name):
        task = self.task
        self.act(lambda: self.click('close', ui.CLOSE), lambda frame: ui.guide(frame, task), '礼物说明没有关闭')
        self.act(lambda: self.click('profile', ui.PROFILE), lambda frame: ui.companion(frame, task) == name,
                 '没有回到侧写')

    def restock(self, liked, need):
        """从道具说明去内幕交换补齐，买完退回同谋页。返回 (买到几件, 说明)。"""
        task, plan = self.task, self.plan
        point = self.wait(lambda frame: ui.find(frame, task, ui.TRADE_AREA, '内幕交换'), 3, '礼物说明里没有「内幕交换」')
        balance = lambda frame: None if (coins := ui.coins(frame, task)) is None else (coins,)
        self.act(lambda: self.click('trade', point), balance, '没有打开内幕交换', seconds=10, tries=2)
        known = lambda goods: goods if any(alike(good.name, name) for good, _ in goods for name in liked) else None
        goods = dict(self.act(lambda: self.click('tab', ui.GIFTS_TAB), lambda frame: known(ui.goods(frame, task)),
                              '内幕交换里没有他喜欢的礼物', seconds=5))
        coins = self.wait(balance, 5, '读不到古董币余额')[0]
        money = budget(coins, plan.reserve, plan.limit, self.spent)
        orders = purchase(liked, goods, need, money, plan.order)
        for good, count in orders:
            coins = self.buy(good, count, goods[good], coins)
        self.act(self.back, lambda frame: ui.companion(frame, task), '没有从内幕交换回到同谋页', seconds=10, tries=2)
        got = sum(count for _, count in orders)
        return got, '' if got == need else f'能花的古董币只有 {money}，少买 {need-got} 件'

    def buy(self, good, count, point, coins):
        """买一种礼物，返回买完的余额。"""
        task, cost = self.task, good.price*count

        def form(want):
            def check(frame):
                order = ui.order(frame, task)
                right = order and alike(order.name, good.name) and (order.count, order.total) == (want, good.price*want)
                return order if right else None
            return check
        order = self.act(lambda: self.click('good', point), form(1), f'没有打开{good.name}的兑换窗口')
        for want in range(2, count+1):
            order = self.act(lambda: self.click('more', ui.MORE), form(want), '兑换数量没有加上去，没有购买', seconds=2)
        journal = self.gateway.journal
        journal.assert_clear()
        plan = ActionPlan('gift', 'gift_buy', 'gift_shop', 'gift_shop_confirm', f'古董币 {coins} → {coins-cost}',
                          mutating=True)
        token = journal.begin(plan)
        try:
            self.click('buy', order.confirm)
            self.wait(lambda frame: ui.received(frame, task), 10, '没看到「已获得」')
            self.act(lambda: self.click('blank', ui.BLANK), lambda frame: ui.coins(frame, task) == coins-cost,
                     '古董币变化不符')
        except Exception as error:
            journal.mark_uncertain(token, '购买未核验：' + type(error).__name__)
            raise
        journal.confirm(token, plan.expected_effect)
        self.actions += 1
        self.spent += cost
        self.bought[good.name] = self.bought.get(good.name, 0) + count
        self.say(f'买了{good.name} {count} 件，古董币剩 {coins-cost}')
        return coins - cost

    def visit(self, name):
        """从同谋页走到这个人的送礼页。没弹出送礼提示就什么都没送出：记下原因，留在同谋页，返回 None。"""
        task, said = self.task, ['']

        def answer(frame):
            """弹窗里「确认」的位置；顶部提示说他被任务占用时，是一句说明。"""
            if point := ui.prompt(frame, task, name):
                return point
            said.append(ui.banner(frame, task))
            return f'{name}被任务占用' if ui.occupied(said[-1], name) else None
        found = self.act(lambda: self.click('invite', ui.INVITE), answer)
        if found is None:
            found = f'没有弹出向{name}送礼的提示'
            self.wait(lambda frame: ui.companion(frame, task) == name, 3, found)  # 不在他这一页就停下
            if text := max(said, key=len):
                found += f'，画面显示「{text}」'
        if isinstance(found, str):
            self.refused[name] = found
            self.say(found)
            return None
        self.click('confirm', found)
        talk = lambda frame: ui.find(frame, task, ui.OPTIONS_AREA, '对话')
        row = self.wait(talk, 60, f'传送后没看到{name}的互动选项')
        for _ in range(4):
            if self.wait(lambda frame: talk(frame) and ui.row_selected(frame, row[1]), .8):
                break
            self.native.option_scroll(self.guard)
        else:
            raise RuntimeError('没能选中「对话」')
        press = lambda: self.native.activity_keys(('f',), .06, self.guard)

        def offer(frame):
            point = ui.find(frame, task, ui.TALK_AREA, '赠送礼物')
            return point if point and ui.row_selected(frame, point[1], ui.TALK_AREA) else None  # 第一项，已默认选中
        press()
        self.wait(offer, 12, '对话里没看到「赠送礼物」')
        return self.act(press, lambda frame: ui.gift_page(frame, task), '没有打开送礼页', seconds=6, tries=2)

    def add(self, card, before):
        """点一下格子，返回上面新的「已选」。看清还是原来的件数才再点一次；看不清就停下，再点可能选多。"""
        seen = lambda frame: ui.picked(frame, card)
        more = lambda frame: now if (now := seen(frame)) and now.chosen > before else None
        for _ in range(2):
            self.click('card', card.point)
            now = self.wait(more, 2) or self.wait(seen, 1, '看不清选了几件礼物，没有送出')
            if now.chosen > before:
                return now
        raise RuntimeError('没能选中礼物')

    def select(self, cards, want):
        """点选 want 件，不够就有几件选几件。以格子上写的「已选」为准，不数点了几下。返回 [(格子, 已选)]。"""
        chosen = []
        for card in cards:
            now = ui.Picked(0, False)
            while now.chosen < want and not now.full:
                now = self.add(card, now.chosen)
            chosen.append((card, now))
            want -= now.chosen
            if want <= 0:
                break
        if want < 0:
            raise RuntimeError('礼物选多了，没有送出')
        return chosen

    def sent(self, page):
        """点过「赠送」以后等到剩余次数减少，返回送完的页面。这里只会点掉「已获得」，不会再点「赠送」。

        只有看到新的次数才算数：回到大世界可能是没送成就退出来了。
        好感升级时要多演 14 到 17 秒，有时再弹出「已获得」等人点掉，可能不止一页。每点掉一页重新计时。"""
        def result(frame):
            if ui.received(frame, self.task):
                return 'received'
            after = ui.gift_page(frame, self.task)
            return after if after and after.today < page.today else None
        for _ in range(6):
            after = self.wait(result, 40)
            if after is None:
                raise RuntimeError('点了「赠送」后回到大世界，没看到剩余次数' if self.task.in_world(self.frame(), 'detective')
                                   else '没看到剩余次数减少')
            if after != 'received':
                return after
            self.click('blank', ui.BLANK)
            self.say('收到回礼')
            self.task.sleep(1)
        raise RuntimeError('「已获得」没有关闭')

    def give(self, name, page, cards, want):
        """从 cards 里一次选好再送出，每件单独送要多等一段表演。返回送出后的页面。"""
        task = self.task

        def ready(frame):
            texts = dict(ui.read(frame, task, ui.SUBMIT_AREA))
            return texts.get('赠送') if '清空选择' in texts else None
        chosen = self.select(cards, want)
        count = sum(now.chosen for _, now in chosen)
        submit = self.wait(ready, 3, '没能选中礼物')

        numbers = []

        def checked(frame):
            if any(ui.picked(frame, card) != now for card, now in chosen):
                return None
            numbers.append(uid(frame, task))
            return ui.gift_page(frame, task)
        day = game_day(datetime.now(BEIJING))
        current = self.wait(checked, 3, '选中礼物后没能核对件数和次数，没有送出')
        if (current.today, current.left) != (page.today, page.left):
            raise RuntimeError('选中礼物后次数变化，未送出')
        journal = self.gateway.journal
        journal.assert_clear()
        # 账号只用来以后核对这条记录，读不到照样送，只是没核实时要人工处理。前后读到的不一样也当没读到。
        known = set(filter(None, numbers))
        account = account_mark(journal, known.pop(), create=True) if len(known) == 1 else None
        effect = (f'{name} 剩余 {page.left} → {page.left-count}，今日可赠送 {page.today} → {page.today-count}，'
                  f'游戏日 {day or "未确认"}，账号 {account or "未读到"}')
        plan = ActionPlan('gift', 'gift_give', 'gift', 'gift_submit', effect, mutating=True)
        token = journal.begin(plan)
        try:
            self.click('submit', submit)
            after = self.sent(page)
            if (after.today, after.left) != (page.today-count, page.left-count):
                raise RuntimeError('剩余次数变化不符')
        except Exception as error:
            journal.mark_uncertain(token, '送礼未核验：' + type(error).__name__)
            raise
        journal.confirm(token, plan.expected_effect)
        self.actions += 1
        self.given[name] = self.given.get(name, 0) + count
        self.say(f'送给{name} {count} 件')
        return after

    def owns(self, name):
        """不买的时候先看背包，他喜欢的一件都没有就不用跑一趟。"""
        liked = self.likes(name)
        self.close_likes(name)
        return any(item.owned for item in liked)

    def refill(self, name, need, notes):
        """离开送礼页去买 need 件，再回到他的送礼页。没有东西可送或没弹出送礼提示时停在同谋页，返回 None。"""
        def find():
            if self.pick(lambda other: other == name, name) is None:
                raise RuntimeError(f'在角色列表里没再找到{name}')
        self.leave()
        self.open_companions()
        find()
        got, note = self.restock([item.name for item in self.likes(name)], need)
        if note:
            self.short = True  # 钱不够了，后面的人只送背包里有的
            notes.append(note)
        if not got and not self.plan.any_gift:
            return None
        find()
        page = self.visit(name)
        if page is None:
            self.short = True  # 买来的没送出去，后面的人不再花钱买
        return page

    def serve(self, name, page, want, notes):
        """送 want 件：先送背包里有的，还差的买来再送。返回最后看到的送礼页。

        want 是在他的送礼页上看着剩余次数算出来的，所以买来的当天都送得出去。"""
        any_gift, buying = self.plan.any_gift, self.plan.buy and not self.short
        cards = ui.choices(page, any_gift and not buying)  # 要买时，不喜欢的留到最后凑数
        if cards:
            page = self.give(name, page, cards, want)
            want -= self.given[name]
        if buying and want > 0:
            fresh = self.refill(name, want, notes)
            if fresh is None:
                return page
            page, cards = fresh, ui.choices(fresh, any_gift)
            if cards:
                page = self.give(name, page, cards, want)
        return page

    def run(self):
        """返回说明文字。送够人数、当天次数用完或没有更多人时结束。"""
        plan, notes, done, served, away = self.plan, [], [], 0, False
        for target in plan.only or [None]*len(ui.CELLS):
            if target in plan.skip:
                continue
            self.open_companions()
            away = True
            name = self.pick(lambda other: other == target if target else other not in done and other not in plan.skip,
                             target)
            if name is None:
                notes.append(f'角色列表里没有{target}' if target else '角色列表里没有更多人')
                if target:
                    continue
                break
            done.append(name)
            if self.wait(lambda frame: ui.progress(frame, self.task), 3) is None:
                notes.append(f'{name}没有默契进度，按已满级跳过')
                continue
            if not (plan.any_gift or plan.buy and not self.short or self.owns(name)):
                notes.append(f'{name}没有喜欢的礼物')
                continue
            page = self.visit(name)
            if page is None:
                continue  # 还在同谋页，接着看下一个人
            want = plan.each - (DAILY_LIMIT - page.left)  # 今天手动送过的也算
            if want <= 0:
                served += 1
                notes.append(f'{name}今天已送过')
            elif page.today <= 0:
                notes.append('今天总共能送的次数已用完')
            else:
                page = self.serve(name, page, min(want, page.today), notes)
                if name not in self.refused:  # 买完再去时没弹出提示的不算送完，由后面的人补上
                    if name in self.given:
                        served += 1
                    else:
                        notes.append(f'{name}没有可送的礼物')
            self.leave()
            away = False
            if page.today <= 0 or (not plan.only and served >= plan.people):
                self.full = True
                break
        if away:
            self.leave()
        return self.summary(notes)

    def summary(self, notes=()):
        listed = lambda counts: '、'.join(f'{name} {count} 件' for name, count in counts.items())
        refused = [*self.refused.values()]
        others = [name for name in self.given if name not in self.refused][-len(refused):]
        if refused and others and self.full and not self.plan.only:
            refused[-1] += '，改送给' + '、'.join(others)
        return '；'.join(([f'已送{listed(self.given)}'] if self.given else [])
                        + ([f'买了{listed(self.bought)}，花 {self.spent} 古董币'] if self.bought else [])
                        + refused + [*notes])


class GiftModule:
    # 总调度按 order 从小到大执行：排在足迹（40）之前，足迹里的送礼任务当轮就能领。
    module_id, title, config_key, order = 'gift', '每日送礼', ENABLED, 38
    evidence_level = EvidenceLevel.PC_TEST
    pending_hint = '上次送礼没核实，点左边「待核验」处理后再跑'

    def check_pending(self, task, lease, gateway, record, add_note):
        """只核对上次赠送。购买要看古董币，不能用次数或换日解锁。"""
        plan = settings(task.config)
        if plan is None or record.operation != 'gift:gift_give':
            return False
        journal = gateway.journal
        effect = journal.for_module(self.module_id).pending_effect(record)
        match = re.fullmatch(r'([\u4e00-\u9fffA-Za-z0-9]+) 剩余 ([0-9]) → ([0-9])，今日可赠送 ([1-9][0-9]?) → (0|[1-9][0-9]?)，'
                             r'游戏日 (\d{4}-\d{2}-\d{2})，账号 ([0-9a-f]{24})', effect)
        if not match:
            return False
        name, *numbers, day, account = match.groups()
        left, remaining, today, total = map(int, numbers)
        if not (remaining < left <= DAILY_LIMIT and today <= DAILY_LIMIT * MAX_PEOPLE
                and today-total == left-remaining):
            return False
        before, after = (today, left), (total, remaining)

        created = datetime.fromisoformat(record.created_at)
        now = datetime.now(BEIJING)
        current_day = game_day(now)
        if created > now or game_day(created) != day or current_day is None or current_day < day:
            return False
        native = task.executor.interaction.foreground_input()
        try:
            counts = GiftRun(task, native, lease, gateway, plan).previous_counts(name, account)
        finally:
            release(native)
        end = datetime.now(BEIJING)
        if end < now or game_day(end) != current_day or counts is None:
            return False
        basis = f'同一账号，游戏日 {current_day}，连续两次读到{name}剩余 {counts[1]}，今日可赠送 {counts[0]}'
        if current_day > day:
            # 电脑日期可能不准。两处次数都已回满才放行，不能据此判断上次送没送到。
            if counts != (DAILY_LIMIT * MAX_PEOPLE, DAILY_LIMIT):
                return False
            note = '每日送礼旧记录已归档。新的一天，未核对，未补送。'
            archive_checked_record(record, journal=journal, lease=lease, basis=basis, note=note, status='已归档，结果未核对')
            add_note(note)
            return True
        if counts not in (before, after):
            return False
        basis += '，已送出' if counts == after else '，未送出，没有消耗礼物'
        archive_checked_record(record, journal=journal, lease=lease, basis=basis, note='上次送礼已归档，不计入本轮次数。')
        return True

    def run(self, task, lease, gateway):
        def result(status, note, home=False):
            count = run.actions if run else 0
            return ModuleResult(self.module_id, status, self.title, self.evidence_level, actions=count,
                                verified_actions=count, returned_home=home, note=note)

        run = None
        lease.assert_valid()
        gateway.journal.assert_clear()
        plan = settings(task.config)
        if plan is None:
            return result(ModuleStatus.NOT_AUTHORIZED, '送礼设置无效')
        native = task.executor.interaction.foreground_input()
        try:
            run = GiftRun(task, native, lease, gateway, plan)
            note = run.run()
            if run.refused and not run.full:  # 有人没送成，也没有别人补上
                return result(ModuleStatus.PARTIAL if run.given else ModuleStatus.FAILED, note, True)
            return result(ModuleStatus.COMPLETED if run.given else ModuleStatus.SKIPPED_NO_WORK, note, True)
        except RuntimeError as error:
            done = '；' + run.summary() if run and (run.given or run.bought or run.refused) else ''  # 停下前买了、送了什么，谁没送成
            if gateway.journal.has_pending():
                return result(ModuleStatus.UNCERTAIN, f'购买或送礼结果不明，已保留待核记录；{error}' + done)
            return result(ModuleStatus.FAILED, str(error) + done, run is not None and run.retreat())
        finally:
            release(native)
