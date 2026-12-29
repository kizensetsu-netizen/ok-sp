"""独立活动任务。付费领奖均需用户开启并设置行程上限。"""
from time import monotonic

from src.daily_flow import reconnect, reward_budget
from src.daily_flow.actions import check_task_runtime
from src.daily_flow.activity_catalog import ACTIVITIES
from src.daily_flow.frame_gate import FrameGate, fresh_frame
from src.daily_flow.idle_balance import Balance
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.key_vision import hud_key
from src.daily_flow.loading import Loading, loading_percent
from src.daily_flow.modules import vine_rules
from src.daily_flow.modules.vine_wait import HandWait, VINE_WAIT_SECONDS
from src.daily_flow.reconnect import Reconnected, is_reconnecting
from src.daily_flow.template_match import Feature, unique_hit
from src.daily_flow.window_retry import INTERRUPTIONS, RetryExhausted, WindowRetry, WindowTemporarilyBlocked
from src.resolution import normalize_frame, supported_size

# 输入区域须结合当前页的模板或文字核对。红藤桌边服务只允许下一回合。
AREAS = {
    'coffee': {'stage': [(105,90,265,155)], 'list': [(1523,881,1810,980)],
               'select': [(73,185,365,925)], 'campaign_exit': [(520,945,895,1040)],
               'beans': [(1490,260,1815,524), (1590,953,1742,1023)],
               'extras': [(1490,260,1815,750), (1590,953,1742,1023)],
               'idle_leave': [(102,948,280,1022)], 'idle_confirm': [(1040,604,1222,676)]},
    'vine': {'challenge': [(1535,871,1810,1012)], 'round': [(800,911,1143,1012)],
             'tutorial': [(938,993,983,1028)], 'win_settle': [(675,950,725,990)],
             'skip_reward': [(785,967,820,1010)], 'exit_win': [(785,967,820,1010), (730,984,741,995)],
             'win_summary': [(936,986,985,1022)],
             'stage': [(1745,975,1810,1004),(1638,975,1698,1004)],
             'round_win': [(940,953,981,986)],
             'loss_summary': [(936,986,985,1022)],
             'hand': [(576,672,621,711),(1099,672,1143,711)],
             'shop': [(1175,942,1248,996)]},
}

# 牌局停滞上限（#178）：这么久没有已核实的进展就停止，与任务总超时分开计。只有新手牌或回合胜利回执、
# 购物或领奖核验、新回合首手、切角色核实才清零；点击、换页和画面变化都不算。
# 取值须大于各分段等待首尾相接的最长一段（失败重开：选牌、提交、统计、结算、开局到首手，约 200 秒），
# 只兜住分段等待管不到的反复切页和交替画面，不抢先于它们停止。
VINE_STALL_SECONDS = 300
# 单次循环最多计入的秒数。OK 暂停或游戏不在前台时等待发生在一次 sleep 内，不算牌局停滞。
VINE_STALL_STEP = 10

# 会开出新一局的点击 (页面, 按钮)。只是新局证据的一半，另一半见点击处的说明（#147）。
VINE_NEW_GAME_CLICKS = {('stage', '开始竞秘'), ('result', '重新挑战')}
VINE_SAME_GAME = '未确认是新局，按同一局保护；由助手开始或重新挑战下一局并确认后自动留档'
VINE_THIS_GAME = '记录来自本局；由助手开始或重新挑战下一局并确认后自动留档'


class VineStop(RuntimeError):
    """红藤到达总时限或牌局停滞（#178）。松键后由 run_activity 转成普通结果。

    unsettled：出售途中到时且记录未核清，须原样抛出。购买途中到时由商店流程记为结果不明，
    随后仍按普通结果停止，待核验记录保留。frame 为最后一张画面，供诊断截图。expired：到了总时限，不是停滞。"""
    unsettled = False

    def __init__(self, text, frame=None, expired=False):
        super().__init__(text)
        self.frame, self.expired = frame, expired


class _VineRecheckMiss(Exception):
    """发送前复核帧仍在同页或过渡（回合胜利提示闪动、位置微移；入口页单帧证据暂缺）：本次不点，继续观察。"""


# 回合胜利发送前复核连续未通过的上限；超过即停止，不点击。
VINE_RECHECK_MISSES = 3
# 红藤角色页、关卡页证据暂缺（按钮偏移、过渡动画、单帧 OCR 漏读）时读取新帧的上限（#61）。
# 每次成功点击后重新计数；用完仍未确认就停止，并说明未确认的是角色、进度还是按钮。
# 张数上限只用于任务直接在入口页启动、尚未发出任何输入时。自己点击、导航或切角色后到达的页面
# 仍按原 18 秒等待，不会更早停止。
VINE_ENTRY_RECHECKS = 12
# 入口上下文：尚未点击，或上一次点击是进入或回到入口页的动作。点过开始竞秘、继续游戏
# 或牌局内任何操作之后，不再按入口页暂缺处理，交回原等待。
VINE_ENTRY_CLICKS = ('challenge', 'exit_win')
VINE_ENTRY_PAGES = {'challenge': '角色页', 'stage': '关卡页'}
# 点完这些红藤页面后，指针会停在手牌或底部按钮上方（如「回合开始」「点击空白处继续」「下一回合」「确定」「重新挑战」）。
# 释放左键后短停，再用现有安全移动方式将指针移到桌面中央（归一化 960, 540），避免读手牌时悬停抬牌。
VINE_PARK_AFTER = frozenset({'round', 'round_win', 'tutorial', 'shop', 'win_summary', 'loss_summary', 'result'})
VINE_PARK_DELAY = .05


def _vine_step(pending_hand, last_click, starting, advancing, shopping):
    """停止说明里的当前步骤。只写固定名称，不含牌面、分数或识别文字。"""
    if pending_hand is not None:
        if pending_hand.ends_round:
            return '等待回合结算'
        return '等待计分与新手牌' if pending_hand.counter == 'plays' else '等待弃牌后的新手牌'
    if shopping and (last_click is None or last_click[0] == 'round_win'):
        return '局内商店'
    if last_click is None:
        return '启动与导航' if starting else '识别当前画面'
    if advancing:
        return '前往下一关'
    return {'hand': '选牌', 'round_win': '进入下一回合', 'shop': '进入下一回合', 'round': '等待回合首手',
            'challenge': '进入牌局', 'stage': '进入牌局', 'tutorial': '教学提示'}.get(last_click[0], '结算')


def _vine_win_stage(hit):
    """只读诊断：回合胜利横幅、线索栏是否已出现。直接复用 vine.Player.step 的区域与阈值常量。

    横幅与线索都在时，Player 未给出 round_win 只可能是底部继续提示未确认（同 WIN_PROMPT）。"""
    from src.daily_flow.modules.vine import WIN_BANNER, WIN_CLUE
    try:
        banner = hit('vine_'+WIN_BANNER[0], *WIN_BANNER[1], WIN_BANNER[2])
        clue = hit('vine_'+WIN_CLUE[0], *WIN_CLUE[1], WIN_CLUE[2])
    except Exception:
        # 诊断不得影响等待、点击或停止判断；识别异常由 Player 自己的同一判断处理。
        return '等待演出'
    if banner and clue:
        return '继续提示未确认'
    return '横幅或线索未齐' if banner or clue else '等待演出'


def _vine_gap(state):
    """已认出回合开始页或回合胜利页、只差一项证据时的说明（#241）；其他画面为空。"""
    return '{}已出现，{}未确认'.format(*state['gap']) if state.get('gap') else ''


def point_allowed(mode, page, point):
    x,y = point
    if mode == 'vine' and page == 'hand' and y in (780, 938, 965):
        from src.daily_flow.modules.vine_recog import card_center_x
        return any(x == card_center_x(n,i) for n in vine_rules.LIVE_HAND_COUNTS for i in range(n))
    return any(l <= x < r and t <= y < b for l,t,r,b in AREAS.get(mode, {}).get(page, ()))


def continuation(result, advance, repeats, marked_last):
    if result.get('page') != 'result' or result.get('won') is not True:
        return None
    if result.get('next'):
        if advance and not marked_last and result.get('last') is not True:
            return '下一关', result['next']
        return None
    if (repeats > 0 and result.get('again') and
            (result.get('last') is True or (marked_last and result.get('last') is None))):
        return '重新挑战', result['again']
    return None


def result_route(state, mode, hit, advance, repeats, marked_last):
    if state.get('won') is not True or (not advance and repeats <= 0):
        return None
    # 限制在结算底栏。禁止把其他位置的同名入口或未经模板复核的坐标当作切关控件。
    next_button = hit(mode+'_next_stage', 460, 912, 1460, 1040, .95)
    if state.get('next') and state['next'] != next_button:
        return None
    last = state.get('last')
    if hit(mode+'_last_stage', 0, 0, 1920, 1080, .95):
        if last is False:
            return None
        last = True
    return continuation(dict(state, next=next_button, last=last), advance, repeats, marked_last)


def _can_leave(task, native, lease, journal):
    """连着两张新画面都是大世界、主菜单或有「退出」「重新挑战」的结算页，接下来能安全退回大世界。只看，不点。

    失焦、F10 和手动接管照常抛出。牌桌等其他页面都不算。"""
    from src.daily_flow.modules.go_home import HOME, MENU, RESULT, HomeRun
    run = HomeRun(task, native, lease, journal)
    return run.wait(run.place, 2) in (HOME, MENU, RESULT)


def run_activity(task, native, lease, journal, mode, player_cls, templates):
    try:
        return _play(task, native, lease, journal, mode, player_cls, templates)
    except (reconnect.NetworkTimeout, RetryExhausted) as error:
        if hasattr(task, 'vine_cut_short'):
            task.vine_cut_short = True
        return str(error)
    except VineStop as stop:
        # 只接住这两种停止，此时按键已释放。提交结果不明等其他异常照常抛出。
        if stop.unsettled:
            raise
        task.vine_cut_short = True      # 牌局没有打完：VineTask 据此不执行「完成后退出」
        if stop.expired and task.vine_free and not journal.has_pending() and _can_leave(task, native, lease, journal):
            return f'已核验领取 {task.vine_claimed}，{task.vine_free}，已到总时限，停在可以退出的页面'
        save = getattr(task, 'screenshot', None)
        if callable(save) and stop.frame is not None:
            # 普通结果不会触发 OK 的错误截图，这里补一张，保存时同样经 screenshot_processor 遮挡。
            save(name='红藤停止', frame=stop.frame)
        return str(stop)


