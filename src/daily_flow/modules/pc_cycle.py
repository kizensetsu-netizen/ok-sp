"""国服 PC 路径。取帧、双帧确认、动作前复读和提交都由 RewardModule 提供。"""
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.daily_plan import plan_roam
from src.daily_flow.modules.reward_types import (
    HOME, MENU, SIGN, EVENTS, MAIL, ROAM, OVERLAY, CLOSE, ESC, ENTRY, TODO_TRAINING,
    TRACK, TASKS, READY, DONE, FlowError, PRESEND_REJECTED, UnstableEvidence,
)
from src.daily_flow.window_retry import INTERRUPTIONS
from src.daily_flow.modules.detective_reader import verified as pass_verified, weekly_refused
from src.daily_flow.modules.pass_xp import WEEKLY_FULL, WEEKLY_LIMIT
from src.daily_flow.modules import roam_paging
from src.daily_flow.modules.roam_reader import Arrival, ReceiptWatch, recheck_reason, receipt_same
from src.daily_flow.modules.signin_reader import readable, recheck, template_loaded, unread_note


_RETREAT = {
    'signin': {SIGN: {EVENTS, MENU, HOME}, EVENTS: {MENU, HOME}},
    'mail': {MAIL: {MENU, HOME}},
    'roam': {ROAM: {MENU, HOME}, TODO_TRAINING: {MENU, HOME}},
    'detective': {TRACK: {MENU, HOME}, TASKS: {MENU, HOME}},
}


# #103：只有邮件页在首次 Esc 后可有限补按。按模式启用，其他模块照旧只按一次。
_ESC_RETRY = {'mail': MAIL}
# 切页留出的读取数、补按上限；补按后须守住的读取数（迟到的按键在此期间落地）与末尾连续不变的帧数；
# 全部等待共用的读取数，足够 3 次补按各自守满。
_ESC_SETTLE, _ESC_RETRIES, _ESC_HOLD, _ESC_QUIET, _ESC_TOTAL = 16, 3, 32, 4, 96


def leave_with_retry(before, destinations, stable, send, gateway, module=None):
    """发一次 Esc 并等待切页。先留出 _ESC_SETTLE 次读取的切页时间；之后只有两张独立新帧
    与发送前确认的页面完全相同、无待核验记录、未失焦或接管、剩余读取足以核验时才补按，
    补按仍经网关发送前复读。补按过就守住 _ESC_HOLD 次读取，按最后连续不变的页面报告，
    不把迟到的按键留给下一项。未知页、弹层或页面状态变化只等待，用完共用次数即停止。"""
    used = 0

    def counted(predicate):
        def check_view(view):
            nonlocal used
            used += 1
            return predicate(view)
        return check_view

    def one():
        return _read_one(stable, counted)

    def hold(view, last):
        # 补按后：读到最后一次补按之后 _ESC_HOLD 次，且末尾 _ESC_QUIET 帧完全相同才报告该页。
        # used 只随成功读取增加（每次后等待一次读取间隔），截图失败在此直接抛出、不计入守候。
        streak, empty = 2, 0
        while used < last + _ESC_HOLD or streak < _ESC_QUIET:
            if used >= _ESC_TOTAL or empty >= _ESC_TOTAL:
                raise UnstableEvidence('补按 Esc 后页面未稳定')
            frame = one()
            if frame is None:
                empty += 1
                streak = 0  # 没有画面证据，连续计数作废
                continue
            view, streak = (view, streak + 1) if frame == view else (frame, 1)
        if not arrived(view):
            raise UnstableEvidence('补按 Esc 后页面未稳定')
        if module is not None:
            module._esc_unsettled = None
        return view

    arrived = lambda v: v.page in destinations
    send(before, ESC)
    pressed = last = 0
    try:
        for retry in range(_ESC_RETRIES + 1):
            if retry < _ESC_RETRIES:
                try:
                    current = stable(counted(arrived), budget=min(_ESC_SETTLE, _ESC_TOTAL - used))
                except UnstableEvidence:
                    current = stable(counted(lambda v: arrived(v) or v == before), budget=_ESC_TOTAL - used)
            else:
                current = stable(counted(arrived), budget=_ESC_TOTAL - used)
            if arrived(current):
                return (hold(current, last) if pressed else current), pressed
            if _ESC_TOTAL - used - 1 < _ESC_HOLD:
                # 剩余读取不足以核验补按：不补按，只用剩余次数等待回执。
                return (hold(stable(counted(arrived), budget=_ESC_TOTAL - used), last) if pressed
                        else stable(counted(arrived), budget=_ESC_TOTAL - used)), pressed
            if gateway.journal.has_pending():
                raise FlowError('存在待核验记录，未补按 Esc')
            if INTERRUPTIONS.blocked is not None or INTERRUPTIONS.hard_stop is not None:
                raise FlowError('窗口失焦或用户接管，未补按 Esc 返回')
            used += 1  # 网关发送前复读也占用共用次数
            previous = getattr(module, '_esc_unsettled', None)
            if module is not None:
                # 发送前就记下：驱动可能在按下已到达游戏后才出错（如松开失败）。此后任何失败
                # 都交给 recover_pc 先守候再报告；只有确认未发送的复读拒绝才撤回（#113 跟进）。
                module._esc_unsettled = gateway
            try:
                send(current, ESC)
                pressed, last = pressed + 1, used
            except RuntimeError as error:
                # 复读帧已不是原页：本次未发送，只继续等待回执，不改目标。
                if type(error) is not RuntimeError or str(error) != PRESEND_REJECTED:
                    raise
                if module is not None:
                    module._esc_unsettled = gateway if pressed else previous
    except UnstableEvidence as error:
        raise UnstableEvidence(f'Esc 后未确认离开原页（已补按 {pressed} 次）') from error


