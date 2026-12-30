"""跨平台适配模块，谨慎导入本地模块"""
import os
import re
import sys
import time
import shutil
import subprocess
from pathlib import Path
from functools import lru_cache
from datetime import datetime

from PySide6.QtWidgets import QApplication, QFileIconProvider
from PySide6.QtCore import QFileInfo, QUrl, QTimer, QObject, Signal
from PySide6.QtGui import QPixmap, QImage, QIcon

from src.api import APP_NAME, app_path, logger, icon_dir, Interpret, tr, urlToPath, runAsync

# 系统目录保护名单：符号链接管理禁止操作这些目录下的路径，GUI 与提权子进程共用，Windows 用环境变量适配非标准安装，Linux/macOS 用固定标准路径。
SYSTEM_DIRS = set()

def isSystemPath(path: str) -> bool:
    """判断路径是否落在受保护的系统目录内（先展开环境变量并转为绝对路径）。"""
    normalized = os.path.normpath(os.path.abspath(os.path.expandvars(path)))
    if sys.platform == "win32":
        normalized = normalized.lower()
    for protected in SYSTEM_DIRS:
        if normalized == protected or normalized.startswith(protected + os.sep):
            return True
    return False


if sys.platform == "win32":
    # 除插件外，只在这个代码块中使用 ctypes 和 winreg
    import base64
    import winreg
    from ctypes import windll, WINFUNCTYPE, Structure, c_byte, c_int, c_int32, c_uint, c_uint16, c_uint32, c_size_t, c_void_p, c_wchar, c_wchar_p, c_ulong, byref, cast, POINTER, sizeof, HRESULT, memset, string_at

    def winProto(dll, name, resultType, *argTypes):
        """从 DLL 创建独立的带类型函数原型，不修改 windll 上全进程共享的函数对象。

        windll 会缓存函数对象，给 windll.xxx.Func 设置 argtypes/restype 会影响所有调用点；
        此前曾因为两处用了不同的 GUID 类型而在运行时抛 ArgumentError。
        这里返回独立的原型对象，同一符号按不同用途声明多个原型也互不影响。
        所有需要显式声明原型的 Win32/COM 函数都应通过本函数获取。
        """
        return WINFUNCTYPE(resultType, *argTypes)((name, dll))

    # 运行方式/终端/控制台   每项为 (执行命令的启动器, 开终端的启动器, 创建标志)，两者只差窗口是否随命令关闭
    # 不适合 "Windows Terminal": "wt"，已移除；写全 .exe，避免 Popen 和 ShellExecuteW 按各自规则解析
    Terminal = {
        "cmd": (["cmd.exe", "/c"], ["cmd.exe", "/k"], subprocess.CREATE_NEW_CONSOLE),
        "PowerShell": (["powershell.exe", "-EncodedCommand"], ["powershell.exe", "-NoExit"], subprocess.CREATE_NEW_CONSOLE),
    }

    # CommandLineToArgvW 需要显式声明返回类型，否则 ctypes 默认按 32 位 int 处理，64 位下指针会被截断，后续 LocalFree 会失败
    _commandLineToArgvW = winProto(
        windll.shell32, "CommandLineToArgvW", POINTER(c_wchar_p), c_wchar_p, POINTER(c_int))
    # LocalFree 返回 HLOCAL，同样显式声明，避免 64 位下按 32 位处理
    _localFree = winProto(windll.kernel32, "LocalFree", c_void_p, c_void_p)

    def splitArgs(args):
        """按 Windows 自身的命令行规则把参数字符串拆成独立参数。

        整串 args 不能当作单个列表元素交给 Popen：list2cmdline 会给它整体加引号，
        目标程序只会收到一个参数，与 ShellExecuteW 的 lpParameters（由目标按空格拆分）语义不一致，
        换个运行方式就换了参数含义。故复用系统解析器，使两种运行方式拆分结果相同。
        argv[0] 的引号处理规则与其余参数不同，故加占位前缀后从下标 1 取起。

        已知限制，均为所选 shell 的固有行为，刻意不做处理（要绕开 per-shell 的引号逻辑，
        一旦写错只会静默传错参数）。以下两条仅限 cmd：PowerShell 分支的参数拼成子进程命令行后
        经 -EncodedCommand 交出去（见 buildTerminal），不经过 PowerShell 自己的解析，故不受影响。
        1. cmd 仍会解释**无空格 token** 中的元字符，ShellExecuteW 不会。
           例如把 URL 查询串 ?a=1&b=2 当参数传给 cmd，会在 & 处截断并试着执行后半段；
           以 ^ 开头的正则参数会被吃掉 ^。含空格的 token 由引号保护，不受影响。
        2. cmd 的 %VAR% 即使加了引号也会被展开，无法避免。
        需要与 ShellExecuteW 完全一致时，把该工具的运行方式设为 None。"""
        if not args or not args.strip():
            return []
        count = c_int()
        argv = _commandLineToArgvW("o " + args, byref(count))
        if not argv:
            # 解析失败（如引号未闭合）时退回单参数，宁可参数错也不要不启动
            logger.warning(f"参数解析失败，按单个参数处理: {args}")
            return [args]
        try:
            return [argv[i] for i in range(1, count.value)]
        finally:
            _localFree(cast(argv, c_void_p))

    def psLiteral(text):
        """包成 PowerShell 单引号字面量（内部单引号翻倍转义）。单引号内不展开变量、不解释元字符"""
        return "'" + text.replace("'", "''") + "'"

    def buildTerminal(mode, argv, workdir=None):
        """把参数列表按运行方式拼成 (启动器, 参数串, 创建标志)，argv 已由 splitArgs 拆好。
        与 runTerminal 共用，提权分支没法复用它（提权只能走 ShellExecuteW）。
        两种 shell 都不能直接吃「前缀 + 参数列表」，故各自再包装一层，写法见下方注释。
        workdir 非空时显式指定工作目录，原因见 openFile 的提权分支。
        cmd /c 与 PowerShell 的 -Wait 都会等到程序结束（窗口与程序同生共死）
        """
        # 运行方式失效时（None，或配置里留着已从表里删掉的 shell）回落到 cmd
        prefix, _, flags = Terminal.get(mode, Terminal["cmd"])
        if mode == "PowerShell":
            # 不用 & 而用 Start-Process：& 对 GUI 子系统程序不等待（实测 1.3s 就返回），窗口会先于程序消失，
            # 日志就看不到了；-Wait 才与 cmd /c 一致，-NoNewWindow 让程序留在当前控制台而不是另开窗口
            parts = ["-FilePath", psLiteral(argv[0])]
            if argv[1:]:
                # -ArgumentList 只接字符串数组，元素按空格拼接且不补引号，含空格的参数会被拆开，
                # 故整条子进程命令行自己拼好（与 cmd、无终端两种方式同源，语义一致）
                parts += ["-ArgumentList", psLiteral(subprocess.list2cmdline(argv[1:]))]
            if workdir:
                parts += ["-WorkingDirectory", psLiteral(workdir)]
            code = "Start-Process " + " ".join(parts) + " -NoNewWindow -Wait"
            # 走 -EncodedCommand（UTF-16LE 的 Base64）而不是 -Command：powershell.exe 会先按自己的
            # 规则解析一次命令行，且不还原 \" ，上面的命令行里一旦出现 " 就会截断整串
            # （实测报「字符串缺少终止符」）；Base64 不含引号与空格，可以把代码原样送达 PowerShell。
            params = subprocess.list2cmdline(prefix[1:] + [base64.b64encode(code.encode("utf-16-le")).decode()])
        else:
            # cmd 在引号数达到 4 个时走「剥掉首尾引号」规则，含空格的程序路径会被截断在第一个空格处，
            # 故给整条命令再包一层引号，cmd 剥掉外层后内层结构保持完整；
            # 外层引号由手拼，所以 list2cmdline 的结果与 workdir 都必须放在引号内部
            inner = subprocess.list2cmdline(argv)
            if workdir:
                # Windows 路径不含 " ，cd 的路径包引号即可防空格与元字符，不会破坏外层引号配对
                inner = f'cd /d "{workdir}" && {inner}'
            params = " ".join(prefix[1:]) + f' "{inner}"'
        return prefix[0], params, flags

    def runTerminal(mode, cmd, workdir, args=""):
        """按运行方式启动命令。mode 为 None 表示无控制台，否则为 Terminal 字典键。
        结束即关窗口的行为由 Terminal 前缀（cmd 的 /c）与 buildTerminal 拼出的命令（PowerShell 的 -Wait）共同决定，
        交互式滞留终端由 openTerminal 承担。
        args 经 splitArgs 拆分，但元字符与环境变量仍由所选 shell 解释，限制见 splitArgs。
        需要提权时不要用这里，见 openFile 的提权分支。
        """
        argv = cmd + splitArgs(args)
        if not mode:
            return subprocess.Popen(argv, cwd=workdir or None, creationflags=subprocess.CREATE_NO_WINDOW)
        launcher, params, flags = buildTerminal(mode, argv)
        # 必须传字符串而非列表，列表会再走一次 list2cmdline 把手拼的引号转义成 \" ，cmd 不认
        return subprocess.Popen(f"{launcher} {params}", cwd=workdir or None, creationflags=flags)

    def openTerminal(path, mode=None):
        """在目标目录打开所选的交互式终端，窗口不随命令结束而关闭
        mode 为运行方式，None 或不认识的取值都回落到 cmd。两种 shell 都以进程工作目录为启动目录，
        故目录交给 cwd，命令里不再切换；不传创建标志：O 自身有控制台时复用，没有时系统会为新控制台程序自动分配
        启动失败直接抛出，由 exceptionHook 兜底"""
        path = os.path.abspath(os.path.expandvars(path))
        if os.path.isfile(path):
            path = os.path.dirname(path)
        _, shell_argv, _ = Terminal.get(mode, Terminal["cmd"])
        subprocess.Popen(shell_argv, cwd=path)

    # 命令提示符特殊处理，CLSID 统一使用 shell::: 的形式，更规范，兼容性好。已确认 ::{...} 格式有小部分不兼容
    SYSTEM_ACT = {
        "命令提示符": "Terminal",
        "回收站": "shell:::{645FF040-5081-101B-9F08-00AA002F954E}",
        "此电脑": "shell:::{20D04FE0-3AEA-1069-A2D8-08002B30309D}",
        "库": "shell:::{031E4825-7B94-4dc3-B131-E946B44C8DD5}",
        "所有任务": "shell:::{ED7BA470-8E54-465E-825C-99712043E01C}",
        "网络": "shell:::{F02C1A0D-BE21-4350-88B0-7367FC96EF3C}",
        "网络连接": "shell:::{7007ACC7-3202-11D1-AAD2-00805FC1270E}",
        "网络和共享中心": "shell:::{8E908FC9-BECC-40f6-915B-F4CA0E70D03D}",
        "所有控制面板项": "shell:::{21EC2020-3AEA-1069-A2DD-08002B30309D}",
        "设备和打印机": "shell:::{A8A91A66-3A7D-4424-8D24-04E180695C7A}",
        "Windows 工具": "shell:::{D20EA4E1-3957-11d2-A40B-0C5020524153}",
        "文件历史记录": "shell:::{F6B6E965-E9B2-444B-9286-10C9152EDBC5}",
        "添加网络位置": "shell:::{D4480A50-BA28-11d1-8E75-00C04FA31A86}",
        "屏幕设置": "ms-settings:display",
        }

    for name in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)",
                 "CommonProgramFiles", "CommonProgramFiles(x86)", "ProgramData"):
        value = os.environ.get(name)
        if value:
            SYSTEM_DIRS.add(os.path.normpath(value).lower())

    def openFile(path: str, cwd=None, args=None, mode=None, operation="open"):
        """打开文件或文件夹，不检查文件存在性。
        mode 为终端时：文件夹在自身目录打开所选的终端（忽略 cwd），文件在所在文件夹执行该文件；
        operation 为 runas 且指定 mode 时，提权启动终端执行，见下方注释；
        其余情况用 ShellExecuteW，失败时弹 Windows 原生错误框提示，不抛异常。
        os.startfile(path) 不支持参数，所以使用 windll。"""
        path = os.path.expandvars(path)
        if mode:
            if os.path.isdir(path):
                openTerminal(path, mode)
                return
            # 未配置工作目录时用文件所在目录；再展开一次环境变量，因为直接调用本函数的路径不经过 main.py
            workdir = os.path.expandvars(cwd or os.path.dirname(path))
            if operation != "runas":
                runTerminal(mode, [path], workdir, args)
                return
            # 提权只能走 ShellExecuteW（CreateProcess 无提权能力），且提权对象必须是启动器本身，否则只有程序没有终端。
            # 提权进程由 AppInfo 服务创建，实测 cmd 与 PowerShell 都无视 lpDirectory（一律落在 System32），
            # 所以 workdir 必须由 buildTerminal 在命令里显式指定（cmd 的 cd /d、PowerShell 的 -WorkingDirectory），
            # lpDirectory 只作兜底。
            launcher, params, _ = buildTerminal(mode, [path] + splitArgs(args), workdir)
            result = windll.shell32.ShellExecuteW(None, "runas", launcher, params, workdir or None, 1)
        else:
            # lpDirectory 传 None 时使用调用方当前目录（MSDN 明文定义），空字符串行为未定义，故空值统一转 None
            result = windll.shell32.ShellExecuteW(None, operation, path, args, cwd or None, 1)
        if result <= 32:
            # UAC 提权被用户取消时返回 5（SE_ERR_ACCESSDENIED），静默处理
            if operation == "runas" and result == 5:
                return
            if result == 2:
                text = "Windows " + tr("找不到文件，请确认名称是否正确，然后重试")
            elif result == 3:
                text = "Windows " + tr("找不到路径，请确认路径是否正确，然后重试")
            elif result == 5:
                text = tr("拒绝访问")
            else:
                text = tr("打开文件失败") + " (" + str(result) + ")"
            # 0x40010 = MB_OK | MB_ICONERROR | MB_TOPMOST，标题用路径，与资源管理器"找不到文件"框一致
            windll.user32.MessageBoxW(None, text + "\n\n" + path, path, 0x40010)
            logger.error(f"打开文件失败: {path}, 错误码 {result}")

    class GUID(Structure):
        """Windows 的 GUID，与 uuid.UUID.bytes_le 的内存布局一致；本模块唯一的 GUID 类型"""
        _fields_ = [
            ("Data1", c_uint32),
            ("Data2", c_uint16),
            ("Data3", c_uint16),
            ("Data4", c_byte * 8),
        ]

        @classmethod
        def fromText(cls, text):
            """按文本构造 GUID"""
            import uuid
            return cls.from_buffer_copy(uuid.UUID(text).bytes_le)

    CLSID_SHELL_WINDOWS = GUID.fromText("9BA05972-F6A8-11CF-A442-00A0C90A8F39")
    IID_SHELL_WINDOWS = GUID.fromText("85CB6900-4D95-11CF-960C-0080C7F4EE85")
    IID_WEB_BROWSER2 = GUID.fromText("D30C1661-CDAF-11D0-8A3E-00C04FC9E26E")
    IID_IDISPATCH = GUID.fromText("00020400-0000-0000-C000-000000000046")
    # GetIDsOfNames 与 Invoke 的 riid 参数保留未用，传全零的 IID_NULL
    IID_NULL = GUID.fromText("00000000-0000-0000-0000-000000000000")
    # 从资源管理器窗口的 IServiceProvider 取当前 ShellBrowser，用于匹配活动标签页
    SID_STOP_LEVEL_BROWSER = GUID.fromText("4C96BE40-915C-11CF-99D3-00AA004AE837")
    IID_ISHELL_BROWSER = GUID.fromText("000214E2-0000-0000-C000-000000000046")

    # COM 函数原型统一在这里声明；用 winProto 生成独立原型，不修改 windll 上被全进程共享的函数对象
    _coInitialize = winProto(windll.ole32, "CoInitialize", c_int, c_void_p)
    _coInitializeEx = winProto(windll.ole32, "CoInitializeEx", HRESULT, c_void_p, c_uint32)
    _coUninitialize = winProto(windll.ole32, "CoUninitialize", None)
    _coCreateInstance = winProto(
        windll.ole32, "CoCreateInstance", HRESULT,
        POINTER(GUID), c_void_p, c_uint32, POINTER(GUID), POINTER(c_void_p))
    _shCreateItem = winProto(
        windll.shell32, "SHCreateItemFromParsingName", HRESULT,
        c_wchar_p, c_void_p, POINTER(GUID), POINTER(c_void_p))
    _getClipboardSequence = winProto(
        windll.user32, "GetClipboardSequenceNumber", c_uint32)
    _iunknownQueryService = winProto(
        windll.shlwapi, "IUnknown_QueryService", c_int,
        c_void_p, POINTER(GUID), POINTER(GUID), POINTER(c_void_p))
    _findWindowEx = winProto(
        windll.user32, "FindWindowExW", c_void_p, c_void_p, c_void_p, c_wchar_p, c_wchar_p)
    _enumChildProc = WINFUNCTYPE(c_int, c_void_p, c_void_p)
    _enumChildWindows = winProto(
        windll.user32, "EnumChildWindows", c_int, c_void_p, _enumChildProc, c_void_p)
    _selectedPoll = None
    _selectedBusy = False
    _selectedReader = None
    _folderReaders = set()
    EXPLORER_TIMEOUT_MS = 3000

    # vtable 槽位。COM 接口的方法在 MIDL 里按字母序排列，不能靠接口文档的列出顺序推算。
    # 写错不会报错，只会调到隔壁方法 —— 轻则莫名失败，重则触发副作用（例如误调 IShellBrowser
    # 的菜单/导航方法会让资源管理器真的打开窗口）甚至访问冲突崩溃。故这里只保留取值明确、
    # 且在真实环境验证过的槽位，其余一律改用带文档的 dispinterface（见 explorerFolder）。
    # 下面是 IUnknown / IDispatch 的标准固定槽位，由 COM 规范规定，不随 Windows 版本变动。
    VT_UNKNOWN_QUERY_INTERFACE = 0
    VT_UNKNOWN_RELEASE = 2
    VT_DISPATCH_GET_IDS_OF_NAMES = 5
    VT_DISPATCH_INVOKE = 6
    VT_SHELL_WINDOWS_COUNT = 7             # IShellWindows::get_Count
    VT_SHELL_WINDOWS_ITEM = 8              # IShellWindows::Item

    # IWebBrowser2 的槽位一律不要猜，全部走名字（见 dispatchValue）。
    LOCALE_USER_DEFAULT = 0x400
    DISPATCH_METHOD = 0x1
    DISPATCH_PROPERTYGET = 0x2
    VT_I4 = 3
    VT_BSTR = 8
    VT_DISPATCH = 9
    VT_UNKNOWN = 13
    VT_I8 = 20
    # IShellBrowser 继承 IOleWindow；IUnknown 三个槽位之后是 GetWindow / ContextSensitiveHelp。
    # 这是 IOleWindow 的固定槽位 3，不是按 Windows 版本推算的 IShellBrowser 扩展槽位。
    VT_OLE_WINDOW_GET_WINDOW = 3

    # 资源管理器的窗口类名，用于按窗口链判断「这个句柄属不属于资源管理器」。CabinetWClass 是 Win7+ 主窗口，ExploreWClass 是更早的版本，ShellTabWindowClass 是 Win11 标签页 —— 标签页窗口的句柄与顶层框架不同，必须一并承认，否则上溯会中途断掉。
    EXPLORER_CLASSES = ("CabinetWClass", "ExploreWClass", "ShellTabWindowClass")

    # GetWindow 的取值，用于在上溯时补足 GetParent 查不到的归属关系（见 explorerRootWindow）
    GW_OWNER = 4


    class Variant(Structure):
        """COM 的 VARIANT，此处只用得上 VT_I4 (入参) 与 VT_BSTR / VT_I8 (出参)。

        必须是 16 字节：x64 下为 vt(2) + 3 个保留字(6) + 联合体(8)。曾误加一个 padding 字段
        凑成 24 字节，Item 会按错误偏移取索引，拿到野指针后解引用，表现为整个进程访问冲突
        崩溃且来不及写任何日志。
        """
        _fields_ = [
            ("vt", c_uint16),
            ("reserved1", c_uint16),
            ("reserved2", c_uint16),
            ("reserved3", c_uint16),
            ("value", c_void_p),
        ]

    # 布局写错时立刻抛异常并留下日志，否则很难排查
    if sizeof(Variant) != 16:   # pragma: no cover - 仅在 ctypes 布局被改坏时触发
        raise RuntimeError(f"Variant 布局错误，期望 16 字节，实际 {sizeof(Variant)} 字节")

    class DispParams(Structure):
        """COM 的 DISPPARAMS。取属性时四个字段全为空/零 —— 无参数、无命名参数。

        这里显式声明而不直接传空指针：结构体布局由 ctypes 计算，比手写字节数组可靠。
        """
        _fields_ = [
            ("args", c_void_p),
            ("names", c_void_p),
            ("argCount", c_uint32),
            ("nameCount", c_uint32),
        ]

    def comMethod(ptr, index, restype, *argtypes):
        """按 vtable 槽位取出方法并声明原型。指针一律用 c_void_p 承载，不做类型化封装。

        返回值一律用 c_int 而非 HRESULT 接收：ctypes 对 HRESULT 有特殊处理，非 0 会直接抛
        OSError，而这里多数调用属于「探测」性质，失败是预期内的分支，需要拿到错误码自行判断。
        """
        table = cast(cast(ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
        return cast(table[index], WINFUNCTYPE(c_int, c_void_p, *argtypes))

    def comRelease(ptr):
        """释放 COM 接口指针，ptr 为空时忽略"""
        if ptr:
            table = cast(cast(ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
            cast(table[VT_UNKNOWN_RELEASE], WINFUNCTYPE(c_ulong, c_void_p))(ptr)

    def comQueryInterface(ptr, iid):
        """QueryInterface，成功返回接口指针，失败返回 None"""
        out = c_void_p()
        result = comMethod(ptr, VT_UNKNOWN_QUERY_INTERFACE, c_int,
                           POINTER(GUID), POINTER(c_void_p))(
            ptr, byref(iid), byref(out))
        return out if result == 0 and out else None

    def dispatchInvoke(obj, name, flags, args=None):
        """经 IDispatch 按名字调用属性或方法，失败返回 None。

        flags 用 DISPATCH_PROPERTYGET / DISPATCH_METHOD；args 只支持整数参数
        （FolderItems.Item 需要一个整数索引）。返回的对象接口指针所有权转交给调用方，
        调用方必须 comRelease；BSTR 在复制成 Python 字符串后立即释放。
        """
        dispatch = comQueryInterface(obj, IID_IDISPATCH)
        if not dispatch:
            logger.warning(f"取 IDispatch 失败: {name}")
            return None
        try:
            # GetIDsOfNames 的第二个参数是 LPOLESTR*，即 wchar_t** —— 「字符串指针的数组」。
            # 直接传 wchar_t* 的地址会让服务端把字符串首字符当成指针解引用，触发访问违规。
            wide = c_wchar_p(name)
            names = (c_wchar_p * 1)(wide)
            dispid = c_int()
            if comMethod(dispatch, VT_DISPATCH_GET_IDS_OF_NAMES, c_int,
                         POINTER(GUID), POINTER(c_wchar_p), c_uint32, c_uint32,
                         POINTER(c_int))(
                    dispatch, byref(IID_NULL), cast(names, POINTER(c_wchar_p)),
                    1, LOCALE_USER_DEFAULT, byref(dispid)) != 0:
                logger.info(f"成员名未知: {name}")
                return None

            params = DispParams()
            argVariants = None
            if args:
                # DISPPARAMS 的参数按逆序存放；当前只有 FolderItems.Item 使用一个整数参数
                argVariants = (Variant * len(args))()
                for i, value in enumerate(args):
                    slot = len(args) - 1 - i
                    argVariants[slot].vt = VT_I4
                    argVariants[slot].value = int(value)
                params.args = cast(argVariants, c_void_p)
                params.argCount = len(args)

            result = Variant()
            if comMethod(dispatch, VT_DISPATCH_INVOKE, c_int, c_int, POINTER(GUID),
                         c_uint32, c_uint16, POINTER(DispParams), POINTER(Variant),
                         c_void_p, POINTER(c_uint16))(
                    dispatch, dispid, byref(IID_NULL), LOCALE_USER_DEFAULT,
                    flags, byref(params), byref(result),
                    None, None) != 0:
                logger.info(f"调用成员失败: {name}")
                return None

            if result.vt == VT_BSTR and result.value:
                try:
                    return cast(result.value, c_wchar_p).value
                finally:
                    windll.oleaut32.VariantClear(byref(result))
            if result.vt in (VT_DISPATCH, VT_UNKNOWN) and result.value:
                # 对象引用随返回值一起转交；这里不能清空 VARIANT，否则会把要返回的接口释放掉
                return c_void_p(result.value)
            if result.vt == VT_I8:
                # VT_I8 在 x64 下直接放在联合体里。HWND 就是这么取到的 ——
                # 实测值是干净的 0x209A6，而按槽位推算取回的是 42 位内存指针。
                return int(result.value or 0)
            if result.vt == VT_I4:
                return int(result.value or 0) & 0xFFFFFFFF
            return None
        finally:
            comRelease(dispatch)

    def dispatchValue(obj, name):
        """经 IDispatch 按「名字」取一个属性值，取不到返回 None。

        这是本模块访问 Shell COM 对象的基础方式。不再按 vtable 槽位取 —— 实测 IWebBrowser2
        的槽位 12 返回 S_OK 却是空值，按 _VtblGap 推算的 get_HWND(30) 更是取回了内存指针，
        说明槽位号无从推算。而 IWebBrowser2 是有文档的 dispinterface，按名字取值完全不依赖槽位，
        且 GetIDsOfNames / Invoke 的槽位由 COM 规范固定，不会随 Windows 版本漂移。

        每次调用都重新查一次 dispid（跨进程调用各几十微秒，相对于菜单操作可忽略），
        不做缓存，避免引入跨进程失效的状态。
        """
        return dispatchInvoke(obj, name, DISPATCH_PROPERTYGET)

    def windowClass(hwnd):
        """取窗口类名，失败返回空串"""
        buf = (c_wchar * 256)()
        windll.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def windowText(hwnd):
        """取窗口标题，失败返回空串"""
        buf = (c_wchar * 512)()
        windll.user32.GetWindowTextW(hwnd, buf, 512)
        return buf.value

    def activeTabName(root):
        """从资源管理器顶层窗口的标题里解析出当前活动标签的文件夹名，取不到返回空串。

        活动标签没有专门的 API，但窗口标题的首段就是它的文件夹名：
            'Temp - 文件资源管理器'                  -> Temp
            'Temp 和 1 个其他选项卡 - 文件资源管理器'  -> Temp
        非标签页的普通窗口也是这个形态，故这条规则对两种情况都成立。
        """
        title = windowText(root)
        if not title:
            return ""
        # 去掉 ' - 文件资源管理器' 后缀与 ' 和 N 个其他选项卡' 中段，剩下的首段即活动文件夹名
        head = re.split(r"\s+-\s+|\s+和\s+\d+\s+个其他选项卡", title)[0].strip()
        return head

    def explorerRootWindow(hwnd):
        """沿窗口链上溯，找到 hwnd 所属的资源管理器窗口；不属于则返回 None。

        上溯同时用 GetParent 与 GW_OWNER：顶层窗口的 GetParent 返回 0，而标签页窗口的
        归属关系记在 owner 上，只走 GetParent 会在标签页场景中途断掉。
        """
        current = hwnd
        for _ in range(30):
            if not current:
                return None
            if windowClass(current) in EXPLORER_CLASSES:
                return current
            parent = windll.user32.GetParent(current) or windll.user32.GetWindow(current, GW_OWNER)
            if not parent or parent == current:
                return None
            current = parent
        return None

    def findChildWindow(parent, className):
        """取 parent 下第一个指定类名的后代窗口，找不到返回 0。"""
        child = _findWindowEx(parent, 0, className, None)
        if child:
            return child
        found = 0

        def collect(hwnd, _):
            nonlocal found
            if windowClass(hwnd) == className:
                found = hwnd or 0
                return 0
            return 1

        _enumChildWindows(parent, _enumChildProc(collect), 0)
        return found

    def shellBrowserWindow(window):
        """取 ShellWindows 项的 IShellBrowser.GetWindow() 窗口句柄，失败返回 0。

        通过 IUnknown_QueryService 从 InternetExplorer 的 IDispatch 取 IShellBrowser，
        再调 IOleWindow::GetWindow。IShellBrowser 继承 IOleWindow，GetWindow 是 IOleWindow
        的固定槽位 3（IUnknown 三个槽位之后），不是按 Windows 版本推算的扩展槽位。
        """
        shell_browser = c_void_p()
        try:
            result = _iunknownQueryService(
                window, byref(SID_STOP_LEVEL_BROWSER), byref(IID_ISHELL_BROWSER),
                byref(shell_browser))
            if result != 0 or not shell_browser:
                return 0
            hwnd = c_void_p()
            result = comMethod(shell_browser, VT_OLE_WINDOW_GET_WINDOW, c_int,
                               POINTER(c_void_p))(shell_browser, byref(hwnd))
            return (hwnd.value or 0) if result == 0 else 0
        except Exception:
            logger.exception("获取资源管理器标签页句柄失败")
            return 0
        finally:
            comRelease(shell_browser)

    def visibleExplorerWindows():
        """枚举所有可见的顶层资源管理器窗口，返回句柄列表。

        用 Win32 枚举而不是 ShellWindows：ShellWindows 里的项并不都对应可见顶层窗口
        （Win11 标签页会额外产生若干不可见的「库」窗口，它们与可见窗口同 PID 且标题相同），
        只按集合顺序取会取到用户看不见的窗口的目录，故必须按可见性过滤。
        """
        found = []

        @WINFUNCTYPE(c_int, c_void_p, c_void_p)
        def collect(hwnd, _):
            if windll.user32.IsWindowVisible(hwnd) and windowClass(hwnd) in EXPLORER_CLASSES:
                found.append(hwnd)
            return 1

        windll.user32.EnumWindows(collect, None)
        return found

    def pickByRoot(candidates, root):
        """从属于 root 这个框架窗口的候选中挑出用户正看着的那一个，没有则返回 None。

        多标签页时 ShellWindows 为每个标签各给一项，但它们共用同一个顶层窗口句柄，
        按句柄匹配必然落到同一组里，直接取第一个就会永远返回第一个标签的目录，故必须再按名字区分：
        每个标签的 LocationName 是各自的文件夹名，而框架窗口的标题首段就是活动标签的文件夹名
        （见 activeTabName），两者对上即为当前标签。

        名字比较放宽为前缀包含而非相等：标题受 30 字符截断，长文件夹名会与 LocationName 不全等。
        """
        sameRoot = [c for c in candidates if c["root"] == root]
        if not sameRoot:
            return None
        if len(sameRoot) == 1:
            return sameRoot[0]

        active = activeTabName(root)
        if active:
            for candidate in sameRoot:
                name = candidate["name"]
                if name and (name == active or active.startswith(name) or name.startswith(active)):
                    return candidate
            # 名字对不上（标题被截断或本地化差异）时退回第一个，至少仍是这个框架下的目录
            logger.warning(
                f"同一窗口的 {len(sameRoot)} 个标签均未匹配到活动标签 {active!r}，取第一个")

        return sameRoot[0]

    def readExplorerFolder():
        """同步读取 Windows 文件资源管理器当前所在文件夹，取不到返回 None。

        走 IShellWindows -> Item -> IWebBrowser2 的 LocationURL，拿到形如
        file:///C:/Li/Temp 的 URL 再转成本地路径。全程经 IDispatch 按名字取值。

        不用 IShellBrowser::QueryActiveShellView + IFolderView2::GetFolder 那条更「正统」的链路：
        它要一串手算的 vtable 槽位，而这些槽位随 Windows 版本变动，且相邻槽位是 BrowseObject /
        SetMenuSB 等会真正操作资源管理器的方法，算错就静默产生副作用（表现为凭空多开出几个文件夹）。

        选窗口的顺序（本函数最要紧的部分，直接决定多窗口时取到哪个目录）：
          1. 前台窗口若属于资源管理器，用它 —— 用户刚操作过，意图最明确。
          2. 否则退化为可见资源管理器窗口，并按活动标签消歧（见 pickByRoot）。
        不采用「取第一个能拿到目录的窗口」那种碰运气策略：调用方是 O 的菜单，触发时前台往往是
        O 自己或调用它的程序，碰运气会在多窗口下静默取错目录。

        任何一步失败都返回 None 并记日志，不向上抛异常。Shell COM 必须在已初始化 COM 的
        后台线程中调用（见 folderInThread），不要在 Qt 主线程直接同步调用。
        """
        shell_windows = None
        try:
            shell_windows = c_void_p()
            result = _coCreateInstance(
                byref(CLSID_SHELL_WINDOWS), None, 0x17,   # 0x17 = CLSCTX_ALL
                byref(IID_SHELL_WINDOWS), byref(shell_windows))
            if result != 0 or not shell_windows:
                logger.warning(f"获取资源管理器目录失败，无法创建 ShellWindows: {result}")
                return None

            count = c_int()
            comMethod(shell_windows, VT_SHELL_WINDOWS_COUNT, c_int, POINTER(c_int))(
                shell_windows, byref(count))

            # 前台窗口上溯到资源管理器根窗口；不是资源管理器则为 None
            foregroundRoot = explorerRootWindow(windll.user32.GetForegroundWindow())
            item = comMethod(shell_windows, VT_SHELL_WINDOWS_ITEM, c_int,
                             POINTER(Variant), POINTER(c_void_p))

            # 收集集合里所有能取到目录的项及其 HWND，再按窗口优先级挑选。
            # 之所以先全收集而不是边遍历边返回：集合顺序与窗口的可见性/前后台无关，
            # 顺序返回等于碰运气。
            candidates = []
            for index in range(count.value):
                window = c_void_p()
                variant = Variant()
                variant.vt = VT_I4
                variant.value = index
                if item(shell_windows, byref(variant), byref(window)) != 0 or not window:
                    continue
                try:
                    browser = comQueryInterface(window, IID_WEB_BROWSER2)
                    if not browser:
                        continue
                    try:
                        url = dispatchValue(browser, "LocationURL")
                        if not url:
                            continue
                        # LocationURL 给出的是 file:///C:/Li/Temp 形式，中文与空格会按百分号编码，
                        # 交给 QUrl 解码比手写 unquote 可靠（它同时处理盘符与 UNC 两种形式）；
                        # 再用 urlToPath 统一成系统路径分隔符，避免和后续 os.path.join 拼出混合斜杠。
                        # 必须先确认是本地文件 URL：urlToPath 对非本地 URL 会回退到 url.path()，
                        # 空路径经 normpath 还会变成 "."，直接调用会把浏览器/虚拟 Shell 窗口当成目录。
                        parsed = QUrl(url)
                        if not parsed.isLocalFile():
                            continue
                        path = urlToPath(parsed)
                        if not path or not os.path.isabs(path):
                            continue
                        handle = dispatchValue(browser, "HWND")
                        # 该视图自身的窗口也要上溯：ShellWindows 给的多半是标签页/视图句柄，
                        # 与顶层框架句柄不同，不归一化就无法与前台窗口比对。
                        root = explorerRootWindow(handle) if handle else None
                        candidates.append({
                            "path": path,
                            # 供 pickByRoot 区分同框架下的标签：各标签共用句柄，只有目录名不同
                            "name": dispatchValue(browser, "LocationName") or "",
                            "handle": handle or 0,
                            "root": root or 0,
                            "visible": bool(root and windll.user32.IsWindowVisible(root)),
                        })
                    finally:
                        comRelease(browser)
                finally:
                    comRelease(window)

            if not candidates:
                logger.info("未能从任何资源管理器窗口取到当前目录")
                return None

            # 1. 前台资源管理器（按其根窗口匹配，兼容标签页）
            if foregroundRoot:
                picked = pickByRoot(candidates, foregroundRoot)
                if picked:
                    return picked["path"]
                # 根窗口对不上时退回直比句柄，兼容上溯列不出类名的少数情况
                for item_ in candidates:
                    if item_["handle"] == foregroundRoot:
                        return item_["path"]

            # 2. 退化：取第一个可见窗口的目录，同框架的多个标签仍需 pickByRoot 挑出活动标签
            for item_ in candidates:
                if item_["visible"]:
                    picked = pickByRoot(candidates, item_["root"]) if item_["root"] else item_
                    logger.info(f"前台不是资源管理器，改用可见资源管理器窗口的目录: {picked['path']}")
                    return picked["path"]

            # 3. 再退化：没有可见窗口（如仅剩桌面）时用第一个能拿到目录的
            logger.info(f"无可见资源管理器窗口，改用 {candidates[0]['path']}")
            return candidates[0]["path"]
        except Exception:
            logger.exception("获取资源管理器当前目录失败")
            return None
        finally:
            comRelease(shell_windows)

    def folderInThread():
        """在后台线程以 STA 初始化 COM 后读取资源管理器当前文件夹。"""
        hr = _coInitialize(None)
        if hr not in (0, 1):
            logger.warning(f"后台读取当前文件夹：线程 COM 初始化失败: 0x{hr & 0xffffffff:08X}")
            return None
        try:
            return readExplorerFolder()
        finally:
            _coUninitialize()

    class FolderReader(QObject):
        """把后台读取的当前文件夹排队回主线程，并保证回调只触发一次。"""

        resultReady = Signal(object)
        failed = Signal(str)

        def __init__(self, callback):
            super().__init__()
            self.callback = callback
            self._finished = False
            self.resultReady.connect(self.onResult)
            self.failed.connect(self.onFailed)

        def start(self):
            runAsync(
                folderInThread,
                on_done=self.resultReady.emit,
                on_error=self.failed.emit,
            )

        def finish(self, path):
            if self._finished:
                return
            self._finished = True
            _folderReaders.discard(self)
            self.callback(path)

        def onResult(self, path):
            self.finish(path)

        def onFailed(self, message):
            logger.warning(f"后台读取资源管理器当前文件夹失败: {message}")
            self.finish(None)

    def explorerFolder(callback):
        """异步取 Windows 文件资源管理器当前所在文件夹，通过 callback(path) 在主线程返回；取不到回调 None。

        Shell COM 在后台 STA 线程执行，避免阻塞 Qt 主线程；结果经 QObject 信号回主线程。
        超过 3 秒仍未返回时按取不到处理，避免调用方一直等待。
        """
        reader = FolderReader(callback)
        _folderReaders.add(reader)
        QTimer.singleShot(EXPLORER_TIMEOUT_MS, lambda: reader.finish(None))
        try:
            reader.start()
        except Exception:
            logger.exception("启动资源管理器当前文件夹读取失败")
            reader.finish(None)

    def explorerSelectedItems(foreground=None):
        """取前台资源管理器当前标签页选中的文件/文件夹路径，失败返回 None。

        主路径与 Quicker 的 GetSelectedFilesStep 一致：ShellWindows → IWebBrowser2.Document →
        IShellFolderViewDual2.SelectedItems()。SelectedItems、FolderItems 等通过 IDispatch
        按名字调用，不手算其 dispinterface 槽位；只有 IShellBrowser.GetWindow 使用 IOleWindow
        的固定槽位 3（见 shellBrowserWindow）。成功时返回路径列表（可能为空），失败返回 None，
        以便调用方区分“确实没有选中项”和“接口不可用”。调用线程需已初始化 COM；
        foreground 由调用方在切走焦点前捕获，避免后台读取期间前台已经变化。
        """
        shell_windows = None
        try:
            shell_windows = c_void_p()
            result = _coCreateInstance(
                byref(CLSID_SHELL_WINDOWS), None, 0x17,
                byref(IID_SHELL_WINDOWS), byref(shell_windows))
            if result != 0 or not shell_windows:
                logger.warning(f"获取资源管理器选中项失败，无法创建 ShellWindows: {result}")
                return None

            if foreground is None:
                foreground = windll.user32.GetForegroundWindow()
            foreground_root = explorerRootWindow(foreground)
            if not foreground_root:
                return None
            active_tab = findChildWindow(foreground_root, "ShellTabWindowClass")

            count = c_int()
            comMethod(shell_windows, VT_SHELL_WINDOWS_COUNT, c_int, POINTER(c_int))(
                shell_windows, byref(count))
            item = comMethod(shell_windows, VT_SHELL_WINDOWS_ITEM, c_int,
                             POINTER(Variant), POINTER(c_void_p))

            candidates = []
            for index in range(count.value):
                window = c_void_p()
                variant = Variant()
                variant.vt = VT_I4
                variant.value = index
                if item(shell_windows, byref(variant), byref(window)) != 0 or not window:
                    continue
                try:
                    browser = comQueryInterface(window, IID_WEB_BROWSER2)
                    if not browser:
                        continue
                    try:
                        handle = dispatchValue(browser, "HWND") or 0
                        root = explorerRootWindow(handle) if handle else None
                        # 只看属于当前前台资源管理器框架的项，不能退化成集合里的第一个
                        if not root or root != foreground_root:
                            continue
                        candidates.append({
                            "index": index,
                            "root": root,
                            "name": dispatchValue(browser, "LocationName") or "",
                            "tab": shellBrowserWindow(window),
                        })
                    finally:
                        comRelease(browser)
                finally:
                    comRelease(window)

            if not candidates:
                logger.info("未能从当前资源管理器窗口取到选中项候选")
                return None

            # 多标签必须按真实标签页窗口匹配，不能按集合顺序；GetWindow 不可用时才退回标题消歧
            chosen = None
            if active_tab:
                for candidate in candidates:
                    if candidate["tab"] == active_tab:
                        chosen = candidate
                        break
            if chosen is None:
                chosen = pickByRoot(candidates, foreground_root)
            if not chosen:
                return None

            # 重新取一次选中的 ShellWindows 项，避免持有上一步候选的 COM 指针
            window = c_void_p()
            variant = Variant()
            variant.vt = VT_I4
            variant.value = chosen["index"]
            if item(shell_windows, byref(variant), byref(window)) != 0 or not window:
                return None
            try:
                view = dispatchValue(window, "Document")
                if not view:
                    logger.info("未能取到资源管理器的 Document")
                    return None
                try:
                    items = dispatchInvoke(view, "SelectedItems", DISPATCH_METHOD)
                    if not items:
                        return None
                    try:
                        total = dispatchValue(items, "Count")
                        # 防御异常/错误返回值被当成超大数量后长时间循环，冻结界面
                        if not isinstance(total, int) or total < 0 or total > 100000:
                            logger.warning(f"读取资源管理器选中项数量失败: {total!r}")
                            return None
                        paths = []
                        for selected_index in range(total):
                            folder_item = dispatchInvoke(
                                items, "Item", DISPATCH_METHOD, [selected_index])
                            if not folder_item:
                                continue
                            try:
                                path = dispatchValue(folder_item, "Path")
                            finally:
                                comRelease(folder_item)
                            if isinstance(path, str) and path:
                                paths.append(path)
                            else:
                                logger.info(f"选中项 {selected_index} 没有本地文件系统路径")
                        return paths
                    finally:
                        comRelease(items)
                finally:
                    comRelease(view)
            finally:
                comRelease(window)
        except Exception:
            logger.exception("获取资源管理器选中项失败")
            return None
        finally:
            comRelease(shell_windows)

    def selectedItemsInThread(foreground):
        """在后台线程以 STA 初始化 COM 后读取选中项，避免 Shell COM 阻塞 GUI 线程。"""
        hr = _coInitialize(None)
        if hr not in (0, 1):
            logger.warning(f"后台读取选中项：线程 COM 初始化失败: 0x{hr & 0xffffffff:08X}")
            return None
        try:
            return explorerSelectedItems(foreground)
        finally:
            _coUninitialize()

    class SelectedReader(QObject):
        """将后台 Shell COM 结果排队回主线程，再交给回调处理。"""

        resultReady = Signal(object)
        failed = Signal(str)

        def __init__(self, foreground, foregroundRoot, callback):
            super().__init__()
            self.foreground = foreground
            self.foregroundRoot = foregroundRoot
            self.callback = callback
            self._active = True
            self.resultReady.connect(self.onResult)
            self.failed.connect(self.onFailed)

        def start(self):
            runAsync(
                lambda: selectedItemsInThread(self.foreground),
                on_done=self.resultReady.emit,
                on_error=self.failed.emit,
            )

        def stopWaiting(self):
            """使本次读取失效；只有仍是当前有效请求时才返回 True"""
            global _selectedReader
            if not self._active:
                return False
            self._active = False
            if _selectedReader is self:
                _selectedReader = None
            return True

        def onResult(self, paths):
            if not self.stopWaiting():
                return
            _handleSelectedResult(paths, self.callback, self.foregroundRoot)

        def onFailed(self, message):
            if not self.stopWaiting():
                return
            logger.warning(f"后台读取资源管理器选中项失败: {message}")
            _handleSelectedResult(None, self.callback, self.foregroundRoot)

        def onTimeout(self):
            """后台读取超时后按主路径失败处理，并忽略随后到达的结果"""
            global _selectedBusy
            if not self.stopWaiting():
                return
            logger.info("后台读取资源管理器选中项超时，改用 Ctrl+C 兜底")
            try:
                _handleSelectedResult(None, self.callback, self.foregroundRoot)
            except Exception:
                logger.exception("处理资源管理器选中项超时结果失败")
                if _selectedBusy:
                    _selectedBusy = False
                    self.callback("")

    def _handleSelectedResult(paths, callback, foregroundRoot):
        """在主线程处理 Shell COM 结果：成功则回调，失败/为空则转 Ctrl+C 兜底。"""
        global _selectedBusy, _selectedPoll
        if paths is not None:
            if len(paths) == 1 and os.path.exists(paths[0]):
                logger.info(f"通过 Shell COM 获取资源管理器选中项: {paths[0]}")
                _selectedBusy = False
                callback(paths[0])
                return
            if len(paths) == 1:
                logger.info(f"资源管理器选中的不是文件或文件夹: {paths[0]}")
                _selectedBusy = False
                callback("")
                return
            if len(paths) > 1:
                logger.info(f"资源管理器选中项数量为 {len(paths)}，无法确定源路径")
                _selectedBusy = False
                callback("")
                return
            # 主路径成功但没有选中项：可能是特殊视图，继续用 Ctrl+C 兜底
            logger.info("Shell COM 未取得资源管理器选中项，改用 Ctrl+C 兜底")

        # 后台读取期间用户可能切换窗口；发送按键前确认前台仍是同一个资源管理器
        currentRoot = explorerRootWindow(windll.user32.GetForegroundWindow())
        if not currentRoot or currentRoot != foregroundRoot:
            logger.info("前台资源管理器窗口已变化，取消 Ctrl+C 兜底")
            _selectedBusy = False
            callback("")
            return

        try:
            clipboard = QApplication.clipboard()
            # 模拟按键期间让全局快捷键监听忽略这些事件，与 src/core/input.py 的 _doCopy 一致，
            # 避免 Ctrl+C 被用户绑定的快捷键误触发；保存旧值，结束后恢复而不是无条件置 False
            from src.core.input import GlobalHotkeyListener
            oldPasting = GlobalHotkeyListener._is_pasting
            GlobalHotkeyListener._is_pasting = True
            try:
                # 局部导入 pynput，避免不使用该功能时也加载它
                from pynput.keyboard import Controller, Key
                keyboard = Controller()
                # 发送前取序列号，之后只要变化就说明这次 Ctrl+C 生效
                sequence = _getClipboardSequence()
                ctrlPressed = False
                cPressed = False
                try:
                    keyboard.press(Key.ctrl)
                    ctrlPressed = True
                    keyboard.press("c")
                    cPressed = True
                    keyboard.release("c")
                    cPressed = False
                    keyboard.release(Key.ctrl)
                    ctrlPressed = False
                finally:
                    # 异常时也要尽量释放按键，避免 Ctrl 留在按下状态影响后续鼠标/键盘操作
                    if cPressed:
                        try:
                            keyboard.release("c")
                        except Exception:
                            logger.exception("释放 C 键失败")
                    if ctrlPressed:
                        try:
                            keyboard.release(Key.ctrl)
                        except Exception:
                            logger.exception("释放 Ctrl 键失败")
            except Exception:
                GlobalHotkeyListener._is_pasting = oldPasting
                raise
        except Exception:
            logger.exception("获取资源管理器选中项失败")
            _selectedBusy = False
            callback("")
            return

        _selectedPoll = {
            "sequence": sequence,
            "deadline": time.monotonic() + 1.0,
            "clipboard": clipboard,
            "oldPasting": oldPasting,
            "callback": callback,
        }
        QTimer.singleShot(50, _pollExplorerSelected)

    def explorerSelected(callback):
        """取 Windows 资源管理器当前选中的单个文件或文件夹，异步通过 callback(path) 返回，取不到返回空字符串。

        主路径在后台 STA 线程通过 Shell COM 的 IShellFolderViewDual2.SelectedItems() 读取，
        不阻塞 GUI 线程、不修改剪贴板、不模拟键盘输入；主路径失败、没有选中项或特殊视图时，
        才回退到主线程的模拟 Ctrl+C（异步轮询剪贴板）。只在当前前台根窗口确实属于资源管理器时
        才执行：主窗口隐藏后焦点不一定回到资源管理器，盲发 Ctrl+C 可能中断其他程序。
        Ctrl+C 兜底会覆盖剪贴板；用 GetClipboardSequenceNumber 判断这次复制是否真的发生，
        避免复制未生效时把剪贴板里此前残留的文件夹误当成当前选中项。
        只有恰好选中一个本地文件或文件夹时才返回它的路径，其他情况均返回空字符串。
        超过 3 秒仍未返回时按主路径失败处理，转入 Ctrl+C 兜底；超时后迟到的结果会被忽略。
        """
        global _selectedBusy, _selectedReader
        if _selectedBusy:
            logger.info("已在进行资源管理器选中项读取，忽略重复请求")
            callback("")
            return
        if QApplication.instance() is None:
            logger.info("获取资源管理器选中项失败：Qt 应用尚未创建")
            callback("")
            return
        # 主窗口隐藏后焦点可能回到任意程序，只在前台根窗口属于资源管理器时才执行
        foreground = windll.user32.GetForegroundWindow()
        foregroundRoot = explorerRootWindow(foreground)
        if not foregroundRoot:
            logger.info("获取资源管理器选中项失败：前台根窗口不是资源管理器")
            callback("")
            return

        # Shell COM 是跨进程调用，不能在 Qt 主线程同步等待，否则整个界面会无响应
        _selectedBusy = True
        reader = SelectedReader(foreground, foregroundRoot, callback)
        _selectedReader = reader
        try:
            reader.start()
            QTimer.singleShot(EXPLORER_TIMEOUT_MS, reader.onTimeout)
        except Exception:
            reader.stopWaiting()
            _selectedReader = None
            _selectedBusy = False
            logger.exception("启动资源管理器选中项读取失败")
            callback("")

    def _pollExplorerSelected():
        """异步轮询剪贴板序列号，复制生效或超时后结束并回调结果"""
        state = _selectedPoll
        if state is None:
            return
        try:
            if _getClipboardSequence() != state["sequence"]:
                mime = state["clipboard"].mimeData()
                urls = mime.urls() if mime and mime.hasUrls() else []
                path = ""
                if len(urls) != 1:
                    logger.info(f"资源管理器选中项数量为 {len(urls)}，无法确定源路径")
                elif not urls[0].isLocalFile():
                    logger.info("资源管理器选中的不是本地路径")
                else:
                    candidate = urlToPath(urls[0])
                    if candidate and os.path.exists(candidate):
                        path = candidate
                        logger.info(f"获取资源管理器选中项: {path}")
                    else:
                        logger.info(f"资源管理器选中的不是文件或文件夹: {candidate}")
                _finishExplorerSelected(path)
                return
            if time.monotonic() >= state["deadline"]:
                logger.info("模拟 Ctrl+C 后剪贴板没有变化，未能取得资源管理器选中项")
                _finishExplorerSelected("")
                return
        except Exception:
            logger.exception("获取资源管理器选中项失败")
            _finishExplorerSelected("")
            return
        QTimer.singleShot(50, _pollExplorerSelected)

    def _finishExplorerSelected(path):
        """结束本次读取：恢复快捷键抑制状态，再通过回调返回结果"""
        global _selectedPoll, _selectedBusy
        state = _selectedPoll
        if state is None:
            return
        _selectedPoll = None
        _selectedBusy = False
        try:
            from src.core.input import GlobalHotkeyListener
            GlobalHotkeyListener._is_pasting = state["oldPasting"]
        finally:
            state["callback"](path)

    def activateWindow(name):
        windll.user32.SetForegroundWindow(int(name))

    def isAdmin() -> bool:
        try:
            return windll.shell32.IsUserAnAdmin() != 0
        except AttributeError:
            return False

    class ShellExecuteInfo(Structure):
        """ShellExecuteExW 的参数结构，字段顺序必须与头文件一致"""
        _fields_ = [
            ("cbSize", c_uint32),
            ("fMask", c_uint32),
            ("hwnd", c_void_p),
            ("lpVerb", c_wchar_p),
            ("lpFile", c_wchar_p),
            ("lpParameters", c_wchar_p),
            ("lpDirectory", c_wchar_p),
            ("nShow", c_int),
            ("hInstApp", c_void_p),
            ("lpIDList", c_void_p),
            ("lpClass", c_wchar_p),
            ("hkeyClass", c_void_p),
            ("dwHotKey", c_uint32),
            ("hIcon", c_void_p),
            ("hProcess", c_void_p),
        ]

    # 显式声明原型：句柄在 64 位下是指针，未声明 argtypes 时 ctypes 会按 32 位 int 处理
    _shellExecuteEx = winProto(windll.shell32, "ShellExecuteExW", c_int, POINTER(ShellExecuteInfo))
    _waitProcess = winProto(windll.kernel32, "WaitForSingleObject", c_uint32, c_void_p, c_uint32)
    _exitCode = winProto(windll.kernel32, "GetExitCodeProcess", c_int, c_void_p, POINTER(c_uint32))
    _closeHandle = winProto(windll.kernel32, "CloseHandle", c_int, c_void_p)
    _terminateProcess = winProto(windll.kernel32, "TerminateProcess", c_int, c_void_p, c_uint)

    ADMIN_TIMEOUT_MS = 30000   # 等待提权子进程的上限，避免子进程挂起后后台线程无限等待

    def runAdmin(command: list, wait: bool = False) -> tuple:
        """以管理员身份启动 command（UAC 提权），返回 (是否成功, 是否用户取消, 错误信息)。

        command[0] 是可执行文件，其余元素作为参数，内部按 Windows 命令行规则拼成参数串。
        wait 为 False 时只负责拉起进程，成功只表示进程已启动；为 True 时等待进程结束，
        按退出码判断成败，子进程自身的错误由调用方通过结果文件读取。
        服务管理子进程要一直运行到主程序退出，所以不能等它；
        符号链接操作需要知道子进程里到底成功没有，所以必须等。

        只提权一个子进程（o admin），O 自己保持普通权限，所以调用后主程序还能继续跑。

        用户取消 UAC 属于预期行为，返回 (False, True, "")，不弹框、不记 error，
        调用方据此放弃整个操作即可。"""
        try:
            if not command:
                return False, False, tr("提权启动失败")
            target = command[0]
            params = subprocess.list2cmdline(list(command[1:]))
            if not wait:
                result = windll.shell32.ShellExecuteW(None, "runas", target, params, None, 1)
                if result > 32:
                    return True, False, ""
                if result == 5:
                    return False, True, ""
                logger.error(f"提权启动失败: {target}, 错误码 {result}")
                return False, False, tr("提权启动失败") + f" ({result})"

            info = ShellExecuteInfo()
            info.cbSize = sizeof(ShellExecuteInfo)
            # SEE_MASK_NOCLOSEPROCESS 拿进程句柄等待结束；SEE_MASK_NOASYNC 保证后台线程调用时也等到句柄可用
            info.fMask = 0x40 | 0x100
            info.lpVerb = "runas"
            info.lpFile = target
            info.lpParameters = params
            info.nShow = 1
            if not _shellExecuteEx(byref(info)):
                error = windll.kernel32.GetLastError()
                if error == 1223:   # ERROR_CANCELLED，用户取消 UAC
                    return False, True, ""
                logger.error(f"提权启动失败: {target}, 错误码 {error}")
                return False, False, tr("提权启动失败") + f" ({error})"
            if not info.hProcess:
                logger.error(f"提权启动失败: {target}, 未取得进程句柄")
                return False, False, tr("提权启动未取得进程句柄")
            try:
                wait_result = _waitProcess(info.hProcess, ADMIN_TIMEOUT_MS)
                if wait_result == 0x102:   # WAIT_TIMEOUT
                    logger.error(f"等待提权子进程超时: {target}")
                    _terminateProcess(info.hProcess, 1)
                    return False, False, tr("等待提权子进程超时")
                if wait_result != 0:   # WAIT_OBJECT_0 之外的失败
                    logger.error(f"等待提权子进程失败: {target}, 返回值 {wait_result}")
                    return False, False, tr("等待提权子进程失败") + f" ({wait_result})"
                code = c_uint32()
                if not _exitCode(info.hProcess, byref(code)):
                    logger.error(f"读取提权子进程退出码失败: {target}")
                    return False, False, tr("读取提权子进程退出码失败")
                if code.value != 0:
                    return False, False, tr("提权子进程退出码") + f" {code.value}"
                return True, False, ""
            finally:
                _closeHandle(info.hProcess)
        except Exception:
            logger.exception("提权启动失败")
            return False, False, tr("提权启动失败")

    def stdConsole(mode=False):
        if mode:
            windll.kernel32.AllocConsole()
        sys.stdin = open("CONIN$", "r")
        sys.stdout = open("CONOUT$", "w")
        sys.stderr = open("CONOUT$", "w")

    def isKeyDown(vk: int) -> bool:
        """查询虚拟键码是否处于物理按下状态"""
        return bool(windll.user32.GetAsyncKeyState(vk) & 0x8000)

    def setAutoStart(enabled: bool) -> bool:
        key = None
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_SET_VALUE
            )
            if enabled:
                if Interpret:
                    reg_cmd = f'"{sys.executable}" "{app_path}"'
                else:
                    reg_cmd = f'"{app_path}"'
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, reg_cmd)
                logger.info("开机自启已启用")
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                    logger.info("开机自启已禁用")
                except FileNotFoundError:
                    pass
            return True
        except Exception:
            logger.exception("设置开机自启失败")
            return False
        finally:
            if key:
                winreg.CloseKey(key)

    def deleteRegistry(key_handle, sub_key):
        try:
            sub_handle = winreg.OpenKey(key_handle, sub_key, 0, winreg.KEY_ALL_ACCESS)
        except FileNotFoundError:
            return
        try:
            while True:
                try:
                    child = winreg.EnumKey(sub_handle, 0)
                    deleteRegistry(sub_handle, child)
                except OSError:
                    break
        finally:
            winreg.CloseKey(sub_handle)
        try:
            winreg.DeleteKey(key_handle, sub_key)
            logger.info(f"已删除注册表键: {sub_key}")
        except OSError:
            logger.exception(f"删除注册表键失败: {sub_key}")

    def isMenuRegister() -> bool:
        shell_keys = [
            rf"Software\Classes\*\shell\{APP_NAME}",
            rf"Software\Classes\Directory\shell\{APP_NAME}",
        ]
        for shell_key in shell_keys:
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, shell_key, 0, winreg.KEY_READ)
                winreg.CloseKey(key)
            except FileNotFoundError:
                logger.info(f"右键菜单注册表键缺失: {shell_key}")
                return False
            except Exception:
                return False
        logger.info("右键菜单注册表键已存在，跳过写入")
        return True

    def setMenu(enabled: bool) -> bool:
        shell_keys = [
            rf"Software\Classes\*\shell\{APP_NAME}",
            rf"Software\Classes\Directory\shell\{APP_NAME}",
        ]
        for shell_key in shell_keys:
            try:
                if enabled:
                    key = winreg.CreateKeyEx(
                        winreg.HKEY_CURRENT_USER, shell_key, 0, winreg.KEY_SET_VALUE
                    )
                    try:
                        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, f"使用 {APP_NAME} 打开")
                        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, f'"{app_path}",0')
                        cmd_key = winreg.CreateKeyEx(
                            winreg.HKEY_CURRENT_USER, shell_key + r"\command", 0, winreg.KEY_SET_VALUE
                        )
                        try:
                            if Interpret:
                                cmd = f'"{sys.executable}" "{app_path}" open "%1"'
                            else:
                                cmd = f'"{app_path}" open "%1"'
                            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, cmd)
                        finally:
                            winreg.CloseKey(cmd_key)
                    finally:
                        winreg.CloseKey(key)
                else:
                    deleteRegistry(winreg.HKEY_CURRENT_USER, shell_key)
            except Exception:
                logger.exception(f"设置右键菜单失败: {shell_key}")
                return False
        logger.info(f"右键菜单已{'注册' if enabled else '移除'}")
        return True

    class SHFILEINFO(Structure):
        _fields_ = [
            ("hIcon", c_void_p),
            ("iIcon", c_int),
            ("dwAttributes", c_uint),
            ("szDisplayName", c_wchar * 260),
            ("szTypeName", c_wchar * 80)
        ]

    class BITMAPINFOHEADER(Structure):
        _fields_ = [
            ("biSize", c_uint32),
            ("biWidth", c_int32),
            ("biHeight", c_int32),
            ("biPlanes", c_uint16),
            ("biBitCount", c_uint16),
            ("biCompression", c_uint32),
            ("biSizeImage", c_uint32),
            ("biXPelsPerMeter", c_int32),
            ("biYPelsPerMeter", c_int32),
            ("biClrUsed", c_uint32),
            ("biClrImportant", c_uint32)
        ]

    SHIL_JUMBO = 0x4
    SHGFI_SYSICONINDEX = 0x4000

    IID_IImageList = GUID.fromText("46EB5926-582E-4017-9FDF-E8998DAA0950")

    # 图标相关 Win32 原型；SHGetFileInfoW 有路径和 PIDL 两种入参，各自声明独立原型
    _shGetImageList = winProto(
        windll.shell32, "SHGetImageList", HRESULT, c_int, POINTER(GUID), POINTER(c_void_p))
    _shParseDisplayName = winProto(
        windll.shell32, "SHParseDisplayName", HRESULT,
        c_wchar_p, c_void_p, POINTER(c_void_p), c_uint, POINTER(c_uint))
    _shGetFileInfoPath = winProto(
        windll.shell32, "SHGetFileInfoW", c_size_t,
        c_wchar_p, c_uint, POINTER(SHFILEINFO), c_uint, c_uint)
    _shGetFileInfoPidl = winProto(
        windll.shell32, "SHGetFileInfoW", c_size_t,
        c_void_p, c_uint, POINTER(SHFILEINFO), c_uint, c_uint)
    _ilFree = winProto(windll.shell32, "ILFree", None, c_void_p)

    def _renderHICON(hicon, size: int) -> QIcon:
        """将 HICON 绘制到 DIB Section 并返回 QIcon"""
        if not hicon:
            return QIcon()
        screen_dc = windll.user32.GetDC(0)
        if not screen_dc:
            return QIcon()
        mem_dc = windll.gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            windll.user32.ReleaseDC(0, screen_dc)
            return QIcon()
        bmi = BITMAPINFOHEADER()
        bmi.biSize = sizeof(BITMAPINFOHEADER)
        bmi.biWidth = size
        bmi.biHeight = -size
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        bits = c_void_p()
        hbitmap = windll.gdi32.CreateDIBSection(screen_dc, byref(bmi), 0, byref(bits), 0, 0)
        if not hbitmap or not bits:
            windll.gdi32.DeleteDC(mem_dc)
            windll.user32.ReleaseDC(0, screen_dc)
            return QIcon()
        old_bmp = windll.gdi32.SelectObject(mem_dc, hbitmap)
        memset(bits, 0, size * size * 4)
        windll.user32.DrawIconEx(mem_dc, 0, 0, hicon, size, size, 0, None, 0x0003)
        windll.gdi32.SelectObject(mem_dc, old_bmp)
        pixel_bytes = string_at(bits, size * size * 4)
        img = QImage(pixel_bytes, size, size, QImage.Format_ARGB32)
        icon = QIcon(QPixmap.fromImage(img))
        windll.gdi32.DeleteObject(hbitmap)
        windll.gdi32.DeleteDC(mem_dc)
        windll.user32.ReleaseDC(0, screen_dc)
        return icon

    def _getIconFromList(index: int, size: int) -> QIcon:
        """从系统图片列表中获取指定索引的高分辨率图标"""
        ppv = c_void_p()
        hr = _shGetImageList(SHIL_JUMBO, byref(IID_IImageList), byref(ppv))
        if hr != 0 or not ppv:
            return QIcon()
        image_list = ppv

        vtable_ptr = cast(image_list, POINTER(c_void_p))
        vtable = cast(vtable_ptr.contents, POINTER(c_void_p))

        Release = cast(vtable[2], WINFUNCTYPE(c_ulong, c_void_p))
        GetIconFunc = WINFUNCTYPE(HRESULT, c_void_p, c_int, c_uint, POINTER(c_void_p))
        get_icon_func = cast(vtable[10], GetIconFunc)

        hicon = c_void_p()
        hr = get_icon_func(image_list, index, 0, byref(hicon))
        if hr != 0 or not hicon:
            Release(image_list)
            return QIcon()

        icon = _renderHICON(hicon, size)
        Release(image_list)
        windll.user32.DestroyIcon(hicon)
        return icon

    @lru_cache(maxsize=256)
    def getFileIcon(file_path: str, size: int = 128) -> QIcon:
        """获取文件或 CLSID 的图标（带缓存）"""
        if file_path.startswith("shell:::"):
            if file_path == "shell:::{645FF040-5081-101B-9F08-00AA002F954E}":
                return QIcon(str(icon_dir / "Recycle.png"))
            return getCLSIDIcon(file_path, size * 4)
        if file_path == "Terminal":
            file_path = "C:\\Windows\\System32\\cmd.exe"
        if not os.path.exists(file_path):
            return QIcon()
        if Path(file_path).suffix.lower() == ".msc":
            shinfo = SHFILEINFO()
            result = _shGetFileInfoPath(
                file_path, 0, byref(shinfo), sizeof(shinfo), SHGFI_SYSICONINDEX
            )
            if result != 0:
                return _getIconFromList(shinfo.iIcon, size * 2)
        return QFileIconProvider().icon(QFileInfo(file_path))

    @lru_cache(maxsize=256)
    def getCLSIDIcon(clsid: str, size: int = 128) -> QIcon:
        """获取 CLSID 的高分辨率图标（带缓存），接受 shell:::{...} 格式"""
        # 通过 SHParseDisplayName 将 CLSID 路径解析为 PIDL
        pidl = c_void_p()
        try:
            hr = _shParseDisplayName(clsid, None, byref(pidl), 0, None)
        except OSError:
            hr = -1
        if hr != 0 or not pidl:
            return QIcon()
        try:
            SHGFI_PIDL = 0x8
            shinfo = SHFILEINFO()
            result = _shGetFileInfoPidl(
                pidl, 0, byref(shinfo), sizeof(shinfo), SHGFI_PIDL | SHGFI_SYSICONINDEX)
            if result == 0:
                return QIcon()
            icon = _getIconFromList(shinfo.iIcon, size)
        finally:
            _ilFree(pidl)
        return icon

    CLSID_FILE_OPERATION = GUID.fromText("3AD05575-8857-4850-9277-11B85BDB8E09")
    IID_IFILE_OPERATION = GUID.fromText("947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8")
    IID_ISHELL_ITEM = GUID.fromText("43826D1E-E718-42EE-BC55-A1E261C37BFE")
    IID_UNKNOWN = GUID.fromText("00000000-0000-0000-C000-000000000046")
    IID_FILE_SINK = GUID.fromText("04B0F1A7-9490-44BC-96E1-2F329016607D")

    def _callCom(ptr, index, argTypes, resultType, *args):
        """按虚表序号调用 COM 方法，接口指针统一以 c_void_p 传入。"""
        vtable = cast(ptr, POINTER(c_void_p))[0]
        funcType = WINFUNCTYPE(resultType, c_void_p, *argTypes)
        funcPtr = cast(c_void_p(vtable), POINTER(c_void_p))[index]
        return funcType(funcPtr)(ptr, *args)

    def _releaseCom(ptr):
        """释放 COM 接口引用，空指针直接忽略。"""
        if ptr and ptr.value:
            _callCom(ptr, 2, [], c_ulong)

    def _makeRecycleSink():
        """构造只允许回收的 IFileOperationProgressSink。

        IFileOperation 在回收不可用时会静默退化成永久删除；PreDeleteItem 的 dwFlags 不带
        TSF_DELETE_RECYCLE_IF_POSSIBLE (0x80) 说明系统打算永久删除，此时返回 E_ABORT 中止整个操作。
        用 ctypes 手写虚表实现 COM 回调，避免引入第三方依赖。"""
        state = {"refCount": 1, "recycleSeen": False, "refused": False}
        keepAlive = []
        E_NO_INTERFACE = -2147467262
        E_ABORT = -2147467260

        def query(this, riid, ppv):
            try:
                data = bytes(riid.contents)
                if data in (bytes(IID_UNKNOWN), bytes(IID_FILE_SINK)):
                    state["refCount"] += 1
                    if ppv:
                        ppv[0] = this
                    return 0
                if ppv:
                    ppv[0] = None
            except Exception:
                pass
            return E_NO_INTERFACE

        def addRef(this):
            state["refCount"] += 1
            return state["refCount"]

        def release(this):
            state["refCount"] = max(0, state["refCount"] - 1)
            return state["refCount"]

        def preDelete(this, flags, item):
            if flags & 0x80:  # TSF_DELETE_RECYCLE_IF_POSSIBLE
                state["recycleSeen"] = True
                return 0
            state["refused"] = True
            return E_ABORT

        def ok(*args):
            return 0

        # 顺序严格对应 IFileOperationProgressSink 的虚表：IUnknown 三个方法后是 16 个回调。
        definitions = [
            (HRESULT, [POINTER(GUID), POINTER(c_void_p)], query),
            (c_ulong, [], addRef),
            (c_ulong, [], release),
            (HRESULT, [], ok),  # StartOperations
            (HRESULT, [HRESULT], ok),  # FinishOperations
            (HRESULT, [c_uint32, c_void_p, c_wchar_p], ok),  # PreRenameItem
            (HRESULT, [c_uint32, c_void_p, c_wchar_p, HRESULT, c_void_p], ok),  # PostRenameItem
            (HRESULT, [c_uint32, c_void_p, c_void_p, c_wchar_p], ok),  # PreMoveItem
            (HRESULT, [c_uint32, c_void_p, c_void_p, c_wchar_p, HRESULT, c_void_p], ok),  # PostMoveItem
            (HRESULT, [c_uint32, c_void_p, c_void_p, c_wchar_p], ok),  # PreCopyItem
            (HRESULT, [c_uint32, c_void_p, c_void_p, c_wchar_p, HRESULT, c_void_p], ok),  # PostCopyItem
            (HRESULT, [c_uint32, c_void_p], preDelete),
            (HRESULT, [c_uint32, c_void_p, HRESULT, c_void_p], ok),  # PostDeleteItem
            (HRESULT, [c_uint32, c_void_p, c_wchar_p], ok),  # PreNewItem
            (HRESULT, [c_uint32, c_void_p, c_wchar_p, c_wchar_p, c_uint32, HRESULT, c_void_p], ok),  # PostNewItem
            (HRESULT, [c_uint, c_uint], ok),  # UpdateProgress
            (HRESULT, [], ok),  # ResetTimer
            (HRESULT, [], ok),  # PauseTimer
            (HRESULT, [], ok),  # ResumeTimer
        ]

        vtable = (c_void_p * len(definitions))()
        for index, (resultType, argTypes, func) in enumerate(definitions):
            callbackType = WINFUNCTYPE(resultType, c_void_p, *argTypes)
            callback = callbackType(func)
            keepAlive.append(callback)
            vtable[index] = cast(callback, c_void_p).value
        keepAlive.append(vtable)
        obj = (c_void_p * 1)(cast(vtable, c_void_p).value)
        keepAlive.append(obj)
        return c_void_p(cast(obj, c_void_p).value), state, keepAlive

    def moveTrash(path):
        """用 IFileOperation 把文件或文件夹移入回收站。

        使用 Windows 8 起支持的 FOFX_RECYCLEONDELETE，明确要求送入回收站而不是永久删除；
        同时关闭确认、错误和进度界面。通过进度回调在真正删除前确认系统允许回收，若会被永久删除
        就中止。任何失败都返回 False 并保留原文件，绝不退回普通删除。
        路径只规范化、不解析符号链接，删除目录链接时移动的是链接本身而不是目标内容。"""
        fullPath = ""
        try:
            if not path:
                return False
            fullPath = os.path.abspath(os.fspath(path))
            _, tail = os.path.splitdrive(fullPath)
            if not tail.strip("\\/"):
                logger.error(f"拒绝移动到回收站: {fullPath}")
                return False
            if not os.path.lexists(fullPath):
                logger.info(f"移动到回收站的路径不存在: {fullPath}")
                return False

            hr = _coInitializeEx(None, 0x2 | 0x4)
            if hr not in (0, 1):
                logger.error(f"{fullPath} 移动到回收站失败，COM 初始化失败: 0x{hr & 0xffffffff:08X}")
                return False
            fileOp = c_void_p()
            item = c_void_p()
            sinkPtr, sinkState, sinkKeepAlive = _makeRecycleSink()
            cookie = c_uint32(0)
            try:
                hr = _coCreateInstance(
                    byref(CLSID_FILE_OPERATION), None, 0x17,
                    byref(IID_IFILE_OPERATION), byref(fileOp),
                )
                if hr != 0 or not fileOp.value:
                    logger.error(f"{fullPath} 移动到回收站失败，创建文件操作对象失败: 0x{hr & 0xffffffff:08X}")
                    return False
                hr = _shCreateItem(
                    fullPath, None, byref(IID_ISHELL_ITEM), byref(item),
                )
                if hr != 0 or not item.value:
                    logger.error(f"{fullPath} 移动到回收站失败，解析路径失败: 0x{hr & 0xffffffff:08X}")
                    return False

                # FOFX_RECYCLEONDELETE 是 Win8 引入的明确回收标志；新版 shell 优先用 FOFX_ADDUNDORECORD
                # 记录撤销，不再混用旧的 FOF_ALLOWUNDO。FOFX_EARLYFAILURE 让任一项出错就停止，
                # 配合 FOF_NOERRORUI 不弹系统对话框。
                flags = (
                    0x0010  # FOF_NOCONFIRMATION
                    | 0x0004  # FOF_SILENT
                    | 0x0400  # FOF_NOERRORUI
                    | 0x20000000  # FOFX_ADDUNDORECORD
                    | 0x00100000  # FOFX_EARLYFAILURE
                    | 0x00080000  # FOFX_RECYCLEONDELETE
                )
                hr = _callCom(fileOp, 5, [c_uint32], HRESULT, flags)
                if hr != 0:
                    logger.error(f"{fullPath} 移动到回收站失败，设置操作标志失败: 0x{hr & 0xffffffff:08X}")
                    return False
                hr = _callCom(fileOp, 3, [c_void_p, POINTER(c_uint32)], HRESULT, sinkPtr, byref(cookie))
                if hr != 0:
                    logger.error(f"{fullPath} 移动到回收站失败，注册回收校验失败: 0x{hr & 0xffffffff:08X}")
                    return False
                hr = _callCom(fileOp, 18, [c_void_p, c_void_p], HRESULT, item, None)
                if hr != 0:
                    logger.error(f"{fullPath} 移动到回收站失败，加入删除队列失败: 0x{hr & 0xffffffff:08X}")
                    return False
                hr = _callCom(fileOp, 21, [], HRESULT)
                if hr != 0:
                    logger.error(f"{fullPath} 移动到回收站失败，执行操作失败: 0x{hr & 0xffffffff:08X}")
                    return False
                aborted = c_int(0)
                hr = _callCom(fileOp, 22, [POINTER(c_int)], HRESULT, byref(aborted))
                if hr != 0 or aborted.value:
                    logger.error(f"{fullPath} 移动到回收站被中止: 0x{hr & 0xffffffff:08X}")
                    return False
                # PreDeleteItem 带回收标志说明系统会送入回收站；没有该标志时上面已经返回 E_ABORT。
                # PostDeleteItem 的返回细节随系统版本不同，不作为成功依据；原路径是否消失才是最终确认。
                if sinkState["refused"] or not sinkState["recycleSeen"]:
                    logger.error(f"{fullPath} 移动到回收站失败：系统未确认可以回收，已中止以免永久删除")
                    return False
                # 系统可能对批量操作返回成功但个别项未处理，必须确认原路径真的消失。
                if os.path.lexists(fullPath):
                    logger.error(f"{fullPath} 移动到回收站失败，操作结束后原路径仍存在")
                    return False
                logger.info(f"{fullPath} 成功移动到回收站")
                return True
            finally:
                if cookie.value and fileOp.value:
                    _callCom(fileOp, 4, [c_uint32], HRESULT, cookie.value)
                _releaseCom(item)
                _releaseCom(fileOp)
                _coUninitialize()
        except Exception:
            logger.exception(f"{fullPath or path} 移动到回收站失败")
            return False