def _play(task, native, lease, journal, mode, player_cls, templates):
    activity = ACTIVITIES[mode]
    idle_clear = mode == 'coffee' and getattr(task, 'idle_clear', False) is True
    started = monotonic()
    time_limit = int(task.config['总超时（秒）'])
    longest = (getattr(task, 'config_type', None) or {}).get('总超时（秒）', {}).get('max')
    latest = None
    deadline = started + time_limit
    if idle_clear:
        from src.daily_flow.modules import coffee_idle
        from src.daily_flow.reward_budget import idle_limit
        idle_mode = task.config.get('消耗模式', '全部')
        repeats, marked_last, advance = 0, False, False
    else:
        if mode == 'vine' and (type(task.config.get('末关额外次数')) is not int
                               or not 0 <= task.config['末关额外次数'] <= 30):
            return '末关额外次数须为 0 到 30 的整数'
        repeats = int(task.config['末关额外次数'])
        marked_last = task.config['当前关为末关'] is True
        advance = task.config['通关后进入下一关'] is True
    count = authorized = idle_limit(task.config) if idle_clear else task.config.get('领取次数', 0)
    if mode == 'vine':
        task.vine_free = task.vine_claimed = ''     # 一键日常的共享额度或预留用完的原因（不为空时到下一个结算页就结束），那时已领多少
    if idle_clear and not count:
        return '速清消耗模式或部分领取次数无效'
    max_count = getattr(task, 'max_claims', 10) if idle_clear else 10
    advanced = getattr(task, 'vine_retry', {})
    reread_limit = advanced.get('红藤重新识别次数', 3)
    if type(reread_limit) is not int or not 1 <= reread_limit <= 5:
        reread_limit = 3
    rereads = 0
    read_pass = 0
    retry_limit = advanced.get('红藤重试次数', 3)
    retry_delay = advanced.get('红藤重试间隔（秒）', 2)
    if type(retry_limit) is not int or not 1 <= retry_limit <= 5:
        retry_limit = 3
    if type(retry_delay) is not int or not 1 <= retry_delay <= 5:
        retry_delay = 2
    retried = 0
    if type(count) is not int or not 0 <= count <= max_count:
        if idle_clear:
            return f'领取次数须为 0 到 {max_count} 的整数'
        return '领取次数须为 0 到 10 的整数'
    if count:
        reward = activity.load_reward()
        task.info_set('本轮行程上限', count * reward.COST)
    reward_checked = False
    entered_coffee = False
    if mode == 'coffee':
        # A paid budget selected for a removed mode must not silently carry to daily.
        if count and task.config.get('营业模式', '日常营业·理论与实践') != '日常营业·理论与实践':
            return '旧版其他营业模式的领奖设置未迁移；请先把领取次数设为 0'
        if not idle_clear and (type(task.config['末关额外次数']) is not int or not 0 <= repeats <= 30):
            return '末关额外次数须为 0 到 30 的整数'
    result_before = None
    spent = completed = unread_claims = 0

    def claimed():
        """已核验的份数或笔数。红藤有几笔只核验了行程、没读到道具数量时一并写明（#230）。"""
        return f'{completed}/{authorized}' + (f'，其中 {unread_claims} 笔道具数量未读清' if unread_claims else '')

    idle_finished = False
    idle_after_energy = None
    shared_end = ''     # 共享额度或预留不够再领一笔的原因
    features = task.executor.feature_set
    gate = FrameGate()
    window_retry = WindowRetry(task)
    player = player_cls()
    vine_shop_journal = journal.vine_shop() if mode == 'vine' and hasattr(journal, 'vine_shop') else journal
    if count and hasattr(journal, 'for_module'):
        journal = journal.for_module(mode)
        journal.assert_clear()
    elif mode == 'coffee' and hasattr(journal, 'coffee_reward') and journal.coffee_reward().has_pending():
        task.info_set('咖啡待核记录', '空闲行程有待核验记录，已锁定付费领奖，免费刷关可继续')
    shared = reward_budget.shared_resource(task, 'idle_trip') if count else None
    if shared is not None:
        # 价格不明的关按最低一档核对：连最便宜的都付不起，就不为领奖开局。
        why = shared.cannot_start(reward.COSTS[0] if mode == 'coffee' and not idle_clear else reward.COST)
        if why and mode == 'vine':
            task.vine_free, task.vine_claimed = why, claimed()      # 免费打到下一个结算页
        elif why:
            return f'{why}，没有开始'
    vine_new_game_started = False
    vine_new_hand_reads = 0
    vine_old_record = None
    vine_archive_failed = False
    vine_shop_hold = VINE_SAME_GAME
    settlement_sent = False
    losses = 0
    role_flow = None
    role_switched = False
    repeat_limit = repeats
    stay = False    # 领取次数没满、又没有下一关可去：不再退出结算，到账后直接「重新挑战」
    if mode == 'vine':
        from src.daily_flow.modules.vine import RETRY_OPTION, continue_paid, entry_gap, free_retry
        from src.daily_flow.modules.vine_roles import (AUTO_ROLE_OPTION, ROLES, RoleAdvance,
                                                      next_role_arrow, same_arrow, same_entry_action)
        role_flow = RoleAdvance()
        loss_limit = task.config.get(RETRY_OPTION, 0)
        task.vine_hand_count = None
        task.vine_paid_receipt = False
    previous = last_click = None
    starting = True
    pending_hand = None
    # 新手牌已确认、本程序在这手牌上尚未发出任何点击。确认到首次点击按当前选牌计时（自确认起 18 秒）。
    fresh_hand = False
    # 已确认新手牌的 (出牌, 弃牌) 剩余次数。保留到下一次提交或离开牌桌的点击；期间读到不同次数不点击。
    hand_counts = None
    # 确认新手牌后由本程序抬起的牌位。提交时抬起的牌须与之完全一致：用户或残留抬起的牌即使正是所需的牌，
    # 本程序只「取消」多余的那张也不能让它们变成本程序所选。None 表示这手牌不按此核对（如新回合首手）。
    own_raised = None
    recheck_misses = 0
    entry_misses = 0
    # 本任务已发出过到达入口页的输入（大世界导航、切角色箭头）：此后入口页暂缺按原等待期限，不用张数上限。
    entry_arrived = False
    advancing = None
    stage_proposed = None
    stage_selection_sent = False
    waiting_animation = False
    exit_block = None
    page_gap = ''
    shop_checked = False
    played = False
    checked = False
    changed = last_seen = monotonic()
    loader = None
    # 牌局停滞计时（#178）：idle 为最近一次已核实进展后的累计秒数。
    idle, idle_tick = 0., changed
    entering, receipts_seen, round_due = True, 0, True
    rounds_seen = 0
    cursor_park_pending = False

    def park_cursor(delay=0.):
        nonlocal cursor_park_pending
        if not hasattr(native, 'center_cursor'):
            cursor_park_pending = False
            return
        try:
            guard()
            if delay:
                task.sleep(delay)
                guard()
            native.center_cursor(0, guard)
        except WindowTemporarilyBlocked:
            cursor_park_pending = True
        else:
            cursor_park_pending = False

    def progressed():
        nonlocal idle, idle_tick
        idle, idle_tick = 0., monotonic()

    def stay_here():
        nonlocal stay, advancing, role_switched
        stay, advancing, role_switched, task.vine_paid_receipt = True, None, False, False
        task.info_set('通关进度', '没有下一关可去，重打当前选中的关卡')

    def unpaid_end():
        """共享额度用完：离开没领的奖励预览，停在能退出的结算页，按正常结束返回。"""
        end = reward.leave_unpaid(task, native, journal, route_frame, matcher, guard)
        return (f'已核验领取 {claimed()}，消耗 {spent} 点空闲行程；{task.vine_free}，跳过领奖' + (end and '；' + end))

    def round_started(clicked):
        """「回合开始」已过去，清空外层记的上一手状态。本程序点的和玩家自己点掉的都走这里（#241）。

        clicked 为点击时的画面标识；玩家自己点掉时没有，按同一页记。已提交、待确认的出牌或弃牌由调用方处理。"""
        nonlocal last_click, changed, previous, fresh_hand, hand_counts, own_raised
        nonlocal rereads, read_pass, retried, recheck_misses, entry_misses
        last_click, changed, previous = clicked or ('round', '回合开始'), monotonic(), None
        fresh_hand, hand_counts, own_raised = False, None, None
        rereads = read_pass = retried = recheck_misses = entry_misses = 0

    def vine_stop(text, expired=False):
        step = _vine_step(pending_hand, last_click, starting, advancing, shop_checked)
        return VineStop(f'{text}；当前步骤：{step}', latest, expired)

    def guard(holding=False):
        lease.assert_valid()
        if idle_clear:
            if task.config.get('消耗模式', '全部') != idle_mode or idle_limit(task.config) != authorized:
                raise RuntimeError('领取次数已变更，停止本轮')
        elif type(task.config.get('领取次数', 0)) is not int or task.config.get('领取次数', 0) != authorized:
            raise RuntimeError('领取次数已变更，停止本轮')
        if mode == 'vine' and advancing:
            from src.daily_flow.modules.vine import continue_paid, skip_to_next
            if not (continue_paid(task) if count else skip_to_next(task)):
                raise RuntimeError('红藤通关设置已变更，已停止切关')
        if holding:
            check_key_runtime(task)
        else:
            check_task_runtime(task)
        if not reconnect.waiting() and monotonic() >= deadline:
            if mode == 'vine':
                top = '（已是最大值）' if longest is not None and time_limit >= longest else ''
                raise vine_stop(f'本次任务总时限已到：从启动算起已 {monotonic()-started:.0f} 秒，上限 {time_limit} 秒{top}', expired=True)
            raise RuntimeError('达到活动总超时')
        native.check()

    def read_frame():
        nonlocal latest
        guard()
        since, before = monotonic(), reconnect.recoveries()
        raw, frame = fresh_frame(gate, task, native, guard)
        gate.resumed = before != reconnect.recoveries()
        if gate.resumed and not reconnect.waiting():
            resume(monotonic() - since)
        if mode == 'vine':
            # 第二帧确认按原始截图对象判断同帧（非 1080p 时归一化帧每次都是新数组）。
            player.raw_capture = (raw, frame)
        if (frame.shape[:2] != (1080,1920) or not supported_size(native.size)
                or task.executor.method.hwnd_window is not native.hwnd_window
                or native.hwnd_window.hwnd != native.target):
            h,w=frame.shape[:2]
            raise RuntimeError(f'活动截图 {w}×{h}，客户区 {native.size}。需要受支持的16:9尺寸，窗口重连后请重启任务。')
        if (recent := getattr(task, '_result_frames', None)) is not None:
            recent.append((gate, frame))
        latest = frame
        return frame

    def resume_wait(blocked_at):
        # 红藤已提交后的等待、新手牌确认到首次点击的上限：遮挡恢复只顺延暂停时长，不重开整段等待（#65、#146）。
        # 其余沿用原规则重算。
        resumed = monotonic()
        if mode == 'vine' and (pending_hand is not None or fresh_hand):
            return changed + (resumed - blocked_at), resumed
        return resumed, resumed

    def recheck():
        frame = read_frame()
        if gate.resumed:
            raise Reconnected
        return frame

    def wait_reconnect(sample):
        since = monotonic()
        if not is_reconnecting(sample, task):
            return False

        def probe():
            fresh = read_frame()
            # 前台驱动还要检查手动按键和光标偏移，只检查，不移动。
            if hasattr(native, 'clickable'):
                native.clickable()
            return fresh

        def clear():
            fresh = window_retry.read(probe)
            if not is_reconnecting(fresh, task):
                return fresh

        reconnect.wait(task, clear, lambda: window_retry.read(guard), clock=monotonic)
        resume(monotonic() - since)
        return True

    def resume(pause):
        nonlocal changed, last_seen, idle_tick, previous, result_before, stage_proposed, started, deadline
        nonlocal vine_new_hand_reads
        started += pause
        deadline += pause
        changed += pause
        last_seen += pause
        idle_tick += pause
        if pending_hand:
            pending_hand.resume()
        vine_new_hand_reads = 0
        if role_flow and role_flow.since is not None:
            role_flow.since += pause
            role_flow.arm = role_flow.after = None
        if hasattr(player, 'resume_after_pause'):
            player.resume_after_pause(pause)
        previous = result_before = stage_proposed = None

    def route_frame():
        # 导航和离开结算页时不会调用 read_state，也要等重连。
        frame = read_frame()
        while wait_reconnect(frame):
            frame = read_frame()
        return frame

    def read_state(sample, find):
        current = player.step(sample, task, find)
        if current['page'] in ('unknown', 'transition') and wait_reconnect(sample):
            raise Reconnected
        return current

    def save_unrecognized(frame):
        save = getattr(task, 'screenshot', None)
        if callable(save):
            guard()
            # ok-script 保存时经 screenshot_processor 遮挡一次，这里交原始帧。
            save(name='红藤未识别', frame=frame)

    def wait_retry():
        nonlocal previous
        previous = None
        if page == 'result' and not player.retry_moved:
            # 领奖后鼠标可能还压在「重新挑战」上。只移开一次，窗口被挡交给下一帧。
            player.retry_moved = True
            if hasattr(native, 'center_cursor'):
                try:
                    native.center_cursor(0, guard)
                except WindowTemporarilyBlocked:
                    pass
        task.sleep(.12)

    def nav_matcher(frame):
        def hit(name, x, y, r, b, threshold=.90):
            return unique_hit(frame, features, Feature('sp_auto_'+name,
                               (x/1920, y/1080, r/1920, b/1080)), threshold)
        return hit

    def matcher(frame):
        find = nav_matcher(frame)
        def hit(name, *args, **kwargs):
            found = find(name, *args, **kwargs)
            if not found and name == 'hud_h' and hud_key(frame, features):
                return 335, 54  # 键帽半透明，天空太亮时整块差一点过线：再只比键帽内部，返回它的中心
            return found
        return hit

    while True:
        try:
            frame = read_frame()
        except WindowTemporarilyBlocked as blocked:
            blocked_at = monotonic()
            previous = result_before = None
            try:
                window_retry.pause(blocked)
            except RetryExhausted as error:
                return str(error)
            changed, last_seen = resume_wait(blocked_at)
            if pending_hand:
                pending_hand.resume()
            continue
        if not checked:
            if not features.check_size(frame) or any(not features.feature_exists(k) for k in templates):
                raise RuntimeError('缺少活动识别模板，请完整解压或修复安装后重启助手。')
            checked = True

        if loader is not None:
            if wait_reconnect(frame) or loader.wait(loading_percent(frame, task)):
                previous = result_before = stage_proposed = None
                continue
            changed, last_seen = changed + loader.delay, last_seen + loader.delay
            idle_tick += loader.delay
        hit = matcher(frame)
        settling = getattr(player, 'settling', None) if mode == 'vine' else None
        repeat_skipped = mode == 'vine' and getattr(player, 'repeat_skipped', False)
        # 从「等待结算」接手时没打过牌。末关点过跳过后，仍须核对免费重开的页面。
        can_settle = played or bool(settling) or repeat_skipped
        if mode == 'vine':
            receipts = getattr(player, 'receipts', 0)
            if receipts > receipts_seen or entering and not starting:
                # 新的出牌、弃牌或回合胜利回执；或首次确认活动画面（整轮只有一次）。
                round_due = True
                progressed()
            entering, receipts_seen = starting, receipts  # 新一局换 Player，回执从 0 计，不算进展
            tick = monotonic()
            idle, idle_tick = idle + min(tick-idle_tick, VINE_STALL_STEP), tick
            if idle >= VINE_STALL_SECONDS:
                raise vine_stop(f'牌局停滞：累计 {idle:.0f} 秒没有新进展（停滞上限 {VINE_STALL_SECONDS} 秒）')
            player.free_repeat = not count and marked_last and can_settle and repeats > 0
            player.read_pass = read_pass
            player.counter_pass = pending_hand.reviews if pending_hand else 0
        try:
            state = read_state(frame, hit)
        except Reconnected:
            continue
        if settlement_sent and (state['page'], state.get('label')) == ('stage', '结算'):
            state = entry_gap('stage', '按钮', '已点过一次结算，关卡页仍在等待结算')
        page = state['page']
        if settling == 'loss_summary' and page == 'challenge':
            # 旧败局已回到入口，重新按启动时的规则选择角色，不占本轮重挑战次数。
            player = player_cls()
            starting = True
            previous = last_click = None
            entry_misses = 0
        if mode == 'vine':
            rounds = getattr(player, 'skipped_rounds', 0)
            if rounds > rounds_seen and pending_hand is None:
                round_started(None)
                task.info_set('牌局状态', '「回合开始」已被点掉，按新回合重新读取手牌')
            rounds_seen = rounds
        lacking = '，'.join(filter(None, (state.get('missing') and f"缺少：{state['missing']}", state.get('unread'))))
        lacking = f'（{lacking}）' if lacking else ''
        if state.get('exit_block') != exit_block:
            # 只在原因变化时写一次。原因还在时，占住下面「等待牌局动画」的提示，不让它盖掉。
            exit_block = state.get('exit_block')
            task.info_set('牌局状态', f'结算页暂不退出：{exit_block}，期间不点击' if exit_block
                          else '结算页画面已变化，继续核对')
            waiting_animation = bool(exit_block)
        if mode == 'vine' and _vine_gap(state) not in ('', page_gap):
            page_gap = _vine_gap(state)
            task.info_set('牌局状态', f'{page_gap}，期间不点击')
            waiting_animation = True
        if mode == 'vine' and (state.get('resuming') or (page, state.get('label')) == ('stage', '继续游戏')):
            # 看到旧局续局入口，不论由谁点进去，都作废之前的开局点击（#147）。误读一帧只会让本局不购物。
            vine_new_game_started = False
            if not vine_archive_failed:
                vine_shop_hold = VINE_SAME_GAME
        if repeat_skipped:
            if page not in ('result', 'transition', 'unknown', 'stuck') or (page == 'result' and not state.get('won')):
                return '未确认通关后的下一步，已停止切关'
        if mode == 'vine' and state.get('repeat'):
            if not player.free_repeat or advancing:
                return '未启用或未核验红藤结算后的切关'
        elif mode == 'vine' and page in ('skip_reward','exit_win'):
            from src.daily_flow.modules.vine import continue_paid, skip_to_next
            paid = (count and page == 'exit_win' and continue_paid(task)
                    and (reward_checked and task.vine_paid_receipt or advancing in ('exited', 'select')))
            if not advance or marked_last or not (paid or (not count and skip_to_next(task))):
                return '未启用或未核验红藤结算后的切关'
            if not advancing:
                advancing = 'reward'
                stage_proposed = None
                stage_selection_sent = False
        ended = False
        if role_flow is not None:
            role_enabled = (task.config.get(AUTO_ROLE_OPTION) is True and advance and not marked_last
                            and (not count or continue_paid(task)))
            if role_flow.waiting is not None:
                if not role_enabled:
                    return '红藤切角色已关闭，未再操作'
                successor = role_flow.observe(state)
                if successor:
                    player.chapter = successor
                    advancing = None if state.get('resuming') else 'exited'
                    role_switched = True
                    stage_proposed = None
                    stage_selection_sent = False
                    changed = monotonic()
                    progressed()
                    task.info_set('红藤挑战角色', f'已确认切换到{ROLES[successor[0]][0]}')
                elif monotonic()-role_flow.since >= 8:
                    return '未确认下一位角色已解锁，不重复点箭头'
                else:
                    previous = None
                    task.sleep(.22)
                    continue
            chapter,progress = state.get('chapter'),state.get('chapter_progress')
            completed_role = (page=='challenge' and chapter and progress
                              and tuple(progress)==(chapter[1],chapter[1]))
            # 从大世界走进来时 starting 已清掉：免费刷关只要还没点过，仍算刚开始，先换人再挑战。
            # 领奖时照旧先在这里打一局，没有下一位可换时也不会一次都领不到。
            fresh = starting or (not count and last_click is None)
            # 这位全部打过，也没有下一位可换。领取次数没满就再进这位的关卡，不在这里结束。
            ended = bool(count and completed_role and not (role_enabled and chapter[0] < max(ROLES)
                                                           and chapter[0] not in role_flow.visited))
            if role_enabled and completed_role and not ended and (fresh or advancing == 'exited'):
                if chapter[0]>=max(ROLES) or chapter[0] in role_flow.visited:
                    return '已到最后一个挑战角色，不重复循环'
                if getattr(player,'chapter',None) not in (None,chapter):
                    return '角色与已核验进度不一致，未切换'
                if role_flow.since is None:
                    role_flow.since=monotonic()
                arrow = next_role_arrow(frame)
                proposal = role_flow.propose(state,arrow,monotonic())
                if proposal:
                    journal.assert_clear()
                    def role_guard():
                        guard()
                        if task.config.get(AUTO_ROLE_OPTION) is not True:
                            raise RuntimeError('红藤自动切角色已关闭')
                        if getattr(native,'point',None) is None:
                            return
                        recent=recheck()
                        now_state = read_state(recent, matcher(recent))
                        if (now_state.get('page')!='challenge' or now_state.get('chapter')!=chapter
                                or now_state.get('chapter_progress')!=progress
                                or not same_arrow(next_role_arrow(recent), arrow)):
                            raise RuntimeError('未复核当前角色通关与右箭头，未切换')
                    try:
                        native.click_client('vine_next_role',arrow,role_guard)
                    except Reconnected:
                        continue
                    role_flow.dispatch(chapter,monotonic())
                    entry_misses = 0
                    entry_arrived = True
                    task.info_set('红藤挑战角色','已点击下一位角色，等待核对角色和解锁进度')
                    continue
                if monotonic()-role_flow.since >= 6:
                    return '当前角色已通关，但未识别到稳定的下一位箭头，未点击'
                task.sleep(.22)
                continue
        if advancing and not ended and page not in ('unknown','transition','stuck','tutorial'):
            from src.daily_flow.modules.vine_progress import (next_stage_ready, next_stage_selection, no_next_stage,
                                                              stage_evidence)
            allowed = {'reward': ('skip_reward','exit_win'), 'skipped': ('skip_reward','exit_win'),
                       'exited': ('exit_win','challenge','stage'), 'select': ('challenge','stage')}
            if page not in allowed[advancing]:
                return '未确认通关后的下一步，已停止切关'
            chapter = state.get('chapter', (1, 8))
            if page in ('challenge', 'stage'):
                confirmed_chapter = getattr(player, 'chapter', None)
                if confirmed_chapter is None:
                    return '本局开始前未确认挑战角色，已退出结算，不自动开启另一挑战'
                if confirmed_chapter != chapter:
                    return '结算后角色已切换，未开启另一挑战'
            count_in_chapter = chapter[1]
            progress = state.get('chapter_progress')
            if page == 'challenge' and progress and progress[0] == progress[1]:
                return '当前挑战已全部通关。未重复进入已通关挑战，请切换到下一位已解锁角色。'
            if page == 'stage' and (state.get('label') != '开始竞秘' or not next_stage_ready(frame, count_in_chapter, allow_first=role_switched)):
                # 如果仍选中已通关关卡，先选左栏唯一可证明的下一关，下一帧再核对开始。
                candidate = (next_stage_selection(frame, count_in_chapter, allow_first=role_switched)
                             if state.get('label') == '开始竞秘' else None)
                if candidate is not None and candidate == stage_proposed and not stage_selection_sent:
                    journal.assert_clear()
                    def verify_stage_row():
                        guard()
                        if getattr(native, 'point', None) is None:
                            return
                        probe = recheck()
                        new_state = read_state(probe, matcher(probe))
                        if (new_state.get('label') != '开始竞秘'
                                or new_state.get('chapter', (1, 8)) != chapter
                                or next_stage_selection(probe, count_in_chapter, allow_first=role_switched) != candidate):
                            raise RuntimeError('左栏下一关标记已变化，未点击')
                    try:
                        native.click_client('vine_next_stage_row', candidate, verify_stage_row)
                    except Reconnected:
                        continue
                    task.info_set('通关进度', '已选中左栏下一关，等待核对开始竞秘')
                    stage_selection_sent = True
                    changed = monotonic()
                stage_proposed = candidate
                if monotonic() - changed >= 8:
                    if count and no_next_stage(frame, count_in_chapter):
                        stay_here()
                        continue
                    evidence = stage_evidence(frame, count_in_chapter)
                    task.info_set('红藤切关诊断', f"{state.get('label')}；{evidence}")
                    save = getattr(task, 'screenshot', None)
                    if callable(save):
                        # ok-script 保存时经 screenshot_processor 遮挡一次，这里交原始帧。
                        save(name='红藤切关核对', frame=frame)
                    return f'未确认选中已解锁且未通关的下一关：{evidence}'
                previous = None
                task.sleep(.25)
                continue
        gap = state.get('unconfirmed') if mode == 'vine' and page == 'unknown' else None
        where = state.get('where')
        if (gap and pending_hand is None
                and (last_click is None or (last_click[0] in VINE_ENTRY_CLICKS and last_click[0] != where))):
            # 入口页证据暂缺：不点击，读取新帧复核；证据恢复后按原流程继续。刚点过同一页时
            # 页面正在离开，仍按原等待处理。不改变 starting，开局自动切角色仍可用。
            entry_misses += 1
            previous = None
            place = VINE_ENTRY_PAGES.get(where, '入口页')
            detail = state.get('detail') or ''
            waited = monotonic()
            # 自己点击后页面可能加载较慢：与原等待同一期限（点击后 18 秒且 18 秒未见已知页面），
            # 只把停止提示换成分项说明；直接在入口页启动且尚未发出输入时才用张数上限。
            direct = last_click is None and not entry_arrived
            timed_out = (entry_misses >= VINE_ENTRY_RECHECKS if direct
                         else waited-changed >= VINE_WAIT_SECONDS and waited-last_seen > 18)
            if timed_out:
                save = getattr(task, 'screenshot', None)
                if callable(save):
                    guard()
                    # ok-script 保存时经 screenshot_processor 遮挡一次，这里交原始帧。
                    save(name='红藤入口核对', frame=frame)
                return (f'红藤{place}{gap}未确认：{detail}（已读取 {entry_misses} 张新帧仍未恢复），'
                        f'未点击，停止操作')
            budget = (f'{entry_misses}/{VINE_ENTRY_RECHECKS}' if direct
                      else f'{entry_misses} 次，已等 {waited-changed:.0f} 秒')
            task.info_set('红藤入口', f'{place}{gap}未确认（{detail}），读取新帧复核 {budget}，期间不点击')
            task.sleep(.3)
            continue
        if starting and page == 'unknown' and not state.get('reason') and not state.get('gap'):
            from src.daily_flow.modules import activity_nav
            first = activity_nav.observe(mode, frame, task, nav_matcher(frame))
            if first:
                status = activity_nav.navigate(mode, first, task, native, journal, guard, route_frame, nav_matcher)
                if status:
                    return status
                starting = False
                # 只确认已在角色页（ready）时导航层没有发出输入，仍算直接在页面上启动。
                entry_arrived = entry_arrived or first[0] != 'ready'
                changed = last_seen = monotonic()
                continue
        elif page not in ('unknown', 'transition'):
            starting = False
        if page != 'result':
            result_before = None
        guard()
        now = monotonic()
        elapsed = now-changed
        buttons = state.get('retry_buttons')
        if buttons:
            # 道具和按钮未必同时出现。慢机每帧约 .4 秒，连同重读间隔，10 秒约能看 19 帧。
            if elapsed >= 10:
                save_unrecognized(frame)
                return f'已核验领取 {claimed()}，{buttons}，未确认可以重新挑战，停止'
            if page == 'unknown':
                wait_retry()
                continue
        if pending_hand:
            decision = pending_hand.step(now, elapsed, state, player, waiting_animation, lambda: _vine_win_stage(hit))
            if page in ('round_win', 'win_settle') and decision.stop:
                return decision.stop
        if mode == 'coffee' and page == 'idle_escape':
            journal.assert_clear()
            try:
                guard()
                native.send_reward_esc(lambda: guard(holding=True))
            except WindowTemporarilyBlocked as blocked:
                blocked_at = monotonic()
                previous = result_before = None
                try:
                    window_retry.pause(blocked)
                except RetryExhausted as error:
                    return str(error)
                changed, last_seen = resume_wait(blocked_at)
                continue
            player.escape_sent()
            window_retry.clear()
            previous = None
            changed = last_seen = monotonic()
            task.info_set('当前操作', state['label'])
            # 暂停菜单有淡入动画；先等界面稳定再点击「退出经营」，避免动画早期的点击被吞。
            task.sleep(.35)
            continue
        if (mode == 'vine' and fresh_hand and page in ('hand', 'unknown', 'transition')
                and now-changed > VINE_WAIT_SECONDS
                and not (page == 'hand' and hand_counts is not None
                         and (state.get('plays'), state.get('discards')) != hand_counts)):
            # 新手牌确认到首次点击：自确认起 18 秒封顶，任何画面类型（手牌、未知、过场、有原因的暂缺）都在这里检查。
            # 交替出现的手牌页会刷新 last_seen，不能依赖「18 秒未识别」上限。次数读数不一致的手牌页由下面按原因停止。
            return f'当前选牌失败：新手牌已确认 18 秒仍未稳定到可点选，已停止{lacking}'
        if page in ('unknown', 'transition'):
            previous = None
            hand_stop = ''
            context = None
            if (mode == 'vine' and cursor_park_pending and state.get('reason') == '手牌未读全'
                    and hasattr(native, 'center_cursor')):
                # 点完回合开始或继续提示后移开鼠标时窗口被短暂遮挡：手牌出现但读不全时再移开一次，不等满 18 秒。
                cursor_park_pending = False
                try:
                    native.center_cursor(0, guard)
                except WindowTemporarilyBlocked:
                    pass
            if pending_hand:
                if decision.status:
                    task.info_set('牌局状态', decision.status)
                    waiting_animation = True
                if decision.delay:
                    task.sleep(decision.delay)
                    continue
                hand_stop = decision.stop
            elif mode == 'vine' and last_click is not None:
                context = ('当前选牌' if last_click[0] == 'hand'
                           else '新回合未就绪' if last_click[0] in ('round', 'round_win', 'shop') else None)
                if (last_click[0] in ('round', 'round_win', 'shop', 'stage', 'challenge', 'result',
                                      'tutorial', 'win_settle', 'win_summary', 'skip_reward', 'exit_win')
                        and elapsed < VINE_WAIT_SECONDS):
                    if not waiting_animation:
                        task.info_set('牌局状态', (f'{context}，' if context else '') + '等待牌局动画结束，期间不点击')
                        waiting_animation = True
                    task.sleep(.20)
                    continue
            if context == '当前选牌' and not waiting_animation and now-changed >= .45:
                # 上一手回执已消费：这里只是当前选牌画面暂缺，按普通重识别和未知画面上限处理。
                # 点选后 .45 秒内是正常抬牌动画，不记。
                task.info_set('牌局状态', '当前选牌画面未确认' + ('（新手牌已确认）' if fresh_hand else '')
                              + '，期间不点击')
                waiting_animation = True
                if fresh_hand and hasattr(native, 'center_cursor'):
                    # 刚点过「弃牌」或「出牌」，鼠标还停在按钮上，按钮会变亮。后面又是亮色衣物时，字就看不清了。
                    # 只移到桌面中央，不点击。窗口被挡时由下一次取帧按原规则处理。
                    try:
                        native.center_cursor(0, guard)
                    except WindowTemporarilyBlocked:
                        pass
            partial_hand = mode == 'vine' and bool(state.get('reason'))
            if partial_hand:
                # 抬牌动画尚未结束，仅短等新帧，不降低识别阈值、不补点。
                if last_click and last_click[0] == 'hand' and not pending_hand and now-changed < .45:
                    task.sleep(.045)
                    continue
                # 桌面标志仍在，但一张牌或次数不清。重新读整帧，不沿用残缺状态。
                if starting and state['reason'] == '手牌未读全' and hasattr(native, 'center_cursor'):
                    # 接手时鼠标可能还停在牌上。只移到桌面中央，不点击，下一帧再认。
                    native.center_cursor(0, guard)
                starting = False
                if pending_hand and rereads < reread_limit:
                    hand_stop = pending_hand.late_stop(elapsed, state)
                if rereads < reread_limit and not hand_stop:
                    rereads += 1
                    read_pass = rereads
                    task.info_set('重新识别', f"{rereads}/{reread_limit} · {state['reason']}")
                    task.sleep(.65)
                    continue
            if hand_stop or partial_hand or now - last_seen > 18:
                if mode == 'vine':
                    save_unrecognized(frame)
                    if state.get('gap'):
                        # 不是手牌超时：页面已认出，写明缺哪一项（#241）。
                        return f'红藤{_vine_gap(state)}（已等 {now-changed:.0f} 秒），未点击，停止操作'
                    if hand_stop:
                        return hand_stop
                    if rereads:
                        phase = decision.detail if pending_hand else '（当前选牌失败）' if context == '当前选牌' else ''
                        return f"已重新识别 {rereads} 次，{state.get('reason','未确认红藤画面')}{phase}{lacking}，停止操作"
                    if context == '当前选牌' and fresh_hand:
                        return f'当前选牌失败：新手牌已确认，选牌画面未恢复，已停止{lacking}'
                    if context in ('当前选牌', '新回合未就绪'):
                        what = '当前选牌失败' if context == '当前选牌' else context
                        return f'{what}：「{last_click[1]}」后未确认活动画面，已停止{lacking}'
                unread = mode == 'coffee' and state.get('unread')
                detail = f'（{unread}）' if unread else f'（结算页未退出：{exit_block}）' if exit_block else ''
                if not last_click:
                    return f'未确认活动画面{detail}，已停止' if unread else '未确认活动画面，停止操作'
                return f'「{last_click[1]}」后未确认活动画面{detail}，已停止'
            task.sleep(.08)
            continue
        if page in ('stuck', 'lap_unknown', 'lap_done'):
            return state['label']
        if rereads and (page != 'hand' or previous is not None):
            task.info_set('重新识别', f'已恢复 · 复核 {rereads} 次')
            rereads = 0
        if page != 'hand':
            read_pass = 0
        last_seen = now
        point = state.get('click')
        label = state.get('label', page)
        loss_retry = False
        if mode == 'vine' and vine_new_game_started:
            vine_new_hand_reads = vine_new_hand_reads+1 if page == 'hand' else 0
            if vine_new_hand_reads >= 2:
                vine_shop_hold = VINE_THIS_GAME
                if vine_shop_journal.archive_vine_shop_after_new_game(vine_old_record):
                    task.info_set('红藤商店', '已确认新局，旧局待核记录留档，新局可正常购物')
                elif vine_shop_journal.archive_problem:
                    vine_archive_failed = True
                    vine_shop_hold = f'已确认新局，但旧记录未能留档：{vine_shop_journal.archive_problem}'
                    task.info_set('红藤商店', f'{vine_shop_hold}。保留记录，本局不自动购物')
                vine_new_game_started = False
        if mode == 'vine' and page == 'hand':
            cursor_park_pending = False
            shop_checked = False
            if round_due and last_click is not None and last_click[0] == 'round':
                # 新回合首手。上一手有回执后只计一次，回合页与手牌页来回切换不重复计。
                round_due = False
                progressed()
            hand_count = state.get('hand_size', len(state.get('cards', ())))
            if hand_count in vine_rules.LIVE_HAND_COUNTS:
                task.vine_hand_count = state.get('limit', hand_count)
        if pending_hand and page == 'hand':
            if decision.stop:
                return decision.stop
            if decision.delay:
                previous = None
                if decision.status:
                    task.info_set('牌局状态', decision.status)
                    waiting_animation = True
                task.sleep(decision.delay)
                continue
            # 回执只消费一次。新手牌从确认时刻重新计时。
            pending_hand = None
            fresh_hand = True
            hand_counts = (state.get('plays'), state.get('discards'))
            own_raised = set()
            rereads = read_pass = 0
            changed = now
            task.info_set('牌局状态', decision.status)
            waiting_animation = False
        hold = None
        if mode == 'vine' and page == 'hand' and hand_counts is not None:
            seen_counts = (state.get('plays'), state.get('discards'))
            if seen_counts != hand_counts:
                # 次数读回提交前的值或其他不同读数：不能据此重新决策和再次提交。
                hold = ('剩余次数与已确认新手牌不一致'
                        f'（出牌 {seen_counts[0]}、弃牌 {seen_counts[1]}，确认时 {hand_counts[0]}、{hand_counts[1]}）')
        if (hold is None and mode == 'vine' and page == 'hand' and own_raised is not None
                and point is not None and point[1] == 692 and set(state.get('selected', ())) != own_raised):
            # 可提交的抬起牌不是本程序在这手牌上抬起的（用户接管或旧选牌残留）：不提交。
            hold = '新手牌已确认，但抬起的牌不是本程序所选'
        if hold:
            previous = None
            if now-changed > VINE_WAIT_SECONDS:
                return f'{hold}，未点击，停止操作'
            if not waiting_animation:
                task.info_set('牌局状态', f'{hold}，期间不点击')
                waiting_animation = True
            task.sleep(.08)
            continue
        if waiting_animation:
            task.info_set('牌局状态', '牌局画面已恢复，继续核对操作')
            waiting_animation = False
        if page == 'result':
            old_loss = settling == 'loss_summary'
            if not can_settle:
                if last_click is None or last_click[0] in ('loss_summary','win_summary') or now-changed > 10:
                    return '当前停在结算页，不重复提交'
                task.sleep(.15)
                continue
            if mode == 'vine' and task.vine_free:
                return unpaid_end()
            if count and not reward_checked and not old_loss:
                if result_before != state:
                    result_before = state
                    task.sleep(.45 if mode == 'vine' else .18)
                    continue

                def reward_frame(**kwargs):
                    before = reconnect.recoveries()
                    sample = read_frame()
                    value = reward.read_reward(sample, task, matcher(sample), **kwargs)
                    if before != reconnect.recoveries() or wait_reconnect(sample):
                        # 领奖前作废这一轮。点击后只断开连续帧，继续等同一笔回执。
                        if kwargs.get('why') is not None:
                            raise Reconnected
                        return None
                    return value

                if idle_clear:
                    energy = reward.balance(frame, task)
                    if energy is not None and energy.amount < reward.COST and state.get('layout') in ('two', 'three'):
                        task.info_set('剩余空闲行程', str(energy))
                        end = coffee_idle.finish(task, native, journal, route_frame, matcher, guard, skip_energy=energy)
                        return (f'已核验领取 {completed}/{count}，消耗 {spent} 点空闲行程；'
                                f'剩余 {energy}，{end}')
                budget = (count-completed) * reward.COST
                # 红藤：已提交待核验时补上此前的已核验数，不把本笔计为零消耗（#66）。
                uncertain = reward.RewardUncertain if mode == 'vine' else ()
                try:
                    cost = reward.claim_once(task, native, lease, journal, reward_frame, guard, budget)
                except Reconnected:
                    continue
                except RuntimeError as error:
                    if isinstance(error.__cause__, reconnect.NetworkTimeout):
                        raise error.__cause__
                    if not isinstance(error, uncertain):
                        raise
                    raise reward.RewardUncertain(error.detail, f'。此前已核验领取 {claimed()}，'
                                                 f'已核验消耗 {spent} 点空闲行程，不含本笔') from error
                # 红藤一次可领多份：按已核验的消耗折算份数，不按点击次数（#230）。其他玩法仍是单笔。
                shares = cost // reward.COST if mode == 'vine' and cost and cost > 0 and cost % reward.COST == 0 else 1
                if not cost and getattr(cost, 'reason', None) == 'shared_budget':
                    # 读数都已核实，只是共享额度或预留不够：放弃这一份，按正常结束离开结算页。
                    if mode == 'vine':
                        task.vine_free, task.vine_claimed = cost.text, claimed()
                        return unpaid_end()
                    from src.daily_flow.modules import coffee_idle
                    energy = task._coffee_last_energy
                    end = coffee_idle.finish(task, native, journal, route_frame, matcher, guard, skip_energy=energy, spare=True)
                    return (f'已核验领取 {claimed()}，消耗 {spent} 点空闲行程；{cost.text}，这一份没有领；'
                            f'剩余 {energy}，{end}')
                if not cost or (mode == 'vine' and (cost != shares*reward.COST or shares > count-completed)):
                    if mode == 'vine' and getattr(cost, 'text', ''):
                        return (f'红藤领奖{cost.text}。已核验领取 {claimed()}，'
                                f'已核验消耗 {spent} 点空闲行程')
                    if getattr(cost, 'text', ''):
                        return f'奖励或行程未确认（{cost.text}），已核验领取 {claimed()}，消耗 {spent} 点空闲行程'
                    return f'奖励或行程未确认，已核验领取 {claimed()}，消耗 {spent} 点空闲行程'
                completed += shares
                spent += cost
                reward_checked = True
                progressed()
                # 行程扣减已核验，但道具数量没读到：份数照扣，不写获得了多少道具（#230）。
                unread_amount = getattr(cost, 'reason', None) == 'amount_unread'
                unread_claims += unread_amount
                if idle_clear:
                    idle_after_energy = getattr(task, '_coffee_last_energy', None)
                    if not isinstance(idle_after_energy, Balance):
                        return (f'已核验领取 {completed}/{count}，消耗 {spent} 点空闲行程；'
                                '未读到剩余空闲行程，已停止')
                    task.info_set('剩余空闲行程', str(idle_after_energy))
                    idle_finished = idle_after_energy.amount < reward.COST or completed == count
                if shared is not None and completed < count and not idle_finished:
                    # 再开一局仍领同一档：付不起就不开。
                    price = cost if mode == 'coffee' else reward.COST
                    shared_end = reward_budget.shared_resource(task, 'idle_trip').exhausted(price, shared.balance)
                    idle_finished = bool(idle_clear and shared_end)
                if mode == 'vine':
                    from src.daily_flow.modules.vine import continue_paid
                    # 从牌局中接手时不知道是哪位角色，退出去也认不出下一关，同样重打这一关。
                    task.vine_paid_receipt = bool(state.get('won') is True and continue_paid(task)
                                                  and not stay and getattr(player, 'chapter', None))
                    if not task.vine_paid_receipt and completed < count and not shared_end:
                        player.retry_won = state.get('won')
                task.info_set('已核验领取', claimed())
                task.info_set('本轮已核验行程消耗', spent)
                if mode == 'vine' and completed < count:
                    task.info_set('红藤结算', (cost.text if unread_amount else f'已核验领取 {shares} 份')
                                  + f'，剩余 {count-completed} 份')
                if completed == count and not (idle_clear and idle_finished):
                    if mode == 'vine':
                        task.vine_paid_receipt = False
                    if unread_amount:
                        return f'已核验消耗 {spent} 点空闲行程（{completed}/{count} 份），其中 {unread_claims} 笔道具数量未读清'
                    if unread_claims:
                        return (f'已核验领取 {completed}/{count}，消耗 {spent} 点空闲行程，末笔道具 {cost*1000}，'
                                f'其中 {unread_claims} 笔道具数量未读清')
                    return f'已核验领取 {completed}/{count}，消耗 {spent} 点空闲行程，末笔道具 {cost*1000}'
                if shared_end and not idle_clear:
                    # 停在刚核验过的到账页，退回大世界时点「退出」。
                    if mode == 'vine':
                        task.vine_paid_receipt = False
                    return f'已核验领取 {claimed()}，消耗 {spent} 点空闲行程；{shared_end}，不再开下一局'
                # 领取按钮原位可能已变成重新挑战。只使用到账后新识别的页面。
                previous = None
                changed = monotonic()
                continue
            if old_loss:
                route = free_retry(state, 0, 1)
                if not route:
                    return '结算按钮未确认'
                label, point = route
            elif count:
                if mode == 'vine' and task.vine_paid_receipt:
                    if now-changed > 8:
                        return '已核验红藤领奖，但未确认胜利退出按钮，未重复领奖'
                    task.sleep(.15)
                    continue
                if mode == 'coffee' and state.get('layout') != 'paid':
                    return '未确认咖啡到账后的结算页，停止续局'
                if idle_clear and idle_finished:
                    point, label = state.get('exit'), '退出'
                    if not point or not (616 <= point[0] <= 795 and 945 <= point[1] <= 1040):
                        if now-changed > 5:
                            return (f'已核验领取 {completed}/{count}，消耗 {spent} 点空闲行程；'
                                    '未确认退出按钮，停止')
                        task.sleep(.12)
                        continue
                else:
                    point = state.get('again')
                    label = '重新挑战'
                    if not point or not (1150 <= point[0] <= 1260 and 955 <= point[1] <= 1020):
                        if buttons:
                            wait_retry()
                            continue
                        if now-changed > 5:
                            return f'已核验领取 {claimed()}，未确认重新挑战，停止'
                        task.sleep(.12)
                        continue
            elif mode == 'vine' and state.get('won') is False:
                route = free_retry(state, losses, loss_limit)
                if not route:
                    return f'竞秘失败，已重挑战 {losses} 次，未领奖；已达上限或未确认免费重挑战'
                loss_retry = True
                label, point = route
            else:
                if mode == 'coffee':
                    route = (continuation(state, False, repeats, marked_last)
                             if marked_last and state.get('layout') == 'three' else None)
                else:
                    route = result_route(state, mode, hit, advance, repeats, marked_last)
                if not route:
                    return '到达结算页，未领取。本轮核验消耗 0 点空闲行程'
                label, point = route
        if page in ('hand','beans','extras','brew','foam','round','round_win','shop'):
            played = True
        signature = (page, label, point, state.get('cards'), state.get('selected'),
                     state.get('plays'), state.get('discards'))
        if mode == 'vine':
            signature += (state.get('scores'), state.get('choice'), state.get('action'), state.get('won'))
        if point:
            # 按钮在悬停时可能偏移几像素。同一操作须等内容更新，不能靠坐标变化重发。
            identity = signature[:2] + signature[3:]
            same = identity == last_click
            # 仅在原页原目标仍清晰可见时重试。牌序、已选、弃牌和出牌次数均在签名中。
            card = (mode == 'vine' and page == 'hand' and point[1] in (780, 965)
                    and len(state.get('cards', ())) in vine_rules.LIVE_HAND_COUNTS and state.get('selected') is not None)
            # 回合胜利点空白后仍停在同页：按原重试次数和间隔，经发送前复核后有限重试。
            # 咖啡「开始制作」不花任何东西，列表还开着就是没点上，同样补点。
            safe_retry = (card or (mode == 'vine' and page in ('challenge','loss_summary','win_summary','round_win'))
                          or (mode == 'coffee' and page == 'list'))
            retry = (safe_retry and same and signature == previous
                     and retried < retry_limit and now-changed >= retry_delay)
            # 单张已按预期抬起/落下，当前帧和下次悬停帧即可构成双帧核验。
            # 首张、补牌、未生效重试、出牌和弃牌继续走完整稳定检查。
            following = (card and not same and not pending_hand and not read_pass
                         and hasattr(player, 'selection_confirmed') and player.selection_confirmed(state))
            if (signature != previous and not following) or (same and not retry):
                if same and now-changed > 7:
                    if mode == 'vine' and page == 'round_win':
                        return f'「{label}」后界面未变化（已点但未换页，重试 {retried} 次），已停止'
                    return f'「{label}」后界面未变化，已停止'
                previous = signature
                if mode == 'vine' and page == 'challenge' and not same:
                    # 开场时文字先到位，右侧卡片仍在入场。等动画后再取一帧复核。
                    task.sleep(1.45)
                elif page in ('loss_summary','win_summary') and not same:
                    task.sleep(1.1)
                elif card and (pending_hand or fresh_hand) and not same:
                    # Player 已核实两帧新手牌及次数；补牌末尾还要等控件稳定。
                    task.sleep(.25)
                else:
                    task.sleep(.35 if mode == 'vine' and page == 'stage' else .06)
                continue
            if retry and card and point[1] == 965:
                # 避开卡片底边，仍限定在同一张未选牌的可见区域。
                point = (point[0], 938)
            if page != 'result' and not point_allowed(mode, page, point):
                return '操作目标超出已确认区域'
            if (mode == 'vine' and page == 'shop' and not shop_checked
                    and task.config.get('使用秘密线索升级牌型') is True):
                from src.daily_flow.modules.vine_shop import VineShopUncertain, handle_shop

                def shop_frame():
                    before = reconnect.recoveries()
                    sample = read_frame()
                    if before != reconnect.recoveries() or wait_reconnect(sample):
                        # 重连打断了本笔核验，不能把前后两张相同画面当成没点上。
                        return None, None
                    return sample, matcher(sample)

                def shop_verified():
                    player.shop_verified()
                    progressed()

                shop_checked = True
                if vine_archive_failed or vine_shop_journal.has_pending():
                    task.info_set('红藤商店', f'有旧局内购买未核清，本局不自动补买，继续牌局（{vine_shop_hold}）')
                    updated = {}
                else:
                    try:
                        updated = handle_shop(task, native, lease, vine_shop_journal, shop_frame, guard,
                                              strategy=player.strategy, levels=player.levels, on_verified=shop_verified)
                    except VineStop as stop:
                        stop.unsettled = vine_shop_journal.has_pending()
                        raise
                    except VineShopUncertain as error:
                        if isinstance(error.__cause__, reconnect.NetworkTimeout):
                            raise error.__cause__
                        if (INTERRUPTIONS.hard_stop is not None
                                or not vine_shop_journal.has_pending() or journal.has_pending()):
                            raise
                        task.info_set('红藤商店', '本笔购买结果未确认，跳过购物，不影响其他任务')
                        updated = {}
                if updated:
                    task.info_set('本局升级', str(updated))
                previous = None
                changed = monotonic()
                continue
            # 结算仅接受已定位的无消耗控件。复查当前文字，以免动画将按钮换成领奖。
            if page == 'result':
                x,y = point
                if not (110 < x < 1810 and 80 < y < 1030):
                    return '结算位置不明确'
                if label == '重新挑战' and not (955 <= y <= 1020 and (900 <= x <= 1020 or 1150 <= x <= 1260)):
                    return '重试按钮超出已验证区域'
                labels = task.ocr(frame=frame[:, :, :3], x=(x-110)/1920, y=(y-34)/1080,
                                  to_x=(x+110)/1920, to_y=(y+34)/1080, threshold=.86)
                if [b.name.strip() for b in labels] != [label]:
                    if wait_reconnect(frame):
                        continue
                    if buttons:
                        wait_retry()
                        continue
                    return '结算按钮未确认'
                if label == '下一关':
                    if not (500 <= x <= 1420 and 946 <= y <= 1020):
                        return '下一关按钮超出结算底栏'
                    nearby = task.ocr(frame=frame[:, :, :3], x=(x-183)/1920, y=(y-108)/1080,
                                      to_x=(x+183)/1920, to_y=(y+44)/1080, threshold=.65)
                    if [b.name.strip() for b in nearby] != [label]:
                        if wait_reconnect(frame):
                            continue
                        return '下一关附近有其他提示，未点击'
            journal.assert_clear()
            try:
                guard()
                if card and pending_hand is None and hasattr(player, 'before_card'):
                    def read_hand():
                        fresh = recheck()
                        current = read_state(fresh, matcher(fresh))
                        if current == state and player.skipped_rounds == rounds_seen:
                            return fresh

                    if player.before_card(task, native, frame, guard, read_hand):
                        previous = None
                        continue
                if mode == 'coffee' and page in (
                        'result', 'campaign_exit', 'select', 'beans', 'extras', 'idle_leave', 'idle_confirm'):
                    def coffee_guard():
                        guard()
                        if getattr(native, 'point', None) is None:
                            return
                        fresh = recheck()
                        current = read_state(fresh, matcher(fresh))
                        guard()
                        if page == 'campaign_exit':
                            pt = current.get('click')
                            if (current.get('page') != 'campaign_exit'
                                    or current.get('label') != state.get('label')
                                    or current.get('won') != state.get('won')
                                    or not pt or abs(pt[0]-point[0]) > 8 or abs(pt[1]-point[1]) > 8
                                    or not (520 <= pt[0] <= 795 and 945 <= pt[1] <= 1030)):
                                raise RuntimeError('咖啡结算或结束提示已变化，停止点击')
                            return
                        if current != state:
                            if page in ('beans', 'extras'):
                                if (current.get('page') in ('unknown', 'transition')
                                        or '?' in (*state['cards'], *current.get('cards', ()))):
                                    # 只是这一眼没读清：本次不点，回去重新看，连续几次都不行才停。
                                    raise _VineRecheckMiss('订单或勾选一时没读清')
                                raise RuntimeError('咖啡订单或选中状态变化，未点击')
                            raise RuntimeError('咖啡结算或结束提示已变化，停止点击')
                    native.click_client('activity_'+page, point, coffee_guard)
                elif (advancing or page in ('skip_reward', 'loss_summary', 'win_summary', 'tutorial', 'win_settle')
                      or (mode == 'vine' and page in ('hand', 'result', 'stage', 'challenge', 'round', 'round_win'))):
                    def still_on_page():
                        guard()
                        if pending_hand and page in ('hand', 'round_win', 'win_settle'):
                            # 指针移动或落位复核期间越过新手牌确认期限，也不点击。
                            stop = pending_hand.late_stop(monotonic()-changed, state)
                            if stop:
                                raise RuntimeError(stop)
                        if state.get('repeat') or getattr(player, 'repeat_skipped', False):
                            if (task.config.get('当前关为末关') is not True
                                    or type(task.config.get('末关额外次数')) is not int
                                    or task.config.get('末关额外次数') != repeat_limit):
                                raise RuntimeError('红藤通关设置已变更，已停止切关')
                        if loss_retry and task.config.get(RETRY_OPTION, 0) != loss_limit:
                            raise RuntimeError('失败重挑战次数已变更，未重开')
                        if getattr(native, 'point', None) is None:
                            return
                        # 指针落位后重读，以免切页时点到奖励或重试。
                        fresh = recheck()
                        current = read_state(fresh, matcher(fresh))
                        guard()
                        if pending_hand and page in ('round_win', 'win_settle'):
                            stop = pending_hand.late_stop(monotonic()-changed, state)
                            if stop:
                                raise RuntimeError(stop)
                        if page == 'hand':
                            # 手牌还在动时只等新画面。按钮等其他证据仍按原次数补读，已读出的变化立即停手。
                            def unread(seen):
                                if seen.get('missing'):
                                    return (card or seen['missing'] == '手牌') and player.evidence_gap(seen, state)
                                return player.incomplete_hand(seen) or player.half_seen(seen, state)
                            looked, half = 0, False
                            if unread(current):
                                gap = current.get('missing')
                                why = current.get('reason') or f'{gap}未确认'
                                task.info_set('牌局状态', f'悬停时{why}，重新核对原牌位')
                                until = monotonic() + 1.5
                                limit = min(3 if card else 1, reread_limit)
                                try:
                                    while True:
                                        # 短手牌漏读一眼后要重新凑两张新画面，和牌没停稳一样只在这 1.5 秒里等。
                                        half = half or player.half_seen(current, state)
                                        moving = (current.get('reason') == '手牌未读全' or current.get('missing') == '手牌'
                                                  or player.half_seen(current, state))
                                        if looked >= limit and not (moving and monotonic() < until):
                                            break
                                        if current.get('missing') and fresh_hand and monotonic()-changed > VINE_WAIT_SECONDS:
                                            break       # 新手牌到首次点击的期限已到，不再补读
                                        task.sleep(.06 if card else .1 if moving else .2)
                                        fresh = recheck()
                                        looked += 1
                                        # 只在原有点选补读次数内多放宽两档，额外等待和提交不比认出这手牌时更宽。
                                        player.read_pass = max(read_pass, min(looked, 2)) if card and looked <= limit else read_pass
                                        current = read_state(fresh, matcher(fresh))
                                        guard()
                                        if not unread(current):
                                            break
                                finally:
                                    player.read_pass = read_pass
                                if moving and unread(current) and monotonic() >= until:
                                    slot = current.get('unread') or '手牌未读全'
                                    raise RuntimeError(f'红藤等了 1.5 秒仍有牌没停稳，未提交（{label}：{slot}）')
                                if (gap or half) and current == state and fresh_hand and monotonic()-changed > VINE_WAIT_SECONDS:
                                    # 补读开始时未到期、恢复时已到期：期限不因补读延长。
                                    raise RuntimeError(f'红藤点击前牌桌证据不足，未点击（{label}：{gap or "手牌"}未确认，恢复时已超过点选期限）')
                            if getattr(player, 'skipped_rounds', 0) > rounds_seen:
                                # 复核时才看出已换到新回合：本次不点，回到主循环从头读新手牌。
                                raise _VineRecheckMiss('已换到新回合')
                            if current != state:
                                if player.evidence_gap(current, state):
                                    more = f'，已补读 {looked} 张新帧' if looked else ''
                                    # 停止文字按「目标：证据」归类，牌位说明里不再出现冒号。
                                    slot = (current.get('unread') or '').replace('：', '，')
                                    lack = current['missing'] + (f'（{slot}）' if slot else '')
                                    raise RuntimeError(f"红藤点击前牌桌证据不足，未点击（{label}："
                                                       f"{lack}未确认{more}）")
                                detail = (current.get('reason') or current['page'] if not current.get('missing')
                                          else '手牌、抬起的牌或剩余次数已变化')
                                if current.get('unread'):
                                    detail += f"，{current['unread']}"
                                raise RuntimeError(f'红藤牌面或选中位置变化，未提交（{label}：{detail}）')
                            return
                        if page == 'result':
                            if current != state or current.get('again') != point or label != '重新挑战':
                                raise RuntimeError('红藤结算按钮变化，未重开')
                            return
                        if page == 'round' and current.get('page') == 'hand':
                            # 复核时玩家已点掉提示、到了手牌：本次不点，回到主循环从头识别手牌。
                            raise _VineRecheckMiss('页面已换成手牌')
                        if (page in ('round', 'round_win') and not same_entry_action(state, current)
                                and current.get('page') in (page, 'unknown', 'transition')):
                            # 提示闪动或位置微移：本次不点、继续观察；确认换成其他页才按原规则停止。
                            raise _VineRecheckMiss(f"{current['gap'][1]}未确认" if current.get('gap') else '')
                        if (page in ('challenge', 'stage') and current.get('page') == 'unknown'
                                and current.get('unconfirmed') and current.get('where') == page):
                            # 入口页发送前复核遇到单帧证据暂缺（#61）：本次不点，按同一上限继续观察。
                            raise _VineRecheckMiss(f"{current['unconfirmed']}未确认")
                        if (page == 'challenge' and current.get('page') == 'challenge'
                                and (state.get('offset') or current.get('offset'))
                                and current.get('click') != point):
                            # 偏移命中只在停稳时成立：复核帧的命中点须与待点位置完全一致。
                            raise _VineRecheckMiss('按钮未确认')
                        if not same_entry_action(state, current):
                            raise RuntimeError(f'红藤点击前复核未通过：{page} → {current.get("page")}，'
                                               f'角色 {state.get("chapter")} → {current.get("chapter")}，未点击')
                        if advancing and page == 'stage' and not next_stage_ready(fresh, state.get('chapter', (1, 8))[1], allow_first=role_switched):
                            raise RuntimeError('新关卡选择已变化，未进入竞秘')
                    native.click_client('activity_'+page, point, still_on_page)
                elif mode == 'vine' and page == 'shop':
                    def shop_online():
                        guard()
                        # 离开商店原来不复核，这里也只看是不是断线，别的不管。
                        if getattr(native, 'point', None) is not None and wait_reconnect(recheck()):
                            raise Reconnected
                    native.click_client('activity_'+page, point, shop_online)
                else:
                    native.click_client('activity_'+page, point, guard)
            except WindowTemporarilyBlocked as blocked:
                blocked_at = monotonic()
                previous = result_before = None
                try:
                    window_retry.pause(blocked)
                except RetryExhausted as error:
                    return str(error)
                changed, last_seen = resume_wait(blocked_at)
                continue
            except Reconnected:
                continue
            except _VineRecheckMiss as miss:
                recheck_misses += 1
                previous = None
                what = str(miss) or '继续提示未确认'
                if recheck_misses >= VINE_RECHECK_MISSES:
                    return f'「{label}」{what}（发送前复核 {recheck_misses} 次未通过），未点击，停止操作'
                task.info_set('牌局状态' if mode == 'vine' else '咖啡订单复核',
                              f'{what}，发送前复核 {recheck_misses} 次未通过，本次不点击')
                task.sleep(.06)
                continue
            window_retry.clear()
            recheck_misses = 0
            entry_misses = 0
            if mode == 'coffee' and hasattr(player, 'after_click'):
                player.after_click(state, task)
            read_pass = 0
            retried = retried+1 if retry else 0
            if retry:
                task.info_set('本次重试', f'{label} · {retried}/{retry_limit}')
                if mode == 'vine' and page == 'round_win':
                    task.info_set('牌局状态', f'已点但未换页，复核后重试 {retried}/{retry_limit}')
            if mode == 'vine':
                if (page, label) == ('stage', '结算'):
                    settlement_sent = True
                # 新局证据（#147），两项都要：
                # 1. 本次运行点了只在没有进行中牌局时出现的开局按钮：关卡页「开始竞秘」（无继续、进度、
                #    结算标志），或结算页「重新挑战」（上一局已结算，免费、付费领奖后、末关重复都算）。
                # 2. 点击之后又从两张独立新帧读到完整手牌（FrameGate 拒绝重复帧），见上方计数。
                # 重启、跨回合、返回列表、角色相同或切换、余额变化、首回合手牌都不单独作数；
                # 之后看到续局入口就作废第 1 项，见循环开头。
                # 玩家手动开局后接手没有第 1 项，按同一局保护。
                if (page, label) in VINE_NEW_GAME_CLICKS:
                    # 此刻的记录必属更早的牌局；留档时只认这一份内容。没有旧记录就没有要留档的。
                    read_id = getattr(vine_shop_journal, 'vine_shop_record_id', None)
                    vine_old_record = read_id() if callable(read_id) else None
                    vine_new_game_started = vine_old_record is not None
                    vine_new_hand_reads = 0
                    vine_archive_failed = False
                    vine_shop_hold = '新局尚未确认' if vine_new_game_started else VINE_THIS_GAME
                if hasattr(player, 'after_click'):
                    player.after_click(state)
                if page in ('win_settle', 'win_summary', 'skip_reward', 'exit_win'):
                    losses = 0
                if page == 'skip_reward':
                    if state.get('repeat'):
                        player.repeat_skipped = True
                    else:
                        advancing = 'skipped'
                    task.info_set('红藤结算', f"{state.get('preview') or '奖励预览'}，领取次数为 0，已点跳过，未领取")
                elif page == 'exit_win':
                    advancing = 'exited'
                    # 新牌局使用新策略，但角色身份来自刚刚确认过的同一次挑战。
                    completed_chapter = getattr(player, 'chapter', None)
                    player = player_cls()
                    player.chapter = completed_chapter
                    task.vine_hand_count = None
                    played = shop_checked = False
                    reward_checked = False
                    result_before = None
                elif ended:
                    stay_here()
                elif advancing and page == 'challenge':
                    advancing = 'select'
                elif advancing and page == 'stage':
                    advancing = None
                    role_switched = False
                    task.vine_paid_receipt = False
                    task.info_set('通关进度', '已点击下一关的「开始竞秘」')
                fresh_hand = False
                if page != 'hand' or point[1] == 692:
                    # 提交后由 pending_hand 保护；离开牌桌（回合、商店、结算）后次数可合法变化。
                    hand_counts = own_raised = None
                elif own_raised is not None:
                    from src.daily_flow.modules.vine_recog import card_center_x
                    slot = next((i for i in range(len(state.get('cards', ())))
                                 if card_center_x(len(state['cards']), i) == point[0]), None)
                    if point[1] == 780:
                        own_raised.discard(slot)
                    else:
                        own_raised.add(slot)
                if page == 'hand' and point[1] == 692:
                    pending_hand = HandWait(state, player, reread_limit)
                elif card or page in ('round', 'round_win', 'loss_summary', 'win_settle', 'win_summary',
                                     'skip_reward', 'exit_win', 'shop', 'result'):
                    pending_hand = None
            task.info_set('当前操作', label)
            loader = Loading(task) if page in ('result', 'campaign_exit', 'idle_confirm', 'exit_win') else None
            if mode == 'vine' and page == 'round':
                round_started(identity)
            else:
                last_click, changed = identity, monotonic()
            previous = None
            if page == 'result':
                if idle_clear and idle_finished:
                    end = coffee_idle.finish(task, native, journal, route_frame, matcher, guard)
                    more = f'{shared_end}，不再开下一局；' if shared_end else ''
                    return (f'已核验领取 {completed}/{count}，消耗 {spent} 点空闲行程；{more}'
                            f'剩余 {idle_after_energy}，{end}')
                if mode == 'vine':
                    task.vine_hand_count = None
                    task.vine_paid_receipt = False
                if loss_retry:
                    losses += 1
                    task.info_set('失败重挑战', f'{losses}/{loss_limit}')
                elif not count and not old_loss:
                    if label == '重新挑战':
                        repeats -= 1
                    else:
                        marked_last = False
                same_role = getattr(player, 'chapter', None)
                player = player_cls()
                if same_role:
                    player.chapter = same_role      # 重新挑战还是同一位角色，打赢后才认得出下一关
                shop_checked = False
                played = False
                entered_coffee = False
                reward_checked = False
                result_before = None
                if count:
                    task.info_set('剩余领取次数', count-completed)
                else:
                    task.info_set('剩余重复次数', repeats)
            if mode == 'vine' and page in VINE_PARK_AFTER and hasattr(native, 'center_cursor'):
                park_cursor(VINE_PARK_DELAY)
                task.sleep(.25)
            else:
                if mode == 'vine':
                    cursor_park_pending = False
                task.sleep(.12 if card else .30 if mode=='vine' else .14)
        elif 'keys' in state:
            if (mode, page) == ('coffee', 'enter'):
                if entered_coffee or state['keys'] != ('f',) or state['seconds'] != .06:
                    return '咖啡机入口未变化，已停止'
                entered_coffee = True
            elif (mode, page) in {('coffee', 'brew'), ('coffee', 'foam')} or (
                    mode, page, state.get('next_key')) == ('coffee', 'beans', True) or (
                    mode, page, state.get('next_key')) == ('coffee', 'extras', True):
                if state['keys'] != ('space',):
                    return '咖啡按键与制作阶段不匹配'
            else:
                return '按键与活动不匹配'
            journal.assert_clear()
            try:
                if page == 'brew' and state.get('target_y'):
                    from src.daily_flow.modules.coffee import heat_release
                    def release():
                        live = normalize_frame(native.capture.get_frame_for_probe(.04))
                        if is_reconnecting(live, task):
                            player.heated = False  # 松开后重新看槽和按钮，空槽才允许再次控火
                            return True
                        return heat_release(live, state['target_y']) is not False
                    native.activity_keys(('space',), 1.1, lambda: guard(holding=True), release_when=release)
                else:
                    native.activity_keys(state['keys'], state['seconds'], lambda: guard(holding=True))
            except WindowTemporarilyBlocked as blocked:
                if mode == 'coffee':
                    if page == 'enter':
                        entered_coffee = False
                    player.heated = False
                    player.foam_armed = True
                previous = result_before = None
                try:
                    window_retry.pause(blocked)
                except RetryExhausted as error:
                    return str(error)
                changed = last_seen = monotonic()
                continue
            window_retry.clear()
            last_click = previous = None
            changed = now
        else:
            previous = None
            if now-changed > (90 if page == 'loading' else 25):
                if mode == 'coffee':
                    stage = {'beans': '咖啡豆与杯型', 'extras': '配料', 'brew': '火候',
                             'foam': '奶泡', 'result': '结算', 'loading': '载入制作画面'}.get(page, page)
                    return f'咖啡工坊：等待「{stage}」状态变化超时'
                return '等待活动状态变化超时'
            task.sleep(.035 if page in ('brew','foam') else .10)
