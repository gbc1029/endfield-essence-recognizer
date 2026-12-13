"""`_normalize_by_stat_type` 的分组键规范化测试。

重点：同一物理组合在任何显示顺序下都必须产出相同的 `stat_key`，
否则同一组合会被拆成两组、各占一个保留名额。
"""

import itertools

from endfield_essence_recognizer.core.scanner.evaluate import _normalize_by_stat_type
from endfield_essence_recognizer.game_data.models.v2 import StatType

AGI = "gat_passive_attr_agi"
ATK = "gat_passive_attr_atk"
HP = "gat_passive_attr_hp"
BREAK = "gst_passive_break"
SMASH = "gst_passive_smash"

ATTR = StatType.ATTRIBUTE
SEC = StatType.SECONDARY
SKILL = StatType.SKILL


def test_standard_triple_orders_by_semantic_type():
    # 显示顺序是 技能 / 能力值 / 属性，归一化后应变成 能力值 / 属性 / 技能
    key, types, levels = _normalize_by_stat_type(
        [BREAK, AGI, ATK], [SKILL, ATTR, SEC], [1, 2, 3]
    )

    assert key == (AGI, ATK, BREAK)
    assert types == [ATTR, SEC, SKILL]
    assert levels == (2, 3, 1)


def test_standard_triple_is_permutation_invariant():
    stats = [AGI, ATK, BREAK]
    types = [ATTR, SEC, SKILL]
    levels = [1, 2, 3]

    keys = set()
    for perm in itertools.permutations(range(3)):
        key, _t, _l = _normalize_by_stat_type(
            [stats[i] for i in perm], [types[i] for i in perm], [levels[i] for i in perm]
        )
        keys.add(key)

    assert keys == {(AGI, ATK, BREAK)}


def test_duplicate_types_are_canonicalized_by_stat_id():
    """两条同类型词条时，交换显示顺序不应改变 key。"""
    key_a, _t, levels_a = _normalize_by_stat_type(
        [ATK, HP, BREAK], [SEC, SEC, SKILL], [2, 5, 1]
    )
    key_b, _t, levels_b = _normalize_by_stat_type(
        [HP, ATK, BREAK], [SEC, SEC, SKILL], [5, 2, 1]
    )

    assert key_a == key_b
    # 等级必须跟着各自的词条走
    assert levels_a == levels_b


def test_duplicate_types_permutation_invariant():
    stats = [ATK, HP, BREAK]
    types = [SEC, SEC, SKILL]
    levels = [2, 5, 1]

    keys = set()
    for perm in itertools.permutations(range(3)):
        key, _t, _l = _normalize_by_stat_type(
            [stats[i] for i in perm], [types[i] for i in perm], [levels[i] for i in perm]
        )
        keys.add(key)

    assert len(keys) == 1


def test_unknown_type_is_placed_deterministically():
    key, types, levels = _normalize_by_stat_type(
        [BREAK, AGI, HP], [SKILL, None, SEC], [1, 2, 3]
    )

    # 已知类型占据各自语义槽位（SEC 在第 1 位、SKILL 在第 2 位），
    # 类型未识别的那条补入唯一空槽（ATTRIBUTE 位，即输出顺序的第 0 位）。
    assert key == (AGI, HP, BREAK)
    assert types == [None, SEC, SKILL]
    assert levels == (2, 3, 1)


def test_none_level_treated_as_one():
    _key, _types, levels = _normalize_by_stat_type(
        [AGI, ATK, BREAK], [ATTR, SEC, SKILL], [None, 3, None]
    )

    assert levels == (1, 3, 1)
