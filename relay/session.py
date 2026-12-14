"""单活动主机会话：队列、等待、心跳调度与统一撤销。

只暴露业务操作，不泄露锁、内部字典或等待对象；所有状态变更都在同一把
Condition 下完成，网络 I/O 与编码留在 HTTP 层。
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import deque

from . import protocol


def _same_secret(candidate, expected):
    """定长比较：先编码为字节，避免非 ASCII 字符串让 compare_digest 抛 TypeError。"""
    if not isinstance(candidate, str):
        return False
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


class _PendingRequest:
    """一次浏览器请求的等待句柄；只由会话层读写。"""

    __slots__ = ("event", "result", "error", "delivered")

    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error = None
        self.delivered = False


class _Session:
    """一个主机会话的全部可变状态，随撤销整体丢弃。"""

    __slots__ = (
        "session_id", "token", "queue", "pending", "polling", "revoked",
        "next_heartbeat_at", "heartbeat_id", "heartbeat_text",
        "heartbeat_deadline", "heartbeat_delivered",
    )

    def __init__(self, session_id, token, now):
        self.session_id = session_id
        self.token = token
        self.queue = deque()
        self.pending = {}
        self.polling = False
        self.revoked = False
        self.next_heartbeat_at = now + protocol.HEARTBEAT_INTERVAL_SECONDS
        self.heartbeat_id = None
        self.heartbeat_text = None
        self.heartbeat_deadline = 0.0
        self.heartbeat_delivered = False

    @property
    def has_heartbeat(self):
        return self.heartbeat_id is not None


class SessionManager:
    """唯一活动会话的所有者。

    handshake 建立会话并启动该会话的心跳调度；撤销（disconnect、Key 轮换、
    心跳超时、服务退出）共用 _revoke_locked，立即失效 token 并唤醒所有等待者。
    """

    def __init__(self, key, poll_batch_bytes=protocol.DEFAULT_POLL_BATCH_BYTES):
        self._condition = threading.Condition(threading.RLock())
        self._key = key
        self._key_available = key is not None
        self._session = None
        self._poll_batch_bytes = poll_batch_bytes
        self._closed = False
        # 记录最近被撤销的 token，用于区分「旧会话失效」(503) 与「未知 token」(401)
        self._revoked_tokens = deque(maxlen=8)

    # ---- 控制操作 -------------------------------------------------------

    def handshake(self, key, public_url):
        """正确 Key 建立唯一会话；已有活动主机时拒绝抢占。"""
        with self._condition:
            if self._closed:
                raise protocol.RelayError(protocol.KEY_UNAVAILABLE, "服务正在退出")
            if not self._key_available or self._key is None:
                raise protocol.RelayError(protocol.KEY_UNAVAILABLE, "Key 不可用，握手已禁用")
            if not _same_secret(key, self._key):
                raise protocol.RelayError(protocol.KEY_REJECTED, "Key 不正确")
            if self._session is not None:
                # 先清理已到期的旧会话，避免它继续挡着新握手
                self._expire_if_stale_locked(self._session)
            if self._session is not None:
                raise protocol.RelayError(protocol.SESSION_BUSY, "已有活动主机，不能抢占")
            now = time.monotonic()
            session = _Session(secrets.token_hex(16), secrets.token_urlsafe(32), now)
            self._session = session
            threading.Thread(
                target=self._run_heartbeat, args=(session,),
                name="relay-heartbeat", daemon=True,
            ).start()
            return {
                "session_id": session.session_id,
                "session_token": session.token,
                "public_url": public_url,
                "heartbeat_interval": protocol.HEARTBEAT_INTERVAL_SECONDS,
                "heartbeat_timeout": protocol.HEARTBEAT_TIMEOUT_SECONDS,
                "next_heartbeat_in": protocol.HEARTBEAT_INTERVAL_SECONDS,
            }

    def poll(self, token):
        """最多等待 25 秒取走一批消息；心跳优先，超时返回空数组。

        返回已编码的 JSON 片段列表，HTTP 层直接拼接，不重复编码大 body。
        """
        with self._condition:
            session = self._require_session_locked(token)
            if session.polling:
                raise protocol.RelayError(protocol.POLL_IN_PROGRESS, "已有等待中的 poll")
            session.polling = True
            try:
                deadline = time.monotonic() + protocol.POLL_WAIT_SECONDS
                while True:
                    messages = self._take_messages_locked(session)
                    if messages:
                        return messages
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return []
                    self._condition.wait(remaining)
            finally:
                session.polling = False
                self._condition.notify_all()

    def submit_results(self, token, results):
        """提交一批响应；结构已在协议层校验，这里只做关联。"""
        with self._condition:
            session = self._require_session_locked(token)
            accepted, ignored = [], []
            for item in results:
                pending = session.pending.get(item["id"])
                if pending is None or not pending.delivered:
                    # 未投递就被取消的请求不再恢复，迟到响应一律忽略
                    ignored.append(item["id"])
                    continue
                session.pending.pop(item["id"], None)
                pending.result = item
                accepted.append(item["id"])
                pending.event.set()
            return accepted, ignored

    def ack(self, token, heartbeat_id):
        with self._condition:
            session = self._require_session_locked(token)
            if (not session.has_heartbeat or not session.heartbeat_delivered
                    or session.heartbeat_id != heartbeat_id):
                raise protocol.RelayError(protocol.ACK_UNKNOWN_HEARTBEAT, "没有等待确认的心跳")
            session.heartbeat_id = None
            session.heartbeat_text = None
            session.heartbeat_deadline = 0.0
            session.heartbeat_delivered = False
            self._condition.notify_all()

    def disconnect(self, token):
        with self._condition:
            session = self._require_session_locked(token)
            self._revoke_locked(session, protocol.SESSION_REVOKED, "主机主动断开")

    # ---- 浏览器请求 -----------------------------------------------------

    def enqueue(self, request_id, message):
        """入队并等待主机响应；600 秒到期或会话撤销时抛出对应错误。

        消息在这里编码一次，队列只保存编码结果与字节数。
        """
        encoded_text = protocol.encode_message(message)
        encoded_size = len(encoded_text)
        pending = _PendingRequest()
        with self._condition:
            session = self._session
            if session is None or session.revoked:
                raise protocol.RelayError(protocol.NO_ACTIVE_HOST, "没有活动主机")
            session.pending[request_id] = pending
            session.queue.append((request_id, encoded_text, encoded_size))
            self._condition.notify_all()
        if not pending.event.wait(protocol.BUSINESS_TIMEOUT_SECONDS):
            with self._condition:
                if pending.result is None and pending.error is None:
                    session.pending.pop(request_id, None)
                    # 同时从队列移除，避免超时请求被主机取走后产生迟到响应
                    session.queue = deque(
                        item for item in session.queue if item[0] != request_id)
                    raise protocol.RelayError(protocol.BUSINESS_TIMEOUT, "等待主机响应超时")
        if pending.error is not None:
            raise pending.error
        return pending.result

    # ---- Key 与退出 -----------------------------------------------------

    def set_key(self, key):
        """Key 轮换：更新后立即撤销旧会话；key 为 None 表示文件加载失败。

        返回是否确实撤销了一个活动会话，调用方据此如实报告。
        """
        with self._condition:
            self._key = key
            self._key_available = key is not None
            revoked = self._session is not None
            if revoked:
                self._revoke_locked(self._session, protocol.SESSION_REVOKED, "Key 已轮换")
            return revoked

    def shutdown(self):
        with self._condition:
            self._closed = True
            if self._session is not None:
                self._revoke_locked(self._session, protocol.SESSION_REVOKED, "服务退出")

    # ---- 内部实现（均要求已持锁） ---------------------------------------

    def _require_session_locked(self, token):
        session = self._session
        if session is not None and _same_secret(token, session.token):
            return session
        # 旧会话的 token：明确告知已撤销，而不是当成未知凭证
        if any(_same_secret(token, revoked) for revoked in self._revoked_tokens):
            raise protocol.RelayError(protocol.SESSION_REVOKED, "会话已失效")
        raise protocol.RelayError(protocol.SESSION_INVALID, "会话 token 无效或已失效")

    def _expire_if_stale_locked(self, session):
        """心跳已超期时先撤销，保证新握手不会被到期旧会话挡住。"""
        if not session.has_heartbeat:
            return
        if time.monotonic() >= session.heartbeat_deadline:
            self._revoke_locked(session, protocol.SESSION_REVOKED, "心跳超时")

    def _take_messages_locked(self, session):
        if session.revoked or self._session is not session:
            raise protocol.RelayError(protocol.SESSION_REVOKED, "会话已失效")
        now = time.monotonic()
        messages = []
        size = 0
        if session.has_heartbeat and not session.heartbeat_delivered:
            if now >= session.heartbeat_deadline:
                # 到应生成时刻后 30 秒仍未被取走
                self._revoke_locked(session, protocol.SESSION_REVOKED, "心跳未被取走")
                raise protocol.RelayError(protocol.SESSION_REVOKED, "会话已失效")
            session.heartbeat_delivered = True
            session.heartbeat_deadline = now + protocol.HEARTBEAT_TIMEOUT_SECONDS
            session.next_heartbeat_at = now + protocol.HEARTBEAT_INTERVAL_SECONDS
            messages.append(session.heartbeat_text)
            size += len(session.heartbeat_text)
        while session.queue:
            request_id, text, encoded_size = session.queue[0]
            if messages and size + encoded_size > self._poll_batch_bytes:
                break
            session.queue.popleft()
            pending = session.pending.get(request_id)
            if pending is not None:
                pending.delivered = True
            messages.append(text)
            size += encoded_size
        return messages

    def _revoke_locked(self, session, code, message):
        if session.revoked:
            return
        session.revoked = True
        session.heartbeat_id = None
        session.heartbeat_text = None
        session.heartbeat_deadline = 0.0
        session.queue.clear()
        for pending in session.pending.values():
            # 每个等待者独立异常实例，避免共享 traceback
            pending.error = protocol.RelayError(code, message)
            pending.event.set()
        session.pending.clear()
        if self._session is session:
            self._session = None
        self._revoked_tokens.append(session.token)
        self._condition.notify_all()

    def _run_heartbeat(self, session):
        """仅活动会话运行；撤销后退出，旧调度不会作用于新会话。"""
        with self._condition:
            while not session.revoked and self._session is session and not self._closed:
                now = time.monotonic()
                deadline = (session.heartbeat_deadline if session.has_heartbeat
                            else session.next_heartbeat_at)
                if deadline > now:
                    self._condition.wait(deadline - now)
                    continue
                if session.has_heartbeat:
                    # 心跳已生成但 30 秒内未取走，或已投递但 30 秒内未确认
                    self._revoke_locked(session, protocol.SESSION_REVOKED, "心跳超时")
                    return
                heartbeat = protocol.heartbeat_message(secrets.token_hex(16))
                session.heartbeat_id = heartbeat["heartbeat_id"]
                session.heartbeat_text = protocol.encode_message(heartbeat)
                session.heartbeat_deadline = now + protocol.HEARTBEAT_TIMEOUT_SECONDS
                session.heartbeat_delivered = False
                self._condition.notify_all()
