"""`keep_rule` 判定核心的单元测试。

覆盖：Top-N 语义、等级并列、分组隔离、识别不完整的记录、稀有度拆分、
动作映射、纯函数性。
"""


from endfield_essence_recognizer.core.recognition import (
    AbandonStatusLabel,
    LockStatusLabel,
    RarityLabel,
)
from endfield_essence_recognizer.core.scanner.keep_rule import (
    DISCARD_ACTION,
    KEEP_ACTION,
    KeepKey,
    KeepRecord,
    group_size_hint,
    plan_scope,
    strength_of,
)
from endfield_essence_recognizer.game_data.models.v2 import StatType
from endfield_essence_recognizer.schemas.user_setting import Action

AGI = "gat_passive_attr_agi"
ATK = "gat_passive_attr_atk"
HP = "gat_passive_attr_hp"
BREAK = "gst_passive_break"
SMASH = "gst_passive_smash"

ATTR = StatType.ATTRIBUTE
SEC = StatType.SECONDARY
SKILL = StatType.SKILL


def make_record(
    stats,
    types,
    levels,
    *,
    rarity=RarityLabel.FIVE,
    abandon=AbandonStatusLabel.NOT_ABANDONED,
    locked=LockStatusLabel.NOT_LOCKED,
    order=0,
):
    """构造一条识别结果。"""
    return KeepRecord(
        stats=list(stats),
        stat_types=list(types),
        levels=list(levels),
        rarity=rarity,
        abandon=abandon,
        locked=locked,
        order=order,
    )


def standard(levels, order=0, agility=AGI, secondary=ATK, skill=BREAK, **kwargs):
    """构造一条标准三元组记录（能力值 / 属性 / 系列技能各一条）。"""
    return make_record(
        [agility, secondary, skill],
        [ATTR, SEC, SKILL],
        list(levels),
        order=order,
        **kwargs,
    )


# ── Top-N 基本语义 ──────────────────────────────────────────────


def test_keep_one_keeps_best_and_discards_rest():
    records = [standard([3, 2, 1], order=0), standard([5, 4, 3], order=1), standard([4, 1, 1], order=2)]

    plan = plan_scope(records, keep_n=1)

    assert len(plan.kept) == 1
    assert len(plan.discarded) == 2
    # 最高等级的那条被保留
    assert plan.kept[0].candidate.levels == (5, 4, 3)
    assert plan.kept[0].rank == 1
    assert plan.kept[0].keep is True
    assert {d.rank for d in plan.discarded} == {2, 3}


def test_keep_two_keeps_two_best():
    records = [
        standard([1, 1, 1], order=0),
        standard([6, 1, 1], order=1),
        standard([3, 1, 1], order=2),
        standard([2, 1, 1], order=3),
    ]

    plan = plan_scope(records, keep_n=2)

    assert [d.candidate.levels for d in plan.kept] == [(6, 1, 1), (3, 1, 1)]
    assert [d.rank for d in plan.kept] == [1, 2]
    assert len(plan.discarded) == 2


def test_keep_n_larger_than_group_keeps_everything():
    plan = plan_scope([standard([2, 1, 1]), standard([1, 1, 1])], keep_n=5)

    assert len(plan.kept) == 2
    assert plan.discarded == []


def test_keep_n_is_clamped_to_at_least_one():
    plan = plan_scope([standard([2, 1, 1]), standard([1, 1, 1])], keep_n=0)

    assert len(plan.kept) == 1


# ── 并列与稳定性 ───────────────────────────────────────────────


def test_equal_levels_break_tie_by_scan_order():
    first = standard([4, 2, 1], order=0)
    second = standard([4, 2, 1], order=1)

    plan = plan_scope([second, first], keep_n=1)

    # 等级完全相同时，先扫到的（order 小）保留
    assert plan.kept[0].candidate.order == 0


def test_result_is_independent_of_input_order():
    records = [standard([5, 1, 1], order=5), standard([1, 1, 1], order=1), standard([3, 1, 1], order=3)]

    forward = plan_scope(records, keep_n=1)
    backward = plan_scope(list(reversed(records)), keep_n=1)

    assert forward.kept[0].candidate.levels == backward.kept[0].candidate.levels


# ── 分组隔离 ──────────────────────────────────────────────────


def test_different_combinations_are_independent():
    a = [standard([3, 1, 1], order=0), standard([1, 1, 1], order=1)]
    b = [
        standard([2, 2, 1], order=2, secondary=HP),
        standard([6, 6, 6], order=3, secondary=HP),
    ]

    plan = plan_scope(a + b, keep_n=1)

    assert plan.group_count == 2
    assert len(plan.kept) == 2
    assert len(plan.discarded) == 2
    assert {d.candidate.levels for d in plan.kept} == {(3, 1, 1), (6, 6, 6)}


