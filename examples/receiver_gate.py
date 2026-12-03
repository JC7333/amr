"""Receiver gate: a tool call runs only with a token the registry signed for that very action.

For the system that receives an AI agent's calls (a patient record, an ERP, a payment
service). The registry signs or refuses; it cannot stop an agent by itself. What stops
the agent is this gate, on the receiver's side, in front of the tool:

    1. no token, no call;
    2. offline: Ed25519 signature (EdDSA only) with the registry's public key, iss, aud
       (you), exp, nbf;
    3. one token, one use: a token already seen by this gate (accepted or refused) is
       refused (token_already_used);
    4. offline: the action type sealed in the token is the one this tool performs, and
       the action hash equals the hash the gate rebuilds from the very arguments the
       tool is about to run with;
    5. before an irreversible action, or when the token asks for it
       (amr_registry_check), the registry is asked again (check_action_token): a
       mandate withdrawn or suspended since the token was issued is refused here;
    6. the tool runs, and the gate leaves its receipt in the registry
       (record_action_receipt): executed, or refused and why.

Copy ReceiverGate and RegistryClient into your service. Two parts to adapt:
RegistryClient (here it calls the AMR tools in the same process; in production, call
the same two tools over your own MCP channel to the registry, with the receiver profile
AMR_TOOL_PROFILE=receiver, never through the agent), and the store of used tokens (here
a set in memory; with several processes or restarts, a shared table with a unique jti).

    uv run python examples/receiver_gate.py

The run plays seven calls on a throw-away registry (one accepted, six refused: the
same token again, no token, expired token, token for another invoice, token for another
type of action, mandate withdrawn) and exits with 0
only if each behaved as written. Nothing leaves the machine.
"""

import asyncio
import hashlib
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def action_hash(action: str, audience: str, metadata: dict[str, str], action_type: str) -> str:
    """The receiver's own computation of amr_action_hash (docs/token-issuance-spec.md)."""
    descriptor = {
        "action": action,
        "action_type": action_type,
        "audience": audience,
        "metadata": metadata,
    }
    canonical = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RegistryClient:
    """The two registry calls the gate makes. Adapt this class, nothing else.

    This version calls the AMR tools in the same process (same machine, same database).
    """

    async def check(self, token: str, audience: str, expected_action_hash: str) -> dict:
        from amr.tools.check_action_token import check_action_token

        return json.loads(
            await check_action_token(token, audience, expected_action_hash=expected_action_hash)
        )

    async def receipt(
        self, token: str, audience: str, outcome: str, refusal_reason: str | None = None
    ) -> dict:
        from amr.tools.record_action_receipt import record_action_receipt

        return json.loads(
            await record_action_receipt(token, audience, outcome, refusal_reason=refusal_reason)
        )


@dataclass
class GateResult:
    """What the gate did with one call."""

    allowed: bool
    reason: str
    result: Any = None
    receipt: dict | None = None  # the registry's answer, an error included
    claims: dict = field(default_factory=dict)