elif sys.platform == "linux":
    import shlex

    Terminal = {
        "": "",
    }

    def runTerminal(mode, cmd, workdir, args=""):
        """非 Windows 无终端选择，仅直接运行命令。
        args 未做拆分，整串作为一个参数传入（与原有行为一致，待支持 Linux/macOS 时再处理）"""
        return subprocess.Popen(cmd + ([args] if args else []), cwd=workdir or None)

    def openTerminal(path, mode=None):
        """在目标目录打开终端，窗口不随命令结束而关闭
        非 Windows 无终端选择，mode 忽略；启动失败直接抛出，由 exceptionHook 兜底"""
        path = os.path.abspath(os.path.expandvars(path))
        if os.path.isfile(path):
            path = os.path.dirname(path)
        subprocess.Popen(["xdg-terminal"], cwd=path, start_new_session=True)

    SYSTEM_ACT = {
        "终端": "Terminal",
        "回收站": "trash://",
    }

    for p in ("/etc", "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
              "/boot", "/var", "/dev", "/proc", "/sys", "/root", "/run", "/snap", "/lost+found"):
        SYSTEM_DIRS.add(os.path.normpath(p))

    def openFile(path: str, cwd=None, args=None, mode=None, operation="open"):
        if args:
            logger.warning("xdg-open 不支持参数，已忽略")
        try:
            subprocess.run(["xdg-open", path], cwd=cwd, check=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"打开文件失败: {e}")

    def isAdmin() -> bool:
        return os.geteuid() == 0

    def findTerminal(shell: str):
        """找到可用的终端模拟器并拼出在其中执行 shell 命令的参数"""
        candidates = [
            ("x-terminal-emulator", lambda exe: [exe, "-e", "sh", "-c", shell]),
            ("gnome-terminal", lambda exe: [exe, "--", "sh", "-c", shell]),
            ("konsole", lambda exe: [exe, "-e", "sh", "-c", shell]),
            ("xfce4-terminal", lambda exe: [exe, "-x", "sh", "-c", shell]),
            ("xterm", lambda exe: [exe, "-e", "sh", "-c", shell]),
        ]
        for name, build in candidates:
            exe = shutil.which(name)
            if exe:
                return build(exe)
        return None

    def runSudoTerminal(command: list, wait: bool) -> tuple:
        """没有 pkexec 时回退到终端里的 sudo。

        终端里的 sudo 无法把退出码回传给父进程，故只支持 wait=False 的服务管理；
        链接创建在 Linux 上不需要提权，不会走这里。"""
        if wait:
            logger.warning("终端 sudo 无法等待提权结果")
            return False, False, tr("终端 sudo 无法等待提权结果")
        # sudo 自己要从终端读密码，不能重定向它的 stdin；重定向放在 sudo 拉起的 sh 内部
        inner = shlex.join(command) + " </dev/null >/dev/null 2>&1"
        shell = shlex.join(["sudo", "-b", "/bin/sh", "-c", inner])
        args = findTerminal(shell)
        if not args:
            return False, False, tr("未找到可用的终端程序")
        try:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return True, False, ""
        except Exception:
            logger.exception("终端 sudo 启动失败")
            return False, False, tr("终端 sudo 启动失败")

    def runAdmin(command: list, wait: bool = False) -> tuple:
        """Linux 上优先用 pkexec，缺 pkexec 时回退到终端里的 sudo。"""
        if not command:
            return False, False, tr("提权启动失败")
        pkexec = shutil.which("pkexec")
        if pkexec:
            try:
                if wait:
                    result = subprocess.run([pkexec] + command, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                            text=True)
                else:
                    # 非等待：让 shell 在后台拉起命令后退出，pkexec 才能及时返回授权结果；
                    # 子进程靠文件与父进程通信，不依赖这里的父子关系
                    shell = shlex.join(command) + " </dev/null >/dev/null 2>&1 &"
                    result = subprocess.run([pkexec, "/bin/sh", "-c", shell],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.PIPE, text=True)
                if result.returncode == 0:
                    return True, False, ""
                if result.returncode == 126:
                    return False, True, ""
                return False, False, tr("提权启动失败") + f" ({result.returncode})"
            except Exception:
                logger.exception("pkexec 提权启动失败")
                return False, False, tr("提权启动失败") + ": pkexec"
        return runSudoTerminal(command, wait)

    def activateWindow(name):
        # Linux 下 Qt 的 activateWindow() 已足够，无需原生调用；
        # Wayland 上没有任何 API 能让应用未经用户交互强制抢焦点，故留空
        pass

    def explorerFolder(callback):
        """非 Windows 暂不实现文件管理器目录获取，直接回调 None"""
        callback(None)

    def explorerSelected(callback):
        """非 Windows 暂不实现文件管理器选中项获取，直接回调空字符串"""
        callback("")

    def isKeyDown(vk: int) -> bool:
        """查询虚拟键码是否处于物理按下状态（非 Windows 恒返回 False）"""
        return False

    def autoStartDir() -> Path:
        xdg_config = os.environ.get("XDG_CONFIG_HOME", "")
        if xdg_config:
            config_dir = Path(xdg_config)
        else:
            config_dir = Path.home() / ".config"
        return config_dir / "autostart"

    def setAutoStart(enabled: bool) -> bool:
        autostart_dir = autoStartDir()
        desktop_file = autostart_dir / f"{APP_NAME}.desktop"

        if enabled:
            autostart_dir.mkdir(parents=True, exist_ok=True)
            exec_cmd = f'"{sys.executable}" "{app_path}"' if Interpret else f'"{app_path}"'
            desktop_content = f"""[Desktop Entry]
    Type=Application
    Name={APP_NAME}
    Exec={exec_cmd}
    Hidden=false
    NoDisplay=false
    X-GNOME-Autostart-enabled=true
    """
            try:
                desktop_file.write_text(desktop_content, encoding="utf-8")
                return True
            except Exception:
                logger.exception("设置 Linux 开机启动失败")
                return False
        else:
            if desktop_file.exists():
                try:
                    desktop_file.unlink()
                    return True
                except Exception:
                    logger.exception("关闭 Linux 开机启动失败")
                    return False
            return True
        
    @lru_cache(maxsize=256)
    def getFileIcon(file_path: str, size: int = 128) -> QIcon:
        if file_path == "Terminal":
            for p in ["/usr/bin/gnome-terminal", "/usr/bin/xterm", "/usr/bin/konsole"]:
                if os.path.exists(p):
                    return QFileIconProvider().icon(QFileInfo(p))
            return QIcon()
        if os.path.exists(file_path):
            return QFileIconProvider().icon(QFileInfo(file_path))
        return QIcon()

    def moveTrash(path):
        try:
            p = Path(path).resolve()
            trash_dir = Path.home() / ".local/share/Trash"
            files_dir = trash_dir / "files"
            info_dir = trash_dir / "info"
            files_dir.mkdir(parents=True, exist_ok=True)
            info_dir.mkdir(parents=True, exist_ok=True)
            basename = p.name
            dest = files_dir / basename
            info_path = info_dir / f"{basename}.trashinfo"
            if dest.exists() or info_path.exists():
                stem = p.stem
                ext = p.suffix
                counter = 1
                while True:
                    new_name = f"{stem}.{counter}{ext}"
                    dest = files_dir / new_name
                    info_path = info_dir / f"{new_name}.trashinfo"
                    if not dest.exists() and not info_path.exists():
                        logger.info(f"回收站中已存在 {basename}，重命名为 {dest.name}")
                        break
                    counter += 1
            shutil.move(p, dest)
            with open(info_path, "w", encoding="utf-8") as f:
                f.write("[Trash Info]\n")
                f.write(f"Path={p}\n")
                f.write(f"DeletionDate={datetime.now().isoformat()}\n")
            logger.info(f"{p} 成功移动到回收站")
            return True
        except Exception:
            logger.exception(f"{path} 移动到回收站失败")
        return False

    def setMenu(enabled: bool) -> bool:
        return True

    def isMenuRegister() -> bool:
        return True


