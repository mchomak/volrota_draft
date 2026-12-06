# Отчёт о проверках

Инфраструктурная проверка `python -m unittest discover -s tests -p test_service_deployment.py -q`: 1 тест пройден; проверяет разрешённую конфигурацию Compose, отсутствие опубликованных портов БД и privileged, наличие томов и запрет записи в worker. До добавления Compose тест завершался ошибкой. Проверка не запускает контейнеры и не подтверждает работу приложения.

Полнота сканирования VK не доказана; запись WordPress заблокирована. Интеграция VK → WordPress, повторный запуск без дублей, восстановление после сбоя, сохранение только draft и headless на Ubuntu не проверены этой работой. Нельзя считать сервис готовым к эксплуатации по результатам unit-тестов.

`docker compose --env-file .env.example build worker` завершилась успешно; после появления CLI образ пересобран. `docker run --rm --network none volrota_draft-worker --help` завершилась с кодом 0. Отдельный локальный запуск Chromium headless внутри образа открыл `data:` URL и завершился с кодом 0 без сети. Это проверка образа на текущем Docker-хосте, не сквозной тест сервиса на Ubuntu.

## Дополнительные проверки координатора

На отдельной чистой PostgreSQL 16 команда `python -m pytest -q tests test_volrota_bulk_v12.py test_volrota_vk_parser.py test_headless_probe.py` завершилась с результатом **108 passed, 2 skipped**. Два теста блокировки были пропущены: для них используется отдельная переменная `VOLROTA_LOCK_TEST_DATABASE_URL`. При отдельном запуске `tests/test_service_lock.py` с этой переменной на той же одноразовой БД получено **2 passed**. Контейнер тестовой БД остановлен. Эти результаты предоставлены координатором, в рамках правки документации тесты повторно не запускались.

После последних исправлений координатор повторил `python -m pytest -q tests test_volrota_bulk_v12.py test_volrota_vk_parser.py test_headless_probe.py` с обеими переменными тестовой БД и БД для проверки блокировок, указывающими на отдельный временный PostgreSQL 16. Результат: **118 passed, 0 skipped**. Контейнер тестовой БД остановлен. Это не live E2E-проверка VK → WordPress.

После изменений `status` координатор повторно выполнил `python -m pytest -q tests test_volrota_bulk_v12.py test_volrota_vk_parser.py test_headless_probe.py` на отдельной временной PostgreSQL 16 с установленными обеими переменными для тестов: **119 passed, 0 skipped**. Контейнер остановлен. Также успешно повторены `docker compose --env-file .env.example build worker` и `docker run --rm --network none volrota_draft-worker --help`. Это не live E2E-проверка.

Успешные сборка и `--help` не проверяют авторизацию или работу с сайтами. Полное сканирование VK не доказано; создание WordPress и перенос фотографий закрыты. Advisory lock проверяется перед действиями, но его можно потерять между проверкой и внешним эффектом. Live-тест на Ubuntu и запись в production не выполнялись.


## Этап 1. Разбор VK, фотографии и PostgreSQL (6 декабря 2026 года)

В рабочей копии добавлены разбор одиночного поста VK, сохранение упорядоченных вложений и метаданных фотографий, локальное хранение фото с проверкой файлов, команда `extract-one` и миграция Alembic `44a11db1e2c0`. Запись в WordPress заблокирована.

- **PASS** — полный прогон `python -m pytest -q` на отдельной временной PostgreSQL. Результат **140 passed, 1 skipped**.
- **PASS** — предыдущий полный прогон координатора `python -m pytest -q` на отдельной PostgreSQL. Результат **143 passed, 1 skipped**.
- **PASS** — последний полный прогон координатора `python -m pytest -q` на отдельной PostgreSQL. Результат **169 passed, 1 skipped**. Тест символьной ссылки пропущен из-за ограничений прав в Windows.
- **PASS** — полный прогон `python -m pytest -q` на Windows без тестовой PostgreSQL. Результат **113 passed, 30 skipped**. Целевой прогон `python -m pytest -q tests/test_service_runtime.py tests/test_service_media.py tests/test_service_runtime_db.py tests/test_stage1_vk.py tests/test_service_cli.py` завершился с результатом **29 passed, 21 skipped**. В целевом прогоне пропущены проверки, требующие временной PostgreSQL.
- **PASS** — `docker build -q -t volrota-stage1-local-check .` и `docker run --rm volrota-stage1-local-check extract-one --help` завершились успешно. Эти команды проверили сборку образа и доступность справки.
- **BLOCKED** — авторизация VK не подтверждена. Для чтения реальных постов с фото и видео и ручной сверки с источником нужен разрешённый профиль VK.
- **NOT RUN** — проверка headless на целевом Ubuntu и сквозной прогон VK → WordPress.

Проверка поля `player` в ответе VK API подтверждает происхождение адреса iframe и его соответствие идентификаторам владельца и видео. Воспроизведение реального iframe остаётся непроверенным. При разборе через DOM результат получает статус `review`, поскольку точная дата и полнота вложений требуют проверки.

Сервис пока не подтверждает полноту обхода ленты VK и достоверное отсутствие записи в WordPress. Поиск совпадений в WordPress возвращает неопределённый результат, когда доступные данные не позволяют доказать отсутствие записи.