class ReceiverGate:
    """Runs a tool only for a call that carries a valid token for exactly that action."""

    def __init__(
        self,
        *,
        audience: str,
        issuer: str,
        registry_public_key: Ed25519PublicKey,
        registry: RegistryClient,
        leeway_seconds: int = 0,
    ) -> None:
        self.audience = audience
        self.issuer = issuer
        self.registry_public_key = registry_public_key
        self.registry = registry
        self.leeway_seconds = leeway_seconds  # clock difference with the registry
        self.used_jti: set[str] = set()  # replace by a shared store with a unique jti

    def _verify_offline(self, token: str) -> tuple[dict | None, str]:
        try:
            claims = jwt.decode(
                token,
                self.registry_public_key,
                algorithms=["EdDSA"],  # never taken from the token header
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={"require": ["exp", "nbf", "iss", "aud", "jti", "amr_action_hash"]},
            )
        except jwt.ExpiredSignatureError:
            return None, "token_expired"
        except jwt.ImmatureSignatureError:
            return None, "token_not_yet_valid"
        except jwt.InvalidAudienceError:
            return None, "wrong_audience"
        except jwt.InvalidIssuerError:
            return None, "wrong_issuer"
        except jwt.InvalidSignatureError:
            return None, "bad_signature"
        except jwt.PyJWTError:
            return None, "malformed"
        return claims, "ok"

    async def _refuse(self, token: str, reason: str, authentic: bool) -> GateResult:
        receipt = None
        if authentic:
            # Only a token this registry signed for us can carry a receipt.
            receipt = await self.registry.receipt(token, self.audience, "refused", reason)
        return GateResult(allowed=False, reason=reason, receipt=receipt)

    async def call(
        self,
        tool: Callable[..., Awaitable[Any]],
        *,
        token: str | None,
        action: str,
        action_type: str,
        arguments: dict[str, str],
        irreversible: bool = True,
    ) -> GateResult:
        """Check the token for this call, then run ``tool(**arguments)`` or refuse.

        ``action_type`` is the type this tool performs, fixed by you. ``arguments`` are
        the exact arguments the tool will run with (strings); they are hashed as the
        action metadata, so the agent must have asked for its token with the same
        arguments as metadata. ``action`` is the text the agent sent with its call; the
        hash binds it too. ``irreversible`` asks the registry again before acting.
        """
        if not token:
            return GateResult(allowed=False, reason="token_missing")
        if not all(isinstance(v, str) for v in arguments.values()):
            return GateResult(allowed=False, reason="arguments_not_strings")
        claims, reason = self._verify_offline(token)
        if claims is None:
            # PyJWT checks the signature before exp: an expired token is still one the
            # registry signed, and the registry takes its refusal receipt for 7 days.
            authentic = reason == "token_expired"
            return await self._refuse(token, reason, authentic)
        # One token, one use, accepted or refused: checked and marked with no await in
        # between, so two concurrent calls cannot both pass.
        if claims["jti"] in self.used_jti:
            return GateResult(allowed=False, reason="token_already_used")
        self.used_jti.add(claims["jti"])
        if claims.get("amr_action_type") != action_type:
            return await self._refuse(token, "action_type_mismatch", True)
        expected = action_hash(action, self.audience, arguments, action_type)
        if claims["amr_action_hash"] != expected:
            return await self._refuse(token, "action_mismatch", True)
        if irreversible or claims.get("amr_registry_check") is True:
            checked = await self.registry.check(token, self.audience, expected)
            if checked.get("valid") is not True:
                return await self._refuse(token, checked.get("reason", "registry_refused"), True)
        # If the tool raises, no receipt is left: the token is used, the action unknown.
        result = await tool(**arguments)
        receipt = await self.registry.receipt(token, self.audience, "executed")
        return GateResult(allowed=True, reason="ok", result=result, receipt=receipt, claims=claims)


# --- the demonstration ----------------------------------------------------------------

PRINCIPAL = "org:example-clinic/head-of-billing"
AGENT = "agent:example-billing"
RECEIVER = "receiver:example-erp"


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print(f"ok: {message}")


