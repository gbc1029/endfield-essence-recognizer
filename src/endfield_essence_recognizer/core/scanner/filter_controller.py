"""驱动游戏内筛选面板：打开、重置、勾选「能力值」、保存、读结果数量。

按 `docs/KEEP_RULE_REDESIGN.md` 第 9 节，处理流程以「筛选范围」为循环单位；
本模块只负责把某个范围**设置好**并读回结果数量，不负责扫描与判定。

设计约束：

- 只依赖 `ImageSource` / `WindowActions` 两个既有协议，不新增窗口操作能力；
- 「回到列表顶部」用**关闭再打开**实现（不引入滚轮/滚动条驱动）；
- 每步都以"重新截图识别"确认结果，任何一步对不上就返回失败，绝不盲点。
"""

from dataclasses import dataclass
from datetime import datetime

from endfield_essence_recognizer.core.interfaces import ImageSource, WindowActions
from endfield_essence_recognizer.core.layout.base import ResolutionProfile
from endfield_essence_recognizer.core.path import get_logs_dir
from endfield_essence_recognizer.core.recognition.tasks.filter_panel import (
    Chip,
    FilterPanelRecognizer,
    FilterPanelState,
)
from endfield_essence_recognizer.utils.log import logger

#: 每次点击后等待界面稳定的秒数。
DEFAULT_SETTLE_SECONDS = 0.9

#: 打开/关闭面板的最大尝试次数。
DEFAULT_MAX_ATTEMPTS = 3

#: 勾选后轮询「筛选结果 N」的次数与间隔。
#: 勾选会触发列表重新过滤，徽标刷新有延迟；实测偶发"点击后立刻截图徽标还未更新"，
#: 因此必须轮询而不是读一次就下结论。
DEFAULT_COUNT_POLL_ATTEMPTS = 6
DEFAULT_COUNT_POLL_INTERVAL = 0.3


@dataclass
class FilterScopeResult:
    """一次"设置筛选范围"的结果。"""

    ok: bool
    count: int | None = None
    """筛选结果数量；``None`` 表示没读出来（可能是 0 项，也可能识别失败）。"""

    detail: str = ""