def test_duplicate_stat_types_group_together_regardless_of_display_order():
    """两条 SEC 时，显示顺序不同不应拆成两个组合。"""
    first = make_record([ATK, HP, BREAK], [SEC, SEC, SKILL], [2, 6, 1], order=0)
    second = make_record([HP, ATK, BREAK], [SEC, SEC, SKILL], [3, 4, 1], order=1)

    plan = plan_scope([first, second], keep_n=1)

    assert plan.group_count == 1
    assert len(plan.kept) == 1
    assert len(plan.discarded) == 1
    assert plan.kept[0].candidate.levels == (6, 2, 1)


# ── 品质分层：无瑕 vs 高纯 ──────────────────────────────────


def test_five_star_keeps_top_two_by_default():
    """默认 keep_n=2：同组合的「无瑕」保留最强的 2 个。"""
    records = [
        standard([1, 1, 1], order=0, rarity=RarityLabel.FIVE),
        standard([3, 3, 3], order=1, rarity=RarityLabel.FIVE),
        standard([2, 2, 2], order=2, rarity=RarityLabel.FIVE),
    ]

    plan = plan_scope(records)

    assert len(plan.kept) == 2
    assert len(plan.discarded) == 1
    # (3,3,3)=9 与 (2,2,2)=6 保留；(1,1,1)=3 弃置
    assert [d.candidate.levels for d in plan.kept] == [(3, 3, 3), (2, 2, 2)]
    assert plan.discarded[0].candidate.levels == (1, 1, 1)


def test_four_star_keeps_only_the_best_one():
    """「高纯」无论 keep_n 多少，都只保留最高的 1 个。"""
    records = [
        standard([2, 2, 2], order=0, rarity=RarityLabel.FOUR),
        standard([5, 5, 5], order=1, rarity=RarityLabel.FOUR),
        standard([4, 4, 4], order=2, rarity=RarityLabel.FOUR),
    ]

    plan = plan_scope(records, keep_n=2)

    assert len(plan.kept) == 1
    assert plan.kept[0].candidate.levels == (5, 5, 5)
    assert len(plan.discarded) == 2


def test_four_star_all_discarded_when_five_is_equal_or_better():
    """无瑕最高总等级 ≥ 高纯最高总等级 → 高纯全弃。"""
    records = [
        standard([3, 3, 2], order=0, rarity=RarityLabel.FIVE),  # 总 10
        standard([3, 3, 2], order=1, rarity=RarityLabel.FOUR),  # 总 10，相等
        standard([1, 1, 1], order=2, rarity=RarityLabel.FOUR),  # 更弱
    ]

    plan = plan_scope(records, keep_n=1)

    kept_rarities = [d.candidate.record.rarity for d in plan.kept]
    assert kept_rarities == [RarityLabel.FIVE]
    assert len(plan.discarded) == 2
    assert all(d.candidate.record.rarity == RarityLabel.FOUR for d in plan.discarded)


def test_four_star_kept_when_stronger_than_five():
    """高纯的最高总等级严格高于无瑕时，高纯保留 1 个。"""
    records = [
        standard([2, 2, 2], order=0, rarity=RarityLabel.FIVE),  # 总 8
        standard([6, 6, 6], order=1, rarity=RarityLabel.FOUR),  # 总 18
    ]

    plan = plan_scope(records, keep_n=1)

    assert {d.candidate.record.rarity for d in plan.kept} == {
        RarityLabel.FIVE,
        RarityLabel.FOUR,
    }
    assert not plan.discarded


def test_rarity_comparison_is_limited_to_same_combo():
    """品质比较只在同一词条组合内进行，不同组互不影响。"""
    combo_a_five = standard([1, 1, 1], order=0, rarity=RarityLabel.FIVE)
    combo_a_four = standard([1, 1, 1], order=1, rarity=RarityLabel.FOUR)
    combo_b_four = standard(
        [6, 6, 6], order=2, rarity=RarityLabel.FOUR, skill=SMASH
    )

    plan = plan_scope([combo_a_five, combo_a_four, combo_b_four], keep_n=1)

    # A 组：无瑕 ≥ 高纯 → 高纯弃置；B 组：没有无瑕 → 高纯保留
    assert len(plan.kept) == 2
    assert len(plan.discarded) == 1
    assert plan.discarded[0].candidate.record is combo_a_four


def test_other_rarity_is_never_touched():
    """稀有度识别失败 / 非无瑕非高纯 → 跳过，绝不弃置。"""
    records = [
        standard([6, 6, 6], order=0, rarity=RarityLabel.OTHER),
        standard([1, 1, 1], order=1, rarity=RarityLabel.FIVE),
    ]

    plan = plan_scope(records, keep_n=1)

    assert len(plan.skipped) == 1
    assert plan.skipped[0].rarity == RarityLabel.OTHER
    assert all(
        d.candidate.record.rarity != RarityLabel.OTHER
        for d in plan.kept + plan.discarded
    )
    assert len(plan.kept) == 1
    assert plan.discarded == []


# ── 识别不完整的记录 ───────────────────────────────────────────