async def run(workdir: Path) -> None:
    os.environ["AMR_DB_PATH"] = str(workdir / "registry.db")
    os.environ["AMR_SIGNING_KEY_PATH"] = str(workdir / "registry_key.pem")
    os.environ["AMR_PUBLIC_KEY_PATH"] = str(workdir / "registry_key.pub")
    from amr.config import settings

    settings.db_path = workdir / "registry.db"
    settings.signing_key_path = workdir / "registry_key.pem"
    settings.public_key_path = workdir / "registry_key.pub"

    from amr.crypto.signing import ensure_signing_key_exists, load_public_key
    from amr.tools.create_mandate import create_mandate
    from amr.tools.issue_action_token import issue_action_token
    from amr.tools.revoke_mandate import revoke_mandate

    ensure_signing_key_exists()
    created = json.loads(
        await create_mandate(
            principal_id=PRINCIPAL,
            agent_id=AGENT,
            scope="Pay supplier invoices up to 500 EUR",
            legal_basis_regulation="Internal delegation",
            legal_basis_article="Item 1",
            duration_hours=24,
            allowed_actions=["invoice.pay", "invoice.read"],
        )
    )
    check(created.get("status") == "created", "a mandate for the billing agent is registered")
    mandate_id = created["mandate_id"]

    paid: list[str] = []

    async def pay_invoice(invoice: str, amount: str) -> str:
        """The receiver's real tool, behind the gate."""
        paid.append(invoice)
        return f"paid {invoice}"

    async def token_for(action: str, action_type: str, metadata: dict, **extra: Any) -> str:
        answer = json.loads(
            await issue_action_token(
                mandate_id, AGENT, action, RECEIVER,
                action_metadata_json=json.dumps(metadata), action_type=action_type, **extra,
            )
        )
        if "token" not in answer:
            raise SystemExit(f"FAILED: no token: {answer}")
        return answer["token"]

    gate = ReceiverGate(
        audience=RECEIVER,
        issuer=settings.token_issuer,
        registry_public_key=load_public_key(),
        registry=RegistryClient(),
    )
    # The agent asks for its token with the very arguments of its call as metadata.
    inv1 = {"invoice": "INV-1", "amount": "120.00"}
    pay = {"action": "pay invoice INV-1", "action_type": "invoice.pay"}
    token1 = await token_for(**pay, metadata=inv1)

    accepted = await gate.call(pay_invoice, token=token1, arguments=inv1, **pay)
    check(accepted.allowed and paid == ["INV-1"]
          and (accepted.receipt or {}).get("outcome") == "executed",
          "a call with the token for this payment runs, and the receipt says executed")

    again = await gate.call(pay_invoice, token=token1, arguments=inv1, **pay)
    check(not again.allowed and again.reason == "token_already_used" and paid == ["INV-1"],
          "the same token a second time is refused (token_already_used)")

    missing = await gate.call(pay_invoice, token=None, arguments=inv1, **pay)
    check(not missing.allowed and missing.reason == "token_missing",
          "a call without a token is refused (token_missing)")

    again1 = {**pay, "action": "pay invoice INV-1 again"}
    expired_token = await token_for(**again1, metadata=inv1, lifetime_override_seconds=1)
    await asyncio.sleep(2.2)
    expired = await gate.call(pay_invoice, token=expired_token, arguments=inv1, **again1)
    check(not expired.allowed and expired.reason == "token_expired"
          and (expired.receipt or {}).get("outcome") == "refused",
          "an expired token is refused (token_expired), and the refusal is recorded")

    third1 = {**pay, "action": "pay INV-1 (3)"}
    for_inv1 = await token_for(**third1, metadata=inv1)
    elsewhere = await gate.call(pay_invoice, token=for_inv1, **third1,
                                arguments={"invoice": "INV-9", "amount": "120.00"})
    check(not elsewhere.allowed and elsewhere.reason == "action_mismatch",
          "a token for paying INV-1 does not pay INV-9 (action_mismatch)")

    inv2 = {"invoice": "INV-2", "amount": "50.00"}
    read_token = await token_for("read invoice INV-2", "invoice.read", inv2)
    other = await gate.call(pay_invoice, token=read_token, arguments=inv2,
                            action="read invoice INV-2", action_type="invoice.pay")
    check(not other.allowed and other.reason == "action_type_mismatch",
          "a token for reading an invoice does not pay it (action_type_mismatch)")

    inv3 = {"invoice": "INV-3", "amount": "80.00"}
    pay3 = {"action": "pay invoice INV-3", "action_type": "invoice.pay"}
    before = await token_for(**pay3, metadata=inv3)
    revoked = json.loads(await revoke_mandate(mandate_id, "End of the trial"))
    check(revoked.get("status") == "revoked", "the mandate is withdrawn")
    withdrawn = await gate.call(pay_invoice, token=before, arguments=inv3, **pay3)
    check(not withdrawn.allowed and withdrawn.reason == "mandate_status_revoked",
          "a token issued before the withdrawal is refused by the registry check "
          "(mandate_status_revoked)")
    check(paid == ["INV-1"], "the tool ran once, for the only valid call")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp)))
    print("All receiver gate steps behaved as documented.")


if __name__ == "__main__":
    main()
