"""`filter_scope`（筛选范围枚举 / 去重 / 覆盖核对）的单元测试。"""

import pytest

from endfield_essence_recognizer.core.scanner.filter_scope import (
    FilterScope,
    ScopeLedger,
    default_scopes,
    fingerprint,
    iter_scopes,
    scope_plan_summary,
    stat_ids_of_type,
)
from endfield_essence_recognizer.game_data.models.v2 import EssenceStatV2, StatType

AGI = "gat_passive_attr_agi"
MAIN = "gat_passive_attr_main"
ATK = "gat_passive_attr_atk"
HP = "gat_passive_attr_hp"
BREAK = "gst_passive_break"


class FakeGameData:
    """只暴露 `list_stats()` 的最小替身，避免测试依赖资源文件。"""

    def __init__(self, stats):
        self._stats = stats

    def list_stats(self):
        return self._stats


def make_game_data():
    stats = [
        EssenceStatV2(stat_id=MAIN, name="主力能力提升", type=StatType.ATTRIBUTE),
        EssenceStatV2(stat_id=AGI, name="敏捷提升", type=StatType.ATTRIBUTE),
        EssenceStatV2(stat_id=HP, name="生命提升", type=StatType.SECONDARY),
        EssenceStatV2(stat_id=ATK, name="攻击提升", type=StatType.SECONDARY),
        EssenceStatV2(stat_id=BREAK, name="强攻", type=StatType.SKILL),
    ]
    return FakeGameData(stats)


# ── 范围本身 ──────────────────────────────────────────────────


def test_filter_scope_label():
    scope = FilterScope(attribute=AGI, secondary=ATK)
    assert scope.label == f"{AGI} + {ATK}"


@pytest.mark.parametrize(
    ("attribute", "secondary"),
    [("", ATK), (AGI, ""), ("", "")],
)
def test_filter_scope_rejects_empty_ids(attribute, secondary):
    with pytest.raises(ValueError):
        FilterScope(attribute=attribute, secondary=secondary)


def test_filter_scope_is_hashable():
    a = FilterScope(attribute=AGI, secondary=ATK)
    b = FilterScope(attribute=AGI, secondary=ATK)
    assert a == b
    assert len({a, b}) == 1


# ── 枚举 ──────────────────────────────────────────────────────


def test_iter_scopes_is_deterministic_cartesian_product():
    scopes = iter_scopes([AGI, MAIN], [ATK, HP])

    assert scopes == [
        FilterScope(attribute=AGI, secondary=ATK),
        FilterScope(attribute=AGI, secondary=HP),
        FilterScope(attribute=MAIN, secondary=ATK),
        FilterScope(attribute=MAIN, secondary=HP),
    ]


def test_iter_scopes_handles_empty_dimension():
    assert iter_scopes([], [ATK]) == []
    assert iter_scopes([AGI], []) == []


def test_stat_ids_of_type_sorted_and_filtered():
    data = make_game_data()

    assert stat_ids_of_type(data, StatType.ATTRIBUTE) == sorted([AGI, MAIN])
    assert stat_ids_of_type(data, StatType.SECONDARY) == sorted([ATK, HP])
    assert stat_ids_of_type(data, StatType.SKILL) == [BREAK]


def test_default_scopes_uses_primary_and_secondary_only():
    data = make_game_data()

    scopes = default_scopes(data)

    # 2 个能力值 × 2 个属性 = 4 个范围；系列技能不参与筛选
    assert len(scopes) == 4
    assert {s.attribute for s in scopes} == {AGI, MAIN}
    assert {s.secondary for s in scopes} == {ATK, HP}


# ── 指纹 ──────────────────────────────────────────────────────


def test_fingerprint_is_hashable_and_stable():
    fp1 = fingerprint((AGI, ATK, BREAK), "5", [1, 2, 3])
    fp2 = fingerprint((AGI, ATK, BREAK), "5", [1, 2, 3])

    assert fp1 == fp2
    assert len({fp1, fp2}) == 1


def test_fingerprint_distinguishes_levels_and_rarity():
    base = fingerprint((AGI, ATK, BREAK), "5", [1, 2, 3])

    assert base != fingerprint((AGI, ATK, BREAK), "5", [1, 2, 4])
    assert base != fingerprint((AGI, ATK, BREAK), "4", [1, 2, 3])


def test_fingerprint_maps_missing_level_to_minus_one():
    fp = fingerprint((AGI, ATK, BREAK), "5", [None, 2, 3])

    assert fp[2] == (-1, 2, 3)


# ── 账本 ──────────────────────────────────────────────────────


def test_ledger_accumulates_scope_counts():
    ledger = ScopeLedger()
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=ATK), 3)
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=HP), 5)

    assert ledger.counted_total == 8
    assert ledger.skipped_scopes == 0


def test_ledger_counts_empty_scopes():
    ledger = ScopeLedger()
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=ATK), 0)
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=HP), 2)

    assert ledger.skipped_scopes == 1
    assert ledger.counted_total == 2


def test_ledger_negative_count_is_clamped():
    ledger = ScopeLedger()
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=ATK), -3)

    assert ledger.counted_total == 0
    assert ledger.skipped_scopes == 1


def test_ledger_dedupes_same_matrix_across_scopes():
    ledger = ScopeLedger()
    scope_a = FilterScope(attribute=AGI, secondary=ATK)
    scope_b = FilterScope(attribute=AGI, secondary=HP)
    fp = fingerprint((AGI, ATK, BREAK), "5", [1, 2, 3])

    assert ledger.mark(scope_a, fp) is True
    assert ledger.mark(scope_b, fp) is False

    assert ledger.processed_count == 1
    assert ledger.duplicate_count == 1
    assert ledger.seen[fp] == scope_a


def test_ledger_treats_different_levels_as_different_matrices():
    ledger = ScopeLedger()
    scope = FilterScope(attribute=AGI, secondary=ATK)

    assert ledger.mark(scope, fingerprint((AGI, ATK, BREAK), "5", [1, 1, 1])) is True
    assert ledger.mark(scope, fingerprint((AGI, ATK, BREAK), "5", [2, 1, 1])) is True
    assert ledger.processed_count == 2


# ── 覆盖核对 ──────────────────────────────────────────────────


def test_coverage_ok_when_counts_cover_inventory():
    ledger = ScopeLedger()
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=ATK), 6)
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=HP), 4)

    assert ledger.coverage_ok(10) is True
    assert ledger.shortfall(10) == 0


def test_coverage_reports_shortfall():
    ledger = ScopeLedger()
    ledger.register_scope_count(FilterScope(attribute=AGI, secondary=ATK), 6)

    assert ledger.coverage_ok(10) is False
    assert ledger.shortfall(10) == 4


def test_coverage_without_inventory_total_never_blocks():
    ledger = ScopeLedger()

    assert ledger.coverage_ok(None) is True
    assert ledger.shortfall(None) == 0


def test_summary_text_mentions_all_counters():
    text = scope_plan_summary(kept=3, discarded=4, skipped=1, scope_count=12)

    assert "12" in text and "3" in text and "4" in text and "1" in text