elif sys.platform == "darwin":
    import shlex
    from ctypes import CDLL, util, c_void_p

    Terminal = {
        "": "",
    }

    def runTerminal(mode, cmd, workdir, args=""):
        """非 Windows 无终端选择，仅直接运行命令。
        args 未做拆分，整串作为一个参数传入（与原有行为一致，待支持 Linux/macOS 时再处理）"""
        return subprocess.Popen(cmd + ([args] if args else []), cwd=workdir or None)

    def openTerminal(path, mode=None):
        """在目标目录打开终端，窗口不随命令结束而关闭
        非 Windows 无终端选择，mode 忽略；启动失败直接抛出，由 exceptionHook 兜底"""
        path = os.path.abspath(os.path.expandvars(path))
        if os.path.isfile(path):
            path = os.path.dirname(path)
        subprocess.Popen(["open", "-a", "Terminal", path], cwd=path)

    SYSTEM_ACT = {
        "终端": "Terminal",
        "回收站": os.path.expanduser("~/.Trash"),
    }

    for p in ("/System", "/Library", "/private", "/Applications", "/Volumes", "/Network",
              "/cores", "/opt", "/usr", "/var", "/etc", "/bin", "/sbin", "/lib"):
        SYSTEM_DIRS.add(os.path.normpath(p))

    def openFile(path: str, cwd=None, args=None, mode=None, operation="open"):
        if args:
            logger.warning("macOS open 命令不支持参数，已忽略")
        try:
            subprocess.run(["open", path], cwd=cwd, check=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"打开文件失败: {e}")

    def isAdmin() -> bool:
        return os.geteuid() == 0

    def runAdmin(command: list, wait: bool = False) -> tuple:
        """macOS 通过 osascript 请求管理员权限。

        非等待时让命令在后台运行后再返回授权结果，使父进程能区分取消和已提权；
        子进程通过文件与父进程通信，不依赖这里的进程关系。"""
        if not command:
            return False, False, tr("提权启动失败")
        shell = shlex.join(command)
        script = "on run argv\n  do shell script (item 1 of argv) with administrator privileges\nend run"
        if not wait:
            shell += " </dev/null >/dev/null 2>&1 &"
        try:
            result = subprocess.run(["osascript", "-e", script, shell],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True)
            if result.returncode == 0:
                return True, False, ""
            if "cancel" in (result.stderr or "").lower():
                return False, True, ""
            return False, False, tr("提权启动失败") + f" ({result.returncode})"
        except Exception:
            logger.exception("osascript 提权启动失败")
            return False, False, tr("提权启动失败") + ": osascript"

    def activateWindow(name):
        """macOS 下通过 AppKit 强制激活前台，等价于 Windows 的 SetForegroundWindow。
        当应用处于后台时，Qt 自身的 activateWindow() 抢不到前台，故需原生调用。"""
        try:
            objc = CDLL(util.find_library("objc"))
            objc.objc_getClass.restype = c_void_p
            objc.objc_msgSend.restype = c_void_p
            objc.sel_registerName.restype = c_void_p
            NSApp = objc.objc_getClass(b"NSApplication")
            shared = objc.objc_msgSend(NSApp, objc.sel_registerName(b"sharedApplication"))
            objc.objc_msgSend(shared, objc.sel_registerName(b"activateIgnoringOtherApps:"), True)
        except Exception:
            logger.exception("macOS 激活应用失败")

    def isKeyDown(vk: int) -> bool:
        """查询虚拟键码是否处于物理按下状态（非 Windows 恒返回 False）"""
        return False

    def explorerFolder(callback):
        """非 Windows 暂不实现文件管理器目录获取，直接回调 None"""
        callback(None)

    def explorerSelected(callback):
        """非 Windows 暂不实现文件管理器选中项获取，直接回调空字符串"""
        callback("")

    def setAutoStart(enabled: bool) -> bool:
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"com.{APP_NAME.lower()}.plist"

        if enabled:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            if Interpret:
                program_args = f"<string>{sys.executable}</string>\n            <string>{app_path}</string>"
            else:
                program_args = f"<string>{app_path}</string>"
            plist_content = f"""<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0">
    <dict>
        <key>Label</key>
        <string>com.{APP_NAME.lower()}</string>
        <key>ProgramArguments</key>
        <array>
            {program_args}
        </array>
        <key>RunAtLoad</key>
        <true/>
    </dict>
    </plist>"""
            try:
                plist_path.write_text(plist_content, encoding="utf-8")
                subprocess.run(["launchctl", "load", str(plist_path)], check=False)
                return True
            except Exception:
                logger.exception("设置 macOS 开机启动失败")
                return False
        else:
            if plist_path.exists():
                try:
                    subprocess.run(["launchctl", "unload", str(plist_path)], check=False)
                    plist_path.unlink()
                    return True
                except Exception:
                    logger.exception("关闭 macOS 开机启动失败")
                    return False
            return True

    @lru_cache(maxsize=256)
    def getFileIcon(file_path: str, size: int = 128) -> QIcon:
        if file_path == "Terminal":
            for p in ["/System/Applications/Utilities/Terminal.app", "/Applications/iTerm.app"]:
                if os.path.exists(p):
                    return QFileIconProvider().icon(QFileInfo(p))
            return QIcon()
        if os.path.exists(file_path):
            return QFileIconProvider().icon(QFileInfo(file_path))
        return QIcon()

    def moveTrash(path):
        try:
            path = os.path.abspath(path)
            result = subprocess.run(
                ["osascript", "-e",
                 f'tell application "Finder" to delete POSIX file "{path}"'],
                capture_output=True, text=True
            )
            if result.returncode == 0:
                logger.info(f"{path} 成功移动到回收站")
                return True
            logger.error(f"{path} 移动到回收站失败: {result.stderr}")
        except Exception:
            logger.exception(f"{path} 移动到回收站失败")
        return False

    def setMenu(enabled: bool) -> bool:
        return True

    def isMenuRegister() -> bool:
        return True