# NativeReader 与 FrameGate 在截图暂未取得独立新帧或窗口绑定核对不过时的原文。只按原文精确识别，
# 恢复守候中遇到时当作没有画面证据继续守候；其他异常（总超时、F10、接管、失焦等）立即抛出。
_CAPTURE_RETRYABLE = frozenset({
    '无独立新帧证据', '窗口绑定或画面尺寸变化', '未取得画面，停止输入。', '重复画面对象，停止读取。',
    '重复或过期画面，停止读取。', '画面缺少有效捕获时间，停止读取。'})


def _read_one(stable, wrap=lambda predicate: predicate):
    """只读一张独立新帧，不作判定；没有取得画面时返回 None。"""
    frames = []
    try:
        stable(wrap(lambda v: frames.append(v)), budget=1)
    except UnstableEvidence:
        pass
    return frames[0] if frames else None


def _recover_after_retry(stable):
    """补按过而守候未完成（异常、截图暂时失败或次数用完）：不按键，先成功读满 _ESC_HOLD 张新帧、
    且末尾 _ESC_QUIET 帧完全相同，才按该页报告；守不住即不确认。

    守候按成功读取计：每次成功读取后 stable 才等待一次读取间隔，快速失败的截图不耗时，
    不计入守候（#122），只打断连续计数。成功读取与失败各有上限，用完即不确认。"""
    view, streak, count = None, 0, 0
    for _ in range(2 * (_ESC_HOLD + 4 * _ESC_QUIET)):
        if count >= _ESC_HOLD + 4 * _ESC_QUIET:
            break
        try:
            frame = _read_one(stable)
        except RuntimeError as error:
            if type(error) is not RuntimeError or str(error) not in _CAPTURE_RETRYABLE:
                raise
            frame = None
        if frame is None:
            view, streak = None, 0
            continue
        count += 1
        view, streak = (view, streak + 1) if frame == view else (frame, 1)
        if count >= _ESC_HOLD and streak >= _ESC_QUIET:
            return view.page == HOME
    return False


def recover_pc(module, stable, send, already_exited):
    """普通失败只走已知的退出路线；未知页、结算弹窗与战斗不在允许集合。"""
    if getattr(module, '_esc_unsettled', None) is not None:
        # 守候完成（确认或守不住）才清除；读取中途抛出时保留，同一轮恢复后接着做时仍须守候。
        returned = _recover_after_retry(stable)
        module._esc_unsettled = None
        return returned
    if getattr(module, '_roam_paged', False) and (
            INTERRUPTIONS.blocked is not None or INTERRUPTIONS.hard_stop is not None):
        return False  # 漫游翻页后失焦或被接管：不按 Esc（#169，仅启用翻页时出现）。
    routes = {**_RETREAT.get(module.mode, {}), MENU: {HOME}}
    current = stable(lambda v: v.page in routes or v.page == HOME, budget=8)
    if current.page == MENU:
        return False  # 已在菜单，外层直接检查下一项入口，不白按 Esc。
    seen = set(already_exited)
    while current.page != HOME and current.page in routes and current.page not in seen:
        if current.target(ESC) is None:
            return False
        seen.add(current.page)
        destinations = routes[current.page]
        send(current, ESC)
        current = stable(lambda v: v.page in destinations, budget=18)
    return current.page == HOME


