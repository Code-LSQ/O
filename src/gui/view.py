import os
import re
import tarfile
import zipfile
import hashlib
import base64
from pathlib import Path
from typing import NamedTuple

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget, QTextBrowser
from PySide6.QtCore import Qt, QTimer, QObject, QByteArray, QBuffer, QSize
from PySide6.QtGui import QPixmap, QImage, QImageReader, QTextCursor, QTextDocument

from src.api import logger, EXTENSION, tr, fileType, sortKey, ENCODING_MAP
from src.core.md import renderForView


class ModeSpec(NamedTuple):
    """查看模式声明：name 为显示名（兼作注册键），handler 为处理器类，
    ext_keys 为适用的 EXTENSION 分组，content 表示打开时需预读文本内容"""
    name: str
    handler: type
    ext_keys: tuple
    content: bool


class ViewMode:
    # 常量与注册表（ALL/_HANDLERS/EXT_KEYS/_SPECS）由文件末尾的 _MODE_SPECS 统一派生，
    # 新增查看模式只需在声明表追加一行，无需修改本类，也无需调用任何注册方法
    # （处理器类名去掉 Mode 后缀即为模式常量名，如 TextMode → TEXT）

    @classmethod
    def specOf(cls, mode):
        """取模式声明描述"""
        return cls._SPECS[mode]

    @classmethod
    def isImageMode(cls, mode):
        """是否为图像类查看模式（图像/图库）"""
        return mode in (cls.IMAGE, cls.GALLERY)

    @classmethod
    def isMarkdownMode(cls, mode):
        """是否为 Markdown 预览模式"""
        return mode == cls.MARKDOWN

    @classmethod
    def openFile(cls, tab, file_path):
        mode = cls.detectInitial(file_path)
        tab.view_mode = mode
        tab._current_mode = mode
        # 打开新文件即脱离压缩包内图片的查看状态，恢复各保存守卫的正常判断
        tab.getHandler(cls.GALLERY).is_viewing_archive_image = False
        handler = tab.getHandler(mode)
        content = None
        if cls.specOf(mode).content:
            content, encoding = readFile(file_path)
            tab.encoding = encoding
        handler.open(tab, file_path, content)
        return mode

    @classmethod
    def detectInitial(cls, file_path):
        path_lower = file_path.lower()
        # PDF 原先由 QtPdf 渲染，该查看模式已移除；PDF 属二进制文件，改由十六进制模式打开
        if path_lower.endswith(".pdf"):
            return cls.HEX
        for ext in EXTENSION["IMAGE"]:
            if path_lower.endswith(ext):
                return cls.IMAGE
        for key in ("ZIP", "TAR"):
            if any(path_lower.endswith(ext) for ext in EXTENSION[key]):
                return cls.HEX
        for mode, keys in cls.EXT_KEYS.items():
            if mode in (cls.GALLERY, cls.MARKDOWN):
                continue
            for k in keys:
                if any(path_lower.endswith(ext) for ext in EXTENSION[k]):
                    return mode
        return cls.TEXT

    @classmethod
    def supportedModes(cls, file_path=None):
        modes = [cls.TEXT, cls.HEX]
        if not file_path:
            return modes
        path_lower = file_path.lower()
        for mode, keys in cls.EXT_KEYS.items():
            for k in keys:
                if any(path_lower.endswith(ext) for ext in EXTENSION[k]):
                    modes.append(mode)
                    break
        return modes

    @classmethod
    def getCurrent(cls, tab):
        return getattr(tab, "_current_mode", tab.view_mode)

    @classmethod
    def switchMode(cls, tab, mode):
        old = tab.view_mode
        if old == mode:
            return
        old_handler = tab.getHandler(old)
        new_handler = tab.getHandler(mode)
        old_handler.deactivate(tab)
        old_handler.close(tab)
        tab._current_mode = mode
        tab.view_mode = mode
        content = None
        # 无内存内容时需从文件预读（压缩包则读条目清单）
        if cls.specOf(mode).content and not tab._original_content and tab.file_path:
            if tab._archive_type:
                items = listArchive(tab.file_path)
                content = "\n".join(item["name"] for item in items) if items else ""
                tab.encoding = "UTF-8"
            else:
                content, encoding = readFile(tab.file_path)
                tab.encoding = encoding
        new_handler.open(tab, tab.file_path, content)
        new_handler.activate(tab)
        tab.markdown_mode_changed.emit(mode == cls.MARKDOWN)

    @classmethod
    def reloadFile(cls, tab):
        old_cursor_pos = tab.text_edit.textCursor().position()
        scrollbar = tab.text_edit.verticalScrollBar()
        old_scroll_pos = scrollbar.value() if scrollbar else 0

        old_handler = tab.getHandler(tab._current_mode)
        old_handler.deactivate(tab)
        old_handler.close(tab)

        tab.text_edit.show()
        tab.image_scroll.hide()

        tab.view_mode = cls.TEXT
        tab._current_mode = cls.TEXT
        tab._markdown_cache.clear()
        gal = tab.getHandler(cls.GALLERY)
        gal.zip_image_paths = []
        gal.tar_image_paths = []
        gal.archive_current_image = None
        gal.is_viewing_archive_image = False
        tab._archive_type = None

        tab.setFilePath(tab.file_path)
        cls.openFile(tab, tab.file_path)

        new_handler = tab.getHandler(tab._current_mode)
        new_handler.activate(tab)

        try:
            cursor = tab.text_edit.textCursor()
            doc = tab.text_edit.document()
            if doc and old_cursor_pos <= doc.characterCount():
                cursor.setPosition(old_cursor_pos)
                tab.text_edit.setTextCursor(cursor)
        except Exception:
            logger.exception("重载时恢复光标位置失败")

        try:
            if scrollbar:
                scrollbar.setValue(min(old_scroll_pos, scrollbar.maximum()))
        except Exception:
            logger.exception("重载时恢复滚动条位置失败")


