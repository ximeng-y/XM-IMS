"""中继服务入口：CLI、Key 文件、信号与主循环。

主循环用 selectors 同时等待监听 socket 与信号唤醒管道；没有事件时不设周期
timeout，也不启动任何轮询线程，未建立会话时完全被动待命。
"""

from __future__ import annotations

import argparse
import os
import secrets
import selectors
import signal
import ssl
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import protocol
from .server import RelayConfig, RelayHTTPServer
from .session import SessionManager

KEY_MIN_BYTES = 32


def fail(message):
    print(f"中继失败：{message}", file=sys.stderr)
    raise SystemExit(1)


# ---- 公网地址校验 -------------------------------------------------------


def normalize_public_url(value):
    """只接受根路径 origin：保留协议与端口，拒绝凭证、路径前缀、query 与 fragment。"""
    if not value:
        fail("缺少 --public-url")
    split = urlsplit(value)
    if split.scheme not in ("http", "https"):
        fail("--public-url 必须以 http:// 或 https:// 开头")
    if not split.netloc:
        fail("--public-url 缺少主机")
    if split.username or split.password:
        fail("--public-url 不能包含凭证")
    if split.path not in ("", "/"):
        fail("--public-url 不能包含路径前缀")
    if split.query or split.fragment:
        fail("--public-url 不能包含 query 或 fragment")
    return f"{split.scheme}://{split.netloc}"


# ---- Key 文件 -----------------------------------------------------------


