# silverpalace-auto 移植说明

感谢 Gloaming02 开源 [silverpalace-auto](https://github.com/Gloaming02/silverpalace-auto)。ok-sp 的红藤秘弈和咖啡工坊使用了该项目的部分代码。下表列出源码注释中记录的上游版本及相应实现。

| 功能 | 上游版本与来源 | ok-sp 中的位置 |
| --- | --- | --- |
| 红藤秘弈选牌、评分、规划与商店策略 | [`cb9afc49`](https://github.com/Gloaming02/silverpalace-auto/tree/cb9afc49b2a3a82a46810cbf821d21b014a68244) 的 `pilot.py`、`planner.py`、`score.py`、`market.py` 等 | [选牌与成长](../src/daily_flow/modules/vine_plan.py)、[策略模块](../src/daily_flow/vine_engine/) |
| 红藤秘弈画面识别 | [`cb9afc49` 的 recog.py](https://github.com/Gloaming02/silverpalace-auto/blob/cb9afc49b2a3a82a46810cbf821d21b014a68244/recog.py) | [画面识别](../src/daily_flow/modules/vine_recog.py) |
| 红藤秘弈试验策略、目标检查和换卡界面 | [`4adeadae`](https://github.com/Gloaming02/silverpalace-auto/tree/4adeadae3c4447825361ec185c0d352c5e1f01ca) 的 `es_play.py`、`es_value.py`、`target_guard.py`，换卡布局参考 `es_shop.py` | [策略模块](../src/daily_flow/vine_engine/)、[换卡流程](../src/daily_flow/modules/vine_sale.py) |
| 咖啡工坊经营、订单与奖励流程 | [`cb9afc49` 的 coffee/coffee.py](https://github.com/Gloaming02/silverpalace-auto/blob/cb9afc49b2a3a82a46810cbf821d21b014a68244/coffee/coffee.py) | [经营](../src/daily_flow/modules/coffee_business.py)、[订单](../src/daily_flow/modules/coffee_order.py)、[奖励](../src/daily_flow/modules/coffee_reward.py) |

ok-sp 将选牌与评分逻辑放在独立的策略模块中，画面识别、输入和奖励核验由各玩法接入。具体操作及限制见[小游戏说明](activities.md)。

上游代码保留 Copyright (c) 2026 Gloaming02 和 [MIT 许可证原文](../licenses/silverpalace-auto-MIT.txt)。本项目不随包分发该项目的游戏素材。详见[版权与第三方声明](../THIRD_PARTY.md)。