class TextMode:
    def open(self, tab, file_path=None, content=None):
        tab.image_scroll.hide()
        tab.text_edit.show()
        if content is not None:
            tab.setContent(content)
        elif tab._original_content:
            original = tab._original_content
            tab._original_content = ""
            tab.setContent(original)
        tab.text_edit.setReadOnly(False)

    def close(self, tab):
        pass

    def activate(self, tab):
        pass

    def deactivate(self, tab):
        pass


class MarkdownMode:
    def open(self, tab, file_path=None, content=None):
        tab.image_scroll.hide()
        tab.text_edit.show()
        content_to_render = content if content is not None else tab._original_content
        tab.setContent(content_to_render)
        tab.text_edit.setReadOnly(False)

    def close(self, tab):
        tab._markdown_cache.clear()
        self._removeHtmlView(tab)
        tab.text_edit.clear()

    def _removeHtmlView(self, tab):
        """移除并销毁 Markdown 预览视图（close 与 deactivate 共用）"""
        html_view = getattr(tab, '_html_view', None)
        if html_view:
            tab.layout().removeWidget(html_view)
            html_view.deleteLater()
            tab._html_view = None

    def activate(self, tab):
        content_to_render = tab._original_content
        if not content_to_render:
            return
        mtime = ""
        if tab.file_path:
            try:
                mtime = str(os.path.getmtime(tab.file_path))
            except OSError:
                logger.exception("获取文件修改时间失败")
        cache_key = hashlib.md5(
            (content_to_render + (tab.file_path or "") + mtime).encode()
        ).hexdigest()
        md_cache = tab._markdown_cache
        html = md_cache.get(cache_key)
        if html is None:
            html, success = renderForView(content_to_render, tab.file_path)
            if success:
                md_cache.set(cache_key, html)
        if html is not None:
            html_view = QTextBrowser()
            html_view.setFont(tab.text_edit.font())
            doc = html_view.document()
            processed = addImageResource(doc, html)
            doc.setHtml(processed)
            # setHtml 后光标在末尾，手动移到开头避免自动滚到底部
            cursor = html_view.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            html_view.setTextCursor(cursor)

            tab.text_edit.hide()
            tab.layout().insertWidget(0, html_view)
            tab._html_view = html_view
        else:
            tab.text_edit.setPlainText(content_to_render)
            tab.text_edit.setReadOnly(False)

    def deactivate(self, tab):
        tab._markdown_cache.clear()
        self._removeHtmlView(tab)
        tab.text_edit.show()
        tab.text_edit.setReadOnly(False)


