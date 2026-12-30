import os
import sys
import shutil
from typing import Optional, Tuple

from PySide6.QtWidgets import QPushButton, QDialog, QLineEdit, QFormLayout, QVBoxLayout, QHBoxLayout, QListWidgetItem, QLabel, QAbstractItemView
from PySide6.QtGui import QAction
from PySide6.QtCore import Qt, QEventLoop, QTimer

from src.plugin import PluginBase
from src.api import ManagePair, logger, checksum, messageBox, tr, runAsync, getFilePath
from src.core.service import makeResultPath, makeTempPath, writeJson, readResult, removeFile
from src.system import isAdmin, isSystemPath, launchAdmin, moveTrash, explorerFolder, explorerSelected

SOURCE_NOT_EXISTS = "源路径不存在"
SOURCE_SYMLINK = "源路径是符号链接"
SOURCE_NOT_SYMLINK = "源路径是文件或文件夹"
TARGET_NOT_EXISTS = "目标路径不存在"
TARGET_SYMLINK = "目标路径是符号链接"
TARGET_NOT_SYMLINK = "目标路径是文件或文件夹"
NORMAL = "正常"
BROKEN = "符号链接已断开"

def resolveLinkTarget(link_path: str, target: str) -> str:
    """解析符号链接目标；相对目标按链接所在目录解析。"""
    if os.path.isabs(target):
        return target
    return os.path.normpath(os.path.join(os.path.dirname(link_path), target))

def folderName(path: str) -> str:
    """取路径末尾的文件夹名或文件名，空路径返回空字符串"""
    if not path:
        return ""
    return os.path.basename(os.path.normpath(path))

class LinkPlugin(PluginBase):
    
    version = "1.0.0"
    description = "符号链接管理"
    
    def loadConfig(self):
        super().loadConfig()
        self.settings.setdefault("links", [])

    def initialize(self):
        if not super().initialize():
            return

    def getAction(self):
        action = QAction(self.description, self.main)
        action.triggered.connect(self.showManageDialog)
        return action
    
    def showManageDialog(self, action=None):
        self.initialize()
        # 主窗口在 runItem 里隐藏后焦点才回到之前的窗口，稍等再进行前台窗口判断并读取选中项
        QTimer.singleShot(500, self._openManageDialog)

    def _openManageDialog(self):
        """读取资源管理器选中项，完成后回调打开管理窗口"""
        explorerSelected(self._showManageDialog)

    def _showManageDialog(self, source):
        """打开管理窗口，并把资源管理器里选中的文件夹填入源路径"""
        if source and not os.path.isdir(source):
            logger.info(f"符号链接管理只接收文件夹，忽略选中的文件: {source}")
            source = ""
        dialog = LinkManage(self.main, pairs=self.settings.get("links", []),
                            on_save=self._onDialogSave, source=source)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.show()
    
    def _onDialogSave(self, pairs):
        """对话框保存回调"""
        self.settings["links"] = pairs
        self.saveConfig()
        logger.info(f"符号链接配置已保存，共 {len(self.settings.get('links', []))} 项")


