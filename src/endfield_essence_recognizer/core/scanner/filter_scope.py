"""筛选范围（能力值 × 属性）的枚举、去重与覆盖核对。

背景见 `docs/KEEP_RULE_REDESIGN.md` 第 8、9 节：

- 游戏中按「能力值 × 属性」两个分区筛一次，就能把库存切成一个可完整枚举的子集；
  第三段词条（系列技能）由扫描识别补全，不需要筛选。
- 因此处理流程以「筛选范围」为循环单位，本模块只负责**纯逻辑**部分：
  范围枚举、跨范围去重、以及"到底有没有覆盖全部库存"的核对。

本模块不点击、不截图、不依赖引擎。
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from endfield_essence_recognizer.game_data.models.v2 import StatId, StatType
from endfield_essence_recognizer.game_data.static_game_data import StaticGameData

#: 筛选面板中「能力值」分区对应的词条类型。
PRIMARY_STAT_TYPE = StatType.ATTRIBUTE

#: 筛选面板中「属性」分区对应的词条类型。
SECONDARY_STAT_TYPE = StatType.SECONDARY

#: 去重指纹：词条组合 + 稀有度 + 等级元组。
#: 用于识别"同一张基质在多个筛选范围里被重复扫到"。
Fingerprint = tuple[tuple[str | None, ...], str, tuple[int, ...]]


@dataclass(frozen=True, slots=True)
class FilterScope:
    """一个筛选范围 = 「能力值」与「属性」各选一项。

    Attributes:
        attribute: 能力值词条 ID（``StatType.ATTRIBUTE``）。
        secondary: 属性词条 ID（``StatType.SECONDARY``）。
    """

    attribute: StatId
    secondary: StatId

    def __post_init__(self) -> None:
        if not self.attribute:
            raise ValueError("FilterScope.attribute 不能为空")
        if not self.secondary:
            raise ValueError("FilterScope.secondary 不能为空")

    @property
    def label(self) -> str:
        """日志用的可读标签。"""
        return f"{self.attribute} + {self.secondary}"


def stat_ids_of_type(static_game_data: StaticGameData, stat_type: StatType) -> list[StatId]:
    """取出某一语义类型的全部词条 ID，按 ID 排序保证顺序稳定。"""
    return sorted(
        stat.stat_id
        for stat in static_game_data.list_stats()
        if stat.type == stat_type
    )


def iter_scopes(
    attribute_ids: Sequence[StatId],
    secondary_ids: Sequence[StatId],
) -> list[FilterScope]:
    """枚举全部候选筛选范围。

    顺序是确定性的（两个维度各自按传入顺序展开），便于断点续跑与日志对照。

    Args:
        attribute_ids: 候选能力值词条 ID。
        secondary_ids: 候选属性词条 ID。

    Returns:
        笛卡尔积展开后的范围列表。
    """
    return [
        FilterScope(attribute=attribute, secondary=secondary)
        for attribute in attribute_ids
        for secondary in secondary_ids
    ]


def default_scopes(static_game_data: StaticGameData) -> list[FilterScope]:
    """按游戏静态数据枚举全部候选范围（本作当前为 5 × 12 = 60 个）。"""
    return iter_scopes(
        stat_ids_of_type(static_game_data, PRIMARY_STAT_TYPE),
        stat_ids_of_type(static_game_data, SECONDARY_STAT_TYPE),
    )


def fingerprint(
    stat_key: Iterable[str | None],
    rarity: str,
    levels: Iterable[int | None],
) -> Fingerprint:
    """构造去重指纹。

    等级未识别（``None``）时用 ``-1`` 占位，避免与真实等级混淆。
    """
    return (
        tuple(stat_key),
        str(rarity),
        tuple(-1 if level is None else int(level) for level in levels),
    )


@dataclass
class ScopeLedger:
    """一轮处理过程中的跨范围账本。

    职责有两个：

    1. **去重**：非标准基质（例如带两条同类型词条）可能同时落在多个筛选范围里，
       用指纹记录"已经处理过"，避免被判定两次。
    2. **覆盖核对**：把各范围的筛选结果数量加起来，与库存总数对比，
       判断是否有基质从来没被任何范围覆盖到——这类基质**永远不会被处理**，
       必须触发兜底路径。
    """

    scope_counts: dict[FilterScope, int] = field(default_factory=dict)
    """各范围的筛选结果数量（来自界面或实际扫描到的卡数）。"""

    seen: dict[Fingerprint, FilterScope] = field(default_factory=dict)
    """已经处理过的基质指纹 → 首次出现的范围。"""

    duplicate_count: int = 0
    """被去重跳过的重复出现次数。"""

    skipped_scopes: int = 0
    """结果数量为 0、被直接跳过的范围数量。"""

    def register_scope_count(self, scope: FilterScope, count: int) -> None:
        """登记某个范围的结果数量。"""
        self.scope_counts[scope] = max(0, int(count))
        if self.scope_counts[scope] == 0:
            self.skipped_scopes += 1

    def mark(self, scope: FilterScope, fp: Fingerprint) -> bool:
        """登记一张基质；返回 ``True`` 表示首次出现、需要处理。"""
        if fp in self.seen:
            self.duplicate_count += 1
            return False
        self.seen[fp] = scope
        return True

    @property
    def processed_count(self) -> int:
        """实际处理过的基质数量（去重后）。"""
        return len(self.seen)

    @property
    def counted_total(self) -> int:
        """各范围结果数量之和（未去重）。"""
        return sum(self.scope_counts.values())

    def coverage_ok(self, inventory_total: int | None) -> bool:
        """覆盖核对。

        Args:
            inventory_total: 库存总数（来源于界面左上角的 ``能量基质 N/上限``）。
                为 ``None`` 时无法核对，一律返回 ``True``（不阻塞流程）。

        Returns:
            ``True`` 表示所有基质都至少被一个范围覆盖到。
        """
        if inventory_total is None:
            return True
        return self.counted_total >= inventory_total

    def shortfall(self, inventory_total: int | None) -> int:
        """没被任何范围覆盖到的基质数量估计值（无法核对时返回 0）。"""
        if inventory_total is None:
            return 0
        return max(0, inventory_total - self.counted_total)


def scope_plan_summary(
    kept: int, discarded: int, skipped: int, scope_count: int
) -> str:
    """生成一句可读的范围处理摘要，供日志使用。"""
    return (
        f"共处理 {scope_count} 个筛选范围："
        f"保留 {kept} 个、弃置 {discarded} 个、跳过（识别不完整）{skipped} 个"
    )
