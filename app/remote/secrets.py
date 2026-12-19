"""Windows DPAPI 封装：按当前用户加密保存公网连接 Key。

- 只使用 CryptProtectData / CryptUnprotectData 的当前用户范围，并设置
  CRYPTPROTECT_UI_FORBIDDEN；不使用 LOCAL_MACHINE 等让其他本机用户可解密的模式
- DLL 只在调用时加载，模块导入不会在非 Windows 环境失败
- 不提供跨平台密钥后端或明文降级；解密失败由调用方提示重新填写 Key
"""
from __future__ import annotations

import ctypes
import os

CRYPTPROTECT_UI_FORBIDDEN = 0x1


class SecretError(Exception):
    """DPAPI 当前不可用或加解密失败。"""


class KeyDecryptError(SecretError):
    """已保存的密文无法在当前用户下解密。"""


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _windows_libraries():
    if os.name != "nt":
        raise SecretError("DPAPI 仅在 Windows 可用")
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError) as exc:
        raise SecretError(f"无法加载 Windows 加密接口：{exc}") from exc
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _run(data: bytes, *, encrypt: bool) -> bytes:
    crypt32, kernel32 = _windows_libraries()
    if not data:
        raise SecretError("Data 不能为空")
    buffer = ctypes.create_string_buffer(data, len(data))
    input_blob = _DataBlob(
        len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = _DataBlob()
    function = (crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData)
    try:
        ok = function(
            ctypes.byref(input_blob), None, None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output_blob))
        if not ok:
            error_code = ctypes.get_last_error()
            if encrypt:
                raise SecretError(f"DPAPI 加密失败（错误码 {error_code}）")
            raise KeyDecryptError(f"DPAPI 解密失败（错误码 {error_code}）")
        try:
            return ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))
    finally:
        if encrypt:
            # 输入缓冲区可能含 Key 明文，尽早清空
            ctypes.memset(buffer, 0, len(data))


def protect(plaintext: str) -> bytes:
    """用当前 Windows 用户 DPAPI 加密文本，返回密文字节。"""
    if not isinstance(plaintext, str) or not plaintext:
        raise SecretError("Key 不能为空")
    return _run(plaintext.encode("utf-8"), encrypt=True)


def unprotect(ciphertext: bytes) -> str:
    """解密当前 Windows 用户 DPAPI 密文并还原为文本。"""
    if not isinstance(ciphertext, (bytes, bytearray)) or not ciphertext:
        raise KeyDecryptError("密文为空")
    raw = _run(bytes(ciphertext), encrypt=False)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KeyDecryptError("解密结果不是有效文本") from exc
