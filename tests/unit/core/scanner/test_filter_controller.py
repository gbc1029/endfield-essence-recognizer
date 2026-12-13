"""`FilterController` 的集成测试。

用**真实截图**按顺序喂给假的 `ImageSource`，模拟"点击 → 界面变化"的过程，
从而在离线环境下验证控制器的完整流程（打开、重置、勾选、保存、读数）。

截图依赖 `screenshot/` 目录（本地才有），CI 中跳过。
"""

from pathlib import Path

import cv2
import numpy as np
import pytest

from endfield_essence_recognizer.core.layout.res_1080p import Resolution1080p
from endfield_essence_recognizer.core.recognition.tasks.filter_panel import (
    DigitTemplateSet,
    FilterPanelRecognizer,
)
from endfield_essence_recognizer.core.scanner.filter_controller import (
    FilterController,
    FilterScopeResult,
)


def _repo_root() -> Path:
    """向上找到仓库根（含 pyproject.toml 的那一层）。"""
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return Path(__file__).resolve().parents[-1]


SHOTS = _repo_root() / "screenshot"

pytestmark = [
    pytest.mark.skip_in_ci,
    pytest.mark.skipif(not SHOTS.is_dir(), reason="缺少 screenshot/ 实机截图目录"),
]

# 场景截图
CLOSED = "屏幕截图 2026-12-13 165844.png"        # 面板未打开
OPEN_EMPTY = "屏幕截图 2026-12-13 134606.png"    # 打开、未勾选、列表在顶部
OPEN_SELECTED = "屏幕截图 2026-12-13 170003.png"  # 打开、敏捷+力量+攻击 已勾选、数量 80
OPEN_SCROLLED = "屏幕截图 2026-12-13 170049.png"  # 打开、列表被滚动过、数量 24


def imread_unicode(path: Path):
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


_CACHE: dict[str, np.ndarray] = {}


def shot(name: str) -> np.ndarray:
    if name not in _CACHE:
        path = SHOTS / name
        if not path.exists():
            pytest.skip(f"缺少截图 {name}")
        image = imread_unicode(path)
        if image is None:
            pytest.skip(f"无法读取截图 {name}")
        _CACHE[name] = image
    return _CACHE[name]


class ScriptedImageSource:
    """按顺序返回预设截图；用完后一直返回最后一张。"""

    def __init__(self, names: list[str]) -> None:
        self._names = names
        self.index = 0
        self.screenshot_calls = 0

    def screenshot(self, relative_region=None):
        self.screenshot_calls += 1
        name = self._names[min(self.index, len(self._names) - 1)]
        self.index += 1
        return shot(name)

    def get_client_size(self) -> tuple[int, int]:
        height, width = shot(self._names[0]).shape[:2]
        return width, height


class RecordingWindowActions:
    """记录所有点击与等待。"""

    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []
        self.waits: list[float] = []

    @property
    def target_exists(self) -> bool:
        return True

    @property
    def target_is_active(self) -> bool:
        return True

    def restore(self) -> bool:
        return False

    def activate(self) -> bool:
        return False

    def show(self) -> bool:
        return False

    def click(self, relative_x: int, relative_y: int) -> None:
        self.clicks.append((relative_x, relative_y))

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)

    def progressive_drag(self, *args, **kwargs):
        raise AssertionError("筛选流程不应触发拖拽")


@pytest.fixture(scope="module")
def recognizer() -> FilterPanelRecognizer:
    return FilterPanelRecognizer(templates=DigitTemplateSet.load())


@pytest.fixture
def layout() -> Resolution1080p:
    return Resolution1080p()


def make_controller(recognizer, layout, names: list[str]):
    source = ScriptedImageSource(names)
    actions = RecordingWindowActions()
    controller = FilterController(
        image_source=source,
        window_actions=actions,
        layout=layout,
        recognizer=recognizer,
        settle_seconds=0.0,
    )
    return controller, source, actions


