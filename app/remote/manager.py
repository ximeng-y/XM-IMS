"""远程访问管理器：内网监听生命周期与公网连接器接入点。

- 唯一状态所有者：内网开关、实际端口、失败原因与公网连接器引用只在这里维护；
  不把锁、字典或 Uvicorn 对象交给页面与接口
- 不持有账号库、不复制认证规则：远程应用由 web 工厂的 remote 模式提供
- 内网使用独立 Uvicorn 实例与专用线程，避免在主服务器线程覆盖信号处理器；
  关闭只停止该 listener，不重启主 web/API，也不触碰数据库与同步任务
- 每次进程启动都从「关闭」开始，不读取上次的开放状态；退出时先请求公网
  连接器关闭，再停止内网监听
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import threading
import time
import urllib.parse

import uvicorn

from ..auth.access import internal_secret
from ..errors import ApiError, error_payload
from . import ingress

log = logging.getLogger(__name__)

LAN_HOST = "0.0.0.0"
LAN_START_PORT = 22889
LAN_PORT_ATTEMPTS = 20
LAN_READY_TIMEOUT = 15.0
LAN_STOP_TIMEOUT = 10.0
LAN_GRACE_TIMEOUT = 5

STATE_OFF = "off"
STATE_STARTING = "starting"
STATE_ON = "on"
STATE_FAILED = "failed"


def _target_error() -> ApiError:
    return ApiError(
        "REMOTE_TARGET_UNAVAILABLE", "远程入口没有可用的内部 API 地址", status=503,
        hint="需要启动器注入的 XM_API_BASE，或本进程真实监听端口推导出的 127.0.0.1 目标",
        user_message="远程访问暂时无法准备",
        user_hint="请通过启动器或桌面程序重新打开 XM-IMS")


def _trust_error() -> ApiError:
    return ApiError(
        "REMOTE_TRUST_UNAVAILABLE", "缺少内部入口秘密，无法安全提供远程访问", status=503,
        hint="远程模式应用依赖 XM_INTERNAL_ACCESS_SECRET 区分本机与远程入口",
        user_message="远程访问暂时无法开启",
        user_hint="请通过启动器或桌面程序重新打开 XM-IMS")


def _bind_error() -> ApiError:
    return ApiError(
        "REMOTE_LAN_BIND_FAILED", "内网端口不可用，未能开始监听", status=409,
        hint=f"从 {LAN_START_PORT} 起尝试 {LAN_PORT_ATTEMPTS} 个端口均无法绑定",
        user_message="内网访问没有开启成功",
        user_hint="请确认本机网络正常后重试")


def _start_error() -> ApiError:
    return ApiError(
        "REMOTE_LAN_START_FAILED", "内网监听没有正常启动", status=503,
        hint="Uvicorn 线程在报告就绪之前退出；查看程序日志后重试",
        user_message="内网访问没有开启成功",
        user_hint="请稍后重试；若一直如此，请重新启动程序")


def _public_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_UNAVAILABLE", "没有可用的公网连接器", status=409,
        hint="公网连接由后续组件安装；未安装时只提供内网访问",
        user_message="公网连接暂不可用",
        user_hint="当前只能使用内网访问")


def _validate_api_base(api_base: str) -> str:
    """内部目标必须是回环 HTTP(S) 地址：不由客户端 Host 或转发头决定。"""
    value = (api_base or "").strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _target_error()
    if parsed.scheme not in ("http", "https") or not parsed.hostname or not port:
        raise _target_error()
    if parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise _target_error()
    return value


def _lan_urls(port: int) -> list[str]:
    """本机实际可用的 IPv4 内网地址；不联网探测，也不用回环地址冒充手机链接。"""
    try:
        infos = socket.getaddrinfo(socket.gethostname(), port,
                                   family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError:
        return []
    seen: set[str] = set()
    urls: list[str] = []
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.IPv4Address(address)
        except ipaddress.AddressValueError:
            continue
        if ip.is_loopback or ip.is_unspecified or address in seen:
            continue
        seen.add(address)
        urls.append(f"http://{address}:{port}")
    return urls


class RemoteAccessManager:
    """内网监听与公网连接器的唯一所有者；默认没有监听、没有连接器。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._api_base: str | None = None
        self._application = None
        self._connector = None
        self._lan_state = STATE_OFF
        self._lan_port: int | None = None
        self._lan_error: dict | None = None
        self._lan_server = None
        self._lan_thread = None
        self._lan_socket = None

    # ---------- 远程应用 ----------

    def prepare_remote_application(self, api_base: str) -> str:
        """确认远程入口使用的内部 API 地址并准备远程应用。

        可重复调用：同一地址直接复用；地址变化且监听未开启时重建。
        """
        base = _validate_api_base(api_base)
        with self._lock:
            if self._application is not None and self._api_base == base:
                return base
            if self._lan_state in (STATE_STARTING, STATE_ON):
                # 监听正在使用既有应用：不热替换，避免已建立的连接中途改指向
                return self._api_base or base
            if not internal_secret():
                raise _trust_error()
            self._application = ingress.create_remote_application(base)
            self._api_base = base
        return base

    async def dispatch_remote_http(self, request: ingress.RemoteHttpRequest):
        """在进程内调用远程应用；无需先开启内网，也不另建 listener。"""
        with self._lock:
            application = self._application
        if application is None:
            raise _target_error()
        return await ingress.call_http_app(application, request)

    # ---------- 内网监听 ----------

    def set_lan_enabled(self, enabled: bool) -> dict:
        """开启或关闭内网监听；监听真正就绪后才报告已开启。"""
        with self._lock:
            if enabled:
                self._enable_locked()
            else:
                self._disable_locked()
            return self.connection_status()

    def _enable_locked(self) -> None:
        if (self._lan_state == STATE_ON and self._lan_server is not None
                and self._lan_thread is not None and self._lan_thread.is_alive()):
            return
        self._stop_lan_locked()
        self._lan_state = STATE_STARTING
        self._lan_error = None
        application = self._application
        if application is None:
            error = _target_error()
            self._lan_state = STATE_FAILED
            self._lan_error = error_payload(error)
            raise error

        sock, port = self._bind()
        if sock is None:
            error = _bind_error()
            self._lan_state = STATE_FAILED
            self._lan_error = error_payload(error)
            raise error

        config = uvicorn.Config(
            application, host=LAN_HOST, port=port, log_level="warning",
            log_config=None, access_log=False, proxy_headers=False,
            timeout_graceful_shutdown=LAN_GRACE_TIMEOUT)
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=self._serve, args=(server, sock), name="xm-remote-lan", daemon=True)
        self._lan_server, self._lan_thread, self._lan_socket = server, thread, sock
        thread.start()
        if not self._wait_started(server, thread):
            self._stop_lan_locked()
            error = _start_error()
            self._lan_state = STATE_FAILED
            self._lan_error = error_payload(error)
            raise error
        self._lan_port = port
        self._lan_state = STATE_ON

    def _disable_locked(self) -> None:
        self._stop_lan_locked()
        self._lan_state = STATE_OFF
        self._lan_error = None

    @staticmethod
    def _bind():
        """按候选端口顺序绑定 0.0.0.0 的 IPv4 地址，返回实际可用的套接字与端口。

        不设 SO_REUSEADDR：Windows 上该选项允许绑定已被占用的端口，
        会让「占用时顺延」失效。
        """
        for offset in range(LAN_PORT_ATTEMPTS):
            port = LAN_START_PORT + offset
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind((LAN_HOST, port))
                sock.listen(2048)
                sock.setblocking(False)
                return sock, port
            except OSError:
                if sock is not None:
                    sock.close()
        return None, None

    @staticmethod
    def _serve(server, sock) -> None:
        try:
            server.run(sockets=[sock])
        except Exception:
            # 线程内的异常不能终止主进程；就绪等待与状态查询会看到监听未就绪
            log.warning("远程内网监听异常结束", exc_info=True)

    @staticmethod
    def _wait_started(server, thread) -> bool:
        deadline = time.monotonic() + LAN_READY_TIMEOUT
        while time.monotonic() < deadline:
            if server.started:
                return True
            if not thread.is_alive():
                return False
            time.sleep(0.02)
        return server.started

    def _stop_lan_locked(self) -> None:
        server, thread, sock = self._lan_server, self._lan_thread, self._lan_socket
        self._lan_server, self._lan_thread, self._lan_socket = None, None, None
        self._lan_port = None
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=LAN_STOP_TIMEOUT)
            if thread.is_alive():
                # 仍有连接未结束：让 Uvicorn 立即退出，不再等待正常收尾
                server.force_exit = True
                thread.join(timeout=LAN_GRACE_TIMEOUT)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    # ---------- 公网连接器 ----------

    def attach_public_connector(self, connector) -> None:
        """接入唯一公网连接器；本模块只保存引用并组合其只读状态。"""
        with self._lock:
            self._connector = connector

    async def connect_public(self) -> None:
        connector = self._public_connector()
        await connector.connect()

    async def disconnect_public(self) -> None:
        connector = self._public_connector()
        await connector.disconnect()

    def _public_connector(self):
        with self._lock:
            connector = self._connector
        if connector is None:
            raise _public_error()
        return connector

    @staticmethod
    def _public_status(connector) -> dict:
        if connector is None:
            return {"supported": False, "enabled": False}
        try:
            snapshot = dict(connector.connection_status() or {})
        except Exception:
            log.warning("公网连接器状态读取失败", exc_info=True)
            return {"supported": True, "enabled": False}
        snapshot.setdefault("enabled", False)
        snapshot["supported"] = True
        return snapshot

    # ---------- 状态与收尾 ----------

    def connection_status(self) -> dict:
        """当前状态副本；页面与接口只能读到这份快照。"""
        with self._lock:
            state = self._lan_state
            port = self._lan_port
            error = dict(self._lan_error) if self._lan_error else None
            connector = self._connector
            prepared = self._application is not None
        enabled = state == STATE_ON
        # 主机名解析可能阻塞，放在锁外：状态快照已经取出，不因查询拖住开关
        urls = _lan_urls(port) if enabled and port else []
        return {
            "prepared": prepared,
            "lan": {
                "state": state,
                "enabled": enabled,
                "port": port if enabled else None,
                "urls": urls,
                "error": error,
            },
            "public": self._public_status(connector),
        }

    async def shutdown(self) -> None:
        """退出收尾：先请求公网连接器关闭，再停止内网监听；不动业务数据。"""
        with self._lock:
            connector = self._connector
        if connector is not None:
            try:
                await connector.shutdown()
            except Exception:
                log.warning("公网连接器关闭失败", exc_info=True)
        await asyncio.to_thread(self._shutdown_sync)

    def _shutdown_sync(self) -> None:
        with self._lock:
            self._disable_locked()
