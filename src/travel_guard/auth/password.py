"""密码哈希：hashlib.scrypt（标准库，不加依赖）。

OWASP 推荐参数 n=2^17, r=8, p=1；参数随哈希串一起保存，以后调高参数时
老哈希仍能用保存的参数验证。一次哈希约占 128 MiB 内存、零点几秒，
调用方要放线程里跑（asyncio.to_thread），不能卡事件循环。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

_SCRYPT = dict(n=1 << 17, r=8, p=1)
# hashlib.scrypt 的 maxmem 默认约 32 MiB，低于 scrypt 实际要开的 128*n*r 内存，
# 不显式放开会直接 MemoryError（Python 的一个经典坑）。
_MAXMEM = 128 * _SCRYPT["n"] * _SCRYPT["r"] * 2


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=_MAXMEM, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """按哈希串里保存的参数重算并比对；串损坏一律返回 False。"""
    try:
        _, n, r, p, salt, want = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
                            n=int(n), r=int(r), p=int(p),
                            dklen=len(want) // 2, maxmem=_MAXMEM)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), want)


# 邮箱不存在时也跑一次等价的哈希，让"邮箱不存在"和"密码不对"的耗时一样，
# 攻击者无法靠响应时间摸邮箱。参数无所谓对错，只要耗时相近。
DUMMY_HASH = ""


def dummy_verify() -> None:
    """登录时对不存在的邮箱做的一次假验证（只为拉平耗时）。"""
    hashlib.scrypt(b"timing-equalizer", salt=b"0123456789abcdef",
                   dklen=32, maxmem=_MAXMEM, **_SCRYPT)
