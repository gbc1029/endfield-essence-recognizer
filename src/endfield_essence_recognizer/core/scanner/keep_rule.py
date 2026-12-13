"""按词条组合保留 Top-N 的判定核心。

本模块是**纯逻辑**：输入某一扫描范围内识别到的全部基质，输出"哪些保留、
哪些弃置"，不点击、不截图、不读写设置、不依赖引擎。

设计要点（与 `docs/KEEP_RULE_REDESIGN.md` 对应）：

- 分组键是**完整词条组合**（归一化到语义顺序后），默认不区分稀有度。
- 组内按强化等级排序，前 N 名保留，其余弃置。
- 保留动作复用 `Action.UNDEPRECATE`（仅对已弃置生效），
  弃置动作复用 `Action.DEPRECATE`（仅对未弃置生效），两者天然幂等。
- 识别不完整（词条缺失 / 等级缺失）的记录**不参与判定**，单独返回并告警，
  绝不被判定为弃置。
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from endfield_essence_recognizer.core.recognition import (
    AbandonStatusLabel,
    LockStatusLabel,
    RarityLabel,
)
from endfield_essence_recognizer.core.scanner.evaluate import _normalize_by_stat_type
from endfield_essence_recognizer.game_data.models.v2 import StatId, StatType
from endfield_essence_recognizer.schemas.user_setting import Action

#: 判定为"保留"时下发的目标动作。
#: `Action.UNDEPRECATE` 的语义是"仅当已弃置时点击一次弃置按钮取消"，未弃置则不动，
#: 因此重复执行不会翻转状态。
#:
#: 注意：游戏里**弃置与锁定互斥**。取消弃置只会把状态切回"未弃置"，**不会恢复
#: 原本的锁定**；已锁定的卡必然未弃置，所以对它们本动作不产生任何点击。
KEEP_ACTION = Action.UNDEPRECATE

#: 判定为"弃置"时下发的目标动作。
#: `Action.DEPRECATE` 的语义是"仅当未弃置时点击一次"，同样幂等。
#:
#: 注意：对**已锁定**的卡也会真的弃置，且弃置会顺带解除锁定（游戏机制的副作用），
#: 因此判定为弃置的锁定卡运行后会变成"未锁定 + 已弃置"。
DISCARD_ACTION = Action.DEPRECATE

#: 词条槽位数（游戏中每张基质固定三段词条）。
SLOT_COUNT = 3

#: 「无瑕」(5 星) 每个词条组合默认保留的数量。
DEFAULT_KEEP_N = 2

#: 「高纯」(4 星) 在未被「无瑕」压制时保留的数量。
FOUR_STAR_KEEP_WHEN_NOT_OUTCLASSED = 1


@dataclass(frozen=True, slots=True)
class KeepKey:
    """同一"词条组合"的分组键。

    Attributes:
        stat_key: 归一化到语义顺序的词条 ID 三元组；同类型重复词条已按 stat_id 排序，
            因此只取决于词条集合本身，与面板显示顺序无关。
        rarity: 仅当按稀有度拆分时填充，否则恒为 ``None``。
    """

    stat_key: tuple[StatId | None, ...]
    rarity: RarityLabel | None = None


@dataclass(slots=True)
class KeepRecord:
    """一条待判定的基质的识别结果。

    由调用方（引擎）在扫描范围内逐张填充；本模块只读不写。
    """

    stats: list[StatId | None]
    """按识别位置排列的词条 ID。"""

    stat_types: list[StatType | None]
    """按识别位置排列的词条语义类型。"""

    levels: list[int | None]
    """按识别位置排列的强化等级；``None`` 表示未识别。"""

    rarity: RarityLabel
    """稀有度标签。"""

    abandon: AbandonStatusLabel
    """弃置（已弃用）状态。"""

    locked: LockStatusLabel
    """锁定状态。"""

    order: int = 0
    """在本次扫描中的出现顺序，用于等级并列时的稳定 tie-break。"""

    address: Any = None
    """引擎侧的定位信息（页码 / 格位等），本模块不解释其内容。"""


@dataclass(frozen=True, slots=True)
class KeepCandidate:
    """已归一化、可参与比较的记录。"""

    key: KeepKey
    levels: tuple[int, int, int]
    stat_types: list[StatType | None]
    order: int
    record: KeepRecord


@dataclass(frozen=True, slots=True)
class KeepDecision:
    """单条基质的判定结果。"""

    candidate: KeepCandidate
    keep: bool
    rank: int
    """组内排名（1 为最优）。"""

    action: Action
    """下发给 `action_logic.decide_actions` 的目标动作。"""

    reason: str
    """人类可读的判定原因（用于日志）。"""


@dataclass
class ScopePlan:
    """一个扫描范围的完整判定结果。"""

    kept: list[KeepDecision] = field(default_factory=list)
    discarded: list[KeepDecision] = field(default_factory=list)
    skipped: list[KeepRecord] = field(default_factory=list)

    @property
    def decisions(self) -> list[KeepDecision]:
        """按"先保留后弃置"的顺序返回全部有效判定。"""
        return [*self.kept, *self.discarded]

    @property
    def group_count(self) -> int:
        """本次判定涉及的词条组合数量。"""
        return len({d.candidate.key for d in self.decisions})


def _is_complete(record: KeepRecord) -> bool:
    """判断一条记录是否足以参与判定。

    词条数不足、词条未识别或等级未识别时返回 ``False``——
    这类记录无法与其他基质比较高低，既不能保留也不能弃置。
    """
    if SLOT_COUNT != len(record.stats) or SLOT_COUNT != len(record.stat_types):
        return False
    if SLOT_COUNT != len(record.levels):
        return False
    if any(stat_id is None for stat_id in record.stats):
        return False
    if any(level is None for level in record.levels):
        return False
    return True


def plan_scope(
    records: Iterable[KeepRecord],
    keep_n: int = DEFAULT_KEEP_N,
) -> ScopePlan:
    """对一个扫描范围内的全部基质产出保留/弃置判定。

    **排序依据**（"高强化等级"的判定口径）：

    1. **总等级**——三个词条等级之和，其中「系列技能」（``StatType.SKILL``）
       的等级按**双倍**计入（1 级技能 = 2 级）；
    2. 总等级相同时，**系列技能等级更高**的优先；
    3. 仍然相同时，按**扫描顺序**（先扫到的优先）。

    因为第 3 条保证了排序结果是一个严格全序，所以名额恰好是 K 个，
    不会出现"并列全部保留"的情况。

    **品质分层**（只在同一个词条组合内部比较）：

    - 「无瑕」(5 星)：按上面的逻辑取前 ``keep_n`` 个；
    - 「高纯」(4 星)：同样排序，但**只保留最高的 1 个**；
      且当同组合「无瑕」的最高总等级 **≥** 「高纯」的最高总等级时，
      「高纯」**全部弃置**（名额降为 0）；
    - 其它品质（含稀有度识别失败 ``OTHER``）：**不参与**，记为跳过，绝不被弃置。

    Args:
        records: 该范围内识别到的全部基质。
        keep_n: 「无瑕」每个词条组合保留的数量（默认 2）。

    Returns:
        `ScopePlan`：保留列表（含组内排名）、弃置列表、以及被跳过的记录。

    Note:
        本函数是纯函数：不修改入参、不产生副作用，结果只取决于入参内容
        与 `KeepRecord.order`。
    """
    keep_n = max(1, int(keep_n))

    groups: dict[KeepKey, list[KeepCandidate]] = defaultdict(list)
    plan = ScopePlan()

    for record in records:
        if not _is_complete(record):
            plan.skipped.append(record)
            continue
        if _rarity_tier(record.rarity) is None:
            # 没有词条或稀有度识别失败：不参与判定，绝不弃置
            plan.skipped.append(record)
            continue

        stat_key, ordered_types, ordered_levels = _normalize_by_stat_type(
            record.stats, record.stat_types, record.levels
        )
        key = KeepKey(stat_key=stat_key)
        groups[key].append(
            KeepCandidate(
                key=key,
                levels=ordered_levels,
                stat_types=ordered_types,
                order=record.order,
                record=record,
            )
        )

    for candidates in groups.values():
        for candidate, keep, rank, reason in _rank_group(candidates, keep_n):
            decision = KeepDecision(
                candidate=candidate,
                keep=keep,
                rank=rank,
                action=KEEP_ACTION if keep else DISCARD_ACTION,
                reason=reason,
            )
            if keep:
                plan.kept.append(decision)
            else:
                plan.discarded.append(decision)

    return plan


def _rarity_tier(rarity: RarityLabel | str | None) -> int | None:
    """把稀有度映射为分层序号：0=无瑕(5星)，1=高纯(4星)，其它返回 ``None``。"""
    if rarity == RarityLabel.FIVE:
        return 0
    if rarity == RarityLabel.FOUR:
        return 1
    return None


def _best_total(candidates: Sequence[KeepCandidate]) -> int:
    """一组候选中最高的总等级（技能双倍）。空组返回 -1。"""
    if not candidates:
        return -1
    return max(strength_of(c.levels, c.stat_types)[0] for c in candidates)


def _rank_group(
    candidates: Sequence[KeepCandidate], keep_n: int
) -> list[tuple[KeepCandidate, bool, int, str]]:
    """在一个词条组合内部按品质分层排名，返回 (候选, 是否保留, 名次, 理由)。"""
    five = [c for c in candidates if _rarity_tier(c.record.rarity) == 0]
    four = [c for c in candidates if _rarity_tier(c.record.rarity) == 1]
    ordered_five = _sort_by_strength(five)
    ordered_four = _sort_by_strength(four)

    five_quota = keep_n
    four_quota = FOUR_STAR_KEEP_WHEN_NOT_OUTCLASSED
    outclass_note = ""
    if five and four:
        best_five = _best_total(five)
        best_four = _best_total(four)
        if best_five >= best_four:
            four_quota = 0
            outclass_note = f"同组合无瑕最高总等级 {best_five} ≥ 高纯最高 {best_four}，高纯全部弃置"

    result: list[tuple[KeepCandidate, bool, int, str]] = []
    for rank, candidate in enumerate(ordered_five, start=1):
        keep = rank <= five_quota
        reason = (
            f"无瑕同组合第 {rank} 优（保留 {five_quota} 个）"
            if keep
            else f"无瑕同组合第 {rank} 名，超出保留名额 {five_quota}"
        )
        result.append((candidate, keep, rank, reason))

    for rank, candidate in enumerate(ordered_four, start=1):
        keep = rank <= four_quota
        if keep:
            reason = f"高纯同组合第 {rank} 优（保留 {four_quota} 个）"
        elif four_quota == 0 and outclass_note:
            reason = outclass_note
        else:
            reason = f"高纯同组合第 {rank} 名，超出保留名额 {four_quota}"
        result.append((candidate, keep, rank, reason))

    return result


def strength_of(
    levels: Sequence[int], stat_types: Sequence[StatType | None]
) -> tuple[int, int]:
    """计算"强化强度"：``(总等级, 系列技能等级)``。

    总等级 = 三个词条等级之和，其中「系列技能」（``StatType.SKILL``）的等级
    按**双倍**计入——即 1 级技能等价于 2 级其它词条。

    Args:
        levels: 语义顺序的等级三元组。
        stat_types: 与 `levels` 对应的语义类型。

    Returns:
        ``(总等级, 系列技能等级)``。没有技能槽位时技能等级记 0。
    """
    skill_level = 0
    for level, stat_type in zip(levels, stat_types, strict=False):
        if stat_type == StatType.SKILL:
            skill_level = int(level)
            break
    total = sum(int(level) for level in levels) + skill_level
    return total, skill_level


def _sort_by_strength(candidates: Sequence[KeepCandidate]) -> list[KeepCandidate]:
    """按"总等级 → 系列技能等级 → 扫描顺序"从优到劣排序。

    三段键都是确定性的，因此排序结果是严格全序：即使等级完全相同，
    也只有扫描顺序靠前的 K 个会被保留，不会"并列全部保留"。
    """
    return sorted(
        candidates,
        key=lambda candidate: (
            -strength_of(candidate.levels, candidate.stat_types)[0],
            -strength_of(candidate.levels, candidate.stat_types)[1],
            candidate.order,
        ),
    )


def group_size_hint(records: Iterable[KeepRecord]) -> dict[KeepKey, int]:
    """统计各词条组合在范围内的数量，供日志与进度展示使用。"""
    sizes: dict[KeepKey, int] = defaultdict(int)
    for record in records:
        if not _is_complete(record):
            continue
        stat_key, _types, _levels = _normalize_by_stat_type(
            record.stats, record.stat_types, record.levels
        )
        sizes[KeepKey(stat_key=stat_key)] += 1
    return dict(sizes)
