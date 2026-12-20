"""更新模块，包含更新包的下载、校验、解压、更新脚本等逻辑，以及更新对话框。"""

import os
import time
import zipfile
import shutil
import subprocess

import requests
from PySide6.QtWidgets import QVBoxLayout, QHBoxLayout, QTextBrowser, QLabel, QPushButton, QProgressBar, QDialog, QApplication
from PySide6.QtCore import Qt, QTimer, QObject, Slot

from src.api import root, data_dir, logger, UPDATE, VERSION, arch, tr, messageBox, download, compareVersions, runAsync
from src.core.md import renderMarkdown
from src.system import moveTrash

# GitHub API 对未认证的匿名请求存在频率限制，需要留意，手动更新无需额外线程


UPDATE_ZIP = data_dir / "update.zip"
UPDATE_PART = UPDATE_ZIP.with_name(UPDATE_ZIP.name + ".part")  # 下载断点续传的临时文件，需一并清理
UPDATE_DIR = data_dir / "update"
OLD_DIR = root / "old"


def getReleaseInfo(url=None):
    """获取最新版本信息，返回 {"version": str, "body": str, "assets": [...]} 或 None"""
    if url is None:
        url = UPDATE
    try:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        data = response.json()
        return {
            "version": data["tag_name"].lstrip("vV"),
            "body": data.get("body", ""),
            "assets": data.get("assets", []),
        }
    except requests.exceptions.Timeout:
        logger.exception("检查更新超时")
        raise TimeoutError("check_timeout")
    except requests.exceptions.RequestException:
        logger.exception("检查更新时发生网络错误")
    except KeyError:
        logger.exception("解析API响应时出错，未找到预期字段")
    except Exception:
        logger.exception("发生未知错误")
    return None


def extractUpdate(zip_path, extract_dir):
    """解压 zip 到目标目录"""
    try:
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        logger.info(f"已解压更新包到 {extract_dir}")
        _flattenSingleDir(extract_dir)
        return True
    except zipfile.BadZipFile:
        logger.exception("更新包损坏")
    except Exception:
        logger.exception("解压更新包时出错")
    return False


def _flattenSingleDir(extract_dir):
    """若解压目录顶层只有一个目录且无散落文件，则将其内容上移一层。

    发布包为保留 O/ 顶层目录（用户手动解压时便于辨认），内部结构会嵌套一层；
    而 update.cmd 的复制命令期望平铺结构，故在此归一化，使两种打包方式都能正确更新。"""
    entries = list(extract_dir.iterdir()) if extract_dir.exists() else []
    dirs = [e for e in entries if e.is_dir()]
    if len(dirs) == 1 and len(dirs) == len(entries):
        inner = dirs[0]
        for item in inner.iterdir():
            shutil.move(str(item), str(extract_dir / item.name))
        shutil.rmtree(inner)
        logger.info(f"已将更新包内容从 {inner.name} 上移一层")


