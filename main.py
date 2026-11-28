from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone

import questionary
from dotenv import load_dotenv
from rich.console import Console

from domain_renew import build_renewal_plan, execute_domain_renewal
from ton_client import (
    DomainCheckResult,
    check_ton_domain,
    get_renewal_threshold_days,
    normalize_ton_domain,
)

load_dotenv(override=True)
console = Console()


def _format_utc_date(timestamp: int) -> str:
    # Переводим unix timestamp в читаемый UTC-формат для вывода в консоль
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _format_domain_label(value: str, max_len: int = 40) -> str:
    return value if len(value) <= max_len else f"{value[: max_len - 3]}..."


def _split_domains(raw_input: str) -> list[str]:
    parts = re.split(r"[\s,;]+", raw_input.strip())
    unique: list[str] = []
    seen: set[str] = set()

    for part in parts:
        cleaned = part.strip()
        if not cleaned:
            continue
        norm = normalize_ton_domain(cleaned)
        key = norm or cleaned.lower()
        if key not in seen:
            seen.add(key)
            unique.append(norm or cleaned)

    return unique


def _print_domain_result(result: DomainCheckResult, threshold_days: int) -> None:
    console.print(f"[bold]Домен:[/bold] {_format_domain_label(result.domain)}")
    console.print(f"[bold]Статус:[/bold] {result.status}")

    if result.error:
        console.print(f"[red]Детали:[/red] {result.error}")

    if not result.exists:
        return

    if result.contract_address:
        console.print(f"[bold]Контракт:[/bold] {result.contract_address}")

    if result.expires_at is not None and result.days_left is not None:
        console.print(f"[bold]Истекает:[/bold] {_format_utc_date(result.expires_at)}")
        console.print(
            f"[bold]Осталось:[/bold] {result.days_left} дн. "
            f"(порог: {threshold_days} дн.)"
        )
        if result.days_left < 0:
            console.print("[red]Срок действия домена истёк.[/red]")
        elif result.renewal_needed:
            console.print("[yellow]Попадает под порог продления.[/yellow]")
        else:
            console.print("[green]Срок действия в норме.[/green]")
    else:
        console.print("[dim]Дата истечения не получена.[/dim]")


async def _check_many(domains: list[str]) -> list[DomainCheckResult]:
    return [await check_ton_domain(item) for item in domains]


def check_domains() -> None:
    raw_domain = questionary.text(
        "Введите .ton-домен (или несколько через пробел/запятую):"
    ).ask()
    if raw_domain is None:
        return

    domains = _split_domains(raw_domain)
    if not domains:
        console.print("[yellow]Ввод пустой. Пример: rammstein.ton[/yellow]")
        return

    threshold_days = get_renewal_threshold_days()
    results = asyncio.run(_check_many(domains))

    for idx, res in enumerate(results):
        if idx > 0:
            console.print()
        _print_domain_result(res, threshold_days)


def renew_domain() -> None:
    raw_domain = questionary.text("Введите .ton-домен для продления:").ask()
    if raw_domain is None:
        return

    domain_input = raw_domain.strip()
    if not domain_input:
        console.print("[yellow]Ввод пустой. Пример: rammstein.ton[/yellow]")
        return

    plan = asyncio.run(build_renewal_plan(domain_input))
    console.print(f"[bold]Домен:[/bold] {_format_domain_label(plan.domain)}")
    console.print(f"[bold]Контракт:[/bold] {plan.target_address or 'не определён'}")
    console.print(f"[bold]Сумма:[/bold] {plan.amount_gram} GRAM")
    console.print(f"[bold]Статус плана:[/bold] {plan.reason}")

    if not plan.ready:
        return

    # Подтверждение отдельно перед отправкой, чтобы случайно не списать средства
    confirmed = questionary.confirm(
        f"Отправить {plan.amount_gram} GRAM на продление {plan.domain}?",
        default=False,
    ).ask()
    if not confirmed:
        console.print("[yellow]Отменено.[/yellow]")
        return

    result = asyncio.run(execute_domain_renewal(plan))
    console.print(f"[bold]Результат:[/bold] {result.status}")
    if result.error:
        console.print(f"[red]Детали:[/red] {result.error}")
    if result.tx_summary:
        console.print(f"[bold]Операция:[/bold] {result.tx_summary}")


def main() -> None:
    # Фоновый мониторинг и меню настроек добавим в следующих шагах
    while True:
        choice = questionary.select(
            "TON domains:",
            choices=[
                "Проверить домены",
                "Продлить домен",
                "Выход",
            ],
        ).ask()

        if choice == "Проверить домены":
            check_domains()
        elif choice == "Продлить домен":
            renew_domain()
        else:
            break


if __name__ == "__main__":
    main()