from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import questionary
from dotenv import load_dotenv
from rich.console import Console

from domain_renew import (
    MIN_RENEWAL_GRAM,
    build_renewal_plan,
    execute_domain_renewal,
    get_renewal_amount_gram,
    get_ton_mnemonic,
)
from ton_client import (
    MAX_THRESHOLD_DAYS,
    MIN_THRESHOLD_DAYS,
    DomainCheckResult,
    _format_safe_error,
    check_ton_domain,
    clear_cached_contracts,
    get_renewal_threshold_days,
    get_ton_api_key,
    load_cached_contracts,
    normalize_ton_domain,
    remove_cached_domains,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
WATCHED_DOMAINS_PATH = BASE_DIR / "watched_domains.json"

load_dotenv(dotenv_path=ENV_PATH, override=True)
console = Console()

MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 168
DEFAULT_INTERVAL_HOURS = 24


def _format_utc_date(timestamp: int) -> str:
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


def _load_watched_domains() -> list[str]:
    if WATCHED_DOMAINS_PATH.exists():
        try:
            data = json.loads(WATCHED_DOMAINS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return _split_domains(" ".join(str(x) for x in data))
        except Exception:
            pass

    raw_env = (os.getenv("WATCH_DOMAINS") or "").strip()
    if raw_env:
        migrated = _split_domains(raw_env)
        _save_watched_domains(migrated)
        return migrated
    return []


def _save_watched_domains(domains: list[str]) -> None:
    cleaned = [d for d in _split_domains(" ".join(domains)) if normalize_ton_domain(d)]
    payload = json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n"
    tmp_path = WATCHED_DOMAINS_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(WATCHED_DOMAINS_PATH)


def _get_check_interval_hours(default: int = DEFAULT_INTERVAL_HOURS) -> int:
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    raw = (os.getenv("CHECK_INTERVAL_HOURS") or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if MIN_INTERVAL_HOURS <= val <= MAX_INTERVAL_HOURS else default
    except ValueError:
        return default


def _upsert_env_value(key: str, value: str) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    sanitized_value = value.replace("\r", "").replace("\n", "").strip()
    new_line = f"{key}={sanitized_value}"
    updated = False
    out: list[str] = []

    for line in lines:
        if line.strip().startswith(f"{key}=") or line.startswith(f"{key}="):
            if not updated:
                out.append(new_line)
                updated = True
        else:
            out.append(line)

    if not updated:
        out.append(new_line)

    tmp_env = ENV_PATH.with_suffix(".env.tmp")
    tmp_env.write_text("\n".join(out) + "\n", encoding="utf-8")
    tmp_env.replace(ENV_PATH)
    load_dotenv(dotenv_path=ENV_PATH, override=True)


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
    return await asyncio.gather(*(check_ton_domain(item) for item in domains))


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


async def _background_loop(domains: list[str], interval_hours: int) -> None:
    console.print(
        f"[green]Мониторинг запущен[/green] "
        f"(доменов: {len(domains)}, интервал: {interval_hours} ч.). Остановка: Ctrl+C."
    )
    while True:
        now_label = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        console.print(f"\n[dim][{now_label}] Проверка...[/dim]")
        try:
            for domain in domains:
                plan = await build_renewal_plan(domain)
                if plan.ready:
                    res = await execute_domain_renewal(plan)
                    detail = res.error or res.tx_summary or "OK"
                    console.print(f"  {domain}: {res.status} — {detail}")
                else:
                    console.print(f"  {domain}: {plan.reason}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            console.print(f"  [red]Сбой цикла:[/red] {_format_safe_error(exc)}")
        await asyncio.sleep(interval_hours * 3600)


def run_background_monitor() -> None:
    domains = _load_watched_domains()
    if not domains:
        raw = questionary.text(
            "Домены для мониторинга (через пробел или запятую, например rammstein.ton):"
        ).ask()
        if not raw:
            return
        domains = [d for d in _split_domains(raw) if normalize_ton_domain(d)]
        if not domains:
            console.print("[yellow]Корректные .ton-домены не указаны.[/yellow]")
            return
        _save_watched_domains(domains)

    threshold_days = get_renewal_threshold_days()
    amount_gram = get_renewal_amount_gram()
    interval_hours = _get_check_interval_hours()
    has_mnemonic = bool(get_ton_mnemonic())

    console.print("\n[yellow]Предупреждение перед запуском фонового мониторинга:[/yellow]")
    console.print(f"  Домены: {', '.join(domains)}")
    console.print(
        f"  Порог продления: {threshold_days} дн. | Сумма: {amount_gram} GRAM | Интервал: {interval_hours} ч."
    )
    console.print(f"  Сид-фраза задана: {'Да' if has_mnemonic else 'Нет'}")
    console.print(
        "  Если срок домена меньше или равен порогу и задана сид-фраза, "
        "средства будут списаны автоматически."
    )
    console.print(
        "  Пока идёт цикл, меню в этом окне недоступно. "
        "Для возврата в меню нажмите Ctrl+C."
    )

    if not questionary.confirm("Запустить фоновый мониторинг?", default=False).ask():
        console.print("[yellow]Запуск отменён.[/yellow]")
        return

    try:
        asyncio.run(_background_loop(domains, interval_hours))
    except KeyboardInterrupt:
        console.print("\n[yellow]Мониторинг остановлен.[/yellow]")


def _manage_contract_cache() -> None:
    cache = load_cached_contracts()
    if not cache:
        console.print("[dim]Кэш контрактов пуст.[/dim]")
        return

    console.print("[bold]Сохранённые контракты:[/bold]")
    for dom, addr in cache.items():
        console.print(f"  {dom} -> {addr}")

    action = questionary.select(
        "Кэш контрактов:",
        choices=[
            "Выбрать домены для удаления",
            "Очистить весь кэш",
            "Назад",
        ],
    ).ask()

    if action == "Выбрать домены для удаления":
        console.print("[dim]Пробел — отметить, A — выбрать все, I — инвертировать, Enter — удалить.[/dim]")
        selected = questionary.checkbox(
            "Домены для удаления из кэша:",
            choices=list(cache.keys()),
        ).ask()
        if selected:
            removed = remove_cached_domains(selected)
            console.print(f"[green]Удалено записей: {removed}.[/green]")
    elif action == "Очистить весь кэш":
        if questionary.confirm("Удалить все записи из кэша контрактов?", default=False).ask():
            removed = clear_cached_contracts()
            console.print(f"[green]Удалено записей: {removed}.[/green]")


def _edit_secret_setting(env_key: str, label: str, validator=None) -> None:
    current_set = bool(get_ton_api_key()) if env_key == "TON_API_KEY" else bool(get_ton_mnemonic())
    choices = ["Задать / обновить", "Назад"]
    if current_set:
        choices.insert(1, "Очистить значение")

    mode = questionary.select(f"{label}:", choices=choices).ask()
    if mode is None or mode == "Назад":
        return

    if mode == "Очистить значение":
        if questionary.confirm(f"Удалить {env_key} из .env?", default=False).ask():
            _upsert_env_value(env_key, "")
            console.print(f"[green]{env_key} очищен.[/green]")
        return

    raw = questionary.password(f"Новое значение {label}:").ask()
    if not raw or not raw.strip():
        console.print("[dim]Изменений нет.[/dim]")
        return

    cleaned = raw.strip()
    if validator is not None:
        ok, err_msg = validator(cleaned)
        if not ok:
            console.print(f"[yellow]{err_msg}[/yellow]")
            return

    _upsert_env_value(env_key, cleaned)
    console.print(f"[green]{env_key} сохранён.[/green]")


def _validate_mnemonic(value: str) -> tuple[bool, str]:
    words = value.split()
    if len(words) not in {12, 24}:
        return False, "Нужно ровно 12 или 24 слова."
    return True, ""


def _print_config_summary() -> None:
    cache = load_cached_contracts()
    watched = _load_watched_domains()
    console.print(f"Порог продления: {get_renewal_threshold_days()} дн.")
    console.print(f"Сумма продления: {get_renewal_amount_gram()} GRAM")
    console.print(f"Интервал проверки: {_get_check_interval_hours()} ч.")
    console.print(f"Домены мониторинга: {', '.join(watched) if watched else 'не заданы'}")
    console.print(f"Кэш контрактов: {len(cache)} домен(ов)")
    console.print(f"TON_API_KEY задан: {bool(get_ton_api_key())}")
    console.print(f"TON_MNEMONIC задан: {bool(get_ton_mnemonic())}")


def show_config() -> None:
    while True:
        console.print()
        _print_config_summary()
        action = questionary.select(
            "Настройки:",
            choices=[
                "Порог продления (дней)",
                "Сумма продления (GRAM)",
                "Интервал проверки (часов)",
                "Домены мониторинга",
                "TON_API_KEY",
                "TON_MNEMONIC",
                "Кэш контрактов",
                "Назад",
            ],
        ).ask()

        if action is None or action == "Назад":
            return

        if action == "Порог продления (дней)":
            cur = get_renewal_threshold_days()
            raw = questionary.text(
                f"Новый порог ({MIN_THRESHOLD_DAYS}..{MAX_THRESHOLD_DAYS}):",
                default=str(cur),
            ).ask()
            if raw and raw.strip():
                try:
                    val = int(raw.strip())
                    if MIN_THRESHOLD_DAYS <= val <= MAX_THRESHOLD_DAYS:
                        _upsert_env_value("RENEWAL_THRESHOLD_DAYS", str(val))
                        console.print("[green]Сохранено.[/green]")
                    else:
                        console.print(
                            f"[yellow]Допустимый диапазон: {MIN_THRESHOLD_DAYS}..{MAX_THRESHOLD_DAYS}.[/yellow]"
                        )
                except ValueError:
                    console.print("[yellow]Некорректное число.[/yellow]")

        elif action == "Сумма продления (GRAM)":
            cur = get_renewal_amount_gram()
            raw = questionary.text(
                f"Новая сумма (от {MIN_RENEWAL_GRAM} GRAM):",
                default=str(cur),
            ).ask()
            if raw and raw.strip():
                try:
                    val = float(raw.strip().replace(",", "."))
                    if val >= MIN_RENEWAL_GRAM:
                        _upsert_env_value("RENEWAL_AMOUNT_GRAM", str(val))
                        console.print("[green]Сохранено.[/green]")
                    else:
                        console.print(
                            f"[yellow]Сумма должна быть не меньше {MIN_RENEWAL_GRAM} GRAM.[/yellow]"
                        )
                except ValueError:
                    console.print("[yellow]Некорректная сумма.[/yellow]")

        elif action == "Интервал проверки (часов)":
            cur = _get_check_interval_hours()
            raw = questionary.text(
                f"Новый интервал ({MIN_INTERVAL_HOURS}..{MAX_INTERVAL_HOURS}):",
                default=str(cur),
            ).ask()
            if raw and raw.strip():
                try:
                    val = int(raw.strip())
                    if MIN_INTERVAL_HOURS <= val <= MAX_INTERVAL_HOURS:
                        _upsert_env_value("CHECK_INTERVAL_HOURS", str(val))
                        console.print("[green]Сохранено.[/green]")
                    else:
                        console.print(
                            f"[yellow]Допустимый диапазон: {MIN_INTERVAL_HOURS}..{MAX_INTERVAL_HOURS}.[/yellow]"
                        )
                except ValueError:
                    console.print("[yellow]Некорректное число.[/yellow]")

        elif action == "Домены мониторинга":
            watched = _load_watched_domains()
            raw = questionary.text(
                "Домены через запятую/пробел (пусто — очистить):",
                default=",".join(watched),
            ).ask()
            if raw is not None:
                cleaned = [d for d in _split_domains(raw) if normalize_ton_domain(d)]
                _save_watched_domains(cleaned)
                console.print("[green]Список доменов сохранён в watched_domains.json.[/green]")

        elif action == "TON_API_KEY":
            _edit_secret_setting("TON_API_KEY", "TON_API_KEY")

        elif action == "TON_MNEMONIC":
            _edit_secret_setting("TON_MNEMONIC", "TON_MNEMONIC", validator=_validate_mnemonic)

        elif action == "Кэш контрактов":
            _manage_contract_cache()


def main() -> None:
    while True:
        choice = questionary.select(
            "TON domains:",
            choices=[
                "Проверить домены",
                "Продлить домен",
                "Фоновый мониторинг",
                "Настройки",
                "Выход",
            ],
        ).ask()

        if choice == "Проверить домены":
            check_domains()
        elif choice == "Продлить домен":
            renew_domain()
        elif choice == "Фоновый мониторинг":
            run_background_monitor()
        elif choice == "Настройки":
            show_config()
        else:
            break


if __name__ == "__main__":
    main()