# Архитектура проекта

Приложение построено по модульному принципу: консольный интерфейс и управление фоновым режимом в `main.py` отделены от логики проверки сроков доменов в `ton_client.py` и отправки транзакций продления в `domain_renew.py`.

## Модули проекта

* **`main.py`** - точка входа (`main`, `_parse_args`) с флагами `--daemon`, `--stop-daemon` и `--daemon-status`. Реализует интерактивное меню (`questionary`, `rich`), управление параметрами в `.env`, редактирование списка отслеживаемых доменов, просмотр/очистку кэша контрактов и жизненный цикл фонового демона (`_daemon_loop`, ожидание подтверждения PID при старте через `_wait_pid`, автозапуск через Планировщик задач Windows и папку `Startup`). При массовой проверке доменов (`_check_many`) открывает единый экземпляр клиента и выполняет запросы последовательно с паузой при отсутствии `TON_API_KEY`, чтобы не превышать лимиты API.
* **`ton_client.py`** - взаимодействие с Toncenter API v3, TON Mainnet (`ToncenterClient`) и локальным кэшем контрактов. Выполняет нормализацию и валидацию имён `.ton`, поиск адреса NFT-контракта домена (с приоритетом ручного оверрайда из `TON_DOMAIN_CONTRACTS` и локального кэша, затем через API v3 и DNS-резолв `WALLET`), чтение `last_fill_up_time` для расчёта даты истечения и повторное использование переданного клиента в `check_ton_domain`.
* **`domain_renew.py`** - подготовка плана продления (`build_renewal_plan`) с проверкой порога дней, наличия валидной мнемоники и минимальной суммы в `GRAM`, инициализация кошелька выбранной версии (`WALLET_CLASSES`, по умолчанию `V5R1`) из `TON_MNEMONIC` и отправка транзакции продления с комментарием `renew` (`execute_domain_renewal`).
* **`run.bat`, `status_daemon.bat`, `stop_daemon.bat`** - управляющие скрипты для Windows: создание `.venv`, установка зависимостей из `requirements.txt`, запуск меню, проверка статуса фонового процесса и его остановка.

## Локальные файлы данных и конфигурации

* **`.env`** - пользовательская конфигурация (`TON_API_KEY`, `TON_MNEMONIC`, `RENEWAL_THRESHOLD_DAYS`, `RENEWAL_AMOUNT_GRAM`, `CHECK_INTERVAL_HOURS`, `TON_WALLET_VERSION`, опционально `TON_DOMAIN_CONTRACTS`). При изменении настроек из меню перезаписывается атомарно через `.env.tmp`.
* **`watched_domains.json`** - JSON-массив нормализованных `.ton`-доменов для автоматического фонового мониторинга (сохраняется атомарно через `.json.tmp`).
* **`domain_contracts_cache.json`** - JSON-объект сопоставлений `домен -> адрес контракта`, накапливаемый при успешных проверках активных NFT-контрактов для ускорения последующих запросов (без сохранения ручных оверрайдов из окружения; записывается атомарно через `.json.tmp`).
* **`daemon.log` и `daemon.pid`** - ротируемый журнал работы фонового процесса (фиксирует старт/остановку демона, параметры проверки, статусы доменов и отправку транзакций) и PID-файл активного процесса для предотвращения запуска дубликатов (обновляется атомарно через `.pid.tmp` и удаляется при завершении).

Все перечисленные локальные файлы формируются или обновляются при работе приложения и не требуют ручного ведения в репозитории.

## Диаграмма потоков данных (DFD)

```mermaid
flowchart TD
    User["Пользователь / Автозапуск Windows"] --> Main["main.py (CLI и _daemon_loop)"]
    Main <--> Config[".env и watched_domains.json"]
    Main --> Client["ton_client.py"]
    Client <--> Cache["domain_contracts_cache.json"]
    Client <--> TON["Toncenter API v3 / TON Mainnet"]
    Main --> Renew["domain_renew.py"]
    Renew --> TON
    Main <--> Runtime["daemon.log и daemon.pid"]

    style User padding:12px 24px
    style Main padding:12px 24px
    style Config padding:12px 24px
    style Client padding:12px 24px
    style Cache padding:12px 24px
    style TON padding:12px 24px
    style Renew padding:12px 24px
    style Runtime padding:12px 24px
```