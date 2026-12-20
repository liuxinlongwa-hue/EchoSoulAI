import hashlib
import hmac
import secrets
import time
from typing import Dict, List, Optional, Tuple

# 简单内存登录限流：ip -> [fail_timestamps]
_LOGIN_FAILS: Dict[str, List[float]] = {}
MAX_FAILS_PER_WINDOW = 8
WINDOW_SECONDS = 300


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt_hex = salt or secrets.token_hex(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=16384,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${salt_hex}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, hash_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=16384,
            r=8,
            p=1,
            dklen=32,
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def check_rate_limit(ip: str) -> Tuple[bool, int]:
    now = time.time()
    # 定期清理已过期 IP，防止长周期内存增长
    if len(_LOGIN_FAILS) > 256:
        stale = [k for k, ts in _LOGIN_FAILS.items() if not ts or (now - ts[-1]) >= WINDOW_SECONDS]
        for k in stale:
            _LOGIN_FAILS.pop(k, None)
    recent = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < WINDOW_SECONDS]
    if recent:
        _LOGIN_FAILS[ip] = recent
    else:
        _LOGIN_FAILS.pop(ip, None)
    if len(recent) >= MAX_FAILS_PER_WINDOW:
        wait_s = int(WINDOW_SECONDS - (now - recent[0]))
        return False, max(wait_s, 1)
    return True, 0


def record_login_fail(ip: str) -> None:
    now = time.time()
    _LOGIN_FAILS.setdefault(ip, []).append(now)


def clear_login_fails(ip: str) -> None:
    _LOGIN_FAILS.pop(ip, None)
