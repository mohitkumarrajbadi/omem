"""Optional Ed25519 signing (requires the ``secure`` extra: ``cryptography``).

Hash chaining never imports this module.
"""

from __future__ import annotations

import logging
import os

from .chain import LedgerError, sha256_hex

logger = logging.getLogger(__name__)

SIG_DOMAIN = b"omem.sig.v2\x00"
HEAD_DOMAIN = b"omem.head.v2\x00"
KEYID_DOMAIN = b"omem.keyid.v2\x00"


def _crypto():
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError:
        raise LedgerError(
            "signing requires the 'cryptography' package: pip install 'omem-os[secure]'"
        )
    return ed25519, serialization


def key_id_for(pub_raw: bytes) -> str:
    return sha256_hex(KEYID_DOMAIN + pub_raw)[:16]


def parse_pubkey(value: str) -> bytes:
    """Accept 64 hex chars, or a path to a file holding them."""
    v = value.strip()
    if os.path.exists(v):
        with open(v) as fh:
            v = fh.read().strip()
    try:
        raw = bytes.fromhex(v)
    except ValueError:
        raise LedgerError("public key must be 32 bytes as hex")
    if len(raw) != 32:
        raise LedgerError("public key must be 32 bytes as hex")
    return raw


# Seeds that appear in the public spec / tests. Anyone can derive these private keys,
# so they must never sign real data. Allowed only with OMEM_LEDGER_ALLOW_TEST_KEYS=1.
PUBLIC_TEST_SEEDS = frozenset(
    [bytes(range(32)), bytes([7] * 32), bytes([9] * 32), bytes(32), bytes([0xFF] * 32)]
)
ALLOW_TEST_KEYS_ENV = "OMEM_LEDGER_ALLOW_TEST_KEYS"
INSECURE_PERMS_ENV = "OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS"


def _is_posix() -> bool:
    return os.name == "posix"


class Ed25519Signer:
    def __init__(self, seed: bytes) -> None:
        ed25519, serialization = _crypto()
        if len(seed) != 32:
            raise LedgerError("Ed25519 seed must be 32 bytes")
        if seed in PUBLIC_TEST_SEEDS and os.environ.get(ALLOW_TEST_KEYS_ENV) != "1":
            raise LedgerError(
                "refusing a publicly known test seed as a signing key "
                "(test-only: set %s=1)" % ALLOW_TEST_KEYS_ENV
            )
        self._sk = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        self.public_raw = self._sk.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.key_id = key_id_for(self.public_raw)
        self.signer_id = "key:" + self.key_id

    @classmethod
    def generate(cls) -> "Ed25519Signer":
        return cls(os.urandom(32))

    @classmethod
    def from_file(cls, path: str) -> "Ed25519Signer":
        """Load a hex seed.

        POSIX: refuses files readable/writable by group or others.
        Non-POSIX (Windows): file modes do not exist, so permissions CANNOT be verified; the load is
        refused unless ``OMEM_LEDGER_ALLOW_INSECURE_KEY_PERMS=1`` is set (then it proceeds with a loud
        warning). Windows key support is experimental (see docs/LIMITATIONS.md).
        """
        if _is_posix():
            mode = os.stat(path).st_mode & 0o777
            if mode & 0o077:
                raise LedgerError(
                    "refusing to load signing key %s with mode %o; run: chmod 600 %s"
                    % (path, mode, path)
                )
        elif os.environ.get(INSECURE_PERMS_ENV) != "1":
            raise LedgerError(
                "cannot verify the permissions of signing key %s on this platform (no POSIX file modes); "
                "refusing to load it. Windows key support is experimental: restrict the file to your user "
                "yourself, then set %s=1 to proceed" % (path, INSECURE_PERMS_ENV)
            )
        else:
            logger.warning(
                "INSECURE: loading signing key %s WITHOUT a permission check (%s=1). Anyone who can read this "
                "file can forge signed ledger events. Windows key support is experimental.",
                path, INSECURE_PERMS_ENV,
            )
        with open(path) as fh:
            try:
                return cls(bytes.fromhex(fh.read().strip()))
            except ValueError:
                raise LedgerError("signing key file must contain a 32-byte hex seed")

    @property
    def public_hex(self) -> str:
        return self.public_raw.hex()

    def sign_event_hash(self, event_hash: str) -> str:
        return self._sk.sign(SIG_DOMAIN + bytes.fromhex(event_hash)).hex()

    def sign_head(self, run_id: str, seq: int, event_hash: str) -> str:
        return self._sk.sign(_head_msg(run_id, seq, event_hash)).hex()


def _head_msg(run_id: str, seq: int, event_hash: str) -> bytes:
    from .jcs import canonicalize

    return HEAD_DOMAIN + canonicalize({"run_id": run_id, "seq": seq, "event_hash": event_hash}).encode("utf-8")


def _verify(pub_raw: bytes, sig_hex: str, msg: bytes) -> bool:
    ed25519, _ = _crypto()
    from cryptography.exceptions import InvalidSignature

    try:
        ed25519.Ed25519PublicKey.from_public_bytes(pub_raw).verify(bytes.fromhex(sig_hex), msg)
        return True
    except (InvalidSignature, ValueError):
        return False


def verify_event_signature(pub_raw: bytes, event_hash: str, sig_hex: str) -> bool:
    return _verify(pub_raw, sig_hex, SIG_DOMAIN + bytes.fromhex(event_hash))


def verify_head_signature(pub_raw: bytes, run_id: str, seq: int, event_hash: str, sig_hex: str) -> bool:
    try:
        msg = _head_msg(run_id, seq, event_hash)
    except Exception:  # un-canonicalizable run_id (e.g. lone surrogate): cannot be a valid head
        return False
    return _verify(pub_raw, sig_hex, msg)
