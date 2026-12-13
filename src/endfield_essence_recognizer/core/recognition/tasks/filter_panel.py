"""筛选面板的识别：是否打开、各选项的勾选态、以及「筛选结果 N」。

对应 `docs/KEEP_RULE_REDESIGN.md` 第 8 节。设计上刻意**不依赖硬编码坐标表**：

- 芯片（筛选项）的位置由轮廓检测得出，因此面板滚动、分辨率变化都不会失准；
- 勾选态由芯片背景亮度判定（选中时整个芯片反白，未选时为深色），区分度极大；
- 「筛选结果 N」的数字由字形切分 + 模板匹配识别，模板取自实机截图。

本模块只做"看"，不做"点"：点击坐标由调用方从 `FilterPanelState` 里取。
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

import cv2
import numpy as np

from endfield_essence_recognizer.utils.log import logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from cv2.typing import MatLike

#: 芯片的"选中/未选"背景亮度阈值（0~255）。实测：选中 ≈194，未选 ≈18。
DEFAULT_CHIP_SELECTED_BRIGHTNESS: float = 110.0

#: 芯片长宽比的合理范围。实测 400×53 ≈ 7.5。
CHIP_ASPECT_RANGE: tuple[float, float] = (5.0, 10.0)

#: 芯片高度相对画面高度的合理范围（实测 53/1200 ≈ 0.044）。
CHIP_HEIGHT_RATIO_RANGE: tuple[float, float] = (0.025, 0.075)

#: 数字字形的归一化尺寸（保持长宽比后居中填充）。
GLYPH_HEIGHT = 20
GLYPH_WIDTH = 16

#: 模板匹配的最低相似度；低于该值视为无法识别。
MIN_DIGIT_SCORE = 0.80

_TEMPLATE_PACKAGE = "endfield_essence_recognizer"
_TEMPLATE_SUBDIR = "templates/filter_digits"


def normalize_glyph(
    glyph: MatLike, height: int = GLYPH_HEIGHT, width: int = GLYPH_WIDTH
) -> np.ndarray:
    """把字形裁剪块归一化为固定尺寸（**非等比**缩放到整块画布）。

    这里刻意不做"保持长宽比 + 居中填充"。实测表明：同一个数字在不同帧里
    被二值化后，宽度会因为抗锯齿的亚像素位置差 1~2 像素；若保持长宽比，
    这 1~2 像素会被放大成不同的整体缩放比例，使 `0`、`8` 这类笔画环状字
    与模板对不齐——相关系数从 0.97 掉到 0.75，直接跌破阈值。

    改成非等比拉伸后，任何宽度的 `0` 都会映射成同一个 16×20 的椭圆，
    模板与输入走同一条路径，宽度抖动被吸收掉。宽度极小/极大的数字
    （如 `1`）虽然会被拉宽，但模板同样被拉伸，因此判据是一致的。

    Args:
        glyph: 原始字形裁剪块（二值图或灰度图）。
        height: 目标高度。
        width: 目标宽度。

    Returns:
        ``(height, width)`` 的 uint8 灰度图；空输入返回全零图。
    """
    arr = glyph.astype(np.uint8)
    if arr.ndim == 3:
        arr = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    h, w = arr.shape[:2]
    if h == 0 or w == 0:
        return np.zeros((height, width), dtype=np.uint8)
    return cv2.resize(arr, (width, height), interpolation=cv2.INTER_LINEAR)


@dataclass(frozen=True, slots=True)
class DigitMatch:
    """单个字形的识别结果。"""

    digit: str | None
    score: float


@dataclass(frozen=True, slots=True)
class CountReading:
    """「筛选结果 N」的完整读取结果（含失败原因与逐字形得分）。

    失败时 `value` 为 ``None``，`reason` 说明卡在哪一步，
    `matches` 保留每个字形的最优模板与得分，便于离线定位。
    """

    value: int | None
    reason: str = ""
    matches: tuple[DigitMatch, ...] = ()

    @property
    def digits(self) -> str:
        return "".join(match.digit or "?" for match in self.matches)


class DigitTemplateSet:
    """0~9 数字模板集合，用于读取「筛选结果 N」。"""

    def __init__(self, templates: dict[str, np.ndarray]) -> None:
        if not templates:
            raise ValueError("数字模板集合不能为空")
        self._templates = templates

    @property
    def digits(self) -> list[str]:
        """当前可识别的数字字符。"""
        return sorted(self._templates)

    @classmethod
    def load(cls, directory: Path | None = None) -> DigitTemplateSet:
        """从 `templates/filter_digits/` 载入模板。"""
        templates: dict[str, np.ndarray] = {}
        if directory is not None:
            for path in sorted(Path(directory).glob("*.png")):
                raw = np.fromfile(str(path), dtype=np.uint8)
                image = cv2.imdecode(raw, cv2.IMREAD_COLOR)
                if image is None:
                    continue
                templates[path.stem] = normalize_glyph(image)
        else:
            root = resources.files(_TEMPLATE_PACKAGE) / _TEMPLATE_SUBDIR
            for entry in sorted(root.iterdir(), key=lambda p: p.name):
                if not entry.name.endswith(".png"):
                    continue
                raw = entry.read_bytes()
                image = cv2.imdecode(
                    np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR
                )
                if image is None:
                    continue
                templates[Path(entry.name).stem] = normalize_glyph(image)
        if not templates:
            raise FileNotFoundError("未找到任何数字模板")
        return cls(templates)

    def match(self, glyph: MatLike) -> DigitMatch:
        """把一个字形与全部模板比对，返回最优匹配。"""
        candidate = normalize_glyph(glyph)
        best_digit: str | None = None
        best_score = -1.0
        for digit, template in self._templates.items():
            score = float(
                cv2.matchTemplate(candidate, template, cv2.TM_CCOEFF_NORMED)[0][0]
            )
            if score > best_score:
                best_score = score
                best_digit = digit
        if best_score < MIN_DIGIT_SCORE:
            return DigitMatch(digit=None, score=best_score)
        return DigitMatch(digit=best_digit, score=best_score)


@dataclass(frozen=True, slots=True)
class Chip:
    """一个筛选项（芯片）。"""

    x: int
    y: int
    w: int
    h: int
    selected: bool

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2


@dataclass(frozen=True, slots=True)
class FilterPanelState:
    """一次筛选面板观测的完整结果。"""

    open: bool
    """面板是否处于打开状态。"""

    chips: tuple[Chip, ...] = ()
    """检测到的全部芯片，按行优先排序。"""

    count: int | None = None
    """「筛选结果 N」；无法识别时为 ``None``。"""

    count_reason: str = ""
    """数量读取失败的原因（成功时为空串）。

    实测存在两类完全不同的失败：徽标根本不存在（面板没有任何勾选项时
    「筛选结果」整块不显示）、以及徽标存在但字形分数不够。只看
    ``count is None`` 无法区分，故把原因一并带出来，供日志与排查使用。
    """

    save_center: tuple[int, int] | None = None
    """「保存」按钮中心；未检出时为 ``None``。"""

    reset_center: tuple[int, int] | None = None
    """「重置」按钮中心；未检出时为 ``None``。"""

    @property
    def selected_chips(self) -> tuple[Chip, ...]:
        """当前处于选中态的芯片。"""
        return tuple(c for c in self.chips if c.selected)

    @property
    def rows(self) -> tuple[tuple[Chip, ...], ...]:
        """按行分组的芯片（行内从左到右，行间从上到下）。"""
        grouped: list[list[Chip]] = []
        for chip in self.chips:
            if grouped and abs(chip.y - grouped[-1][0].y) <= chip.h * 0.5:
                grouped[-1].append(chip)
            else:
                grouped.append([chip])
        return tuple(tuple(row) for row in grouped)

    @property
    def at_top(self) -> bool:
        """列表是否停在顶部。

        顶部时第一分区（能力值）恰好是 3 + 2 共 5 项；若列表被滚动过，
        前两行的项数分布就会变化（例如 3 + 3），据此判断。
        """
        rows = self.rows
        return len(rows) >= 2 and len(rows[0]) == 3 and len(rows[1]) == 2

    @property
    def primary_chips(self) -> tuple[Chip, ...]:
        """「能力值」分区的 5 个芯片（列表位于顶部时才有效）。

        列表不在顶部时返回空元组，调用方应先滚回顶部再取。
        """
        if not self.at_top:
            return ()
        return self.chips[:5]


class FilterPanelRecognizer:
    """从整帧截图中读取筛选面板状态。"""

    def __init__(
        self,
        templates: DigitTemplateSet | None = None,
        chip_selected_brightness: float = DEFAULT_CHIP_SELECTED_BRIGHTNESS,
    ) -> None:
        self._templates = templates
        self._templates_lookup_done = templates is not None
        self._chip_selected_brightness = float(chip_selected_brightness)

    def _default_templates(self) -> DigitTemplateSet | None:
        """未显式传入模板时，按需从 `templates/filter_digits/` 载入一次。

        这一步**不能省**：默认构造 `FilterPanelRecognizer()` 的调用方（例如
        `FilterController`）如果不带模板，`read_count` 会永远返回「未加载数字模板」，
        结果是"筛选流程一切正常、但数量永远读不到"。实机 4 次运行全部踩在这里。
        只在第一次真正需要读数量时才载入，`is_open` / `detect_chips` 不受影响。
        """
        if self._templates_lookup_done:
            return self._templates
        self._templates_lookup_done = True
        try:
            self._templates = DigitTemplateSet.load()
        except (OSError, FileNotFoundError, ValueError) as error:
            logger.warning("未能载入数字模板，将无法读取「筛选结果 N」：{}", error)
            self._templates = None
        return self._templates

    def inspect(self, image: MatLike) -> FilterPanelState:
        """一次性读取面板是否打开、芯片勾选态、结果数量。"""
        if image is None or image.size == 0:
            return FilterPanelState(open=False, count_reason="截图为空")

        chips = self.detect_chips(image)
        save, reset = self._detect_footer_buttons(image, chips)
        is_open = save is not None and len(chips) > 0

        reading = (
            self.read_count_detailed(image, save)
            if is_open
            else CountReading(None, reason="面板未打开")
        )
        return FilterPanelState(
            open=is_open,
            chips=tuple(chips),
            count=reading.value,
            count_reason=reading.reason,
            save_center=save,
            reset_center=reset,
        )

    def is_open(self, image: MatLike) -> bool:
        """面板是否打开（检出保存按钮且至少有一个芯片）。"""
        if image is None or image.size == 0:
            return False
        save, _ = self._detect_footer_buttons(image)
        return save is not None and bool(self.detect_chips(image))

    # ── 芯片 ────────────────────────────────────────────────

    def detect_chips(self, image: MatLike) -> list[Chip]:
        """检测筛选面板中的芯片，按 (行, 列) 排序。

        做法：取亮结构 → 找矩形轮廓 → 用长宽比与相对高度筛选 →
        按 y 聚类成行，行内按 x 排序。
        """
        gray = self._gray(image)
        height, width = gray.shape[:2]
        mask = (gray > 115).astype(np.uint8) * 255
        mask = cv2.morphologyEx(
            mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=2
        )
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

        min_h = CHIP_HEIGHT_RATIO_RANGE[0] * height
        max_h = CHIP_HEIGHT_RATIO_RANGE[1] * height
        boxes: list[tuple[int, int, int, int, int]] = []
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if h < min_h or h > max_h:
                continue
            aspect = w / h if h else 0.0
            if not (CHIP_ASPECT_RANGE[0] <= aspect <= CHIP_ASPECT_RANGE[1]):
                continue
            if w < 0.1 * width:
                continue
            boxes.append((x, y, w, h, int(cv2.contourArea(contour))))

        # 去掉互相重叠的近似框：保留面积最大的
        boxes.sort(key=lambda b: b[4], reverse=True)
        kept: list[tuple[int, int, int, int]] = []
        for box in boxes:
            if all(not _overlaps(box, other) for other in kept):
                kept.append(box[:4])

        chips = [
            Chip(
                x=x,
                y=y,
                w=w,
                h=h,
                selected=self._is_selected(gray, x, y, w, h),
            )
            for (x, y, w, h) in kept
        ]
        return _sort_grid(chips)

    def _is_selected(self, gray: MatLike, x: int, y: int, w: int, h: int) -> bool:
        """芯片中部空白带的平均亮度高于阈值即视为选中。"""
        x0 = x + int(w * 0.55)
        x1 = x + int(w * 0.80)
        y0 = y + int(h * 0.2)
        y1 = y + h - int(h * 0.2)
        if x1 - x0 < 4 or y1 - y0 < 4:
            return False
        band = gray[y0:y1, x0:x1]
        return float(band.mean()) >= self._chip_selected_brightness

    # ── 底部按钮 ────────────────────────────────────────────

    def _detect_footer_buttons(
        self,
        image: MatLike,
        chips: Sequence[Chip] = (),
    ) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
        """检测底部「重置」「保存」两个按钮（保存按钮更宽，位于右侧）。

        `chips` 用于排除干扰：选中态的芯片背景是亮白色，形态与保存按钮接近，
        不排除的话会被误当成保存按钮。
        """
        gray = self._gray(image)
        height, width = gray.shape[:2]
        y0, y1 = int(height * 0.66), int(height * 0.82)

        mask = (gray[y0:y1] > 170).astype(np.uint8) * 255
        mask = cv2.morphologyEx(
            mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8), iterations=2
        )
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        chip_boxes = [(c.x, c.y, c.w, c.h) for c in chips]
        candidates: list[tuple[int, int, int, int]] = []
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if h < 0.025 * height or h > 0.08 * height:
                continue
            box = (x, y + y0, w, h)
            if any(_overlaps(box, chip_box, tol=2) for chip_box in chip_boxes):
                continue
            candidates.append(box)

        save = None
        reset = None
        # 保存按钮：较宽的长条（实测 310×62，在画面中部偏右）
        wide = [c for c in candidates if c[2] >= 0.10 * width]
        if wide:
            x, y, w, h = max(wide, key=lambda c: c[2])
            save = (x + w // 2, y + h // 2)
        # 重置按钮：保存按钮左侧的圆形（宽度接近高度）
        square = [
            c
            for c in candidates
            if abs(c[2] - c[3]) <= 0.02 * height
            and 0.02 * width <= c[2] <= 0.06 * width
        ]
        if square:
            if save is not None:
                square = [c for c in square if c[0] + c[2] // 2 < save[0]]
            if square:
                x, y, w, h = max(square, key=lambda c: c[0])
                reset = (x + w // 2, y + h // 2)
        return save, reset

    # ── 结果数量 ────────────────────────────────────────────

    def read_count(
        self, image: MatLike, save_center: tuple[int, int] | None = None
    ) -> int | None:
        """读取「筛选结果 N」中的数字；无法识别时返回 ``None``。

        Args:
            image: 整帧截图。
            save_center: 已检出的保存按钮中心。传入可避免重复检测；
                为 ``None`` 时内部自行检测。
        """
        return self.read_count_detailed(image, save_center).value

    def read_count_detailed(
        self, image: MatLike, save_center: tuple[int, int] | None = None
    ) -> CountReading:
        """读取「筛选结果 N」，并返回失败原因与逐字形得分。"""
        templates = self._templates or self._default_templates()
        if templates is None:
            return CountReading(None, reason="未加载数字模板")
        if save_center is None:
            save_center, _ = self._detect_footer_buttons(image)
        if save_center is None:
            return CountReading(None, reason="未找到保存按钮（无法锚定徽标）")
        glyphs = self.extract_count_glyphs(image, save_center)
        if not glyphs:
            return CountReading(None, reason="徽标带内未切出数字字形")
        matches = tuple(templates.match(glyph) for glyph in glyphs)
        bad = [
            f"#{index}='{match.digit}'({match.score:.3f})"
            for index, match in enumerate(matches)
            if match.digit is None
        ]
        if bad:
            return CountReading(
                None,
                reason=f"字形匹配低于阈值 {MIN_DIGIT_SCORE:.2f}：{' '.join(bad)}",
                matches=matches,
            )
        try:
            value = int("".join(match.digit or "" for match in matches))
        except ValueError:
            return CountReading(None, reason="字形拼接失败", matches=matches)
        return CountReading(value, matches=matches)

    def extract_count_glyphs(
        self, image: MatLike, save_center: tuple[int, int] | None = None
    ) -> list[np.ndarray]:
        """切出「筛选结果 N」中的数字字形（从左到右）。

        定位方式：以「保存」按钮为纵向锚点——徽标与保存按钮在同一行，
        因此只在保存按钮中线上下各 4% 高度的窄带里找字形，排除芯片文字
        与面板边框的干扰；再按连通域尺寸筛掉圆形按钮等大块。
        """
        if save_center is None:
            return []
        gray = self._gray(image)
        height, width = gray.shape[:2]
        sx, sy = save_center

        x0 = int(width * 0.05)
        x1 = max(x0 + 1, sx - int(width * 0.02))
        y0 = max(0, sy - int(height * 0.04))
        y1 = min(height, sy + int(height * 0.04))
        if x1 - x0 < 20 or y1 - y0 < 10:
            return []

        sub = gray[y0:y1, x0:x1]
        binary = (sub > 150).astype(np.uint8)
        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(
            binary, connectivity=8
        )

        boxes: list[tuple[int, int, int, int]] = []
        for index in range(1, count):
            x, y, w, h, area = stats[index]
            if h < 10 or h > int(height * 0.03):
                continue
            if w < 2 or area < 8:
                continue
            boxes.append((int(x), int(y), int(w), int(h)))
        if not boxes:
            return []

        boxes.sort(key=lambda b: b[0])
        max_h = max(b[3] for b in boxes)
        # 数字字形比「筛选结果」四个汉字矮，取明显更矮的尾部连续段
        short = [b for b in boxes if b[3] <= max_h * 0.85]
        trailing: list[tuple[int, int, int, int]] = []
        for box in reversed(short):
            if trailing and trailing[-1][0] - (box[0] + box[2]) > max_h * 1.2:
                break
            trailing.append(box)
        trailing.reverse()
        return [binary[y : y + h, x : x + w] * 255 for (x, y, w, h) in trailing]

    # ── 工具 ────────────────────────────────────────────────

    @staticmethod
    def _gray(image: MatLike) -> np.ndarray:
        if image.ndim == 3:
            return cv2.cvtColor(
                np.ascontiguousarray(image[:, :, :3]), cv2.COLOR_BGR2GRAY
            )
        return image


def _overlaps(a: Sequence[int], b: Sequence[int], tol: int = 8) -> bool:
    ax0, ay0, aw, ah = a[0], a[1], a[2], a[3]
    bx0, by0, bw, bh = b[0], b[1], b[2], b[3]
    ax1, ay1 = ax0 + aw, ay0 + ah
    bx1, by1 = bx0 + bw, by0 + bh
    return not (
        ax1 - tol <= bx0 or bx1 - tol <= ax0 or ay1 - tol <= by0 or by1 - tol <= ay0
    )


def _sort_grid(chips: Iterable[Chip]) -> list[Chip]:
    """把芯片按行聚类并排序（行内从左到右）。"""
    ordered = sorted(chips, key=lambda c: (c.y, c.x))
    rows: list[list[Chip]] = []
    for chip in ordered:
        if rows and abs(chip.y - rows[-1][0].y) <= chip.h * 0.5:
            rows[-1].append(chip)
        else:
            rows.append([chip])
    result: list[Chip] = []
    for row in rows:
        result.extend(sorted(row, key=lambda c: c.x))
    return result