def writeUpdateScript():
    """在 old 下生成 update.cmd。

    脚本从创建起就位于 old，不需要由新程序移动正在运行的脚本，最后随 old 一起进回收站。
    它只负责移动文件和拉起新进程：根目录旧内容移入 old，暂存的新文件移入根目录。
    update.zip 和暂存的空目录不归脚本处理，由新版本启动后的后台流程移入 old。
    按已确认的方案不提供版本自动回退，移动失败就停止并写错误记录，不启动新程序。"""
    OLD_DIR.mkdir(parents=True, exist_ok=True)
    update_cmd = OLD_DIR / "update.cmd"
    # 参数 1 是旧进程 PID，等它真正退出、文件句柄释放后再移动；不能按映像名等待，否则另一个目录的 O 会让更新一直等下去。
    # 脚本位于 old，必须用 %~dp0.. 定位根目录并切换过去，启动新程序时也用 /D 指定根目录，
    # 否则新进程可能以 old 为工作目录，加载旧 DLL 或资源并把它锁住。
    # 根目录移动排除 data 和 old：data 是用户数据且暂存目录在其中，old 是目标目录本身；
    # 顺带排除根目录可能残留的 update.cmd，避免目标与本脚本重名。robocopy 退出码 0-7 为成功，>=8 为失败。
    content = r"""@echo off
chcp 65001 >nul
set "OLDPID=%~1"
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
if "%OLDPID%"=="" goto ready
:wait
tasklist /fi "PID eq %OLDPID%" /fo csv /nh 2>nul | find /i "%OLDPID%" >nul
if errorlevel 1 goto ready
timeout /t 1 /nobreak >nul
goto wait
:ready
cd /d "%ROOT%"
if not exist "%ROOT%\data\update\o.exe" goto noPackage
robocopy "%ROOT%" "%ROOT%\old" /MOVE /E /XD "%ROOT%\data" "%ROOT%\old" /XF "%ROOT%\update.cmd" /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto oldFail
robocopy "%ROOT%\data\update" "%ROOT%" /MOVE /E /XD "%ROOT%\data\update\data" "%ROOT%\data\update\old" /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto newFail
if not exist "%ROOT%\o.exe" goto newFail
start "" /D "%ROOT%" "%ROOT%\o.exe" update
exit /b 0
:noPackage
> "%ROOT%\data\update_error.txt" echo 更新包不完整，已中止更新
exit /b 1
:oldFail
> "%ROOT%\data\update_error.txt" echo 移动旧文件失败，已中止更新
exit /b 1
:newFail
> "%ROOT%\data\update_error.txt" echo 移动新文件失败，已中止更新
exit /b 1
"""
    update_cmd.write_text(content, encoding="utf-8")
    logger.info(f"已生成更新脚本 {update_cmd}")
    return update_cmd


def cleanTemp():
    """清理临时文件"""
    try:
        if UPDATE_ZIP.exists():
            UPDATE_ZIP.unlink()
        if UPDATE_PART.exists():
            UPDATE_PART.unlink()
        if UPDATE_DIR.exists():
            shutil.rmtree(UPDATE_DIR)
    except Exception:
        logger.exception("清理临时文件时出错")


def _moveIntoOld(target):
    """把更新缓存移入 old；重名时追加序号，避免覆盖上一次失败残留。"""
    try:
        if not (target.exists() or target.is_symlink()):
            return True
        OLD_DIR.mkdir(parents=True, exist_ok=True)
        dest = OLD_DIR / target.name
        counter = 1
        while dest.exists() or dest.is_symlink():
            dest = OLD_DIR / f"{target.name}_{counter}"
            counter += 1
        shutil.move(str(target), str(dest))
        logger.info(f"已移入 old: {target} -> {dest}")
        return True
    except Exception:
        logger.exception(f"移入 old 失败: {target}")
        return False


def recycleUpdateOld():
    """更新启动后的后台清理：缓存移入 old，再将 old 整体送入回收站。

    返回 None 表示没有 old，无需提示；True 表示全部成功；False 表示仍有残留。
    普通启动不会调用这里；回收失败只保留文件并返回失败，禁止永久删除兜底。"""
    if not (OLD_DIR.exists() or OLD_DIR.is_symlink()):
        return None
    if OLD_DIR.is_symlink() or not OLD_DIR.is_dir():
        # old 被换成链接或文件时不把缓存写进去，避免沿链接写到别处，只尝试回收这一项本身。
        return bool(moveTrash(str(OLD_DIR)))

    success = True
    for target in (UPDATE_DIR, UPDATE_ZIP):
        try:
            if target.exists() or target.is_symlink():
                if not _moveIntoOld(target):
                    success = False
        except Exception:
            logger.exception(f"检查更新缓存失败: {target}")
            success = False

    # 启动新程序的脚本位于 old，可能还有极短时间未退出而锁住目录，失败后稍等重试。
    recycled = False
    for attempt in range(3):
        if moveTrash(str(OLD_DIR)):
            recycled = True
            break
        if not (OLD_DIR.exists() or OLD_DIR.is_symlink()):
            recycled = True
            break
        if attempt < 2:
            time.sleep(0.8)

    if not recycled or not success:
        logger.error("更新旧文件回收未全部成功，残留文件保持原样")
        return False
    return True


