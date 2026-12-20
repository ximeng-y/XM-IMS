"""公网连接器：主机主动握手、控制轮询、心跳、HTTP 转发与自动重连。

- 唯一状态所有者：enabled、status、public_url、last_error、会话与网络任务都在
  本模块维护；manager 只读取 connection_status 快照，不直接改私有状态
- session_id、session_token 与解密后的 Key 只在内存；任何状态快照都不返回
- 每次程序启动保持 closed/enabled=false，只有用户确认连接才解密并发送 Key
- 业务请求不阻塞 poll/ack：poll 读取批次后异步确认心跳并入队，8 个业务任务
  执行分派，小响应经微批协程合并回传、大响应直通上传；提交失败只重传不重执行
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import threading
import time
from dataclasses import dataclass, field

from ..errors import ApiError, error_payload
from . import relay_protocol, secrets, settings
from .ingress import RemoteHttpResponse
from .relay_protocol import ProtocolError
from .transport import RelayResponseError, RelayTransport, TransportError

log = logging.getLogger(__name__)

STATUS_CLOSED = "closed"
STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_DISCONNECTED = "disconnected"
STATUS_KEY_REJECTED = "key_rejected"

RECONNECT_DELAY = 5.0
BUSINESS_CONCURRENCY = 8
HANDSHAKE_TIMEOUT = 15.0
CONTROL_TIMEOUT = 20.0
POLL_TIMEOUT = relay_protocol.POLL_WAIT_SECONDS + 10.0
RESULTS_TIMEOUT = 60.0
DISCONNECT_TIMEOUT = 5.0

RESULT_BATCH_ITEM_LIMIT_BYTES = 256 * 1024  # 单条估算超过 256 KiB 视为大响应，直通并发上传
RESULT_BATCH_MAX_ITEMS = 16  # 单批最多合并结果条数
RESULT_BATCH_MAX_BYTES = 4 * 1024 * 1024  # 单批估算 JSON 体积上限（远低于中继 32 MiB 限制）
RESULT_BATCH_WAIT_SECONDS = 0.008  # 并发小响应最长汇聚窗口（8ms）
RESULT_FLUSHER_COUNT = 2  # 微批发送协程数


def _estimate_wire_bytes(wire: dict) -> int:
    """快速估算单条响应编码后的 JSON 字节数，避免提前序列化。"""
    size = 256 + len(wire.get("id", "")) + len(wire.get("body_base64", ""))
    for name, value in wire.get("headers", ()):
        size += len(name) + len(value) + 8
    return size


def _config_missing_error(message: str, user_hint: str) -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_CONFIG_INCOMPLETE", message, status=400,
        hint="先 PUT /api/v1/remote/public/config 保存公网地址与连接 Key",
        user_message="请填写公网地址和连接 Key",
        user_hint=user_hint)


def _address_invalid_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_ADDRESS_INVALID", "已保存的公网地址格式不合法", status=400,
        hint="地址必须是 http(s) origin，可为域名或 IP 加可选端口，不接受路径、query、fragment 或凭证",
        user_message="公网地址格式不正确",
        user_hint="填写域名或 IP（可带端口），例如 https://relay.example.com 或 203.0.113.10:8080")


def _key_unreadable_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_KEY_UNREADABLE", "已保存的公网连接 Key 无法解密", status=400,
        hint="当前 Windows 用户无法用 DPAPI 解密旧密文；重新填写 Key 即可覆盖，无需先还原旧 Key",
        user_message="无法读取已保存的连接 Key",
        user_hint="请重新填写连接 Key，再点击确认连接")


def _key_rejected_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_KEY_REJECTED", "中继拒绝公网连接 Key", status=400,
        hint="握手返回 401 KEY_REJECTED；确认 Key 后重新发起连接",
        user_message="连接 Key 不正确",
        user_hint="请核对 VPS 上设置的 Key，重新填写后点击确认连接")


def _session_busy_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_SESSION_BUSY", "中继已有其他活动主机", status=409,
        hint="握手返回 409 SESSION_BUSY；同一中继同时只允许一台主机，不抢占已有会话",
        user_message="已有其他主机连接到这个中继",
        user_hint="同一中继同时只允许一台主机；请先在另一台主机断开，本次会继续等待")


def _connect_failed_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_CONNECT_FAILED", "无法连接公网中继", status=503,
        hint="握手连接失败或超时；请检查公网地址、端口、网络与中继服务",
        user_message="无法连接到公网中继",
        user_hint="请检查公网地址、网络与端口后重试")


def _unavailable_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_UNAVAILABLE", "中继服务暂不可用", status=503,
        hint="握手返回 503 KEY_UNAVAILABLE；中继 Key 文件不可用或服务正在退出",
        user_message="公网中继暂时不可用",
        user_hint="请稍后重试；若一直如此，请检查 VPS 上的中继服务")


def _protocol_error(message: str) -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_PROTOCOL_ERROR", message, status=502,
        hint="握手响应缺少有效 session_id/session_token/public_url 或时间参数不是 60/30 秒",
        user_message="公网中继响应异常",
        user_hint="请确认公网地址指向 XM-IMS 中继服务")


def _cancelled_error() -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_CONNECT_CANCELLED", "公网连接操作已取消", status=409,
        hint="连接过程中用户关闭了公网开关或程序退出",
        user_message="公网连接已取消",
        user_hint="如需使用，请重新点击确认连接")


def _session_lost_error(reason: str, detail: str | None = None) -> ApiError:
    return ApiError(
        "REMOTE_PUBLIC_DISCONNECTED", f"公网会话中断：{reason}", status=503,
        hint=detail or "控制连接断开、服务会话失效或心跳超时；等待自动重新握手",
        user_message="公网连接已断开",
        user_hint="正在尝试重新连接")


def _timeout_response() -> RemoteHttpResponse:
    body = b'{"code":"BUSINESS_TIMEOUT","message":"\xe4\xb8\x9a\xe5\x8a\xa1\xe5\xa4\x84\xe7\x90\x86\xe8\xb6\x85\xe6\x97\xb6"}'
    return RemoteHttpResponse(
        504, ((b"content-type", b"application/json; charset=utf-8"),), body)


def _internal_error_response() -> RemoteHttpResponse:
    body = b'{"code":"INTERNAL_ERROR","message":"\xe5\x86\x85\xe9\x83\xa8\xe9\x94\x99\xe8\xaf\xaf"}'
    return RemoteHttpResponse(
        500, ((b"content-type", b"application/json; charset=utf-8"),), body)


class _ConnectProblem(Exception):
    """一次握手失败：api 供用户错误，retry 决定是否等待自动重试。"""

    def __init__(self, api: ApiError, *, retry: bool, state: str):
        self.api = api
        self.retry = retry
        self.state = state
        super().__init__(api.code)


class _SessionLost(Exception):
    def __init__(self, api: ApiError):
        self.api = api
        super().__init__(api.code)


@dataclass
class _Session:
    session_id: str
    token: str
    public_url: str
    address: str
    transport: RelayTransport
    heartbeat_due: float
    heartbeat_timeout: float
    heartbeat_event: asyncio.Event = field(default_factory=asyncio.Event)
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    abort_error: _SessionLost | None = None
    ack_tasks: set[asyncio.Task] = field(default_factory=set)
    result_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    result_collect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    result_carry: tuple[dict, int] | None = None
    inflight_requests: int = 0


class PublicConnector:
    """#124 公网连接器合同的实现；默认关闭且不启动任何后台任务。"""

    def __init__(self, dispatch):
        self._dispatch = dispatch
        self._lock = threading.RLock()
        self._op_lock = asyncio.Lock()
        self._enabled = False
        self._status = STATUS_CLOSED
        self._public_url: str | None = None
        self._last_error: dict | None = None
        self._address: str | None = None
        self._key: str | None = None
        self._session: _Session | None = None
        self._supervisor: asyncio.Task | None = None
        self._generation = 0

    # ---------- 状态快照 ----------

    def connection_status(self) -> dict:
        with self._lock:
            return {
                "enabled": self._enabled,
                "status": self._status,
                "public_url": self._public_url,
                "last_error": dict(self._last_error) if self._last_error else None,
            }

    def _is_active_locked(self, generation: int) -> bool:
        return self._enabled and generation == self._generation

    def _is_active(self, generation: int) -> bool:
        with self._lock:
            return self._is_active_locked(generation)

    def _update_state(self, status: str, *, public_url: str | None,
                      last_error: ApiError | None) -> None:
        payload = error_payload(last_error) if last_error is not None else None
        with self._lock:
            self._status = status
            self._public_url = public_url
            self._last_error = payload

    # ---------- 配置读取与密钥解密 ----------

    def _load_connect_config(self) -> tuple[str, str]:
        saved = settings.load_settings()
        raw_address = saved["address"]
        if not raw_address:
            raise _config_missing_error(
                "公网地址尚未配置", "填写公网地址和 VPS 上设置的 Key 后点击确认连接")
        try:
            address = settings.normalize_public_address(raw_address)
        except settings.AddressError:
            raise _address_invalid_error()
        protected = saved["protected_key"]
        if not protected:
            raise _config_missing_error(
                "公网连接 Key 尚未保存", "填写 VPS 上设置的 Key 后点击确认连接")
        try:
            ciphertext = base64.b64decode(protected.encode("ascii"), validate=True)
            key = secrets.unprotect(ciphertext)
        except (ValueError, UnicodeError, binascii.Error, secrets.SecretError):
            raise _key_unreadable_error()
        if not key:
            raise _config_missing_error(
                "公网连接 Key 为空", "重新填写 VPS 上设置的 Key 后点击确认连接")
        return address, key

    # ---------- 对外生命周期 ----------

    async def connect(self) -> None:
        async with self._op_lock:
            address, key = self._load_connect_config()
            with self._lock:
                if (self._enabled and self._status == STATUS_CONNECTED
                        and self._address == address and self._key == key):
                    return
            # 旧连接或重试先停止；发送 disconnect 可立即释放中继占用
            await self._stop(send_disconnect=True)
            with self._lock:
                self._generation += 1
                generation = self._generation
                self._enabled = True
                self._status = STATUS_CONNECTING
                self._public_url = None
                self._last_error = None
                self._address = address
                self._key = key
            first = asyncio.get_running_loop().create_future()
            supervisor = asyncio.create_task(self._supervise(generation, first))
            with self._lock:
                self._supervisor = supervisor
        # 首次握手结果在锁外等待：关闭操作可取得操作锁并取消该任务
        problem = await first
        if problem is not None:
            raise problem.api

    async def disconnect(self) -> None:
        async with self._op_lock:
            await self._stop(send_disconnect=True)

    async def shutdown(self) -> None:
        async with self._op_lock:
            await self._stop(send_disconnect=True)

    async def _stop(self, *, send_disconnect: bool) -> None:
        with self._lock:
            self._enabled = False
            self._generation += 1
            self._status = STATUS_CLOSED
            self._public_url = None
            self._last_error = None
            supervisor = self._supervisor
            self._supervisor = None
            session = self._session
            self._session = None
            notify = (session.address, session.token) if (
                send_disconnect and session is not None) else None
            self._address = None
            self._key = None
        if supervisor is not None:
            supervisor.cancel()
            await asyncio.gather(supervisor, return_exceptions=True)
        if session is not None:
            session.transport.close()
        if notify is not None:
            await self._notify_disconnect(*notify)

    async def _notify_disconnect(self, address: str, token: str) -> None:
        transport = None
        try:
            transport = RelayTransport(address)
            await transport.request(
                "POST", "/disconnect", {}, token=token, timeout=DISCONNECT_TIMEOUT)
        except Exception:
            # 网络不可达时本地已完成关闭，由服务端按既定超时清理会话
            pass
        finally:
            if transport is not None:
                transport.close()

    # ---------- 握手与重连监督 ----------

    @staticmethod
    def _finish_first(future, problem) -> None:
        if future is not None and not future.done():
            future.set_result(problem)

    async def _supervise(self, generation: int, first) -> None:
        pending_first = True
        try:
            while self._is_active(generation):
                try:
                    session = await self._handshake()
                except _ConnectProblem as problem:
                    if pending_first:
                        self._finish_first(first, problem)
                        pending_first = False
                    if not problem.retry:
                        # Key 被拒绝：停止自动尝试，等待 root 更新 Key 并确认
                        self._update_state(
                            problem.state, public_url=None, last_error=problem.api)
                        return
                    if not self._is_active(generation):
                        return
                    self._update_state(
                        STATUS_DISCONNECTED, public_url=None, last_error=problem.api)
                    if not await self._sleep_retry(generation):
                        return
                    continue
                with self._lock:
                    if not self._is_active_locked(generation):
                        session.transport.close()
                        if pending_first:
                            self._finish_first(
                                first, _ConnectProblem(
                                    _cancelled_error(), retry=False, state=STATUS_CLOSED))
                        return
                    self._session = session
                    self._status = STATUS_CONNECTED
                    self._public_url = session.public_url
                    self._last_error = None
                if pending_first:
                    self._finish_first(first, None)
                    pending_first = False
                try:
                    lost = await self._run_session(session, generation)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("公网会话任务异常结束", exc_info=True)
                    lost = _SessionLost(_session_lost_error("session_error"))
                if not self._is_active(generation):
                    return
                self._update_state(
                    STATUS_DISCONNECTED, public_url=None,
                    last_error=lost.api if lost is not None else _session_lost_error("connection_lost"))
                if not await self._sleep_retry(generation):
                    return
        except asyncio.CancelledError:
            raise
        finally:
            if pending_first:
                self._finish_first(
                    first, _ConnectProblem(
                        _cancelled_error(), retry=False, state=STATUS_CLOSED))

    async def _sleep_retry(self, generation: int) -> bool:
        try:
            await asyncio.sleep(RECONNECT_DELAY)
        except asyncio.CancelledError:
            raise
        return self._is_active(generation)

    async def _handshake(self) -> _Session:
        with self._lock:
            address = self._address
            key = self._key
        if not address or not key:
            raise _ConnectProblem(_cancelled_error(), retry=False, state=STATUS_CLOSED)
        try:
            transport = RelayTransport(address)
        except TransportError:
            raise _ConnectProblem(_connect_failed_error(), retry=True, state=STATUS_DISCONNECTED)
        ok = False
        try:
            try:
                data = await transport.request(
                    "POST", "/handshake",
                    {"key": key, "protocol_version": relay_protocol.PROTOCOL_VERSION},
                    timeout=HANDSHAKE_TIMEOUT)
                parsed = relay_protocol.parse_handshake(data)
            except RelayResponseError as exc:
                if exc.status == 401 or exc.code == "KEY_REJECTED":
                    raise _ConnectProblem(
                        _key_rejected_error(), retry=False, state=STATUS_KEY_REJECTED)
                if exc.status == 409 or exc.code == "SESSION_BUSY":
                    raise _ConnectProblem(
                        _session_busy_error(), retry=True, state=STATUS_DISCONNECTED)
                if exc.code == "KEY_UNAVAILABLE":
                    raise _ConnectProblem(
                        _unavailable_error(), retry=True, state=STATUS_DISCONNECTED)
                if exc.status == 400:
                    raise _ConnectProblem(
                        _protocol_error("中继拒绝握手请求"), retry=True, state=STATUS_DISCONNECTED)
                raise _ConnectProblem(
                    _connect_failed_error(), retry=True, state=STATUS_DISCONNECTED)
            except TransportError:
                raise _ConnectProblem(
                    _connect_failed_error(), retry=True, state=STATUS_DISCONNECTED)
            except ProtocolError:
                raise _ConnectProblem(
                    _protocol_error("中继握手响应不符合协议"), retry=True,
                    state=STATUS_DISCONNECTED)
            now = time.monotonic()
            session = _Session(
                session_id=parsed["session_id"],
                token=parsed["session_token"],
                public_url=parsed["public_url"],
                address=address,
                transport=transport,
                heartbeat_due=now + parsed["next_heartbeat_in"],
                heartbeat_timeout=float(parsed["heartbeat_timeout"]),
            )
            ok = True
            return session
        finally:
            if not ok:
                transport.close()

    # ---------- 会话任务 ----------

    async def _run_session(self, session: _Session, generation: int) -> _SessionLost | None:
        poll_task = asyncio.create_task(self._poll_loop(session))
        monitor_task = asyncio.create_task(self._heartbeat_monitor(session))
        abort_task = asyncio.create_task(session.abort_event.wait())
        workers = [asyncio.create_task(self._worker(session))
                   for _ in range(BUSINESS_CONCURRENCY)]
        flushers = [asyncio.create_task(self._result_flusher(session))
                    for _ in range(RESULT_FLUSHER_COUNT)]
        watch = (poll_task, monitor_task, abort_task)
        try:
            done, _ = await asyncio.wait(set(watch), return_when=asyncio.FIRST_COMPLETED)
            lost = None
            for task in done:
                if task is abort_task:
                    lost = session.abort_error
                elif task.cancelled():
                    lost = _SessionLost(_session_lost_error("connection_lost"))
                else:
                    exc = task.exception()
                    if isinstance(exc, _SessionLost):
                        lost = exc
                    elif exc is not None:
                        log.warning("公网控制任务异常：%s", type(exc).__name__)
                        lost = _SessionLost(_session_lost_error("connection_lost"))
                    else:
                        lost = _SessionLost(_session_lost_error("connection_lost"))
            if session.abort_error is not None:
                lost = session.abort_error
            return lost or _SessionLost(_session_lost_error("connection_lost"))
        finally:
            all_tasks = list(watch) + workers + flushers + list(session.ack_tasks)
            for task in all_tasks:
                task.cancel()
            await asyncio.gather(*all_tasks, return_exceptions=True)
            session.transport.close()
            with self._lock:
                if self._session is session:
                    self._session = None

    async def _poll_loop(self, session: _Session) -> None:
        while True:
            try:
                data = await session.transport.request(
                    "GET", "/poll", token=session.token, timeout=POLL_TIMEOUT)
            except RelayResponseError as exc:
                raise _SessionLost(_session_lost_error(
                    "control_error", f"poll 返回 {exc.status} {exc.code}"))
            except TransportError:
                raise _SessionLost(_session_lost_error(
                    "connection_lost", "控制 poll 连接中断"))
            try:
                messages = relay_protocol.parse_poll(data)
                # 先同步更新心跳期限并异步发出确认，不阻塞同批业务入队与下轮 poll
                for message in messages:
                    if message.get("type") != "heartbeat":
                        continue
                    heartbeat_id, next_in = relay_protocol.parse_heartbeat(message)
                    received_at = time.monotonic()
                    session.heartbeat_due = received_at + next_in
                    session.heartbeat_event.set()
                    task = asyncio.create_task(self._ack_async(session, heartbeat_id))
                    session.ack_tasks.add(task)
                    task.add_done_callback(session.ack_tasks.discard)
                for message in messages:
                    kind = message.get("type")
                    if kind == "heartbeat":
                        continue
                    if kind != "http_request":
                        raise ProtocolError("未知消息类型")
                    request_id, request = relay_protocol.parse_http_request(message)
                    session.queue.put_nowait((request_id, request))
            except ProtocolError:
                raise _SessionLost(_session_lost_error(
                    "protocol_error", "poll 批次消息不符合协议"))

    async def _ack_async(self, session: _Session, heartbeat_id: str) -> None:
        try:
            await self._ack(session, heartbeat_id)
        except _SessionLost as exc:
            self._abort_session(session, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("公网心跳确认任务异常", exc_info=True)
            self._abort_session(session, _SessionLost(_session_lost_error("connection_lost")))

    async def _ack(self, session: _Session, heartbeat_id: str) -> None:
        try:
            await session.transport.request(
                "POST", "/ack", {"heartbeat_id": heartbeat_id},
                token=session.token, timeout=CONTROL_TIMEOUT)
        except RelayResponseError as exc:
            raise _SessionLost(_session_lost_error(
                "heartbeat_rejected", f"心跳确认返回 {exc.status} {exc.code}"))
        except TransportError:
            raise _SessionLost(_session_lost_error(
                "connection_lost", "心跳确认连接中断"))

    async def _heartbeat_monitor(self, session: _Session) -> None:
        while True:
            deadline = session.heartbeat_due + session.heartbeat_timeout
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _SessionLost(_session_lost_error(
                    "heartbeat_timeout", "预计心跳时刻后 30 秒仍未收到心跳"))
            try:
                await asyncio.wait_for(session.heartbeat_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                continue
            else:
                session.heartbeat_event.clear()

    # ---------- 业务分派与结果提交 ----------

    async def _worker(self, session: _Session) -> None:
        while True:
            request_id, request = await session.queue.get()
            try:
                await self._handle_request(session, request_id, request)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("公网请求处理异常", exc_info=True)
            finally:
                session.queue.task_done()

    async def _handle_request(self, session: _Session, request_id: str, request) -> None:
        session.inflight_requests += 1
        try:
            try:
                response = await asyncio.wait_for(
                    self._dispatch(request), timeout=relay_protocol.BUSINESS_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                response = _timeout_response()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("公网远程分派失败", exc_info=True)
                response = _internal_error_response()
            try:
                wire = relay_protocol.encode_http_response(request_id, response)
            except Exception:
                log.warning("公网响应编码失败", exc_info=True)
                wire = relay_protocol.encode_http_response(request_id, _internal_error_response())
        finally:
            session.inflight_requests -= 1
        approx = _estimate_wire_bytes(wire)
        if approx > RESULT_BATCH_ITEM_LIMIT_BYTES:
            # 大响应直通并发上传，避免占用微批通道阻塞小响应
            await self._submit_batch(session, [wire])
        else:
            session.result_queue.put_nowait((wire, approx))

    async def _result_flusher(self, session: _Session) -> None:
        while True:
            # 同一时刻仅由一个发送协程持锁收取和汇聚批次，释放锁后双协程可并发上传
            async with session.result_collect_lock:
                if session.result_carry is not None:
                    wire, size = session.result_carry
                    session.result_carry = None
                else:
                    wire, size = await session.result_queue.get()

                batch = [wire]
                batch_bytes = size

                # 先非阻塞收取队列中已就绪的小响应
                while len(batch) < RESULT_BATCH_MAX_ITEMS:
                    try:
                        next_wire, next_size = session.result_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if batch_bytes + next_size > RESULT_BATCH_MAX_BYTES:
                        session.result_carry = (next_wire, next_size)
                        break
                    batch.append(next_wire)
                    batch_bytes += next_size

                # 仅在当前批未满且仍有并发业务在途或排队时短窗口汇聚，单请求零额外等待
                if (session.result_carry is None
                        and len(batch) < RESULT_BATCH_MAX_ITEMS
                        and (session.inflight_requests > 0 or not session.queue.empty())):
                    deadline = time.monotonic() + RESULT_BATCH_WAIT_SECONDS
                    while len(batch) < RESULT_BATCH_MAX_ITEMS:
                        try:
                            next_wire, next_size = session.result_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            if session.inflight_requests <= 0 and session.queue.empty():
                                break
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            try:
                                next_wire, next_size = await asyncio.wait_for(
                                    session.result_queue.get(), timeout=remaining)
                            except asyncio.TimeoutError:
                                break
                        if batch_bytes + next_size > RESULT_BATCH_MAX_BYTES:
                            session.result_carry = (next_wire, next_size)
                            break
                        batch.append(next_wire)
                        batch_bytes += next_size

            try:
                await self._submit_batch(session, batch)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("公网结果批提交异常", exc_info=True)

    async def _submit_batch(self, session: _Session, wires: list[dict]) -> None:
        if not wires:
            return
        while True:
            if session.transport.closed or session.abort_event.is_set():
                return
            try:
                data = await session.transport.request(
                    "POST", "/results", {"results": wires},
                    token=session.token, timeout=RESULTS_TIMEOUT)
                relay_protocol.parse_results(data)
                return
            except RelayResponseError as exc:
                if exc.status in (401, 403, 503) or exc.code in (
                        "SESSION_INVALID", "SESSION_REVOKED", "NO_ACTIVE_HOST"):
                    self._abort_session(session, _SessionLost(_session_lost_error(
                        "session_invalid", f"提交结果时会话已失效：{exc.code}")))
                    return
                if exc.status in (400, 413):
                    if len(wires) > 1:
                        log.warning(
                            "中继拒绝批量响应结果（%s），回退逐条提交 %d 条",
                            exc.code, len(wires))
                        for item in wires:
                            if session.transport.closed or session.abort_event.is_set():
                                return
                            await self._submit_batch(session, [item])
                        return
                    log.warning("中继拒绝响应结果：%s", exc.code)
                    return
            except TransportError:
                pass
            except ProtocolError:
                return
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise

    @staticmethod
    def _abort_session(session: _Session, error: _SessionLost) -> None:
        if session.abort_error is None:
            session.abort_error = error
        session.abort_event.set()
