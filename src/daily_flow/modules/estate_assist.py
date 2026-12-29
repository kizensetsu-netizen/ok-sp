"""地产协助：城市地产右上角的协助图标。先领完成的，让原来的人接着去，再给空着的地产派角色。默认关闭。

有协助完成时，点图标就是领取，会弹出协助报告；点报告上的「一键协助」，同样的人回到同样的地产。
空着的地产从选人页选两个角色（「协助小队」不是编好的队伍）：有额外收益的优先，没有就从列表最前面选。
领取、「一键协助」和「开始协助」点之前先留待核验记录，都只点一次。看到报告、在总览看到这两个人在那里计时才销掉；
没看到就留着，不再点。从不点「召回」。状态认不出、画面对不上、按钮上多出别的字（可能要花东西）时都不点，写进结果。
其他点击不留记录，光标落稳以后都再看一张新画面，变了就不按：没有完成的时才能点图标打开总览，正好完成了就回到领取。"""
from types import SimpleNamespace

from src.daily_flow.reconnect import monotonic

from src.daily_flow.journal import file_for_return
from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.frame_gate import FrameGate, read_frame
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.modules import estate_assist_ui as ui
from src.daily_flow.modules.gift import same
from src.daily_flow.modules.reward_types import UnstableEvidence
from src.daily_flow.window_retry import INTERRUPTIONS
from src.estate import CITY, ESTATE, HOME, MENU, UNKNOWN
from src.estate_run import PAGE_CONFIRMED, button, rejection
from src.resolution import supported_size

ENABLED = '地产协助'
DESCRIPTIONS = {ENABLED: '领取完成的协助，让原来的人接着去；空着的地产派两个角色，不花东西。'}
RESULTS = CLAIM, DISPATCH = '协助领取', '协助派遣'  # 任务页和报告里分开写，普通收益由「城市地产」那一项写
NO_PLACE = '没有空着的协助位'
RETRY = 1.5     # 点了多久没反应就看看要不要再点


class _Changed(RuntimeError):
    """按下之前画面变了，没有按。"""


