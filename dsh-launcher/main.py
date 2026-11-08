"""DeepSeek Harness 启动器（PySide6 GUI）。

主窗口分两个页签：
- 「控制」：安装 / 构建 / 启动 / 停止四个操作 + 日志窗（原有功能）；
- 「插件」：web profile 的第三方插件安装 / 卸载、安装前快照列表，
  以及插件兼容性问题导致 DSH 无法启动时的三个恢复动作
  （卸载最近插件并重试 / 回滚到安装前状态并重试 / 卸载指定插件并重试）。

功能与 quick-start.bat 对齐：
- 安装 = pnpm install
- 构建 = pnpm run clean 然后 pnpm run build
- 启动 = pnpm dsh web --port <port>（常驻 Web 服务）
- 停止 = 杀掉整棵进程树，释放端口

所有子进程通过 QProcess 异步运行，不阻塞界面。多步操作（回滚、
卸载并重试等）以“任务链”执行：任一步失败即中止后续步骤，日志呈现全过程。
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QProcess, QProcessEnvironment, Qt
from PySide6.QtGui import QFont, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import plugin_manager as pm
from config import DEFAULT_PORT, LauncherConfig, canonical_path
from proc_utils import (
    NO_WINDOW,
    StreamDecoder,
    ensure_pnpm_path,
    find_pids_on_port,
    free_port,
    kill_process_tree,
)


def dist_index(root: Path) -> Path:
    """Web 前端构建产物的入口文件，它的存在与新旧决定「构建」状态。"""
    return root / "apps" / "web" / "dist" / "index.html"


# 影响 Web 前端产物的目录。只看这些路径的最后一次提交时间，而不是整个
# 仓库的——否则一次纯文档提交也会让产物显示为过期，提示很快就会被无视。
# 代价是漏报：前端间接依赖的其他包（如 packages/util 下被客户端引用的
# 工具）单独改动时不会触发提示。宁可漏报也不误报，因为误报会让提示失效。
_FRONTEND_PATHS = ("apps/web", "packages/client")


def _frontend_commit_time(root: Path) -> float | None:
    """返回最后一次改动 Web 前端相关目录的 git 提交时间（Unix 秒）。

    拿不到就返回 None——不是 git 仓库、git 不在 PATH、仓库还没有提交
    都算拿不到。调用方必须把 None 当作「无法判断新旧」而不是「已过期」，
    否则在非 git 的解压目录里会一直误报。
    """
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%ct", "--", *_FRONTEND_PATHS],
            cwd=root,
            creationflags=NO_WINDOW,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    stamp = result.stdout.strip()
    return float(stamp) if stamp.isdigit() else None


def dist_is_stale(root: Path) -> bool:
    """判断已有的构建产物是否早于前端代码的最后一次改动。

    合并上游代码后最容易踩的坑：dist 还在，但它是合并前构建的，
    「启动」按钮照亮，跑起来的是过期前端，而且界面上看不出任何异常。
    判据是「产物修改时间 vs 前端目录最后一次提交时间」。

    只在能确定过期时返回 True；产物不存在、拿不到提交时间、读不到
    文件时间一律返回 False，交由调用方按「无法判断」处理。
    """
    index = dist_index(root)
    if not index.is_file():
        return False
    changed_at = _frontend_commit_time(root)
    if changed_at is None:
        return False
    try:
        return index.stat().st_mtime < changed_at
    except OSError:
        return False


@dataclass
class _Step:
    """任务链中的一步：一个子进程。

    service=True 标记最后的“常驻服务”步（dsh web）：启动后持续运行，
    不阻塞链条等待其退出；它的退出（正常或被杀）即链条结束。
    """

    label: str
    program: str
    args: list[str]
    cwd: Path
    service: bool = False


@dataclass
class _BatchItem:
    """批量任务（检查更新 / 更新）中的一个插件条目：按顺序执行其若干步骤。

    与 _Step 组成的任务链不同，批量任务里一个条目的步骤失败不中止整批——
    只把这一条目标记为失败，继续处理下一个（决策：单个失败跳过继续）。
    """

    name: str
    steps: list[_Step]


class LauncherWindow(QMainWindow):
    """启动器主窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("DeepSeek Harness 启动器")
        self.resize(960, 700)

        self.config = LauncherConfig.load()
        # 当前运行中的任务进程；None 表示空闲
        self.process: QProcess | None = None
        # 标记当前进程是否为“启动”任务（决定关窗提示措辞）
        self.is_serving = False
        # 当前任务链：{name, steps, index, on_success}；None 表示无链条
        self._chain: dict | None = None
        # 插件列表的缓存（刷新按钮状态时避免重复读盘）
        self._latest_plugin_name: str | None = None
        self._snapshot_count = 0
        # 插件名 -> 最新版本；仅含“检查更新”查到有效结果的 registry 来源插件。
        # 清空即代表“尚未检查”，此时更新相关按钮禁用。
        self._latest_versions: dict[str, str] = {}
        # 是否已执行过一次“检查更新”；决定“更新选中/更新所有”是否可点
        # （区分“没查过”与“查过但恰好全部最新”，两者 _latest_versions 都可能是空字典）。
        self._updates_checked = False
        # 当前批量任务（检查更新 / 更新选中 / 更新所有）：
        # {"kind": "check"|"update", "items": [_BatchItem,...], "index": int,
        #  "results": {name: True|False}, "current_step": int}；None 表示无批量任务在跑。
        self._batch: dict | None = None
        self._decoder = StreamDecoder()  # 子进程输出的增量解码器，每次启动进程时重建
        # 服务状态缓存：(has_project, installed, built, stale, running_port)
        self._service_status: tuple[bool, bool, bool, bool, bool] | None = None

        self._build_ui()
        self._refresh_plugin_lists()
        self._refresh_service_status()

    # ---- UI 构建 ----

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_control_tab(), "控制")
        self.tabs.addTab(self._build_plugins_tab(), "插件")
        root.addWidget(self.tabs)

    def _build_control_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)

        # 第一行：项目目录选择
        dir_row = QHBoxLayout()
        dir_row.addWidget(QLabel("项目目录:"))
        self.dir_edit = QLineEdit(self.config.project_root)
        self.dir_edit.setReadOnly(True)
        self.dir_edit.setPlaceholderText("请选择 DeepSeek Harness 项目根目录")
        dir_row.addWidget(self.dir_edit, stretch=1)
        self.browse_btn = QPushButton("选择...")
        self.browse_btn.clicked.connect(self._on_browse)
        dir_row.addWidget(self.browse_btn)
        root.addLayout(dir_row)

        # 第一行：设置区（主机 IP + 端口 + 开关），左对齐
        settings_row = QHBoxLayout()
        settings_row.addWidget(QLabel("主机 IP:"))
        self.host_edit = QLineEdit(self.config.host)
        self.host_edit.setPlaceholderText("本机 IPv4 地址")
        self.host_edit.editingFinished.connect(self._on_host_edited)
        settings_row.addWidget(self.host_edit)

        settings_row.addWidget(QLabel("端口:"))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(self.config.port or DEFAULT_PORT)
        self.port_spin.valueChanged.connect(self._on_port_changed)
        settings_row.addWidget(self.port_spin)

        self.open_web_check = QCheckBox("启动后打开 Web")
        self.open_web_check.setChecked(self.config.open_web_after_start)
        self.open_web_check.toggled.connect(self._on_open_web_toggled)
        settings_row.addWidget(self.open_web_check)
        settings_row.addStretch(1)

        # 第二行：操作按钮，左对齐
        ctrl_row = QHBoxLayout()
        self.install_btn = QPushButton("安装")
        self.install_btn.clicked.connect(self._on_install)
        ctrl_row.addWidget(self.install_btn)

        self.build_btn = QPushButton("构建")
        self.build_btn.clicked.connect(self._on_build)
        ctrl_row.addWidget(self.build_btn)

        self.start_btn = QPushButton("启动")
        self.start_btn.clicked.connect(self._on_start)
        ctrl_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.clicked.connect(self._on_stop)
        ctrl_row.addWidget(self.stop_btn)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self._on_refresh)
        ctrl_row.addWidget(self.refresh_btn)

        ctrl_row.addStretch(1)

        root.addLayout(settings_row)
        root.addLayout(ctrl_row)

        # 日志区
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(QFont("Consolas", 10))
        self.log_view.setMaximumBlockCount(20000)  # 限制行数，防止长时间运行内存膨胀
        root.addWidget(self.log_view, stretch=1)

        # 底部状态行
        bottom_row = QHBoxLayout()
        self.status_label = QLabel("空闲")
        bottom_row.addWidget(self.status_label, stretch=1)
        self.clear_btn = QPushButton("清空日志")
        self.clear_btn.clicked.connect(self.log_view.clear)
        bottom_row.addWidget(self.clear_btn)
        root.addLayout(bottom_row)
        return tab

    def _build_plugins_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)

        # 安装行：自由文本（任意 pnpm 依赖 spec）+ 本地目录/压缩包选择
        install_row = QHBoxLayout()
        install_row.addWidget(QLabel("插件包:"))
        self.plugin_spec_edit = QLineEdit()
        self.plugin_spec_edit.setPlaceholderText(
            "npm 包名（可带版本，如 dsh-usage-statistics-panel@1.2.0）、github:owner/repo、本地源码目录或 .tgz 包"
        )
        self.plugin_spec_edit.returnPressed.connect(self._on_plugin_install)
        install_row.addWidget(self.plugin_spec_edit, stretch=1)
        self.plugin_browse_dir_btn = QPushButton("目录…")
        self.plugin_browse_dir_btn.clicked.connect(self._on_plugin_browse_dir)
        install_row.addWidget(self.plugin_browse_dir_btn)
        self.plugin_browse_pkg_btn = QPushButton("包…")
        self.plugin_browse_pkg_btn.clicked.connect(self._on_plugin_browse_pkg)
        install_row.addWidget(self.plugin_browse_pkg_btn)
        self.plugin_install_btn = QPushButton("安装")
        self.plugin_install_btn.clicked.connect(self._on_plugin_install)
        install_row.addWidget(self.plugin_install_btn)
        root.addLayout(install_row)

        # 第三方插件组：列表 + 卸载按钮
        plugins_group = QGroupBox("第三方插件（web profile，按安装顺序；卸载不拍快照）")
        pg = QHBoxLayout(plugins_group)
        self.plugin_list = QListWidget()
        # 多选：支撑“更新选中插件”对多个条目批量操作；Ctrl/Shift 多选，
        # 单击仍是单选，不影响既有的卸载/回滚单选流程（它们只看 currentItem）。
        self.plugin_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.plugin_list.itemSelectionChanged.connect(self._refresh_button_states)
        pg.addWidget(self.plugin_list, stretch=1)
        pb = QVBoxLayout()
        self.plugin_refresh_btn = QPushButton("刷新插件")
        self.plugin_refresh_btn.clicked.connect(self._on_plugin_refresh)
        pb.addWidget(self.plugin_refresh_btn)
        self.plugin_uninstall_btn = QPushButton("卸载选中")
        self.plugin_uninstall_btn.clicked.connect(lambda: self._on_plugin_uninstall(False))
        pb.addWidget(self.plugin_uninstall_btn)
        self.plugin_uninstall_restart_btn = QPushButton("卸载选中并重试")
        self.plugin_uninstall_restart_btn.clicked.connect(lambda: self._on_plugin_uninstall(True))
        pb.addWidget(self.plugin_uninstall_restart_btn)
        self.plugin_remove_latest_btn = QPushButton("卸载最近并重试")
        self.plugin_remove_latest_btn.clicked.connect(self._on_plugin_remove_latest)
        pb.addWidget(self.plugin_remove_latest_btn)
        pb.addSpacing(12)
        self.plugin_check_updates_btn = QPushButton("检查更新")
        self.plugin_check_updates_btn.clicked.connect(self._on_check_updates)
        pb.addWidget(self.plugin_check_updates_btn)
        self.plugin_update_selected_btn = QPushButton("更新选中插件")
        self.plugin_update_selected_btn.clicked.connect(lambda: self._on_update(selected_only=True))
        pb.addWidget(self.plugin_update_selected_btn)
        self.plugin_update_all_btn = QPushButton("更新所有插件")
        self.plugin_update_all_btn.clicked.connect(lambda: self._on_update(selected_only=False))
        pb.addWidget(self.plugin_update_all_btn)
        pb.addStretch(1)
        pg.addLayout(pb)
        root.addWidget(plugins_group, stretch=1)

        # 快照组：列表 + 回滚按钮
        snaps_group = QGroupBox("安装前快照（最新在前，每次经本启动器安装前自动拍摄，最多保留 5 份）")
        sg = QHBoxLayout(snaps_group)
        self.snap_list = QListWidget()
        self.snap_list.setFixedHeight(110)
        self.snap_list.itemSelectionChanged.connect(self._refresh_button_states)
        sg.addWidget(self.snap_list, stretch=1)
        sb = QVBoxLayout()
        self.snap_rollback_btn = QPushButton("回滚到选中并重试")
        self.snap_rollback_btn.clicked.connect(lambda: self._on_rollback(False))
        sb.addWidget(self.snap_rollback_btn)
        self.snap_rollback_latest_btn = QPushButton("回滚到最新并重试")
        self.snap_rollback_latest_btn.clicked.connect(lambda: self._on_rollback(True))
        sb.addWidget(self.snap_rollback_latest_btn)
        sb.addStretch(1)
        sg.addLayout(sb)
        root.addWidget(snaps_group)
        return tab

    # ---- 配置项变更 ----

    def _on_browse(self) -> None:
        # 上次选过目录时，对话框定位到其父级，便于确认/更换；否则从用户主目录开始
        if self.config.project_root and Path(self.config.project_root).is_dir():
            start_dir = str(Path(self.config.project_root).parent)
        else:
            start_dir = str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择项目根目录", start_dir)
        if not chosen:
            return
        chosen = canonical_path(chosen)
        self.config.project_root = chosen
        self.dir_edit.setText(chosen)
        self.config.save()
        self._refresh_service_status()

    def _on_port_changed(self, value: int) -> None:
        self.config.port = value
        self.config.save()
        # 端口是 4 状态信号之一：改端口后同步刷新占用信号与按钮/状态行。
        # 构造期首次 valueChanged 触发时 _service_status 尚为 None，跳过，由 __init__ 末尾统一探测。
        if self._service_status is not None:
            self._refresh_service_status()

    def _on_open_web_toggled(self, checked: bool) -> None:
        self.config.open_web_after_start = checked
        self.config.save()

    def _on_host_edited(self) -> None:
        host = self.host_edit.text().strip()
        if not host:
            self.host_edit.setText(self.config.host)
            return
        self.config.host = host
        self.config.save()

    # ---- 前置检查（软提示）----

    def _project_root(self) -> Path | None:
        """返回已配置的项目根 Path，未配置或不含 package.json 时提示并返回 None。"""
        root = self.config.project_root
        if not root:
            self._warn("请先选择项目根目录。")
            return None
        # resolve() 在 Windows 上返回磁盘上的真实大小写。配置里存的可能是 e:\ai\...，
        # 而磁盘实际是 E:\AI\...；两种写法混用会让 tsdown 内嵌 worker 构建报
        # "Missing field `code`"，也会让 tsc 报 TS1149（路径仅大小写不同）。
        path = Path(root).resolve()
        if not (path / "package.json").is_file():
            self._warn(f"所选目录不是项目根（未找到 package.json）:\n{root}")
            return None
        return path

    def _profile(self) -> Path:
        """web profile 目录（插件管理对象，固定 web）。"""
        return pm.web_profile_dir()

    def _warn(self, message: str) -> None:
        QMessageBox.warning(self, "提示", message)

    def _confirm(self, title: str, message: str) -> bool:
        return (
            QMessageBox.question(self, title, message, QMessageBox.Yes | QMessageBox.No)
            == QMessageBox.Yes
        )

    # ---- 任务：安装 / 构建 / 启动（控制页签）----

    def _on_install(self) -> None:
        root = self._project_root()
        if root is None:
            return
        # Windows 上 pnpm 是 pnpm.cmd，QProcess 直连可执行名会找不到，
        # 统一通过 cmd /c 调用，与构建/启动保持一致
        self._run_chain("安装", [_Step("pnpm install", "cmd", ["/c", "pnpm install"], root)])

    def _on_build(self) -> None:
        root = self._project_root()
        if root is None:
            return
        if not (root / "node_modules").is_dir():
            self._warn("未找到 node_modules，请先执行“安装”。")
            return
        # 用 shell 串联两步，任一步失败则中止（&&）
        self._run_chain(
            "构建",
            [_Step("pnpm run clean && pnpm run build", "cmd", ["/c", "pnpm run clean && pnpm run build"], root)],
        )

    def _on_start(self) -> None:
        root = self._project_root()
        if root is None:
            return
        if not (root / "node_modules").is_dir():
            self._warn("未找到 node_modules，请先执行“安装”。")
            return
        if not dist_index(root).is_file():
            self._warn("Web 前端尚未构建，请先执行“构建”。")
            return
        # 产物早于当前代码时只提醒、不拦：合并上游代码后最容易在这里
        # 不知不觉跑起过期前端，但「明知旧、先跑起来看看」也是合理用法。
        if dist_is_stale(root):
            self._append_log(
                "[启动] 注意: Web 前端产物早于当前代码提交，"
                "很可能是拉取或合并代码后没有重新构建，界面可能不是最新的。"
                "如需更新请先执行“构建”。\n"
            )
        self._run_chain("启动", [self._service_step(root)])

    def _on_stop(self) -> None:
        if self.process is not None:
            self._append_log("[停止] 正在终止进程树...\n")
            pid = int(self.process.processId())
            if pid > 0:
                kill_process_tree(pid)
            # QProcess 自身也发一个终止信号兜底；退出信号到达后链条自然结束
            self.process.kill()
        else:
            # 外部进程：通过端口探测并杀掉
            port = self.port_spin.value()
            pids = find_pids_on_port(port)
            if not pids:
                self._append_log(f"[停止] 端口 {port} 无进程占用，无需停止。\n")
                return
            self._append_log(f"[停止] 正在终止外部进程: {', '.join(map(str, pids))}\n")
            for pid in pids:
                kill_process_tree(pid)
            self._refresh_service_status()

    # ---- 任务：插件管理（插件页签）----

    def _on_plugin_browse_dir(self) -> None:
        """选择本地插件源码目录（link 语义：源码改动重启即生效）。"""
        chosen = QFileDialog.getExistingDirectory(self, "选择插件源码目录")
        if chosen:
            self.plugin_spec_edit.setText(chosen)

    def _on_plugin_browse_pkg(self) -> None:
        """选择本地插件压缩包（pnpm pack 产物）。"""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "选择插件压缩包",
            filter="插件包 (*.tgz *.tar.gz *.tar);;所有文件 (*)",
        )
        if chosen:
            self.plugin_spec_edit.setText(chosen)

    def _on_plugin_refresh(self) -> None:
        """重新读取 profile manifest 与快照目录，刷新插件/快照两个列表。

        列表原先只在本启动器自身安装/卸载/回滚成功时刷新；在 DSH（Web 界面或命令行）
        里安装/卸载插件后，本窗口不会感知，需点此按钮重新检查已安装的插件。
        """
        self._refresh_plugin_lists()

    def _on_plugin_install(self) -> None:
        root = self._project_root()
        if root is None:
            return
        spec = self.plugin_spec_edit.text().strip()
        if not spec:
            self._warn("请输入或选择插件包：npm 包名（可带版本）、本地源码目录或 .tgz 压缩包。")
            return
        # 安装前必拍快照，这是“回滚到安装前状态”的依据
        profile = self._profile()
        snap = pm.take_snapshot(profile, spec)
        self._append_log(f"[插件] 已拍安装前快照: {snap.stamp}\n")
        cmd = f"pnpm dsh plugin --profile web add {pm.shell_quote(spec)}"
        self._run_chain(
            "安装插件",
            [_Step(f"安装插件 {spec}", "cmd", ["/c", cmd], root)],
            on_success=self._refresh_plugin_lists,
        )

    def _on_plugin_uninstall(self, restart: bool) -> None:
        item = self.plugin_list.currentItem()
        if item is None:
            self._warn("请先在列表中选择要卸载的插件。")
            return
        name = item.data(Qt.ItemDataRole.UserRole)
        self._do_remove(name, restart)

    def _on_plugin_remove_latest(self) -> None:
        latest = pm.latest_plugin(self._profile())
        if not latest:
            self._warn("未安装任何第三方插件，没有可卸载的插件。")
            return
        self._do_remove(latest, restart=True)

    def _do_remove(self, name: str, restart: bool) -> None:
        """卸载指定插件（可选随后重启 Web 服务）的完整链条。"""
        root = self._project_root()
        if root is None:
            return
        suffix = "，并重启 Web 服务" if restart else ""
        if not self._confirm("确认卸载", f"将卸载插件 {name}{suffix}，确定？"):
            return
        # 恢复链条前置：先停掉当前服务/任务（进程还在时端口也被它占着）
        self._stop_service_quiet()
        cmd = f"pnpm dsh plugin --profile web remove {name}"
        steps = [_Step(f"卸载插件 {name}", "cmd", ["/c", cmd], root)]
        if restart:
            steps.append(self._service_step(root))
        self._run_chain(
            "卸载插件并重试" if restart else "卸载插件",
            steps,
            on_success=self._refresh_plugin_lists,
        )

    def _on_rollback(self, use_latest: bool) -> None:
        """回滚到某份安装前快照（use_latest=False 时取列表选中项）并重启。"""
        profile = self._profile()
        snaps = pm.list_snapshots(profile)
        if not snaps:
            self._warn("没有可用的安装前快照：只有经本启动器“安装”产生的快照可回滚。")
            return
        if use_latest:
            target = snaps[0]
        else:
            item = self.snap_list.currentItem()
            if item is None:
                self._warn("请先在列表中选择要回滚到的快照。")
                return
            target = item.data(Qt.ItemDataRole.UserRole)
        root = self._project_root()
        if root is None:
            return
        detail = f"{target.taken_at:%Y-%m-%d %H:%M} · 安装 {target.installed} 之前"
        if not self._confirm(
            "确认回滚",
            f"将 web profile 还原到安装前状态（{detail}），并重启 Web 服务？\n\n"
            "profile 目录的 package.json / pnpm-lock.yaml / pnpm-workspace.yaml "
            "会被快照覆盖，随后重建依赖并验证配置组合。",
        ):
            return
        self._stop_service_quiet()
        restored, deleted = pm.restore_snapshot(profile, target)
        self._append_log(
            f"[回滚] 还原: {', '.join(restored) or '(无)'}；删除: {', '.join(deleted) or '(无)'}\n"
        )
        steps = [
            _Step("重建 profile 依赖 (pnpm install)", "cmd", ["/c", "pnpm install"], profile),
            _Step("验证配置组合 (--dump-config)", "cmd", ["/c", "pnpm dsh --profile web --dump-config"], root),
            self._service_step(root),
        ]
        self._run_chain("回滚到安装前状态并重试", steps, on_success=self._refresh_plugin_lists)

    # ---- 通用：批量任务（检查更新 / 更新，单项失败不中止整批）----

    def _start_batch(self, kind: str, items: list["_BatchItem"], current_specs: dict[str, str] | None = None) -> None:
        """启动一个批量任务：逐条目顺序执行，一个条目的步骤全部成功才算成功；
        失败的条目记录原因后继续处理下一个条目，不中止整批（决策 7）。
        """
        if self.process is not None or self._batch is not None:
            self._warn("已有任务正在运行，请先等待完成。")
            return
        if not items:
            return
        self._batch = {
            "kind": kind, "items": items, "index": 0, "step": 0,
            "results": {}, "reasons": {}, "output": "",
            "current_specs": current_specs or {},
        }
        self._refresh_button_states()
        self._start_batch_item()

    def _start_batch_item(self) -> None:
        batch = self._batch
        item = batch["items"][batch["index"]]
        batch["step"] = 0
        batch["output"] = ""
        total = len(batch["items"])
        verb = "检查" if batch["kind"] == "check" else "更新"
        self.status_label.setText(f"正在{verb} {item.name}（{batch['index'] + 1}/{total}）")
        self._append_log(f"\n----- [{verb}] {item.name} ({batch['index'] + 1}/{total}) -----\n")
        self._start_batch_step()

    def _start_batch_step(self) -> None:
        batch = self._batch
        item = batch["items"][batch["index"]]
        step = item.steps[batch["step"]]
        self._append_log(f"$ {step.label}\n")
        ok, env = self._prepare_pnpm_env()
        if not ok:
            # pnpm 不可用时后续条目同样会失败，直接中止整个批次
            for pending in batch["items"][batch["index"]:]:
                batch["results"][pending.name] = False
                batch["reasons"][pending.name] = "未找到 pnpm"
            self._append_log("[错误] pnpm 不可用，已中止本批次。\n")
            self._finish_batch()
            return
        proc = QProcess(self)
        self._decoder = StreamDecoder()  # 每个子进程独立的增量解码状态
        if env is not None:
            proc.setProcessEnvironment(env)
        proc.setWorkingDirectory(str(step.cwd))
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyReadStandardOutput.connect(lambda p=proc: self._on_batch_ready_read(p))
        proc.finished.connect(lambda code, status, p=proc: self._on_batch_step_finished(p, code))
        self.process = proc
        self._refresh_button_states()
        proc.start(step.program, step.args)

    def _on_batch_ready_read(self, proc: QProcess) -> None:
        if proc is not self.process or self._batch is None:
            return
        data = self._decoder.feed(bytes(proc.readAllStandardOutput()))
        self._batch["output"] += data
        self._append_log(data)

    def _on_batch_step_finished(self, proc: QProcess, code: int) -> None:
        if proc is not self.process or self._batch is None:
            return
        self.process = None
        batch = self._batch
        item = batch["items"][batch["index"]]
        if code != 0:
            batch["results"][item.name] = False
            batch["reasons"][item.name] = f"退出码 {code}"
            self._append_log(f"[{item.name}] 失败（退出码 {code}），跳过并继续下一项\n")
            self._advance_batch()
            return
        batch["step"] += 1
        if batch["step"] < len(item.steps):
            self._start_batch_step()
            return
        # 该条目全部步骤成功
        if batch["kind"] == "check":
            version = batch["output"].strip().splitlines()[-1].strip() if batch["output"].strip() else ""
            current = batch.get("current_specs", {}).get(item.name, "")
            current_version = pm.bare_version(current)
            # 只有查到版本号、且与当前 spec 的裸版本确实不同才算“有更新”；
            # current_version 为 None（spec 不是精确版本号，如 workspace:* 或 latest）
            # 时无法判断，保守地仍展示为可更新。
            if version and (current_version is None or current_version != version):
                self._latest_versions[item.name] = version
        batch["results"][item.name] = True
        self._advance_batch()

    def _advance_batch(self) -> None:
        batch = self._batch
        batch["index"] += 1
        if batch["index"] < len(batch["items"]):
            self._start_batch_item()
        else:
            self._finish_batch()

    def _finish_batch(self) -> None:
        batch = self._batch
        self._batch = None
        succeeded = [name for name, ok in batch["results"].items() if ok]
        failed = [name for name, ok in batch["results"].items() if not ok]
        verb = "检查更新" if batch["kind"] == "check" else "更新"
        summary = f"\n===== [{verb}] 完成：成功 {len(succeeded)} 个，失败 {len(failed)} 个 =====\n"
        for name in failed:
            summary += f"  - {name}: {batch['reasons'].get(name, '未知原因')}\n"
        self._append_log(summary)
        if batch["kind"] == "check":
            self._updates_checked = True
            self._refresh_plugin_lists_preserve_versions()
        else:
            self._refresh_plugin_lists()
        self._reset_to_idle()

    def _refresh_plugin_lists_preserve_versions(self) -> None:
        """“检查更新”完成后刷新列表文案，但不像 _refresh_plugin_lists 那样清空
        刚查到的版本缓存——那样会让刚显示的“可更新至 X”立刻消失。
        """
        versions = dict(self._latest_versions)
        checked = self._updates_checked
        self._refresh_plugin_lists()
        self._latest_versions.update(versions)
        self._updates_checked = checked
        profile = self._profile()
        for row in range(self.plugin_list.count()):
            item = self.plugin_list.item(row)
            name = str(item.data(Qt.ItemDataRole.UserRole))
            spec = str(item.data(Qt.ItemDataRole.UserRole + 1))
            item.setText(self._plugin_item_text(name, spec))
        self._refresh_button_states()

    def _on_check_updates(self) -> None:
        """对全部 npm registry 来源的已装插件批量查询最新版本（决策 5）。"""
        if self._project_root() is None:
            return
        profile = self._profile()
        specs = dict(pm.installed_plugins(profile))
        names = [name for name in specs if pm.is_registry_spec(specs[name])]
        if not names:
            self._warn("没有可检查更新的插件（均为非 npm 来源，或未安装任何第三方插件）。")
            return
        self._latest_versions.clear()
        # --config.fetch-retries=0：pnpm 默认对网络失败重试且退避到分钟级
        # （ECONNRESET 后依次等 10s、1min），会让单个插件的查询卡住整批很久。
        # 查询失败本就按“暂时不知道有没有更新”处理（不阻断整批），所以关掉
        # 重试更符合这条命令的用途：宁可快速失败换下一个，不做长时间重试。
        items = [
            _BatchItem(name=name, steps=[
                _Step(
                    f"pnpm view {name} version", "cmd",
                    ["/c", f"pnpm view {pm.shell_quote(name)} version --config.fetch-retries=0"], profile,
                ),
            ])
            for name in names
        ]
        self._start_batch("check", items, current_specs=specs)

    def _on_update(self, selected_only: bool) -> None:
        """更新选中插件或全部可更新插件：卸载后重装 `<name>@latest`（决策 1/2）。

        更新前必须已执行过“检查更新”——按钮在未检查时禁用，这里再兜底校验一次。
        """
        if not self._updates_checked:
            self._warn("请先点击“检查更新”。")
            return
        if self._project_root() is None:
            return
        profile = self._profile()
        if selected_only:
            names = [
                str(item.data(Qt.ItemDataRole.UserRole))
                for item in self.plugin_list.selectedItems()
                if pm.is_registry_spec(str(item.data(Qt.ItemDataRole.UserRole + 1)))
            ]
            if not names:
                self._warn("请先在列表中选择至少一个可更新的插件（非 npm 来源的插件不支持更新）。")
                return
        else:
            names = self._updatable_plugin_names(profile)
            if not names:
                self._warn("没有可更新的插件。")
                return
        suffix = f"（共 {len(names)} 个）" if len(names) > 1 else ""
        if not self._confirm("确认更新", f"将卸载并重装以下插件到最新版本{suffix}：\n\n{chr(10).join(names)}"):
            return
        self._stop_service_quiet()
        items = [
            _BatchItem(name=name, steps=[
                _Step(f"卸载 {name}", "cmd", ["/c", f"pnpm dsh plugin --profile web remove {name}"], profile),
                _Step(f"安装 {name}@latest", "cmd", ["/c", f"pnpm dsh plugin --profile web add {pm.shell_quote(name)}@latest"], profile),
            ])
            for name in names
        ]
        self._start_batch("update", items)

    # ---- 通用：任务链 ----

    def _run_chain(
        self,
        name: str,
        steps: list[_Step],
        on_success: Callable[[], None] | None = None,
    ) -> None:
        """启动一条任务链：顺序执行各步，任一步失败即中止后续步骤。"""
        if self.process is not None:
            self._warn("已有任务正在运行，请先停止。")
            return
        if not steps:
            return
        self._chain = {"name": name, "steps": steps, "index": 0, "on_success": on_success}
        self._start_step(steps[0])

    def _prepare_pnpm_env(self) -> tuple[bool, QProcessEnvironment | None]:
        """检测 pnpm 并按需补全子进程 PATH；不可用时输出中文提示并返回 False。"""
        extra, message, ok = ensure_pnpm_path()
        if message:
            self._append_log(message)
        if not ok:
            return False, None
        if extra is None:
            return True, None
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PATH", extra + os.pathsep + env.value("PATH"))
        return True, env

    def _start_step(self, step: _Step) -> None:
        chain = self._chain
        self._append_log(f"\n===== [{chain['name']}] {step.label} =====\n")
        self.status_label.setText(f"运行中: {chain['name']}")
        if step.service:
            self.is_serving = True
        ok, env = self._prepare_pnpm_env()
        if not ok:
            self._finish_chain(1)
            return
        proc = QProcess(self)
        self._decoder = StreamDecoder()  # 每个子进程独立的增量解码状态
        if env is not None:
            proc.setProcessEnvironment(env)
        proc.setWorkingDirectory(str(step.cwd))
        proc.setProcessChannelMode(QProcess.MergedChannels)  # 合并 stdout/stderr
        proc.readyReadStandardOutput.connect(self._on_ready_read)
        proc.finished.connect(lambda code, status, p=proc, s=step: self._on_step_finished(p, s, code))
        proc.errorOccurred.connect(self._on_process_error)
        self.process = proc
        self._refresh_button_states()
        proc.start(step.program, step.args)

    def _on_step_finished(self, proc: QProcess, step: _Step, code: int) -> None:
        if proc is not self.process:
            return  # 陈旧进程（停止按钮或恢复链条杀掉的），其信号晚到，忽略
        if step.service:
            # 服务步结束（正常退出或被杀）：链条结束
            self._finish_chain(code)
            return
        if code != 0:
            self._append_log(f"\n===== [{self._chain['name']}] 步骤失败（退出码 {code}），中止后续步骤 =====\n")
            self._finish_chain(code)
            return
        self._chain["index"] += 1
        steps = self._chain["steps"]
        if self._chain["index"] < len(steps):
            self._start_step(steps[self._chain["index"]])
        else:
            self._finish_chain(0)

    def _finish_chain(self, code: int) -> None:
        chain = self._chain
        name = chain["name"] if chain else "任务"
        self._append_log(f"\n===== [{name}] 结束，退出码 {code} =====\n")
        if code == 0 and chain is not None and chain["on_success"] is not None:
            chain["on_success"]()
        self._chain = None
        self._reset_to_idle()

    def _stop_service_quiet(self) -> None:
        """恢复链条前置：停掉当前任务/服务并立即清空进程引用，不等待退出。

        旧进程的 finished 信号会晚到，由 _on_step_finished 的身份检查过滤。
        """
        if self.process is None:
            return
        pid = int(self.process.processId())
        if pid > 0:
            kill_process_tree(pid)
        self.process.kill()
        self.process = None
        self.is_serving = False

    def _service_step(self, root: Path) -> _Step:
        """构造“启动 Web 服务”步：先清端口，再按“启动后打开 Web”开关拼命令。

        dsh web 默认会自己打开浏览器；未勾选“启动后打开 Web”时传 --no-open。
        """
        port = self.port_spin.value()
        freed = free_port(port)
        if freed:
            self._append_log(
                f"[启动] 端口 {port} 被占用，已清理进程: {', '.join(map(str, freed))}\n"
            )
        host = self.host_edit.text().strip()
        command = f"pnpm dsh web --host {host} --port {port}"
        if not self.open_web_check.isChecked():
            command += " --no-open"
        return _Step(f"启动 Web 服务 (端口 {port})", "cmd", ["/c", command], root, service=True)

    def _on_ready_read(self) -> None:
        if self.process is None:
            return
        data = self.process.readAllStandardOutput()
        text = self._decoder.feed(bytes(data))
        self._append_log(text)

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        # 启动失败时 finished 信号不一定会发，必须在这里复位状态，
        # 否则界面会永久卡在“运行中”，按钮全灰、关窗口误报“服务仍在运行”。
        if error == QProcess.FailedToStart and self.process is not None:
            self._append_log("\n[错误] 进程启动失败，请检查 pnpm 是否已安装并在 PATH 中。\n")
            self._finish_chain(1)

    def _reset_to_idle(self) -> None:
        """把界面复位到空闲状态：清空当前进程引用、刷新按钮。"""
        self.status_label.setText("空闲")
        self.process = None
        self.is_serving = False
        self._refresh_service_status()

    # ---- 插件列表与按钮状态 ----

    def _refresh_plugin_lists(self) -> None:
        """重读 profile 与快照目录，刷新两个列表及其缓存。

        刷新会让“检查更新”的结果失去意义（列表本身变了），所以顺带清空
        已知的最新版本缓存，更新相关按钮回到“需要重新检查”的禁用状态。
        """
        profile = self._profile()
        self._latest_versions.clear()
        self._updates_checked = False
        self.plugin_list.clear()
        for name, spec in pm.installed_plugins(profile):
            item = QListWidgetItem(self._plugin_item_text(name, spec))
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setData(Qt.ItemDataRole.UserRole + 1, spec)
            self.plugin_list.addItem(item)
        self.snap_list.clear()
        snaps = pm.list_snapshots(profile)
        for snap in snaps:
            item = QListWidgetItem(f"{snap.taken_at:%Y-%m-%d %H:%M}  ·  安装 {snap.installed} 之前")
            item.setData(Qt.ItemDataRole.UserRole, snap)
            self.snap_list.addItem(item)
        self._latest_plugin_name = pm.latest_plugin(profile)
        self._snapshot_count = len(snaps)
        self._refresh_button_states()

    def _plugin_item_text(self, name: str, spec: str) -> str:
        """插件列表一行的展示文案：装了/查到更新时附加“→ 最新版本”。"""
        latest = self._latest_versions.get(name)
        if latest is not None:
            return f"{name}  ({spec})  → 可更新至 {latest}"
        return f"{name}  ({spec})"

    def _updatable_plugin_names(self, profile: Path) -> list[str]:
        """当前已装插件里，来源判定为可更新（npm registry）的插件名列表。"""
        return [name for name, spec in pm.installed_plugins(profile) if pm.is_registry_spec(spec)]

    # ---- 服务状态探测与刷新 ----

    def _detect_service_status(self) -> tuple[bool, bool, bool, bool, bool]:
        """探测 5 个服务状态信号。

        stale 只是提醒，不参与「能否启动」的判断：明知产物旧但先跑起来
        看看是合理用法，拦住反而碍事。

        @returns (has_project, installed, built, stale, running_port)
        """
        root = self.config.project_root
        has_project = bool(root) and (Path(root) / "package.json").is_file()
        installed = has_project and (Path(root) / "node_modules").is_dir()
        built = installed and dist_index(Path(root)).is_file()
        stale = built and dist_is_stale(Path(root))
        running_port = bool(find_pids_on_port(self.port_spin.value()))
        return has_project, installed, built, stale, running_port

    def _refresh_service_status(self, log_summary: bool = False) -> None:
        """完整探测 5 信号，更新缓存，刷新按钮与状态行，可选打日志摘要。

        调用时机：窗口打开、切换项目目录、任务链结束、手动点「刷新」。
        """
        self._service_status = self._detect_service_status()
        self._refresh_button_states()
        self._update_status_label()
        if log_summary:
            self._append_log(self._status_log_line() + "\n")

    def _update_status_label(self) -> None:
        """根据缓存状态 + 实时进程更新底部状态行文案。"""
        st = self._service_status
        if st is None:
            return
        if self._batch is not None:
            return  # 批量任务自己维护状态行文案（“正在更新 X（i/N）”），不被覆盖
        has_project, installed, built, stale, running_port = st
        if self.process is not None and self.is_serving:
            self.status_label.setText("运行中: 启动")
        elif self.process is not None:
            name = self._chain["name"] if self._chain else "任务"
            self.status_label.setText(f"运行中: {name}")
        elif running_port:
            self.status_label.setText("运行中（外部）")
        elif not has_project:
            self.status_label.setText("未选择项目")
        elif not installed:
            self.status_label.setText("已选项目 · 未安装")
        elif not built:
            self.status_label.setText("已安装 · 未构建")
        elif stale:
            self.status_label.setText("已构建（早于当前代码）· 未运行")
        else:
            self.status_label.setText("已构建 · 未运行")

    def _status_log_line(self) -> str:
        """生成一行状态摘要，用于日志。"""
        st = self._service_status
        port = self.port_spin.value()
        if st is None:
            return f"端口 {port} 状态未知"
        has_project, installed, built, stale, running_port = st
        if self.process is not None and self.is_serving:
            return f"运行中: 启动 | 端口 {port} 被占用"
        if self.process is not None:
            name = self._chain["name"] if self._chain else "任务"
            return f"运行中: {name} | 端口 {port} {'被占用' if running_port else '空闲'}"
        if running_port:
            pids = find_pids_on_port(port)
            pid_str = ", ".join(map(str, pids)) if pids else "未知"
            return f"运行中（外部） | 端口 {port} 被占用 (PID {pid_str})"
        if not has_project:
            return f"未选择项目 | 端口 {port} 空闲"
        if not installed:
            return f"已选项目 · 未安装 | 端口 {port} 空闲"
        if not built:
            return f"已安装 · 未构建 | 端口 {port} 空闲"
        if stale:
            return f"已构建（早于当前代码，建议重新构建）· 未运行 | 端口 {port} 空闲"
        return f"已构建 · 未运行 | 端口 {port} 空闲"

    def _on_refresh(self) -> None:
        """手动刷新：探测真实状态并在日志打摘要。"""
        self._refresh_service_status(log_summary=True)

    def _refresh_button_states(self) -> None:
        """按缓存的 4 信号 + 实时进程状态刷新按钮可用状态（含插件页签）。"""
        st = self._service_status
        if st is None:
            self.install_btn.setEnabled(False)
            self.build_btn.setEnabled(False)
            self.start_btn.setEnabled(False)
            self.stop_btn.setEnabled(self.process is not None)
            self.browse_btn.setEnabled(self.process is None)
            self.plugin_refresh_btn.setEnabled(self.process is None)
            self.plugin_install_btn.setEnabled(False)
            self.plugin_browse_dir_btn.setEnabled(self.process is None)
            self.plugin_browse_pkg_btn.setEnabled(self.process is None)
            self.plugin_uninstall_btn.setEnabled(False)
            self.plugin_uninstall_restart_btn.setEnabled(False)
            self.plugin_remove_latest_btn.setEnabled(False)
            self.plugin_check_updates_btn.setEnabled(False)
            self.plugin_update_selected_btn.setEnabled(False)
            self.plugin_update_all_btn.setEnabled(False)
            self.snap_rollback_btn.setEnabled(False)
            self.snap_rollback_latest_btn.setEnabled(False)
            return
        has_project, installed, built, _stale, running_port = st
        blocking = self.process is not None or self._batch is not None
        running = running_port or self.is_serving
        self.install_btn.setEnabled(has_project and not blocking)
        self.build_btn.setEnabled(has_project and installed and not blocking)
        self.start_btn.setEnabled(has_project and built and not running and not blocking)
        self.stop_btn.setEnabled(blocking or running_port)
        self.browse_btn.setEnabled(not blocking)
        # 插件页签
        self.plugin_refresh_btn.setEnabled(not blocking)
        self.plugin_install_btn.setEnabled(has_project and not blocking)
        self.plugin_browse_dir_btn.setEnabled(not blocking)
        self.plugin_browse_pkg_btn.setEnabled(not blocking)
        plugin_selected = self.plugin_list.currentItem() is not None
        self.plugin_uninstall_btn.setEnabled(has_project and plugin_selected and not blocking)
        self.plugin_uninstall_restart_btn.setEnabled(has_project and plugin_selected and not blocking)
        self.plugin_remove_latest_btn.setEnabled(
            has_project and not blocking and self._latest_plugin_name is not None
        )
        self.plugin_check_updates_btn.setEnabled(has_project and not blocking)
        # “更新选中/更新所有”要求已执行过一次“检查更新”（_latest_versions 非空即代表
        # 至少查到一个可更新项；空字典既可能是“没查过”也可能是“查过但无更新”，
        # 用独立标志区分，避免刚检查完发现全部最新时按钮又变回禁用误导用户）。
        checked = self._updates_checked
        selected_updatable = any(
            pm.is_registry_spec(str(item.data(Qt.ItemDataRole.UserRole + 1)))
            for item in self.plugin_list.selectedItems()
        )
        self.plugin_update_selected_btn.setEnabled(has_project and not blocking and checked and selected_updatable)
        self.plugin_update_all_btn.setEnabled(
            has_project and not blocking and checked and bool(self._updatable_plugin_names(self._profile()))
        )
        snap_selected = self.snap_list.currentItem() is not None
        self.snap_rollback_btn.setEnabled(has_project and snap_selected and not blocking)
        self.snap_rollback_latest_btn.setEnabled(
            has_project and not blocking and self._snapshot_count > 0
        )

    # ---- 日志与状态 ----

    def _append_log(self, text: str) -> None:
        self.log_view.moveCursor(QTextCursor.End)
        self.log_view.insertPlainText(text)
        self.log_view.moveCursor(QTextCursor.End)

    # ---- 关闭窗口 ----

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名约定)
        """退出即停：关窗口前无条件停掉本启动器启动的任务/服务，绝不留后台孤儿进程。

        有任务在跑时先确认退出意愿；确认后一并终止进程树。
        """
        if self.process is None:
            event.accept()
            return
        reply = QMessageBox.question(
            self,
            "确认退出",
            "有任务/服务仍在运行，退出将一并停止。确定退出吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            event.ignore()
            return
        # 无论如何，退出前停掉当前进程树，释放端口
        pid = int(self.process.processId())
        if pid > 0:
            kill_process_tree(pid)
        self.process.kill()
        self.process.waitForFinished(3000)
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    app.setAttribute(Qt.AA_DontShowIconsInMenus, False)
    window = LauncherWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
