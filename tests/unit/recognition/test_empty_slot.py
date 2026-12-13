"""空槽判定 `SlotOccupancyDetector` 的单元测试（全合成图，不依赖真机截图）。"""

import numpy as np
import pytest

from endfield_essence_recognizer.core.recognition.tasks.empty_slot import (
    DEFAULT_MIN_BRIGHTNESS,
    DEFAULT_MIN_COLOR_RATIO,
    SlotOccupancyDetector,
)

SIZE = 40


def solid(color, shape=(120, 120, 3)):
    """生成整幅纯色 BGR 图。"""
    image = np.zeros(shape, dtype=np.uint8)
    image[:, :] = color
    return image


def card_like(shape=(120, 120, 3)):
    """模拟"有卡"：深色底 + 彩色图标块 + 浅色边框。"""
    image = np.full(shape, 30, dtype=np.uint8)
    image[20:100, 20:100] = (60, 120, 220)  # 橙色图标
    image[16:20, 16:104] = (200, 200, 200)  # 亮边框
    return image


@pytest.fixture
def detector():
    return SlotOccupancyDetector()


def test_dark_placeholder_is_empty(detector):
    result = detector.inspect(solid((25, 25, 25)), (60, 60), SIZE)

    assert result.occupied is False
    assert result.brightness < DEFAULT_MIN_BRIGHTNESS
    assert result.color_ratio < DEFAULT_MIN_COLOR_RATIO
    assert result.reason


def test_card_like_slot_is_occupied(detector):
    result = detector.inspect(card_like(), (60, 60), SIZE)

    assert result.occupied is True
    assert result.reason


def test_bright_but_colorless_slot_is_occupied(detector):
    # 纯灰白、饱和度为 0，但亮度足够高——例如卡片的高光边框
    result = detector.inspect(solid((210, 210, 210)), (60, 60), SIZE)

    assert result.occupied is True
    assert result.color_ratio == pytest.approx(0.0, abs=1e-6)


def test_dark_but_saturated_slot_is_occupied(detector):
    # 深红：亮度低于阈值，但饱和度高，仍应判为有卡（宁可多认一次）
    result = detector.inspect(solid((0, 0, 60)), (60, 60), SIZE)

    assert result.occupied is True
    assert result.brightness < DEFAULT_MIN_BRIGHTNESS
    assert result.color_ratio > DEFAULT_MIN_COLOR_RATIO


def test_center_outside_image_is_empty(detector):
    result = detector.inspect(card_like(), (500, 500), SIZE)

    assert result.occupied is False
    assert "无效" in result.reason


def test_too_small_size_is_empty(detector):
    result = detector.inspect(card_like(), (60, 60), 4)

    assert result.occupied is False


def test_empty_image_is_empty(detector):
    result = detector.inspect(np.zeros((0, 0, 3), dtype=np.uint8), (10, 10), SIZE)

    assert result.occupied is False


def test_partial_out_of_bounds_still_works(detector):
    # 中心靠近右下角，裁剪会被截断；剩余区域仍是亮的，应照常判为有卡
    result = detector.inspect(solid((210, 210, 210)), (115, 115), SIZE)

    assert result.occupied is True


def test_is_occupied_alias_matches_inspect(detector):
    image = card_like()

    assert detector.is_occupied(image, (60, 60), SIZE) is (
        detector.inspect(image, (60, 60), SIZE).occupied
    )


def test_thresholds_are_configurable():
    image = solid((80, 80, 80))  # 亮度 80

    strict = SlotOccupancyDetector(min_brightness=200.0, min_color_ratio=1.0)
    lenient = SlotOccupancyDetector(min_brightness=50.0, min_color_ratio=1.0)

    assert strict.inspect(image, (60, 60), SIZE).occupied is False
    assert lenient.inspect(image, (60, 60), SIZE).occupied is True


def test_score_prefers_stronger_signal(detector):
    bright = detector.inspect(solid((255, 255, 255)), (60, 60), SIZE)
    dark = detector.inspect(solid((0, 0, 0)), (60, 60), SIZE)

    assert bright.score == pytest.approx(1.0)
    assert dark.score == pytest.approx(0.0)


def test_four_channel_image_is_accepted(detector):
    image = np.zeros((120, 120, 4), dtype=np.uint8)
    image[:, :] = (200, 200, 200, 255)

    assert detector.inspect(image, (60, 60), SIZE).occupied is True
