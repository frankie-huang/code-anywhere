#!/usr/bin/env python3
"""setup.sh uninstall 交互式卸载脚本

由 setup.sh uninstall 子命令调用，不直接执行。

用法:
    python3 setup_uninstall.py <source_dir>

参数:
    source_dir: 项目根目录

流程:
    1 总确认（默认取消；取消即零副作用）
    2 停服务（失败即以退出码 1 中止，后续步骤不执行）
    3 剔除 Claude / Codex 中本项目的 hook（两个 Agent 一律都扫；有读取或
      写回失败时不给删除源码目录的命令，退出码 1）
    4 清理 __pycache__
    5 逐项询问是否删除 runtime/、log/、.env（默认保留）
"""

import os
import shlex
import shutil
import sys
from typing import List, Tuple

from setup_common import (
    Terminal, TerminalUI, ServiceManager, ClaudeHookConfigurator, CodexHookConfigurator
)


# =============================================================================
# UninstallWizard — 卸载编排
# =============================================================================

# 数据项：(标签, 相对路径, 预期类型, 说明)
DataItem = Tuple[str, str, str, str]


class UninstallWizard:
    """卸载编排：停服务、剔 hook、清缓存，数据文件逐项询问

    与安装向导（setup_init.py 的 SetupInit）相对，复用 setup_common 的
    基础设施（TerminalUI / ServiceManager / JsonHookConfigurator）。不读
    .env：卸载时它可能已被删除，hook 配置器两个 Agent 一律都扫。
    """

    # 卸载不代劳的远端状态：删本地文件不等于远端失效，解散等操作归属不在脚本
    REMOTE_HINT = (
        "以下状态不在卸载范围内，需要时请手动处理：\n"
        "  网关侧绑定（分离部署）—— 飞书：在「已授权」卡片点「解绑」；微信：见使用指南 FAQ\n"
        "  飞书会话群 —— 由群 owner 自行解散"
    )

    # 可选删除的数据项。删除方式按预期类型决定——现场类型不符（如 .env 是目录）
    # 时不删，不超出用户确认的对象
    DATA_ITEMS = (
        ('runtime/', 'runtime', 'dir', '会话记录、绑定信息、微信 token 与 auth_token'),
        ('log/', 'log', 'dir', '运行日志'),
        ('.env', '.env', 'file', '应用凭据等配置'),
    )

    # 卸载时清理 __pycache__ 的范围（相对源码目录）：只扫项目代码目录——
    # 源码目录下若有 .venv/ 等第三方环境，其中的缓存不是本项目产物，删掉
    # 既越界又会刷屏。新增含 Python 的顶层目录时须同步加进来
    CODE_DIRS = ('src', 'tests')

    def __init__(self, source_dir: str) -> None:
        self.source_dir = source_dir
        self.service = ServiceManager(source_dir)
        self.hook_path = os.path.join(source_dir, 'src', 'hook-router.sh')

    def run(self) -> None:
        """执行卸载；总确认选「取消」时不产生任何副作用

        停服失败以退出码 1 中止，hook 移除失败以退出码 1 结束。
        """
        TerminalUI.print_banner("code-anywhere - 卸载")
        # 停服前快照：只处理卸载前就在的数据，停服过程中若建出空目录也不算
        data_items = [item for item in self.DATA_ITEMS
                      if os.path.lexists(os.path.join(self.source_dir, item[1]))]
        if not self._confirm(data_items):
            TerminalUI.print_info("已取消")
            return

        if not self.service.stop():
            # 服务可能仍在运行：hook、缓存、数据的处理都以停服成功为前提
            TerminalUI.print_warning("卸载中止：其余步骤未执行。请先停服，再重新执行卸载")
            sys.exit(1)

        TerminalUI.print_section("移除 Hook 配置")
        hook_error = False
        for configurator in (ClaudeHookConfigurator(self.hook_path),
                             CodexHookConfigurator(self.hook_path)):
            # False 表示读不出或写不进，本项目 hook 可能还留在配置里
            if not configurator.unconfigure():
                hook_error = True

        self._clean_pycache()
        self._ask_remove_data_files(data_items)

        TerminalUI.print_section("卸载流程结束")
        if hook_error:
            # 仍有 hook 指向源码目录：删掉它，Agent 每次触发都会报错
            TerminalUI.print_warning("有 hook 未能移除：请处理上方报错后重新执行卸载，在此之前请勿删除源码目录")
            sys.exit(1)

        TerminalUI.print_text(f"源码目录仍保留在 {self.source_dir}，如需彻底删除可手动执行：")
        # 保留下来与没删掉的数据项都在源码目录内，会随它一并删除
        remaining = [item[0] for item in data_items
                     if os.path.lexists(os.path.join(self.source_dir, item[1]))]
        if remaining:
            TerminalUI.print_warning(f"{'、'.join(remaining)} 仍在源码目录内，会随源码目录一并删除；要保留请先移出")
        TerminalUI.print_text(f"  rm -rf {shlex.quote(self.source_dir)}")

    def _confirm(self, data_items: List[DataItem]) -> bool:
        """总确认：列出将执行的操作与不代劳的远端状态，默认取消"""
        TerminalUI.print_text("即将执行以下操作：")
        TerminalUI.print_text("  1. 停止本项目正在运行的服务")
        TerminalUI.print_text("  2. 移除 Claude Code / Codex 中的本项目 hook（其他 hook 保留）")
        TerminalUI.print_text("  3. 清理本项目的 Python 缓存")
        labels = '、'.join(item[0] for item in data_items)
        if labels:
            TerminalUI.print_text(f"  4. 逐项询问是否删除 {labels}")
        else:
            TerminalUI.print_text("  4. 未发现 runtime/、log/、.env，跳过数据清理")
        idx = TerminalUI.select_option(
            "确认卸载？",
            options=[("取消", "不做任何改动"), ("确认卸载", "立即开始执行以上操作")],
            default=0, hint=self.REMOTE_HINT)
        return idx == 1

    def _clean_pycache(self) -> None:
        """删除 CODE_DIRS 下的 __pycache__；软链只删链接本身，失败只警告"""
        TerminalUI.print_section("清理 Python 缓存")
        attempted = 0
        code_dirs = [os.path.join(self.source_dir, d) for d in self.CODE_DIRS]
        for top in code_dirs:
            for root, dirs, _files in os.walk(top):
                if '__pycache__' not in dirs:
                    continue
                path = os.path.join(root, '__pycache__')
                dirs.remove('__pycache__')
                rel = os.path.relpath(path, self.source_dir)
                attempted += 1
                try:
                    if os.path.islink(path):
                        os.unlink(path)
                    else:
                        shutil.rmtree(path)
                except OSError as e:
                    TerminalUI.print_warning(f"删除失败 {rel}: {e}")
                    continue
                TerminalUI.print_success(f"已删除 {rel}")
        if attempted == 0:
            TerminalUI.print_info("未找到 __pycache__ 目录")

    def _ask_remove_data_files(self, data_items: List[DataItem]) -> None:
        """逐项询问是否删除，默认保留；含凭据与排障材料，不打包删"""
        if data_items:
            TerminalUI.print_section("清理数据文件")
        for label, rel, kind, note in data_items:
            idx = TerminalUI.select_option(
                f"是否删除 {label}？",
                options=[("保留", note), ("删除", "删除后不可恢复")],
                default=0)
            if idx != 1:
                TerminalUI.print_info(f"保留 {label}")
            elif self._remove_path(os.path.join(self.source_dir, rel), kind, label):
                TerminalUI.print_success(f"已删除 {label}")

    @staticmethod
    def _remove_path(path: str, kind: str, label: str) -> bool:
        """按预期类型删除一项数据：软链只删链接本身（不碰指向的内容）

        Returns:
            True 已删除；False 文件已不存在、现场类型与预期不符或删除失败（已警告）
        """
        # 快照之后到询问之间可能已被移走：这不是类型问题，措辞要分开
        if not os.path.lexists(path):
            TerminalUI.print_info(f"{label} 已不存在")
            return False
        # file 指普通文件：FIFO、socket 等特殊文件同样算类型不符
        type_ok = os.path.isdir(path) if kind == 'dir' else os.path.isfile(path)
        if not os.path.islink(path) and not type_ok:
            TerminalUI.print_warning(f"{label} 的类型与预期不符，未删除")
            return False
        try:
            if os.path.islink(path) or kind == 'file':
                os.unlink(path)
            else:
                shutil.rmtree(path)
        except OSError as e:
            TerminalUI.print_warning(f"删除失败 {label}: {e}")
            return False
        return True


# =============================================================================
# 入口
# =============================================================================

def main() -> None:
    Terminal.init()

    if len(sys.argv) < 2:
        print("用法: python3 setup_uninstall.py <source_dir>", file=sys.stderr)
        sys.exit(1)

    source_dir = sys.argv[1]
    UninstallWizard(source_dir).run()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        TerminalUI.print_text()
        TerminalUI.print_warning("已中断：已执行的步骤不会回滚，可重新执行卸载")
        sys.exit(1)
