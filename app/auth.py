"""Password hashing (scrypt) and signed HttpOnly session cookie authentication.

Generate a password hash safely from stdin without exposing password in shell history:
    python -m app.auth
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import secrets
import sys
import time
from collections import defaultdict
from typing import Optional

from fastapi import HTTPException, Request

SESSION_COOKIE_NAME = "ocean_eta_session"
SESSION_MAX_AGE_SECONDS = 90 * 24 * 3600  # 90 days

# Simple in-memory rate limit for failed logins: ip -> list of failure timestamps
_FAILED_ATTEMPTS: dict[str, list[float]] = defaultdict(list)
_RATE_WINDOW_SECONDS = 300.0
_MAX_FAILED_ATTEMPTS = 8


def hash_password(password: str, *, n: int = 16384, r: int = 8, p: int = 1) -> str:
    """Create a scrypt hash preserving exact UTF-8 characters."""
    if not password:
        raise ValueError("口令不能为空")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=32,
    )
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify plaintext password against stored scrypt$n$r$p$salt$digest string."""
    if not stored_hash or not password:
        return False
    parts = stored_hash.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    computed = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(computed, expected)


def create_session_token(secret: str, ttl_seconds: int = SESSION_MAX_AGE_SECONDS) -> str:
    now = int(time.time())
    payload = json.dumps(
        {"iat": now, "exp": now + ttl_seconds, "nonce": secrets.token_hex(8)},
        separators=(",", ":"),
    ).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_token(token: Optional[str], secret: str) -> bool:
    if not token or "." not in token:
        return False
    b64, sig = token.rsplit(".", 1)
    expected_sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        exp = int(data.get("exp", 0))
    except Exception:
        return False
    return exp > int(time.time())


def client_ip_from_request(request: Request) -> str:
    peer_host = request.client.host if request.client else "unknown"
    # Trust X-Real-IP / X-Forwarded-For only when request arrives from local loopback Nginx
    if peer_host in ("127.0.0.1", "::1"):
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
    return peer_host


def is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    peer_host = request.client.host if request.client else ""
    if peer_host in ("127.0.0.1", "::1"):
        proto = request.headers.get("x-forwarded-proto", "").strip().lower()
        if proto == "https":
            return True
    return False


def check_login_rate_limit(ip: str) -> None:
    now = time.time()
    recent = [t for t in _FAILED_ATTEMPTS[ip] if now - t < _RATE_WINDOW_SECONDS]
    _FAILED_ATTEMPTS[ip] = recent
    if len(recent) >= _MAX_FAILED_ATTEMPTS:
        raise HTTPException(status_code=429, detail="口令尝试过于频繁，请 5 分钟后再试")


def record_login_failure(ip: str) -> None:
    _FAILED_ATTEMPTS[ip].append(time.time())


def clear_login_failures(ip: str) -> None:
    _FAILED_ATTEMPTS.pop(ip, None)


def main() -> None:
    if sys.stdin.isatty():
        pw = getpass.getpass("请输入要生成哈希的访问口令：")
    else:
        pw = sys.stdin.read()
    if not pw:
        print("错误：未输入口令", file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(hash_password(pw) + "\n")


if __name__ == "__main__":
    main()
