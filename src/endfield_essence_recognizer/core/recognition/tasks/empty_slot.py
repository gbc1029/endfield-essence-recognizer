"""筛选视图内的网格空槽判定。

全量扫描时网格恒为满格（9×5），点击任意格位都能选中一张卡；但按筛选范围
处理时网格通常不满，末尾是空槽。点击空槽**不会改变右侧信息面板**，若照旧
读取面板，就会把上一张卡的数据重复识别一遍（并可能因此误判保留/弃置）。

因此扫描循环在点开每一格之前，必须先判断该格位是否真的有卡。

判定思路（不依赖模板匹配，避免为"空格"单独维护模板）：

- 有卡的格位：图标本身色彩饱和、整体亮度较高；
- 空槽：只有深色底纹，亮度低、几乎没有饱和像素。

两个判据取"或"：只要有明显色彩或足够亮，就认为有卡——宁可多认一次，
也不要漏掉真实的卡（漏掉会导致该卡永远不被处理）。
"""

from dataclasses import dataclass

import cv2
import numpy as np
from cv2.typing import MatLike

#: 判定为"有卡"所需的平均亮度（0~255）。需真机标定。
DEFAULT_MIN_BRIGHTNESS: float = 70.0

#: 判定为"有卡"所需的饱和像素占比。需真机标定。
DEFAULT_MIN_COLOR_RATIO: float = 0.06

#: 统计"饱和像素"时的饱和度下限（OpenCV HSV 的 S 通道，0~255）。
DEFAULT_SATURATION_THRESHOLD: int = 60

#: 统计"饱和像素"时的明度下限（OpenCV HSV 的 V 通道，0~255）。
DEFAULT_VALUE_THRESHOLD: int = 60


@dataclass(frozen=True, slots=True)
class SlotOccupancy:
    """单个格位的占用判定结果。"""

    occupied: bool
    """是否认为该格位有卡。"""

    brightness: float
    """采样区域的平均亮度（V 通道均值，0~255）。"""

    color_ratio: float
    """采样区域内"饱和像素"的占比（0~1）。"""

    reason: str
    """判定原因的简短说明，供日志使用。"""

    @property
    def score(self) -> float:
        """两个判据中较强的一项，便于日志里横向比较。"""
        return max(self.brightness / 255.0, self.color_ratio)


class SlotOccupancyDetector:
    """判断基质网格的某个格位是否为空槽。"""

    def __init__(
        self,
        min_brightness: float = DEFAULT_MIN_BRIGHTNESS,
        min_color_ratio: float = DEFAULT_MIN_COLOR_RATIO,
        saturation_threshold: int = DEFAULT_SATURATION_THRESHOLD,
        value_threshold: int = DEFAULT_VALUE_THRESHOLD,
    ) -> None:
        self._min_brightness = float(min_brightness)
        self._min_color_ratio = float(min_color_ratio)
        self._saturation_threshold = int(saturation_threshold)
        self._value_threshold = int(value_threshold)

    def inspect(
        self,
        image: MatLike,
        center: tuple[int, int],
        size: int,
    ) -> SlotOccupancy:
        """检查以 `center` 为中心、边长 `size` 的方形区域。

        Args:
            image: 逻辑坐标系的整帧截图（BGR）。
            center: 格位中心坐标 ``(x, y)``。
            size: 采样方形边长（像素）。小于 8 时直接视为无法判定。

        Returns:
            `SlotOccupancy`。区域越界或尺寸非法时返回 ``occupied=False``，
            由调用方决定是否视为"扫描结束"。
        """
        roi = self._crop(image, center, size)
        if roi is None:
            return SlotOccupancy(
                occupied=False,
                brightness=0.0,
                color_ratio=0.0,
                reason="采样区域无效（越界或尺寸非法）",
            )

        hsv = cv2.cvtColor(np.ascontiguousarray(roi[:, :, :3]), cv2.COLOR_BGR2HSV)
        value = hsv[:, :, 2]
        saturation = hsv[:, :, 1]

        brightness = float(value.mean())
        colored = (saturation >= self._saturation_threshold) & (
            value >= self._value_threshold
        )
        color_ratio = float(colored.mean())

        if brightness >= self._min_brightness:
            return SlotOccupancy(
                occupied=True,
                brightness=brightness,
                color_ratio=color_ratio,
                reason=f"亮度 {brightness:.1f} ≥ {self._min_brightness:.1f}",
            )
        if color_ratio >= self._min_color_ratio:
            return SlotOccupancy(
                occupied=True,
                brightness=brightness,
                color_ratio=color_ratio,
                reason=f"色彩占比 {color_ratio:.3f} ≥ {self._min_color_ratio:.3f}",
            )
        return SlotOccupancy(
            occupied=False,
            brightness=brightness,
            color_ratio=color_ratio,
            reason=f"亮度 {brightness:.1f}、色彩占比 {color_ratio:.3f} 均低于阈值",
        )

    def is_occupied(self, image: MatLike, center: tuple[int, int], size: int) -> bool:
        """`inspect` 的布尔简写。"""
        return self.inspect(image, center, size).occupied

    @staticmethod
    def _crop(
        image: MatLike, center: tuple[int, int], size: int
    ) -> MatLike | None:
        """按中心与边长裁剪；越界部分被裁掉，裁完为空则返回 None。"""
        if size < 8 or image.size == 0:
            return None
        height, width = image.shape[:2]
        half = size // 2
        x0 = max(0, center[0] - half)
        y0 = max(0, center[1] - half)
        x1 = min(width, center[0] + half)
        y1 = min(height, center[1] + half)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return None
        return image[y0:y1, x0:x1]