class HexMode:
    def open(self, tab, file_path=None, content=None):
        target = file_path or tab.file_path
        if not target:
            return
        tab.image_scroll.hide()
        tab.text_edit.show()
        try:
            with open(target, "rb") as f:
                data = f.read()
            display = ""
            for i in range(0, len(data), 16):
                chunk = data[i:i+16]
                hex_part = " ".join(f"{b:02X}" for b in chunk).ljust(48)
                ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
                display += f"{i:08X}  {hex_part}  {ascii_part}\n"
            tab.text_edit.setPlainText(display)
            tab.text_edit.setReadOnly(True)
        except Exception:
            logger.exception("显示十六进制失败")

    def close(self, tab):
        pass

    def activate(self, tab):
        pass

    def deactivate(self, tab):
        pass


class ImageMode(QObject):
    def __init__(self):
        super().__init__()
        self._pixmap = None
        self._zoom_factor = 1.0
        self._min_zoom = 0.1
        self._max_zoom = 10.0
        self._label = None
        self._viewport_installed = False
        self._filter_tab = None

    def open(self, tab, file_path=None, content=None):
        target = file_path or tab.file_path
        if not target:
            return
        if self._label is None:
            self._label = QLabel()
            self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        image = QImage(target)
        if image.isNull():
            return
        pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            return
        self._pixmap = pixmap
        self._zoom_factor = 1.0
        self._label.setPixmap(pixmap)
        tab.image_scroll.setWidget(self._label)
        if not self._viewport_installed:
            self._filter_tab = tab
            tab.image_scroll.viewport().installEventFilter(self)
            self._viewport_installed = True
        tab.text_edit.hide()
        tab.image_scroll.show()
        tab.text_edit.setLineNumbersVisible(False)

    def openArchiveImage(self, tab, archive_path, member_name):
        content = readArchive(archive_path, member_name)
        if content is None:
            return
        image = QImage.fromData(content)
        if image.isNull():
            return
        pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            return
        # 标记正在查看压缩包内的图片：保存类操作据此禁止把文本写回压缩包文件
        tab.getHandler(ViewMode.GALLERY).is_viewing_archive_image = True
        if self._label is None:
            self._label = QLabel()
            self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pixmap = pixmap
        self._zoom_factor = 1.0
        self._label.setPixmap(pixmap)
        tab.image_scroll.setWidget(self._label)
        if not self._viewport_installed:
            self._filter_tab = tab
            tab.image_scroll.viewport().installEventFilter(self)
            self._viewport_installed = True
        tab.text_edit.hide()
        tab.image_scroll.show()

    def eventFilter(self, obj, event):
        if event.type() == event.Type.Wheel:
            modifiers = event.modifiers()
            if modifiers & Qt.KeyboardModifier.ControlModifier:
                delta = event.angleDelta().y()
                if delta > 0:
                    self._zoom_factor += 0.1
                elif delta < 0:
                    self._zoom_factor -= 0.1
                self._zoom_factor = max(self._min_zoom, min(self._max_zoom, self._zoom_factor))
                tab = self._filter_tab
                if tab:
                    self._applyZoom(tab)
                event.accept()
                return True
        return False

    def _applyZoom(self, tab):
        if self._pixmap and not self._pixmap.isNull():
            new_width = int(self._pixmap.width() * self._zoom_factor)
            new_height = int(self._pixmap.height() * self._zoom_factor)
            if new_width > 0 and new_height > 0:
                scaled = self._pixmap.scaled(
                    new_width, new_height,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation
                )
                self._label.setPixmap(scaled)
                w = tab.window()
                if hasattr(w, 'statusBar'):
                    w.statusBar().showMessage(tr("当前缩放") + f" {int(self._zoom_factor * 100)}%", 1500)

    def close(self, tab):
        if self._viewport_installed:
            tab.image_scroll.viewport().removeEventFilter(self)
            self._viewport_installed = False
            self._filter_tab = None
        self._pixmap = None
        self._zoom_factor = 1.0
        if self._label:
            self._label.clear()
            self._label.deleteLater()
            self._label = None

    def activate(self, tab):
        pass

    def deactivate(self, tab):
        pass


