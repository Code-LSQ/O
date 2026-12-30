import os
import sys
import re
import copy
import webbrowser
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMainWindow, QWidget, QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QScrollArea, QLabel, QPushButton, QToolButton, QLineEdit, QComboBox, QMenu, QFormLayout, QFrame, QCheckBox, QSystemTrayIcon, QPlainTextEdit
from PySide6.QtGui import QAction, QFont, QIcon, QKeySequence, QShortcut, QCursor, QDragEnterEvent, QDropEvent, QDrag
from PySide6.QtCore import Qt, QSize, Signal, Slot, QEvent, QTimer, QPoint, QMimeData, QEventLoop

from src.api import AUTHOR, APP_NAME, EXTENSION, logger, theme_dir, user_dir, logo_ico, logo_png, logo_icn, convertPath, getFilePath, filePathWidget, Translator, tr, restartApplication, showFile, dialogBox, messageBox, inputDialog, log_file, env, fetchWebTitle, fetchWebIcon, Interpret, OSign, app_path, runAsync
from src.config import SettingsDialog, getConfig
from src.system import openFile, SYSTEM_ACT, getFileIcon, activateWindow, launchAdmin, Terminal, runTerminal, openTerminal, explorerFolder
from src.plugin import getPluginManager, pluginActionMenu
from src.core.input import GlobalHotkeyListener, KeyCaptureFilter, copyWait
from src.core.service import PROCESS_LIST, SERVICE_LIST, STAGE_FAILED, STAGE_MONITORING, STAGE_PREPARED, STAGE_SKIPPED, filterList, formatPids, makeTempPath, readStatus, removeFile, servicePids, serviceWaitAttempts, writeControl, writeJson
from src.gui.control import WindowControl, managePlugins

# 全局快捷键是 hotkey，编辑器快捷键是 shortcut。在程序中只提供一种全局快捷键，即通过启动器的快捷键间接调用，减少复杂性。提供的快捷键页面后续也分成两种。

SERVICE_POLL_ATTEMPTS = 120   # 目标启动后等待子进程确认接管的轮询次数，每次 500ms


def execPython(script_path, extra_args=None):
    """以 exec 子命令在嵌入式解释器中执行 Python 脚本，返回退出码。"""
    extra_args = extra_args or []
    logger.info(f"以 exec 模式执行脚本: {script_path}")
    logger.info(f"额外参数: {extra_args}")

    if sys.stdin is None and sys.platform == "win32":
        from src.system import stdConsole
        try:
            stdConsole()
        except OSError:
            stdConsole(True)
    try:
        sys.argv = [script_path] + extra_args
        sys.path.insert(0, os.path.dirname(os.path.abspath(script_path)))
        with open(script_path, "r", encoding="utf-8") as f:
            source = f.read()
        code = compile(source, script_path, "exec")
        exec(code, {
            "__name__": "__main__",
            "__file__": script_path,
            "__builtins__": __builtins__,
        })
        return 0
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
        logger.info(f"脚本通过 sys.exit({code}) 退出: {script_path}")
        return code
    except Exception:
        logger.exception(f"执行脚本失败: {script_path}")
        return 1
    finally:
        if sys.stdin is not None:
            os.system("pause")

def runPython(path: str, cwd, args, mode="cmd", *arg, **kwargs):
    if Path(path).suffix.lower() != ".py":
        raise TypeError("仅支持 .py 文件")

    run_path = getConfig().get("Launch.Runtime.Python", "")
    if not run_path:
        if not Interpret:
            runTerminal(mode, [app_path, "exec", path], cwd, args)
            return
        run_path = sys.executable

    runTerminal(mode, [run_path, path], cwd, args)

def runJava(path: str, cwd, args, mode="cmd", *arg, **kwargs):
    if Path(path).suffix.lower() != ".jar":
        raise TypeError("仅支持 .jar 文件")

    run_path = getConfig().get("Launch.Runtime.Java", "")
    if not run_path:
        raise RuntimeError("未配置 Java 路径")

    runTerminal(mode, [run_path, '-jar', path], cwd, args)

def openUrl(url, *arg, **kwargs):
    webbrowser.open(url)

# 类型映射，对于 .py，.jar ，带终端启动便于关闭窗口时结束脚本或程序，否则不好结束；/c 自动关闭终端
TYPES = {
    "文件": openFile,
    "Python": runPython,
    "Java": runJava,
    "网址": openUrl,
    "预设": None  # 预设类型由 runPreset 方法处理
}

def expandTool(tool: dict, path_mode: str) -> dict:
    """把工具配置展开成实际要执行的内容，返回 {"type", "path", "cwd", "args", "mode"}。

    只做计算、不启动任何东西：点击图标与本机通道送来的 run 都走 runItem，也就都经由这里，
    展开规则只有一份。mode 决定参数交给谁解释，详见 src/system.py 的 splitArgs；
    path 刻意不展开环境变量，交给下游的 openFile 与 shell。"""
    tool_type = tool.get("type", "文件")
    path = tool.get("path") or tool.get("url") or ""

    # 工具缺失 mode 字段时按类型回退：文件无控制台，Python/Java 用 cmd
    if "mode" in tool:
        mode = tool.get("mode")
    else:
        mode = "cmd" if tool_type in ("Python", "Java") else None

    cwd = os.path.expandvars(tool.get("cwd", ""))
    # 未配置工作目录时，默认使用文件所在目录；默认和配置均需展开环境变量
    # CreateProcessW 文档明确 lpCurrentDirectory 主要供启动器（shell）指定初始工作目录，故不应留空继承 O 自身目录
    if path and not cwd:
        cwd = os.path.expandvars(str(Path(path).parent))
    args = argsPlaceholder(tool.get("args", ""))

    if path_mode == "relative":
        path = convertPath(path, "absolute")
        cwd = convertPath(cwd, "absolute")

    return {"type": tool_type, "path": path, "cwd": cwd, "args": args, "mode": mode}

def runTool(info: dict, operation="open") -> dict:
    """按展开后的信息启动目标，返回 info 供调用方记录实际用了什么。

    只负责 TYPES 分发；需要 GUI 的分支（{Select}、预设、附属服务/进程）由调用方自己处理。"""
    action = TYPES.get(info["type"])
    if not action:
        raise ValueError(f"不支持的类型: {info['type']}")
    action(info["path"], info["cwd"], info["args"], info["mode"], operation)
    return info

def findTool(tools: dict, name: str) -> tuple:
    """按显示名跨分组查找工具，返回 (分组名, 工具)；找不到返回 (None, None)。

    工具名在整个程序内唯一，跨分组也不允许重名，CLI 的 run（只给名称、不指定分组）
    依赖这一点；新增与改名处的校验见 toolNames()。"""
    if not name:
        return None, None
    for group_name, group_tools in tools.items():
        for tool in group_tools or []:
            if tool.get("name", "") == name:
                return group_name, tool
    return None, None


def toolNames(tools: dict, exclude=None) -> set:
    """收集所有分组的工具名，供重名校验使用（工具名跨分组全局唯一）。

    exclude 传正在编辑的那个工具对象本身，把它从已占用的名字里排除掉，否则原样保存
    也会被判成重名。按身份而不是按名字排除：存量配置里可能已有同名，按名字会把同名的
    另一个一起排除掉，反而漏判。"""
    return {
        tool.get("name", "")
        for group_tools in (tools or {}).values()
        for tool in (group_tools or [])
        if tool is not exclude
    }


def copyName(tools: dict, name: str) -> str:
    """给副本取一个未被占用的名字：原名后加 _序号，从 1 起取第一个空位。

    工具名跨分组全局唯一，沿用原名必然撞名，而复制本来就是要一份新的，弹窗让用户改名
    太打断，故自动避让。原名已带 _数字 后缀时从该数字继续，免得 X_1 复制出 X_1_1、
    反复复制同一个副本时名字一路变长。"""
    used = toolNames(tools)
    matched = re.match(r"^(.*)_(\d+)$", name)
    base, index = (matched.group(1), int(matched.group(2)) + 1) if matched else (name, 1)
    while f"{base}_{index}" in used:
        index += 1
    return f"{base}_{index}"


def setApp(app: QApplication):
    config = getConfig()
    font = QFont(config.get("font_family"), config.get("font_size"))
    if sys.platform == "win32":
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        icon = QIcon(str(logo_ico))
    elif sys.platform == "linux":
        icon = QIcon(str(logo_png))
    elif sys.platform == "darwin":
        icon = QIcon(str(logo_icn))
    app.setFont(font)
    app.setWindowIcon(icon)
    env.inject(getConfig())