class FilterController:
    """在游戏内设置「能力值」筛选，并读回结果数量。"""

    def __init__(
        self,
        image_source: ImageSource,
        window_actions: WindowActions,
        layout: ResolutionProfile,
        recognizer: FilterPanelRecognizer | None = None,
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        count_poll_attempts: int = DEFAULT_COUNT_POLL_ATTEMPTS,
        count_poll_interval: float = DEFAULT_COUNT_POLL_INTERVAL,
    ) -> None:
        self._image_source = image_source
        self._actions = window_actions
        self._layout = layout
        self._recognizer = recognizer or FilterPanelRecognizer()
        self._settle = float(settle_seconds)
        self._max_attempts = max(1, int(max_attempts))
        self._count_poll_attempts = max(1, int(count_poll_attempts))
        self._count_poll_interval = max(0.0, float(count_poll_interval))

    # ── 观测 ────────────────────────────────────────────────

    def observe(self) -> FilterPanelState:
        """截一帧并识别筛选面板状态。"""
        return self._observe()[1]

    def _observe(self) -> tuple[object, FilterPanelState]:
        """截一帧，同时返回**这一帧的原始图像**与识别结果。

        轮询读数量失败时需要把那一帧存盘定位，故保留图像；对外仍只暴露
        `observe()` 的状态结果。
        """
        image = self._image_source.screenshot()
        return image, self._recognizer.inspect(image)

    def _dump_count_frame(
        self, image: object, state: FilterPanelState, index: int
    ) -> None:
        """把「读不到结果数量」的那一帧存到 ``logs/debug/``，供离线定位。

        只保存失败帧（正常运行时不会写盘）；保存整帧与底部徽标带两张图，
        便于直接判断是"徽标不存在"还是"字形认不出"。
        """
        if image is None or getattr(image, "size", 0) == 0:
            return
        try:
            import cv2

            directory = get_logs_dir() / "debug"
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            stem = f"count_failure_scope{index}_{stamp}"
            full = directory / (stem + "_full.jpg")
            cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tofile(
                str(full)
            )

            height, width = image.shape[:2]
            sx, sy = state.save_center or (width // 2, int(height * 0.74))
            y0 = max(0, sy - int(height * 0.06))
            y1 = min(height, sy + int(height * 0.06))
            band = directory / (stem + "_band.png")
            cv2.imencode(".png", image[y0:y1, 0 : min(width, sx + 80)])[1].tofile(
                str(band)
            )
            logger.debug("[筛选] 已保存失败帧：{}", full)
            logger.debug("[筛选] 已保存徽标带：{}", band)
        except Exception as error:  # 存盘只是辅助手段，失败不应影响扫描
            logger.debug("[筛选] 保存失败帧时出错：{}", error)

    # ── 开关面板 ────────────────────────────────────────────

    def ensure_closed(self) -> bool:
        """确保面板关闭。"""
        close_pos = self._layout.FILTER_CLOSE_POS
        for _ in range(self._max_attempts):
            state = self.observe()
            if not state.open:
                return True
            logger.debug("[筛选] 关闭面板，点击 ({}, {})", close_pos.x, close_pos.y)
            self._actions.click(close_pos.x, close_pos.y)
            self._actions.wait(self._settle)
        return not self.observe().open

    def ensure_open(self) -> FilterPanelState | None:
        """确保面板打开且**内部列表停在顶部**；失败返回 ``None``。

        游戏行为（实测）：筛选面板内部列表只有在用「保存」或「✕」关闭后重新
        打开时才会复位到顶部；点面板外关闭**不会**复位。因此这里一律用 ✕
        关闭再重新打开，并且重开后要重新校验 `at_top`，不能想当然。
        """
        for _ in range(self._max_attempts):
            state = self.observe()
            if state.open and state.at_top:
                return state
            if state.open and not state.at_top:
                logger.debug("[筛选] 面板列表不在顶部，用 ✕ 关闭后重开以复位")
                self.ensure_closed()
            open_pos = self._layout.FILTER_OPEN_POS
            logger.debug("[筛选] 打开面板，点击 ({}, {})", open_pos.x, open_pos.y)
            self._actions.click(open_pos.x, open_pos.y)
            self._actions.wait(self._settle)
            state = self.observe()
            if state.open and state.at_top:
                return state
            logger.debug("[筛选] 面板已打开但列表未停在顶部，将重试")
        logger.warning("[筛选] 无法把筛选面板恢复到'打开且在顶部'的状态")
        return None

    # ── 选择 ────────────────────────────────────────────────

    def reset(self) -> FilterPanelState | None:
        """点击「重置」清空已勾选项。"""
        state = self.observe()
        if not state.open:
            logger.warning("[筛选] 重置失败：面板未打开")
            return None
        if not state.selected_chips:
            return state
        reset_pos = state.reset_center
        if reset_pos is None:
            logger.warning("[筛选] 重置失败：未找到重置按钮")
            return None
        logger.debug("[筛选] 重置筛选，点击 ({}, {})", reset_pos[0], reset_pos[1])
        self._actions.click(reset_pos[0], reset_pos[1])
        self._actions.wait(self._settle)
        state = self.observe()
        if state.selected_chips:
            logger.warning(
                "[筛选] 重置后仍有 {} 项处于选中态", len(state.selected_chips)
            )
            return None
        return state

    def select_primary(self, index: int) -> FilterPanelState | None:
        """勾选第 ``index`` 个「能力值」筛选项（0~4）。

        Returns:
            勾选成功后的面板状态；失败返回 ``None``。
        """
        state = self.observe()
        if not state.open:
            logger.warning("[筛选] 勾选失败：面板未打开")
            return None
        primaries = state.primary_chips
        if not primaries:
            logger.warning("[筛选] 勾选失败：列表不在顶部或未识别出能力值分区")
            return None
        if not 0 <= index < len(primaries):
            logger.warning("[筛选] 勾选失败：能力值下标 {} 越界", index)
            return None

        chip: Chip = primaries[index]
        cx, cy = chip.center
        logger.debug("[筛选] 勾选能力值 #{}，点击 ({}, {})", index, cx, cy)
        self._actions.click(cx, cy)
        self._actions.wait(self._settle)

        # 勾选后列表会重新过滤，选中态与「筛选结果 N」都需要时间刷新。
        # 轮询到"选中态可见且数量可读"为止，避免偶发读空。
        state: FilterPanelState | None = None
        frame: object = None
        for attempt in range(1, self._count_poll_attempts + 1):
            frame, state = self._observe()
            if not state.open:
                logger.warning("[筛选] 勾选能力值 #{} 后面板关闭了", index)
                return None
            chips = state.primary_chips
            selected = 0 <= index < len(chips) and chips[index].selected
            if not selected:
                if attempt == self._count_poll_attempts:
                    logger.warning("[筛选] 勾选能力值 #{} 后未观察到选中态", index)
                    return None
                self._actions.wait(self._count_poll_interval)
                continue
            if state.count is not None:
                if attempt > 1:
                    logger.debug("[筛选] 结果数量在第 {} 次轮询读到", attempt)
                return state
            if attempt == self._count_poll_attempts:
                logger.warning(
                    "[筛选] 勾选后轮询 {} 次仍未读到结果数量（原因：{}）",
                    attempt,
                    state.count_reason or "未知",
                )
                self._dump_count_frame(frame, state, index)
                return state
            self._actions.wait(self._count_poll_interval)
        return state

    def save(self) -> bool:
        """点击「保存」并确认面板关闭。"""
        state = self.observe()
        if not state.open:
            logger.warning("[筛选] 保存失败：面板未打开")
            return False
        save_pos = state.save_center
        if save_pos is None:
            logger.warning("[筛选] 保存失败：未找到保存按钮")
            return False
        logger.debug("[筛选] 保存筛选，点击 ({}, {})", save_pos[0], save_pos[1])
        self._actions.click(save_pos[0], save_pos[1])
        self._actions.wait(self._settle)

        state = self.observe()
        if state.open:
            logger.warning("[筛选] 保存后面板仍未关闭")
            return False
        return True

    # ── 组合动作 ────────────────────────────────────────────

    def apply_primary(self, index: int) -> FilterScopeResult:
        """把筛选设置为「仅勾选第 index 个能力值」并读回结果数量。

        流程：确保打开（且列表在顶部）→ 重置 → 勾选 → 读数量 → 保存。

        Returns:
            `FilterScopeResult`。``ok=False`` 表示流程中断，调用方应中止本轮。
        """
        state = self.ensure_open()
        if state is None:
            return FilterScopeResult(False, detail="无法打开筛选面板")

        if self.reset() is None:
            return FilterScopeResult(False, detail="无法重置筛选")

        state = self.select_primary(index)
        if state is None:
            return FilterScopeResult(False, detail=f"无法勾选能力值 #{index}")

        count = state.count
        if count is None:
            # 勾选后仍读不到数量：可能确实为 0，也可能是识别失败
            logger.warning(
                "[筛选] 能力值 #{} 勾选后未读到结果数量（原因：{}）",
                index,
                state.count_reason or "未知",
            )

        if not self.save():
            return FilterScopeResult(False, count=count, detail="无法保存筛选")

        logger.info("[筛选] 能力值 #{} 筛选完成，结果数量 = {}", index, count)
        return FilterScopeResult(True, count=count)
