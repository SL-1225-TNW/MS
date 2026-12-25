"""内容寻址不可变 blob 存储（gitignored 本地目录；落盘前做密钥字节清洗）。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ms.probe.redact import scrub_bytes


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_blob(blobs_dir: Path | str, data: bytes, secrets: dict[str, str] | None = None,
               scrub: bool = True) -> tuple[str, int, bool]:
    """写入内容寻址 blob（已存在则校验哈希并复用），返回 (sha256, 清洗后字节数, 是否发生脱敏替换)。"""
    blobs_dir = Path(blobs_dir)
    blobs_dir.mkdir(parents=True, exist_ok=True)
    clean, _n, hit = scrub_bytes(data, secrets or {}) if scrub else (data, 0, False)
    sha = sha256_bytes(clean)
    target = blobs_dir / sha
    if target.exists():
        if sha256_bytes(target.read_bytes()) != sha:
            raise RuntimeError(f'blob 文件哈希损坏: {target}')
    else:
        tmp = target.with_suffix('.tmp')
        tmp.write_bytes(clean)
        tmp.replace(target)
    return sha, len(clean), bool(hit)


def read_blob_verified(blobs_dir: Path | str, sha256: str) -> bytes:
    path = Path(blobs_dir) / sha256
    data = path.read_bytes()
    actual = sha256_bytes(data)
    if actual != sha256:
        raise ValueError(f'blob SHA-256 不匹配: {sha256} 实际 {actual}')
    return data
