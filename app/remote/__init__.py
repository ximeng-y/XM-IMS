"""远程入口：内网监听、进程内 HTTP 分派与公网连接器接入点。"""
from .manager import RemoteAccessManager

__all__ = ["RemoteAccessManager"]
