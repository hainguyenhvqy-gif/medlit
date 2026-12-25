"""MedLit Ed25519 cryptographic signing module."""

from .signing import (
    MIN_PASSPHRASE_LENGTH,
    SigningError,
    canonical_json_bytes,
    format_fingerprint_groups,
    generate_researcher_keypair,
    get_researcher_key_info,
    has_researcher_keypair,
    normalize_fingerprint,
    public_key_fingerprint,
    sign_canonical_payload,
    verify_signed_payload,
)

__all__ = [
    "MIN_PASSPHRASE_LENGTH",
    "SigningError",
    "canonical_json_bytes",
    "format_fingerprint_groups",
    "generate_researcher_keypair",
    "get_researcher_key_info",
    "has_researcher_keypair",
    "normalize_fingerprint",
    "public_key_fingerprint",
    "sign_canonical_payload",
    "verify_signed_payload",
]
