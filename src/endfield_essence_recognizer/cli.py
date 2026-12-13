"""命令行入口：不依赖前端界面，直接运行「按词条组合保留 Top-N」。

设计目标：一条命令就能跑，读的是**真实的用户配置**（`config.json`），
走的是**和界面完全相同的引擎与依赖装配**，只是不需要 webview。

用法（必须以管理员身份运行，否则输入会被 UIPI 丢弃）：

    # 只看计划，不动任何基质（强烈建议第一次先跑这个）
    eer-cli --dry-run --scopes 1

    # 真正执行，只处理第 1 个能力值范围
    eer-cli --scopes 1

    # 全部 5 个范围、每个组合保留 2 个
    eer-cli

    # 只检查环境与配置，不碰游戏
    eer-cli --check

等价的模块调用方式：``python -m endfield_essence_recognizer.cli --dry-run``
"""

import argparse
import sys
import threading
import time

from endfield_essence_recognizer.utils.log import logger

DESCRIPTION = "按「能力值」筛选范围扫描，并对每个词条组合保留 Top-N（其余标记弃用）。"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eer-cli",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只扫描并输出保留/弃置计划，不点击任何弃置或锁定按钮",
    )
    parser.add_argument(
        "--scopes",
        type=int,
        default=None,
        metavar="N",
        help="只处理前 N 个能力值范围（1~5），默认全部",
    )
    parser.add_argument(
        "--keep-n",
        type=int,
        default=None,
        metavar="K",
        help="临时覆盖「无瑕」每个组合保留的数量（1 或 2），不写回配置",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查窗口、分辨率、配置与权限，不产生任何点击",
    )
    return parser


def _require_admin() -> bool:
    """检查是否具备注入输入所需的权限。"""
    try:
        import ctypes

        if not ctypes.windll.shell32.IsUserAnAdmin():
            logger.error("请以管理员身份运行：游戏是管理员进程，普通权限的输入会被丢弃。")
            return False
    except Exception as exc:
        logger.warning("无法检查管理员权限（{}），继续尝试。", exc)
    return True


def _probe_input() -> bool:
    """真正尝试移动一次光标，确认输入注入可用。"""
    try:
        import ctypes

        import win32api

        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        target = (1280, 720)
        win32api.SetCursorPos(target)
        time.sleep(0.2)
        return win32api.GetCursorPos() == target
    except Exception as exc:
        logger.warning("输入自检失败：{}", exc)
        return False


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    from endfield_essence_recognizer.core.layout.factory import build_resolution_profile
    from endfield_essence_recognizer.core.scanner.context import build_scanner_context
    from endfield_essence_recognizer.core.scanner.keep_rule_scanner import (
        KeepRuleScannerEngine,
    )
    from endfield_essence_recognizer.core.window import (
        SUPPORTED_WINDOW_TITLES,
        WindowManager,
    )
    from endfield_essence_recognizer.core.window.adapter import WindowActionsAdapter
    from endfield_essence_recognizer.core.window.scaling import create_scaling_wrappers
    from endfield_essence_recognizer.dependencies.services import get_static_game_data
    from endfield_essence_recognizer.dependencies.settings import (
        default_user_setting_manager,
    )
    from endfield_essence_recognizer.schemas.user_setting import ScanMode

    logger.info("===== 按词条组合保留 Top-N =====")

    setting_manager = default_user_setting_manager()
    setting = setting_manager.get_user_setting()

    if setting.scan_mode != ScanMode.KEEP_RULE:
        logger.warning(
            "当前配置的 scan_mode 是 {}，本命令仍按「按组合保留」运行；"
            "如需界面里也生效，请在设置中改为 keep_rule。",
            setting.scan_mode.value,
        )
    if args.keep_n is not None:
        setting = setting.model_copy(update={"keep_rule_n": args.keep_n})

    logger.info(
        "配置：每个组合保留 {} 个（无瑕）/ 1 个（高纯）、模式={}",
        setting.keep_rule_n,
        "dry-run" if args.dry_run else "执行",
    )

    window = WindowManager(SUPPORTED_WINDOW_TITLES)
    if not window.target_exists:
        logger.error("未找到终末地窗口，请先启动游戏并进入「贵重品库」。")
        return 1

    width, height = window.get_client_size()
    profile = build_resolution_profile(width, height)
    logger.info(
        "游戏客户区 {}x{}，网格 {}x{}",
        width,
        height,
        len(profile.essence_icon_x_list),
        len(profile.essence_icon_y_list),
    )

    if args.check:
        has_admin = _require_admin()
        logger.info("管理员权限 = {}", has_admin)
        logger.info("输入注入自检 = {}", _probe_input())
        logger.info("检查完成，未产生任何点击。")
        return 0

    if not _require_admin():
        return 3
    if not _probe_input():
        logger.error("无法移动光标，输入注入不可用（权限不足或被拦截）。")
        return 3

    adapter = WindowActionsAdapter(window)
    image_source, window_actions = create_scaling_wrappers(adapter, adapter)
    ctx = build_scanner_context(get_static_game_data())

    engine = KeepRuleScannerEngine(
        ctx=ctx,
        image_source=image_source,
        window_actions=window_actions,
        user_setting_manager=setting_manager,
        profile=profile,
        apply_actions=not args.dry_run,
        max_scopes=args.scopes,
    )

    stop_event = threading.Event()
    try:
        import signal

        def _on_signal(_signum, _frame):
            logger.warning("收到中断信号，正在停止...")
            stop_event.set()

        signal.signal(signal.SIGINT, _on_signal)
    except Exception:
        pass

    started = time.time()
    engine.execute(stop_event)
    logger.success("全部完成，用时 {:.0f} 秒。", time.time() - started)
    if args.dry_run:
        logger.info("本次为试运行：没有点击任何弃置或锁定按钮。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