class GalleryMode(QObject):
    def __init__(self):
        super().__init__()
        self.archive_type = None
        self.zip_image_paths = []
        self.tar_image_paths = []
        self.archive_current_image = None
        self.is_viewing_archive_image = False

        self._gallery_view_enabled = False
        self._gallery_container = None
        self._gallery_layout = None
        self._gallery_base_width = 800
        self._archive_gallery = False
        self._archive_image_cache = {}
        self._archive_image_sizes = []
        self._archive_path = ""
        self._zoom_factor = 1.0
        self._gallery_items = []
        self._gallery_item_count = 0
        self._gallery_window_size = 2
        self._gallery_loaded = set()
        self._gallery_current_center = -1
        self._gallery_image_heights = []
        self._gallery_label_tops = []
        self._gallery_total_height = 0
        self._gallery_scroll_value = 0
        self._gallery_scrollbar = None
        self._filter_tab = None

    def open(self, tab, file_path=None, content=None):
        if self.archive_type:
            self._enterArcGallery(tab)
        else:
            self._enterFolderGallery(tab)

    def openArchiveImage(self, tab, archive_path, member_name):
        """压缩包内图片查看入口：登记压缩包类型后交由图像模式渲染单图，
        之后切到图库模式时才能知道该按 zip 还是 tar 读取"""
        self.archive_type = "zip" if fileType(archive_path, "ZIP") else "tar"
        tab.getHandler(ViewMode.IMAGE).openArchiveImage(tab, archive_path, member_name)

    def _enterFolderGallery(self, tab):
        file_path = tab.file_path
        if not file_path or not os.path.exists(file_path):
            return
        folder = os.path.dirname(file_path)
        if not folder:
            return
        image_files = self._getFolderImages(folder)
        if not image_files:
            return
        sizes = []
        for img_path in image_files:
            reader = QImageReader(img_path)
            size = reader.size()
            sizes.append(size if size.isValid() else QSize(800, 600))
        self._buildGallery(tab, image_files, sizes, False)

    def _enterArcGallery(self, tab):
        if self.archive_type == "zip" and not self.zip_image_paths:
            self.zip_image_paths = listArchiveImages(tab.file_path)
        if self.archive_type == "tar" and not self.tar_image_paths:
            self.tar_image_paths = listArchiveImages(tab.file_path)

        raw_names = self.zip_image_paths if self.archive_type == "zip" else self.tar_image_paths
        if not raw_names:
            return
        # 逐项读取并探测尺寸，读取失败的条目直接跳过，保证条目与尺寸一一对齐
        # （原先两个列表可能长度不一致，取占位高度时会越界）
        image_names = []
        sizes = []
        for img_name in raw_names:
            img_data = readArchive(tab.file_path, img_name)
            if img_data is None:
                continue
            image_names.append(img_name)
            sizes.append(self._probeImageSize(img_data))
        if not sizes:
            return
        self._archive_path = tab.file_path
        self._archive_image_cache = {}
        self._archive_image_sizes = sizes
        self._buildGallery(tab, image_names, sizes, True)

    def _probeImageSize(self, img_data):
        """从图片字节数据探测尺寸，失败时回退默认值"""
        ba = QByteArray(img_data)
        buf = QBuffer(ba)
        try:
            size = QImageReader(buf).size()
        except Exception:
            logger.exception("探测压缩包内图片尺寸失败")
            size = QSize()
        buf.close()
        return size if size.isValid() else QSize(800, 600)

    def _buildGallery(self, tab, items, sizes, from_archive):
        """画廊公共建表：算高度、累计顶部偏移、建容器与占位标签，并接入滚动懒加载。
        文件夹与压缩包两条入口的差异只剩条目来源与懒加载取图方式"""
        scroll_area = tab.image_scroll
        avail_width = scroll_area.viewport().width() - 20
        if avail_width <= 0:
            avail_width = 800
        self._gallery_view_enabled = True
        self._gallery_base_width = avail_width
        self._zoom_factor = 1.0
        self._gallery_items = items
        self._gallery_item_count = len(items)
        self._gallery_loaded.clear()
        self._gallery_current_center = -1
        self._updateLayoutHeights(sizes)
        container = QWidget()
        container.setStyleSheet("background-color: white;")
        layout = QVBoxLayout(container)
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for i, item in enumerate(items):
            label = QLabel()
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setMinimumHeight(self._gallery_image_heights[i])
            layout.addWidget(label)
        container.setMinimumHeight(self._gallery_total_height)
        self._gallery_container = container
        self._gallery_layout = layout
        self._archive_gallery = from_archive
        if from_archive:
            # 压缩包路径沿用原先的延后挂载时机，避开切换模式时旧容器的销毁时序
            QTimer.singleShot(0, lambda: self._setupGalleryContainer(tab, container))
        else:
            scroll_area.takeWidget()
            scroll_area.setWidget(container)
            container.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
            scroll_area.setCursor(Qt.CursorShape.ArrowCursor)
            container.setCursor(Qt.CursorShape.ArrowCursor)
        # 统一安装滚轮缩放过滤器：原先压缩包图库漏装，导致其 Ctrl+滚轮缩放失效
        scroll_area.viewport().installEventFilter(self)
        self._filter_tab = tab
        self._gallery_scrollbar = scroll_area.verticalScrollBar()
        self._gallery_scrollbar.valueChanged.connect(self._onGalleryScroll)
        QTimer.singleShot(0, self._updateGallery)
        tab.text_edit.hide()
        tab.image_scroll.show()

    def _updateLayoutHeights(self, sizes):
        """按尺寸重算各图高度与累计顶部偏移，结果存入成员变量"""
        self._gallery_image_heights = []
        for size in sizes:
            self._gallery_image_heights.append(self._calcHeight(size))
        self._gallery_label_tops = []
        cum_y = 0
        for h in self._gallery_image_heights:
            self._gallery_label_tops.append(cum_y)
            cum_y += h
        self._gallery_total_height = cum_y

    def _setupGalleryContainer(self, tab, container):
        scroll_area = tab.image_scroll
        scroll_area.takeWidget()
        scroll_area.setWidget(container)
        container.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)

    def eventFilter(self, obj, event):
        if event.type() == event.Type.Wheel:
            modifiers = event.modifiers()
            if modifiers & Qt.KeyboardModifier.ControlModifier:
                delta = event.angleDelta().y()
                if delta > 0:
                    self._zoom_factor += 0.1
                elif delta < 0:
                    self._zoom_factor -= 0.1
                self._zoom_factor = max(0.1, min(10.0, self._zoom_factor))
                tab = self._filter_tab
                if tab:
                    self._refreshGallery(tab)
                    w = tab.window()
                    if hasattr(w, 'statusBar'):
                        w.statusBar().showMessage(tr("当前缩放") + f" {int(self._zoom_factor * 100)}%", 1500)
                event.accept()
                return True
        return False

    def _refreshGallery(self, tab):
        """缩放等变化后重算高度并刷新布局；文件夹模式重新探测目录，压缩包用缓存尺寸"""
        if not self._gallery_view_enabled:
            return
        if self._archive_gallery:
            sizes = self._archive_image_sizes
        else:
            file_path = tab.file_path
            if not file_path or not os.path.exists(file_path):
                return
            folder = os.path.dirname(file_path)
            if not folder:
                return
            image_files = self._getFolderImages(folder)
            if not image_files:
                return
            sizes = []
            for img_path in image_files:
                reader = QImageReader(img_path)
                size = reader.size()
                sizes.append(size if size.isValid() else QSize(800, 600))
        for idx in list(self._gallery_loaded):
            self._unloadGallery(idx)
        self._gallery_current_center = -1
        self._updateLayoutHeights(sizes)
        if self._gallery_layout:
            for i in range(self._gallery_layout.count()):
                widget = self._gallery_layout.itemAt(i).widget()
                if widget and i < len(self._gallery_image_heights):
                    widget.setMinimumHeight(self._gallery_image_heights[i])
        if self._gallery_container:
            self._gallery_container.setMinimumHeight(self._gallery_total_height)
        self._updateGallery()

    def _exitGalleryView(self, tab):
        self._gallery_view_enabled = False
        self._archive_gallery = False
        if self._gallery_scrollbar:
            try:
                self._gallery_scrollbar.valueChanged.disconnect(self._onGalleryScroll)
            except (TypeError, RuntimeError):
                logger.exception("画廊滚动条信号断开失败")
            self._gallery_scrollbar = None
        self._gallery_items = []
        self._gallery_item_count = 0
        self._gallery_loaded.clear()
        self._gallery_current_center = -1
        self._gallery_image_heights.clear()
        self._gallery_label_tops.clear()
        self._gallery_total_height = 0
        self._gallery_scroll_value = 0
        if self._gallery_layout:
            while self._gallery_layout.count() > 0:
                item = self._gallery_layout.takeAt(0)
                if item and item.widget():
                    item.widget().deleteLater()
        if self._gallery_container:
            scroll_area = tab.image_scroll
            scroll_area.takeWidget()
            scroll_area.setCursor(Qt.CursorShape.ArrowCursor)
            self._gallery_container.deleteLater()
            self._gallery_container = None
            self._gallery_layout = None
        self._archive_image_cache = {}
        self._archive_image_sizes = []
        self._archive_path = ""

    def _calcHeight(self, img_size):
        """计算图片在画廊中的实际显示高度：与 _loadGallery 一致只缩小不放大。
        原先按占满行宽推算占位高度，而窄图实际按原尺寸显示，
        多出的高度就成了图片上下（或左右）的空白"""
        if img_size.width() <= 0:
            return 100
        base_width = self._gallery_base_width
        display_width = base_width * self._zoom_factor
        if img_size.width() > display_width:
            return max(1, int(img_size.height() * display_width / img_size.width()))
        return img_size.height()

    def _loadGallery(self, idx):
        try:
            label = self._gallery_layout.itemAt(idx).widget()
            if not label:
                return
            item = self._gallery_items[idx]
            if self._archive_gallery:
                img_data = self._archive_image_cache.get(idx)
                if img_data is None:
                    img_data = readArchive(self._archive_path, item)
                    if img_data is None:
                        return
                    self._archive_image_cache[idx] = img_data
                image = QImage.fromData(img_data)
            elif isinstance(item, str):
                image = QImage(item)
            else:
                image = QImage.fromData(item[1])
            if image.isNull():
                return
            pixmap = QPixmap.fromImage(image)
            base_width = self._gallery_base_width
            width = int(base_width * self._zoom_factor)
            if pixmap.width() > width:
                scaled = pixmap.scaled(
                    width,
                    int(pixmap.height() * width / pixmap.width()),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation
                )
            else:
                scaled = pixmap
            label.setPixmap(scaled)
            self._gallery_loaded.add(idx)
        except Exception:
            logger.exception(f"懒加载图片失败 index={idx}")

    def _unloadGallery(self, idx):
        try:
            label = self._gallery_layout.itemAt(idx).widget()
            if label:
                label.clear()
            self._gallery_loaded.discard(idx)
        except Exception:
            logger.exception(f"卸载图片失败 index={idx}")

    def _updateGallery(self):
        if not self._gallery_view_enabled or self._gallery_item_count == 0:
            return
        scrollbar = self._gallery_scrollbar
        if not scrollbar:
            return
        scroll_value = scrollbar.value()
        viewport_height = scrollbar.parent().height() if scrollbar.parent() else 600
        center_y = scroll_value + viewport_height // 2
        tops = self._gallery_label_tops
        lo, hi = 0, len(tops)
        while lo < hi:
            mid = (lo + hi) // 2
            if tops[mid] <= center_y:
                lo = mid + 1
            else:
                hi = mid
        center_idx = max(0, lo - 1)
        if center_idx == self._gallery_current_center and self._gallery_loaded:
            return
        self._gallery_current_center = center_idx
        window_start = max(0, center_idx - self._gallery_window_size)
        window_end = min(self._gallery_item_count - 1, center_idx + self._gallery_window_size)
        for idx in list(self._gallery_loaded):
            if idx < window_start or idx > window_end:
                self._unloadGallery(idx)
                if self._archive_gallery:
                    self._archive_image_cache.pop(idx, None)
        for idx in range(window_start, window_end + 1):
            if idx not in self._gallery_loaded:
                self._loadGallery(idx)

    def _onGalleryScroll(self, value):
        self._gallery_scroll_value = value
        self._updateGallery()

    def _getFolderImages(self, folder):
        try:
            image_files = []
            for f in os.listdir(folder):
                fpath = os.path.join(folder, f)
                if os.path.isfile(fpath) and fileType(fpath, "IMAGE"):
                    image_files.append(fpath)
            return sorted(image_files, key=lambda x: sortKey(x))
        except Exception:
            logger.exception("获取文件夹图片失败")
            return []

    def close(self, tab):
        if self._filter_tab:
            tab.image_scroll.viewport().removeEventFilter(self)
            self._filter_tab = None
        if self._gallery_view_enabled:
            self._exitGalleryView(tab)
        self.archive_type = None
        self.zip_image_paths = []
        self.tar_image_paths = []
        self.archive_current_image = None
        self.is_viewing_archive_image = False

    def activate(self, tab):
        pass

    def deactivate(self, tab):
        pass


