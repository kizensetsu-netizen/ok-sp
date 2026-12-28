"""希尔伯特旅馆。仅操作已识别的入口、战斗、免费选卡和战斗门。"""
import re
from dataclasses import replace
from time import sleep

from src.daily_flow.reconnect import monotonic, recoveries

from src.daily_flow import battle_mode, camera_turn, player_input, turn_rate

from src.daily_flow.char_recog import CharacterRecognizer
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.loading import Loading, loading_percent
from src.daily_flow.frame_gate import FrameGate, read_frame
from src.daily_flow.modules import (
    combat,
    fight_icon,
    go_home,
    hotel_cards,
    hotel_difficulty,
    hotel_door,
    hotel_entry,
    hotel_fight,
    hotel_free,
    hotel_perks,
    hotel_reward,
    hotel_roster,
    hotel_team,
    hotel_shop,
    hotel_special,
    hotel_strategy,
    hotel_support,
)
from src.daily_flow.modules.hotel_progress import HotelProgress, HotelRound
from src.daily_flow.modules.hotel_sight import EVENT, START, DoorEyes
from src.daily_flow.modules.hotel_wait import (
    DoorWait, HAND_SECONDS, HANDS_OFF, LOAD_SECONDS, MAX_PASSES, NEXT_DOOR, PAUSE_SECONDS, PauseWait,
    TAKEN_OVER,
)
from src.daily_flow.modules.hotel_walk import ARRIVED, GATE, GONE, ChestSearch, DoorWalker, walk_through, walk_to
from src.daily_flow.ocr import keep, read_region_words as _read
from src.daily_flow.template_match import Feature, unique_hit
from src.daily_flow.window_retry import wait_until_ready

SUPPLY = '回血和买东西', 'supply'
RESUME = '关掉暂停页，接着这一局', 'esc'
LOOK_PAUSE = '按 Esc 看暂停页', 'esc'
LEAVE_PAUSE = '关掉暂停页', 'esc'
NOT_HOTEL = '现在这场战斗不在旅馆里，已停止。请回到大世界再启动。'
NO_RETURN = '未能回到原来的旅馆页面，未登记或续订。'
MAX_APPROACHES = 3  # 同一样东西最多走几趟
HOARD = '挥金如土'  # 这张礼宾卡按手里的入住招待券加伤害，有它就不花
QUIET_SECONDS = 12.  # 实测打完到出牌、两组牌之间最多隔 9 秒，再久就不会有别的页面了
KEY_WAIT = 1.5  # 选牌页按键后实测 0.5 秒内就有变化，再久就是没收到
FIGHT_WAIT = 10.  # 按过「开启战斗」后等这么久再重新找沙漏：战斗画面出来前左上角还写着要去开打，群友的电脑上最慢 4.8 秒
GROUP_WAIT = 3.  # 确认过一组以后，又停在一张都没选的同类选牌页这么久，就是在等人选
MAX_WAITED_GROUPS = 5  # 同一间房里这样再选的次数
GLOW_WAIT = .8  # 按钮已经能确认、却看不清亮的是哪张牌时，等这么久就照样确认
REGISTER_RETRY_WAIT = 6.0
REGISTER_MAX_RETRIES = 2
REGISTER_STUCK_FRAMES = 2
REGISTER_FALLBACK_POINT = (1558, 988)
PAGE_SECONDS = 1.5  # 去旅馆的路上停在别的页面这么久，就按 Esc 退一层；刚切页时字还没出来，不能马上退
MAX_PAGES = 8  # 最多退几层
MARK_SECONDS = 2.  # 进门后房号先出来，录像里过了 0.75 秒才显示门标和餐桌上的字；多留些余量，最多等这么久
HAND_NOTE = ('请手动走进下一扇门', '进门后松手就接着打（最多等 3 分钟）')
GO_ON_NOTE = '自动接着打了，键盘鼠标先别动'
CORNER_TURNS = 12, -24, 24, -24
# 鼠标键、Shift Ctrl Alt Esc Win、空格、123、WASD、EFQ
PLAYER_KEYS = 1, 2, 4, 16, 17, 18, 27, 32, 49, 50, 51, 65, 68, 69, 70, 81, 83, 87, 91, 92
# 连着弹出几页也逐页处理；它们不算在去旅馆的路上走了一步
POPUPS = frozenset(page[0] for page in (hotel_special.BONUS_CONTINUE, hotel_special.BLANK_CONTINUE,
                                        hotel_special.CATALYST_REFORGE))
_BOSS_TITLE = re.compile(r'击败[\u4e00-\u9fffA-Za-z0-9·・\-]{2,16}')


class _ChangedBeforeClick(Exception):
    """鼠标移到目标后画面改变，尚未点击。"""


_ENTRY_JITTER_LABELS = frozenset({'打开待办事项', '切换希尔伯特旅馆页签', '点击希尔伯特旅馆卡片'})
_ENTRY_STAGE = {
    '打开主菜单': 1,
    '打开待办事项': 2,
    '切换希尔伯特旅馆页签': 3,
    '点击希尔伯特旅馆卡片': 4,
    '进入希尔伯特旅馆': 5,
    **dict.fromkeys(hotel_entry.OPEN_LEVEL, 6),
}


def _entry_stage_for(label):
    if label in _ENTRY_STAGE:
        return _ENTRY_STAGE[label]
    if label.startswith(('选择难度', '登记入住难度', hotel_entry.NO_TEAM)):
        return 7
    return None


def _same_step(old, new):
    if not old or old[:2] != new[:2]:
        return False
    if old[3:] != new[3:]:
        return False
    return _same_target(old[2], new[2])


def _same_target(a, b):
    """同一个操作。待办事项入口和事件选项按认出的文字定位，每次会差几个像素，最终使用最新帧坐标。
    退出战斗的确认键也会差几个像素，光标已停在上面，照原位置点。"""
    if a == b:
        return True
    return bool(a and b and a[0] == b[0]
                and (a[0] in _ENTRY_JITTER_LABELS or a[0] == '确认退出战斗' or a[0].startswith('事件选项·'))
                and isinstance(a[1], tuple) and isinstance(b[1], tuple)
                and all(abs(x-y) <= 8 for x,y in zip(a[1], b[1])))


def player_pressing():
    """玩家正按着键盘或鼠标。"""
    from win32api import GetAsyncKeyState
    return any(GetAsyncKeyState(key) & 0x8000 for key in PLAYER_KEYS)


def window_away():
    """游戏不在前台（切到别的窗口或最小化）时返回原因。"""
    from src.estate_live import window_ready
    return window_ready()


class BossObjective:
    """只有已见计时器且普通目标都未命中时，才核对旅馆首领文字。"""
    def __init__(self, task):
        self.task = task
        self.last = None
        self.checked = -1.
        self.recoveries = recoveries()

    def __call__(self, frame):
        import cv2
        now = monotonic()
        line = frame[249:291, 72:260, :3]
        if self.recoveries != recoveries():
            self.last, self.checked, self.recoveries = None, -1., recoveries()
        if self.last is not None and now - self.checked < 2:
            if cv2.matchTemplate(line, self.last, cv2.TM_CCOEFF_NORMED)[0,0] > .78:
                return True
        if now - self.checked < .4:
            return False
        self.checked = now
        self.last = None
        title = ''.join(_read(frame, self.task, 45,238,390,315))
        if _BOSS_TITLE.fullmatch(title):
            self.last = line.copy()
            return True
        return False


