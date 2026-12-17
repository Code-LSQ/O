"""附属服务与进程管理，由提权子进程（o admin service）执行。
    不用 Qt 定时器，直接用 time.sleep 轮询，
    主进程与子进程通过临时 JSON 文件通信：
    - 主进程写 payload 文件，子进程读完删除；
    - 子进程写状态文件（prepared/monitoring/skipped/failed），主进程轮询读取；
    - 主进程写控制文件（start/abort），子进程轮询读取后删除。
    启动前已有同名目标时不改动服务：普通启动写 skipped 交给主进程启动目标，
    launch 为 true 时本进程照常启动目标后写 skipped，均不进入监控。
    目标程序由普通权限的主进程启动，子进程只负责服务与进程管理；只有 Windows 上勾选了
    「管理员运行」时才由子进程代为启动目标，避免同一操作弹两次 UAC。

    同时提供 admin 子命令的结果文件读写辅助函数，供父进程读取真实结果。
"""

import os
import sys
import json
import time
import tempfile

from psutil import Process, process_iter, NoSuchProcess, AccessDenied

from src.api import env, fail, logger, service, tr
from src.system import isAdmin, isSystemPath, openFile

# 提权子进程写回的交接文件要换回父用户所有，否则 POSIX 下 root 以 0600 创建后父进程读不到
_handoff_owner = None

# 状态文件里的阶段、控制文件里的命令
STAGE_PREPARED = "prepared"
STAGE_MONITORING = "monitoring"
STAGE_SKIPPED = "skipped"
STAGE_FAILED = "failed"
CONTROL_START = "start"
CONTROL_ABORT = "abort"

# 轮询间隔与超时：采新进程、等主进程启动、监控存活
CHECK_INTERVAL = 0.5
START_TIMEOUT = 15.0
CONTROL_TIMEOUT = 60.0
POLL_INTERVAL = 10.0
SERVICE_DISABLE_TIMEOUT = 3
SERVICE_START_TIMEOUT = 10
SERVICE_PREPARE_MARGIN = 60.0

# 系统关键进程名单（小写），禁止终止
PROCESS_LIST = {
    "system", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "svchost.exe", "winlogon.exe", "spoolsv.exe",
    "conhost.exe", "dwm.exe", "explorer.exe", "taskhostw.exe",
    "runtimebroker.exe", "securityhealthservice.exe",
    "msmpeng.exe", "nissrv.exe",
}

# 系统关键服务名单（小写），禁止停止/修改
SERVICE_LIST = {
    "rpcss", "rpceptmapper", "dcomlaunch", "plugplay",
    "power", "gpsvc", "profsvc", "wpnsystem",
    "wdnissvc", "windefend", "sense",
}


def filterList(items: list, whitelist: set, kind: str) -> list:
    """过滤掉命中系统关键名单的项，未命中的原样返回。"""
    safe = []
    for item in items:
        key = item.strip().strip('"').lower()
        if key in whitelist:
            logger.warning(f"{kind} \"{item}\" 在系统白名单中，已跳过")
        else:
            safe.append(item)
    return safe


def serviceWaitAttempts(serviceCount: int, launch: bool) -> int:
    """父进程等待服务管理子进程准备完成的轮询次数。

    子进程逐个执行服务的禁用和启动，每个服务都可能等到子进程命令超时；
    等待时间按服务数量放宽，否则服务较多或启动较慢时父进程会先超时并放弃启动。
    额外留 SERVICE_PREPARE_MARGIN 覆盖子进程导入模块、扫描进程等开销；
    launch 为 True 时子进程还要等目标新 PID，一并计入。"""
    seconds = SERVICE_PREPARE_MARGIN + max(0, serviceCount) * (
        SERVICE_DISABLE_TIMEOUT + SERVICE_START_TIMEOUT
    )
    if launch:
        seconds += START_TIMEOUT
    return max(1, int(seconds / CHECK_INTERVAL))