def launchAdmin(payload_path: str, wait: bool = False) -> tuple:
    """以管理员身份运行 O 的 admin 子命令，payload_path 是父进程写好的 JSON 文件。

    源码运行时由解释器执行 o.py，参数最前面要带脚本路径；打包后 o.exe 本身就是目标，
    参数直接从子命令开始。两种排布只在这里拼，避免调用方写错。
    返回 (是否成功, 是否用户取消, 错误信息)，含义见 runAdmin。
    启动失败时删除 payload 文件；启动成功则由子进程读完删除。"""
    if Interpret:
        command = [sys.executable, app_path, "admin", payload_path]
    else:
        command = [app_path, "admin", payload_path]

    if isAdmin():
        # 已经是管理员时直接起子进程，不再走提权工具。Windows 用 runas 虽不一定再弹 UAC，
        # 但 Linux/macOS 在 root 下仍可能要求 polkit 授权，统一直接启动更稳
        ok, canceled, error = False, False, tr("提权启动失败")
        try:
            if wait:
                flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True, creationflags=flags)
                if result.returncode == 0:
                    ok, error = True, ""
                else:
                    error = tr("提权子进程退出码") + f" {result.returncode}"
            else:
                if sys.platform == "win32":
                    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
                else:
                    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                ok, error = True, ""
        except Exception:
            logger.exception("以管理员身份启动子进程失败")
    else:
        ok, canceled, error = runAdmin(command, wait=wait)
    if not ok:
        try:
            os.remove(payload_path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception(f"删除提权参数文件失败: {payload_path}")
    return ok, canceled, error