class EstateAssistRun:
    """一轮协助。每一步都等到画面确认才走下一步；等不到就抛出，由模块报告停在哪里。"""

    def __init__(self, task, native, lease, gateway, *, keep_page=False, start_page=''):
        self.task, self.native, self.lease, self.gateway = task, native, lease, gateway
        self.keep_page, self.start_page = keep_page, start_page     # 和城市地产挨着做时，在地产页交接
        self.stayed = False                         # 做完留在了地产页
        self.gate = FrameGate()
        self.actions = self.verified = 0            # 留了记录的点击；其中看到结果的
        self.part = None                            # 正在做领取还是派遣
        self.claimed, self.idle = '', ''            # 领取的结果；没派人的原因
        self.sent, self.left = [], []               # 派好的地产；没认出来、没有动的

    # ---- 共用 ----
    def guard(self):
        self.lease.assert_valid()
        check_key_runtime(self.task)
        self.task.check_exit_policy()
        self.native.check()
        if self.gateway.expired():
            raise RuntimeError('超过总超时，未发送输入')
        if self.task.config.get(ENABLED) is not True:
            raise RuntimeError('地产协助已关闭，停止派人')
        window = self.task.executor.method.hwnd_window
        if (not supported_size(self.native.size) or window is not self.native.hwnd_window
                or window.hwnd != self.native.target):
            raise RuntimeError('地产协助时窗口或客户区变化')

    def frame(self):
        self.guard()
        return read_frame(self.gate, self.task, self.native, self.guard)

    def wait(self, check, seconds, missing=None):
        """连续两帧结果相同才算数，读得再慢也至少看两帧。超时返回 None；给了 missing 就抛出。"""
        end, previous, seen = monotonic() + seconds, None, 0
        while seen < 2 or monotonic() < end:
            value, seen = check(self.frame()), seen + 1
            if self.gate.resumed:
                previous, seen = None, 1
            if value and previous and same(value, previous):
                return value
            previous = value
            self.task.sleep(.15)
        if missing:
            raise UnstableEvidence(missing)
        return None

    def act(self, action, still, check, missing, *, seconds=12.):
        """做一次动作并等结果 check。刚切页时游戏会吞掉点击：过一会儿原来的画面 still 还在就再做一次，
        已经不在就只等，免得点到下一页上。"""
        end = monotonic() + seconds
        action(still)
        while monotonic() < end:
            value = self.wait(check, RETRY)
            if value:
                return value
            if self.wait(still, .5):
                action(still)
        raise UnstableEvidence(missing)

    def click(self, name, point, still):
        """不留记录的点击。光标落稳以后、按下之前再看一张新画面，still 不成立就不按。"""
        def last_look():
            self.guard()
            if self.native.point is not None and not still(self.frame()):
                raise _Changed
        try:
            self.native.click_client('assist_' + name, point, last_look)
        except _Changed:
            pass

    def back(self, _still=None):
        self.native.send_reward_esc(self.guard)

    def submit(self, action, page, effect, point, ready, receipt):
        """会提交的点击都走这里：用新画面再核对一遍 ready，留下待核验记录，只点一次，receipt 看到结果才销掉记录。

        没看到、中途被打断都留着记录，由玩家核对。总调度看到它就不会重进这一步，同一笔不会再点第二次。"""
        def observe():
            frame = self.frame()
            return SimpleNamespace(page=self.place(frame)), frame
        plan = ActionPlan('estate_assist', action, page, action, effect, mutating=True)
        driver = SimpleNamespace(send=lambda *_: self.native.click_client(action, point, self.guard))
        token = self.gateway.dispatch(plan, self.lease, driver=driver, observe_fresh=observe,
                                      target_ok=lambda _, frame: ready(frame)).token
        self.actions += 1
        try:
            value = receipt()
        except Exception as error:
            self.gateway.journal.mark_uncertain(token, f'{effect}未核验：{type(error).__name__}')
            raise
        self.gateway.journal.confirm(token, effect)
        self.verified += 1
        return value

    # ---- 走到地产页，和退回大世界 ----
    def look(self, frame):
        """(现在在哪一页, 读到的文字)，认不出时页面为 None。大世界到地产页沿用城市地产的识别。"""
        page = ui.page(frame, self.task)  # 协助总览上方也写着「城市地产」，先认它
        if page:
            return page, ()
        from src.estate_reader import read_estate  # 依赖 OK，运行时才导入
        view, boxes, logs = read_estate(self.task, frame, .75)
        if rejection(logs) in PAGE_CONFIRMED:
            return ESTATE, boxes
        return None if view.page == UNKNOWN else view.page, boxes

    def place(self, frame):
        return self.look(frame)[0]

    def at(self, *pages):
        return lambda frame: page if (page := self.place(frame)) in pages else None

    def entry(self, page, action):
        """停在 page 时，action 入口的位置。"""
        def check(frame):
            here, boxes = self.look(frame)
            return button(action, boxes) if here == page else None
        return check

    def open_estate(self):
        """从大世界或主菜单走到地产页。窗口被打断后重来时，可能停在协助的某一页，先退回去。

        上一项说留在了地产页时，先用新画面确认，是就直接开始；不是或认不出就照常走。"""
        if self.start_page == ESTATE and self.wait(self.at(ESTATE), 5):
            return
        here = self.wait(self.place, 10, '没有认出大世界或主菜单，没去派协助')
        if here not in (HOME, MENU):
            self.leave()
        if here != MENU:
            self.act(self.back, self.at(HOME), self.at(MENU), '没有打开主菜单')
        city = self.wait(self.entry(MENU, CITY), 5, '主菜单里没找到「城中动向」')
        estate = self.act(lambda still: self.click('city', city, still), self.at(MENU), self.entry(CITY, '地产'),
                          '城中动向里没找到「地产」')
        self.act(lambda still: self.click('estate', estate, still), self.at(CITY), self.at(ESTATE), '没有打开城市地产', seconds=25)

    def leave(self, *stops):
        """一页页退回大世界，途中到了 stops 里的页面就停下。返回停在哪一页。认不出现在的画面就不按键。"""
        here = self.wait(self.place, 15, '没有认出现在的画面，没有继续返回')
        while here not in (HOME, *stops):
            close = (lambda still: self.click('close', ui.CLOSE, still)) if here == ui.REPORT else self.back
            here = self.act(close, self.at(here),
                            lambda frame: page if (page := self.place(frame)) != here else None, '没有退回大世界')
        return here

    def retreat(self):
        """中途停下后退回大世界，后面的项目才能照常进行。退不回去时返回 False。

        本步骤里只要有过接管、急停或操作结果不明，就算现在按键已松开也不再按键；窗口被遮挡的交给总调度等它恢复。"""
        if INTERRUPTIONS.hard_stop is not None or INTERRUPTIONS.blocked is not None:
            return False
        try:
            self.leave()
        except RuntimeError:
            return False
        return True

    def state(self, frame):
        """停在地产页时协助的状态。没停在那里或读不出时为 None，例如还盖着协助报告。完成的提示和页面一起出现。"""
        state = ui.entrance(frame, self.task) if self.place(frame) == ESTATE else ui.UNKNOWN
        return state if state != ui.UNKNOWN else None

    def settled(self, frame):
        """停在地产页，没有要领的。这时点协助图标才是打开总览，有要领的时候点了就是领取。"""
        return self.state(frame) in (ui.FREE, ui.FULL)

    # ---- 领取 ----
    def claim(self):
        """点协助图标领取，再点「一键协助」让原来的人接着去。返回看到他们都在计时的总览。"""
        self.part, self.claimed = CLAIM, ''
        task, report = self.task, lambda frame: ui.report(frame, self.task)
        # 打开总览时，看完最后一眼到按下之间正好完成的，报告已经弹出来了，不用再点
        done = self.wait(report, .5) or self.submit(
            'assist_claim', ESTATE, '协助奖励已领取', ui.ICON, lambda frame: ui.finished(frame, task),
            lambda: self.wait(report, 15, '点了协助图标，没看到协助报告'))
        done = self.wait(report, 5) or done     # 几处一起完成时，后面的行可能晚一点才出来
        self.claimed = f'已领取{"、".join(row.name for row in done)}'
        self.wait(lambda frame: ui.again(frame, task), 5, '协助报告上没认出「一键协助」，没有让原来的人接着去')
        missing = '点了「一键协助」，没看到原来的人开始计时，没有再点'

        def ready(frame):
            now = report(frame)
            return (len(now) == len(done) and all(ui.same_team(one.faces, other.faces) for one, other in zip(now, done))
                    and ui.again(frame, task))

        started, previous = None, None

        def trace(detail):
            nonlocal previous
            if previous != detail and callable(getattr(task, 'log_info', None)):
                task.log_info(f'一键协助核验 +{monotonic() - started:.1f}秒：{detail}')
            previous = detail

        def back(frame):
            page = self.place(frame)
            if page == ui.OVERVIEW:
                trace('看到协助总览')
                return page
            state = ui.entrance(frame, task) if page == ESTATE else None
            trace(f'页面 {page or "未认出"}，协助入口 {state or "未读取"}')
            return ESTATE if state in (ui.FREE, ui.FULL) else None

        def counting(frame):
            view = ui.overview(frame, task)
            if not view:
                trace('未读到总览次数和地产行')
                return None
            matched = [ui.running(view, row) for row in done]
            rows = '、'.join(row.state for row in view.rows)
            detail = f'总览 {view.count}，逐行 {rows}，报告 {len(done)} 处，奖励和头像均吻合 {sum(matched)} 处'
            if not all(matched):
                active = [row for row in view.rows if row.state == ui.RUNNING]
                for i, (item, ok) in enumerate(zip(done, matched), 1):
                    if not ok:
                        reward = any(ui.alike(row.reward, item.reward) for row in active)
                        detail += f'；报告第{i}处' + ('奖励吻合、头像不符' if reward else '未找到计时且奖励吻合的行')
            trace(detail)
            return view if all(matched) else None

        def receipt():
            nonlocal started
            started = monotonic()
            trace(f'已点「一键协助」，报告 {len(done)} 处')
            try:
                if self.wait(back, 15, missing) == ESTATE:
                    trace('已确认地产页，准备打开总览')
                    self.open_overview()
                result = self.wait(counting, 10, missing)
            except UnstableEvidence:
                trace(f'未连续核对成功，最后读数：{previous}')
                raise
            trace('已连续确认原队伍计时')
            return result
        view = self.submit('assist_again', ui.REPORT, '原来的人接着去协助', ui.AGAIN, ready, receipt)
        self.claimed += '，原来的人接着去了'
        return view

    # ---- 派遣 ----
    def open_overview(self):
        """从地产页打开协助总览，停在「协助」页签上，返回读数。这时正好有协助完成，就不点图标，返回 None，由 claim 去领。"""
        listed, titled = lambda frame: ui.overview(frame, self.task), self.at(ui.OVERVIEW)

        def opened(frame):
            page = self.place(frame)
            if page == ESTATE and ui.finished(frame, self.task):
                return ui.CLAIMABLE
            return page if page in (ui.OVERVIEW, ui.REPORT) else None
        if self.act(lambda still: self.click('icon', ui.ICON, still), self.settled, opened, '没有打开协助总览') != ui.OVERVIEW:
            return None
        return self.wait(listed, 3) or self.act(lambda still: self.click('tab', ui.TAB, still), titled, listed, '协助总览没有读全')

    def fill(self, name):
        """逐张点角色卡，直到协助小队站满、「开始协助」亮起来，返回这支小队。点了没站上去的换下一张。"""
        team = lambda frame: ui.team(frame, self.task)
        for card in self.wait(lambda frame: ui.cards(frame, self.task), 5) or ():
            now = self.wait(team, 5, '选人页没有读全')
            if now.filled == len(ui.SLOTS):
                break
            self.click('card', card, lambda frame: team(frame) == now)
            self.wait(lambda frame: (after := team(frame)) and after.filled > now.filled, 2)
        full = lambda frame: now if (now := team(frame)) and now.filled == len(ui.SLOTS) and now.ready else None
        return self.wait(full, 3, f'「{name}」没有站满人，没有派出')

    def send(self, row, before):
        """给一处空着的地产派人，返回派出后的总览。"""
        task, name = self.task, row.name
        task.info_set(DISPATCH, f'给「{name}」选人')
        self.act(lambda still: self.click('open', row.point, still),
                 lambda frame: (view := ui.overview(frame, task)) and row in view.rows,
                 lambda frame: ui.team(frame, task), f'没有打开「{name}」的选人页')
        # 选人页不写是哪处地产，只能对奖励
        self.wait(lambda frame: (now := ui.team(frame, task)) and ui.alike(now.reward, row.reward), 3,
                  f'选人页的奖励和「{name}」对不上，没有派出')
        team = self.fill(name)
        self.wait(lambda frame: ui.free_of_charge(frame, task), 5,
                  f'「{name}」的选人页多了没见过的字，可能要花东西，没有派出')
        missing = f'点了「开始协助」，没看到「{name}」开始计时，没有再点'

        def ready(frame):
            now = ui.team(frame, task)
            return now == team and ui.same_team(now.faces, team.faces) and ui.free_of_charge(frame, task)

        def counting(frame):
            """同样两个人在这处地产开始计时，次数正好多 1，也就是原来在外面的都没动。"""
            view = ui.overview(frame, task)
            now = view and next((other for other in view.rows if other.name == name), None)
            return view if (now and now.state == ui.RUNNING and ui.same_team(now.faces, team.faces)
                            and view.count == ui.Count(before.count.busy + 1, before.count.total)) else None

        def receipt():
            back = lambda frame: self.at(ui.OVERVIEW)(frame) or self.settled(frame) and ESTATE
            if self.wait(back, 15, missing) == ESTATE:
                self.open_overview()
            return self.wait(counting, 10, missing)
        view = self.submit('assist_start', ui.PICK, f'「{name}」开始计时，协助次数 {before.count} → {before.count.busy + 1}',
                           ui.START, ready, receipt)
        self.sent.append(name)
        return view

    def dispatch(self, view=None):
        """派到满额或没有空着的地产为止。领取以后总览已经开着，就从 view 接着看。"""
        self.part = DISPATCH
        view = view or self.open_overview()
        if view is None:
            return self.dispatch(self.claim())
        while view.count.busy < view.count.total:
            row = next((row for row in view.rows if row.state == ui.FREE), None)
            if row is None:
                break
            view = self.send(row, view)
        self.idle = '没有空着的地产' if view.count.busy < view.count.total else NO_PLACE
        self.left += [f'「{row.name}」的状态没认出来，没有动' for row in view.rows if row.state == ui.UNKNOWN]

    def run(self):
        """先领完成的，再看还有没有空着的，有就派人。"""
        self.open_estate()
        state = self.wait(self.state, 10, '没有读到地产页右上角的协助次数')
        if state == ui.CLAIMABLE:
            self.dispatch(self.claim())
        else:
            self.claimed = '没有可领的'
            if state == ui.FREE:
                self.dispatch()
            else:
                self.idle = NO_PLACE
        self.stayed = self.leave(*((ESTATE,) if self.keep_page and not self.left else ())) == ESTATE

    def results(self):
        """领取和派遣各自的结果，没走到的为空。"""
        sent = f'派人去了{"、".join(self.sent)}' if self.sent else self.idle
        return {CLAIM: self.claimed, DISPATCH: '；'.join(filter(None, (sent, *self.left)))}

    def summary(self):
        return '；'.join(f'{part}：{text}' for part, text in self.results().items() if text)