def makeTempPath() -> str:
    """为一次提权子进程生成临时文件路径。

    只返回路径，不保留空文件：否则 UAC 被取消、子进程根本没启动时，
    父进程会把空文件误当成“子进程已写回结果”。"""
    fd, path = tempfile.mkstemp(prefix="o-admin-", suffix=".json")
    os.close(fd)
    os.remove(path)
    return path


def makeResultPath() -> str:
    """为 Link 插件的单次提权操作生成结果文件路径。"""
    return makeTempPath()


def applyHandoffOwner(path: str) -> bool:
    """把子进程写出的交接文件交还给创建 payload 的用户。

    父进程是普通用户、提权子进程是 root 时，mkstemp 创建的 0600 文件若保持
    root 所有，父进程连状态都读不到。写盘完成后再 chown 回 payload 的所有者。"""
    if _handoff_owner is None:
        return True
    try:
        os.chown(path, *_handoff_owner)
        return True
    except OSError:
        logger.exception(f"设置交接文件所有者失败: {path}")
        return False


def isHandoffPath(path: str, root=None) -> bool:
    """判断路径是否为 admin 交接文件。

    root 为要限制的目录，默认系统临时目录；提权子进程可能以其他用户启动，
    tempfile.gettempdir() 与父进程不同，故调用方可以传入 payload 所在目录。
    只接受 root 内、名称符合 o-admin-*.json 的路径，并用 realpath 防止
    目录中的符号链接把读写引到 root 之外。"""
    if not isinstance(path, str) or not path or os.path.islink(path):
        return False
    root_dir = root or tempfile.gettempdir()
    temp_root = os.path.normcase(os.path.realpath(root_dir))
    real_path = os.path.normcase(os.path.realpath(path))
    try:
        if os.path.commonpath([temp_root, real_path]) != temp_root:
            return False
    except ValueError:
        return False
    name = os.path.basename(real_path)
    return name.startswith("o-admin-") and name.endswith(".json")


def validHandoffPaths(payload_path: str, payload: dict) -> bool:
    """校验 payload 声明的 result/status/control 都与 payload 同目录且文件名符合交接规则。"""
    base_dir = os.path.dirname(os.path.realpath(payload_path))
    base_key = os.path.normcase(base_dir)
    for key in ("result", "status", "control"):
        value = payload.get(key)
        if value is None:
            continue
        if not isHandoffPath(value, base_dir):
            return False
        if os.path.normcase(os.path.dirname(os.path.realpath(value))) != base_key:
            return False
    return True


def writeJson(path: str, data) -> bool:
    """先写同目录的临时文件再原子替换，避免轮询时读到写了一半的 JSON。

    未提供路径时忽略。"""
    if not path:
        return False
    directory = os.path.dirname(path) or "."
    temp = ""
    try:
        # 用 mkstemp 创建 0600 的临时文件：payload 里可能含临时环境变量等敏感内容
        fd, temp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".part", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        for _ in range(3):
            try:
                os.replace(temp, path)
                temp = ""
                if not applyHandoffOwner(path):
                    return False
                return True
            except PermissionError:
                # 父进程正短暂地读这个文件时，Windows 上替换可能拿到共享冲突，稍后重试
                time.sleep(0.05)
        logger.error(f"写入临时文件失败: {path}")
        return False
    except Exception:
        logger.exception(f"写入临时文件失败: {path}")
        return False
    finally:
        if temp:
            removeFile(temp)


def removeFile(path: str):
    """删除临时文件，路径为空或文件不存在时忽略。"""
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception(f"删除临时文件失败: {path}")


def writeResult(path: str, ok: bool, error: str = ""):
    """子进程把执行结果写入结果文件。"""
    writeJson(path, {"ok": bool(ok), "error": str(error or "")})