class _CleanupNotifier(QObject):
    """接收后台回收结果；绑定在主线程 QObject 上的槽会由 Qt 排队回主线程执行。"""

    def __init__(self, window):
        super().__init__(window)
        self._window = window

    @Slot(object)
    def onDone(self, result):
        if result is None:
            return
        if result:
            self._window.showTitleNotice(tr("旧文件已移动到回收站"), 3000)
        else:
            self._window.showTitleNotice(tr("旧文件回收失败，仍保留在 old 目录"), 5000)

    @Slot(str)
    def onError(self, message):
        logger.error(f"更新旧文件回收出错: {message}")
        self._window.showTitleNotice(tr("旧文件回收失败，仍保留在 old 目录"), 5000)


def startUpdateCleanup(parent):
    """在主线程调用：后台清理更新残留，完成后在标题栏提示结果。"""
    notifier = _CleanupNotifier(parent)
    runAsync(recycleUpdateOld, on_done=notifier.onDone, on_error=notifier.onError)


class UpdateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._release_info = None
        self._downloading = False
        self._installing = False
        self._checking = False
        self._download_url = None
        self._initUI()

    def _initUI(self):
        self.setWindowTitle(tr("检查更新"))
        self.setMinimumWidth(320)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        layout = QVBoxLayout(self)

        self._version_label = QLabel()
        layout.addWidget(self._version_label)

        self._notes_label = QLabel(tr("更新说明"))
        self._notes_label.hide()
        layout.addWidget(self._notes_label)

        self._notes_text = QTextBrowser()
        self._notes_text.setMinimumHeight(300)
        self._notes_text.setOpenExternalLinks(True)
        self._notes_text.hide()
        layout.addWidget(self._notes_text)

        self._progress = QProgressBar()
        self._progress.setObjectName("rainbow")
        self._progress.setFormat("")
        self._progress.hide()
        self._progress_percent = QLabel()
        self._progress_percent.setFixedWidth(40)
        self._progress_percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._progress_percent.hide()
        progress_layout = QHBoxLayout()
        progress_layout.addWidget(self._progress, 1)
        progress_layout.addWidget(self._progress_percent)
        layout.addLayout(progress_layout)

        btn_layout = QHBoxLayout()

        self._download_btn = QPushButton(tr("下载更新"))
        self._download_btn.clicked.connect(self._download)
        self._download_btn.setEnabled(False)
        self._download_btn.hide()
        btn_layout.addWidget(self._download_btn)

        self._close_btn = QPushButton(tr("取消"))
        self._close_btn.clicked.connect(self.reject)
        btn_layout.addWidget(self._close_btn)

        layout.addLayout(btn_layout)

    def closeEvent(self, event):
        if self._downloading:
            messageBox(self, tr("提示"), tr("正在下载更新，请等待下载完成"), 1)
            event.ignore()
            return
        if self._installing:
            event.ignore()
            return
        cleanTemp()
        event.accept()

    @staticmethod
    def checkAndUpdate(parent):
        dialog = UpdateDialog(parent)
        dialog._check()
        dialog.exec()

    def _check(self):
        if self._checking:
            return
        self._checking = True
        self._release_info = None
        self._download_btn.hide()
        self._download_btn.setEnabled(False)
        self._close_btn.setText(tr("取消"))
        self._notes_text.hide()
        self._notes_label.hide()
        self._version_label.setText(tr("检查中..."))

        runAsync(getReleaseInfo, on_done=self._onCheckResult, on_error=self._onCheckError)

    def showEvent(self, event):
        """窗口显示时直接居中，避免先显示在别处再移动"""
        super().showEvent(event)
        self._centerWindow()

    def _centerWindow(self):
        """将窗口移动到屏幕中央，先按内容调整大小再居中"""
        self.adjustSize()
        screen = self.screen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)

    def _showConfirmOnly(self):
        """隐藏下载按钮，仅保留确定按钮用于关闭窗口"""
        self._download_btn.hide()
        self._close_btn.setText(tr("确定"))

    def _onCheckError(self, message):
        self._checking = False
        logger.exception(f"检查更新出错: {message}")
        if message == "check_timeout":
            self._version_label.setText(tr("检查更新超时，请检查网络连接"))
        else:
            self._version_label.setText(tr("检查更新失败"))
        self._showConfirmOnly()

    def _onCheckResult(self, info):
        self._checking = False
        try:
            if info is None:
                self._version_label.setText(tr("检查更新失败"))
                self._showConfirmOnly()
                return

            version = info["version"]
            if compareVersions(version, VERSION) <= 0:
                self._version_label.setText(tr("当前已是最新版本"))
                self._showConfirmOnly()
                return

            self._release_info = info
            self._version_label.setText(tr("发现新版本") + f" {version}")
            self._download_btn.show()
            self._close_btn.setText(tr("取消"))
            self.setMinimumWidth(560)
            body = info.get("body", "").strip()
            if body:
                self._notes_text.setHtml(renderMarkdown(body) or body)
                self._notes_label.show()
                self._notes_text.show()
            # 待 Release 说明显示后再居中，否则窗口变高会向下延伸偏离屏幕中央
            self._centerWindow()

            asset_name = f"Windows_{arch}.zip"
            for asset in info["assets"]:
                if asset["name"] == asset_name:
                    self._download_url = asset["browser_download_url"]
                    self._download_btn.setEnabled(True)
                    return

            self._version_label.setText(tr("没有找到适用于当前平台的更新包"))
            self._showConfirmOnly()
        except Exception:
            logger.exception("处理更新检查结果时出错")
            self._version_label.setText(tr("检查更新失败"))
            self._showConfirmOnly()

    def _download(self):
        if not self._download_url:
            return
        self._downloading = True
        self._download_btn.setEnabled(False)

        self._progress.setValue(0)
        self._progress.show()
        self._progress_percent.setText("0%")
        self._progress_percent.show()

        runAsync(
            lambda report: download(self._download_url, UPDATE_ZIP, report),
            on_done=self._onDownloadFinished,
            on_error=lambda _: self._onDownloadFinished(False),
            on_progress=self._onProgress,
        )

    def _onProgress(self, current, total):
        if total > 0:
            self._progress.setMaximum(total)
            self._progress.setValue(current)
            self._progress_percent.setText(f"{int(current / total * 100)}%")

    def _onDownloadFinished(self, success):
        self._downloading = False
        self._progress.hide()
        self._progress_percent.hide()
        if success:
            if messageBox(self, tr("提示"), tr("确认重启程序并安装更新？")):
                self._install()
        else:
            cleanTemp()
            messageBox(self, tr("错误"), tr("下载失败"), 1)
            self._download_btn.setText(tr("下载更新"))
            self._download_btn.setEnabled(True)

    def _install(self):
        if self._installing:
            return

        self._installing = True
        self._close_btn.setEnabled(False)
        self._download_btn.setEnabled(False)

        if not extractUpdate(UPDATE_ZIP, UPDATE_DIR):
            messageBox(self, tr("错误"), tr("解压更新包失败"), 1)
            self._installing = False
            self._close_btn.setEnabled(True)
            return

        if not (UPDATE_DIR / "o.exe").is_file():
            # 校验暂存目录顶层是否有主程序，避免更新包内容错误（缺 o.exe）导致脚本删光旧文件后无法启动
            messageBox(self, tr("错误"), tr("更新包内容不完整"), 1)
            self._installing = False
            self._close_btn.setEnabled(True)
            return

        try:
            script = str(writeUpdateScript())
            subprocess.Popen(
                [script, str(os.getpid())],
                creationflags=subprocess.CREATE_NO_WINDOW,
                cwd=str(root),
            )
        except Exception:
            logger.exception("启动更新脚本失败")
            messageBox(self, tr("错误"), tr("启动更新脚本失败"), 1)
            self._installing = False
            self._close_btn.setEnabled(True)
            return

        # 隐藏当前更新窗口，随后退出程序由脚本完成安装
        self.hide()
        QTimer.singleShot(500, QApplication.quit)
