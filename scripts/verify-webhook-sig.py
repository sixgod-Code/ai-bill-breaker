#!/usr/bin/env python3
"""Standalone CLI helper to verify ai-bill-breaker webhook HMAC signatures.

Pure Python 3.10+ standard library (zero third-party dependencies).
Verifies replay-protected ``X-Bill-Breaker-Signature-V2`` (``t=<ts>,v1=<hex>``)
headers with bounded timestamp skew, or falls back to legacy
``X-Bill-Breaker-Signature`` (``sha256=<hex>``) when V2 is not supplied.

Examples:
    # Verify V2 signature from stdin:
    cat payload.json | python3 scripts/verify-webhook-sig.py \\
        --secret "$BILL_BREAKER_WEBHOOK_SECRET" \\
        --sig-v2 "t=1735200000,v1=..."

    # Verify from a file using legacy signature fallback:
    python3 scripts/verify-webhook-sig.py payload.json \\
        --secret "my-secret" \\
        --sig-legacy "sha256=..."
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import sys
import time
from pathlib import Path


def verify_webhook_signature(
    payload_bytes: bytes,
    secret: str,
    signature_v2: str | None = None,
    signature_legacy: str | None = None,
    max_age_seconds: int = 300,
    now_ts: int | None = None,
) -> tuple[bool, str]:
    """Verify webhook signature and return ``(is_valid, reason)``.

    If ``signature_v2`` is provided, verifies V2 ONLY (never downgrades to
    legacy on failure or replay timeout). Otherwise verifies ``signature_legacy``.
    """
    if not secret:
        return False, "missing webhook secret"

    secret_bytes = secret.encode("utf-8")

    if signature_v2 is not None and signature_v2.strip() != "":
        ts_val: int | None = None
        v1_sigs: list[str] = []
        for part in signature_v2.split(","):
            item = part.strip()
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == "t":
                if ts_val is not None:
                    return False, "duplicate timestamp in X-Bill-Breaker-Signature-V2"
                try:
                    ts_val = int(v)
                except ValueError:
                    return False, "invalid timestamp in X-Bill-Breaker-Signature-V2"
            elif k == "v1" and v:
                v1_sigs.append(v)

        if ts_val is None or not v1_sigs:
            return False, "malformed X-Bill-Breaker-Signature-V2 (expected t=<ts>,v1=<hex>)"

        if max_age_seconds < 0:
            return False, "max_age_seconds must be >= 0"

        now = int(time.time()) if now_ts is None else int(now_ts)
        skew = abs(now - ts_val)
        if skew > max_age_seconds:
            return (
                False,
                f"timestamp skew {skew}s exceeds max-age {max_age_seconds}s (possible replay)",
            )

        expected = hmac.new(
            secret_bytes,
            f"{ts_val}.".encode("utf-8") + payload_bytes,
            hashlib.sha256,
        ).hexdigest()
        if any(hmac.compare_digest(expected, sig) for sig in v1_sigs):
            return True, f"v2 signature valid (timestamp={ts_val}, skew={skew}s)"
        return False, "v2 HMAC digest mismatch"

    if signature_legacy is not None and signature_legacy.strip() != "":
        sig = signature_legacy.strip()
        prefix = "sha256="
        if not sig.startswith(prefix):
            return False, "malformed X-Bill-Breaker-Signature (expected sha256=<hex>)"
        provided = sig[len(prefix) :].strip()
        if not provided:
            return False, "empty digest in X-Bill-Breaker-Signature"
        expected = hmac.new(secret_bytes, payload_bytes, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, provided):
            return True, "legacy sha256 signature valid"
        return False, "legacy sha256 HMAC digest mismatch"

    return False, "no signature provided (pass --sig-v2 or --sig-legacy)"


def _read_payload(path_arg: str) -> bytes:
    if path_arg == "-":
        return sys.stdin.buffer.read()
    return Path(path_arg).read_bytes()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify ai-bill-breaker webhook HMAC signatures (V2 or legacy)."
    )
    parser.add_argument(
        "payload_file",
        nargs="?",
        default="-",
        help="Path to raw webhook payload file, or '-' to read from stdin (default: stdin).",
    )
    parser.add_argument(
        "--secret",
        default=os.environ.get("BILL_BREAKER_WEBHOOK_SECRET", ""),
        help="Webhook HMAC secret (defaults to BILL_BREAKER_WEBHOOK_SECRET env var).",
    )
    parser.add_argument(
        "--sig-v2",
        default=None,
        help="Value of X-Bill-Breaker-Signature-V2 header (t=<ts>,v1=<hex>).",
    )
    parser.add_argument(
        "--sig-legacy",
        default=None,
        help="Value of X-Bill-Breaker-Signature header (sha256=<hex>).",
    )
    parser.add_argument(
        "--max-age",
        type=int,
        default=300,
        help="Maximum allowed timestamp skew in seconds for V2 signatures (default: 300).",
    )
    parser.add_argument(
        "--now",
        type=int,
        default=None,
        help="Override current Unix timestamp for deterministic testing.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress output; communicate result via exit status only.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.secret:
        if not args.quiet:
            print(
                "ERROR: --secret (or BILL_BREAKER_WEBHOOK_SECRET) is required",
                file=sys.stderr,
            )
        return 2

    if args.max_age < 0:
        if not args.quiet:
            print("ERROR: --max-age must be >= 0", file=sys.stderr)
        return 2

    if not args.sig_v2 and not args.sig_legacy:
        if not args.quiet:
            print("ERROR: --sig-v2 or --sig-legacy is required", file=sys.stderr)
        return 2

    try:
        payload_bytes = _read_payload(args.payload_file)
    except OSError as exc:
        if not args.quiet:
            print(f"ERROR: failed to read payload: {exc}", file=sys.stderr)
        return 2

    ok, detail = verify_webhook_signature(
        payload_bytes=payload_bytes,
        secret=args.secret,
        signature_v2=args.sig_v2,
        signature_legacy=args.sig_legacy,
        max_age_seconds=args.max_age,
        now_ts=args.now,
    )

    if ok:
        if not args.quiet:
            print(f"OK: {detail}")
        return 0

    if not args.quiet:
        print(f"INVALID: {detail}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