class EstateAssistModule:
    # 总调度按 order 从小到大执行：紧跟在城市地产（10）后面，普通收益的结果由城市地产自己报告。
    module_id, title, config_key, order = 'estate_assist', '地产协助', ENABLED, 11
    evidence_level = EvidenceLevel.PC_TEST
    shared_page = ESTATE

    def run(self, task, lease, gateway, *, keep_page=False, start_page=''):
        lease.assert_valid()
        gateway.journal.assert_clear()
        native = task.executor.interaction.foreground_input()
        run = EstateAssistRun(task, native, lease, gateway, keep_page=keep_page, start_page=start_page)

        def result(status, home, *why):
            for part, text in run.results().items():
                lines = text, *(why if part == run.part else ())    # 停下的原因写在正在做的那一行
                task.info_set(part, '；'.join(filter(None, lines)) or '没有走到这一步')
            return ModuleResult(self.module_id, status, self.title, self.evidence_level, actions=run.actions,
                                verified_actions=run.verified, returned_home=home,
                                note='；'.join(filter(None, (*why, run.summary()))))
        try:
            run.run()
            done = result(ModuleStatus.PARTIAL if run.left else
                          ModuleStatus.COMPLETED if run.verified else ModuleStatus.SKIPPED_NO_WORK, not run.stayed)
            done.returned_page = ESTATE if run.stayed else ''
            return done
        except RuntimeError as error:
            why = str(error).rstrip('。')
            if gateway.journal.has_pending():
                if file_for_return(gateway, lease):
                    return result(ModuleStatus.UNCERTAIN, run.retreat(), why)
                return result(ModuleStatus.UNCERTAIN, False, why, '领取或派遣结果不明，已保留待核验记录')
            failed = result(ModuleStatus.PARTIAL if run.verified else ModuleStatus.FAILED, run.retreat(), why)
            failed.navigation_only = not run.actions and isinstance(error, UnstableEvidence)
            return failed
        finally:
            monitors = native.hwnd_window.visible_monitors
            if native in monitors:
                monitors.remove(native)