def readResult(path: str):
    """读取并删除子进程写回的结果；文件尚未出现返回 None。

    返回 (是否成功, 错误信息)；文件存在但读取或解析失败也视为失败并删掉，
    避免父进程一直轮询同一份坏文件。"""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.exception(f"读取提权结果失败: {path}")
        removeFile(path)
        return False, tr("读取提权结果失败") + f": {e}"
    removeFile(path)
    if not isinstance(data, dict):
        return False, tr("提权结果格式错误")
    return bool(data.get("ok")), str(data.get("error") or "")


def writeStatus(path: str, stage: str, error: str = "") -> bool:
    """子进程把服务管理所处阶段写入状态文件。"""
    return writeJson(path, {"stage": stage, "error": str(error or "")})


def readStatus(path: str):
    """读取状态文件但不删除；文件不存在返回 None，坏文件当失败处理。"""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except PermissionError:
        return None
    except Exception as e:
        logger.exception(f"读取服务状态失败: {path}")
        removeFile(path)
        return {"stage": STAGE_FAILED, "error": tr("读取服务状态失败") + f": {e}"}
    if not isinstance(data, dict):
        removeFile(path)
        return {"stage": STAGE_FAILED, "error": tr("服务状态格式错误")}
    return data


def writeControl(path: str, command: str) -> bool:
    """主进程把启动/放弃命令写入控制文件。"""
    return writeJson(path, {"command": command})


def readControl(path: str) -> str:
    """读取控制文件里的命令，不存在或无法解析时返回空串。"""
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return ""
    except PermissionError:
        return ""
    except Exception:
        logger.exception(f"读取控制文件失败: {path}")
        removeFile(path)
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("command") or "")


def reportFailure(payload: dict, message: str, root=None):
    """按 payload 里给定的文件路径报告失败，兼容 Link 的结果文件和服务的状态文件。"""
    result_path = payload.get("result", "")
    if isinstance(result_path, str) and isHandoffPath(result_path, root):
        writeResult(result_path, False, message)
    status_path = payload.get("status", "")
    if isinstance(status_path, str) and isHandoffPath(status_path, root):
        writeStatus(status_path, STAGE_FAILED, message)


def servicePids(names: list) -> set:
    """收集当前所有名称命中 names 的进程 PID（名称比较不区分大小写）

    psutil 在部分进程上会抛 AccessDenied（如系统保护的进程），逐个 try 掉即可 ——
    这里只做采集，拿不到就跳过，不影响其余进程。"""
    targets = {n.strip().strip('"').lower() for n in names if n.strip()}
    if not targets:
        return set()
    found = set()
    for proc in process_iter(['pid', 'name']):
        try:
            if proc.info['name'] and proc.info['name'].lower() in targets:
                found.add(proc.info['pid'])
        except (NoSuchProcess, AccessDenied):
            pass
    return found


def formatPids(pids: set) -> str:
    """把 PID 集合格式化为日志可读文本，空集显示“无”"""
    if not pids:
        return "无"
    return ", ".join(str(pid) for pid in sorted(pids))


def stopServices(services: list):
    """停止启动失败或取消时已经启动的服务，避免留下运行中的服务。"""
    if services:
        service(services, "stop", 10)


def launchTarget(info: dict, path: str, cwd: str):
    """由提权子进程启动目标，临时注入本次的临时环境变量。

    Windows 勾选「管理员运行」时目标需要提权，故由子进程代为启动；
    启动前已有同名目标时也走这里，保证目标仍被启动、只是不做服务管理。
    启动异常交给调用方处理。
    目标固定按「文件」类型、open 操作启动，等价于 main.runTool 里 TYPES["文件"]
    的分发，故直接调用 openFile；不在本模块导入 main，避免提权子进程与主窗口形成导入环。"""
    env_vars = info.get("env")
    if not isinstance(env_vars, dict):
        env_vars = {}
    with env.tempEnv(env_vars):
        openFile(path, cwd, info.get("args", ""), info.get("mode"), "open")