def test_controller_default_recognizer_can_read_count(layout):
    """不传 `recognizer` 时（生产路径）也必须能读「筛选结果 N」。

    默认构造的 `FilterPanelRecognizer()` 曾经不载入数字模板，导致真机 4/4
    运行全部报「未加载数字模板」而读不到数量；本用例专门守住这条默认路径。
    """
    controller = FilterController(
        image_source=ScriptedImageSource([OPEN_SELECTED]),
        window_actions=RecordingWindowActions(),
        layout=layout,
        settle_seconds=0.0,
    )

    state = controller.observe()

    assert state.open is True
    assert state.count_reason == ""
    assert state.count == 80


# ── ensure_open ───────────────────────────────────────────────


def test_ensure_open_when_already_open_does_not_click(recognizer, layout):
    controller, _source, actions = make_controller(recognizer, layout, [OPEN_EMPTY])

    state = controller.ensure_open()

    assert state is not None
    assert state.open is True
    assert actions.clicks == []


def test_ensure_open_clicks_funnel_when_closed(recognizer, layout):
    controller, _source, actions = make_controller(
        recognizer, layout, [CLOSED, OPEN_EMPTY]
    )

    state = controller.ensure_open()

    assert state is not None
    assert state.open is True
    assert actions.clicks == [(layout.FILTER_OPEN_POS.x, layout.FILTER_OPEN_POS.y)]


def test_ensure_open_resets_scrolled_list_by_reopening(recognizer, layout):
    # 已打开但列表被滚动过 → 关闭 → 重新打开（回到顶部）
    controller, _source, actions = make_controller(
        recognizer,
        layout,
        [
            OPEN_SCROLLED,   # 1. ensure_open: 已打开但不在顶部
            OPEN_SCROLLED,   # 2. ensure_closed: 仍打开，点击关闭
            CLOSED,          # 3. ensure_closed: 关闭成功
            OPEN_EMPTY,      # 4. 点击漏斗后：重新打开且在顶部
        ],
    )

    state = controller.ensure_open()

    assert state is not None
    assert state.at_top is True
    assert actions.clicks == [
        (layout.FILTER_CLOSE_POS.x, layout.FILTER_CLOSE_POS.y),
        (layout.FILTER_OPEN_POS.x, layout.FILTER_OPEN_POS.y),
    ]


def test_ensure_open_returns_none_when_panel_never_opens(recognizer, layout):
    controller, _source, _actions = make_controller(recognizer, layout, [CLOSED])

    assert controller.ensure_open() is None


def test_ensure_open_retries_until_list_is_at_top(recognizer, layout):
    """重开后仍未在顶部时继续重试，直到真正停在顶部。"""
    controller, _source, actions = make_controller(
        recognizer,
        layout,
        [
            CLOSED,          # 1. 起初未打开
            OPEN_SCROLLED,   # 2. 打开后列表不在顶部（重开没生效）
            OPEN_SCROLLED,   # 3. 第二轮：仍然不在顶部
            CLOSED,          # 4. 用 ✕ 关闭（返回已关闭）
            OPEN_EMPTY,      # 5. 再打开：这次在顶部
        ],
    )

    state = controller.ensure_open()

    assert state is not None
    assert state.at_top is True
    # 漏斗被点了两次（第一次没复位成功）
    assert actions.clicks == [
        (layout.FILTER_OPEN_POS.x, layout.FILTER_OPEN_POS.y),
        (layout.FILTER_OPEN_POS.x, layout.FILTER_OPEN_POS.y),
    ]


def test_ensure_open_returns_none_when_never_at_top(recognizer, layout):
    """始终拿不到"打开且在顶部"就返回 None，绝不带着未知滚动位置继续。"""
    controller, _source, _actions = make_controller(
        recognizer, layout, [OPEN_SCROLLED]
    )

    assert controller.ensure_open() is None


# ── reset ─────────────────────────────────────────────────────


def test_reset_is_noop_when_nothing_selected(recognizer, layout):
    controller, _source, actions = make_controller(recognizer, layout, [OPEN_EMPTY])

    state = controller.reset()

    assert state is not None
    assert actions.clicks == []


def test_reset_clicks_reset_button_when_something_selected(recognizer, layout):
    controller, _source, actions = make_controller(
        recognizer, layout, [OPEN_SELECTED, OPEN_EMPTY]
    )

    state = controller.reset()

    assert state is not None
    assert state.selected_chips == ()
    # 重置按钮位于保存按钮左侧
    assert len(actions.clicks) == 1
    assert actions.clicks[0][0] < 1500