def _turn_roam_page(module, current, paging, claims, task, stable, send):
    """翻一次漫游列表并等新页停稳。返回 (最新页, 能否重新规划)；不能翻页时原样返回。翻页不作到账证据。"""
    def settle():
        last, streak = None, 0

        def settled(view):
            nonlocal last, streak
            last, streak = view, streak + 1 if roam_paging.same_list(view, last) else 1
            return view.page == ROAM and streak >= roam_paging.SETTLE_FRAMES - 1  # stable 再要求一帧相同
        return stable(settled, budget=roam_paging.SETTLE_BUDGET, equal=roam_paging.same_list)

    if not paging.ready(current, claims):
        return current, False
    if not paging.settled:
        # 画面相等不含行文字，翻页前先等可见行停稳。等不到只是不翻页，不影响已核验的领取。
        try:
            fresh = settle()
        except UnstableEvidence:
            return current, paging.stop('可见任务行的读数不稳定')
        paging.settled = True
        if fresh != current:
            return fresh, True
        current = fresh
    key = paging.step(current, claims)
    if key is None:
        return current, False
    module._roam_paged = True
    send(current, key)
    task.sleep(roam_paging.SETTLE_SECONDS)
    try:
        after = settle()
    except UnstableEvidence as error:
        raise FlowError(f'翻页后页面未稳定，{roam_paging.UNCONFIRMED}') from error
    # 没有证明列表移动时，新页上的行不能用；礼盒在列表外，仍按原规则处理。
    return after, paging.landed(current, after) or not after.payload[1]


