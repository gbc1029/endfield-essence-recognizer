"""`KEEP_RULE` 模式的扫描引擎：按筛选范围扫描并执行"每个词条组合保留 Top-N"。

与旧逻辑的关系：

- 不修改 `ScannerEngine` / `DraggableScannerEngine` 的任何行为，只是新增一个子类；
- 复用既有能力：场景校验、逐卡识别（`recognize_essence`）、动作决策
  （`decide_actions`）、翻页（`_progressive_drag`）、回到页首、空槽判定；
- 由 `scan_mode` 决定装配哪一个引擎，默认仍是旧引擎。

流程（对应文档第 9 节）：

```
确保筛选关闭
for 能力值 in 5 个筛选项:
    设置筛选（重置 → 勾选 → 读数 → 保存）
    数量为 0 → 跳过
    第一趟：逐页扫描该范围，只记录，不点击任何按钮
    判定：按完整词条组合分组，组内取 Top-N
    第二趟：回到页首，只对"需要动作"的格位重新识别并执行
确保筛选关闭（finally）
```

第二趟只处理需要动作的格位（通常远少于范围内的全部卡片），并且**逐格重新识别、
与第一趟的记录比对指纹**，对不上就跳过——避免列表若有变动时误操作。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from endfield_essence_recognizer.core.layout.base import Point
from endfield_essence_recognizer.core.recognition.tasks.empty_slot import (
    SlotOccupancyDetector,
)
from endfield_essence_recognizer.core.scanner.action_logic import (
    ActionType,
    decide_actions,
)
from endfield_essence_recognizer.core.scanner.engine import (
    _SCROLL_TOP_DRAG_PX,
    DraggableScannerEngine,
    check_scene,
    recognize_essence,
)
from endfield_essence_recognizer.core.scanner.filter_controller import (
    FilterController,
)
from endfield_essence_recognizer.core.scanner.filter_scope import fingerprint
from endfield_essence_recognizer.core.scanner.keep_rule import (
    DEFAULT_KEEP_N,
    KeepRecord,
    ScopePlan,
    plan_scope,
)
from endfield_essence_recognizer.core.scanner.models import (
    EssenceData,
    EssenceQuality,
    EvaluationResult,
)
from endfield_essence_recognizer.utils.log import logger

if TYPE_CHECKING:
    import threading
    from collections.abc import Sequence

    from endfield_essence_recognizer.core.recognition.tasks.filter_panel import (
        FilterPanelRecognizer,
    )

#: 空槽探测方块的边长占网格间距的比例。
EMPTY_SLOT_PROBE_RATIO = 0.8

#: 单次扫描最多翻页次数，防止异常时无限翻页。
MAX_PAGES_PER_SCOPE = 200

#: 点击一张基质卡片后等待右侧详情刷新的秒数。
#: 偏短会读到上一张卡片的内容（识别结果与卡片错位），宁可慢一点。
CARD_SETTLE_SECONDS = 0.45

#: 第二趟连续多少张与第一趟记录不一致时，判定列表已变动并放弃剩余动作。
MAX_CONSECUTIVE_MISMATCHES = 3


@dataclass(frozen=True, slots=True)
class ScopeAddress:
    """一张基质在筛选范围内的物理位置。"""

    page: int
    """第几页（从 1 开始）。"""

    row: int
    """网格行下标（0~4）。"""

    col: int
    """网格列下标（0~8）。"""


@dataclass(frozen=True, slots=True)
class ScannedEssence:
    """第一趟扫描到的一张基质。"""

    address: ScopeAddress
    data: EssenceData

    def level_tuple(self) -> tuple[int | None, int | None, int | None]:
        levels = list(self.data.levels)[:3]
        while len(levels) < 3:
            levels.append(None)
        return (levels[0], levels[1], levels[2])


class KeepRuleScannerEngine(DraggableScannerEngine):
    """按筛选范围执行"每个词条组合保留 Top-N"的引擎。"""

    def __init__(
        self,
        *args,
        filter_recognizer: FilterPanelRecognizer | None = None,
        empty_slot_detector: SlotOccupancyDetector | None = None,
        apply_actions: bool = True,
        max_scopes: int | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._filter_recognizer = filter_recognizer
        self._empty_slot = empty_slot_detector or SlotOccupancyDetector()
        self._controller: FilterController | None = None
        #: ``False`` 时只扫描并输出保留/弃置计划，**不点击任何弃置/锁定按钮**。
        self._apply_actions = bool(apply_actions)
        #: 只处理前 N 个「能力值」范围；``None`` 表示全部（5 个）。
        self._max_scopes = max_scopes

    # ── 主流程 ──────────────────────────────────────────────

    def _execute_grid_scan(self, stop_event: threading.Event) -> None:
        if not self._window_actions.target_exists:
            logger.info("未找到终末地窗口，停止基质扫描。")
            return

        if self._window_actions.restore():
            self._window_actions.wait(0.5)
        if self._window_actions.activate():
            self._window_actions.wait(0.5)
        if self._window_actions.show():
            self._window_actions.wait(0.5)

        check_scene_result = check_scene(self._image_source, self.ctx, self._profile)
        if not check_scene_result:
            logger.info("当前不在基质界面，停止按组合保留扫描。")
            return

        user_setting = self._user_setting_manager.get_user_setting()
        self._controller = FilterController(
            image_source=self._image_source,
            window_actions=self._window_actions,
            layout=self._profile,
            recognizer=self._filter_recognizer,
        )

        total_kept = 0
        total_discarded = 0
        total_skipped = 0
        processed_scopes = 0

        try:
            if not self._controller.ensure_closed():
                logger.warning("无法关闭筛选面板，按组合保留扫描中止。")
                return

            scope_count = self._primary_scope_count()
            if self._max_scopes is not None:
                scope_count = min(scope_count, max(0, int(self._max_scopes)))
                logger.info("本次只处理前 {} 个筛选范围（其余跳过）。", scope_count)

            for index in range(scope_count):
                if stop_event.is_set():
                    logger.info("扫描被中断。")
                    break

                result = self._controller.apply_primary(index)
                if not result.ok:
                    logger.warning(
                        "能力值 #{} 的筛选设置失败（{}），中止本轮。", index, result.detail
                    )
                    break
                if result.count == 0:
                    logger.info("能力值 #{} 的筛选结果为空，跳过。", index)
                    continue

                logger.info(
                    "开始处理能力值 #{} 的筛选范围（界面显示 {} 项）。", index, result.count
                )

                # 游戏行为（实测）：改动筛选项后，**基质列表不会自动复位到顶部**。
                # 因此每次应用筛选后都要显式把网格滚回顶部，否则会把中间页当成第一页扫。
                if not self._reset_grid_to_top(stop_event):
                    logger.warning(
                        "能力值 #{}：筛选后无法把基质列表滚回顶部，跳过该范围。", index
                    )
                    continue

                scanned = self._scan_scope(stop_event, expected_count=result.count)
                if not scanned:
                    logger.info("能力值 #{} 范围内未扫描到基质。", index)
                    continue

                # 覆盖核对：界面数量与实扫数量不一致时，说明漏扫/重复扫或界面读数不准。
                # 无论哪种都要喊出来，绝不静默继续。
                covered = len({item.address for item in scanned})
                if result.count is None:
                    logger.warning(
                        "能力值 #{} 未读到界面数量，无法核对；本次实际扫描 {} 张。",
                        index,
                        covered,
                    )
                elif covered == result.count:
                    logger.info(
                        "能力值 #{} 覆盖核对通过：{} 项全部扫到。", index, covered
                    )
                elif covered > result.count:
                    logger.warning(
                        "能力值 #{} 实际扫描 {} 张，多于界面读数 {} 张。"
                        "界面读数可能不准（历史上出现过读成 80 而实际 297 的情况），"
                        "请人工核对本范围的数量。",
                        index,
                        covered,
                        result.count,
                    )
                else:
                    logger.warning(
                        "能力值 #{} 覆盖不足：界面显示 {} 项，实际只扫到 {} 张（少 {}）。"
                        "可能是漏扫或翻页未生效。",
                        index,
                        result.count,
                        covered,
                        result.count - covered,
                    )

                plan = self._plan(scanned, user_setting)
                total_kept += len(plan.kept)
                total_discarded += len(plan.discarded)
                total_skipped += len(plan.skipped)
                processed_scopes += 1

                logger.info(
                    "能力值 #{}：共 {} 张，保留 {}、弃置 {}、跳过（识别不完整）{}。",
                    index,
                    len(scanned),
                    len(plan.kept),
                    len(plan.discarded),
                    len(plan.skipped),
                )

                if self._apply_actions:
                    self._apply_plan(stop_event, scanned, plan)
                else:
                    logger.info(
                        "试运行模式：能力值 #{} 只输出计划，未点击任何弃置/锁定按钮。",
                        index,
                    )
        finally:
            if self._controller is not None:
                self._controller.ensure_closed()

        logger.info(
            "按组合保留扫描结束：处理 {} 个范围，保留 {} 个、弃置 {} 个、跳过 {} 个。",
            processed_scopes,
            total_kept,
            total_discarded,
            total_skipped,
        )

    def _primary_scope_count(self) -> int:
        """「能力值」分区的筛选项数量。"""
        return 5

    # ── 网格与页 ────────────────────────────────────────────

    def _cells(self) -> list[tuple[int, int, int, int]]:
        """按 (行, 列) 顺序枚举网格中心点，返回 (row, col, x, y)。"""
        cells: list[tuple[int, int, int, int]] = []
        for row, y in enumerate(self._profile.essence_icon_y_list):
            for col, x in enumerate(self._profile.essence_icon_x_list):
                cells.append((row, col, int(x), int(y)))
        return cells

    def _probe_size(self) -> int:
        """空槽探测方块边长，取网格间距的 80%。"""
        xs = self._profile.essence_icon_x_list
        ys = self._profile.essence_icon_y_list
        gaps = []
        if len(xs) > 1:
            gaps.append(xs[1] - xs[0])
        if len(ys) > 1:
            gaps.append(ys[1] - ys[0])
        if not gaps:
            return 0
        return int(min(gaps) * EMPTY_SLOT_PROBE_RATIO)

    def _reset_grid_to_top(self, stop_event: threading.Event) -> bool:
        """把**基质网格**滚回顶部。

        注意与筛选面板内部列表区分：改动筛选项后，基质网格不会自动复位，
        必须显式执行本方法；否则会把当前中间页当成第一页来扫。
        """
        top = self._profile.SCROLLBAR_TOP_CHECK_POS
        start = Point(top.x, top.y + _SCROLL_TOP_DRAG_PX)
        if self._check_scrollbar_at_top():
            return True
        for _attempt in range(3):
            if stop_event.is_set():
                return False
            self._window_actions.progressive_drag(
                start.x, start.y, top.x, top.y, step=8, max_drag=_SCROLL_TOP_DRAG_PX
            )
            self._window_actions.wait(0.5)
            if self._check_scrollbar_at_top():
                return True
        logger.warning("未能确认基质列表回到顶部。")
        return False

    def _turn_page(self, stop_event: threading.Event) -> tuple[bool, bool]:
        """向前翻一页。

        Returns:
            ``(moved, is_last)``：

            - ``moved``：列表是否真的移动了。``False`` 表示拖拽没有产生位移
              （已经在底部），此时**不应该再扫描当前页**，否则会重复计数。
            - ``is_last``：拖动过程中滚动条是否已到达底部。为 ``True`` 时
              **当前这一页就是最后一页，必须照常扫描**，扫完再停止。

        Note:
            早期实现把 ``is_last`` 当成"没有下一页"而直接退出，导致**最后一页
            整页漏扫**。这里把两个信号分开返回，由调用方决定"扫完再停"。

        翻页后的**行偏移校正**复用基类的 `_align_grid_rows_after_drag`：
        拖拽过程中列表会因为惯性/抖动多滑一点，导致网格整体错位几行；
        若不做校正，后续按固定坐标点击就会点到相邻行，把两张卡的识别结果
        混在一起——这种错误不会报错，只会让判定悄悄变错。
        """
        drag_start = self._profile.DRAG_START_POS
        drag_end = self._profile.DRAG_END_POS
        scrollbar_pos = self._profile.SCROLLBAR_CHECK_POS
        icon_x = self._profile.essence_icon_x_list
        icon_y = self._profile.essence_icon_y_list
        row_height = icon_y[1] - icon_y[0] if len(icon_y) > 1 else 0
        max_drag = int(
            ((drag_end.x - drag_start.x) ** 2 + (drag_end.y - drag_start.y) ** 2) ** 0.5
        )
        distance, is_last_page = self._progressive_drag(
            drag_start,
            drag_end,
            scrollbar_pos,
            stop_event,
            step=50,
            max_drag=max_drag,
            row_height=row_height,
        )
        moved = distance > 0
        if not moved:
            logger.info("拖拽未产生位移，列表已在底部。")
            return False, True

        try:
            user_setting = self._user_setting_manager.get_user_setting()
            fix_offset = bool(
                getattr(user_setting, "fix_grid_row_offset_after_page_flip", True)
            )
        except Exception:
            fix_offset = True

        if fix_offset:
            self._align_grid_rows_after_drag(drag_start, icon_x, icon_y)
        else:
            logger.debug("翻页后行对齐已按设置关闭")
        return True, is_last_page

    # ── 第一趟：扫描 ────────────────────────────────────────

    def _scan_scope(
        self,
        stop_event: threading.Event,
        max_cards: int | None = None,
        expected_count: int | None = None,
    ) -> list[ScannedEssence]:
        """逐页扫描当前筛选范围内的全部基质（只读，不点击任何按钮）。

        调用前必须已确认网格停在顶部（见 `_reset_grid_to_top`）。

        Args:
            stop_event: 中断信号。
            max_cards: 最多扫描多少张就停下，``None`` 表示扫完整个范围。
                仅供联调/试跑时缩短耗时使用。
            expected_count: 界面显示的筛选结果数量。**仅作为核对参考**，
                不参与限流——实测该读数并不可靠（同一范围可能读到 80，实际 297），
                若拿它当上限会静默截断真实数据。真正保证不多算的是跨页重叠对齐。
        """
        scanned: list[ScannedEssence] = []
        probe = self._probe_size()
        page = 1
        previous_page_fps: list[tuple] | None = None
        stop_after_this_page = False
        limit = max_cards

        while page <= MAX_PAGES_PER_SCOPE:
            if stop_event.is_set():
                break
            image = self._image_source.screenshot()
            page_full = True
            page_items: list[ScannedEssence] = []

            for row, col, x, y in self._cells():
                if stop_event.is_set():
                    break
                if limit is not None and len(scanned) + len(page_items) >= limit:
                    logger.info(
                        "已达扫描上限 {} 张（界面数量 {}），结束本范围。",
                        limit,
                        expected_count,
                    )
                    scanned.extend(page_items)
                    return scanned
                if not self._empty_slot.is_occupied(image, (x, y), probe):
                    page_full = False
                    break

                self._window_actions.click(x, y)
                self._window_actions.wait(CARD_SETTLE_SECONDS)
                data = recognize_essence(self._image_source, self.ctx, self._profile)
                page_items.append(
                    ScannedEssence(address=ScopeAddress(page, row, col), data=data)
                )
                # 识别后画面已变（右侧面板），后续格位判定仍用原网格图
                image = self._image_source.screenshot()

            # 跨页重叠消除。
            # 游戏在滚到底部时列表是**底部对齐**的：最后一屏显示的是"最后 N 张"，
            # 因此它可能与上一页有部分重叠（297 张、每屏 54 张时，第 6 屏显示的
            # 是第 244~297 张，与第 5 屏的 217~270 重叠 27 张）。这种重叠不会
            # 触发空槽判定——格位上全是真卡——必须按"上一页尾部 == 本页头部"
            # 逐张对齐后把重复的部分去掉。
            page_fps = [self._item_fingerprint(item) for item in page_items]
            overlap = 0
            if previous_page_fps is not None and page_fps:
                overlap = self._overlap_length(previous_page_fps, page_fps)
            if overlap and overlap >= len(page_items):
                logger.warning(
                    "第 {} 页与上一页完全相同（重叠 {} 张），判定列表未翻动，停止。",
                    page,
                    overlap,
                )
                break
            if overlap:
                logger.info(
                    "第 {} 页开头 {} 张与上一页尾部重复（底部对齐导致重叠），已跳过。",
                    page,
                    overlap,
                )
                page_items = page_items[overlap:]
            # 下一轮比较的是"本页实际显示的完整内容"，即未去掉重叠前的序列
            previous_page_fps = page_fps

            # 界面数量只做核对，**不截断**：实测该读数可能错得很离谱
            #（同一范围读到 80，实际 297），拿它当上限会静默丢掉真实数据。
            if expected_count is not None and len(scanned) + len(page_items) > expected_count:
                logger.warning(
                    "第 {} 页：累计将达 {} 张，超过界面读数 {} 张——界面读数可能不准，"
                    "以实际扫描为准继续。",
                    page,
                    len(scanned) + len(page_items),
                    expected_count,
                )

            scanned.extend(page_items)
            logger.info(
                "第 {} 页扫描完成：本页新增 {} 张，累计 {} 张。",
                page,
                len(page_items),
                len(scanned),
            )

            if not page_full:
                logger.info("第 {} 页未满，已到列表末尾。", page)
                break
            if stop_after_this_page:
                logger.info("上一轮已判定这是最后一页，扫描结束（共 {} 页）。", page)
                break
            if limit is not None and len(scanned) >= limit:
                # 已到上限，不必再翻页（翻页会白白拖动一次列表）
                logger.info("已达扫描上限 {} 张，不再翻页。", limit)
                return scanned

            moved, is_last = self._turn_page(stop_event)
            if not moved:
                logger.info("列表已在底部，扫描结束（共 {} 页）。", page)
                break
            page += 1
            stop_after_this_page = is_last
            logger.info(
                "已翻到第 {} 页{}。",
                page,
                "（滚动条已到底，这是最后一页）" if is_last else "",
            )

        logger.info("范围扫描完成：共 {} 张、{} 页。", len(scanned), page)
        return scanned

    @staticmethod
    def _item_fingerprint(item: ScannedEssence) -> tuple:
        """单张基质的内容指纹（词条 + 等级 + 稀有度），用于跨页重叠对齐。"""
        return (
            tuple(item.data.stats),
            tuple(item.data.levels),
            str(item.data.rarity),
        )

    @staticmethod
    def _overlap_length(previous: Sequence[tuple], current: Sequence[tuple]) -> int:
        """返回 ``current`` 开头与 ``previous`` 结尾重叠的元素个数。

        列表底部对齐时，最后一屏会重复上一屏的尾部内容；按"最长后缀 == 前缀"
        精确对齐，而不是靠内容去重（不同卡片可以有完全相同的词条与等级）。
        """
        max_k = min(len(previous), len(current))
        for k in range(max_k, 0, -1):
            if list(previous[-k:]) == list(current[:k]):
                return k
        return 0

    # ── 判定 ────────────────────────────────────────────────

    def _plan(self, scanned: list[ScannedEssence], user_setting) -> ScopePlan:
        """把扫描结果转成 `KeepRecord` 并产出保留计划。"""
        records: list[KeepRecord] = []
        for order, item in enumerate(scanned):
            data = item.data
            records.append(
                KeepRecord(
                    stats=list(data.stats),
                    stat_types=list(data.stat_types),
                    levels=list(data.levels),
                    rarity=data.rarity,
                    abandon=data.abandon_label,
                    locked=data.lock_label,
                    order=order,
                    address=item.address,
                )
            )

        return plan_scope(
            records,
            keep_n=getattr(user_setting, "keep_rule_n", DEFAULT_KEEP_N),
        )

    # ── 第二趟：执行 ────────────────────────────────────────

    def _apply_plan(
        self,
        stop_event: threading.Event,
        scanned: list[ScannedEssence],
        plan: ScopePlan,
    ) -> None:
        """回到页首，只对需要动作的格位重新识别并执行。"""
        by_address = {item.address: item for item in scanned}
        targets = {
            decision.candidate.record.address: decision
            for decision in plan.decisions
            if decision.candidate.record.address is not None
        }
        if not targets:
            return

        if not self._reset_grid_to_top(stop_event):
            logger.warning("无法把基质列表滚回顶部，跳过动作执行（不做任何弃置）。")
            return

        user_setting = self._user_setting_manager.get_user_setting()
        applied = 0
        mismatched = 0
        consecutive_mismatches = 0
        page = 1
        while page <= MAX_PAGES_PER_SCOPE:
            if stop_event.is_set():
                break
            page_targets = {
                (row, col): address
                for address in targets
                if address.page == page
                for (row, col) in [(address.row, address.col)]
            }

            for row, col, x, y in self._cells():
                if stop_event.is_set():
                    break
                key = (row, col)
                if key not in page_targets:
                    continue
                address = page_targets[key]
                item = by_address.get(address)
                decision = targets[address]
                if item is None:
                    continue

                self._window_actions.click(x, y)
                self._window_actions.wait(CARD_SETTLE_SECONDS)
                data = recognize_essence(self._image_source, self.ctx, self._profile)

                if not self._same_matrix(item.data, data):
                    logger.warning(
                        "第 {} 页 (行{},列{}) 的基质与第一趟不一致，跳过以免误操作。",
                        page,
                        row,
                        col,
                    )
                    mismatched += 1
                    consecutive_mismatches += 1
                    # 兜底：连续多张都对不上，说明列表已经变了（例如弃置会移动元素）。
                    # 此时继续按位置操作的风险远大于收益，直接放弃本范围剩余动作。
                    if consecutive_mismatches >= MAX_CONSECUTIVE_MISMATCHES:
                        logger.warning(
                            "连续 {} 张基质与第一趟记录不一致，判定列表已变动，"
                            "放弃本范围剩余的 {} 项动作（已处理的不会回退）。",
                            consecutive_mismatches,
                            len(targets) - applied - mismatched,
                        )
                        return
                    continue
                consecutive_mismatches = 0

                actions = decide_actions(
                    data,
                    EvaluationResult(quality=EssenceQuality.TREASURE, log_message=""),
                    user_setting,
                    target_action=decision.action,
                )
                for action in actions:
                    if action.type is ActionType.CLICK_LOCK:
                        pos = self._profile.LOCK_BUTTON_POS
                    else:
                        pos = self._profile.DEPRECATE_BUTTON_POS
                    self._window_actions.click(pos.x, pos.y)
                    self._window_actions.wait(CARD_SETTLE_SECONDS)
                    applied += 1
                    logger.info(action.log_message)

            if page >= max((addr.page for addr in targets), default=1):
                break
            moved, _is_last = self._turn_page(stop_event)
            if not moved:
                logger.warning(
                    "执行阶段翻页未产生位移（目标页 {} 未到达），剩余动作放弃。", 
                    max((addr.page for addr in targets), default=1),
                )
                break
            page += 1

        logger.debug("动作执行完成：生效 {} 次、指纹不一致跳过 {} 次。", applied, mismatched)

    @staticmethod
    def _same_matrix(first: EssenceData, second: EssenceData) -> bool:
        """比较两张基质的识别结果是否指向同一张卡。"""
        fp_a = fingerprint(list(first.stats), str(first.rarity), list(first.levels))
        fp_b = fingerprint(list(second.stats), str(second.rarity), list(second.levels))
        return fp_a == fp_b


__all__ = [
    "KeepRuleScannerEngine",
    "ScannedEssence",
    "ScopeAddress",
]