def test_reset_fails_when_selection_survives(recognizer, layout):
    controller, _source, _actions = make_controller(
        recognizer, layout, [OPEN_SELECTED, OPEN_SELECTED]
    )

    assert controller.reset() is None


# ── select_primary ────────────────────────────────────────────


def test_select_primary_clicks_first_chip(recognizer, layout):
    controller, _source, actions = make_controller(
        recognizer, layout, [OPEN_EMPTY, OPEN_SELECTED]
    )

    state = controller.select_primary(0)

    assert state is not None
    assert state.primary_chips[0].selected is True
    assert len(actions.clicks) == 1
    # 点击位置落在第一个芯片中心附近
    chip = state.primary_chips[0]
    assert abs(actions.clicks[0][0] - chip.center[0]) <= 2
    assert abs(actions.clicks[0][1] - chip.center[1]) <= 2


def test_select_primary_rejects_out_of_range(recognizer, layout):
    controller, _source, actions = make_controller(recognizer, layout, [OPEN_EMPTY])

    assert controller.select_primary(5) is None
    assert actions.clicks == []


def test_select_primary_fails_when_selection_not_observed(recognizer, layout):
    # 点击后界面没有变化（仍无选中态）→ 视为失败
    controller, _source, _actions = make_controller(
        recognizer, layout, [OPEN_EMPTY, OPEN_EMPTY]
    )

    assert controller.select_primary(0) is None


# ── save ──────────────────────────────────────────────────────


def test_save_clicks_save_button_and_confirms_close(recognizer, layout):
    controller, _source, actions = make_controller(
        recognizer, layout, [OPEN_SELECTED, CLOSED]
    )

    assert controller.save() is True
    assert len(actions.clicks) == 1
    # 保存按钮在画面右侧
    assert actions.clicks[0][0] > 1300


def test_save_fails_when_panel_stays_open(recognizer, layout):
    controller, _source, _actions = make_controller(
        recognizer, layout, [OPEN_SELECTED, OPEN_SELECTED]
    )

    assert controller.save() is False


def test_save_fails_when_panel_closed(recognizer, layout):
    controller, _source, actions = make_controller(recognizer, layout, [CLOSED])

    assert controller.save() is False
    assert actions.clicks == []


# ── apply_primary（完整流程）────────────────────────────────────


def test_apply_primary_full_flow(recognizer, layout):
    """打开 → 重置 → 勾选 → 读数 → 保存 的完整链路。"""
    controller, _source, actions = make_controller(
        recognizer,
        layout,
        [
            CLOSED,          # 1. ensure_open: 初始关闭
            OPEN_EMPTY,      # 2. ensure_open: 打开后（顶部、无选中）
            OPEN_EMPTY,      # 3. reset: 无选中，直接返回
            OPEN_EMPTY,      # 4. select_primary: 点击前的状态
            OPEN_SELECTED,   # 5. select_primary: 点击后（敏捷已选，数量 80）
            OPEN_SELECTED,   # 6. save: 点击保存前
            CLOSED,          # 7. save: 保存后面板关闭
        ],
    )

    result = controller.apply_primary(0)

    assert isinstance(result, FilterScopeResult)
    assert result.ok is True
    assert result.count == 80
    assert len(actions.clicks) == 3  # 漏斗、芯片、保存
    assert actions.clicks[0] == (layout.FILTER_OPEN_POS.x, layout.FILTER_OPEN_POS.y)
    assert actions.clicks[2][0] > 1300  # 保存按钮


def test_apply_primary_aborts_when_panel_cannot_open(recognizer, layout):
    controller, _source, _actions = make_controller(recognizer, layout, [CLOSED])

    result = controller.apply_primary(0)

    assert result.ok is False
    assert "打开" in result.detail


def test_apply_primary_aborts_when_selection_not_observed(recognizer, layout):
    controller, _source, _actions = make_controller(
        recognizer,
        layout,
        [OPEN_EMPTY, OPEN_EMPTY, OPEN_EMPTY, OPEN_EMPTY, OPEN_EMPTY],
    )

    result = controller.apply_primary(0)

    assert result.ok is False
    assert "勾选" in result.detail