# 查看模式声明表：新增模式在此追加一行即可，无需任何显式注册。
# ext_keys 为适用的 EXTENSION 分组，content 表示打开时需预读文本内容
_MODE_SPECS = [
    ModeSpec("文本", TextMode, (), True),
    ModeSpec("Markdown", MarkdownMode, ("Markdown",), True),
    ModeSpec("十六进制", HexMode, ("EXECUTE", "DISK"), False),
    ModeSpec("图像", ImageMode, ("IMAGE",), False),
    ModeSpec("图库", GalleryMode, ("ZIP", "TAR", "ARCHIVE", "IMAGE"), False),
]

# 由声明表派生：模式常量（处理器类名去 Mode 后缀即常量名，如 TextMode → TEXT）、
# 模式清单 ALL、处理器注册表 _HANDLERS、扩展名映射 EXT_KEYS 与声明索引 _SPECS
for _spec in _MODE_SPECS:
    setattr(ViewMode, _spec.handler.__name__.removesuffix("Mode").upper(), _spec.name)
ViewMode.ALL = [_spec.name for _spec in _MODE_SPECS]
ViewMode._HANDLERS = {_spec.name: _spec.handler for _spec in _MODE_SPECS}
ViewMode.EXT_KEYS = {_spec.name: _spec.ext_keys for _spec in _MODE_SPECS if _spec.ext_keys}
ViewMode._SPECS = {_spec.name: _spec for _spec in _MODE_SPECS}


