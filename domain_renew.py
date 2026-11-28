from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv
from ton_core import to_nano
from tonutils.contracts.wallet import WalletV5R1

from ton_client import (
    DomainCheckResult,
    _format_safe_error,
    check_ton_domain,
    create_ton_client,
    normalize_ton_domain,
)

load_dotenv(override=True)

# Минимальная сумма под газ контракта, чтобы перевод не отвалился по комиссии
MIN_RENEWAL_GRAM = 0.015
DEFAULT_RENEWAL_GRAM = 0.015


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
    # Читаем сид-фразу из окружения и проверяем стандартную длину (12 или 24 слова)
    raw = (os.getenv("TON_MNEMONIC") or "").strip()
    words = raw.split()
    if len(words) not in {12, 24}:
        return []
    return words


def get_renewal_amount_gram(default: float = DEFAULT_RENEWAL_GRAM) -> float:
    raw = (os.getenv("RENEWAL_AMOUNT_GRAM") or "").strip()
    if not raw:
        return default
    try:
        val = float(raw.replace(",", "."))
        return val if val >= MIN_RENEWAL_GRAM else default
    except ValueError:
        return default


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

    if not get_ton_mnemonic():
        return RenewalPlan(
            domain=domain,
            target_address=check.contract_address,
            amount_gram=fee,
            ready=False,
            reason="Не задана фраза TON_MNEMONIC",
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
    client = create_ton_client()
    try:
        async with client:
            wallet, _, _, _ = WalletV5R1.from_mnemonic(client, words)
            kwargs = {
                "destination": plan.target_address,
                "amount": to_nano(plan.amount_gram),
            }
            if comment:
                kwargs["body"] = comment
            await wallet.transfer(**kwargs)
            return RenewalExecutionResult(
                domain=plan.domain,
                success=True,
                status="Отправлено",
                amount_gram=plan.amount_gram,
                tx_summary=f"{plan.amount_gram} GRAM -> {plan.target_address}",
            )
    except Exception as exc:
        return RenewalExecutionResult(
            domain=plan.domain,
            success=False,
            status="Ошибка отправки",
            amount_gram=plan.amount_gram,
            error=_format_safe_error(exc),
        )