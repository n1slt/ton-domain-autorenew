from __future__ import annotations

import argparse
import asyncio
import csv
import ctypes
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.sax.saxutils as saxutils
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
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
    get_wallet_version,
)
from ton_client import (
    MAX_THRESHOLD_DAYS,
    MIN_THRESHOLD_DAYS,
    DomainCheckResult,
    _format_safe_error,
    check_ton_domain,
    clear_cached_contracts,
    create_ton_client,
    get_renewal_threshold_days,
    get_ton_api_key,
    load_cached_contracts,
    normalize_ton_domain,
    remove_cached_domains,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
WATCHED_DOMAINS_PATH = BASE_DIR / "watched_domains.json"
DAEMON_LOG_PATH = BASE_DIR / "daemon.log"
DAEMON_PID_PATH = BASE_DIR / "daemon.pid"
TASK_NAME = "TonDomainAutorenew"

load_dotenv(dotenv_path=ENV_PATH, override=True)
console = Console()
daemon_logger = logging.getLogger("ton_domain_daemon")

MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 168
DEFAULT_INTERVAL_HOURS = 3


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


def _setup_daemon_logging() -> None:
    daemon_logger.setLevel(logging.INFO)
    daemon_logger.propagate = False
    if daemon_logger.handlers:
        return

    handler = RotatingFileHandler(
        DAEMON_LOG_PATH,
        maxBytes=1_048_576,
        backupCount=3,
        encoding="utf-8",
    )
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    daemon_logger.addHandler(handler)

    def _excepthook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        daemon_logger.critical("Необработанное исключение", exc_info=(exc_type, exc_value, exc_tb))

    sys.excepthook = _excepthook


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid_file() -> int | None:
    if not DAEMON_PID_PATH.exists():
        return None
    try:
        pid = int(DAEMON_PID_PATH.read_text(encoding="utf-8").strip())
        return pid if pid > 0 else None
    except Exception:
        return None


def _write_pid_file(pid: int) -> None:
    tmp_pid = DAEMON_PID_PATH.with_suffix(".pid.tmp")
    tmp_pid.write_text(f"{pid}\n", encoding="utf-8")
    tmp_pid.replace(DAEMON_PID_PATH)


def _remove_pid_file() -> None:
    try:
        if DAEMON_PID_PATH.exists():
            DAEMON_PID_PATH.unlink()
    except Exception:
        pass


def _get_venv_pythonw() -> Path:
    pyw = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
    if pyw.exists():
        return pyw
    py = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    if py.exists():
        return py
    return Path(sys.executable)


STARTUP_VBS_NAME = "TonDomainAutorenew.vbs"


def _get_startup_dir() -> Path | None:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _get_startup_script_path() -> Path | None:
    startup_dir = _get_startup_dir()
    if startup_dir is None:
        return None
    return startup_dir / STARTUP_VBS_NAME


def _vbs_quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _enable_startup_autostart(pythonw_path: Path, script_path: Path, work_dir: Path) -> tuple[bool, str]:
    if os.name != "nt":
        return False, "Автозагрузка через Startup доступна только на Windows."

    vbs_path = _get_startup_script_path()
    if vbs_path is None:
        return False, "Не найдена папка APPDATA."

    startup_dir = vbs_path.parent
    startup_dir.mkdir(parents=True, exist_ok=True)

    cmd_line = f"{_vbs_quote(str(pythonw_path))} {_vbs_quote(str(script_path))} --daemon"
    vbs_content = (
        'Set shell = CreateObject("WScript.Shell")\r\n'
        f"shell.CurrentDirectory = {_vbs_quote(str(work_dir))}\r\n"
        f"shell.Run {_vbs_quote(cmd_line)}, 0, False\r\n"
    )

    tmp_vbs = startup_dir / f"{STARTUP_VBS_NAME}.tmp"
    tmp_vbs.write_text(vbs_content, encoding="utf-8")
    tmp_vbs.replace(vbs_path)
    return True, f"Автозапуск при входе в Windows настроен ({vbs_path.name})."


def _disable_startup_autostart() -> bool:
    vbs_path = _get_startup_script_path()
    if not vbs_path or not vbs_path.exists():
        return False
    try:
        vbs_path.unlink()
        return True
    except Exception:
        return False


def _build_task_xml(pythonw_path: Path, script_path: Path, work_dir: Path) -> str:
    user_domain = os.environ.get("USERDOMAIN")
    user_name = os.environ.get("USERNAME") or ""
    author = f"{user_domain}\\{user_name}" if user_domain and user_name else (user_name or "User")
    user_id_xml = f"<UserId>{saxutils.escape(author)}</UserId>" if author else ""

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>{saxutils.escape(author)}</Author>
    <Description>TON .ton domain background renewal monitor</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Delay>PT30S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      {user_id_xml}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{saxutils.escape(str(pythonw_path))}</Command>
      <Arguments>{saxutils.escape(f'"{script_path}" --daemon')}</Arguments>
      <WorkingDirectory>{saxutils.escape(str(work_dir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _ensure_scheduled_task() -> tuple[bool, str]:
    if os.name != "nt":
        return False, "Планировщик задач доступен только на Windows."

    pythonw_path = _get_venv_pythonw()
    script_path = BASE_DIR / "main.py"
    task_cmd = f'"{pythonw_path}" "{script_path}" --daemon'

    proc_cli = subprocess.run(
        [
            "schtasks",
            "/create",
            "/tn",
            TASK_NAME,
            "/tr",
            task_cmd,
            "/sc",
            "onlogon",
            "/rl",
            "limited",
            "/f",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc_cli.returncode == 0:
        return True, f"Задача '{TASK_NAME}' настроена."

    xml_content = _build_task_xml(pythonw_path, script_path, BASE_DIR)
    tmp_xml: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-16", suffix=".xml", delete=False) as f:
            f.write(xml_content)
            tmp_xml = Path(f.name)

        proc_xml = subprocess.run(
            ["schtasks", "/create", "/tn", TASK_NAME, "/xml", str(tmp_xml), "/f"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc_xml.returncode == 0:
            return True, f"Задача '{TASK_NAME}' настроена."

        err = (proc_cli.stderr or proc_cli.stdout or proc_xml.stderr or proc_xml.stdout or "").strip()
        return False, f"Автозапуск в Планировщике не настроен ({err})."
    finally:
        if tmp_xml and tmp_xml.exists():
            try:
                tmp_xml.unlink()
            except Exception:
                pass


def _wait_pid(timeout: float = 3.0) -> int | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        pid = _read_pid_file()
        if pid and _is_pid_running(pid):
            return pid
        time.sleep(0.2)
    pid = _read_pid_file()
    return pid if pid and _is_pid_running(pid) else None


def _start_daemon_now() -> tuple[bool, str]:
    existing_pid = _read_pid_file()
    if existing_pid and _is_pid_running(existing_pid):
        return True, f"Мониторинг уже запущен (PID {existing_pid})."

    pythonw_path = _get_venv_pythonw()
    script_path = Path(__file__).resolve()

    startup_ok, startup_msg = _enable_startup_autostart(pythonw_path, script_path, BASE_DIR)
    task_ok, _ = _ensure_scheduled_task()

    launched_in_session = False
    if task_ok:
        run_proc = subprocess.run(
            ["schtasks", "/run", "/tn", TASK_NAME],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if run_proc.returncode != 0:
            task_ok = False

    if not task_ok:
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
        subprocess.Popen(
            [str(pythonw_path), str(script_path), "--daemon"],
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        launched_in_session = not startup_ok

    pid = _wait_pid()
    pid_part = f" (PID {pid})" if pid else ""
    where_part = " в текущей сессии" if launched_in_session else ""
    extra = f" {startup_msg}" if startup_ok else ""
    return True, f"Фоновый мониторинг запущен{where_part}{pid_part}.{extra}".strip()


def _stop_daemon_now() -> tuple[bool, str]:
    parts: list[str] = []

    if _disable_startup_autostart():
        parts.append("Автозапуск при входе отключён.")

    if os.name == "nt":
        end_proc = subprocess.run(
            ["schtasks", "/end", "/tn", TASK_NAME],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if end_proc.returncode == 0:
            parts.append("Задача остановлена.")

    pid = _read_pid_file()
    if pid:
        if _is_pid_running(pid):
            if os.name == "nt":
                kill_proc = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if kill_proc.returncode == 0:
                    parts.append(f"Процесс {pid} завершён.")
            else:
                try:
                    os.kill(pid, 15)
                    parts.append(f"Процесс {pid} остановлен.")
                except OSError:
                    pass
        _remove_pid_file()

    return True, " ".join(parts) if parts else "Фоновый процесс не запущен."


def _print_daemon_status() -> None:
    pid = _read_pid_file()
    running = bool(pid and _is_pid_running(pid))
    if pid and not running:
        _remove_pid_file()
        pid = None

    task_state = "не найдена"
    if os.name == "nt":
        q_proc = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME, "/fo", "CSV", "/nh"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if q_proc.returncode == 0 and q_proc.stdout.strip():
            rows = list(csv.reader(io.StringIO(q_proc.stdout.strip())))
            if rows and len(rows[0]) >= 3:
                task_state = rows[0][2].strip()
            else:
                task_state = "зарегистрирована"

    console.print(f"[bold]Статус:[/bold] {'АКТИВЕН' if running else 'ОСТАНОВЛЕН'}")
    console.print(f"[bold]PID:[/bold] {pid or 'нет'}")
    console.print(f"[bold]Задача:[/bold] {task_state}")

    if DAEMON_LOG_PATH.exists():
        lines = DAEMON_LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        if lines:
            console.print("\n[bold]Последние строки daemon.log:[/bold]")
            for line in lines[-10:]:
                console.print(f"  {line}")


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
    has_key = bool(get_ton_api_key())
    async with create_ton_client() as client:
        if has_key:
            return await asyncio.gather(
                *(check_ton_domain(item, client=client) for item in domains)
            )
        out: list[DomainCheckResult] = []
        for idx, item in enumerate(domains):
            if idx > 0:
                await asyncio.sleep(1.1)
            out.append(await check_ton_domain(item, client=client))
        return out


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


async def _daemon_loop() -> None:
    _setup_daemon_logging()
    existing_pid = _read_pid_file()
    if existing_pid and existing_pid != os.getpid() and _is_pid_running(existing_pid):
        daemon_logger.warning("Уже запущен процесс PID=%s, выход.", existing_pid)
        return

    _write_pid_file(os.getpid())
    daemon_logger.info("Демон запущен (PID=%s).", os.getpid())

    try:
        while True:
            domains = _load_watched_domains()
            interval_hours = _get_check_interval_hours()
            has_mnemonic = bool(get_ton_mnemonic())

            if not domains:
                daemon_logger.info("Список доменов пуст; ожидание %s ч.", interval_hours)
            else:
                daemon_logger.info(
                    "Проверка: доменов=%s, порог=%s дн., сумма=%s GRAM, мнемоника=%s",
                    len(domains),
                    get_renewal_threshold_days(),
                    get_renewal_amount_gram(),
                    "да" if has_mnemonic else "нет",
                )
                for domain in domains:
                    try:
                        plan = await build_renewal_plan(domain)
                        if plan.ready:
                            res = await execute_domain_renewal(plan)
                            detail = res.error or res.tx_summary or "OK"
                            level = logging.INFO if res.success else logging.WARNING
                            daemon_logger.log(level, "%s: %s — %s", domain, res.status, detail)
                        else:
                            daemon_logger.info("%s: %s", domain, plan.reason)
                    except Exception as exc:
                        daemon_logger.error("Ошибка по %s: %s", domain, _format_safe_error(exc))

            await asyncio.sleep(interval_hours * 3600)
    except asyncio.CancelledError:
        raise
    finally:
        if _read_pid_file() == os.getpid():
            _remove_pid_file()
        daemon_logger.info("Демон остановлен (PID=%s).", os.getpid())


def run_daemon_mode() -> int:
    try:
        asyncio.run(_daemon_loop())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        _setup_daemon_logging()
        daemon_logger.critical("Сбой демона: %s", _format_safe_error(exc))
        return 1


def run_background_monitor() -> None:
    while True:
        pid = _read_pid_file()
        running = bool(pid and _is_pid_running(pid))
        if pid and not running:
            _remove_pid_file()
            pid = None

        watched = _load_watched_domains()
        console.print()
        console.print(
            f"[bold]Фоновый режим:[/bold] {'[green]АКТИВЕН[/green]' if running else '[dim]ОСТАНОВЛЕН[/dim]'}"
            + (f" (PID {pid})" if pid else "")
        )

        action = questionary.select(
            "Фоновый мониторинг:",
            choices=[
                "Запустить 24/7",
                "Остановить",
                "Статус и лог",
                "Назад",
            ],
        ).ask()

        if action is None or action == "Назад":
            return

        if action == "Запустить 24/7":
            domains = watched
            if not domains:
                raw = questionary.text(
                    "Домены для мониторинга (через пробел или запятую, например rammstein.ton):"
                ).ask()
                if not raw:
                    continue
                domains = [d for d in _split_domains(raw) if normalize_ton_domain(d)]
                if not domains:
                    console.print("[yellow]Корректные .ton-домены не указаны.[/yellow]")
                    continue
                _save_watched_domains(domains)

            threshold_days = get_renewal_threshold_days()
            amount_gram = get_renewal_amount_gram()
            interval_hours = _get_check_interval_hours()
            has_mnemonic = bool(get_ton_mnemonic())

            console.print("\n[yellow]Параметры фонового мониторинга:[/yellow]")
            console.print(f"  Домены: {', '.join(domains)}")
            console.print(
                f"  Порог: {threshold_days} дн. | Сумма: {amount_gram} GRAM | Интервал: {interval_hours} ч."
            )
            console.print(f"  Сид-фраза задана: {'Да' if has_mnemonic else 'Нет'}")
            console.print("  После запуска окно можно закрыть — процесс останется в фоне.")

            if not questionary.confirm("Запустить фоновый мониторинг?", default=True).ask():
                console.print("[yellow]Отменено.[/yellow]")
                continue

            ok, msg = _start_daemon_now()
            console.print(f"[green]{msg}[/green]" if ok else f"[red]{msg}[/red]")

        elif action == "Остановить":
            ok, msg = _stop_daemon_now()
            console.print(f"[green]{msg}[/green]" if ok else f"[red]{msg}[/red]")

        elif action == "Статус и лог":
            console.print()
            _print_daemon_status()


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
    console.print(f"Версия кошелька: {get_wallet_version()}")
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
                "Версия кошелька",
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

        elif action == "Версия кошелька":
            current = (os.getenv("TON_WALLET_VERSION") or "V5R1").strip().upper()
            versions = [
                "V5R1", "V4R2", "V4R1", "V3R2", "V3R1",
                "V2R2", "V2R1", "V1R3", "V1R2", "V1R1",
                "V5BETA", "HIGHLOAD_V3R1", "HIGHLOAD_V2",
                "PREPROCESSED_V2", "WALLET_TG"
            ]
            val = questionary.select(
                f"Выберите версию (текущая: {current}):",
                choices=versions,
                default=current if current in versions else "V5R1",
            ).ask()
            if val:
                _upsert_env_value("TON_WALLET_VERSION", val)
                console.print(f"[green]Версия кошелька изменена на {val}.[/green]")

        elif action == "Кэш контрактов":
            _manage_contract_cache()


def run_interactive_menu() -> int:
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
            return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--daemon", action="store_true", help="Фоновый цикл мониторинга")
    parser.add_argument("--stop-daemon", action="store_true", help="Остановить фоновый мониторинг")
    parser.add_argument("--daemon-status", action="store_true", help="Статус демона и лог")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.daemon:
        return run_daemon_mode()
    if args.stop_daemon:
        ok, msg = _stop_daemon_now()
        console.print(f"[green]{msg}[/green]" if ok else f"[red]{msg}[/red]")
        return 0 if ok else 1
    if args.daemon_status:
        _print_daemon_status()
        return 0
    return run_interactive_menu()


if __name__ == "__main__":
    raise SystemExit(main())