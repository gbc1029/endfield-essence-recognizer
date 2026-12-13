"""KEEP_RULE 模式下"保留/弃置"两个目标动作的实际点击行为。

游戏机制（实测确认）：**弃置与锁定互斥，且互为切换**——

- 已锁定的基质点「弃置」→ 变成「未锁定 + 已弃置」；
- 已弃置的基质点「锁定」→ 变成「已锁定 + 未弃置」；
- 已弃置的基质再点「弃置」→ 取消弃置。

因此"保留"（`UNDEPRECATE`）对已弃置的卡会点一次弃置按钮把状态切回来，
但**不会恢复原来的锁定状态**；"弃置"（`DEPRECATE`）对已锁定的卡会真的弃置，
同时把锁定去掉。这些行为由既有 `decide_actions` 决定，本测试把它钉死。
"""

from types import SimpleNamespace

import pytest

from endfield_essence_recognizer.core.recognition import (
    AbandonStatusLabel,
    LockStatusLabel,
    RarityLabel,
)
from endfield_essence_recognizer.core.scanner.action_logic import (
    ActionType,
    decide_actions,
)
from endfield_essence_recognizer.core.scanner.models import (
    EssenceData,
    EssenceQuality,
    EvaluationResult,
)
from endfield_essence_recognizer.game_data.models.v2 import StatType
from endfield_essence_recognizer.schemas.user_setting import Action

EVALUATION = EvaluationResult(quality=EssenceQuality.TREASURE, log_message="")

SETTING = SimpleNamespace(
    treasure_action=Action.LOCK,
    trash_action=Action.DEPRECATE,
    same_type_keep_best=False,
    same_type_treasure_limit_enabled=False,
    same_type_treasure_limit=1,
    same_type_group_mode="by_stat",
    same_type_keep_best_mode="sum",
    skip_deprecated_essence=False,
    non_five_star_high_level_only_check_attribute=True,
)


def make_data(
    abandon: AbandonStatusLabel,
    locked: LockStatusLabel,
) -> EssenceData:
    return EssenceData(
        stats=["gat_passive_attr_agi", "gat_passive_attr_atk", "gst_passive_break"],
        stat_types=[StatType.ATTRIBUTE, StatType.SECONDARY, StatType.SKILL],
        levels=[2, 2, 2],
        rarity=RarityLabel.FIVE,
        abandon_label=abandon,
        lock_label=locked,
    )


def types_of(actions) -> list[ActionType]:
    return [action.type for action in actions]


# ── 弃置 ──────────────────────────────────────────────────────


def test_deprecate_locked_card_clicks_abandon_only():
    """已锁定 + 未弃置 → 仍然会点弃置（锁定不构成保护），且不产生锁定动作。"""
    data = make_data(AbandonStatusLabel.NOT_ABANDONED, LockStatusLabel.LOCKED)

    actions = decide_actions(data, EVALUATION, SETTING, target_action=Action.DEPRECATE)

    assert types_of(actions) == [ActionType.CLICK_ABANDON]


def test_deprecate_unlocked_card_clicks_abandon_only():
    data = make_data(AbandonStatusLabel.NOT_ABANDONED, LockStatusLabel.NOT_LOCKED)

    actions = decide_actions(data, EVALUATION, SETTING, target_action=Action.DEPRECATE)

    assert types_of(actions) == [ActionType.CLICK_ABANDON]


def test_deprecate_already_deprecated_card_does_nothing():
    data = make_data(AbandonStatusLabel.ABANDONED, LockStatusLabel.NOT_LOCKED)

    actions = decide_actions(data, EVALUATION, SETTING, target_action=Action.DEPRECATE)

    assert actions == []


# ── 保留（取消弃置）──────────────────────────────────────────


def test_undeprecate_deprecated_card_clicks_abandon_only():
    """已弃置 → 点一次弃置按钮把状态切回未弃置。"""
    data = make_data(AbandonStatusLabel.ABANDONED, LockStatusLabel.NOT_LOCKED)

    actions = decide_actions(
        data, EVALUATION, SETTING, target_action=Action.UNDEPRECATE
    )

    assert types_of(actions) == [ActionType.CLICK_ABANDON]


def test_undeprecate_locked_card_does_nothing():
    """已锁定 ⇒ 必然未弃置 ⇒ 保留动作不产生任何点击（否则会白白解锁）。"""
    data = make_data(AbandonStatusLabel.NOT_ABANDONED, LockStatusLabel.LOCKED)

    actions = decide_actions(
        data, EVALUATION, SETTING, target_action=Action.UNDEPRECATE
    )

    assert actions == []


def test_undeprecate_never_locks_the_card():
    """保留动作绝不能顺手把卡锁上。"""
    for lock in (LockStatusLabel.LOCKED, LockStatusLabel.NOT_LOCKED):
        for abandon in (AbandonStatusLabel.ABANDONED, AbandonStatusLabel.NOT_ABANDONED):
            data = make_data(abandon, lock)
            actions = decide_actions(
                data, EVALUATION, SETTING, target_action=Action.UNDEPRECATE
            )
            assert ActionType.CLICK_LOCK not in types_of(actions)


def test_deprecate_never_emits_lock_action():
    """弃置动作不得额外触发锁定/解锁按钮（解锁是弃置的副作用，不需要单独点）。"""
    for lock in (LockStatusLabel.LOCKED, LockStatusLabel.NOT_LOCKED):
        data = make_data(AbandonStatusLabel.NOT_ABANDONED, lock)
        actions = decide_actions(data, EVALUATION, SETTING, target_action=Action.DEPRECATE)
        assert ActionType.CLICK_LOCK not in types_of(actions)


@pytest.mark.parametrize("target", [Action.DEPRECATE, Action.UNDEPRECATE])
def test_at_most_one_click_per_card(target):
    """每张卡最多产生一次点击，避免重复切换把状态转回去。"""
    for lock in (LockStatusLabel.LOCKED, LockStatusLabel.NOT_LOCKED):
        for abandon in (
            AbandonStatusLabel.ABANDONED,
            AbandonStatusLabel.NOT_ABANDONED,
        ):
            data = make_data(abandon, lock)
            assert len(decide_actions(data, EVALUATION, SETTING, target_action=target)) <= 1