def _listZipEntries(file_path) -> list:
    """列出 zip 文件内部条目"""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            items = []
            for info in zf.infolist():
                items.append({
                    "name": info.filename,
                    "is_dir": info.is_dir(),
                    "size": info.file_size,
                })
            return items
    except Exception:
        logger.exception("读取 ZIP 文件失败")
        return None


def _listTarEntries(file_path) -> list:
    """列出 tar 文件内部条目"""
    try:
        with tarfile.open(file_path, 'r:*') as tf:
            items = []
            for member in tf.getmembers():
                items.append({
                    "name": member.name,
                    "is_dir": member.isdir(),
                    "size": member.size,
                })
            return items
    except Exception:
        logger.exception("读取 TAR 文件失败")
        return None


def listArchive(file_path: str) -> list:
    """列出压缩包内部的文件和文件夹"""
    file_path_obj = Path(file_path)
    if not file_path_obj.exists():
        return None
    if fileType(file_path, "ZIP"):
        return _listZipEntries(file_path_obj)
    elif fileType(file_path, "TAR"):
        return _listTarEntries(file_path_obj)
    return None


def readArchive(file_path: str, member_name: str) -> bytes:
    """读取压缩包内指定文件的内容"""
    file_path_obj = Path(file_path)
    if not file_path_obj.exists():
        return None
    try:
        if fileType(file_path, "ZIP"):
            with zipfile.ZipFile(file_path_obj, "r") as zf:
                return zf.read(member_name)
        elif fileType(file_path, "TAR"):
            with tarfile.open(file_path_obj, 'r:*') as tf:
                member = tf.getmember(member_name)
                if member.isfile():
                    f = tf.extractfile(member)
                    return f.read()
    except Exception:
        logger.exception("读取压缩包内文件失败")
    return None


