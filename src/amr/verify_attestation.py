"""Offline verifier for mandate attestations (for the third party that receives one).

Usage:
    python -m amr.verify_attestation ATTESTATION --public-key registry.pub
        [--audience ME] [--issuer amr://registry] [--leeway 30]
        [--agent-challenge=CHALLENGE --agent-proof=SIGNATURE | --allow-unproven-agent]

ATTESTATION is the compact JWS itself, a file that contains it, or "-" for stdin.
The public key file is the PEM, or the JSON returned by get_registry_public_key.
An attestation bound to its agent's key (cnf) needs the agent's signature of your own
fresh challenge; --allow-unproven-agent only reads the document, without that proof.
No network call, no database. Prints the result as JSON; exit code 0 if valid,
1 if not (including an unusable key), 2 if the key file cannot be read.
"""

import argparse
import json
import sys
from pathlib import Path

from amr.attestation import verify_attestation


def _read_attestation(value: str) -> str:
    if value == "-":
        return sys.stdin.read().strip()
    try:
        return Path(value).read_text(encoding="utf-8").strip()
    except OSError:  # not a readable file: the attestation itself
        return value.strip()


def _read_public_key(path: Path) -> bytes:
    content = path.read_bytes()
    if content.lstrip().startswith(b"{"):
        try:
            return json.loads(content)["public_key_pem"].encode("ascii")
        except (ValueError, KeyError, TypeError, AttributeError):
            return content  # reported as public_key_invalid
    return content


def main(argv: list[str] | None = None) -> int:
    """Verify one attestation and print the result; return the exit code."""
    parser = argparse.ArgumentParser(
        prog="python -m amr.verify_attestation",
        description="Verify an AMR mandate attestation offline.",
    )
    parser.add_argument("attestation", help="compact JWS, a file containing it, or -")
    parser.add_argument(
        "--public-key", required=True, help="registry public key (PEM or JSON file)"
    )
    parser.add_argument("--audience", default=None, help="who you are, if it is addressed")
    parser.add_argument("--issuer", default=None, help="registry issuer you expect")
    parser.add_argument("--leeway", type=int, default=0, help="clock skew tolerated (s)")
    parser.add_argument(
        "--agent-challenge", default=None, help="the fresh challenge you sent the agent"
    )
    parser.add_argument(
        "--agent-proof",
        default=None,
        help="the agent's signature of it, base64url; write --agent-proof=...",
    )
    parser.add_argument(
        "--allow-unproven-agent",
        action="store_true",
        help="read an attestation bound to an agent key without asking for its proof",
    )
    args = parser.parse_args(argv)

    try:
        public_key_pem = _read_public_key(Path(args.public_key))
    except OSError as exc:
        print(json.dumps({"valid": False, "reason": "public_key_unreadable",
                          "detail": str(exc)}))
        return 2
    result = verify_attestation(
        _read_attestation(args.attestation),
        public_key_pem,
        audience=args.audience,
        issuer=args.issuer,
        leeway=args.leeway,
        agent_challenge=args.agent_challenge,
        agent_proof=args.agent_proof,
        allow_unproven_agent=args.allow_unproven_agent,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