def run_hotel(task, native, lease, journal, receipt=None):
    gate = FrameGate()
    features = task.executor.feature_set
    boss = BossObjective(task)
    detector = hotel_fight.RoomPlayer(boss)
    support = None
    show_handoff = getattr(task, 'show_hotel_handoff', None)

    def alive():
        lease.assert_valid()
        check_key_runtime(task)
        task.check_exit_policy()

    def window_guard():
        alive()
        native.check()

    def guard():
        window_guard()
        journal.assert_clear()

    def sample(check=guard):
        nonlocal previous
        check()
        frame = keep(read_frame(gate, task, native, check))
        if gate.resumed:
            previous = None
        if (task.executor.method.hwnd_window is not native.hwnd_window
                or native.hwnd_window.hwnd != native.target):
            raise RuntimeError('旅馆任务窗口发生变化')
        if speedrun_state != 'quit_sent' or speedrun_confirmed:  # 只有四层速刷刚点了「退出战斗」，才等着确认它
            hotel_special.check_settlement(frame, task)
        def hit(key,x,y,r,b,threshold=.90):
            spec = Feature('sp_auto_'+key, (x/1920,y/1080,r/1920,b/1080))
            return unique_hit(frame,features,spec,threshold)
        return frame, hit

    run = HotelProgress()
    receipt = receipt or HotelRound()
    known_simple = battle_mode.simple_seen(task, native)
    check_mode = not receipt.between_rounds and all(
        t.config.get('没开简化模式时自动打开', True) for t in getattr(task.executor, 'trigger_tasks', ()))
    kept = None  # 从登记页去检查设置时，记下原来是不是「续订客房」
    check_perks = not receipt.perks_failed and task.config.get(hotel_perks.CFG_PERKS, True) is True
    prepared = authorized = registered = roster_registered = False
    check_in = None  # 点过的那个登记或续订按钮
    expected = hotel_difficulty.target(task.config, None)
    chosen = task.config.get(hotel_difficulty.LEVEL, hotel_difficulty.LEVELS[0])
    level = None  # 这一局在哪个层级，以画面为准
    last_tier_room = room_tier = None
    previous = last_entry = last_problem = None
    misses = 0
    confirming = None  # 刚按过 F 的那次「确认…」，页面还没变
    confirmed_buff = skipped_buff = None
    skipped_at, waited_groups = 0., {}
    card_teleporting = card_left_todo = False
    wagon_entering = wagon_left_prompt = False
    entry_sent = set()
    entry_stage = 0
    page_since, pages_closed = None, 0  # 停在别的页面上多久了，已经退了几层
    hotel_page = False  # 见过只有旅馆才有的页面：选牌、催化剂重塑、带「保留进度」的暂停页，还有 HOTEL_PAGES
    pause_looked = False  # 不知道在不在旅馆的战斗里，已经按 Esc 看过一次暂停页
    last_entry_reject = None
    door_kind = None  # 正跟着走的是哪种门，进房后用来认补给房和第四层精英房
    walked_in = False  # 这间房是这一趟从门走进来的
    door_wait = DoorWait(run)
    retries = {}
    last_sent = {}
    register_stuck_frames = 0
    register_fallback_blocked = False
    missing_since = None
    support = None  # 支援技的顺序整局接着轮
    changed = monotonic()
    loader = Loading(task, monotonic)
    reported_wait = None
    diagnostic_key = None
    last_diagnostic = ''
    char_recog = None
    roster_ready_msg = None
    shop_wait = False
    approaches = {}   # (房间, 走向什么) → 走了几趟
    missed = ''       # 上一趟没走到的原因，写进停止提示
    supplied = False  # 这间补给房已经回过血、买过东西
    owned = set()     # 本局选中的牌名
    pending_raw_names = None
    reward_misses = 0
    reward_done = False
    reward_seen = reward_scanned = False
    claim_on = bool(task.config.get(hotel_special.CFG_CLAIM_REWARD, False))
    cleared_frames = 0
    leaving = None  # 已点结算页的退出，等待确认离开；值是确认后返回的说明
    leave_deadline = leave_clicked = 0.
    leave_clicks = outside_frames = 0
    in_fourth_elite = False
    speedrun_state = None
    speedrun_deadline = 0.
    speedrun_last_action = 0.
    pause = None
    speedrun_confirmed = False
    event_room = None  # 随机事件的对白已经开始过的房间
    in_shop_room = False
    check_shop = False  # 没跟着门标进来，选门前才需要认补给房
    picked_tags = []
    task._hotel_preferred_tags = hotel_roster.parse_style_pref(task.config.get(hotel_roster.CFG_STYLE, '自动'))
    task._hotel_picked_tags = picked_tags
    task._hotel_last_choice = None

    def get_char_recog():
        nonlocal char_recog
        if char_recog is None:
            char_recog = CharacterRecognizer()
        return char_recog

    team = hotel_team.Team(task, get_char_recog)

    def entry_action(frame, hit):
        action = hotel_entry.entry_action(frame, task, hit, level)
        if not registered and action and action[0].startswith('登记入住难度') and team.needs_change(frame):
            point = hotel_entry.lineup_point(frame, task)
            if point:
                return hotel_entry.NO_TEAM + action[0].removeprefix('登记入住难度'), point
        return action

    def diagnose(stage, raw, *, detail='', tier=None):
        nonlocal diagnostic_key, last_diagnostic
        text = f'{stage}；确认房号={run.room}，本帧={raw}，本帧难度={tier or "未读到"}；{detail}'
        last_diagnostic = text
        key = run.room, stage, detail
        if key != diagnostic_key:
            task.info_set('旅馆定位', text)
            diagnostic_key = key

    def at_level(name):
        """记下这一局在哪个层级。停在别的层级里启动时说一句，照画面接着打。"""
        nonlocal level
        if name in (None, level):
            return
        level = name
        if name != chosen:
            task.info_set('旅馆层级', f'现在在「{name}」，和设置里的「{chosen}」不一样，就打现在这个')

    def reset_entry():
        """检查设置后可能回到主菜单或大世界，重新认路，保留原来的层级和续订状态。"""
        nonlocal card_teleporting, card_left_todo, wagon_entering, wagon_left_prompt
        nonlocal last_entry, entry_stage
        card_teleporting = card_left_todo = False
        wagon_entering = wagon_left_prompt = False
        last_entry, entry_stage = None, 0
        for label in entry_sent:
            retries.pop(label, None)
            last_sent.pop(label, None)
        entry_sent.clear()

    def stop(message):
        if run.room and last_diagnostic:
            task.info_set('旅馆停止前证据', last_diagnostic)
        task.info_set('旅馆停止', message)
        save = getattr(task, 'screenshot', None)
        if callable(save):
            guard()
            # ok-script 保存时经 screenshot_processor 遮挡一次，这里交原始帧。
            save(name='旅馆待接手', frame=frame)
        return message

    def try_reenter(reason_msg):
        nonlocal previous, last_problem, pause
        status = door_wait.begin_reentry(authorized, reason_msg)
        if not status:
            return False
        previous = last_problem = None
        task.info_set('旅馆重进', status)
        pause = PauseWait(monotonic(), hotel_special.pause_save_action, LOAD_SECONDS-PAUSE_SECONDS)
        return True

    def wait_pause(frame, raw, tier, cards, battle=None):
        nonlocal pause, changed, previous, speedrun_state, speedrun_deadline, speedrun_last_action
        saving = door_wait.phase == 'pause'
        if saving:
            diagnose('保留进度重进', raw, tier=tier)
        if run.conflict:
            return stop('房号或总数与已确认进度不符，未继续输入。')
        if raw and expected and tier not in (None, expected):
            reason = stop_reason(frame, raw, tier, cards)
            if reason:
                return stop(reason)
        room = raw if raw == run.room and authorized else None
        arrived = saving and run.room != door_wait.reenter_room  # 等菜单时人已经进了下一间，不用再重进
        skip = arrived and (battle == 'on' or pause.untouched)
        decision = None if skip else pause.step(monotonic, frame, task, room)
        if skip or arrived and decision.timeout:
            pause = previous = door_wait.phase = door_wait.reenter_room = None
            changed = monotonic()
            task.info_set('旅馆重进', f'已经进了 {run.room[0]}/{run.room[1]}，不用重进，接着打')
            return None
        if decision.timeout:
            if saving:
                return stop(f'未确认完整暂停菜单，无法保留进度重进，已停止输入。最后画面：{pause.last}。')
            return stop(f'未确认完整暂停菜单，无法完成四层速刷退出。最后画面：{pause.last}。')
        action = decision.action
        if action == 'esc':
            native.activity_keys(('esc',), .06, guard)
            pause.pressed(monotonic())
        elif action in (hotel_special.BLANK_CONTINUE, hotel_special.BONUS_CONTINUE):
            def before_close():
                guard()
                if getattr(native, 'point', None) is not None:
                    fresh, _ = sample()
                    room_now, tier_now = hotel_door.room_evidence(fresh, task)
                    if (pause.read(fresh, task, None)[1] != action or room_now != raw
                            or stop_reason(fresh, room_now, tier_now) or monotonic() >= pause.deadline):
                        raise _ChangedBeforeClick
                    guard()
            try:
                native.click_client('hotel_'+action[0], action[1], before_close)
                pause.last_action = monotonic()
                pause.close_after = pause.last_action + .8
            except _ChangedBeforeClick:
                task.info_set('旅馆复核', '页面或目标发生变化，未点击，重新识别')
        elif action:
            native.click_client('hotel_'+action[0], action[1], guard)
            pause = None
            loader.reset()
            now = monotonic()
            if saving:
                decision = door_wait.click(now, action, 'saved')
                task.info_set('旅馆重进', decision.status)
            else:
                speedrun_state = 'quit_sent'
                speedrun_deadline = now + LOAD_SECONDS
                speedrun_last_action = now
                task.info_set('旅馆速刷', '已点击「退出战斗」，等待结算或返回旅馆大厅')
        task.sleep(decision.delay)

    def wait_by_hand(message):
        """走不进下一扇门：停手等玩家自己走，这间房里不再去找门。看到新房号、开打或弹出来的页面才接着来。"""
        nonlocal door_kind, previous, changed
        if getattr(native, 'is_child_session', False):
            return False  # 子会话里玩家一按键任务就停，等不了
        door_wait.wait_by_hand(message)
        previous, changed = None, monotonic()
        door_kind = None  # 玩家走哪扇门都行；这时弹出来的页面照常处理
        task.info_set('旅馆走不进门', message.split('，已')[0])
        task.info_set('旅馆寻路', '，'.join(HAND_NOTE))
        return True

    def go_on():
        nonlocal changed
        door_wait.by_hand, changed = None, monotonic()
        task.info_set('旅馆寻路', GO_ON_NOTE)
        if show_handoff is not None:
            show_handoff(waiting=False)

    def free_choice(frame, reason):
        souvenir = reason == hotel_special.SOUVENIR_STOP
        if reason and not souvenir:
            return None
        reader = hotel_special.free_souvenir if souvenir else hotel_cards.cards_action

        def confirmable(kind):
            return (getattr(frame, 'shape', ())[:2] == (1080, 1920)
                    and hotel_special.choice_button(frame, task, kind) == '确认')
        if run.pending_card:
            kind, slot = run.pending_card
            if souvenir != (kind == '纪念品'):
                return None
            if souvenir:
                cards = reader(frame, task, selected_x=slot)
            else:
                cards = reader(frame, task, selected_x=slot, pending_kind=kind)
                # 游戏已跳到另一种已核实的未选页（例如用户手动确认了旧卡或连续弹出一堆）。
                # 只能重新选新卡；不补发旧确认、不把旧卡算作获得。
                if cards and cards[0].startswith('选择') and cards[0][2:] in hotel_cards.BUFF_KINDS - {kind}:
                    return cards
            if cards and cards[0] == '确认' + kind:
                return cards
            waited = monotonic()-last_sent.get('选择'+kind, 0.)
            # 蓝卡选中后不发白，鼠标停着的金卡又会发亮，都可能看不清选中的是哪张。三张都免费，不为这个停下。
            if waited > GLOW_WAIT and confirmable(kind):
                return '确认' + kind, hotel_special.CHOICE_CONFIRM
            if waited > KEY_WAIT:
                cards = reader(frame, task)  # 数字键没被收到时，牌面还是没选过的样子
                if cards and cards[0] == '选择' + kind:
                    return cards
            return None
        cards = reader(frame, task)
        if cards and cards[0] == '选择催化剂':
            team.read_bar(frame)  # 多认出了人，下一眼会重新打分
        if cards and (cards[0].startswith('选择') or cards[0] in run.sent):  # 确认过还停在选中的样子，是 F 没被收到
            return cards
        # 若连弹/重进后直接落在已选中但未确认的免费卡页，核实免费无弹窗 F 确认后直接推进。
        for kind in ('纪念品',) if souvenir else ('催化剂', '礼宾卡'):
            if confirmable(kind):
                return '确认' + kind, hotel_special.CHOICE_CONFIRM
        return None

    def supply_room():
        """这间是不是补给房，不知道时返回 None。打过、选过牌的不是：大厅里补给门的标记挂得低，光看画面会当成商人。"""
        return True if in_shop_room else False if run.sent or run.room in receipt.won else None

    def exit_visible(frame, raw):
        # 没读到选门提示时，只有选完牌或在补给房里才去找门。
        shop = in_shop_room or shop_wait
        picked = run.sent & {'确认催化剂', '确认礼宾卡', '确认纪念品'}
        if not (shop or picked) or run.pending_card or run.provisional or raw != run.room or raw[0] >= raw[1]:
            return False
        look = DoorEyes(lambda: frame, task, shop=supply_room())()
        # 门名压在任务栏上时提示和门都读不到。这间已经打完、等一会儿也没有别的页面，就去找门。
        done = shop or run.sent & {'旅馆战斗', '电话开启随机事件'}
        return look.here and bool(look.doors or done and monotonic()-changed > QUIET_SECONDS)

    def shop_visible(frame):
        """这间是不是补给房。刚进门、门标和餐桌上的字都还没显示时返回 None。"""
        if not check_shop or run.sent or run.door_walked or supplied or run.room in receipt.won:
            return False
        # DoorEyes 会记住见过的商人和餐桌，每张画面要分开认。
        eyes = DoorEyes(lambda: frame, task)
        look = eyes()
        if not eyes.shop and not look.doors and taken-changed < MARK_SECONDS:
            return None
        return eyes.shop

    def walk():
        """走到门、穿过去。上一趟只是一时读不到房号，就接着走，不从头找门，也不算又走了一趟。"""
        onward = run.room and (run.room[0]+1, run.room[1])
        if door_wait.halted is None or monotonic()-changed > 10:
            eyes = DoorEyes(lambda: sample()[0], task, shop=supply_room(),
                            ahead=lambda frame: hotel_door.counter(frame, task) == onward)
            door_wait.halted = eyes, DoorWalker()
            door_wait.passes += 1
        eyes, walker = door_wait.halted

        def see(door=None):
            nonlocal door_kind
            if door:
                door_kind = None if door.kind == GATE else door.kind      # 只看到门洞时，不知道通往哪种房间
            return eyes(door)
        run.door_walked = True  # 找门时也会挪动，可能没看到门标就退进了下一间
        end = walk_through(native, see, guard, walker, lambda text: task.info_set('旅馆寻路', text))
        if end.action == GONE:
            task.info_set('旅馆寻路', end.reason)
        door_wait.walked(end.action)
        return end

    def wait_for(seen, seconds):
        """等到 seen(画面) 成立，返回它的结果；到时间还不成立就算没有。"""
        until = monotonic()+seconds
        while not (found := seen(sample()[0])) and monotonic() < until:
            task.sleep(.1)
        return found

    def approach(kind, ready, seconds=25., walker=None):
        """走到房间里的一样东西旁边，看到它的 F 提示就立刻按：松开方向键后人还会往前滑，站稳再按往往已经过头。

        ready(画面) 核对提示写的就是它。返回有没有按 F，按没按上由调用处看画面；没走到的原因留在 missed 里。"""
        nonlocal missed
        frame, inside, doing = None, True, ''

        def capture():
            nonlocal frame
            frame, _ = sample()
            return frame
        eyes = DoorEyes(capture, task, kind)

        def see(thing=None):
            nonlocal inside
            look = eyes(thing)
            inside = look.here
            return replace(look, prompt=False) if look.prompt and not ready(frame) else look

        def note(text):
            nonlocal doing
            doing = text
            task.info_set('旅馆寻路', text)
        end = walk_to(native, see, guard, kind, walker=walker, note=note, seconds=seconds)
        if end.action == ARRIVED:
            native.activity_keys(('f',), .06, guard)
        missed = end.reason.removesuffix('，已停下') + (f'，最后在做：{doing}' if doing and end.reason.startswith('走了') else '')
        run.door_walked |= not inside  # 走动时退进了下一间
        return end.action == ARRIVED

    def reach(kind, ready, seconds=60., walker=None):
        """同 approach，但同一间房里同一样东西最多走 MAX_APPROACHES 趟。打完可能在大厅另一头，时限给得长。"""
        nonlocal missed
        approaches[run.room, kind] = approaches.get((run.room, kind), 0)+1
        if approaches[run.room, kind] > MAX_APPROACHES:
            missed = f'走过 {MAX_APPROACHES} 趟都没成功'
            return False
        return approach(kind, ready, seconds, walker)

    def supply():
        """补给房：先去餐桌回血（免费），再用入住招待券买东西。哪一步不成都直接去找门。"""
        say = lambda text: task.info_set('旅馆补给', text)
        is_open = lambda frame: hotel_shop.is_open(frame, task)

        def use(kind, word, done, seconds):
            """走过去按 F，直到 done(画面)。滑过头没按上就再走一次。"""
            for _ in range(MAX_APPROACHES):
                if not approach(kind, lambda frame: word in hotel_special.offers(frame, task), 12.):
                    return False
                if wait_for(done, seconds):
                    return True
            return False

        def click(name, point, still):
            def before():
                guard()
                if getattr(native, 'point', None) is not None:
                    if not still(sample()[0]):
                        raise _ChangedBeforeClick
                    guard()
            try:
                if isinstance(point, str):
                    guard()
                    if not still(sample()[0]):
                        return False
                    native.activity_keys((point,), .06, guard)
                else:
                    native.click_client('hotel_'+name, point, before)
            except _ChangedBeforeClick:
                return False
            return True

        healed = use('恢复生命值', '恢复', lambda frame: hotel_special.healed(frame, task), 1.5)
        if run.door_walked:
            return
        say('已回血' if healed else '没有回成血')
        if HOARD in owned:
            return say(f'有「{HOARD}」，留着入住招待券不买')
        if not use('补给商店', '购买', is_open, 2.5):
            return say('没打开商店，不买东西')
        task.sleep(.4)
        task.info_set('旅馆复核', '核对商店货架和购买结果')
        bought, why = hotel_shop.visit(task, lambda: sample()[0], click, say, clock=monotonic)
        owned.update(bought)
        say(f'买了 {len(bought)} 件（{"、".join(bought) or "无"}），离开商店：{why}')
        if is_open(sample()[0]):
            native.send_reward_esc(guard)
            wait_for(lambda frame: not is_open(frame), 3.)

    def sent(label):
        run.sent.add(label)
        last_sent[label] = monotonic()
        task.info_set('旅馆操作', label)

    def win(room):
        receipt.won.add(room)
        if not claim_on:
            receipt.skipped.add(room)

    def claim_pending():
        # 付费弹窗须是本轮在这间已打赢的宝箱房按 F 打开的，而且还没领过。
        return (claim_on and not reward_done and run.room in receipt.won
                and '领取宝箱奖励' in run.sent)

    def no_answer(raw, reason):
        """登记或续订点过 6 秒，还没有任何进展。实机点中后半秒就换成读图的画面。"""
        return (raw is None and not reason and not run.pending_card and not run.sent
                and check_in in last_sent and retries.get(check_in, 0) < REGISTER_MAX_RETRIES
                and monotonic() - last_sent[check_in] >= REGISTER_RETRY_WAIT)

    def again(action):
        """连着两眼都还是那个亮着的按钮，才是没点上。登记和续订都不花东西，再点一次。"""
        nonlocal register_stuck_frames
        register_stuck_frames = register_stuck_frames+1 if action and action[0] == check_in else 0
        return action if register_stuck_frames >= REGISTER_STUCK_FRAMES else None

    def leave(message):
        nonlocal leaving, leave_deadline, leave_clicked, leave_clicks, outside_frames
        loader.reset()
        leaving, leave_clicked, leave_clicks, outside_frames = message, monotonic(), 1, 0
        leave_deadline = leave_clicked + LOAD_SECONDS
        task.info_set('旅馆复核', '等待返回旅馆或大世界')

    def event_overlay(frame, raw):
        if run.pending_card or raw not in (None, run.room):
            return None
        # 重塑、领奖确认、升级/进化 Bonus、点击空白关闭均自带严格的全屏 UI 校验，
        # 不应被「进门直开战斗导致 run.door_walked/run.provisional 未清零」或末房条件拦住。
        reforge = hotel_special.catalyst_reforge_action(frame, task)
        if reforge:
            return reforge
        if claim_pending() and hotel_reward.popup(frame, task):
            return hotel_reward.CLAIM
        blank = hotel_special.blank_overlay_action(frame, task)
        if blank:
            return blank
        if not run.room:  # 半路启动，不知道前面按过什么，只看这一页自己写的
            return (hotel_special.event_continue(frame, task)
                    or hotel_special.phone_dialogue(frame, task, None, begun=True))
        if run.door_walked or run.provisional or run.room[0] >= run.room[1]:
            return None
        if ('电话开启随机事件' not in run.sent or hotel_special.EVENT_CONTINUE[0] in run.sent):
            return None
        confirmed = max((last_sent[k] for k in ('确认纪念品','确认礼宾卡','确认催化剂')
                         if k in run.sent and k in last_sent),default=None)
        if confirmed is None or not 1.2 <= monotonic()-confirmed <= 12:
            return None
        return hotel_special.event_continue(frame,task,hud_visible=raw is not None)

    def is_real_frame(cur_frame):
        shape = getattr(cur_frame, 'shape', ())
        return len(shape) == 3 and shape[:2] == (1080, 1920) and shape[2] >= 3 and hasattr(cur_frame, '__array_interface__')

    def propose(frame, hit, raw, reason, tier):
        nonlocal last_entry_reject, reward_misses, reward_seen, register_stuck_frames, page_since
        last_entry_reject = None
        if raw is not None and raw != run.room:
            if run.room:
                diagnose('本帧房号变化，等待再次读到', raw)
            return None
        if run.room and run.room[0] == run.room[1] and raw is None and not reason:
            action = hotel_special.summary_exit(frame, task, run.room)
            if action:
                return action
        if '退房离店' in run.sent:
            # F 仅派发一次。切页时不再接管战斗、选牌、商店或寻门；首次通关先弹一页「已获得」，关掉才是结算页。
            return hotel_special.blank_overlay_action(frame, task) if not reason and raw is None else None
        if not run.room and not reason and raw is None:
            # 登记后可能先弹出免费增益，选完才显示首房进度。
            choice = free_choice(frame, reason)
            if choice or run.pending_card:
                register_stuck_frames = 0
                return choice
            if not registered and hotel_special.summary_exit(frame,task):
                return hotel_special.SUMMARY_EXIT
        if reason == hotel_special.SHOP_PAGE:
            if (run.room and authorized) or hotel_special.hotel_shop_identity(frame, task):
                return hotel_special.SHOP_EXIT
            return None
        if reason == hotel_special.SOUVENIR_STOP:
            if authorized or not run.room:  # 在选纪念品的页面接手时还没有房号
                return free_choice(frame, reason)
            return None
        if not run.room:
            nonlocal roster_ready_msg
            nonlocal card_teleporting, card_left_todo, wagon_entering, wagon_left_prompt
            if roster_registered:  # 选人页已提交登记，等待进房载入
                decision = (hotel_roster.roster_action(frame, task, recognizer=get_char_recog())
                            if no_answer(raw, reason) else None)
                return again(decision and decision.action) or event_overlay(frame, raw)
            decision = hotel_roster.roster_action(frame, task, recognizer=get_char_recog())
            if decision is not None:
                register_stuck_frames = 0
                if expected is None:
                    roster_ready_msg = '无法确认最高已解锁档，请从旅馆大厅或登记页启动。'
                    return None
                if decision.status == 'unavailable':
                    roster_ready_msg = decision.reason
                    return None
                team.update(decision.team)
                if decision.status == 'ready' and not task.config.get(hotel_roster.CFG_AUTO_REGISTER, True):
                    roster_ready_msg = f'已完成旅馆选人排位（{decision.reason}），等待外部脚本接管。'
                    return None
                if decision.status == 'blocked':
                    task.info_set('旅馆选人', decision.reason)
                    return None
                if decision.action is not None:
                    task.info_set('旅馆选人', decision.reason)
                    return decision.action
                return None
            if registered:  # 已提交，等待载入或切入选人页，不返回入口
                action = hotel_entry.entry_action(frame, task, hit) if no_answer(raw, reason) else None
                return again(action) or event_overlay(frame, raw)
            register_stuck_frames = 0
            if hotel_free.can_close(frame, task, hotel_free.WEEKLY):  # 后面大厅的字仍读得到，先关掉它
                return hotel_free.CLOSE_WEEKLY
            action = entry_action(frame, hit)
            entry_rej = None
            if action is None and hotel_special.pause_save_action(frame, task):
                return RESUME
            if action is None and pause_looked and hotel_special.pause_elsewhere(frame, task):
                return LEAVE_PAUSE
            page = event_overlay(frame, raw) if action is None else None
            if page:  # 在弹出来的页面上接手，处理完才看得到房号
                return page
            if action is None and is_real_frame(frame):
                entry_rej = hotel_entry.todo_entry_reject_reason(frame, task)
                if entry_rej:
                    last_entry_reject = f'待办事项旅馆入口未就绪：{entry_rej}'
                    diagnose('待办事项旅馆页暂未就绪，等待复核', raw, detail=f'拒绝原因={entry_rej}')
            if card_teleporting:
                still_on_todo = (
                    (action is not None and action[0] in ('切换希尔伯特旅馆页签', '点击希尔伯特旅馆卡片'))
                    or entry_rej is not None
                )
                if not still_on_todo:
                    card_left_todo = True
            if wagon_entering and (action is None or action[0] != '进入希尔伯特旅馆'):
                wagon_left_prompt = True
            stray = (action is None and entry_rej is None and not card_teleporting and not wagon_entering
                     and hotel_entry.page_open(frame, task))
            page_since = (page_since or monotonic()) if stray else None
            if stray:
                return (hotel_entry.LEAVE_PAGE if pages_closed < MAX_PAGES
                        and monotonic()-page_since >= PAGE_SECONDS else None)
            if action and action[0] == '第一房开启战斗':
                return None
            if (action and action[0].startswith(hotel_entry.NO_TEAM)
                    and not task.config.get(hotel_roster.CFG_AUTO_ROSTER, False)):
                return action[0], 'no_team'
            if action and action[1] == 'esc' and last_entry and last_entry[1] != 'esc':
                return None
            act_stage = _entry_stage_for(action[0]) if action else None
            if act_stage is not None and entry_stage and act_stage < entry_stage:
                diagnose('入口阶段已推进，忽略回退识别', raw,
                         detail=f'已达阶段={entry_stage}，拒绝动作={action[0]}(阶段={act_stage})')
                return None
            if card_teleporting and action:
                if action[0] in ('打开主菜单', '打开待办事项', '切换希尔伯特旅馆页签'):
                    diagnose('已点击旅馆卡片，等待传送完成', raw,
                             detail=f'拒绝动作={action[0]}，传送中禁止回切页签或重开菜单')
                    return None
                if card_left_todo and action[0] == '点击希尔伯特旅馆卡片':
                    diagnose('已触发旅馆传送，等待落地', raw,
                             detail=f'拒绝动作={action[0]}，禁止重复点击卡片')
                    return None
            if wagon_entering and action:
                if action[0] in ('打开主菜单', '打开待办事项', '切换希尔伯特旅馆页签', '点击希尔伯特旅馆卡片'):
                    diagnose('已触发马车入场，等待旅馆大厅', raw,
                             detail=f'拒绝动作={action[0]}，加载动画期间禁止重开菜单')
                    return None
                if wagon_left_prompt and action[0] == '进入希尔伯特旅馆':
                    diagnose('已进入旅馆入场过渡，禁止重复按F', raw,
                             detail='拒绝动作=进入希尔伯特旅馆')
                    return None
            return action
        if not authorized:
            diagnose('难度或接手状态未确认', raw)
            return None
        if raw is None:
            if (not reason and not run.door_walked and not run.pending_card
                    and '电话开启随机事件' in run.sent and '确认纪念品' not in run.sent):
                dialogue = hotel_special.phone_dialogue(frame, task, run.room, begun=event_room == run.room)
                if dialogue:
                    return dialogue
            diagnose('本帧房号未读到', raw)
        if raw == run.room:
            if (not reason and not run.door_walked and not run.pending_card
                    and '电话开启随机事件' in run.sent and '确认纪念品' not in run.sent):
                # 部分事件（女仆/客人/对话页）在显示对话时仍保留左上角房号进度。
                dialogue = hotel_special.phone_dialogue(frame, task, run.room, begun=event_room == run.room)
                if dialogue:
                    return dialogue
            if (claim_on and raw in receipt.won and not reward_done and not run.provisional and not reason
                    and not run.door_walked and not run.pending_card):
                chest = hotel_special.reward_interact_action(frame, task)
                # 领完后左侧的可选任务还在。只有宝箱标记或它的 F 提示才说明确实见过宝箱。
                if not reward_seen:
                    reward_seen = bool(chest or DoorEyes(lambda: frame, task, '住宿激励')().doors)
                if reward_seen:
                    return chest or ('走向住宿激励宝箱', 'reward_walk')
                if not reward_scanned:
                    if not walked_in and '旅馆战斗' not in run.sent:
                        return '环视找住宿激励', 'reward_search'
                    if hotel_special.reward_hud_visible(frame, task):
                        reward_misses = 0
                        return '走向住宿激励宝箱', 'reward_walk'
                if (hotel_special.checkout_prompt(frame, task) if raw[0] == raw[1]
                        else hotel_door.room_prompt(frame, task, progress=raw)):
                    if reward_scanned:
                        return ('未找到宝箱，继续退房' if raw[0] == raw[1] else '未找到宝箱，继续走门'), 'reward_none'
                    # 刚打完一直没有领奖那一行（例如难度 I）。
                    reward_misses += 1
                    return ('这间没有住宿激励宝箱', 'reward_none') if reward_misses >= 8 else None
                if reward_scanned:
                    return None
            if (raw[0] == raw[1] and not run.provisional and not reason
                    and not run.door_walked and not run.pending_card):
                checkout = hotel_special.checkout_action(frame,task)
                if checkout:
                    return checkout
            onward = SUPPLY if in_shop_room and not supplied and not run.door_walked else NEXT_DOOR
            if not run.provisional and hotel_door.room_prompt(frame, task, progress=raw, allow_reward_line=True):
                diagnose('选门提示已确认', raw)
                return onward
            if exit_visible(frame, raw):
                diagnose('没读到选门提示，直接找门', raw)
                return onward
            if in_shop_room and not run.door_walked:
                diagnose('在补给房，等待选门提示', raw)
                return None
            if not run.door_walked and hotel_entry.room_start(frame, task):
                return '开启旅馆战斗', 'f'
            if (not run.door_walked and not reason
                    and monotonic()-last_sent.get('开启旅馆战斗', float('-inf')) > FIGHT_WAIT
                    and hotel_entry.start_waiting(frame, task, not walked_in and monotonic()-changed > 2)):
                return '走向开战点', 'start'
            answered = '电话开启随机事件' in run.sent
            # F 没被收到时，对白没开始，F 提示还在，或者人滑过了头、标记还在。
            if (not run.door_walked and not reason and (not answered or event_room != run.room
                    and monotonic()-last_sent.get('电话开启随机事件', 0.) > KEY_WAIT)):
                event = hotel_special.event_target(frame, task)
                if event and (not answered or event == hotel_special.EVENT_START
                              or DoorEyes(lambda: frame, task, EVENT)().doors):
                    return event
            diagnose('已读到当前房号，但未见选门提示', raw)
        # 先核对战斗 HUD。战斗帧不调用三选一策略或读取卡名。
        if detector.step(frame, task, hit)['page'] == 'combat':
            if not run.door_walked or (raw is None and run.room[0] < run.room[1]):
                return '旅馆战斗', 'combat'
        # 还没跟着哪扇门走，弹出来的页面就仍是这间房的。
        if not door_kind or run.provisional:
            return free_choice(frame, reason) or event_overlay(frame, raw)
        return None

    def stop_reason(frame, raw, tier, cards=None):
        if cards:
            return hotel_special.SOUVENIR_STOP if cards == '纪念品' else None
        if raw is not None and expected is not None and tier not in (None, expected):
            # 同房已核实 IV 时，贴门或背景图标干扰下 OCR 易漏掉细竖线 I 把 IV 误读成 V。
            if authorized and run.room == raw and expected == 'IV' and tier == 'V':
                return None
            return f'当前显示难度 {tier}，与目标难度 {expected} 不符，已停止。'
        reason = hotel_special.stop_reason(frame, task)
        if reason == hotel_special.MODALS['住宿激励'] and claim_pending():
            return None
        if run.room or registered or shop_wait or reason in hotel_special.HOTEL_PAGES:
            return reason
        return None

    def signature_for(frame, raw, tier, action):
        names = None
        if action and action[0].startswith('选择') and action[0][2:] in hotel_cards.BUFF_KINDS:
            kind = action[0][2:]
            if '确认' + kind in run.sent:
                names = hotel_cards.group_names(frame, task, kind)
        # 房间已授权且错误难度已由 stop_reason 拦截，移动动作不因难度文字在 None/已授权间闪烁丢帧。
        moving = action in (NEXT_DOOR, SUPPLY) or bool(action and isinstance(action[1], str)
                                                       and action[1].startswith(('checkout_', 'reward_')))
        effective_tier = None if run.room and authorized and moving else tier
        return raw, effective_tier, action, names

    corner = None
    turns = 0

    def read_corner(frame, raw, tier, last):
        """只在这间房里停着等左上角时转。中间换过画面就重新计时，玩家动过就让开。"""
        nonlocal turns
        if (not run.room or run.door_walked or loading or run.pending_card or reason or cards
                or '退房离店' in run.sent or turns >= len(CORNER_TURNS)
                or raw is not None and (raw != run.room or authorized or tier)):
            return
        if (fight_icon.visible(frame) or not authorized and detector.step(frame, task, hit)['page'] == 'combat'
                or hotel_entry.page_open(frame, task) or hotel_shop.is_open(frame, task)):
            return
        if not (raw or hotel_door.room_level(frame, task)
                or hotel_door.room_prompt(frame, task, progress=run.room, allow_reward_line=True)):
            return
        tick = player_input.last_input_tick()
        eyes, since, previous_tick = last or (DoorEyes(lambda: frame, task), taken, tick)
        if player_pressing() or tick != previous_tick:
            turns = len(CORNER_TURNS)
            return
        if not eyes._still(frame, taken):
            since = taken
        if taken-since >= 4:
            # 一次转角可能拆成几段。转动本身也会更新系统输入时间，这时单看玩家的操作。
            with player_input.PlayerInput() as player:
                def check_turn():
                    guard()
                    if player.any_input or player_pressing():
                        raise RuntimeError('检测到手动操作键盘或鼠标')

                check_turn()
                if player_input.last_input_tick() != tick:
                    turns = len(CORNER_TURNS)
                    return
                task.info_set('旅馆寻路', '左上角读不清，转一点视角再看')
                camera_turn.turn(native, turn_rate.TURN.units(CORNER_TURNS[turns]), check_turn)
                tick = player_input.last_input_tick()
                check_turn()
            turns += 1
            task.sleep(turn_rate.SETTLE)
            since = monotonic()
        return eyes, since, tick

    icon_since = None

    def battle_view(frame, hit):
        """只比图标：'on' 正在战斗，'missing' 开打了但没看到简化模式，'soon' 等倒计时，None 不是战斗画面。

        读一遍各处文字要半秒到一秒多，开打后不能等，所以先看这个，认到就不读文字。"""
        nonlocal icon_since
        # 打到一半启动时左上角没有房号，知道是在旅馆里就先接着打，打完再核对房号和难度。
        if (shop_wait or '退房离店' in run.sent
                or leaving or door_wait.phase and not (pause and run.next_room) or speedrun_state
                or run.door_walked and run.room[0] >= run.room[1]):
            return None
        on = detector.step(frame, task, hit)['page'] == 'combat'
        icon = not on and fight_icon.visible(frame)
        # 设置里检查过也要看首战。只有交叉剑、没读到敌人数时，仍按原流程等倒计时。
        if not prepared and (on or detector.clock or icon and fight_icon._count(frame) is not None
                             and not fight_icon.cleared(frame)):
            if not (fight_icon.simple_mode(frame) or hit('settings_simple_hud', 1730, 483, 1906, 536, .70)):
                return 'missing'
            battle_mode.simple_seen(task, native, seen=True)
        if run.room and not authorized:
            return None
        if on:
            return 'on'
        fought = '旅馆战斗' in run.sent and not run.door_walked  # 打完后图标还会留一两秒，照常往下读
        if fought or not icon:
            icon_since = None
            return None
        icon_since = icon_since or monotonic()
        return 'soon' if monotonic()-icon_since < 5 else None  # 倒计时一般一两秒内出来

    while True:
        if door_wait.by_hand:
            if window_away() and not wait_until_ready(  # 玩家切出去看说明：等他切回来，F10 和暂停照样管用
                    window_away, check=alive, sleep=sleep, clock=monotonic, timeout=changed+HAND_SECONDS-monotonic()):
                return stop(door_wait.by_hand)
            if show_handoff is not None:
                show_handoff(waiting=True)
        last_corner, corner = corner, None
        frame, hit = sample()
        if loader.wait(loading_percent(frame, task)):
            previous = run.candidate = room_tier = last_tier_room = missing_since = None
            outside_frames = cleared_frames = register_stuck_frames = 0
            continue
        if loader.delay:
            changed += loader.delay
            if leaving:
                leave_deadline += loader.delay
            elif speedrun_state:
                speedrun_deadline += loader.delay
            elif door_wait.phase in ('saved', 'renew_sent'):
                door_wait.deadline += loader.delay
                door_wait.button = None  # 见过加载就不再补点保留进度或续订
            if pause:
                pause.loaded(loader.delay)
        taken = monotonic()
        battle = battle_view(frame, hit)
        if battle == 'missing':
            if missing_since is None:
                task.info_set('旅馆复核', '等待确认简化模式，暂不出招')
            missing_since = taken if missing_since is None or gate.resumed else missing_since
            if taken - missing_since >= 5:
                battle_mode.simple_seen(task, native, seen=False)
                return stop('未确认简化战斗界面，未发送战斗按键。请先开启简化模式。位置在「设置 → 战斗 → 操作模式」。')
            previous = None
            task.sleep(.12)
            continue
        missing_since = None
        # 找门途中被挤进下一间、没看着走过门时，开打前仍要读房号。
        cards = None if battle else hotel_cards.picking(frame, task)  # 选牌页没有房号，也不会有别的停止原因
        raw, tier = ((None, None) if cards or battle and (not run.door_walked or run.next_room)
                     else hotel_door.room_evidence(frame, task))
        # 「最高」要在登记页才看得到解锁到哪档。人已经在房间里时没得选，连续两次读到同一难度就接着这一局。
        if expected is None and raw and tier:
            if room_tier == (raw, tier):
                expected = tier
                task.info_set('旅馆目标难度', f'{tier}（接着房间里的这一局）')
            room_tier = raw, tier
        # 中途接手必须在同一房号连续核实难度；登记后暂时漏读可沿用已复核的目标。
        if raw and expected and tier == expected and last_tier_room == raw:
            authorized = True
        last_tier_room = raw if expected and tier == expected else None
        before = run.room
        if door_wait.observe(raw, battle):
            loader.reset()
            turns, last_corner = 0, None
            room = run.room
            walked_in = bool(before)
            pending_raw_names = None
            card_teleporting = card_left_todo = False
            wagon_entering = wagon_left_prompt = False
            entry_sent.clear()
            entry_stage = 0
            in_shop_room = shop_wait or door_kind == '补给门'
            check_shop = door_kind is None and not in_shop_room
            if in_shop_room:
                task.info_set('旅馆补给', '先回血，再看能买什么')
            supplied = False
            reward_misses = 0
            reward_done = room in receipt.claimed
            reward_seen = reward_scanned = False
            cleared_frames = 0
            in_fourth_elite = room == (5, 12) and door_kind == '精英门'
            door_kind = None
            if not run.sent:
                retries.clear()
                last_sent.clear()
            changed = monotonic()
            if raw:
                at_level(hotel_door.room_level(frame, task))
            task.info_set('旅馆房间', f'{room[0]}/{room[1]}')
            team.entered_room(None if battle else frame)

        if raw and raw == run.room and raw not in receipt.won and (raw == (5, 12) or raw[0] == raw[1]):
            # 开打前这里写「与目标交互后开启战斗」，打赢后才换成选门或退房提示、出现领奖那一行。
            # 刚打过、换了提示、有领奖那一行，三样里有两样才算；提示可能被门名盖住。
            chest = hotel_special.reward_hud_visible(frame, task)
            over = sum(('旅馆战斗' in run.sent, chest, bool(
                hotel_door.room_prompt(frame, task, progress=raw)
                or hotel_special.checkout_prompt(frame, task)))) >= 2
            cleared_frames = cleared_frames+1 if over else 0
            if cleared_frames >= 2:
                win(raw)
                # 从这间房里启动时没经过精英门，凭「消耗精力换取奖励」认出精英房
                in_fourth_elite |= raw == (5, 12) and chest

        if leaving:
            outside_frames = (outside_frames+1 if raw is None and hotel_entry.outside_run(frame, task, hit) else 0)
            if outside_frames >= 2:
                receipt.left = True
                if receipt.complete and receipt.collect_free:
                    note = hotel_free.collect(task, native, journal, lambda: sample()[0], guard)
                    chest = f'住宿激励已领取 {len(receipt.claimed)} 次。' if receipt.claimed else ''
                    return f'旅馆已完成，{note}。{chest}'
                return leaving
            if monotonic() > leave_deadline:
                return stop('已点击退出结算，未确认回到旅馆或大世界，本局不计入完成。')
            again = hotel_special.abort_summary_exit(frame, task) or hotel_special.summary_exit(frame, task)
            if again and not loader.spent and leave_clicks < 3 and monotonic()-leave_clicked >= 3.:
                native.click_client('hotel_'+again[0], again[1], guard)
                leave_clicks, leave_clicked = leave_clicks+1, monotonic()
            task.sleep(.18)
            continue

        if pause:
            problem = wait_pause(frame, raw, tier, cards, battle)
            if problem:
                return problem
            continue

        if speedrun_state is not None:
            if monotonic() > speedrun_deadline:
                return stop('四层速刷退出超时，已停止输入。')
            now = monotonic()
            if speedrun_state == 'quit_sent':
                exit_btn = (hotel_special.abort_summary_exit(frame, task)
                            or hotel_special.summary_exit(frame, task, run.room)
                            or hotel_special.summary_exit(frame, task))
                if exit_btn and now - speedrun_last_action >= .6:
                    native.click_client('hotel_四层速刷退出', exit_btn[1], guard)
                    task.info_set('旅馆操作', '四层速刷退出结算页')
                    leave(f'四层速刷完成：{receipt.short or "已按设置处理奖励"}，已退出结算页。')
                    continue
                if not speedrun_confirmed:
                    conf = hotel_special.quit_confirm_action(frame, task)
                    if conf and now - speedrun_last_action >= .6:
                        def before_confirm():
                            guard()
                            if getattr(native, 'point', None) is not None:
                                fresh, _ = sample()
                                if not _same_target(conf, hotel_special.quit_confirm_action(fresh, task)):
                                    raise _ChangedBeforeClick
                                guard()
                        try:
                            native.click_client('hotel_确认退出战斗', conf[1], before_confirm)
                        except _ChangedBeforeClick:
                            continue
                        speedrun_confirmed = True
                        speedrun_last_action = now
                        task.info_set('旅馆速刷', '已确认退出战斗，等待结算或返回大厅')
                        task.sleep(.45)
                        continue
                elif raw is None and hotel_entry.outside_run(frame, task, hit):
                    leave(f'四层速刷完成：{receipt.short or "已按设置处理奖励"}，已退出。')
                task.sleep(.18)
                continue

        if door_wait.phase:
            diagnose('保留进度重进', raw, tier=tier)
            decision = door_wait.reenter(monotonic, frame, task, raw, level or chosen, expected)
            if decision.stop:
                return stop(decision.stop)
            if decision.action:
                label, point = decision.action
                native.click_client('hotel_'+label, point, guard)
                door_wait.last_action = monotonic()
                if door_wait.phase == 'renew_sent' and not door_wait.retries:
                    loader.reset()
            if decision.resume:
                walked_in = False
                door_kind = previous = last_problem = None
                changed = monotonic()
            if decision.status:
                task.info_set('旅馆重进', decision.status)
            task.sleep(decision.delay)
            continue

        loading = ((registered and not run.room) or (run.door_walked and raw is None)
                   or card_teleporting or wagon_entering)
        decision = door_wait.step(monotonic, raw, changed, loading, player_pressing,
                                  lambda: hotel_entry.outside_run(frame, task, hit))
        if decision.stop:
            return stop(decision.stop)
        if decision.resume:
            go_on()
        # 一直没有进展就停。走向门的路上另有时限，走完重新计时。
        if decision.timeout:
            if cards or ((skipped_buff or run.pending_card) and not raw and not battle):
                return stop('选牌页没有进展，已停止输入。')
            if shop_wait:
                return stop('退出补给商店后未核实房号和选门提示，未重复按 Esc。')
            if wagon_entering and not run.room:
                if retries.get('进入希尔伯特旅馆', 0) > 0:
                    return stop(f'已尝试进入希尔伯特旅馆（重试 {retries["进入希尔伯特旅馆"]}/3），未核实加载完成或旅馆大厅，已停止按键。')
                return stop('已按 F 进入希尔伯特旅馆，未核实加载完成或旅馆大厅，未重复按键。')
            if card_teleporting and not run.room:
                if retries.get('点击希尔伯特旅馆卡片', 0) > 0:
                    return stop(f'已尝试点击希尔伯特旅馆卡片（重试 {retries["点击希尔伯特旅馆卡片"]}/3），未核实传送到达马车或旅馆大厅，已停止点击。')
                return stop('已点击希尔伯特旅馆卡片，未核实传送到达马车或旅馆大厅，未重复点击。')
            if kept is not None and not (registered or authorized):
                return stop(NO_RETURN)
            if registered and not run.room:
                if retries.get(check_in):
                    return stop('已点击并重试登记入住，仍未核实房间进度，已停止输入。')
                return stop('已点击登记入住，未核实房间进度，未重复提交。')
            if run.room and raw == run.room and not authorized and tier is None:
                return stop('读不清左上角的旅馆难度。请稍微转动视角或走一步，再启动任务。')
            if run.room and run.room[0] == run.room[1]:
                return stop('已读到末房，未核实成功结算或领奖。请检查当前界面。')
            if run.room and expected is None:
                return stop('房间内无法核实最高已解锁档，请从旅馆大厅或登记页启动。')
            if run.room and not authorized:
                return stop(f'未确认旅馆难度 {expected}。请从旅馆大厅或显示房间进度和难度的页面启动。')
            # 人还站在这间房里、只是走不下去时，存好进度重进一次；不认识的页面不按 Esc。
            reason = door_wait.timeout_reason(raw)
            if reason and try_reenter(reason):
                continue
            if not run.room and last_entry is None:
                return stop('没有认出现在停在哪个画面，去不了旅馆，已停止。请回到大世界再启动。')
            message = '未确认旅馆下一步，已停止输入。请检查当前界面。'
            if run.room and wait_by_hand(message):
                continue
            return stop(message)

        reason = None if battle else stop_reason(frame, raw, tier, cards)
        if reason and reason not in (hotel_special.SOUVENIR_STOP, hotel_special.SHOP_PAGE):
            if reason == last_problem:
                return stop(reason)
            last_problem = reason
            previous = None
            task.sleep(.12)
            continue
        last_problem = None
        if shop_wait:
            if (reason is None and authorized and raw and raw == run.room
                    and (hotel_door.room_prompt(frame, task, progress=raw, allow_reward_line=True)
                         or exit_visible(frame, raw))):
                shop_wait = False
                in_shop_room = True
                task.info_set('旅馆补给', '已回到旅馆选门画面，继续寻门')
            else:
                previous = None
                task.sleep(.12)
                continue

        if battle == 'on' and not (run.room or registered or hotel_page):
            # 别处的计时战斗也是这个画面，先不接管。只有旅馆的暂停页有「保留进度」，按一次 Esc 看看；没看到也不再按。
            seen = signature_for(frame, None, None, LOOK_PAUSE)
            if previous == seen and not pause_looked:
                pause_looked = True
                task.info_set('旅馆复核', '还不知道这场战斗在不在旅馆里，按 Esc 看一眼暂停页；看不到就先等它打完')
                native.send_reward_esc(guard)
            previous = seen
            task.sleep(.12)
            continue
        if battle == 'soon':
            previous = None
            task.sleep(.03)
            continue
        action = ('旅馆战斗', 'combat') if battle else propose(frame, hit, raw, reason, tier)
        hotel_page = hotel_page or bool(cards or reason) or action in (RESUME, hotel_special.CATALYST_REFORGE)
        if roster_ready_msg:
            return stop(roster_ready_msg)
        if (task.config.get(hotel_special.CFG_FOUR_FLOOR, False)
                and run.room == (5, 12) and in_fourth_elite
                and run.room in receipt.won and not run.pending_card
                and not run.door_walked and not reason and speedrun_state is None):
            if ((reward_done or not claim_on)
                    and (not action or action in (NEXT_DOOR, hotel_special.BLANK_CONTINUE, hotel_special.BONUS_CONTINUE))):
                speedrun_state = 'pause'
                pause = PauseWait(monotonic(), hotel_special.pause_quit_action)
                previous = None
                task.info_set('旅馆速刷', '第四层精英已击败且奖励已按设置处理，准备退出本局')
                problem = wait_pause(frame, raw, tier, cards)
                if problem:
                    return problem
                continue
        # 按钮暂时读不出时，选牌标题还在就仍是同一页。
        page = cards or (action and action[0][2:])
        if page != confirmed_buff:
            confirmed_buff = None
        if page != skipped_buff:
            skipped_buff = None
        if confirming and (not action or action[0] != confirming):
            confirming = None  # 页面变过，那次 F 收到了
        if door_wait.waiting(action):
            previous = None
            sleep(decision.delay)
            continue
        if not action:
            corner = read_corner(frame, raw, tier, last_corner)
            previous = None
            misses += 1
            if misses == 3:
                stage = last_entry_reject or (
                    f'等待{run.pending_card[0]}的确认按钮亮起' if run.pending_card else
                    f'等待{cards}选牌页稳定' if cards else
                    '等待旅馆加载与入场动画' if wagon_entering else
                    '等待旅馆传送完成' if card_teleporting else
                    '等待房间进度' if loading else '等待页面稳定'
                )
                if run.room:
                    stage += f'，第 {run.room[0]}/{run.room[1]} 间'
                if tier:
                    stage += f'，难度 {tier}'
                task.info_set('旅馆复核', stage)
            task.sleep(.12)
            continue
        misses = 0
        label, target = action
        checkout_move = isinstance(target,str) and target.startswith('checkout_')
        reward_move = isinstance(target,str) and target.startswith('reward_')
        move = target in ('door', 'supply', 'start', 'event') or checkout_move or reward_move
        pending_battle = target == 'combat' and (run.door_walked or not run.room) and not run.provisional
        signature = signature_for(frame, raw, tier, action)
        buff_kind = (label[2:] if label.startswith(('选择', '确认'))
                     and label[2:] in hotel_cards.BUFF_KINDS else None)
        card_action = bool(buff_kind) or label[2:] == '纪念品'
        track_once = (run.room is not None or buff_kind is not None or target == 'combat') and not move
        next_group = (buff_kind and label.startswith('选择')
                      and '确认' + label[2:] in run.sent)
        if next_group and not run.new_buff_group(buff_kind, signature[3], confirmed_buff != buff_kind):
            if skipped_buff != buff_kind:
                groups = ['/'.join(names or ('没读到',)) for names in (*run.buff_groups.get(buff_kind, ()), signature[3])]
                task.log_info(f'旅馆选牌：未确认是新一组{buff_kind}，暂不重复选择。{" → ".join(groups)}')
                task.info_set('旅馆复核', f'等待确认是新一组{buff_kind}，暂不重复选牌')
                skipped_buff, skipped_at = buff_kind, monotonic()
            # 选中的牌不会自己变回没选：牌名没读到或几组差不多时，一直停在没选的页面就是新的一组。
            if (monotonic()-skipped_at < GROUP_WAIT
                    or waited_groups.get((run.room, buff_kind), 0) >= MAX_WAITED_GROUPS):
                previous = None
                task.sleep(.12)
                continue
        label_stage = None if run.room else _entry_stage_for(label)
        register_retry = registered and not run.room and label == check_in
        click_point = (
            REGISTER_FALLBACK_POINT
            if (register_retry and target == (1518, 988)
                and retries.get(label, 0) >= 1 and not register_fallback_blocked)
            else target
        )
        repeated = (
            (track_once and not pending_battle and label in run.sent)
            or (not run.room and (
                (label_stage is not None and label in entry_sent)
                or (label_stage is None and last_entry and label == last_entry[0])
            ))
        )
        # 只重试明确仍停在原页的无消费操作。选牌页按键没被收到时补按；其余确认、返回不可重复派发；
        # 传送与入场加载期间严禁重复点击或连按 F；
        # 登记和续订仅在长时间仍确认停留在原来那一页时受限重试。
        retryable = (label in ('打开主菜单', '打开待办事项', '切换希尔伯特旅馆页签', RESUME[0],
                               *hotel_entry.OPEN_LEVEL, hotel_free.CLOSE_WEEKLY[0], '开启旅馆战斗', '电话开启随机事件',
                               '清空编队', '领取宝箱奖励')
                     or (label == '点击希尔伯特旅馆卡片' and not card_left_todo)
                     or (label == '进入希尔伯特旅馆' and not wagon_left_prompt)
                     or (card_action and (label.startswith('选择') or label == confirming))
                     or label.startswith(('电话对白·', '选择难度', '上阵', '撤下', '选中', hotel_entry.NO_TEAM)))
        retry_limit = REGISTER_MAX_RETRIES if register_retry else 3
        retry_cooldown = (
            REGISTER_RETRY_WAIT if register_retry else
            KEY_WAIT if card_action else
            6.0 if label == '点击希尔伯特旅馆卡片' else
            4.0 if label == '进入希尔伯特旅馆' else
            2.0
        )
        if label.startswith('事件对白·推进') or action == hotel_entry.LEAVE_PAGE:
            # 同一 NPC 往往连续讲多句台词，只要未进选项/结算，每次按正常点击推进，不按去重吞掉。
            # 页面也会一层套一层，退几层另有上限。
            track_once = False
            repeated = False
        elif label in POPUPS:
            # 连续弹出一堆升级/进化/重塑/奖励提示时允许重复确认或点空白关闭，仅保留 0.8s 冷却避免连点穿层。
            track_once = False
            repeated = False
            if monotonic() - last_sent.get(label, 0.) < .8:
                previous = None
                task.sleep(.12)
                continue
        if (label in hotel_entry.OPEN_LEVEL and repeated and retries.get(label, 0) >= retry_limit
                and monotonic() - last_sent[label] >= 10.):  # 慢的电脑打开登记页要好几秒
            return stop(f'点了几次「{label[2:]}」都没有打开。请先在游戏里点一下，看看是不是还没解锁。')
        stable = _same_step(previous, signature)
        if not stable and taken-changed >= 5 and reported_wait != changed:
            reported_wait = changed
            task.info_set('旅馆复核', f'等待「{label}」后的画面变化' if repeated else f'等待再次确认「{label}」')
        if repeated and not next_group and (
                loader.spent or (not retryable and not register_retry)
                or retries.get(label, 0) >= retry_limit
                or monotonic() - last_sent[label] < retry_cooldown):
            previous = None
            task.sleep(.12)
            continue
        if not stable:
            saw_shop = action == NEXT_DOOR and shop_visible(frame)
            if saw_shop is None:
                previous = None
                task.sleep(.09)
                continue
            if move:
                diagnose('动作尚未连续两帧一致', raw, tier=tier,
                         detail=f'上一帧={previous[2] if previous else None}，本帧={action}')
            previous = signature
            task.sleep(.09)
            continue
        previous = None

        # 直接用核对选门提示的两帧。刚进门时标记还在陆续显示，两帧说法不同就重看；再往后只有一帧看到，照常走门。
        if action == NEXT_DOOR:
            shop = shop_visible(frame)
            if shop is None or shop != saw_shop and taken-changed < MARK_SECONDS:
                task.sleep(.09)
                continue
            if shop and saw_shop:
                in_shop_room = True
                label, target = SUPPLY
                task.info_set('旅馆补给', '看到餐桌或补给商人，先回血，再看能买什么')
            check_shop = False

        registration = label_stage == 7 or label == '续订客房'
        if not run.room and not registered and check_mode and (label_stage in (1, 2, 5)  # 5：就站在马车旁边
                or not known_simple and (label_stage == 6 or registration)):
            if not battle_mode.available():
                return '缺少简化战斗设置模板，未进入旅馆。'
            if label_stage == 6 or registration:
                if registration:
                    at_level(hotel_entry.page_level(frame, task))
                    kept = label == '续订客房'
                    check_perks = False
                # 只用右上角返回，离开续订页会保留进度，不点「终止并结算」。
                task.info_set('旅馆操作', '返回大世界检查简化模式，离开续订页会保留本局进度' if kept else '返回大世界检查简化模式')
                go_home.HomeRun(task, native, lease, journal, leave=False).run()
            battle_mode.ensure_simple(task, native, lease, journal)
            reset_entry()
            check_mode = False
            changed = monotonic()
            continue

        # 连续两帧已核对目标。走路用当前帧直接执行，避免第三轮 OCR 抖动丢帧。
        current = frame
        matcher = hit
        if not move and target != 'combat':
            current, matcher = sample()
            cards = hotel_cards.picking(current, task)
            current_raw, current_tier = (None, None) if cards else hotel_door.room_evidence(current, task)
            current_reason = stop_reason(current, current_raw, current_tier, cards)
            latest = propose(current, matcher, current_raw, current_reason, current_tier) if current_reason == reason else None
            if not _same_step(signature, signature_for(current, current_raw, current_tier, latest)):
                run.candidate = current_raw
                task.sleep(.12)
                continue
            action = latest
            label, target = action
        guard()
        if registration and kept is not None and (hotel_entry.page_level(current, task) != level or kept != (label == '续订客房')):
            return stop(NO_RETURN)
        if door_wait.by_hand:  # 开打了或弹出了能处理的页面，玩家也松了手：不再等
            go_on()

        if check_perks and is_real_frame(current):
            in_lobby = label in hotel_entry.OPEN_LEVEL
            # 退房后也可能直接落在登记页。只从同一层级的空房登记页返回，不碰续订。
            back = receipt.between_rounds and label_stage == 7 and hotel_free._difficulty(current, task) == chosen
            if in_lobby or back:
                check_perks = False
            if back or in_lobby and hotel_perks.dot(current) is not False:
                card_teleporting = wagon_entering = False
                receipt.perks_failed = not hotel_perks.allocate(
                    task, native, journal, current, lambda: sample()[0], guard, chosen if back else None)
                changed = monotonic()
                continue  # 回到大厅重新核对层级，不能沿用加点前的画面

        if target == 'combat':
            if not prepared:
                def find(name, *args):
                    return matcher('combat_'+name, *args)
                mode = battle_mode.classify(matcher, simple=lambda: fight_icon.simple_mode(current),
                                            e_key=lambda: hotel_fight.extra_e_key(current, find))
                if not mode or mode[0] != 'in_combat':
                    task.sleep(.12)
                    continue
                prepared = True
            if pending_battle:
                run.begin_provisional()
                retries.clear()
                last_sent.clear()
            # 子循环还会自行重新核对战斗 HUD，再开始按键。
            if not retries.get('恢复旅馆战斗'):
                support = hotel_support.Support(task.config, support)
            result = combat.run_combat(task, native, lease, journal, player=hotel_fight.RoomPlayer(boss, task, support))
            task.info_set('战斗结果', f'{result}，支援技 {support.count} 次')
            # 子循环超时不等于战斗已结束。仅允许本房重新核实两帧 HUD 后接回一次。
            if result == hotel_fight.HUD_TIMEOUT and not retries.get('恢复旅馆战斗'):
                retries['恢复旅馆战斗'] = 1
                changed = monotonic()
                task.info_set('旅馆复核', '战斗画面超时，等待重新核实战斗或战后页面')
                task.sleep(.12)
                continue
        elif target == 'esc':
            native.send_reward_esc(guard)
            if action == LEAVE_PAUSE:
                return stop(NOT_HOTEL)
            if action == hotel_entry.LEAVE_PAGE:
                pages_closed += 1
                page_since = None
                entry_stage = 0  # 退出来重新走一遍，之前点过的都可以再点
                entry_sent.clear()
            if action == hotel_special.SHOP_EXIT:
                shop_wait = True
                previous = None
                task.info_set('旅馆补给', '已按一次 Esc，等待房号和选门提示，不购买')
        elif reward_move:
            if target == 'reward_claim':
                spent, problem = hotel_reward.claim_once(
                    task, native, journal, lambda: sample(window_guard)[0], window_guard)
                if spent is None and hotel_reward.decline(task, native, lambda: sample(window_guard)[0], window_guard):
                    reward_done, receipt.short = True, problem
                    changed = monotonic()
                    task.info_set('旅馆奖励', problem+'，继续往下走')
                    continue
                if problem:
                    return stop(problem)
                reward_done = True
                receipt.claimed[run.room] = spent
                changed = monotonic()
                task.info_set('旅馆奖励', f'{run.room[0]}/{run.room[1]} 住宿激励已领取，费用为 {spent} 精力')
                continue
            if target == 'reward_none':
                reward_done = True
                receipt.skipped.add(run.room)
                changed = monotonic()
                if reward_scanned:
                    task.log_info(label)
                task.info_set('旅馆奖励', label if reward_scanned else label+'，继续流程')
                continue
            search = ChestSearch() if target == 'reward_search' else None
            if not reach('住宿激励', lambda frame: hotel_special.reward_interact_action(frame, task), walker=search):
                if search and search.done is search.unseen:
                    reward_scanned = True  # 回到主循环，重新核对房号和选门或退房提示
                    changed = monotonic()
                    continue
                if search and search.found:
                    reward_seen = True
                if try_reenter('没有走到住宿激励宝箱旁'):
                    continue
                return stop(f'没有走到住宿激励宝箱旁（{missed}），未领奖，已停在本局。')
            reward_seen = True
            sent('领取宝箱奖励')
            wait_for(lambda frame: hotel_reward.popup(frame, task), 2.5)
            changed = monotonic()
            continue
        elif checkout_move:
            if not reach('退房离店', lambda frame: hotel_special.checkout_action(frame, task) == ('退房离店', 'f')):
                return stop(f'没有走到退房离店旁（{missed}），已停在末房。')
            if wait_for(lambda frame: (hotel_special.summary_exit(frame, task, run.room)
                                       or hotel_special.blank_overlay_action(frame, task)), 6.):
                sent('退房离店')
            changed = monotonic()
            continue
        elif target == 'start':
            task.info_set('旅馆操作', label)
            if not reach(START, lambda frame: hotel_entry.room_start(frame, task)):
                if try_reenter('没有走到开启战斗的沙漏旁'):
                    continue
                return stop(f'没有走到开启战斗的沙漏旁（{missed}），已停在本局。')
            sent('开启旅馆战斗')
            changed = monotonic()
            continue
        elif target == 'no_team':
            return stop(f'难度 {label.removeprefix(hotel_entry.NO_TEAM)} 还没有配队，「旅馆自动选人」又是关着的。')
        elif target == 'supply':
            supplied = True
            task.info_set('旅馆操作', label)
            supply()
            changed = monotonic()
            continue
        elif target == 'event':
            task.info_set('旅馆操作', label)
            if reach(EVENT, lambda frame: hotel_special.event_target(frame, task) == hotel_special.EVENT_START):
                sent('电话开启随机事件')
                changed = monotonic()
            elif '电话开启随机事件' not in run.sent:  # 按过 F 的，没走到多半是对白出来了
                if try_reenter('没有走到随机事件旁'):
                    continue
                return stop(f'没有走到随机事件旁（{missed}），已停在本局。')
            continue
        elif target == 'f':
            native.activity_keys(('f',), .06, guard)
            if label == '进入希尔伯特旅馆':
                card_teleporting = card_left_todo = False
                wagon_entering = True
                wagon_left_prompt = False
        elif target == 'door':
            if not door_wait.can_walk():
                message = '几次走过门口仍在原来的房间，已停下。'
                if try_reenter('几次走过门口仍在原来的房间') or wait_by_hand(message):
                    continue
                return stop(message)
            task.info_set('旅馆操作', label)
            end = walk()
            changed = monotonic()
            if run.passed or try_reenter(end.reason) or wait_by_hand(end.reason):
                continue  # 走过去后马上取新画面，下一间可能一进门就开打
            frame, _ = sample()
            return stop(end.reason)
        elif isinstance(target, tuple):
            registering = label.startswith('登记入住难度')
            arranging = label.startswith(hotel_entry.NO_TEAM)
            renewing = label == '续订客房'
            roster_submitting = label == '选人登记入住'
            group_names = hotel_cards.group_names(current, task, buff_kind) if buff_kind else None
            if (buff_kind and label.startswith('确认') and run.pending_names and group_names
                    and run.pending_names != group_names):
                previous = None  # 类型相同但牌面已变，不在新一组上补按旧的确认。
                task.sleep(.12)
                continue
            def before_click():
                guard()
                if action in (hotel_special.EVENT_CONTINUE, hotel_special.BONUS_CONTINUE, hotel_special.BLANK_CONTINUE) and getattr(native, 'point', None) is not None:
                    fresh, _ = sample()
                    room_now, tier_now = hotel_door.room_evidence(fresh,task)
                    if stop_reason(fresh,room_now,tier_now) or room_now != raw or event_overlay(fresh,room_now) != action:
                        raise _ChangedBeforeClick
                    guard()
                if action == hotel_special.SUMMARY_EXIT and getattr(native, 'point', None) is not None:
                    fresh, _ = sample()
                    if hotel_special.summary_exit(fresh,task,run.room) != action:
                        raise _ChangedBeforeClick
                    guard()
                if label.startswith(('电话对白·', '事件对白·', '事件选项·')) and getattr(native, 'point', None) is not None:
                    fresh, _ = sample()
                    if (hotel_special.stop_reason(fresh,task) or not _same_target(action,
                            hotel_special.phone_dialogue(fresh, task, run.room, begun=event_room == run.room))):
                        raise _ChangedBeforeClick
                    guard()
                if card_action and getattr(native, 'point', None) is not None:
                    fresh, _ = sample()
                    if (free_choice(fresh, hotel_special.stop_reason(fresh, task)) != action
                            or (next_group and hotel_cards.group_names(fresh, task, buff_kind) != signature[3])):
                        raise _ChangedBeforeClick
                    guard()
                if ((registering or arranging or renewing or label in _ENTRY_JITTER_LABELS)
                        and getattr(native, 'point', None) is not None):
                    fresh, matches = sample()
                    latest_entry = entry_action(fresh, matches)
                    if not latest_entry or latest_entry[0] != label:
                        raise _ChangedBeforeClick
                    if registration and kept is not None and hotel_entry.page_level(fresh, task) != level:
                        raise _ChangedBeforeClick
                    if label not in _ENTRY_JITTER_LABELS and latest_entry != action:
                        raise _ChangedBeforeClick
                    if (label in _ENTRY_JITTER_LABELS
                            and (not isinstance(latest_entry[1], tuple)
                                 or any(abs(x - y) > 8 for x, y in zip(latest_entry[1], target)))):
                        raise _ChangedBeforeClick
                    guard()
                if (roster_submitting or label == '清空编队' and team.chosen) and getattr(native, 'point', None) is not None:
                    fresh, _ = sample()
                    fresh_dec = hotel_roster.roster_action(fresh, task, recognizer=get_char_recog())
                    if not fresh_dec or fresh_dec.action != action:
                        raise _ChangedBeforeClick
                    guard()
            try:
                if card_action and label.startswith('选择'):
                    # 目标已连续复核三帧。用槽位快捷键，避免移鼠触发金边动画。
                    centers = hotel_special.SOUVENIR_CENTERS if label == '选择纪念品' else hotel_cards.CARD_CENTERS
                    slot = centers.index(target) + 1
                    native.activity_keys((str(slot),), .06, guard)
                elif card_action and label.startswith('确认'):
                    # 第三帧已核实 F 确认、空费用栏和上次选中的卡位。避免悬停改变金底。
                    native.activity_keys(('f',), .06, guard)
                else:
                    native.click_client('hotel_'+label, click_point, before_click)
            except _ChangedBeforeClick:
                if register_retry and click_point == REGISTER_FALLBACK_POINT:
                    register_fallback_blocked = True
                register_stuck_frames = 0
                task.info_set('旅馆复核', '页面或目标发生变化，未点击，重新识别')
                task.sleep(.12)
                continue
            if action == hotel_special.SUMMARY_EXIT:
                task.info_set('旅馆操作',label)
                if run.room not in receipt.won and '旅馆战斗' not in run.sent:
                    receipt.skipped.add(run.room)  # 接手时末房早打完了，也没见到宝箱：这一局没有要领的
                win(run.room)
                leave(('已点击退房结算页退出，未操作奖励或重新挑战。' if not receipt.claimed else
                       f'已点击退房结算页退出，住宿激励已领取 {len(receipt.claimed)} 次，未重新挑战。')
                      + (receipt.short and receipt.short+'。'))
                continue
            def _raw_card_names(frame, kind):
                titles = hotel_cards.card_names(frame, task, kind)
                if (titles and len(titles) == 3
                        and all(isinstance(s, str) and len(s.strip()) >= 2 for s in titles)
                        and len({s.strip() for s in titles}) == 3):
                    return tuple(s.strip() for s in titles)
                return None

            if card_action:
                if not repeated:
                    retries.pop(label, None)
                if label.startswith('选择'):
                    run.pending_card = label[2:], target[0]
                    run.pending_names = group_names
                    pending_raw_names = None if (not buff_kind or group_names) else _raw_card_names(current, buff_kind)
                    run.pending_choice = getattr(task, '_hotel_last_choice', None)
                    columns = (tuple(x for x, _ in hotel_special.SOUVENIR_CENTERS)
                               if label == '选择纪念品' else hotel_cards.CLICK_X)
                    task.info_set('旅馆选牌', f'{label[2:]} 第 {columns.index(target[0]) + 1} 张')
                elif not repeated:
                    confirming = label
                    if buff_kind:
                        confirmed_buff = buff_kind
                        recorded = group_names or run.pending_names or _raw_card_names(current, buff_kind) or pending_raw_names
                        run.buff_groups.setdefault(buff_kind, []).append(recorded)
                    pending_raw_names = None
                    # 只用已成功执行的选择，不用中间 OCR 过渡帧留下的候选。
                    task._hotel_last_choice = run.pending_choice
                    owned.update(run.pending_choice[2:] if run.pending_choice else ())
                    picked_tags.extend(hotel_strategy.consume_selection_tags(task, run.pending_card))
                    run.pending_card = run.pending_names = run.pending_choice = None
            if label.startswith(('电话对白·', '事件对白·', '事件选项·')):
                event_room = run.room
            if label == '点击希尔伯特旅馆卡片':
                card_teleporting = True
                card_left_todo = False
                wagon_entering = wagon_left_prompt = False
            if label in hotel_entry.OPEN_LEVEL or registering or renewing or roster_submitting:
                card_teleporting = card_left_todo = False
                wagon_entering = wagon_left_prompt = False
            if not run.room:
                at_level(hotel_entry.page_level(current, task))
            if registering or renewing:
                team.read_tier(current)
            if registering or roster_submitting:
                team.fresh = True
            if registering or renewing or roster_submitting:
                check_in = label
            if arranging:
                expected = label.removeprefix(hotel_entry.NO_TEAM)
                authorized = True
                hotel_roster.start_picking(current, task)
                task.info_set('旅馆目标难度', expected)
            elif registering:
                expected = label.removeprefix('登记入住难度')
                registered = authorized = True
                register_stuck_frames = 0
                if not repeated:
                    task.info_set('旅馆目标难度', expected)
            elif renewing:
                tier_hit = hotel_entry.renew_tier(current, task)
                if tier_hit:
                    expected = tier_hit
                    task.info_set('旅馆目标难度', expected)
                registered = authorized = True
                register_stuck_frames = 0
            if roster_submitting:
                registered = roster_registered = True
            if next_group:
                run.sent.discard('确认' + label[2:])
                repeated = False
                if skipped_buff == buff_kind:
                    waited_groups[run.room, buff_kind] = waited_groups.get((run.room, buff_kind), 0)+1
        else:
            return stop('未确认旅馆操作。')

        if track_once:
            run.sent.add(label)
        elif not run.room and label not in POPUPS:
            last_entry = action
            if label_stage is not None:
                entry_sent.add(label)
                if label_stage > entry_stage:
                    # 仅在确认实际推进到新导航阶段后，清理已完成前置阶段的重试状态。
                    for old_label in tuple(entry_sent):
                        old_stage = _entry_stage_for(old_label)
                        if old_stage is not None and old_stage < label_stage:
                            entry_sent.discard(old_label)
                            retries.pop(old_label, None)
                            last_sent.pop(old_label, None)
                    entry_stage = label_stage
        task.info_set('旅馆操作', label)
        if not move:
            last_sent[label] = monotonic()
            if repeated:
                retries[label] = retries.get(label, 0) + 1
                detail = f'{label} {retries[label]}/{retry_limit}'
                if register_retry:
                    detail += f'（{click_point[0]},{click_point[1]}）'
                task.info_set('旅馆重试', detail)
            else:
                changed = last_sent[label]
                loader.reset()
        task.sleep(.12 if move else .20)
