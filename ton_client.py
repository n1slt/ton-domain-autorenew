from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import aiohttp
from dotenv import load_dotenv
from ton_core import Address, DNSCategory, NetworkGlobalID
from tonutils.clients import ToncenterClient
from tonutils.contracts.dns import TONDNSItem

load_dotenv(override=True)

TONCENTER_V3_BASE = "https://toncenter.com/api/v3"

_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9-]+$")
_PLACEHOLDER_KEYS = {"", "your_api_key_here", "changeme", "none", "null"}
_YEAR_SECONDS = 365 * 86400

DEFAULT_THRESHOLD_DAYS = 30


@dataclass
class DomainCheckResult:
    domain: str
    exists: bool
    contract_address: Optional[str] = None
    expires_at: Optional[int] = None
    days_left: Optional[int] = None
    renewal_needed: Optional[bool] = None
    status: str = ""
    error: Optional[str] = None


def get_ton_api_key() -> str:
    load_dotenv(override=True)
    raw_key = (os.getenv("TON_API_KEY") or "").strip()
    return "" if raw_key.lower() in _PLACEHOLDER_KEYS else raw_key


def get_renewal_threshold_days(default: int = DEFAULT_THRESHOLD_DAYS) -> int:
    load_dotenv(override=True)
    raw = (os.getenv("RENEWAL_THRESHOLD_DAYS") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def normalize_ton_domain(raw_domain: str) -> Optional[str]:
    if not isinstance(raw_domain, str):
        return None
    cleaned = raw_domain.strip().lower()
    if not cleaned:
        return None
    label = cleaned[:-4] if cleaned.endswith(".ton") else cleaned
    if not (4 <= len(label) <= 126) or not _DOMAIN_LABEL_RE.fullmatch(label):
        return None
    if label.startswith("-") or label.endswith("-") or "--" in label:
        return None
    return f"{label}.ton"


def create_ton_client() -> ToncenterClient:
    api_key = get_ton_api_key()
    return ToncenterClient(
        network=NetworkGlobalID.MAINNET,
        api_key=api_key,
        rps_limit=10 if api_key else 1,
    )


def _format_safe_error(exc: Exception) -> str:
    msg = str(exc)
    api_key = get_ton_api_key()
    if api_key and api_key in msg:
        msg = msg.replace(api_key, "***")
    return f"{type(exc).__name__}: {msg}"


def _format_address(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Address):
        return value.to_str(is_user_friendly=True)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return Address(raw).to_str(is_user_friendly=True)
    except Exception:
        return raw


def _extract_address_from_dns_record(record: Any) -> Optional[str]:
    if record is None:
        return None
    if isinstance(record, Address):
        return _format_address(record)
    val = getattr(record, "value", None)
    if val is not None:
        return _format_address(val)
    if isinstance(record, (tuple, list)) and len(record) >= 2:
        return _extract_address_from_dns_record(record[1])
    return None


def _compute_expiration_state(
    expires_at: Optional[int], threshold_days: int
) -> tuple[Optional[int], Optional[bool]]:
    if expires_at is None:
        return None, None
    now_ts = int(datetime.now(timezone.utc).timestamp())
    days_left = (expires_at - now_ts) // 86400
    return days_left, days_left <= threshold_days


def _parse_int_from_stack_item(item: Any) -> Optional[int]:
    if isinstance(item, int):
        return item
    if isinstance(item, str):
        try:
            return int(item, 0)
        except ValueError:
            return None
    if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] in {"num", "int"}:
        return _parse_int_from_stack_item(item[1])
    return None


async def _lookup_nft_item_address_v3(domain: str) -> Optional[Address]:
    headers = {"X-API-Key": get_ton_api_key()} if get_ton_api_key() else {}
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{TONCENTER_V3_BASE}/dns/records",
                params={"domain": domain, "limit": "5"},
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
    except Exception:
        return None

    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list) or not records:
        return None

    address_book = (
        data.get("address_book") if isinstance(data.get("address_book"), dict) else {}
    )
    for rec in records:
        if not isinstance(rec, dict):
            continue
        raw_nft = rec.get("nft_item_address")
        if not isinstance(raw_nft, str) or not raw_nft.strip():
            continue
        book_entry = address_book.get(raw_nft.strip())
        friendly = book_entry.get("user_friendly") if isinstance(book_entry, dict) else None
        try:
            return Address(friendly or raw_nft.strip())
        except Exception:
            continue
    return None


async def _read_nft_expiry(
    client: ToncenterClient, addr: Address
) -> tuple[bool, Optional[int], Optional[str]]:
    try:
        item = await TONDNSItem.from_address(client, addr)
        if not getattr(item, "is_active", False) and hasattr(item, "refresh"):
            await item.refresh()
        if not getattr(item, "is_active", False):
            return False, None, None

        last_fill: Optional[int] = None
        attr_val = getattr(item, "last_fill_up_time", None)
        if isinstance(attr_val, int) and attr_val > 0:
            last_fill = attr_val

        if (last_fill is None or last_fill <= 0) and hasattr(item, "get_last_fill_up_time"):
            g_val = await item.get_last_fill_up_time()
            if isinstance(g_val, int) and g_val > 0:
                last_fill = g_val

        if last_fill is None or last_fill <= 0:
            stack = await client.run_get_method(addr, "get_nft_data", [])
            if isinstance(stack, list) and len(stack) >= 8:
                cand = _parse_int_from_stack_item(stack[7])
                if isinstance(cand, int) and cand > 0:
                    last_fill = cand

        if isinstance(last_fill, int) and last_fill > 0:
            return True, last_fill + _YEAR_SECONDS, None

        return True, None, "Не удалось получить last_fill_up_time"
    except Exception as exc:
        return False, None, _format_safe_error(exc)


async def check_ton_domain(raw_domain: str) -> DomainCheckResult:
    domain = normalize_ton_domain(raw_domain)
    if not domain:
        return DomainCheckResult(
            domain=(raw_domain or "").strip()[:128],
            exists=False,
            status="Некорректное имя домена",
            error="Имя .ton-домена: от 4 до 126 символов (a-z, 0-9, -)",
        )

    threshold_days = get_renewal_threshold_days()
    client = create_ton_client()

    try:
        async with client:
            nft_addr = await _lookup_nft_item_address_v3(domain)

            if nft_addr is not None:
                is_active, expires_at, err = await _read_nft_expiry(client, nft_addr)
                if is_active:
                    fmt_addr = _format_address(nft_addr)
                    days_left, renewal_needed = _compute_expiration_state(
                        expires_at, threshold_days
                    )
                    return DomainCheckResult(
                        domain=domain,
                        exists=True,
                        contract_address=fmt_addr,
                        expires_at=expires_at,
                        days_left=days_left,
                        renewal_needed=renewal_needed,
                        status="Найден",
                        error=err,
                    )

            wallet_rec = await client.dnsresolve(domain, category=DNSCategory.WALLET)
            wallet_addr = _extract_address_from_dns_record(wallet_rec)
            if wallet_addr:
                return DomainCheckResult(
                    domain=domain,
                    exists=True,
                    contract_address=wallet_addr,
                    status="Найден (указан wallet-адрес, срок не получен)",
                )

            return DomainCheckResult(
                domain=domain,
                exists=False,
                status="Не найден или записи не заданы",
            )
    except Exception as exc:
        return DomainCheckResult(
            domain=domain,
            exists=False,
            status="Ошибка сети",
            error=_format_safe_error(exc),
        )