def run_pc(module, current, task, gateway, counts, stable, send, check, *, keep_menu=False):
    notes = []
    partial = False
    if module.mode in _ESC_RETRY and getattr(module, '_esc_unsettled', None) is not gateway:
        # 只清除其他轮遗留的标记；同一轮（同一网关）被打断后接着做时保留，恢复仍须守候。
        module._esc_unsettled = None

    def goto(view, key, pages):
        send(view, key)
        return stable(lambda v: v.page in pages, budget=52)

    def move(view, key, arrived):
        # 声望和成就的翻页、选级也留记录，切页确认不计作领取。
        receipt = send(view, key, claim=True)
        after = stable(arrived, budget=52)
        check()
        gateway.journal.confirm(receipt.token, '连续新画面确认已切页')
        return after

    def claim(view, key, confirmed, *, overlay=True, watch=None, require_overlay=False):
        receipt = send(view, key, claim=True)
        if not receipt.dispatched or not receipt.token:
            raise FlowError('领取记录缺失')
        def is_result(v):
            return ((overlay and v.page == OVERLAY and v.target(CLOSE) is not None)
                    or (key == 'pass_tasks_claim' and weekly_refused(view, v))
                    or (not require_overlay and confirmed(v)))
        wait_result, wait_confirmed = is_result, confirmed
        equal, last_pair = None, []
        if watch is not None:
            # 漫游回执：下一目标位置微动不影响上一笔到账判断（#106）。记下最后一对是否完全相同。
            def equal(a, b):
                same = receipt_same(a, b)
                if same:
                    last_pair[:] = [a == b]
                return same
            # 只旁听每帧的证据分类，判定仍由 confirmed 与连续两帧一致决定（#89）。
            def observed(predicate):
                def check_view(v):
                    watch.see(v)
                    return predicate(v)
                return check_view
            wait_result, wait_confirmed = observed(is_result), observed(confirmed)
        try:
            result = (stable(wait_result, budget=230 if key == 'calendar_claim' else 44) if equal is None
                      else stable(wait_result, budget=44, equal=equal))
            if result.page == OVERLAY:
                send(result, CLOSE, continuation=receipt.token)
                if watch is not None:
                    watch.closed()
                result = (stable(wait_confirmed, budget=44) if equal is None
                          else stable(wait_confirmed, budget=44, equal=equal))
        except UnstableEvidence as error:
            # 待核验记录原样保留；只把笼统的未确认换成具体原因，不重试、不换目标。
            if require_overlay:
                raise FlowError('未确认奖励弹窗或领取后的页面') from error
            if watch is None:
                raise
            reason = watch.reason()
            task.info_set('漫游复核', reason)
            raise FlowError(reason) from error
        check()
        if key == 'pass_tasks_claim' and weekly_refused(view, result):
            gateway.journal.confirm(receipt.token, '游戏提示已达上限，连续新帧数字未变')
            return result
        gateway.journal.confirm(receipt.token, '提交前后状态变化，连续新帧确认')
        counts.verified += 1
        task.info_set('已核验领取', counts.verified)
        if equal is not None and last_pair == [False]:
            # 到账按微动容忍确认；下一次点击不沿用这两帧的点位，须从新画面取得两帧完全一致、
            # 且仍符合本笔到账条件的读数，再据此规划下一项。
            seen = []
            def recheck(v):
                seen.append(v)
                return confirmed(v)
            try:
                result = stable(recheck, budget=44)
            except UnstableEvidence as error:
                reason = recheck_reason(watch.before, seen)
                raise FlowError(f'上一笔领取已核验；{reason}，未继续点击') from error
        return result

    opened_here = False  # 只有从主菜单直接打开的漫游页才当作从列表顶部看起（#169）
    if module.collect:
        current, note, partial = module.collect(current, counts, goto, move, claim)
        notes.append(note)
    elif current.page in module.resume_pages:
        notes.append('从已确认的当前页面接手')
    else:
        menu = current if current.page == MENU else goto(current, ESC, {MENU})
        entry = ENTRY[module.mode]
        if not menu.target(entry):
            partial = True
            notes.append('菜单入口未匹配，未点击')
            current = menu
        else:
            pages = {'signin': {SIGN, EVENTS}, 'mail': {MAIL}, 'roam': {ROAM, TODO_TRAINING}, 'detective': {TRACK, TASKS}}
            current = goto(menu, entry, pages[module.mode])
            opened_here = current.page == ROAM  # 落在历练页再切页签时，列表可能停在原位置，不算
    if current.page == TODO_TRAINING:
        current = goto(current, 'roam_tab', {ROAM})
        notes.append('从历练切回城中漫游')
    if current.page in (SIGN, EVENTS):
        # 活动可能停在任一页。先处理当前活动，核验后只切换一次，不循环切页。
        if current.page == EVENTS and current.payload == ('other',):
            current = goto(current, 'sign_entry', {SIGN})
        notes.append('活动页已打开')
        for index in range(2):
            # #93：卡片未读全或下一入口未出现时只读复核，每页最多 3 次，不发送输入。
            key = 'calendar_entry' if current.page == SIGN else 'sign_entry'
            loaded = index == 0 and template_loaded(task, key)
            # 先只等卡片读全并处理可领奖励；入口只用其后剩余的复核次数。
            current, used, seen = recheck(current, readable, stable, task.sleep)
            late = seen[0].target(key) is None
            entry_rechecks = sum(v.target(key) is None for v in seen[:-1]) if loaded else 0
            if current.page == SIGN:
                decision = module.decision(current)
                if decision == 'claim':
                    before = current
                    current = claim(current, 'signin_claim', lambda v: module.verified(before, v))
                    notes.append('开幕签到已领取')
                elif decision == 'skip':
                    notes.append('开幕签到无待领')
                elif readable(current):
                    partial = True
                    notes.append('未确认当日格')
                else:
                    partial = True
                    notes.append(unread_note('开幕签到', used))
                    if index == 0:
                        # 卡片可能仍在加载：不在加载中切页，十四日推演本轮不检查。
                        notes.append('十四日推演未检查（开幕签到卡片未读全，未切页）')
                        break
                key, destination, title = 'calendar_entry', EVENTS, '十四日推演'
            else:
                if current.target('calendar_claim'):
                    expected = tuple(DONE if value == READY else value for value in current.payload)
                    current = claim(current, 'calendar_claim', lambda v: v.page == EVENTS and v.payload == expected)
                    notes.append('十四日推演已领取')
                elif len(current.payload) == 7 and DONE in current.payload:
                    notes.append('十四日推演当前页无待领')
                elif readable(current):
                    partial = True
                    notes.append('十四日推演未确认')
                else:
                    partial = True
                    notes.append(unread_note('十四日推演', used))
                key, destination, title = 'sign_entry', SIGN, '开幕签到'
            if index == 1:
                break
            if not loaded:
                partial = True
                notes.append(f'{title}入口模板未加载，未点击')
                break
            late |= current.target(key) is None
            # 领取后的新画面可能暂未显示入口：只用本页剩余次数重读，不补发领取。
            current, used, more = recheck(current, lambda v: v.target(key) is not None, stable, task.sleep, used)
            entry_rechecks += sum(v.target(key) is None for v in more[:-1])
            if not current.target(key):
                partial = True
                counted = (f'入口复核{entry_rechecks}次' if entry_rechecks else '本页复核次数已用完，入口未复核')
                notes.append(f'{title}入口未匹配，未点击（{counted}；入口缺失不能证明活动已结束）')
                break
            if late:
                notes.append(f'{title}入口复核{entry_rechecks}次后出现')
            current = goto(current, key, {destination})
    elif current.page in (TRACK, TASKS):
        # 先收纪事经验，升级后重读行录。只接受相同页签的新画面回执。
        if current.page == TRACK:
            current = goto(current, 'pass_tasks_tab', {TASKS})
        for kind, label in ((TASKS, '纪事'), (TRACK, '行录')):
            if kind == TRACK:
                xp = current.payload[1:4]
                current = goto(current, 'pass_track_tab', {TRACK})
                if any(a is not None and b is not None and a != b for a,b in zip(xp,current.payload[1:4])):
                    raise FlowError('行令切页后等级或经验不一致，未提交行录领取')
            state = current.payload[0]
            if kind == TASKS and current.payload[3] == WEEKLY_LIMIT:
                notes.append(label+WEEKLY_FULL)
            elif state == 'done':
                notes.append(label+'当前无待领')
            elif state == 'ready' and current.target(kind+'_claim'):
                before = current
                current = claim(current, kind+'_claim', lambda v: pass_verified(before, v))
                if weekly_refused(before, current):
                    notes.append('纪事'+WEEKLY_FULL)
                elif kind == TASKS:
                    old_weekly, new_weekly = before.payload[3], current.payload[3]
                    notes.append(f'纪事经验 +{new_weekly-old_weekly}' if
                                 old_weekly is not None and new_weekly is not None and new_weekly > old_weekly
                                 else '纪事一键收取已核验')
                    if new_weekly == WEEKLY_LIMIT:
                        notes.append(WEEKLY_FULL)
                else:
                    notes.append('行录一键收取已核验')
            else:
                partial = True
                notes.append(label+'奖励状态未确认，未领取')
        current = goto(current, ESC, {HOME, MENU})
    elif current.page == MAIL:
        if current.payload == ('all_ready',):
            current = claim(current, 'mail_all', lambda v: v.page == MAIL and v.payload == ('all_done',))
            notes.append('领取全部已变灰')
        elif current.payload == ('all_done',):
            notes.append('领取全部未亮')
        else:
            raise FlowError('未确认邮件按钮状态')
    elif current.page == ROAM:
        submitted = set()
        order_conflict = False
        start = current.payload[0]
        attempt, limited = 0, ''
        module._roam_paged = False
        paging = roam_paging.Paging(from_top=opened_here, clock=gateway.clock) if roam_paging.SCROLL_ENABLED else None
        while True:
            total, rows, gifts, done = current.payload[:4]
            if paging is None and rows:
                order_conflict |= roam_paging.out_of_order(current)
            plan = plan_roam(total, rows, gifts, done, pending=gateway.journal.has_pending())
            progress = f'足迹 {total}，距 100 档还差 {plan.deficit}' if plan.deficit else f'足迹 {total}，已达 100 档'
            task.info_set('漫游复核', f'{progress}，可领任务 {len(rows)}，可领礼盒 {len(gifts)}，已领 {len(done)}/5')
            if plan.reason in ('blocked', 'inconsistent_snapshot'):
                raise FlowError('漫游状态冲突或存在待核验记录，已停止')
            identity = plan.next_action
            if not identity:
                if paging is None:
                    break
                current, proceed = _turn_roam_page(module, current, paging, attempt, task, stable, send)
                if proceed:
                    continue
                total, rows, gifts, done = current.payload[:4]  # 翻页途中可能变化，按最新读数说明
                progress = f'足迹 {total}，' + (f'距 100 档还差 {100-total}' if total < 100 else '已达 100 档')
                partial |= bool(rows or gifts)
                break
            if attempt == roam_paging.MAX_CLAIMS:
                partial = True
                left = ([f'{len(rows)} 项可领任务'] if rows else []) + (
                    [f'{"/".join(map(str, sorted(gifts)))} 档礼盒'] if gifts else [])
                limited = f'达到本轮领取上限，还有 {"、".join(left)}未领'
                notes.append(limited)
                break
            if rows and identity == 'row:'+rows[0][0]:
                key = 'roam_claim'
            elif not rows and gifts and identity == f'gift:{gifts[0]}':
                key = 'footprint_claim'
                target = current.target(key)
                # 只校验识别器交付的有效目标，禁止用固定坐标补出缺失目标。
                y = {100: 342, 80: 429, 60: 515, 40: 601, 20: 688}[gifts[0]]
                if not target or target.point != (328, y):
                    raise FlowError('足迹礼盒档位与目标不一致，未点击')
            else:
                raise FlowError('漫游计划与当前可见目标不一致，未点击')
            if identity in submitted:
                raise FlowError('目标已操作，本轮不再领取')
            submitted.add(identity)
            attempt += 1
            before = current
            current = claim(current, key, Arrival(before, gateway.clock), overlay=not rows,
                            watch=ReceiptWatch(before, overlay=not rows))
            if paging is not None:
                paging.claim_verified()
            # 一次点击可能领取多行或多档，所有已核验消失的目标都防重。
            remaining = dict(current.payload[1])
            submitted.update('row:'+name for name, _ in rows if name not in remaining)
            submitted.update(f'gift:{tier}' for tier in gifts if tier in current.payload[3])
            if rows and current.payload[0] == total:
                notes.append(f'五档已领，按列表变化确认 {len(rows)-len(current.payload[1])} 项任务，足迹仍为 {total}')
            extra = current.payload[0] - total - sum(v for _, v in rows)
            if rows and extra > 0:
                notes.append(f'列表下方的任务也一起领了（足迹多 {extra}）')
        ended = paging.ended if paging is not None else roam_paging.end_visible(current)
        covered = roam_paging.UNCONFIRMED if order_conflict else roam_paging.coverage(total, done, ended=ended)
        tail = '' if limited else '，' + covered  # 已知还有可领项时不谈列表覆盖
        if total < 100 and not identity:
            partial = True
            seen = '可见区域没有可领取的项目'
            if paging is not None and (paging.scrolls or paging.reason):
                seen = (f'已翻页 {paging.scrolls} 次，' if paging.scrolls else '') + (paging.reason or '查看过的区域没有可领取的项目')
            notes.append(f'还差 {100-total} 足迹，{seen}，{covered}')
            tail = ''  # 结果行只显示前 80 字，覆盖情况紧跟缺口写，不重复
        elif not identity and (rows or gifts):
            notes.append(f'{paging.reason}，新出现的可领取项目未领')
        notes.append(f'初始 {start}，{progress}，礼盒已领 {len(done)}/5{tail}')

    # 直接回到大世界时绝不继续按 Esc。只有识别到中间页才继续返回。
    for source, destinations in ((SIGN, {HOME, MENU, EVENTS}), (EVENTS, {MENU, HOME}),
                                 (MAIL, {MENU, HOME}), (ROAM, {MENU, HOME})):
        if current.page == source:
            if _ESC_RETRY.get(module.mode) != source:
                current = goto(current, ESC, destinations)
                continue
            current, pressed = leave_with_retry(current, destinations, stable, send, gateway, module)
            if pressed:
                notes.append(f'Esc 后未及时切页，补按 {pressed} 次后返回')
    # 菜单型模块可以停在主菜单交接；未完成（partial）并不等于页面不明。
    # 后续模块同样支持从主菜单进入时，不为“重开菜单”先 Esc 回大世界。
    if current.page == MENU and not keep_menu:
        current = goto(current, ESC, {HOME})
    if current.page not in (HOME, MENU):
        raise FlowError('未确认返回主界面')
    status = (ModuleStatus.PARTIAL if partial else ModuleStatus.COMPLETED
              if counts.verified else ModuleStatus.SKIPPED_NO_WORK)
    if current.page == MENU:
        notes.append('已回到主菜单，继续下一项')
    result = module.result(status, counts, current.page == HOME, '，'.join(notes))
    result.returned_menu = current.page == MENU
    return result