def test_missing_level_is_skipped_not_discarded():
    ok = standard([2, 1, 1], order=0)
    broken = standard([2, None, 1], order=1)

    plan = plan_scope([ok, broken], keep_n=1)

    assert plan.skipped == [broken]
    assert all(d.candidate.record is not broken for d in plan.discarded)
    assert len(plan.decisions) == 1


def test_missing_stat_is_skipped():
    broken = make_record([AGI, None, BREAK], [ATTR, SEC, SKILL], [2, 1, 1])

    plan = plan_scope([broken], keep_n=1)

    assert plan.skipped == [broken]
    assert plan.decisions == []


def test_wrong_slot_count_is_skipped():
    broken = make_record([AGI, BREAK], [ATTR, SKILL], [2, 1])

    plan = plan_scope([broken], keep_n=1)

    assert plan.skipped == [broken]


# ── 动作映射与纯函数性 ─────────────────────────────────────────


def test_action_mapping_matches_deprecate_semantics():
    plan = plan_scope([standard([5, 1, 1]), standard([1, 1, 1])], keep_n=1)

    assert plan.kept[0].action == KEEP_ACTION == Action.UNDEPRECATE
    assert plan.discarded[0].action == DISCARD_ACTION == Action.DEPRECATE


def test_plan_does_not_mutate_input():
    record = standard([3, 2, 1])
    snapshot = (list(record.stats), list(record.stat_types), list(record.levels))

    plan_scope([record], keep_n=2)

    assert (record.stats, record.stat_types, record.levels) == snapshot


def test_group_size_hint():
    records = [
        standard([1, 1, 1]),
        standard([2, 1, 1]),
        standard([3, 1, 1], secondary=HP),
        standard([4, 1, 1], secondary=HP),
        standard([5, 1, 1], secondary=HP),
        standard([1, None, 1]),  # 不完整，不计入
    ]

    sizes = group_size_hint(records)

    assert sorted(sizes.values()) == [2, 3]


# ── 排序口径：总等级（技能双倍）→ 技能等级 → 扫描顺序 ──────────


def test_strength_doubles_skill_level():
    # 属性 3 + 副属性 3 + 技能 2×2 = 10
    total, skill = strength_of((3, 3, 2), [ATTR, SEC, SKILL])
    assert (total, skill) == (10, 2)


def test_strength_without_skill_slot_uses_plain_sum():
    total, skill = strength_of((3, 3, 2), [ATTR, SEC, None])
    assert (total, skill) == (8, 0)


def test_strength_is_zero_skill_when_slot_missing():
    total, skill = strength_of((1, 2, 3), [ATTR, SEC, ATTR])
    assert (total, skill) == (6, 0)


def test_higher_total_level_wins_even_without_skill():
    # (6,6,1) → 6+6+2 = 14 ；(1,1,3) → 1+1+6 = 8
    weak = standard([1, 1, 3], order=0)
    strong = standard([6, 6, 1], order=1)

    plan = plan_scope([weak, strong], keep_n=1)

    assert plan.kept[0].candidate.levels == (6, 6, 1)


def test_skill_level_breaks_total_level_tie():
    # 两组总等级都是 10：(4,4,1) → 4+4+2；(2,2,3) → 2+2+6
    assert strength_of((4, 4, 1), [ATTR, SEC, SKILL])[0] == 10
    assert strength_of((2, 2, 3), [ATTR, SEC, SKILL])[0] == 10

    low_skill = standard([4, 4, 1], order=0)  # 技能 1
    high_skill = standard([2, 2, 3], order=1)  # 技能 3

    plan = plan_scope([low_skill, high_skill], keep_n=1)

    assert plan.kept[0].candidate.levels == (2, 2, 3)


def test_scan_order_breaks_full_tie():
    first = standard([4, 2, 1], order=0)
    second = standard([4, 2, 1], order=1)

    plan = plan_scope([second, first], keep_n=1)

    assert plan.kept[0].candidate.order == 0


def test_exactly_k_kept_when_all_fully_tied():
    """三者完全并列时只保留前 K 个，而不是全部保留。"""
    records = [standard([3, 3, 2], order=i) for i in range(3)]

    plan = plan_scope(records, keep_n=1)

    assert len(plan.kept) == 1
    assert len(plan.discarded) == 2
    # 保留的是扫描顺序最靠前的那张
    assert plan.kept[0].candidate.order == 0
    assert [d.candidate.order for d in plan.discarded] == [1, 2]


def test_exactly_k_kept_with_keep_two():
    records = [standard([3, 3, 2], order=i) for i in range(4)]

    plan = plan_scope(records, keep_n=2)

    assert [d.candidate.order for d in plan.kept] == [0, 1]
    assert [d.candidate.order for d in plan.discarded] == [2, 3]


def test_keep_key_is_hashable_and_stable():
    key = KeepKey(stat_key=(AGI, ATK, BREAK))
    assert key == KeepKey(stat_key=(AGI, ATK, BREAK))
    assert len({key, KeepKey(stat_key=(AGI, ATK, BREAK))}) == 1
