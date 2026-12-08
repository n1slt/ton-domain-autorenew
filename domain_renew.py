from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from ton_core import to_nano
from tonutils.contracts.wallet import (
    WalletV1R1, WalletV1R2, WalletV1R3,
    WalletV2R1, WalletV2R2,
    WalletV3R1, WalletV3R2,
    WalletV4R1, WalletV4R2,
    WalletV5Beta, WalletV5R1,
    WalletHighloadV2, WalletHighloadV3R1,
    WalletPreprocessedV2,
    WalletTg,
)

from ton_client import (
    DomainCheckResult,
    _format_safe_error,
    check_ton_domain,
    create_ton_client,
    normalize_ton_domain,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

load_dotenv(dotenv_path=ENV_PATH, override=True)

MIN_RENEWAL_GRAM = 0.015
DEFAULT_RENEWAL_GRAM = 0.015

WALLET_CLASSES = {
    "V1R1": WalletV1R1,
    "V1R2": WalletV1R2,
    "V1R3": WalletV1R3,
    "V2R1": WalletV2R1,
    "V2R2": WalletV2R2,
    "V3R1": WalletV3R1,
    "V3R2": WalletV3R2,
    "V4R1": WalletV4R1,
    "V4R2": WalletV4R2,
    "V5BETA": WalletV5Beta,
    "V5R1": WalletV5R1,
    "HIGHLOAD_V2": WalletHighloadV2,
    "HIGHLOAD_V3R1": WalletHighloadV3R1,
    "PREPROCESSED_V2": WalletPreprocessedV2,
    "WALLET_TG": WalletTg,
}

def get_wallet_version() -> str:
    raw = (os.getenv("TON_WALLET_VERSION") or "").strip().upper()
    return raw if raw in WALLET_CLASSES else "V5R1"


def get_wallet_class():
    return WALLET_CLASSES[get_wallet_version()]

_PLACEHOLDER_MNEMONICS = {
    "",
    "your_mnemonic_here",
    "changeme",
    "none",
    "null",
}


@dataclass
class RenewalPlan:
    domain: str
    target_address: Optional[str]
    amount_gram: float
    ready: bool
    reason: str
    renewal_needed: Optional[bool] = None
    days_left: Optional[int] = None


@dataclass
class RenewalExecutionResult:
    domain: str
    success: bool
    status: str
    amount_gram: float
    tx_summary: Optional[str] = None
    error: Optional[str] = None


def get_ton_mnemonic() -> list[str]:
    raw = (os.getenv("TON_MNEMONIC") or "").strip()
    if raw.lower() in _PLACEHOLDER_MNEMONICS:
        return []
    words = raw.split()
    if len(words) not in {12, 24}:
        return []
    return words


def get_renewal_amount_gram(default: float = DEFAULT_RENEWAL_GRAM) -> float:
    raw = (os.getenv("RENEWAL_AMOUNT_GRAM") or os.getenv("RENEWAL_AMOUNT_TON") or "").strip()
    if not raw:
        return default
    try:
        val = float(raw.replace(",", "."))
        return val if val >= MIN_RENEWAL_GRAM else default
    except ValueError:
        return default


def _format_tx_summary(
    tx_ref: object,
    destination: str,
    amount_gram: float,
    comment: Optional[str] = "renew",
) -> str:
    suffix = f", comment: {comment}" if comment else ""
    if tx_ref is not None:
        raw = str(tx_ref).strip()
        if raw and "< Tl-B" not in raw and "<Cell" not in raw and len(raw) <= 128:
            return raw
    return f"отправлено на {destination} ({amount_gram} GRAM{suffix})"


async def build_renewal_plan(
    raw_domain: str,
    amount_gram: Optional[float] = None,
    force: bool = False,
) -> RenewalPlan:
    domain = normalize_ton_domain(raw_domain)
    fee = amount_gram if amount_gram is not None else get_renewal_amount_gram()

    if not domain:
        return RenewalPlan(
            domain=(raw_domain or "").strip()[:40],
            target_address=None,
            amount_gram=fee,
            ready=False,
            reason="Некорректное имя .ton-домена",
        )

    check: DomainCheckResult = await check_ton_domain(domain)

    if not check.exists or not check.contract_address:
        return RenewalPlan(
            domain=domain,
            target_address=None,
            amount_gram=fee,
            ready=False,
            reason=check.error or check.status or "Домен не найден",
            renewal_needed=check.renewal_needed,
            days_left=check.days_left,
        )

    if check.renewal_needed is False and not force:
        return RenewalPlan(
            domain=domain,
            target_address=check.contract_address,
            amount_gram=fee,
            ready=False,
            reason=f"Продление не требуется (осталось {check.days_left} дн.)",
            renewal_needed=False,
            days_left=check.days_left,
        )

    words = get_ton_mnemonic()
    if not words:
        return RenewalPlan(
            domain=domain,
            target_address=check.contract_address,
            amount_gram=fee,
            ready=False,
            reason="Не задана фраза TON_MNEMONIC (12 или 24 слова)",
            renewal_needed=check.renewal_needed,
            days_left=check.days_left,
        )

    return RenewalPlan(
        domain=domain,
        target_address=check.contract_address,
        amount_gram=fee,
        ready=True,
        reason="План готов",
        renewal_needed=check.renewal_needed,
        days_left=check.days_left,
    )


async def execute_domain_renewal(
    plan: RenewalPlan,
    comment: Optional[str] = "renew",
) -> RenewalExecutionResult:
    if not plan.ready or not plan.target_address:
        return RenewalExecutionResult(
            domain=plan.domain,
            success=False,
            status="Отменено",
            amount_gram=plan.amount_gram,
            error=plan.reason,
        )

    words = get_ton_mnemonic()
    if not words:
        return RenewalExecutionResult(
            domain=plan.domain,
            success=False,
            status="Ошибка",
            amount_gram=plan.amount_gram,
            error="Не задан TON_MNEMONIC",
        )

    client = create_ton_client()
    try:
        async with client:
            WalletClass = get_wallet_class()
            created = WalletClass.from_mnemonic(client, words)
            wallet = created[0] if isinstance(created, tuple) else created
            transfer_kwargs = {
                "destination": plan.target_address,
                "amount": to_nano(plan.amount_gram),
            }
            if comment:
                transfer_kwargs["body"] = comment
            tx_ref = await wallet.transfer(**transfer_kwargs)
            return RenewalExecutionResult(
                domain=plan.domain,
                success=True,
                status="Отправлено",
                amount_gram=plan.amount_gram,
                tx_summary=_format_tx_summary(
                    tx_ref, plan.target_address, plan.amount_gram, comment
                ),
            )
    except Exception as exc:
        return RenewalExecutionResult(
            domain=plan.domain,
            success=False,
            status="Ошибка отправки",
            amount_gram=plan.amount_gram,
            error=_format_safe_error(exc),
        )