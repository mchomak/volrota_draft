# Отчёт о проверках

Инфраструктурная проверка `python -m unittest discover -s tests -p test_service_deployment.py -q`: 1 тест пройден; проверяет разрешённую конфигурацию Compose, отсутствие опубликованных портов БД и privileged, наличие томов и запрет записи в worker. До добавления Compose тест завершался ошибкой. Проверка не запускает контейнеры и не подтверждает работу приложения.

Полнота сканирования VK не доказана; запись WordPress заблокирована. Интеграция VK → WordPress, повторный запуск без дублей, восстановление после сбоя, сохранение только draft и headless на Ubuntu не проверены этой работой. Нельзя считать сервис готовым к эксплуатации по результатам unit-тестов.

`docker compose --env-file .env.example build worker` завершилась успешно; после появления CLI образ пересобран. `docker run --rm --network none volrota_draft-worker --help` завершилась с кодом 0. Отдельный локальный запуск Chromium headless внутри образа открыл `data:` URL и завершился с кодом 0 без сети. Это проверка образа на текущем Docker-хосте, не сквозной тест сервиса на Ubuntu.

## Дополнительные проверки координатора

На отдельной чистой PostgreSQL 16 команда `python -m pytest -q tests test_volrota_bulk_v12.py test_volrota_vk_parser.py test_headless_probe.py` завершилась с результатом **108 passed, 2 skipped**. Два теста блокировки были пропущены: для них используется отдельная переменная `VOLROTA_LOCK_TEST_DATABASE_URL`. При отдельном запуске `tests/test_service_lock.py` с этой переменной на той же одноразовой БД получено **2 passed**. Контейнер тестовой БД остановлен. Эти результаты предоставлены координатором, в рамках правки документации тесты повторно не запускались.

После последних исправлений координатор повторил `python -m pytest -q tests test_volrota_bulk_v12.py test_volrota_vk_parser.py test_headless_probe.py` с обеими переменными тестовой БД и БД для проверки блокировок, указывающими на отдельный временный PostgreSQL 16. Результат: **118 passed, 0 skipped**. Контейнер тестовой БД остановлен. Это не live E2E-проверка VK → WordPress.

После изменений `status` координатор повторно выполнил `python -m pytest -q tests test_volrota_bulk_v12.py test_volrota_vk_parser.py test_headless_probe.py` на отдельной временной PostgreSQL 16 с установленными обеими переменными для тестов: **119 passed, 0 skipped**. Контейнер остановлен. Также успешно повторены `docker compose --env-file .env.example build worker` и `docker run --rm --network none volrota_draft-worker --help`. Это не live E2E-проверка.

Успешные сборка и `--help` не проверяют авторизацию или работу с сайтами. Полное сканирование VK не доказано; создание WordPress и перенос фотографий закрыты. Advisory lock проверяется перед действиями, но его можно потерять между проверкой и внешним эффектом. Live-тест на Ubuntu и запись в production не выполнялись.