def read_key(path):
    """读取 Key 文件；文件缺失、为空或权限异常都返回 None，由调用方决定后果。"""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def write_key_atomic(path, key):
    """同目录临时文件 + os.replace 原子替换；新文件权限 0600。"""
    target = Path(path)
    directory = target.parent
    descriptor, temporary = tempfile.mkstemp(prefix=".relay-key-", dir=directory)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(key + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def generate_key():
    return secrets.token_urlsafe(KEY_MIN_BYTES)


def create_key_file(path, key):
    """新文件用 O_EXCL 创建：并发执行也不会覆盖已有 Key。"""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(key + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def init_key(path, show):
    target = Path(path)
    if not target.parent.is_dir():
        fail(f"Key 文件所在目录不存在：{target.parent}")
    key = generate_key()
    try:
        create_key_file(target, key)
    except FileExistsError:
        fail(f"Key 文件已存在，不覆盖：{target}")
    print(f"已生成 Key 文件：{target}")
    if show:
        print(f"Key：{key}")
    else:
        print("Key 未显示。需要查看时读取该文件；本次已生成，不会再次打印")


def rotate_key(path, pid, show):
    target = Path(path)
    if not target.exists():
        fail(f"Key 文件不存在：{target}")
    key = generate_key()
    write_key_atomic(target, key)
    print(f"已更新 Key 文件：{target}")
    if show:
        print(f"Key：{key}")
    if pid is None:
        print("未提供服务 PID，服务不会收到通知；正在运行的旧会话仍然有效")
        return
    try:
        os.kill(pid, signal.SIGHUP)
    except OSError as error:
        # 不虚报旧连接已撤销，也不自动回滚已写入的文件
        fail(f"文件已更新但未通知服务（{error}）；旧会话仍然有效")
    print(f"已向 PID {pid} 发送 SIGHUP，服务将重载 Key 并撤销旧会话")


# ---- 运行 ---------------------------------------------------------------


def run(args):
    if os.name != "posix":
        # SIGHUP 唤醒管道与信号驱动重载依赖 POSIX 语义
        fail("本服务面向 Linux（POSIX）：当前平台不支持信号驱动的 Key 重载")
    key_path = Path(args.key_file)
    if not key_path.exists():
        fail(f"Key 文件不存在：{key_path}（先执行 init-key 生成）")
    key = read_key(key_path)
    if key is None:
        fail(f"Key 文件为空或无法读取：{key_path}")

    public_url = normalize_public_url(args.public_url)
    if not 0 < args.port < 65536:
        fail(f"--port 超出范围：{args.port}")
    if bool(args.tls_cert) != bool(args.tls_key):
        fail("--tls-cert 与 --tls-key 必须同时提供")
    if args.tls_cert:
        for label, value in (("--tls-cert", args.tls_cert), ("--tls-key", args.tls_key)):
            if not Path(value).is_file():
                fail(f"{label} 文件不存在：{value}")

    config = RelayConfig(
        host=args.host, port=args.port, public_url=public_url,
        tls_cert=args.tls_cert, tls_key=args.tls_key,
        max_body_bytes=args.max_body_bytes,
        max_results_bytes=args.max_results_bytes,
    )
    manager = SessionManager(key)
    try:
        server = RelayHTTPServer(config, manager)
    except ssl.SSLError as error:
        fail(f"TLS 配置无效，未降级为 HTTP：{error}")
    except OSError as error:
        fail(f"无法监听 {args.host}:{args.port}（{error}）")

    scheme = "https" if args.tls_cert else "http"
    print(f"中继已启动：监听 {args.host}:{args.port}，公网地址 {public_url}（{scheme}）")
    print("未建立会话时被动待命；Ctrl+C 或 SIGTERM 退出")

    wakeup_read, wakeup_write = os.pipe()
    os.set_blocking(wakeup_read, False)
    os.set_blocking(wakeup_write, False)
    # 信号处理函数只负责唤醒主循环：真正的重载与退出判断都在主循环内完成。
    # 管道满时丢弃写入即可（主循环每轮都会清空），不需要额外告警。
    signal.set_wakeup_fd(wakeup_write, warn_on_full_buffer=False)

    def ignore_signal(signum, frame):
        # 只抑制默认动作，不在处理函数里做文件 I/O 或取会话锁
        return None

    previous = {name: signal.signal(signum, ignore_signal)
                for name, signum in (("hup", signal.SIGHUP),
                                     ("term", signal.SIGTERM),
                                     ("int", signal.SIGINT))}

    selector = selectors.DefaultSelector()
    # 非阻塞接受：select 已确认可读时 accept 不该再阻塞。若让 accept 阻塞，
    # 信号处理函数返回后内核会重试该系统调用，SIGHUP 与 Ctrl+C 要等到下一个
    # 连接进来才会被处理。
    server.socket.setblocking(False)
    selector.register(server.socket, selectors.EVENT_READ, "listen")
    selector.register(wakeup_read, selectors.EVENT_READ, "signal")

    stopping = False
    try:
        while not stopping:
            events = selector.select()
            # 信号（Key 重载与退出）优先于新连接处理
            events.sort(key=lambda item: 0 if item[0].data == "signal" else 1)
            for key_object, _ in events:
                if key_object.data == "signal":
                    pending = b""
                    try:
                        pending = os.read(wakeup_read, 4096)
                    except BlockingIOError:
                        pass
                    # set_wakeup_fd 写入的是信号编号字节，按编号处理
                    if signal.SIGHUP in pending:
                        reload_key(key_path, manager)
                    if signal.SIGTERM in pending or signal.SIGINT in pending:
                        stopping = True
                        break
                    continue
                accept_one(server)
    except KeyboardInterrupt:
        stopping = True
    finally:
        selector.close()
        signal.set_wakeup_fd(-1)
        for name, signum in (("hup", signal.SIGHUP), ("term", signal.SIGTERM),
                             ("int", signal.SIGINT)):
            signal.signal(signum, previous[name])
        os.close(wakeup_read)
        os.close(wakeup_write)
        manager.shutdown()
        server.server_close()
        print("中继已停止")


def accept_one(server):
    """非阻塞 accept 一个连接并交给线程处理；没有待处理连接时立即返回。

    处理线程由 StreamRequestHandler 的 timeout 重新设为阻塞读写，不受监听
    socket 的非阻塞状态影响。
    """
    try:
        request, client_address = server.socket.accept()
    except (BlockingIOError, InterruptedError):
        return
    except OSError as error:
        print(f"接收连接失败：{error}", file=sys.stderr)
        return
    try:
        server.process_request(request, client_address)
    except Exception:
        # 单个连接的线程启动失败不应终止主循环
        server.handle_error(request, client_address)
        server.shutdown_request(request)


def reload_key(key_path, manager):
    """SIGHUP 重载：读取失败同样撤销旧会话并禁用握手，等用户修复后再发信号。"""
    key = read_key(key_path)
    if key is None:
        revoked = manager.set_key(None)
        print("Key 文件加载失败，已禁用握手"
              + ("并撤销旧会话；" if revoked else "；")
              + "修复后请再次发送 SIGHUP", file=sys.stderr)
        return
    revoked = manager.set_key(key)
    print("已重载 Key" + ("并撤销旧会话" if revoked else "；当前没有活动会话"))


# ---- CLI ---------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="relay", description="XM-IMS Linux VPS 轻量转发服务")
    operations = parser.add_subparsers(dest="operation", required=True)

    run_parser = operations.add_parser("run", help="启动转发服务")
    run_parser.add_argument("--key-file", required=True, help="Key 文件路径（须已存在）")
    run_parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    run_parser.add_argument("--port", type=int, default=8080, help="监听端口，默认 8080")
    run_parser.add_argument("--public-url", required=True,
                            help="公网 origin，例如 https://relay.example.com")
    run_parser.add_argument("--tls-cert", help="TLS 证书链文件（与 --tls-key 同时提供）")
    run_parser.add_argument("--tls-key", help="TLS 私钥文件（与 --tls-cert 同时提供）")
    run_parser.add_argument("--max-body-bytes", type=int,
                            default=protocol.DEFAULT_MAX_BODY_BYTES,
                            help="单个业务 body 上限，默认 16 MiB")
    run_parser.add_argument("--max-results-bytes", type=int,
                            default=protocol.DEFAULT_MAX_RESULTS_BYTES,
                            help="results JSON 上限，默认 32 MiB")

    init_parser = operations.add_parser("init-key", help="生成 Key 文件（不覆盖已有文件）")
    init_parser.add_argument("--key-file", required=True)
    init_parser.add_argument("--show-key", action="store_true",
                            help="显式显示一次生成的 Key")

    rotate_parser = operations.add_parser("rotate-key", help="轮换 Key 文件并通知服务")
    rotate_parser.add_argument("--key-file", required=True)
    rotate_parser.add_argument("--pid", type=int,
                              help="正在运行的服务 PID；运行中使用时必须提供")
    rotate_parser.add_argument("--show-key", action="store_true",
                              help="显式显示一次新 Key")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.operation == "run":
        run(args)
    elif args.operation == "init-key":
        init_key(args.key_file, args.show_key)
    else:
        rotate_key(args.key_file, args.pid, args.show_key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