def waitControl(path: str, timeout: float = CONTROL_TIMEOUT) -> str:
    """等待主进程写入 start/abort，读到后删除控制文件并返回命令。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        command = readControl(path)
        if command:
            removeFile(path)
            return command
        time.sleep(CHECK_INTERVAL)
    return ""


def waitTargetPids(names: list, before_pids: set, timeout: float = START_TIMEOUT) -> set:
    """按名称轮询目标进程的新 PID；超时仍没有则返回空集。"""
    deadline = time.monotonic() + timeout
    while True:
        new_pids = servicePids(names) - before_pids
        if new_pids:
            return new_pids
        if time.monotonic() >= deadline:
            return set()
        time.sleep(CHECK_INTERVAL)


class ServiceProcess:
    """监控主进程退出后自动清理附属进程和服务。

    本类只在提权子进程（o admin service）里使用，而子进程本来就该一直活到主程序退出
    并完成清理，所以监控直接跑在调用线程里，不再另起线程。原先挂在 GUI 侧时用 Qt 定时器
    是为了不卡界面；搬进子进程后这层异步没必要，守护线程还会随子进程退出被直接终止。"""

    def __init__(self, process_names: list, service_names: list):
        self.process_names = process_names
        self.service_names = service_names
        self.monitored_pids: set = set()
        self._cleaned_up = False

    def monitor(self, pids: set):
        """阻塞监控指定 PID，全部退出后清理并返回"""
        self.monitored_pids = set(pids)
        logger.info(f"开始监控 {len(self.monitored_pids)} 个进程: {formatPids(self.monitored_pids)}")
        while self.monitored_pids:
            alive = set()
            for pid in self.monitored_pids:
                try:
                    if Process(pid).is_running():
                        alive.add(pid)
                except (NoSuchProcess, AccessDenied):
                    pass
            self.monitored_pids = alive
            if not alive:
                logger.info("主进程已退出，开始清理")
                self._cleanup()
                return
            logger.info(f"监控中，进程仍存活: {formatPids(alive)}")
            time.sleep(POLL_INTERVAL)

    def _cleanup(self):
        """终止附属进程并停止服务。监控已经阻塞在调用线程里，直接做阻塞操作即可"""
        if self._cleaned_up:
            return
        self._cleaned_up = True

        target_names = [n.strip().strip('"').lower() for n in self.process_names]
        targets = {}
        try:
            for proc in process_iter(['pid', 'name']):
                try:
                    if proc.info['name'] and proc.info['name'].lower() in target_names:
                        targets.setdefault(proc.info['name'].lower(), []).append(proc.info['pid'])
                except (NoSuchProcess, AccessDenied):
                    pass
        except Exception:
            logger.exception("遍历进程时出错")

        for name, pids in targets.items():
            for pid in pids:
                try:
                    proc = Process(pid)
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
                    logger.info(f"已终止进程: {name} (PID {pid})")
                except (NoSuchProcess, AccessDenied):
                    pass

        service(self.service_names, "stop", 10)
        process_text = ", ".join(self.process_names) if self.process_names else "无"
        service_text = ", ".join(self.service_names) if self.service_names else "无"
        logger.info(f"附属清理完成: 进程={process_text}, 服务={service_text}")


def startService(info: dict) -> bool:
    """服务/进程管理的完整流程，跑在提权子进程里。

    info 字段：services（列表）、process（列表）、path/cwd/args/mode（主程序启动参数）、
    env（本次启动的临时环境变量）、status/control（状态与控制文件路径）、
    launch（是否由本进程代为启动目标；仅 Windows 且勾选管理员运行时为 true）。
    先按进程名检查是否已有同名目标；有则不修改服务，写 skipped 后结束（launch 为 true 时
    仍由本进程启动目标）。否则再禁用、启动服务并采基线 PID；普通情况写 prepared 后等
    主进程启动目标并写 start/abort，再由本进程按进程名采新 PID、监控到目标退出；
    launch 为 true 时由本进程自己启动目标。
    本函数会一直阻塞到主程序退出并完成清理，o admin service 子进程就靠它撑住。

    管理员身份由 runAdminChild 入口统一校验，这里不再重复检查。
    """
    status_path = info.get("status", "")
    if not isinstance(status_path, str):
        status_path = ""
    control_path = info.get("control", "")
    if not isinstance(control_path, str):
        control_path = ""
    services = info.get("services") or []
    process_names = info.get("process") or []

    # 父进程已过滤过一次，这里再校验：admin 子命令可被直接调用，不能信任命令行里的名单
    safe_services = filterList(services, SERVICE_LIST, "服务")
    safe_process = filterList(process_names, PROCESS_LIST, "进程")
    if len(safe_services) != len(services) or len(safe_process) != len(process_names):
        message = tr("服务/进程名单包含系统关键项，拒绝执行")
        logger.error(message)
        writeStatus(status_path, STAGE_FAILED, message)
        return False

    path = info.get("path", "")
    if not path:
        message = tr("附属服务管理缺少主程序路径")
        logger.error(message)
        writeStatus(status_path, STAGE_FAILED, message)
        return False
    path = os.path.abspath(os.path.expandvars(path))
    cwd = info.get("cwd", "")
    cwd = os.path.abspath(os.path.expandvars(cwd)) if cwd else ""

    launch = bool(info.get("launch"))
    basename = path.replace("/", "\\").rsplit("\\", 1)[-1]
    before_pids = servicePids([basename])
    logger.info(f"启动前同名进程: {formatPids(before_pids)}")

    if before_pids:
        # 已有实例时完全不碰服务：若先 disable/start 再判定已运行，这些改动就没有人负责清理了
        logger.info(f"启动前已有同名目标，跳过服务管理: {path}, PID: {formatPids(before_pids)}")
        if launch:
            try:
                launchTarget(info, path, cwd)
            except Exception as e:
                logger.exception("主程序启动失败")
                writeStatus(status_path, STAGE_FAILED, tr("启动失败") + f": {e}")
                return False
            logger.info(f"主程序已启动: {path}")
        writeStatus(status_path, STAGE_SKIPPED)
        return True

    if services:
        service(services, "disable", SERVICE_DISABLE_TIMEOUT)
        service(services, "start", SERVICE_START_TIMEOUT)

    if launch:
        # 目标本身要求管理员权限，复用这次提权，避免再弹一次 UAC
        try:
            launchTarget(info, path, cwd)
        except Exception as e:
            logger.exception("主程序启动失败")
            stopServices(services)
            writeStatus(status_path, STAGE_FAILED, tr("启动失败") + f": {e}")
            return False
        logger.info(f"主程序已启动: {path}")
    else:
        if not writeStatus(status_path, STAGE_PREPARED):
            stopServices(services)
            return False
        command = waitControl(control_path)
        if command != CONTROL_START:
            message = tr("用户取消启动") if command == CONTROL_ABORT else tr("等待主进程启动超时")
            logger.info(f"{message}: {path}")
            stopServices(services)
            writeStatus(status_path, STAGE_FAILED, message)
            return False

    new_pids = waitTargetPids([basename], before_pids)
    if not new_pids:
        message = tr("未检测到新启动的进程")
        logger.warning(f"{message}: {path}")
        stopServices(services)
        writeStatus(status_path, STAGE_FAILED, message)
        return False

    logger.info(f"检测到 {len(new_pids)} 个新进程: {formatPids(new_pids)}")
    writeStatus(status_path, STAGE_MONITORING)
    ServiceProcess(process_names, services).monitor(new_pids)
    return True


def createLink(info: dict) -> bool:
    """创建一个符号链接，跑在提权子进程里。

    info 字段：target、link、is_dir、result（结果文件路径）。
    只做符号链接本身这一件事 —— 文件移动、校验、回滚仍由 O（普通权限）自己完成。
    校验在子进程里再做一遍：admin 子命令可被直接调用，不能只依赖插件侧的检查。

    为什么单独提权这一小步而不是整个 runLink：移动文件不需要管理员，把它一起塞进来，
    等于为了 os.symlink 把用户的整个目录操作都放到管理员上下文里跑，权限面没必要地放大。
    """
    result_path = info.get("result", "")
    if not isinstance(result_path, str):
        result_path = ""
    link = info.get("link", "")
    target = info.get("target", "")
    if not link or not target:
        message = tr("符号链接操作缺少路径")
        logger.error(message)
        writeResult(result_path, False, message)
        return False
    if isSystemPath(link) or isSystemPath(target):
        message = tr("路径涉及系统目录，禁止操作")
        logger.error(f"{message}: {link} -> {target}")
        writeResult(result_path, False, message)
        return False

    try:
        if sys.platform == "win32":
            os.symlink(target, link, target_is_directory=bool(info.get("is_dir")))
        else:
            os.symlink(target, link)
        logger.info(f"创建符号链接: {link} -> {target}")
        writeResult(result_path, True)
        return True
    except OSError as e:
        logger.exception(f"符号链接操作失败: {link} -> {target}")
        writeResult(result_path, False, str(e))
        return False


def runAdminChild(argv) -> int:
    """o admin 的分发入口：参数是一个 payload 文件路径，按 action 字段分流。

    参数是父进程写好的 payload 文件路径，而不是 JSON 字符串：临时环境变量等敏感内容
    不放在命令行里，也避免撞上 Windows 的命令行长度限制。文件读完立刻删除。
    分发写在 cli.py 里，本函数只承担 service 与 link 两个动作的解析。

    动作结果会写入 payload 的 result/status 指定文件，供父进程读取真实错误原因；
    这里也再次校验管理员身份与结果文件参数，不能完全信任调用方。"""
    global _handoff_owner
    _handoff_owner = None

    if not argv:
        return fail("admin_required", "admin requires a JSON payload file")

    payload_path = argv[0]
    payload_dir = os.path.dirname(os.path.realpath(payload_path))
    if not isHandoffPath(payload_path, payload_dir):
        logger.error(f"admin 参数文件路径不合法: {payload_path}")
        return fail("bad_payload", "payload path is not an O temp file")
    owner = None
    if os.name == "posix":
        try:
            st = os.stat(payload_path)
            # 只有提权后换了 UID 才需要把文件交还，避免以普通身份调用时无谓 chown
            if st.st_uid != os.geteuid():
                owner = (st.st_uid, st.st_gid)
        except OSError:
            logger.exception(f"读取提权参数文件所有者失败: {payload_path}")
    try:
        try:
            with open(payload_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception:
            logger.exception(f"admin 参数文件无法读取: {payload_path}")
            return fail("bad_payload", "payload is not valid JSON")
        if not isinstance(payload, dict):
            logger.error("admin 参数不是 JSON 对象")
            return fail("bad_payload", "payload is not a JSON object")
        if not validHandoffPaths(payload_path, payload):
            logger.error("admin 参数包含非法临时文件路径")
            return fail("bad_payload", "payload contains invalid temp paths")
    finally:
        removeFile(payload_path)
        _handoff_owner = owner

    if not isAdmin():
        logger.error("拒绝以非管理员身份执行 admin 动作")
        reportFailure(payload, tr("需要管理员权限"), payload_dir)
        return fail("admin_required", "admin action requires administrator privileges")

    action = payload.get("action")
    try:
        if action == "service":
            ok = startService(payload)
        elif action == "link":
            ok = createLink(payload)
        else:
            reportFailure(payload, tr("未知的 admin 动作") + f": {action}", payload_dir)
            return fail("unknown_action", action or "")
        return 0 if ok else 1
    except Exception as e:
        logger.exception("admin 动作执行失败")
        reportFailure(payload, str(e), payload_dir)
        return fail("admin_failed", str(e))