class LinkManage(QDialog):

    def __init__(self, parent=None, pairs=None, on_save=None, source=""):
        super().__init__(parent)
        self.on_save = on_save
        self._adminLoop = None
        self._adminResult = None
        self._adminError = None
        self._editingItem = None
        self._nameEdited = False
        # 不再因非管理员就在标题上警告：创建符号链接那一步会自动提权（见 _runAdminLink），
        # 用户只需在操作时确认一次 UAC，平时仍以普通权限使用，标成「需要管理员权限」反而误导
        self.setWindowTitle("符号链接管理")
        self.setMinimumSize(450, 300)
        # 置顶，用户切到资源管理器选目标文件夹后可直接回来点“当前文件夹”
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)

        self.pair_manage = ManagePair(self, pairs=pairs, connect_signals=False)
        # 支持拖拽调整顺序；getPairs 按当前列表顺序保存，拖拽后无需额外同步数据
        self.pair_manage.pair_list.setDragDropMode(
            QAbstractItemView.DragDropMode.InternalMove)
        self.pair_manage.pair_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.pair_manage.delete_btn.setText(tr("移除"))

        self.recover_btn = QPushButton("恢复")
        self.test_btn = QPushButton("测试")

        self.name_edit = QLineEdit()
        self.source_edit = QLineEdit(source or "")
        self.target_edit = QLineEdit()
        self.source_btn = QPushButton(tr("选择"))
        self.current_btn = QPushButton(tr("当前文件夹"))
        self.target_btn = QPushButton(tr("选择"))
        self.save_btn = QPushButton(tr("保存并运行"))
        self.clear_btn = QPushButton(tr("清空"))
        self.preview_label = QLabel()
        self.preview_label.setWordWrap(True)
        if source:
            self.name_edit.setText(folderName(source))

        top_layout = QFormLayout()
        top_layout.addRow(tr("名称"), self.name_edit)
        source_layout = QHBoxLayout()
        source_layout.addWidget(self.source_edit)
        source_layout.addWidget(self.source_btn)
        top_layout.addRow(tr("源路径"), source_layout)
        target_layout = QHBoxLayout()
        target_layout.addWidget(self.target_edit)
        target_layout.addWidget(self.current_btn)
        target_layout.addWidget(self.target_btn)
        top_layout.addRow(tr("目标路径"), target_layout)

        main_layout = QVBoxLayout(self)
        main_layout.addLayout(top_layout)
        action_layout = QHBoxLayout()
        action_layout.addWidget(self.save_btn)
        action_layout.addWidget(self.clear_btn)
        action_layout.addStretch()
        main_layout.addLayout(action_layout)
        main_layout.addWidget(self.preview_label)
        main_layout.addWidget(self.pair_manage.pair_list)

        button_layout = QHBoxLayout()
        button_layout.addWidget(self.recover_btn)
        button_layout.addWidget(self.test_btn)
        button_layout.addWidget(self.pair_manage.delete_btn)
        button_layout.addStretch()
        main_layout.addLayout(button_layout)

        self.recover_btn.clicked.connect(self.recoverLink)
        self.test_btn.clicked.connect(self.testAllLinks)
        self.source_btn.clicked.connect(self.selectSource)
        self.current_btn.clicked.connect(self.useCurrentFolder)
        self.target_btn.clicked.connect(self.selectTarget)
        self.save_btn.clicked.connect(self.saveAndRun)
        self.clear_btn.clicked.connect(self.clearForm)
        self.name_edit.textEdited.connect(lambda _: setattr(self, "_nameEdited", True))
        self.source_edit.textChanged.connect(self.onSourceChanged)
        self.target_edit.textChanged.connect(self.updatePreview)
        self.updatePreview()
        self.pair_manage.delete_btn.clicked.connect(self.delete)
        self.pair_manage.pair_list.itemSelectionChanged.connect(self.onSelectionChanged)

    def onSelectionChanged(self):
        """选中列表项时回填表单；取消选中时回到新建状态"""
        selected = self.pair_manage.pair_list.selectedItems()
        if selected:
            item = selected[0]
            # 同一项不重复回填，避免拖拽排序或重新选中时覆盖尚未保存的编辑
            if item is not self._editingItem:
                self.loadItem(item)
        elif self._editingItem is not None:
            self.resetForm()

    def loadItem(self, item):
        """把列表项的名称和源/目标路径回填到顶部表单，进入编辑状态"""
        self._editingItem = item
        # 已有项的名称视为用户已确定；改源路径时不自动覆盖名称
        self._nameEdited = True
        self.name_edit.setText(item.text())
        value = item.data(Qt.ItemDataRole.UserRole) or ""
        if "->" in value:
            source_path, target_path = value.rsplit("->", 1)
        else:
            source_path, target_path = value, ""
        self.source_edit.setText(source_path.strip())
        self.target_edit.setText(target_path.strip())
        self.updatePreview()

    def resetForm(self):
        """清空表单并回到新建状态（不修改列表选中状态）"""
        self._editingItem = None
        self._nameEdited = False
        self.name_edit.clear()
        self.source_edit.clear()
        self.target_edit.clear()
        self.updatePreview()

    def clearForm(self):
        """取消列表选中并清空表单，用于开始新增一项"""
        self.pair_manage.pair_list.clearSelection()
        self.pair_manage.pair_list.setCurrentItem(None)
        self.resetForm()

    def onSourceChanged(self, text):
        """源路径变化时，在用户未手改名称前同步默认名称并刷新预览"""
        if not self._nameEdited:
            self.name_edit.setText(folderName(text.strip()))
        self.updatePreview()

    def updatePreview(self):
        """刷新预览，显示符号链接位置与指向路径"""
        source = self.source_edit.text().strip()
        target = self.target_edit.text().strip()
        if source:
            source = os.path.normpath(source)
        if target:
            target = os.path.normpath(target)
        self.preview_label.setText(
            tr("符号链接位置") + "\n" + source
            + "\n" + tr("指向") + "\n" + target)

    def selectSource(self):
        """选择源文件夹"""
        path = getFilePath(self, tr("选择"), mode="dir")
        if path:
            self.source_edit.setText(os.path.normpath(path))

    def selectTarget(self):
        """选择目标文件夹，并按源路径自动拼接名称"""
        path = getFilePath(self, tr("选择"), mode="dir")
        if path:
            self.setTargetFolder(path)

    def useCurrentFolder(self):
        """把资源管理器当前打开的文件夹设为目标目录"""
        explorerFolder(self.setCurrentFolder)

    def setCurrentFolder(self, folder):
        """异步读取完成后的回调；窗口可能已关闭，忽略失效结果"""
        try:
            if not folder:
                messageBox(self, "警告", tr("未获取到当前文件夹"), 1)
                return
            self.setTargetFolder(folder)
        except RuntimeError:
            logger.info("符号链接管理窗口已关闭，忽略当前文件夹读取结果")

    def setTargetFolder(self, folder: str):
        """目标路径取所选文件夹 + 源文件夹/文件名；源为空时只填所选文件夹"""
        name = folderName(self.source_edit.text().strip())
        self.target_edit.setText(os.path.normpath(os.path.join(folder, name) if name else folder))

    def saveAndRun(self):
        """保存顶部表单：选中项存在时更新该项，否则新增一项，并立即运行"""
        name = self.name_edit.text().strip()
        source = self.source_edit.text().strip()
        target = self.target_edit.text().strip()

        if not name:
            messageBox(self, "警告", "名称不能为空", 1)
            return
        if not source or not target:
            messageBox(self, "警告", "源路径和目标路径不能为空", 1)
            return

        source = os.path.normpath(os.path.expandvars(source))
        target = os.path.normpath(os.path.expandvars(target))
        if isSystemPath(source):
            messageBox(self, "禁止操作", f"源路径涉及系统目录，禁止操作:\n{source}", 1)
            return
        if isSystemPath(target):
            messageBox(self, "禁止操作", f"目标路径涉及系统目录，禁止操作:\n{target}", 1)
            return

        item = self._editingItem
        if item is None:
            item = QListWidgetItem(name)
            self.pair_manage.pair_list.addItem(item)
        else:
            item.setText(name)
        item.setData(Qt.ItemDataRole.UserRole, f"{source}->{target}")
        # 保存后名称视为用户已确定，之后改源路径不再自动覆盖，与 loadItem 保持一致
        self._nameEdited = True
        # 先记录当前编辑项，setCurrentItem 触发的选中变化就不会重新回填覆盖输入
        self._editingItem = item
        self.pair_manage.pair_list.setCurrentItem(item)
        item.setSelected(True)
        if self.on_save:
            self.on_save(self.pair_manage.getPairs())
        self.runLink()

    def closeEvent(self, event):
        """对话框关闭时保存配置"""
        if self.on_save:
            self.on_save(self.pair_manage.getPairs())
        super().closeEvent(event)

    def _onAdminResult(self, result):
        """后台提权结束后回到 GUI 线程保存结果并唤醒等待循环。"""
        self._adminResult = result
        if self._adminLoop is not None:
            self._adminLoop.quit()

    def _onAdminFailed(self, error):
        """后台提权抛出异常时回到 GUI 线程记录错误并唤醒等待循环。"""
        self._adminError = error
        if self._adminLoop is not None:
            self._adminLoop.quit()

    def _runAdminLink(self, target_path: str, link_path: str, is_dir: bool) -> tuple:
        """经一次 UAC 提权执行符号链接创建，返回 (是否成功, 是否用户取消, 错误信息)。

        以前会把整个程序提权重启，代价是用户此后一直以管理员运行；
        现在只提权一个临时子进程做 os.symlink 这一件事，O 自己保持普通权限。
        用户取消 UAC 属于预期行为，此时 canceled 为 True、error 为空，调用方静默放弃。

        payload 写到临时文件，命令行只传文件路径（见 src/core/service.py 的 runAdminChild），
        避免命令行转义问题。提权调用放到后台线程，用局部事件循环等待结果，
        这样 UAC 弹窗期间界面和事件循环仍能工作。子进程把真实失败原因写进结果文件，
        父进程读回后交给界面提示。"""
        target_path = os.path.abspath(target_path)
        link_path = os.path.abspath(link_path)
        result_path = makeResultPath()
        payload_path = makeTempPath()
        try:
            payload = {
                "action": "link",
                "target": target_path,
                "link": link_path,
                "is_dir": is_dir,
                "result": result_path,
            }
            if not writeJson(payload_path, payload):
                removeFile(result_path)
                removeFile(payload_path)
                return False, False, tr("写入提权参数失败")

            self._adminResult = None
            self._adminError = None
            loop = QEventLoop()
            self._adminLoop = loop

            # 禁用当前对话框，避免等待 UAC 期间用户重复点击同一操作
            self.setEnabled(False)
            try:
                runAsync(lambda: launchAdmin(payload_path, wait=True),
                         on_done=self._onAdminResult, on_error=self._onAdminFailed)
                loop.exec()
            finally:
                self.setEnabled(True)
                self._adminLoop = None

            if self._adminError is not None:
                raise RuntimeError(self._adminError)
            result = self._adminResult
            if not (isinstance(result, tuple) and len(result) == 3):
                result = (False, False, tr("启动失败"))
            _, canceled, error = result
            child = readResult(result_path)
            if child is not None:
                child_ok, child_error = child
                return child_ok, False, child_error
            removeFile(result_path)
            if canceled:
                return False, True, ""
            return False, False, error or tr("提权子进程未返回结果")
        except Exception as e:
            logger.exception("提权创建符号链接失败")
            removeFile(result_path)
            return False, False, str(e)
        finally:
            # wait=True 时子进程已退出；启动失败由 launchAdmin 删除，这里兜底清理
            removeFile(payload_path)

    def _handleSymlinkError(self, err_msg):
        """处理符号链接操作错误；err_msg 为 None 表示用户取消提权，静默处理。"""
        if err_msg is None:
            logger.info("用户取消符号链接创建")
            return
        messageBox(self, "错误", f"操作失败: {err_msg}", 1)

    def parseValue(self, value: str) -> Tuple[Optional[str], Optional[str]]:
        if not value:
            return None, None
        if "->" in value:
            parts = value.rsplit("->", 1)
            source_path = os.path.normpath(os.path.expandvars(parts[0].strip()))
            target_path = os.path.normpath(os.path.expandvars(parts[1].strip()))
        else:
            source_path = os.path.normpath(os.path.expandvars(value))
            target_path = None
        # 统一转绝对路径：提权子进程的工作目录不保证与 O 相同，相对路径会解析偏移
        source_path = os.path.abspath(source_path) if source_path and source_path != "." else None
        target_path = os.path.abspath(target_path) if target_path and target_path != "." else None
        return source_path, target_path

    def _createSymlink(self, target_path: str, link_path: str, is_dir: Optional[bool] = None) -> Tuple[bool, Optional[str]]:
        """创建符号链接：在 link_path 创建指向 target_path 的符号链接。

        先直接创建，只有 Windows 上确实缺 SeCreateSymbolicLinkPrivilege（错误码 1314）时才提权：
        非管理员也可能通过开发者模式或组策略拿到该权限，一律提权会无谓地弹一次 UAC，
        用户取消后本来能成功的创建也会失败。仍需提权时只起一个临时子进程执行这一步（见 _runAdminLink），
        不重启整个程序，O 自身保持普通权限。"""
        is_dir_flag = is_dir if is_dir is not None else os.path.isdir(target_path)
        try:
            if sys.platform == "win32":
                os.symlink(target_path, link_path, target_is_directory=is_dir_flag)
            else:
                os.symlink(target_path, link_path)
            logger.info(f"创建符号链接: {link_path} -> {target_path}")
            return True, None
        except OSError as e:
            # 仅权限不足才提权；链接已存在等失败提权也解决不了，直接报原错误
            if sys.platform == "win32" and getattr(e, 'winerror', None) == 1314:
                if not isAdmin():
                    ok, canceled, error = self._runAdminLink(target_path, link_path, is_dir_flag)
                    if ok:
                        return True, None
                    if canceled:
                        return False, None
                    return False, error or tr("创建符号链接失败")
                return False, tr("当前进程缺少创建符号链接的权限")
            logger.exception("创建符号链接失败")
            return False, str(e)

    def _safeMove(self, src: str, dst: str) -> Tuple[bool, Optional[str]]:
        src_drive = os.path.splitdrive(src)[0].lower()
        dst_drive = os.path.splitdrive(dst)[0].lower()
        if src_drive == dst_drive:
            try:
                shutil.move(src, dst)
                return True, None
            except Exception as e:
                return False, f"移动文件失败: {e}"

        try:
            if os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=False)
            else:
                shutil.copy2(src, dst)
            src_hash = checksum(src)
            dst_hash = checksum(dst)
            logger.info(f"跨盘复制校验: {src} -> {dst}")
            if src_hash != dst_hash:
                logger.warning(f"跨盘复制校验失败: {src} ({src_hash}) -> {dst} ({dst_hash})")
                return False, "复制后校验失败，源文件未删除"
            if os.path.isdir(src):
                shutil.rmtree(src)
            else:
                os.remove(src)
            return True, None
        except Exception as e:
            return False, f"跨盘复制失败: {e}"

    def _backupSymlink(self, source_path: str) -> str:
        """把已有符号链接改名到同目录的备份路径，返回备份路径。

        改名的是链接本身而不是它指向的文件；先备份再创建新链接，
        失败或取消时就能恢复原链接，不会像直接删除那样丢失。"""
        directory = os.path.dirname(source_path)
        for _ in range(5):
            backup = os.path.join(directory, f".o-link-backup-{os.urandom(4).hex()}")
            if os.path.lexists(backup):
                continue
            os.rename(source_path, backup)
            logger.info(f"已备份旧符号链接: {source_path} -> {backup}")
            return backup
        raise OSError("无法生成不重复的符号链接备份路径")

    def _restoreLinkBackup(self, backup_path: str, source_path: str) -> Tuple[bool, Optional[str]]:
        """把备份的旧符号链接恢复到原路径，返回 (是否成功, 错误信息)"""
        if os.path.lexists(source_path):
            return False, f"源路径已存在，无法恢复旧符号链接: {source_path}"
        try:
            os.rename(backup_path, source_path)
            return True, None
        except Exception as e:
            return False, f"恢复旧符号链接失败: {e}"

    def _executeLinkOperation(
        self,
        source_path: str,
        target_path: str,
        source_is_symlink: bool,
        source_is_dir: Optional[bool]
    ) -> Tuple[bool, Optional[str]]:
        """移动文件并创建符号链接：
        1. 如果 source_path 是符号链接：保留旧链接，将其目标文件移动到 target_path
        2. 如果 source_path 是普通文件/目录：移动到 target_path
        3. 在 source_path 创建指向 target_path 的符号链接

        旧链接要等文件移动完成、准备创建新链接前才改名备份；创建失败或取消时
        先把文件移回原位置，再把备份改名回 source_path，避免用户丢失原链接。"""
        if isSystemPath(source_path):
            return False, f"源路径涉及系统目录，禁止操作: {source_path}"
        if isSystemPath(target_path):
            return False, f"目标路径涉及系统目录，禁止操作: {target_path}"

        # 如果 source_path 是符号链接，先获取其目标；链接本身保留到创建新链接之前
        original_target = None
        if source_is_symlink:
            try:
                original_target = os.readlink(source_path)
                original_resolved = resolveLinkTarget(source_path, original_target) if original_target else ""
                if original_target and isSystemPath(original_resolved):
                    return False, f"符号链接目标涉及系统目录，禁止操作: {original_resolved}"
                # 损坏的符号链接且 target_path 不存在 → 提前报错，不动旧链接
                if original_target and not os.path.exists(original_resolved) and not os.path.exists(target_path):
                    return False, (
                        f"符号链接已损坏且目标路径不存在: {target_path}"
                    )
            except Exception as e:
                return False, f"读取旧符号链接失败: {e}"
        
        # 移动文件到 target_path
        need_move = False
        move_source = None
        
        if source_is_symlink and original_target:
            # 将符号链接指向的原始文件移动到 target_path
            if os.path.exists(original_resolved):
                move_source = original_resolved
                need_move = True
            else:
                # 原始文件不存在，无法移动，直接创建符号链接
                logger.warning(f"符号链接目标不存在: {original_target}")
        elif not source_is_symlink and os.path.exists(source_path):
            # source_path 是普通文件/目录，移动它
            move_source = source_path
            need_move = True
        
        moved = False
        if need_move and move_source:
            # 检查源和目标是否相同
            if os.path.abspath(move_source) == os.path.abspath(target_path):
                logger.info(f"源路径和目标路径相同，跳过移动: {move_source}")
            else:
                try:
                    if os.path.exists(target_path):
                        return False, f"目标路径已存在: {target_path}"
                    parent = os.path.dirname(target_path)
                    if not os.path.exists(parent):
                        return False, f"目标父目录不存在: {parent}"
                    success, err_msg = self._safeMove(move_source, target_path)
                    if not success:
                        return False, err_msg
                    moved = True
                    logger.info(f"移动文件: {move_source} -> {target_path}")
                except Exception as e:
                    return False, f"移动文件失败: {e}"
        
        # 检查 target_path 是否存在（移动后应该存在，或者原本就存在）
        if not os.path.exists(target_path):
            return False, f"目标路径不存在: {target_path}"
        
        is_dir = source_is_dir if source_is_dir is not None else os.path.isdir(target_path)
        link_backup = None
        if source_is_symlink:
            try:
                link_backup = self._backupSymlink(source_path)
            except Exception as e:
                if moved:
                    rollback_ok, rollback_err = self._safeMove(target_path, move_source)
                    if not rollback_ok:
                        return False, (
                            f"备份旧符号链接失败: {e}\n"
                            f"移动文件到目标路径成功，文件实际位于: {target_path}\n"
                            f"回滚失败: {rollback_err}"
                        )
                return False, f"备份旧符号链接失败: {e}"

        success, err_msg = self._createSymlink(target_path, source_path, is_dir)
        if success:
            if link_backup:
                # 旧链接是新链接的恢复凭据，放到回收站而不是永久删除；
                # 新链接已经创建成功，清理失败只保留隐藏备份，不回滚本次成功。
                if not moveTrash(link_backup):
                    logger.error(f"旧符号链接备份移动到回收站失败: {link_backup}")
            return True, None

        # 创建失败或用户取消：先把移动的文件移回，再恢复旧符号链接
        rollback_ok = True
        rollback_err = None
        if moved:
            rollback_ok, rollback_err = self._safeMove(target_path, move_source)

        restore_ok = True
        restore_err = None
        if link_backup:
            restore_ok, restore_err = self._restoreLinkBackup(link_backup, source_path)

        if rollback_ok and restore_ok:
            if err_msg is None:
                return False, None
            return False, f"创建符号链接失败，已自动回滚: {err_msg}"

        if err_msg is None:
            message = "创建符号链接已取消，但回滚不完整"
        else:
            message = f"创建符号链接失败: {err_msg}"
        if not rollback_ok:
            message += (
                f"\n移动文件到目标路径成功，文件实际位于: {target_path}\n"
                f"回滚失败: {rollback_err}"
            )
        if not restore_ok:
            message += f"\n恢复旧符号链接失败: {restore_err}"
            if link_backup:
                message += f"\n旧符号链接备份保留在: {link_backup}"
        return False, message

    def _recoverLinkOperation(self, source_path: str, target_path: str) -> Tuple[bool, Optional[str]]:
        """恢复操作：删除符号链接，并将文件从 target_path 移回 source_path
        
        Args:
            source_path: 符号链接路径（将恢复为原始文件位置）
            target_path: 当前文件位置（将被移回 source_path）"""
        if isSystemPath(source_path):
            return False, f"源路径涉及系统目录，禁止恢复操作: {source_path}"
        if isSystemPath(target_path):
            return False, f"目标路径涉及系统目录，禁止恢复操作: {target_path}"

        # 1. 删除符号链接（如果存在）
        if os.path.islink(source_path):
            if not moveTrash(source_path):
                return False, f"符号链接移动到回收站失败: {source_path}"
            logger.info(f"已移动符号链接到回收站: {source_path}")
        
        # 2. 将文件从 target_path 移回 source_path（如果 target_path 存在）
        if os.path.exists(target_path):
            # 检查源和目标是否相同
            if os.path.abspath(target_path) == os.path.abspath(source_path):
                logger.info(f"目标路径和源路径相同，无需移动: {target_path}")
                return True, None
            # 检查 source_path 是否已存在（非符号链接）
            if os.path.lexists(source_path):
                return False, f"源路径已存在，无法移动恢复: {source_path}"
            try:
                shutil.move(target_path, source_path)
                logger.info(f"恢复移动文件: {target_path} -> {source_path}")
                return True, None
            except Exception as e:
                return False, f"移动文件恢复失败: {e}"
        else:
            # target_path 不存在，无法恢复
            return False, f"目标路径不存在，无法恢复: {target_path}"

    def getSelectedPair(self):
        selected = self.pair_manage.pair_list.selectedItems()
        if not selected:
            messageBox(self, "警告", "请先选择一个要操作的项", 1)
            return None, None, None
        current_item = selected[0]

        name = current_item.text()
        value = current_item.data(Qt.ItemDataRole.UserRole)
        source_path, target_path = self.parseValue(value)
        
        if target_path is None:
            messageBox(self, "警告", "无效的格式，需要 source_path->target_path 格式", 1)
            return None, None, None
        
        return name, source_path, target_path

    def checkPathLink(self, path: str, symlink_status: str, not_symlink_status: str, not_exists_status: str) -> Tuple[str, Optional[bool]]:
        if os.path.lexists(path):
            is_link = os.path.islink(path)
            if is_link:
                link_target = resolveLinkTarget(path, os.readlink(path))
                is_dir = os.path.isdir(link_target) if os.path.exists(link_target) else None
                return (symlink_status, is_dir)
            else:
                is_dir = os.path.isdir(path)
                return (not_symlink_status, is_dir)
        else:
            return (not_exists_status, None)

    def delete(self):
        selected = self.pair_manage.pair_list.selectedItems()
        if not selected:
            messageBox(self, "警告", "请先选择一个要删除的项", 1)
            return
        current_item = selected[0]

        if not messageBox(self, "确认删除", tr("是否确认删除配置") + " " + current_item.text()):
            row = self.pair_manage.pair_list.row(current_item)
            self.pair_manage.pair_list.takeItem(row)

    def runLink(self):
        result = self.getSelectedPair()
        if result[0] is None:
            return
        
        name, source_path, target_path = result
        status, is_dir = self.checkPathLink(source_path, SOURCE_SYMLINK, SOURCE_NOT_SYMLINK, SOURCE_NOT_EXISTS)

        if status == SOURCE_SYMLINK:
            success, err_msg = self._executeLinkOperation(source_path, target_path, True, is_dir)
            if success:
                messageBox(self, "完成", "已替换旧符号链接", 1)
            else:
                self._handleSymlinkError(err_msg)

        elif status == SOURCE_NOT_SYMLINK:
            if messageBox(self, "确认", f"源路径存在但不是符号链接，是否将其移动到目标路径并创建符号链接？\n{source_path} -> {target_path}", 2):
                success, err_msg = self._executeLinkOperation(source_path, target_path, False, is_dir)
                if success:
                    messageBox(self, "完成", "文件已移动并创建符号链接", 1)
                else:
                    self._handleSymlinkError(err_msg)

        elif status == SOURCE_NOT_EXISTS:
            if not os.path.exists(target_path):
                messageBox(self, "无法创建", "源路径和目标路径均不存在，无法创建符号链接", 1)
                return
            is_dir = os.path.isdir(target_path)
            success, err_msg = self._executeLinkOperation(source_path, target_path, False, is_dir)
            if success:
                messageBox(self, "完成", "符号链接创建成功", 1)
            else:
                self._handleSymlinkError(err_msg)


    def recoverLink(self):
        result = self.getSelectedPair()
        if result[0] is None:
            return
        
        name, source_path, target_path = result
        status, is_dir = self.checkPathLink(source_path, SOURCE_SYMLINK, SOURCE_NOT_SYMLINK, SOURCE_NOT_EXISTS)

        if status == SOURCE_SYMLINK:
            success, err_msg = self._recoverLinkOperation(source_path, target_path)
            if success:
                messageBox(self, "完成", "符号链接已删除，文件已恢复", 1)
            else:
                self._handleSymlinkError(err_msg)
        
        elif status == SOURCE_NOT_SYMLINK:
            if not os.path.exists(target_path):
                messageBox(self, "无法恢复", f"目标路径不存在，无法恢复:\n{target_path}", 1)
                return

            if isSystemPath(source_path):
                messageBox(self, "禁止操作", f"源路径涉及系统目录，禁止删除:\n{source_path}", 1)
                return

            if messageBox(self, "确认覆盖", f"源路径存在且不是符号链接，是否删除该文件或文件夹并从目标路径恢复？\n{source_path}", 2):
                # 先回收已存在的源路径，回收失败就中止恢复，保留目标和源路径两边的内容。
                if not moveTrash(source_path):
                    messageBox(self, "错误", tr("移动到回收站失败"), 1)
                    return
                logger.info(f"源路径已移动到回收站: {source_path}")
                # 调用恢复操作
                success, err_msg = self._recoverLinkOperation(source_path, target_path)
                if success:
                    messageBox(self, "完成", "文件已恢复", 1)
                else:
                    self._handleSymlinkError(err_msg)
        
        elif status == SOURCE_NOT_EXISTS:
            messageBox(self, "完成", "源路径不存在，无需恢复", 1)

    def testAllLinks(self):
        if self.pair_manage.pair_list.count() == 0:
            messageBox(self, "测试结果", "没有符号链接", 1)
            return
        
        results = []
        for i in range(self.pair_manage.pair_list.count()):
            item = self.pair_manage.pair_list.item(i)
            name = item.text()
            value = item.data(Qt.ItemDataRole.UserRole)
            
            if not value:
                results.append(f"{name}: 数据为空")
                continue
            
            source_path, target_path = self.parseValue(value)
            
            if source_path is None or target_path is None:
                results.append(f"{name}: 格式错误 (需要 source->target 格式)")
                continue
            
            source_status, source_is_dir = self.checkPathLink(source_path, SOURCE_SYMLINK, SOURCE_NOT_SYMLINK, SOURCE_NOT_EXISTS)
            target_status, target_is_dir = self.checkPathLink(target_path, TARGET_SYMLINK, TARGET_NOT_SYMLINK, TARGET_NOT_EXISTS)
            
            if source_status == SOURCE_SYMLINK:
                link_target = resolveLinkTarget(source_path, os.readlink(source_path))
                if os.path.exists(link_target):
                    status = NORMAL
                    source_type = "符号链接" + (" (文件夹)" if source_is_dir else " (文件)")
                else:
                    status = BROKEN
                    source_type = "符号链接 (目标不存在)"
            elif source_status == SOURCE_NOT_SYMLINK:
                status = "源路径存在但不是符号链接"
                source_type = f"{'文件夹' if source_is_dir else '文件'}"
            else:
                status = "源路径不存在"
                source_type = "不存在"
            
            if target_status == TARGET_NOT_EXISTS:
                target_type = "不存在"
            elif target_status == TARGET_SYMLINK:
                target_type = "符号链接"
            else:
                target_type = f"{'文件夹' if target_is_dir else '文件'}"
            
            results.append(f"{name}:\n  源: {source_type}\n  目标: {target_type}\n  状态: {status}")
        
        logger.info(f"测试符号链接结果: {results}")
        messageBox(self, "测试结果", "\n\n".join(results), 1)