class SystemTray:
    """系统托盘"""
    
    def __init__(self, parent, app: QApplication = None):
        self.parent = parent
        self.app = app
        self.tray_icon: QSystemTrayIcon = None
        self.tray_menu: QMenu = None
    
    def initTray(self):
        """初始化系统托盘"""
        tray = getConfig().get("tray", True)
        if tray:
            self._createTrayIcon()
    
    def updateTray(self):
        """更新托盘图标状态（根据当前配置）"""
        tray = getConfig().get("tray", True)
        if tray and self.tray_icon is None:
            self._createTrayIcon()
        elif not tray and self.tray_icon:
            self._removeTrayIcon()
    
    def _createTrayIcon(self):
        """创建托盘图标"""
        if self.tray_icon:
            return

        icon = QIcon(str(logo_ico))
        self.tray_icon = QSystemTrayIcon(icon, self.parent)
        self.tray_icon.setToolTip(f"{APP_NAME}")
        
        self.tray_menu = QMenu(self.parent)
        self.tray_menu.setObjectName("tray")
        self.tray_menu.setWindowFlags(Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.tray_menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.tray_menu.setFixedWidth(80)
        
        show_action = self.tray_menu.addAction(tr("主窗口"))
        show_action.triggered.connect(self.showFromTray)
        
        quit_action = self.tray_menu.addAction(tr("退出"))
        quit_action.triggered.connect(self.quitFromTray)
        
        self.tray_icon.show()
        
        self.tray_icon.activated.connect(self.onTrayActivated)
    
    def _removeTrayIcon(self):
        """移除托盘图标"""
        if self.tray_icon:
            self.tray_icon.hide()
            self.tray_icon.deleteLater()
            self.tray_icon = None
        if self.tray_menu:
            self.tray_menu.deleteLater()
            self.tray_menu = None
    
    def showFromTray(self):
        """从托盘显示窗口"""
        self.parent._topWindow()
    
    def quitFromTray(self):
        """从托盘退出程序"""
        self._removeTrayIcon()
        if self.app:
            self.app.quit()
    
    def onTrayActivated(self, reason):
        """托盘图标被点击"""
        if reason == QSystemTrayIcon.ActivationReason.Context:
            if self.tray_menu is None:
                return
            sz = self.tray_menu.sizeHint()
            icon_rect = self.tray_icon.geometry()
            if icon_rect and icon_rect.isValid():
                c = icon_rect.center()
                x = c.x()
                y = c.y() - sz.height()
            else:
                cursor = QCursor.pos()
                x = cursor.x() - sz.width()
                y = cursor.y() - sz.height()
                screen = QApplication.screenAt(cursor)
                if screen:
                    g = screen.availableGeometry()
                    x = max(g.left(), min(x, g.right() - sz.width() - 4))
                    y = max(g.top(), min(y, g.bottom() - sz.height()))
            self.tray_menu.popup(QPoint(x, y))
        elif reason == QSystemTrayIcon.ActivationReason.DoubleClick or reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.showFromTray()

# ServiceProcess 已迁到 src/core/service.py，连同整个服务/进程管理流程一起跑在提权子进程里
# （见 _runService），GUI 侧不再持有监控对象，也不再需要 Qt 定时器版本的轮询。

def validateNameList(text: str, require_extension=False) -> tuple:
    """校验名称列表格式（| 分隔），返回 (是否合法, 错误信息)"""
    if not text.strip():
        return True, ""
    parts = [s.strip() for s in text.split("|") if s.strip()]
    for part in parts:
        if part.startswith('"'):
            if not part.endswith('"'):
                return False, part + " " + tr("引号未闭合")
            inner = part[1:-1]
            if not inner:
                return False, part + " " + tr("引号内容为空")
            if not re.match(r"^[a-zA-Z0-9 _.\-]+$", inner):
                return False, inner + " " + tr("包含不合法字符")
            if require_extension and "." not in inner:
                return False, inner + " " + tr("缺少扩展名")
        else:
            if '"' in part:
                return False, part + " " + tr("引号位置不正确")
            if not re.match(r"^[a-zA-Z0-9.\-_]+$", part):
                return False, part + " " + tr("包含不合法字符")
            if require_extension and "." not in part:
                return False, part + " " + tr("缺少扩展名")
    return True, ""


def checkNameList(service: str, process: str) -> tuple:
    """校验服务与进程名单，返回 (出错项, 错误信息, 白名单命中分组)。

    GUI 与 CLI 共用这一份，避免两处校验漂移。命中白名单如何处置由调用方定：
    GUI 弹窗让用户确认后继续，CLI 没有交互只能拒绝。"""
    valid, msg = validateNameList(service)
    if not valid:
        return "服务", msg, []
    valid, msg = validateNameList(process, require_extension=True)
    if not valid:
        return "进程", msg, []

    blocked = []
    for text, whitelist, field in (
        (service, SERVICE_LIST, "服务"),
        (process, PROCESS_LIST, "进程"),
    ):
        items = [s.strip().strip('"') for s in text.split("|") if s.strip()]
        hit = [item for item in items if item.lower().strip('"') in whitelist]
        if hit:
            blocked.append((field, hit))
    return "", "", blocked


class DragToolButton(QToolButton):
    """支持拖拽排序的工具按钮"""
    
    drag_started = Signal(QWidget, QPoint)  # 拖拽开始信号，传递按钮和起始位置
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self._drag_start_pos = None
        self._is_dragging = False
    
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.position().toPoint()
            self._is_dragging = False
        super().mousePressEvent(event)
    
    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and self._drag_start_pos:
            distance = (event.position().toPoint() - self._drag_start_pos).manhattanLength()
            if distance >= QApplication.startDragDistance():
                if not self._is_dragging:
                    self._is_dragging = True
                    self.drag_started.emit(self, event.position().toPoint())
        super().mouseMoveEvent(event)
    
    def mouseReleaseEvent(self, event):
        self._drag_start_pos = None
        self._is_dragging = False
        super().mouseReleaseEvent(event)

class EditTool(QDialog):
    """编辑工具对话框"""
    
    def __init__(self, tool_data: dict=None, parent=None):
        super().__init__(parent)
        self.tool_data = tool_data or {}
        self.setMinimumWidth(450)
        self.setWindowTitle(tr("编辑") if self.tool_data else tr("新建"))
        self.setWindowFlags(Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._mode_fixed = False
        self._setupUI()
        self._loadData()
        QTimer.singleShot(0, self._doCenter)
    
    def _doCenter(self):
        screen = self.screen()
        if screen:
            screen_geom = screen.geometry()
            x = screen_geom.x() + (screen_geom.width() - self.width()) // 2
            y = screen_geom.y() + (screen_geom.height() - self.height()) // 2
            self.move(x, y)
    
    def _setupUI(self):
        """初始化UI"""
        layout = QVBoxLayout(self)
        
        form_layout = QFormLayout()
        
        self.name_edit = QLineEdit()
        form_layout.addRow(tr("名称"), self.name_edit)

        self.type_combo = QComboBox()
        # 排除"预设"类型，因为预设工具不能通过对话框添加
        available_types = [t for t in TYPES.keys() if t != "预设"]
        for t in available_types:
            label = tr(t) if t in ("文件", "网址") else t
            self.type_combo.addItem(label, userData=t)
        self.type_combo.currentIndexChanged.connect(self._onTypeChanged)
        form_layout.addRow(tr("类型"), self.type_combo)

        # 路径/URL
        def _onBrowse():
            if self.type_combo.currentData() == "网址":
                self._fetchUrlInfo()
                return
            t = self.type_combo.currentData()
            choices = {
                "文件": (tr("选择文件"), ""),
                "Python": ("Python " + tr("脚本"), "Python " + tr("文件") + " (*.py);;" + tr("所有文件") + " (*)"),
                "Java": ("JAR " + tr("文件"), "JAR " + tr("文件") + " (*.jar);;" + tr("所有文件") + " (*)"),
            }
            title, filt = choices.get(t, (tr("选择文件"), ""))
            path = getFilePath(self, title, filt, edit=self.path_edit)
            if path and not self.name_edit.text():
                self.name_edit.setText(Path(path).stem)

        self.path_edit, self.browse_btn = filePathWidget(self, form_layout, tr("路径"), tr("选择文件"), "")
        self._path_label = form_layout.itemAt(form_layout.rowCount() - 1, QFormLayout.ItemRole.LabelRole).widget()
        self.browse_btn.clicked.disconnect()
        self.browse_btn.clicked.connect(_onBrowse)
        
        # 工作目录
        self.cwd_edit, self.cwd_browse_btn = filePathWidget(self, form_layout, tr("工作目录"), "", "", "dir")

        # 参数
        self.args_edit = QLineEdit()
        form_layout.addRow(tr("启动参数"), self.args_edit)

        # 备注
        self.note_edit = QLineEdit()
        self.note_edit.setMaximumHeight(60)
        form_layout.addRow(tr("备注"), self.note_edit)

        # 快捷键
        hotkey_layout = QHBoxLayout()
        self.hotkey_edit = QLineEdit()
        self.hotkey_edit.setToolTip(tr("点击输入快捷键"))
        self.hotkey_key_capture_filter = KeyCaptureFilter(self)
        self.hotkey_key_capture_filter.key_captured.connect(lambda seq: self.hotkey_edit.setText(seq))
        self.hotkey_edit.installEventFilter(self.hotkey_key_capture_filter)
        hotkey_layout.addWidget(self.hotkey_edit)
        self.run_as_admin_cb = QCheckBox(tr("管理员运行"))
        hotkey_layout.addWidget(self.run_as_admin_cb)
        form_layout.addRow(tr("快捷键"), hotkey_layout)

        # 图标
        img_exts = " ".join(f"*{e}" for e in sorted(EXTENSION["IMAGE"]))
        self.icon_edit, _ = filePathWidget(self, form_layout, tr("图标"), tr("选择图标"), tr("图片文件") + f" ({img_exts});;" + tr("所有文件") + " (*)")

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("None", None)
        for key in Terminal:
            self.mode_combo.addItem(key, key)
        self._mode_label = QLabel(tr("运行方式"))
        form_layout.addRow(self._mode_label, self.mode_combo)

        # 附属服务（仅文件类型显示）
        self.service_edit = QLineEdit()
        self._service_label = QLabel(tr("服务"))
        form_layout.addRow(self._service_label, self.service_edit)

        # 附属进程（仅文件类型显示）
        self.process_edit = QLineEdit()
        self._process_label = QLabel(tr("进程"))
        form_layout.addRow(self._process_label, self.process_edit)

        form_layout.setLabelAlignment(Qt.AlignmentFlag.AlignCenter)
        
        layout.addLayout(form_layout)
        
        dialogBox(layout, self, show=False)
    
    def _loadData(self):
        """加载数据"""
        if not self.tool_data:
            return

        self.name_edit.setText(self.tool_data.get("name", ""))

        tool_type = self.tool_data.get("type", "文件")

        # 预设类型不能修改
        if tool_type == "预设":
            self.type_combo.addItem(tr("预设"), userData="预设")
            self.type_combo.setCurrentText(tr("预设"))
            self.type_combo.setEnabled(False)
            self.type_combo.setStyleSheet("QComboBox::down-arrow { width: 0px; } QComboBox::drop-down { width: 0px; }")
            self.path_edit.setEnabled(False)
            self.browse_btn.setEnabled(False)
        else:
            index = self.type_combo.findData(tool_type)
            if index >= 0:
                self.type_combo.setCurrentIndex(index)

        # 优先用存储值，否则按类型默认
        if "mode" in self.tool_data:
            self._mode_fixed = True
            idx = self.mode_combo.findData(self.tool_data.get("mode"))
            if idx >= 0:
                self.mode_combo.setCurrentIndex(idx)

        # URL类型使用url字段，其他类型使用path字段
        if tool_type == "网址":
            self.path_edit.setText(self.tool_data.get("url", ""))
        else:
            self.path_edit.setText(self.tool_data.get("path", ""))

        self.cwd_edit.setText(self.tool_data.get("cwd", ""))
        self.args_edit.setText(self.tool_data.get("args", ""))
        self.service_edit.setText(self.tool_data.get("service", ""))
        self.process_edit.setText(self.tool_data.get("process", ""))
        self.run_as_admin_cb.setChecked(self.tool_data.get("run_as_admin", False))
        self.note_edit.setText(self.tool_data.get("note", ""))
        self.hotkey_edit.setText(self.tool_data.get("hotkey", ""))
        self.icon_edit.setText(self.tool_data.get("icon", ""))
    
    def _onTypeChanged(self):
        """类型改变时更新UI"""
        tool_type = self.type_combo.currentData()
        is_file = tool_type == "文件"
        self.run_as_admin_cb.setVisible(is_file)
        self._service_label.setVisible(is_file)
        self.service_edit.setVisible(is_file)
        self._process_label.setVisible(is_file)
        self.process_edit.setVisible(is_file)

        # 运行方式：网址/预设类型不适用；未锁定存储值时按类型跟随默认（文件无控制台，Python/Java 用 cmd）
        is_url = tool_type == "网址"
        show_mode = not is_url and tool_type != "预设"
        self._mode_label.setVisible(show_mode)
        self.mode_combo.setVisible(show_mode)
        if not self._mode_fixed and show_mode:
            if tool_type in ("Python", "Java"):
                idx = self.mode_combo.findData("cmd")
                self.mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
            else:
                self.mode_combo.setCurrentIndex(0)

        if tool_type == "网址":
            self._path_label.setText("URL")
            self.browse_btn.setText(tr("获取图标"))
            self.browse_btn.setVisible(True)
            self.cwd_edit.setEnabled(False)
            self.cwd_browse_btn.setEnabled(False)
        elif tool_type == "预设":
            self._path_label.setText(tr("路径"))
            self.browse_btn.setVisible(False)
            self.cwd_edit.setEnabled(False)
            self.cwd_browse_btn.setEnabled(False)
        else:
            self._path_label.setText(tr("路径"))
            self.browse_btn.setText(tr("选择"))
            self.browse_btn.setVisible(True)
            self.cwd_edit.setEnabled(True)
            self.cwd_browse_btn.setEnabled(True)
    
    def _fetchUrlInfo(self):
        """获取网址信息并填充名称和图标"""
        url = self.path_edit.text().strip()
        if not url:
            messageBox(self, tr("提示"), tr("请先输入网址"), 1)
            return

        title = fetchWebTitle(url)
        if title and not self.name_edit.text().strip():
            self.name_edit.setText(title)

        icon_path = fetchWebIcon(url)
        if icon_path and not self.icon_edit.text().strip():
            self.icon_edit.setText(icon_path)

    def getData(self) -> dict:
        """获取工具数据"""
        tool_type = self.type_combo.currentData()
        path_text = self.path_edit.text().strip().strip('"')
        cwd_text = self.cwd_edit.text().strip().strip('"')
        icon_text = self.icon_edit.text().strip().strip('"')
        
        path_mode = getConfig().get("Launch.path_mode", "absolute")
        
        if path_mode == "relative" and tool_type != "预设":
            path_text = convertPath(path_text, "relative")
            cwd_text = convertPath(cwd_text, "relative")
            icon_text = convertPath(icon_text, "relative")

        data = {
            "type": tool_type,
            "name": self.name_edit.text().strip(),
            "path": "" if tool_type == "网址" else path_text,
            "cwd": cwd_text,
            "args": self.args_edit.text().strip(),
            "service": self.service_edit.text().strip(),
            "process": self.process_edit.text().strip(),
            "note": self.note_edit.text().strip(),
            "hotkey": self.hotkey_edit.text().strip(),
            "icon": icon_text,
            "run_as_admin": self.run_as_admin_cb.isChecked()
        }
        
        # URL类型使用url字段替代path字段
        if tool_type == "网址":
            del data["path"]
            data["url"] = path_text
        
        # 过滤空值
        data = {k: v for k, v in data.items() if v}
        # 运行方式仅在适用类型且与类型默认不同时写入，否则回退到默认
        if tool_type in ("文件", "Python", "Java"):
            mode = self.mode_combo.currentData()
            default = "cmd" if tool_type in ("Python", "Java") else None
            if mode != default:
                data["mode"] = mode
        
        return data
    
    def accept(self):
        """确认"""
        name = self.name_edit.text().strip()
        if not name:
            messageBox(self, tr("警告"), tr("名称不能为空"), 1)
            return

        if name in toolNames(getConfig().get("Launch.tools", {}), self.tool_data):
            messageBox(self, tr("警告"), tr("名称已存在") + ": " + name, 1)
            return

        if not self.path_edit.text().strip():
            messageBox(self, tr("警告"), tr("路径不能为空"), 1)
            return

        if not self._checkWhitelist():
            return

        super().accept()
        self.deleteLater()

    def _checkWhitelist(self) -> bool:
        """校验服务与进程名单，命中白名单时逐类弹窗让用户确认"""
        error_field, msg, blocked = checkNameList(self.service_edit.text(), self.process_edit.text())
        if error_field:
            messageBox(self, tr("格式错误"), msg, 1)
            return False

        for kind, hit in blocked:
            if not messageBox(self, tr("系统保护"), kind + tr("白名单项") + ": " + ", ".join(hit) + "\n" + tr("这些是系统关键项目，不建议管理") + "\n" + tr("是否仍要保存") + "?"):
                return False
        return True


def _envPlaceholder(args: str) -> tuple[str, dict]:
    """提取 {env: KEY=value} 占位符，返回去掉占位符后的参数，以及需要注入的环境变量"""
    env_vars = {}
    cleaned = re.sub(r'\{env:([^=]+)=([^}]+)\}', lambda m: env_vars.update({m.group(1).strip(): m.group(2).strip()}) or "", args)
    return cleaned.strip(), env_vars


def argsPlaceholder(args: str) -> str:
    if not args:
        return args
    for key, value in GlobalHotkeyListener._placeholders.items():
        placeholder = f"{{{key}}}"
        if placeholder in args and value:
            args = args.replace(placeholder, value)
    return args

def _getGroups(tools: dict) -> list:
    return list(tools.keys()) if tools else []


def _getGroupTools(tools: dict, group: str) -> list:
    return tools.get(group, [])


def _ensureGroup(tools: dict, config, current_group: str) -> str:
    """当无任何分组时，自动创建 o 分组，返回当前分组名"""
    if not tools:
        tools["o"] = []
        config.set("Launch.tools", tools)
        config.set("Launch.active_group", "o")
        config.save()
        return "o"
    return current_group

def getIcon(tool, icon_size=32):
    icon_path = os.path.expandvars(tool.get("icon", ""))
    path = tool.get("path", "") or tool.get("url", "")
    path = os.path.expandvars(path)
    icon = QIcon()
    if icon_path:
        icon_path = convertPath(icon_path, "absolute")
        if os.path.isfile(icon_path):
            if Path(icon_path).suffix.lower() in EXTENSION["IMAGE"]:
                icon = QIcon(icon_path)
            else:
                icon = getFileIcon(icon_path, icon_size)
    elif path:
        try:
            icon = getFileIcon(path, icon_size)
        except Exception:
            logger.exception("获取图标失败")
    return icon


COLOR_SELECTORS = {
    "title_co": "QWidget#title_bar",
    "group_co": "QFrame#group_frame",
    "tool_co": "QWidget#launcher_tools, QWidget#launcher_content, QWidget#tools_inner, QScrollArea#tools_scroll",
}


def buildColorOverride(colors: dict) -> str:
    """根据自定义配色生成覆盖 QSS，追加在主题 QSS 之后使其优先，非法值跳过"""
    rules = []
    for slot, selector in COLOR_SELECTORS.items():
        color = colors.get(slot, "")
        if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            rules.append(f"{selector} {{ background: {color}; }}")
    return "\n".join(rules)


class MainWindow(WindowControl, QMainWindow):
    """启动器主窗口"""
    
    def __init__(self, app: QApplication=None, content=None):
        super().__init__(fallback_size=(600, 400))

        self.app = app
        self.editor = None
        self.config = getConfig()
        self._tools = getConfig().get("Launch.tools", {})
        self._on_top = getConfig().get("Launch.on_top", False)
        self._path_mode = getConfig().get("Launch.path_mode", "absolute")
        self.setStatusBar(None)
        self.system_tray = SystemTray(self, self.app)
        Translator().setLanguage(self.config.get("language", "简体中文"))
        self._current_group = getConfig().get("Launch.active_group", "")
        self._current_group = _ensureGroup(self._tools, getConfig(), self._current_group)
        self._plugin_shortcuts = []
        self._serviceQueues = {}
        self._serviceActive = set()
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._setupUI()
        self.applyTheme()
        self.system_tray.initTray()
        self._loadGeometry()
        self.refreshTool()

        # content 为命令行传入的目标列表（拖拽/右键关联/手动），延迟到事件循环启动后逐个打开
        if content:
            def openTargets():
                for target in content:
                    self._openEditor(target)
            QTimer.singleShot(0, openTargets)
        
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self.refreshTool)

        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(self._onHover)

        QTimer.singleShot(0, lambda: (self.startGlobalListener(), self._initPlugins()))

        if self.app:
            self.app.aboutToQuit.connect(lambda: (self._saveGeometry(), getConfig().save()))

        OSign.catchException.connect(self.alertException)
        # 1 / 0  # 方便的异常窗口测试

    def alertException(self, message: str):
        """未捕获异常弹窗"""
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("程序发生异常"))
        dialog.setMinimumSize(450, 300)

        layout = QVBoxLayout(dialog)

        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(message)
        text.setStyleSheet("background: transparent;")
        layout.addWidget(text)

        btn_layout = QHBoxLayout()
        ignore_btn = QPushButton(tr("无视"))
        ignore_btn.setFixedSize(120, 36)
        log_btn = QPushButton(tr("查看日志"))
        log_btn.setFixedSize(120, 36)
        feedback_btn = QPushButton(tr("反馈页面"))
        feedback_btn.setFixedSize(120, 36)
        btn_layout.addStretch()
        btn_layout.addWidget(ignore_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(log_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(feedback_btn)
        btn_layout.addStretch()

        ignore_btn.clicked.connect(dialog.reject)
        log_btn.clicked.connect(lambda: (
            self._openEditor(str(log_file)),
            dialog.accept()
        ))
        feedback_btn.clicked.connect(lambda: (
            QApplication.clipboard().setText(message),
            webbrowser.open(f"https://github.com/{AUTHOR}/{APP_NAME}/issues"),
            dialog.accept()
        ))
        layout.addLayout(btn_layout)

        dialog.exec()

    def _openEditor(self, file_path=None):
        """打开/激活编辑器窗口"""
        from src.edit import EditorWindow
        # 按需导入降低内存占用
        if self.editor is None:
            self.editor = EditorWindow(self.app, file_path, main_window=self)
            self.applyTheme(self.editor)
            self.editor.destroyed.connect(lambda: setattr(self, 'editor', None))
        elif file_path:
            self.editor.openFilePath(file_path)
        self.editor.show()
        self.editor.raise_()
        self.editor.activateWindow()
        return self.editor

    def applyTheme(self, window=None):
        """应用主题到窗口"""
        if not window:
            window = self
        try:
            theme = self.config.get("theme", "Light")
            theme_file = user_dir / f"{theme}.qss"
            if not theme_file.exists():
                theme_file = theme_dir / f"{theme}.qss"
            if theme_file.exists():
                with open(theme_file, "r", encoding="utf-8") as f:
                    style = f.read()
                current = window.styleSheet()
                if style != current:
                    window.setStyleSheet(style)
                    if isinstance(window, WindowControl):
                        window.updateIcons(theme)

            # 背景图 — 仅主窗口
            if window is self:
                bg = self.config.get("Launch.bg_image", "")
                if bg and Path(bg).exists():
                    bg_qss = (
                        f'QMainWindow {{ background-image: url("{bg.replace(chr(92), "/")}");'
                        f" background-repeat: no-repeat; background-position: center; }}\n"
                        f"QWidget#launcher_root, QWidget#launcher_tools, "
                        f"QWidget#launcher_content, QWidget#tools_inner, "
                        f"QWidget#title_bar, QFrame#group_frame, QScrollArea#tools_scroll "
                        f"{{ background: transparent; }}"
                    )
                    window.setStyleSheet(window.styleSheet() + "\n" + bg_qss)

            # 自定义配色 — 仅主窗口，追加在最后使其优先于主题和背景图
            if window is self:
                override = buildColorOverride(self.config.get("Launch.colors", {}))
                if override:
                    window.setStyleSheet(window.styleSheet() + "\n" + override)

            # 透明度
            opacity = self.config.get("Launch.opacity", 1.0)
            window.setWindowOpacity(opacity)
        except Exception:
            logger.exception("应用主题失败")

    def _initPlugins(self):
        """初始化插件系统"""
        try:
            pm = getPluginManager(main=self)
            pm.initConfig(getConfig())
        except Exception:
            logger.exception("插件初始化失败")

    def startGlobalListener(self):
        """启动全局监听器"""
        self._editorHotkeys()
        self.registerHotkeys()
        config = getConfig()
        hotkey_str = config.get("Launch.hotkey", "Ctrl+L")
        mouse_side_enabled = config.get("Launch.mouse_side", False)
        double_ctrl_enabled = config.get("Launch.double_ctrl", False)
        GlobalHotkeyListener().start(self, hotkey_str, mouse_side_enabled, double_ctrl_enabled)

    def _editorHotkeys(self):
        """注册编辑器快捷键（插件）"""
        listener = GlobalHotkeyListener()
        config = getConfig()

        plugin_config = config.get("Plugin", {})
        self._plugin_shortcuts = []
        for pname, pcfg in plugin_config.items():
            hotkey = pcfg.get("hotkey", "")
            if hotkey:
                tool = {"type": "plugin_toggle", "name": pname}
                action_text = pcfg.get("hotkey_action", "")
                if action_text:
                    tool["action"] = action_text
                listener.registerHotkey(hotkey, tool)
                sc = QShortcut(QKeySequence(hotkey), self, context=Qt.ShortcutContext.ApplicationShortcut)
                sc.activated.connect(lambda: None)
                self._plugin_shortcuts.append(sc)

    @Slot()
    def runHotkey(self):
        """通过快捷键运行工具"""
        listener = GlobalHotkeyListener()
        tool = listener._pending_tool
        listener._pending_tool = None
        if not tool:
            return
        tool_type = tool.get("type", "文件")

        if tool_type == "plugin_toggle":
            name = tool.get("name", "")
            editor = self.editor
            if editor:
                plugin = getPluginManager().plugins.get(name)
                if plugin and plugin.getAction():
                    plugin.getAction().trigger()
            return

        # 普通工具（文件/脚本/预设/网址）
        self.runItem(tool)

    def _setupUI(self):
        """初始化UI"""
        # 无边框窗口，可独立移动
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window
        
        # 根据配置设置置顶
        if self._on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        
        self.setWindowFlags(flags)
        
        central_widget = QWidget()
        central_widget.setObjectName("launcher_root")
        self.setCentralWidget(central_widget)
        
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        
        # 标题栏
        self._createTitleBar(main_layout)

        # 内容区域（分组 + 启动项）
        layout_mode = getConfig().get("Launch.layout", "horizontal")
        
        if layout_mode == "horizontal":
            # 横向排列
            self._createGroupBar(main_layout)
            
            separator = QFrame()
            separator.setObjectName("sep_h")
            separator.setFrameShape(QFrame.Shape.HLine)
            main_layout.addWidget(separator)
            
            # 启动项区域
            tools_widget = QWidget()
            tools_widget.setObjectName("launcher_tools")
            self._tools_widget = tools_widget
            tools_layout = QVBoxLayout(tools_widget)
            tools_layout.setContentsMargins(0, 0, 0, 0)
            self._createToolsArea(tools_layout)
            main_layout.addWidget(tools_widget, 1)

        else:
            # 纵向排列
            content_widget = QWidget()
            content_widget.setObjectName("launcher_content")
            content_layout = QHBoxLayout(content_widget)
            content_layout.setContentsMargins(0, 0, 0, 0)
            content_layout.setSpacing(0)
            
            # 分组区域
            self._createGroupBar(content_layout)

            separator = QFrame()
            separator.setObjectName("sep_v")
            separator.setFrameShape(QFrame.Shape.VLine)
            content_layout.addWidget(separator)
            
            # 启动项区域
            tools_widget = QWidget()
            tools_widget.setObjectName("launcher_tools")
            self._tools_widget = tools_widget
            tools_layout = QVBoxLayout(tools_widget)
            tools_layout.setContentsMargins(0, 0, 0, 0)
            self._createToolsArea(tools_layout)
            content_layout.addWidget(tools_widget, 1)
            
            main_layout.addWidget(content_widget, 1)

    def _createTitleBar(self, parent_layout: QVBoxLayout):
        """创建标题栏"""
        title_bar = QWidget()
        title_bar.setObjectName("title_bar")
        title_bar.setFixedHeight(32)
        
        title_layout = QHBoxLayout(title_bar)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(0)
        self.title_notice = QLabel()
        self.title_notice.setObjectName("title_notice")
        self.title_notice.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.title_notice.hide()
        title_layout.addWidget(self.title_notice)
        title_layout.addStretch(1)

        # 复用同一个计时器，避免上一条提示的延时清空提前抹掉新提示
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self.clearTitleNotice)

        self.createMonitor()
        title_layout.addWidget(self.cpu_label)

        self.settings_btn = QPushButton(tr("设置"))
        self.settings_btn.setObjectName("settings_btn")
        self.settings_btn.setMinimumSize(70, 32)
        self.settings_btn.clicked.connect(self._configDialog)
        title_layout.addWidget(self.settings_btn)
        
        self.createWindowButton(title_layout)
        
        parent_layout.addWidget(title_bar)

        self.separate = QFrame()
        self.separate.setObjectName("sep_h")
        self.separate.setFrameShape(QFrame.Shape.HLine)
        parent_layout.addWidget(self.separate)
        
        # 标题栏双击最大化
        title_bar.mouseDoubleClickEvent = self.titleDblClick

    def titleDblClick(self, event):
        """标题栏双击"""
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggleMax()

    def showTitleNotice(self, text: str, duration: int = 3000):
        """在标题栏左侧临时显示提示，duration 毫秒后自动清空。"""
        self.title_notice.setText(text)
        self.title_notice.show()
        self._notice_timer.start(duration)

    def clearTitleNotice(self):
        """清空标题栏提示，供计时器到点后调用。"""
        self._notice_timer.stop()
        self.title_notice.clear()
        self.title_notice.hide()

    def _createGroupBar(self, parent_layout):
        """创建分组按钮栏"""
        self.group_frame = QFrame()
        self.group_frame.setObjectName("group_frame")
        self.group_frame.setFrameShape(QFrame.Shape.NoFrame)
        self.group_frame.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.group_frame.customContextMenuRequested.connect(self._groupMenu)

        self._setupGroupLayout()
        self.refreshGroup()
        
        parent_layout.addWidget(self.group_frame)
    
    def _setupGroupLayout(self):
        """设置分组布局"""
        # 清除旧布局
        if hasattr(self, 'group_layout') and self.group_layout:
            while self.group_layout.count():
                item = self.group_layout.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            self.group_layout.deleteLater()
        
        layout_mode = getConfig().get("Launch.layout", "horizontal")
        if layout_mode == "vertical":
            self.group_layout = QVBoxLayout(self.group_frame)
        else:
            self.group_layout = QHBoxLayout(self.group_frame)
        
        self.group_layout.setContentsMargins(0, 0, 0, 0)
        self.group_layout.setSpacing(0)
    
    def refreshGroup(self):
        """刷新分组按钮"""
        while self.group_layout.count():
            item = self.group_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        
        groups = _getGroups(self._tools)
        
        hover_enabled = getConfig().get("Launch.hover_switch", False)
        
        for group in groups:
            btn = QPushButton(group)
            btn.setObjectName("group_btn")
            btn.setAttribute(Qt.WidgetAttribute.WA_Hover)
            btn.setCheckable(True)
            btn.setChecked(group == self._current_group)
            btn.clicked.connect(lambda checked, g=group: self.switchGroup(g))
            config = getConfig()
            btn.setFixedSize(config.get("Launch.g_w", 80), config.get("Launch.g_h", 30))
            if hover_enabled:
                btn.installEventFilter(self)
            self.group_layout.addWidget(btn)
        
        if not groups:
            h = getConfig().get("Launch.g_h", 30)
            self.group_frame.setFixedHeight(h)
        self.group_layout.addStretch()
    
    def eventFilter(self, obj, event):
        """事件过滤器 - 处理分组按钮悬停"""
        if isinstance(obj, QPushButton):
            if event.type() == QEvent.Type.HoverEnter:
                group = obj.text()
                if group != self._current_group:
                    self._hover_timer.stop()
                    self._hover_target = group
                    self._hover_timer.start(500)
            elif event.type() == QEvent.Type.HoverLeave:
                self._hover_timer.stop()
        return super().eventFilter(obj, event)

    def _onHover(self):
        """悬停定时器触发时切换分组"""
        if self._hover_target:
            self.switchGroup(self._hover_target)
    
    def _groupMenu(self, pos):
        child = self.group_frame.childAt(pos)
        group = child.text() if isinstance(child, QPushButton) else None
        menu = QMenu(self)
        menu.addAction(tr("新建"), self._addGroup)
        if group:
            menu.addSeparator()
            rename_action = QAction(tr("重命名"), self)
            rename_action.triggered.connect(lambda checked, g=group: self._renameGroup(g))
            menu.addAction(rename_action)
            delete_action = QAction(tr("删除"), self)
            delete_action.triggered.connect(lambda checked, g=group: self._deleteGroup(g))
            menu.addAction(delete_action)
            menu.addSeparator()
            menu.addAction(tr("上移"), lambda g=group: self._moveGroup(g, -1))
            menu.addAction(tr("下移"), lambda g=group: self._moveGroup(g, 1))
        menu.exec(self.group_frame.mapToGlobal(pos))
    
    def _addGroup(self):
        """添加分组"""
        name = inputDialog(self, tr("新建"), tr("分组名称"))
        if name:
            groups = _getGroups(self._tools)
            if name.strip() in groups:
                messageBox(self, tr("警告"), tr("分组名称已存在"), 1)
                return
            self._tools[name.strip()] = []
            getConfig().save()
            self.refreshGroup()
    
    def _renameGroup(self, group: str):
        """重命名分组"""
        name = inputDialog(self, tr("重命名分组"), tr("新名称"), default=group)
        if name and name != group:
            groups = _getGroups(self._tools)
            if name.strip() in groups:
                messageBox(self, tr("警告"), tr("分组名称已存在"), 1)
                return
            
            self._tools[name.strip()] = self._tools.pop(group)
            
            if self._current_group == group:
                self._current_group = name.strip()
                getConfig().set("Launch.active_group", name.strip())
            
            getConfig().save()
            self.refreshGroup()
            self.refreshTool()
    
    def _deleteGroup(self, group: str):
        """删除分组"""
        if messageBox(self, tr("确认删除"), tr("是否确认删除") + " \"" + group + "\"\n" + tr("该分组下的启动项将被删除")):
            del self._tools[group]

            if self._current_group == group:
                groups = _getGroups(self._tools)
                self._current_group = groups[0] if groups else ""

            self._current_group = _ensureGroup(self._tools, getConfig(), self._current_group)
            # 配置里不能留已删掉的分组名：CLI 的 add 会照着它把这个分组重建出来
            getConfig().set("Launch.active_group", self._current_group)
            getConfig().save()
            self.refreshGroup()
            self.refreshTool()
    
    def _moveGroup(self, group: str, direction: int):
        """移动分组"""
        groups = _getGroups(self._tools)
        idx = groups.index(group)
        new_idx = idx + direction
        if 0 <= new_idx < len(groups):
            groups[idx], groups[new_idx] = groups[new_idx], groups[idx]
            self._tools = {g: self._tools.get(g, []) for g in groups}
            getConfig().set("Launch.tools", self._tools)
            getConfig().save()
            self.refreshGroup()
    
    def switchGroup(self, group: str):
        """切换分组，立即写回磁盘"""
        self._current_group = group
        getConfig().saveKey("Launch.active_group", group)
        self.refreshGroup()
        self.refreshTool()
    
    def _createToolsArea(self, parent_layout: QVBoxLayout):
        """创建启动项区域"""
        scroll_area = QScrollArea()
        scroll_area.setObjectName("tools_scroll")
        scroll_area.setWidgetResizable(True)
        scroll_area.setAcceptDrops(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.dragEnterEvent = lambda e: self.dragEnterEvent(e)
        scroll_area.dropEvent = lambda e: self.dropEvent(e)
        
        self.tools_widget = QWidget()
        self.tools_widget.setObjectName("tools_inner")
        self.tools_widget.setAcceptDrops(True)
        self.tools_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tools_widget.customContextMenuRequested.connect(self._emptyMenu)
        padding = getConfig().get("Launch.padding", 8)
        self.tools_layout = QGridLayout(self.tools_widget)
        self.tools_layout.setContentsMargins(padding, padding, padding, padding)
        self.tools_layout.setSpacing(padding)
        self.tools_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        
        # 启用工具排序拖放
        self.tools_widget.dragEnterEvent = self._dragEnter
        self.tools_widget.dragMoveEvent = self._dragMove
        self.tools_widget.dropEvent = self._toolDrop
        
        scroll_area.setWidget(self.tools_widget)
        parent_layout.addWidget(scroll_area, 1)
    
    def _dragEnter(self, event):
        """工具排序拖拽进入"""
        if event.mimeData().hasFormat("application/x-tool-index"):
            event.acceptProposedAction()
        else:
            event.ignore()
    
    def _dragMove(self, event):
        """工具排序拖拽移动"""
        if event.mimeData().hasFormat("application/x-tool-index"):
            event.acceptProposedAction()
        else:
            event.ignore()
    
    def _toolDrop(self, event):
        """工具排序拖拽放下"""
        if not event.mimeData().hasFormat("application/x-tool-index"):
            event.ignore()
            return
        
        source_index = int(bytes(event.mimeData().data("application/x-tool-index")).decode())
        drop_pos = event.position().toPoint()
        
        # 计算目标位置
        target_index = -1
        for i in range(self.tools_layout.count()):
            item = self.tools_layout.itemAt(i)
            if item and item.widget():
                if item.widget().geometry().contains(drop_pos):
                    target_index = i
                    # 落在右半侧 → 插入到该控件之后
                    if drop_pos.x() > item.widget().geometry().center().x():
                        target_index = i + 1
                    break
        
        if target_index == -1 and self.tools_layout.count() > 0:
            # 拖到空白区域，追加到最后
            tools_widget_rect = self.tools_widget.rect()
            if tools_widget_rect.contains(drop_pos):
                target_index = self.tools_layout.count()
        
        if target_index >= 0 and target_index != source_index:
            tools = _getGroupTools(self._tools, self._current_group)
            if 0 <= source_index < len(tools) and 0 <= target_index <= len(tools):
                item = tools.pop(source_index)
                if source_index < target_index:
                    target_index -= 1
                tools.insert(target_index, item)
                self._tools[self._current_group] = tools
                getConfig().save()
                self.refreshTool()
        
        event.acceptProposedAction()
    
    def refreshTool(self):
        """刷新启动项"""
        while self.tools_layout.count():
            item = self.tools_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        tools = _getGroupTools(self._tools, self._current_group) or []
        if not tools:
            return

        config = getConfig()
        padding = config.get("Launch.padding", 8)
        item_width = config.get("Launch.i_w", 100)
        item_height = config.get("Launch.i_h", 75)
        available = self._tools_widget.width() - 2 * padding

        cols = max(1, available // (item_width + padding))
        cols = min(cols, len(tools))

        if len(tools) <= cols:
            self.tools_layout.setSpacing(padding)
        else:
            cols = max(1, min(available // item_width, len(tools)))
            spacing = (available - cols * item_width) // (cols - 1) if cols > 1 else 0
            self.tools_layout.setSpacing(spacing)

        for i, tool in enumerate(tools):
            btn = self._createButton(tool, i)
            btn.setFixedSize(item_width, item_height)
            self.tools_layout.addWidget(btn, i // cols, i % cols)

    def _createButton(self, tool: dict, index: int) -> DragToolButton:
        """创建工具按钮"""
        name = tool.get("name", tr("未命名"))
        path = tool.get("path", "") or tool.get("url", "")
        note = tool.get("note", "")
        
        btn = DragToolButton()
        btn.setObjectName("tool_btn")
        font = btn.font()
        font.setPointSizeF(max(1.0, font.pointSizeF() - 0.5))
        btn.setFont(font)
        
        # 设置提示
        tip_parts = [name]
        if path:
            tip_parts.append(path)
        if note:
            tip_parts.append(note)
        btn.setToolTip("\n".join(tip_parts))
        
        # 设置图标
        icon_size = getConfig().get("Launch.icon", 32)
        icon = getIcon(tool, icon_size)
        btn.setIcon(icon)
        btn.setIconSize(QSize(icon_size, icon_size))

        # 根据按钮宽度，在空格或英文与其他字符交界处自动换行
        item_width = getConfig().get("Launch.i_w", 100)
        padding = getConfig().get("Launch.padding", 8)
        fm = btn.fontMetrics()
        text_max_width = item_width - padding
        if fm.horizontalAdvance(name) > text_max_width * 1.1:
            mid = len(name) // 2
            best = -1
            for i in range(len(name) - 1):
                a_eng = 'a' <= name[i].lower() <= 'z'
                b_eng = 'a' <= name[i + 1].lower() <= 'z'
                if a_eng != b_eng and (best == -1 or abs(i - mid) < abs(best - mid)):
                    best = i
            if best > 0:
                name = name[:best + (name[best] != ' ')] + '\n' + name[best + 1:]

        # 设置文字在图标下方
        btn.setText(name)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        
        btn.clicked.connect(lambda checked=False, t=tool: self.runItem(t))
        btn.drag_started.connect(self._onDrag)
        
        # 右键菜单
        btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        btn.customContextMenuRequested.connect(lambda pos, t=tool, i=index, b=btn: self._toolMenu(pos, t, i, b))
        
        return btn
    
    def _onDrag(self, source_btn, pos):
        """处理拖拽开始"""
        drag = QDrag(source_btn)
        mime = QMimeData()
        mime.setData("application/x-tool-index", str(self.tools_layout.indexOf(source_btn)).encode())
        drag.setMimeData(mime)
        
        # 创建拖拽时的预览图
        pixmap = source_btn.grab()
        drag.setPixmap(pixmap)
        drag.setHotSpot(pos)
        
        # 执行拖拽
        result = drag.exec(Qt.DropAction.MoveAction)
        
        # 拖拽完成后重置样式
        source_btn.setProperty("dragging", False)
        source_btn.style().unpolish(source_btn)
        source_btn.style().polish(source_btn)
        
    def _toolMenu(self, pos, tool: dict, index: int, btn: QToolButton):
        """显示工具右键菜单"""
        menu = QMenu(self)

        open_location_action = QAction(tr("打开文件位置"), self)
        open_location_action.triggered.connect(lambda: self._openLocation(tool))
        menu.addAction(open_location_action)

        open_terminal_action = QAction(tr("在终端中打开"), self)
        open_terminal_action.triggered.connect(lambda _, t=tool: openTerminal(t.get("path", "")))
        menu.addAction(open_terminal_action)

        open_editor_action = QAction(tr("编辑器打开"), self)
        open_editor_action.triggered.connect(lambda _, t=tool: self._openInEditor(t))
        menu.addAction(open_editor_action)

        menu.addSeparator()
        
        edit_action = QAction(tr("编辑"), self)
        edit_action.triggered.connect(lambda: self._editTool(index))
        menu.addAction(edit_action)
        
        copy_action = QAction(tr("复制"), self)
        copy_action.triggered.connect(lambda: self.copyTool(tool))
        menu.addAction(copy_action)

        move_menu = menu.addMenu(tr("移动到"))
        groups = _getGroups(self._tools)
        for g in groups:
            if g == self._current_group:
                continue
            action = QAction(g, self)
            action.triggered.connect(lambda checked, target=g, t=tool, i=index:
                self._moveTool(t, i, target))
            move_menu.addAction(action)
        
        menu.addSeparator()
        
        delete_action = QAction(tr("删除"), self)
        delete_action.triggered.connect(lambda: self._deleteTool(index))
        menu.addAction(delete_action)
        
        menu.exec(btn.mapToGlobal(pos))
    
    def _emptyMenu(self, pos):
        """在空白区域显示右键菜单"""
        menu = QMenu(self)
        
        add_action = QAction(tr("添加启动项"), self)
        add_action.triggered.connect(self._addTool)
        menu.addAction(add_action)

        add_preset_action = QAction(tr("添加预设项"), self)
        menu.addAction(add_preset_action)
        
        global_pos = self.tools_widget.mapToGlobal(pos)
        action = menu.exec(global_pos)
        
        if action == add_preset_action:
            self._presetMenu(global_pos)
    
    def _presetMenu(self, global_pos):
        """显示预设项菜单"""
        menu = QMenu(self)

        in_menu = menu.addMenu(tr("功能"))
        for name, path in [
            (tr("编辑器"), "editor"),
            (tr("插件管理"), "pluginManager"),
            (tr("重载插件"), "reloadPlugins"),
            (tr("检查更新"), "checkUpdate"),
            (tr("打开日志"), "openLog"),
            (tr("重启程序"), "restartApp"),
            (tr("退出"), "quitApp"),
        ]:
            action = QAction(name, self)
            action.triggered.connect(lambda checked, n=name, p=path: self._addPreset(n, p, ""))
            in_menu.addAction(action)

        # 系统子菜单
        sys_menu = menu.addMenu(tr("系统"))

        for name, path in SYSTEM_ACT.items():
            # 显示名走翻译，但存进配置的仍是原始中文名
            action = QAction(tr(name), self)
            action.triggered.connect(lambda checked, n=name, p=path: self._addPreset(n, p, ""))
            sys_menu.addAction(action)

        # 获取插件列表
        plugin_items = self._pluginItems()
        if plugin_items:
            menu.addSeparator()
            for name, path in plugin_items:
                if path.startswith("plugin_menu:"):
                    sub_menu = self._pluginSubmenu(name)
                    if sub_menu:
                        menu.addMenu(sub_menu)
                        continue
                action = QAction(tr(name), self)
                action.triggered.connect(lambda checked, n=name, p=path: self._addPreset(n, p, ""))
                menu.addAction(action)
        
        menu.exec(global_pos)
    
    def _pluginItems(self):
        """获取可用的插件项"""
        items = []
        try:
            pm = getPluginManager()
            for description, menu_item, plugin in pluginActionMenu(pm):
                if isinstance(menu_item, QMenu):
                    items.append((description, f"plugin_menu:{description}"))
                elif isinstance(menu_item, QAction) and menu_item.text():
                    items.append((description, f"plugin_action:{description}"))
        except Exception:
            logger.exception("获取插件列表失败")

        return items

    def _getPlugin(self, plugin_name: str):
        """按显示名称获取插件实例"""
        try:
            pm = getPluginManager()
            for _, _, plugin in pluginActionMenu(pm):
                if plugin.description == plugin_name or getattr(plugin, 'name', '') == plugin_name:
                    return plugin
        except Exception:
            logger.exception("获取插件实例失败")
        return None

    def _pluginSubmenu(self, plugin_name: str, source_menu: QMenu = None) -> QMenu:
        """构建插件的子菜单"""
        if source_menu is None:
            inst = self._getPlugin(plugin_name)
            if not inst:
                return None
            try:
                source_menu = inst.getAction()
            except Exception:
                return None
            if not isinstance(source_menu, QMenu):
                return None

        sub_menu = QMenu(plugin_name, self)
        for action in source_menu.actions():
            action_text = action.text()
            if not action_text:
                continue
            sub_action = QAction(action_text, self)
            sub_action.triggered.connect(
                lambda checked, at=action_text, pn=plugin_name:
                self._addPreset(at, f"plugin_action:{pn}:{at}", "")
            )
            sub_menu.addAction(sub_action)
        return sub_menu

    def _addPreset(self, name: str, path: str, note: str):
        """添加预设项"""
        if name in toolNames(self._tools):
            messageBox(self, tr("警告"), tr("名称已存在") + ": " + name, 1)
            return
        tool_data = {
            "name": name,
            "type": "预设",
            "path": path,
            "cwd": "",
            "args": "",
            "note": note,
            "hotkey": "",
            "icon": ""
        }
        tool_data = {k: v for k, v in tool_data.items() if v}
        self._tools.setdefault(self._current_group, []).append(tool_data)
        getConfig().save()
        self.refreshTool()
    
    def _addTool(self):
        """添加启动项"""
        dialog = EditTool(parent=self)
        dialog.accepted.connect(lambda: self._editAccepted(dialog))
        dialog.show()
    
    def _editTool(self, index: int):
        """编辑启动项"""
        tools = _getGroupTools(self._tools, self._current_group)
        if 0 <= index < len(tools):
            tool = tools[index]
            dialog = EditTool(tool, parent=self)
            dialog.accepted.connect(lambda d=dialog, i=index: self._onToolUpdate(d, i))
            dialog.show()
    
    def _onToolUpdate(self, dialog, index):
        tool_data = dialog.getData()
        self._tools[self._current_group][index] = tool_data
        getConfig().save()
        self.refreshTool()
        self.registerHotkeys()
        dialog.close()
    
    def copyTool(self, tool: dict):
        """复制启动项，副本名自动避开重名"""
        new_tool = copy.deepcopy(tool)
        new_tool["name"] = copyName(self._tools, tool.get("name", ""))
        new_tool = {k: v for k, v in new_tool.items() if v}
        self._tools.setdefault(self._current_group, []).append(new_tool)
        getConfig().save()
        self.refreshTool()

    def _moveTool(self, tool: dict, index: int, target_group: str):
        """将工具移动到目标分组"""
        self._tools[self._current_group].pop(index)
        self._tools.setdefault(target_group, []).append(tool)
        getConfig().save()
        self.refreshTool()
        self.refreshGroup()
    
    def _openLocation(self, tool: dict):
        """打开工具文件位置"""
        tool_type = tool.get("type", "文件")
        if tool_type == "网址":
            webbrowser.open(tool.get("url", ""))
            return
        tool_path = os.path.expandvars(tool.get("path", ""))
        if not tool_path:
            return
        if self._path_mode == "relative":
            tool_path = convertPath(tool_path, "absolute")
        showFile(tool_path)

    def _openInEditor(self, tool: dict):
        """在编辑器中打开工具文件"""
        tool_path = os.path.expandvars(tool.get("path", ""))
        if not tool_path:
            return
        path_mode = self._path_mode
        if path_mode == "relative":
            tool_path = convertPath(tool_path, "absolute")
        self._openEditor(tool_path)
    
    def _deleteTool(self, index: int):
        """删除启动项"""
        tools = _getGroupTools(self._tools, self._current_group)
        if 0 <= index < len(tools):
            tool = tools[index]
            if messageBox(self, tr("确认删除"), tr("是否确认删除") + " \"" + tool.get('name', '') + "\""):
                self._tools[self._current_group].pop(index)
                getConfig().save()
                self.refreshTool()
                self.registerHotkeys()

    def _restartApp(self):
        """重启程序，先检查编辑器未保存文件"""
        if self.editor:
            editors = list(self.editor._iterEditors())
            if self.editor._checkUnsavedFiles(editors):
                return
        restartApplication(self)

    def runItem(self, tool: dict, notify=True):
        """启动工具，返回错误信息；已发出启动（或已安排 {Select}）时返回 None。

        notify 为 False 时不弹窗而是把错误返回：本机通道靠它把失败如实回给 CLI，否则模态
        弹窗会占住事件循环，调用方只能等到超时。预设里带界面的动作仍会弹。"""
        args_raw = tool.get("args", "")

        clean_args, env_vars = _envPlaceholder(args_raw)
        if env_vars:
            tool = dict(tool)
            tool["args"] = clean_args
            args_raw = clean_args

        if "{Select}" in args_raw:
            self.hide()
            QTimer.singleShot(500, lambda t=tool: self._runSelect(t))
            return None

        loop = None
        state = {"error": None}
        with env.tempEnv(env_vars):
            try:
                info = expandTool(tool, self._path_mode)

                if not info["path"] and info["type"] != "预设":
                    if notify:
                        messageBox(self, tr("警告"), tr("路径为空"), 1)
                    return tr("路径为空")

                # 为避免信号阻塞，先隐藏再运行
                if getConfig().get("Launch.run_hide", True):
                    self.hide()
                operation = "runas" if tool.get("run_as_admin") and info["type"] == "文件" else "open"
                service_str = tool.get("service", "").strip()
                process_str = tool.get("process", "").strip()

                if info["type"] == "预设":
                    self.runPreset(tool, env_vars)
                elif info["type"] == "文件" and Path(info["path"]).suffix.lower() == '.exe' and (service_str or process_str):
                    if notify:
                        self._runService(tool, info, service_str, process_str, env_vars, operation)
                    else:
                        loop = QEventLoop()

                        def onServiceDone(error, state=state, loop=loop):
                            state["error"] = error
                            loop.quit()

                        self._runService(tool, info, service_str, process_str, env_vars, operation,
                                         onDone=onServiceDone)
                else:
                    runTool(info, operation)
                logger.info(f"启动工具: {tool.get('name', '')} ({info['type']})")
                if loop is None:
                    return None

            except Exception as e:
                message = tr("启动失败") + f": {str(e)}"
                logger.error(f"启动工具失败: {e}")
                if notify:
                    messageBox(self, tr("错误"), message, 1)
                return message
        loop.exec()
        return state["error"]

    def handleChannelAction(self, action: dict) -> dict:
        """处理本机通道送来的动作并返回回执，由 o.py 起服务端时注册。

        来源有两个：CLI（run 复用本窗口带 GUI 的运行能力，reload 让它跟上磁盘上新加的工具），
        以及另一个 O 进程（open 与 show 把第二次启动的活接过来）。"""
        name = action.get("name", "")
        content = action.get("content")
        if name == "run":
            return self._channelRun(content or {})
        if name == "reload":
            return self._channelReload()
        if name == "open":
            return self._channelOpen(content or [])
        if name == "show":
            return self._channelShow()
        return {"ok": False, "error": "unknown_action", "detail": name}

    def _channelRun(self, content: dict) -> dict:
        """通道运行工具：按名称查找后交给 runItem，与点击图标是同一条路径。

        content 里的 args / mode 是 CLI 的覆盖值（--args 与 --mode），只在传了才覆盖。"""
        name = content.get("tool", "")
        group, found = findTool(getConfig().get("Launch.tools", {}), name)
        if not found:
            return {"ok": False, "error": "tool_not_found", "detail": name}
        tool = dict(found)
        if "args" in content:
            tool["args"] = content["args"]
        if "mode" in content:
            tool["mode"] = content["mode"]
        error = self.runItem(tool, notify=False)
        if error:
            return {"ok": False, "error": "run_failed", "detail": error}
        return {"ok": True, "data": {"group": group, "name": tool.get("name", "")}}

    def _channelReload(self) -> dict:
        """重读磁盘上的工具配置并刷新界面。

        只同步 Launch.tools 而不整体重载：内存里有尚未保存的改动（窗口尺寸、活动分组等），
        整体重载会把它们丢掉，而 CLI 的 add 只动 tools 这一项。registerHotkeys 让 CLI
        新加的快捷键当场生效，否则要等下次增删改或重启。"""
        tools = getConfig().readKey("Launch.tools")
        if tools is None:
            return {"ok": False, "error": "reload_failed"}
        getConfig().set("Launch.tools", tools)
        self._tools = tools
        self.refreshTool()
        self.refreshGroup()
        self.registerHotkeys()
        return {"ok": True, "data": {"groups": len(tools)}}

    def _channelOpen(self, paths: list) -> dict:
        """另一个 O 进程把要打开的目标交给了本进程，走与命令行启动同一条编辑器路径"""
        for path in paths:
            self._openEditor(path)
        return {"ok": True, "data": {"opened": len(paths)}}

    def _topWindow(self):
        """显示窗口并把它抬到同级窗口的最前面。

        WS_EX_TOPMOST 只保证窗口待在顶层那一层，层内仍按 Z 序排；别的顶层窗口（含各自也置顶的）
        抢到前面后，置顶开启也会被盖住，这就是置顶「时好时坏」的来源。故置顶之外还要抬 Z 序。

        快捷键、托盘、本机通道、改设置后重建窗口都走这里，显示加抬升只有一份。"""
        if self.windowState() & Qt.WindowState.WindowMinimized:
            self.setWindowState(Qt.WindowState.WindowActive)
        self.show()
        self._raiseWindow()

    def _raiseWindow(self):
        """只把窗口抬到同级窗口最前，不改变它的可见性。

        raise_() 只改 Z 序、不动键盘焦点，再补系统级 SetForegroundWindow 把整层重新排一遍；
        窗口带 WA_ShowWithoutActivating，show() 不会激活它，这两步不能省。
        请求来自别的进程时本进程没有前台权限，同样依赖 SetForegroundWindow 兜底。

        与 _topWindow() 分开是因为 showEvent 里的调用要排到事件循环下一轮（原因见那里的注释），
        而那一轮窗口可能已经被隐藏；若复用含 show() 的 _topWindow()，会把刚隐藏的窗口又弹出来。"""
        if not self.isVisible():
            return
        self.raise_()
        self.activateWindow()
        activateWindow(self.winId())

    def _channelShow(self) -> dict:
        """另一个 O 进程请求显示本窗口（用户又启动了一次 O）"""
        self._topWindow()
        return {"ok": True}

    def _checkUpdate(self):
        """检查更新"""
        if Interpret:
            messageBox(self, tr("提示"), tr("源码模式下不支持更新"), 1)
            return
        from src.update import UpdateDialog
        UpdateDialog.checkAndUpdate(self)

    def runPreset(self, tool: dict, env_vars=None):
        """运行预设工具"""
        path = tool.get("path") or ""
        
        if path == "Terminal":
            cwd = tool.get("cwd", "")
            if cwd:
                openTerminal(cwd)
                return
            # 未配置工作目录时异步跟随资源管理器当前文件夹，取不到再回落到用户主目录；回调时重新使用注入的临时环境变量
            def openInFolder(folder):
                with env.tempEnv(env_vars or {}):
                    openTerminal(folder or os.path.expanduser("~"))

            explorerFolder(openInFolder)
            return
        
        func_act = {
            "editor": lambda: self._openEditor(),
            "restartApp": lambda: self._restartApp(),
            "quitApp": QApplication.quit,
            "pluginManager": lambda: managePlugins(self),
            "reloadPlugins": lambda: getPluginManager().initConfig(getConfig()),
            "openLog": lambda: self._openEditor(str(log_file)),
            "checkUpdate": lambda: self._checkUpdate(),
        }
        action = func_act.get(path)
        if action:
            action()
            return
        
        if path in SYSTEM_ACT.values():
            openFile(path)
            return
        
        if path.startswith("plugin_action:"):
            # 解析插件：plugin_action:插件名 或 plugin_action:插件名:动作文本
            try:
                parts = path.split(":", 2)
                plugin_name = parts[1]
                action_text = parts[2] if len(parts) >= 3 else None
                
                plugin_instance = self._getPlugin(plugin_name)
                if not plugin_instance:
                    messageBox(self, tr("警告"), tr("未找到插件") + f": {plugin_name}", 1)
                    return
                
                menu_or_action = plugin_instance.getAction()
                if not menu_or_action:
                    messageBox(self, tr("警告"), plugin_name + " " + tr("没有菜单或动作"), 1)
                    return
                
                # 有指定动作文本，在 QMenu 中查找对应 QAction
                if action_text and isinstance(menu_or_action, QMenu):
                    for action in menu_or_action.actions():
                        if action.text() == action_text:
                            action.trigger()
                            return
                    messageBox(self, tr("警告"), tr("未找到插件动作") + f": {action_text}", 1)
                    return
                
                # QAction 直接触发
                if hasattr(menu_or_action, 'trigger'):
                    menu_or_action.trigger()
                    return
                
            except Exception as e:
                messageBox(self, tr("错误"), tr("执行插件动作失败") + f": {str(e)}", 1)
                logger.error(f"执行插件动作失败: {e}")
            return
        
        messageBox(self, tr("警告"), tr("未知的预设功能") + f": {path}", 1)

    def _runService(self, tool: dict, info: dict, service_str: str, process_str: str, env_vars=None, operation="open",
                    onDone=None):
        """启动带有附属服务/进程管理的 exe 程序。

        提权子进程只负责服务和进程管理：禁用、启动服务后写 prepared 状态；
        主进程收到后自己启动目标（普通权限），再通知子进程 start，由子进程采新 PID 并监控。
        用户取消提权时放弃整个启动并给出提示；目标启动失败时通知子进程 abort，停止已启动的服务。

        启动前若已有同名进程，跳过整个服务管理：不拉起提权子进程、不改服务，直接按普通方式启动目标。
        提权子进程启动前还会再检查一次，覆盖等待授权期间才出现的实例；此时子进程写 skipped，
        主进程再按普通方式启动目标（勾选管理员运行时由子进程直接启动）。

        同名进程检查可能遍历整个进程表，放到后台线程执行，回调回到 GUI 线程后由 _onServiceChecked 继续。

        Windows 上如果同时勾选了「管理员运行」，目标本身需要管理员权限，则复用这次提权，
        由子进程代为启动目标并传 launch=True，避免再弹一次 UAC。

        onDone 存在时表示有调用方在等待最终结果：不弹窗，终态调用 onDone(error)。
        """
        name = tool.get("name", "")
        path, cwd = info["path"], info["cwd"]
        path = os.path.abspath(os.path.expandvars(path)) if path else ""
        cwd = os.path.abspath(os.path.expandvars(cwd)) if cwd else ""
        services = [s.strip().strip('"') for s in service_str.split("|") if s.strip()]
        process_names = [p.strip().strip('"') for p in process_str.split("|") if p.strip()]

        services = filterList(services, SERVICE_LIST, "服务")
        process_names = filterList(process_names, PROCESS_LIST, "进程")

        context = {
            "name": name,
            "basename": path.replace("/", "\\").rsplit("\\", 1)[-1].lower(),
            "info": info,
            "operation": operation,
            "env": env_vars or {},
            "services": services,
            "process": process_names,
            "path": path,
            "cwd": cwd,
            "done": onDone,  # 非 None 表示有调用方在等最终结果：不弹窗，终态通过回调返回
        }

        def checkPids():
            try:
                return context, servicePids([context["basename"]]), ""
            except Exception as e:
                return context, None, str(e)

        runAsync(checkPids, on_done=self._onServiceChecked)

    def _onServiceChecked(self, result):
        """后台检查同名进程完成后的流程：已有实例则按普通方式启动，否则排队做服务管理。"""
        try:
            context, pids, error = result
        except Exception:
            logger.error(f"服务管理检查回调参数异常: {result}")
            return
        if error:
            logger.error(f"检查同名进程失败: {error}")
            message = tr("启动失败") + f": {error}"
            if context.get("done") is None:
                messageBox(self, tr("错误"), message, 1)
            self._serviceResult(context, message)
            return
        name = context["name"]
        if pids:
            logger.info(f"启动前已有同名目标，跳过服务管理: {name}, PID: {formatPids(pids)}")
            # 异步回调时 runItem 的临时环境变量作用域已结束，启动前在这里重新注入
            error = None
            try:
                with env.tempEnv(context["env"]):
                    runTool(context["info"], context["operation"])
            except Exception as e:
                logger.exception("启动工具失败")
                error = tr("启动失败") + f": {str(e)}"
                if context.get("done") is None:
                    messageBox(self, tr("错误"), error, 1)
            self._serviceResult(context, error)
            return

        status_path = makeTempPath()
        control_path = makeTempPath()
        payload_path = makeTempPath()
        launch_child = sys.platform == "win32" and context["operation"] == "runas"
        payload = {
            "action": "service",
            "services": context["services"],
            "process": context["process"],
            "path": context["path"],
            "cwd": context["cwd"],
            "args": context["info"]["args"] or "",
            "mode": context["info"]["mode"],
            "env": context["env"],
            "status": status_path,
            "control": control_path,
            "launch": launch_child,
        }
        if not writeJson(payload_path, payload):
            logger.error(f"写入提权参数失败: {name}")
            removeFile(status_path)
            removeFile(control_path)
            removeFile(payload_path)
            error = tr("启动失败") + ": " + tr("写入提权参数失败")
            if context.get("done") is None:
                messageBox(self, tr("错误"), error, 1)
            self._serviceResult(context, error)
            return

        context.update({
            "status": status_path,
            "control": control_path,
            "payload": payload_path,
            "launch": launch_child,
            "phase": "monitor" if launch_child else "prepare",
            "attempts": serviceWaitAttempts(len(context["services"]), launch_child),
        })
        self._serviceQueues.setdefault(context["basename"], []).append(context)
        self._startServiceJob(context["basename"])

    def _startServiceJob(self, basename: str):
        """同名服务管理任务串行启动：首个任务到达 monitoring 后才启动下一个，
        避免多个子进程按进程名同时采到同一批新 PID 而重复监控。"""
        if basename in self._serviceActive:
            return
        queue = self._serviceQueues.get(basename)
        if not queue:
            self._serviceQueues.pop(basename, None)
            return
        context = queue.pop(0)
        if not queue:
            self._serviceQueues.pop(basename, None)
        self._serviceActive.add(basename)

        def launchTask():
            try:
                return context, launchAdmin(context["payload"])
            except Exception as e:
                logger.exception("服务管理子进程启动失败")
                return context, (False, False, str(e))

        # 提权调用可能停在授权弹窗，放到后台线程；回调用绑定方法，保证回到 GUI 线程
        runAsync(launchTask, on_done=self._onServiceLaunched)

    def _serviceResult(self, context: dict, error=None):
        """把服务管理任务的最终结果回传给等待中的调用方，保证只回调一次。"""
        callback = context.get("done")
        context["done"] = None
        if callback:
            callback(error)

    def _finishServiceJob(self, context: dict, error=None):
        """服务管理任务进入终态（已接管/失败/取消/超时）后释放同名队列并回传结果。"""
        basename = context["basename"]
        self._serviceActive.discard(basename)
        self._startServiceJob(basename)
        self._serviceResult(context, error)

    def _onServiceLaunched(self, jobResult):
        """后台提权调用的结果回到 GUI 线程后再继续轮询状态。"""
        try:
            context, result = jobResult
        except Exception:
            logger.error(f"服务管理回调参数异常: {jobResult}")
            return
        if not (isinstance(result, tuple) and len(result) == 3):
            result = (False, False, tr("启动失败"))
        ok, canceled, error = result
        if not ok:
            if canceled:
                logger.info(f"用户取消提权，已放弃启动: {context['name']}")
                message = tr("提权已取消")
                title = tr("提示")
            else:
                logger.warning(f"服务管理子进程未启动: {context['name']}, {error}")
                message = tr("启动失败") + ": " + (error or tr("未知错误"))
                title = tr("错误")
            if context.get("done") is None:
                messageBox(self, title, message, 1)
            self._cleanupServiceFiles(context)
            self._finishServiceJob(context, message)
            return
        self._pollServiceStatus(context)

    def _pollServiceStatus(self, context: dict):
        """轮询子进程状态：prepared 时由主进程启动目标，monitoring 表示子进程已接管，
        skipped 表示启动前已有同名目标，由主进程补一次普通启动。"""
        status = readStatus(context["status"])
        if status is None:
            if context["attempts"] > 0:
                context["attempts"] -= 1
                QTimer.singleShot(500, lambda: self._pollServiceStatus(context))
                return
            self._serviceTimeout(context)
            return

        stage = status.get("stage", "")
        if stage == STAGE_FAILED:
            detail = status.get("error", "")
            error = context.get("pendingError") or (tr("启动失败") + ": " + (detail or tr("未知错误")))
            logger.error(f"服务管理子进程失败: {context['name']}: {error}")
            if context.get("done") is None and not context.get("pendingError"):
                messageBox(self, tr("错误"), error, 1)
            self._cleanupServiceFiles(context)
            self._finishServiceJob(context, error)
            return
        if stage == STAGE_SKIPPED:
            logger.info(f"启动前已有同名目标，跳过服务管理: {context['name']}")
            error = context.get("pendingError")
            if not context["launch"] and context["phase"] != "aborting":
                error = self._launchUnmanagedTarget(context)
                if error and context.get("done") is None:
                    messageBox(self, tr("错误"), error, 1)
            self._cleanupServiceFiles(context)
            self._finishServiceJob(context, error)
            return
        if stage == STAGE_PREPARED and context["phase"] == "prepare":
            self._launchServiceTarget(context)
            return
        if stage == STAGE_MONITORING:
            logger.info(f"服务管理子进程已接管目标进程: {context['name']}")
            error = context.get("pendingError")
            self._cleanupServiceFiles(context)
            self._finishServiceJob(context, error)
            return
        if context["attempts"] > 0:
            context["attempts"] -= 1
            QTimer.singleShot(500, lambda: self._pollServiceStatus(context))
            return
        self._serviceTimeout(context)

    def _launchTarget(self, context: dict):
        """用当前权限启动目标，并临时注入本次启动的环境变量；异常交给调用方处理。"""
        with env.tempEnv(context["env"]):
            runTool(context["info"], context["operation"])

    def _launchUnmanagedTarget(self, context: dict):
        """子进程因已有同名目标而跳过服务管理时，由主进程按普通权限启动目标。

        返回错误信息，成功返回 None；提示窗由调用方决定是否显示。"""
        try:
            self._launchTarget(context)
        except Exception as e:
            logger.exception("主进程启动目标失败")
            return tr("启动失败") + f": {str(e)}"
        return None

    def _launchServiceTarget(self, context: dict):
        """收到 prepared 后在主进程启动目标，并把 start/abort 通知给子进程。"""
        context["phase"] = "monitor"
        context["attempts"] = SERVICE_POLL_ATTEMPTS
        try:
            self._launchTarget(context)
        except Exception as e:
            logger.exception("主进程启动目标失败")
            message = tr("启动失败") + f": {str(e)}"
            context["pendingError"] = message
            if context.get("done") is None:
                messageBox(self, tr("错误"), message, 1)
            self._abortServiceJob(context)
            return

        if not writeControl(context["control"], "start"):
            logger.error(f"通知服务管理子进程失败: {context['name']}")
            message = tr("启动失败") + ": " + tr("通知服务管理子进程失败")
            context["pendingError"] = message
            if context.get("done") is None:
                messageBox(self, tr("错误"), message, 1)
            self._abortServiceJob(context)
            return
        logger.info(f"服务管理子进程已准备就绪，主进程已发起启动: {context['name']}")
        QTimer.singleShot(500, lambda: self._pollServiceStatus(context))

    def _abortServiceJob(self, context: dict):
        """让子进程收尾并等它报告终态，期间不释放同名队列。

        目标启动失败或 start 通知写不进去时，子进程可能还在等控制文件；
        立即释放队列会让下一个任务的服务被旧子进程迟到的停止操作影响。"""
        if not writeControl(context["control"], "abort"):
            logger.error(f"通知服务管理子进程终止失败: {context['name']}")
        context["phase"] = "aborting"
        context["attempts"] = serviceWaitAttempts(len(context["services"]), False) + 20
        QTimer.singleShot(500, lambda: self._pollServiceStatus(context))

    def _serviceTimeout(self, context: dict):
        """等待子进程状态超出预算后提示并给出打开日志的入口。"""
        logger.warning(f"服务管理子进程未返回状态: {context['name']}")
        if context["phase"] == "aborting":
            self._cleanupServiceFiles(context)
            self._finishServiceJob(context, context.get("pendingError") or tr("等待服务管理子进程结果超时"))
            return
        if context["phase"] == "prepare":
            # 子进程可能还在准备服务，写 abort 让它准备完后收尾并停止已启动的服务
            writeControl(context["control"], "abort")
        else:
            removeFile(context["control"])
        removeFile(context["status"])
        removeFile(context["payload"])

        message = context.get("pendingError") or tr("等待服务管理子进程结果超时")
        if context.get("done") is None:
            dialog = QDialog(self)
            dialog.setWindowTitle(tr("警告"))
            dialog.setMinimumWidth(360)
            layout = QVBoxLayout(dialog)
            label = QLabel(tr("等待服务管理子进程结果超时"))
            label.setWordWrap(True)
            layout.addWidget(label)
            btn_layout = QHBoxLayout()
            log_btn = QPushButton(tr("打开日志"))
            ok_btn = QPushButton(tr("确定"))
            btn_layout.addStretch()
            btn_layout.addWidget(log_btn)
            btn_layout.addStretch()
            btn_layout.addWidget(ok_btn)
            btn_layout.addStretch()
            log_btn.clicked.connect(lambda: self._openEditor(str(log_file)))
            ok_btn.clicked.connect(dialog.accept)
            layout.addLayout(btn_layout)
            dialog.exec()
        self._finishServiceJob(context, message)

    def _cleanupServiceFiles(self, context: dict):
        """删除本次服务管理使用的临时文件。"""
        removeFile(context["status"])
        removeFile(context["control"])
        removeFile(context["payload"])

    def _configDialog(self):
        """显示设置对话框"""
        app_config = getConfig()
        dialog = SettingsDialog(app_config, self)
        dialog.settings_changed.connect(self._configAccept)
        dialog.restart_required.connect(lambda: self._restartApp())
        dialog.exec()
    
    def _configAccept(self):
        env.inject(getConfig())
        listener = GlobalHotkeyListener()
        self._path_mode = getConfig().get("Launch.path_mode", "absolute")
        self._on_top = getConfig().get("Launch.on_top", False)
        self._tools = getConfig().get("Launch.tools", {})
        hotkey_str = getConfig().get("Launch.hotkey", "Ctrl+L")
        mouse_side_enabled = getConfig().get("Launch.mouse_side", False)
        double_ctrl_enabled = getConfig().get("Launch.double_ctrl", False)
        listener.restart(self, hotkey_str, mouse_side_enabled, double_ctrl_enabled)
        self._editorHotkeys()
        self.system_tray.updateTray()
        
        # 更新窗口置顶状态
        self._keepTop()
        
        self._usage_monitor.stop()

        # 始终重建UI以确保事件过滤器正确安装/卸载
        old_widget = self.centralWidget()
        if old_widget:
            old_widget.deleteLater()
        self._setupUI()
        self.applyTheme()
        QTimer.singleShot(0, self.refreshTool)
    
    def _keepTop(self):
        """更新窗口置顶状态"""
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window
        if self._on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        
        self.setWindowFlags(flags)
        
        # 恢复窗口位置和可见状态
        self.setGeometry(self.geometry())
        # setWindowFlags() 会让窗口重建并短暂掉出顶层那一层，可见时按 _topWindow 重新排一次，
        # 否则改完设置只要立刻切到别的窗口就会退回被盖住的状态
        if self.isVisible():
            self._topWindow()
    
    def _loadGeometry(self):
        """加载窗口位置和大小"""
        width = getConfig().get("Launch.width", 600)
        height = getConfig().get("Launch.height", 400)
        x = getConfig().get("Launch.x")
        y = getConfig().get("Launch.y")
        
        if x and y:
            self.setGeometry(x, y, width, height)
        else:
            self.resize(width, height)
    
    def _saveGeometry(self):
        """保存窗口位置和大小

        开启鼠标跟随（见 showEvent）后坐标每次弹出都会被鼠标位置覆盖，写回 x/y 只会
        让配置里的坐标跟着鼠标漂移，所以此时只存宽高。
        """
        geometry = self.geometry()
        getConfig().set("Launch.width", geometry.width())
        getConfig().set("Launch.height", geometry.height())
        if getConfig().get("Launch.mouse_follow", False):
            return
        getConfig().set("Launch.x", geometry.x())
        getConfig().set("Launch.y", geometry.y())
    
    def dragEnterEvent(self, event: QDragEnterEvent):
        """拖拽进入事件"""
        try:
            if event.mimeData().hasUrls():
                event.acceptProposedAction()
                return
        except Exception:
            logger.exception("拖入事件处理失败")
        event.ignore()
    
    def dropEvent(self, event: QDropEvent):
        """拖拽放下事件"""
        try:
            if not event.mimeData().hasUrls():
                event.ignore()
                return
            
            paths = []
            for u in event.mimeData().urls():
                try:
                    p = u.toLocalFile()
                except Exception:
                    p = ""
                if p:
                    paths.append(os.path.normpath(p))
            
            if not paths:
                event.ignore()
                return
            
            self.addFromDrop(paths[0])
            event.acceptProposedAction()
        except Exception as e:
            messageBox(self, tr("拖拽添加"), str(e), 1)
            event.ignore()
    
    def addFromDrop(self, path: str):
        """从拖拽路径添加工具"""
        
        p = Path(path)
        ext = p.suffix.lower()
        name = p.stem if p.is_file() else p.name
        
        type_map = {
            ".py": "Python",
            ".jar": "Java",
        }
        tool_type = type_map.get(ext, "文件")
        
        tool_data = {
            "type": tool_type,
            "name": name,
            "path": path,
            "cwd": "",
            "args": "",
            "note": "",
            "hotkey": "",
            "icon": ""
        }
        
        dialog = EditTool(tool_data, self)
        dialog.accepted.connect(lambda: self._editAccepted(dialog))
        dialog.show()
    
    def _editAccepted(self, dialog):
        final_data = dialog.getData()
        self._tools.setdefault(self._current_group, []).append(final_data)
        getConfig().save()
        self.refreshTool()
        self.registerHotkeys()
        dialog.close()
    
    def closeEvent(self, event):
        """关闭事件"""
        self._saveGeometry()
        if getConfig().get("tray", True) and self.system_tray.tray_icon:
            event.ignore()
            self.hide()
        else:
            getConfig().save()
            event.accept()
            if self.app:
                self.app.quit()
    
    def resizeEvent(self, event):
        """窗口大小改变事件"""
        super().resizeEvent(event)
        self._resize_timer.stop()
        self._resize_timer.start(200)
    
    @Slot()
    def _toggleWindow(self):
        """接收全局快捷键（双击 Ctrl、Ctrl+L），显示/隐藏启动器"""
        if not (self.windowState() & Qt.WindowState.WindowMinimized) and self.isVisible():
            self.hide()
            return

        self._topWindow()

    def keyPressEvent(self, event):
        """键盘事件"""
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)
    
    def hideEvent(self, event):
        """窗口隐藏事件（托盘隐藏时暂停资源占用监视）"""
        super().hideEvent(event)
        if hasattr(self, '_usage_monitor'):
            self._usage_timer_was_active = self._usage_monitor.pause()

    def showEvent(self, event):
        """窗口显示事件"""
        super().showEvent(event)

        # 鼠标跟随，严格居中，贴边时不做屏幕边界收回，不考虑窗口被推出屏幕的情况
        if getConfig().get("Launch.mouse_follow", False):
            cursor = QCursor.pos()
            self.move(cursor.x() - self.width() // 2, cursor.y() - self.height() // 2)

        # 所有显示路径（托盘、快捷键、本机通道、鼠标跟随）都会经过这里，统一在事件返回后补一次抬升；
        # 直接在 showEvent 里改窗口层级会被 Qt 后续的显示逻辑覆盖，故排到事件循环下一轮再执行。
        # 只能调 _raiseWindow()，不能调 _topWindow()：快捷键走 QueuedConnection，同一轮里
        # 「显示→隐藏」会先于这个回调跑完，含 show() 的版本会把刚隐藏的窗口又弹出来。
        if self._on_top:
            QTimer.singleShot(0, self._raiseWindow)

        if hasattr(self, '_usage_monitor'):
            self._usage_monitor.resume(getattr(self, '_usage_timer_was_active', False))
    
    def _runSelect(self, tool):
        """隐藏后捕获选中文本替换 {Select} 再执行工具"""

        def onReady(text):
            GlobalHotkeyListener._placeholders["Select"] = text
            t = dict(tool)
            t["args"] = tool.get("args", "").replace("{Select}", text)
            self.runItem(t)

        copyWait(onReady)
    
    def registerHotkeys(self):
        """注册所有工具快捷键"""
        listener = GlobalHotkeyListener()
        listener.clearToolHotkeys()
        
        all_tools = [t for g in self._tools.values() for t in g]
        for tool in all_tools:
            hotkey = tool.get("hotkey", "")
            if hotkey:
                listener.registerHotkey(hotkey, tool)
