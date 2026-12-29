"""重新打开领奖页。核对时只走页面导航，退出后才交还正常的领取流程。"""

from src.daily_flow import free_claim
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.modules.reward_cycle import DriverProbe, RewardModule
from src.daily_flow.modules.reward_types import ENTRY, ESC, HOME, MENU, PC
from src.daily_flow.window_retry import INTERRUPTIONS


class Review(RewardModule):
    def __init__(self, module, match):
        self.module_id, self.title, self.mode = module.module_id, module.title, module.mode
        super().__init__(module.profile)
        self.module, self.match = module, match
        self.page_reader = module.review_reader(match)
        self.resume_pages = module.resume_pages | {MENU}
        self.probe = None

    def execute(self, task, lease, gateway, driver, read, **options):
        self.task = task
        driver.allowed_actions = {ESC, ENTRY[self.mode], *self.module.review_moves}
        self.probe = DriverProbe(driver)
        result = super().execute(task, lease, gateway, self.probe, read, **options)
        if result.navigation_only and not result.returned_home and self.probe.entered:
            result.returned_home = task._return_daily(driver, task.unchanged, world_only=True) == HOME
        return result

    def collect(self, current, counts, goto, move, claim):
        # 只重新打开页面，不调用会留记录的 move 或 claim。
        menus = {MENU, *self.module.menu_pages}
        if current.page not in menus | {HOME}:
            current = goto(current, ESC, menus | {HOME})
        if current.page == HOME:
            current = goto(current, ESC, menus)
        current = self.module.open_review(current, goto, self.match)
        if current.page not in menus:
            self.task.verify(self.module.review_reason(current, self.match))
            current = goto(current, ESC, menus | {HOME})
        if current.page in self.module.menu_pages:
            current = goto(current, 'menu_back', {MENU})
        return current, '', False


class FreeReward(RewardModule):
    menu_pages = review_moves = frozenset()

    def can_review(self, journal, record):
        if self.profile.execution_scope == PC and record.kind == self.module_id:
            match = free_claim.previous(journal, record)
            if match and self.valid_before(match):
                return match

    def claim_effect(self, before, key, task, journal, frame):
        if (self.profile.execution_scope == PC and frame is not None
                and (self.module_id, key) in free_claim.CLAIMS and before.target(key)):
            if detail := self.before_claim(before):
                return free_claim.describe(task, journal, frame, detail)
        return super().claim_effect(before, key, task, journal, frame)

    def check_pending(self, task, lease, gateway, record, add_note):
        match = self.can_review(gateway.journal, record)
        if not match:
            add_note(f'{self.title}缺少同一游戏日的账号或领取依据，无法核对上次结果。')
            return False
        review = Review(self, match)
        review_task = free_claim.ReviewTask(task, gateway.journal, match)
        result = review.run(review_task, lease, gateway)
        if not INTERRUPTIONS.hard_stop and not INTERRUPTIONS.blocked and not (review.probe and review.probe.entered):
            return False
        if not result.returned_home or INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked:
            add_note(f'核对{self.title}时未确认回到大世界，保留记录。')
            raise RuntimeError('未确认返回主界面')
        # 退出前复读变了，即使随后成功退回大世界，也不能沿用先前的判断。
        if result.status is not ModuleStatus.SKIPPED_NO_WORK:
            return False
        return review_task.settle(lease, gateway, record, add_note)

    def review_reader(self, match):
        return self.page_reader

    def valid_before(self, match):
        return True
