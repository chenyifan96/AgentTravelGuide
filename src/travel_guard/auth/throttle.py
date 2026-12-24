"""登录限流：进程内的失败计数与锁定。

键是"邮箱 + 来源地址"，连续 5 次密码错误锁 15 分钟。
单实例进程内字典就够用；以后多实例部署时换成数据库表即可，接口不变。
"""

from __future__ import annotations

import time

_MAX_FAILS = 5
_LOCK_SECONDS = 15 * 60

# {键: (连续失败次数, 锁定截止时间的单调时钟值)}
_fails: dict[tuple[str, str], tuple[int, float]] = {}


def _now() -> float:
    return time.monotonic()


def is_locked(key: tuple[str, str]) -> int:
    """被锁定时返回剩余秒数；没锁返回 0。"""
    fails, until = _fails.get(key, (0, 0.0))
    if fails < _MAX_FAILS:
        return 0
    left = until - _now()
    if left <= 0:
        _fails.pop(key, None)      # 锁过期了顺手清掉
        return 0
    return int(left) + 1


def record_failure(key: tuple[str, str]) -> None:
    fails, until = _fails.get(key, (0, 0.0))
    if fails >= _MAX_FAILS and until > _now():
        return                     # 已在锁定期内，不再刷新
    fails += 1
    _fails[key] = (fails, _now() + _LOCK_SECONDS if fails >= _MAX_FAILS else until)


def reset(key: tuple[str, str]) -> None:
    """登录成功后清零。"""
    _fails.pop(key, None)