def listArchiveImages(file_path: str) -> list:
    """列出压缩包中的所有图片路径（按文件名自然排序）"""
    try:
        if fileType(file_path, "ZIP"):
            image_paths = []
            with zipfile.ZipFile(file_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename
                    if fileType(name, "IMAGE"):
                        image_paths.append(name)
            return sorted(image_paths, key=sortKey)
        elif fileType(file_path, "TAR"):
            image_paths = []
            with tarfile.open(file_path, 'r:*') as tf:
                for member in tf.getmembers():
                    if member.isfile() and fileType(member.name, "IMAGE"):
                        image_paths.append(member.name)
            return sorted(image_paths, key=sortKey)
    except Exception:
        logger.exception("列出压缩包图片失败")
    return []



def readFile(file_path: str, encoding: str = None):
    """读取整个文件，自动检测编码
    Args:
        file_path: 文件路径
        encoding: 指定编码（不为 None 时跳过自动检测）

    Returns:
            形式为 [str, str]
            content: 文件内容
            encoding: 实际使用的编码
    """
    try:
        _path = Path(file_path)
        if encoding:
            encodings_to_try = [encoding]
        else:
            encodings_to_try = list(ENCODING_MAP.values())
        for enc in encodings_to_try:
            try:
                with open(_path, "r", encoding=enc, newline="") as f:
                    content = f.read()
                return content, enc
            except (UnicodeDecodeError, UnicodeError):
                if encoding:
                    with open(_path, "r", encoding=encoding, errors="replace", newline="") as f:
                        return f.read(), encoding
                continue
        with open(_path, "r", encoding="utf-8", errors="replace", newline="") as f:
            return f.read(), "utf-8"
    except Exception:
        logger.exception("读取文件失败")
        return "", ""


def _base64ToImage(b64_data, mime_type):
    try:
        data = base64.b64decode(b64_data)
        byte_array = QByteArray(data)
        image = QImage()
        if image.loadFromData(byte_array):
            return image
        format_str = mime_type.replace('image/', '').upper()
        if format_str == 'SVG+XML':
            format_str = 'SVG'
        if format_str and image.loadFromData(byte_array, format_str):
            return image
        logger.warning(f"QImage 加载失败，mime_type: {mime_type}, data_len: {len(data)}")
        return QImage()
    except Exception:
        logger.exception("图片转换失败")
        return QImage()


def addImageResource(doc, html):
    """处理HTML中的base64图片，添加为QTextDocument资源，返回替换后的HTML"""
    max_pixels = 2000
    max_b64_len = 16 * 1024 * 1024
    qt_resource_type = getattr(QTextDocument.ResourceType, 'ImageResource', 3)
    img_pattern = r'<img\s+([^>]*?)>'
    result = []
    last_end = 0

    for m in re.finditer(img_pattern, html):
        result.append(html[last_end:m.start()])
        attrs = m.group(1)

        src_match = re.search(r'src\s*=\s*(["\'])(data:image/[^;]+;base64,[^"\'>]+)\1', attrs)
        if not src_match:
            result.append(m.group(0))
            last_end = m.end()
            continue

        src = src_match.group(2)
        mime_match = re.match(r'data:(image/[^;]+);base64,', src)
        mime_type = mime_match.group(1) if mime_match else 'image/png'
        b64_data = src.split(',')[1]

        if len(b64_data) > max_b64_len:
            logger.warning(f"跳过超大base64图片({len(b64_data)} bytes)")
            result.append(m.group(0))
            last_end = m.end()
            continue

        resource_name = f"image:{hashlib.md5(src.encode()).hexdigest()}"

        if doc.resource(qt_resource_type, resource_name):
            new_attrs = re.sub(r'src\s*=\s*(["\'])[^"\']+\1', '', attrs).strip()
            result.append(f'<img src="{resource_name}"' + (f' {new_attrs}' if new_attrs else ''))
            last_end = m.end()
            continue

        try:
            image = _base64ToImage(b64_data, mime_type)
            if image.isNull():
                result.append(m.group(0))
                last_end = m.end()
                continue
            if image.width() > max_pixels or image.height() > max_pixels:
                image = image.scaled(
                    max_pixels, max_pixels,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation
                )
            doc.addResource(qt_resource_type, resource_name, QPixmap.fromImage(image))
        except Exception:
            result.append(m.group(0))
            last_end = m.end()
            continue

        new_attrs = re.sub(r'src\s*=\s*(["\'])[^"\']+\1', '', attrs).strip()
        result.append(f'<img src="{resource_name}"' + (f' {new_attrs}' if new_attrs else ''))
        last_end = m.end()

    result.append(html[last_end:])
    return ''.join(result)
