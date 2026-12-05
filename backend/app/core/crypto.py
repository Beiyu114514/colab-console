import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


class SecretVault:
    """Symmetric Fernet vault for OAuth refresh tokens, runtime proxy tokens, and project secrets."""

    def __init__(self, master_key: str | None = None, data_dir: str | None = None) -> None:
        settings = get_settings()
        raw_key = (master_key if master_key is not None else settings.master_key).strip()
        if not raw_key:
            key_file = Path(data_dir or settings.data_dir) / ".master_key"
            key_file.parent.mkdir(parents=True, exist_ok=True)
            if key_file.exists():
                raw_key = key_file.read_text(encoding="utf-8").strip()
            else:
                raw_key = Fernet.generate_key().decode("ascii")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                try:
                    fd = os.open(str(key_file), flags, 0o600)
                except FileExistsError:
                    raw_key = key_file.read_text(encoding="utf-8").strip()
                else:
                    try:
                        os.fchmod(fd, 0o600)
                    except OSError:
                        pass
                    with os.fdopen(fd, "w", encoding="utf-8") as fp:
                        fp.write(raw_key)
        self._fernet = Fernet(self._normalize_key(raw_key))

    @staticmethod
    def _normalize_key(raw_key: str) -> bytes:
        try:
            Fernet(raw_key.encode("ascii"))
            return raw_key.encode("ascii")
        except Exception:
            digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
            return base64.urlsafe_b64encode(digest)

    def encrypt_str(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_str(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt stored secret with current MASTER_KEY") from exc

    def encrypt_json(self, data: dict[str, Any]) -> str:
        if not data:
            return ""
        return self.encrypt_str(json.dumps(data, ensure_ascii=False))

    def decrypt_json(self, ciphertext: str) -> dict[str, Any]:
        if not ciphertext:
            return {}
        return json.loads(self.decrypt_str(ciphertext))


_vault: SecretVault | None = None


def get_vault() -> SecretVault:
    global _vault
    if _vault is None:
        _vault = SecretVault()
    return _vault


def reset_vault() -> None:
    global _vault
    _vault = None


def mask_secret_dict(secrets: dict[str, str]) -> dict[str, str]:
    masked: dict[str, str] = {}
    for k, v in secrets.items():
        if not v:
            masked[k] = ""
        elif len(v) <= 6:
            masked[k] = "••••••"
        else:
            masked[k] = f"{v[:2]}••••{v[-2:]}"
    return masked
