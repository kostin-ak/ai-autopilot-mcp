# AI Desktop Autopilot

MCP-шлюз и фоновый демон для управления рабочим столом Windows. Демон наблюдает окна
через UI Automation и возвращается к пикселям и OCR только там, где дерева нет;
агент получает 42 инструмента, а оператор видит каждое действие на экране.

Проект в beta: интерфейс инструментов может меняться между релизами. Поддерживаются
Windows 10 2004+ и Windows 11, Python 3.11–3.13.

## Устройство

Два процесса общаются по локальному WebSocket `127.0.0.1:8765`:

- **демон** (`autopilot-daemon`) — захват экрана, UIA, ввод, HUD, защита и трейс;
- **MCP-шлюз** (`autopilot-mcp`) — регистрирует инструменты и проверяет аргументы.

Оверлей рисуются с `WDA_EXCLUDEFROMCAPTURE`: оператор видит рамку и подсветку,
а агент — только содержимое приложений.

## Установка

```powershell
install.bat
start_daemon.bat
```

`install.bat` создаёт `.venv` и ставит проект с extras `win32`. Вручную:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[win32]"
```

Для OCR-инструментов добавьте extras `ocr`: `pip install -e ".[win32,ocr]"`.
Зависимости имеют верхние границы: проект использует нативные API Windows и чувствителен
к мажорным обновлениям SDK. Требуется `mcp>=2.0,<3`.

Точки запуска после установки: `autopilot-daemon.exe`, `autopilot-mcp.exe`,
`autopilot-mcp-stdio.exe`. Последняя работает напрямую из `src/`, когда метаданные
editable-установки устарели.

Проверка окружения:

```powershell
.venv\Scripts\python.exe -m pytest -q --no-header
.venv\Scripts\ruff.exe check .
```

## Подключение клиента

Во всех примерах используется интерпретатор из `.venv`. Замените `C:\path\to` на путь
к проекту. Не передавайте пустой `"env": {}` в конфигурациях на Windows: это стирает
`SystemRoot` и ломает загрузчик DLL.

Таймаут MCP поднимайте до 120000 мс. Обход доступности может занять до 90 с,
а инструменты ожидания — до 30 с; стандартные 5 с обрывают вызов по времени, а не по существу.

### Kilo

Формат отличается: секция `mcp`, `command` — массив. Файл `kilo.jsonc` в корне проекта
или `~/.config/kilo/kilo.jsonc` глобально; для автоматизации рабочего стола глобальный
вариант предпочтительнее. Готовый пример с разрешениями — [`kilo.json.example`](kilo.json.example). После правки
конфига перезапустите клиент.

```jsonc
{
  "mcp": {
    "desktop-autopilot": {
      "type": "local",
      "command": ["C:\\path\\to\\ai-autopilot-mcp\\.venv\\Scripts\\autopilot-mcp.exe"],
      "enabled": true,
      "timeout": 120000
    }
  }
}
```

Разрешения задаются ключами `{сервер}_{инструмент}`; последнее совпавшее правило побеждает.
В примере наблюдения разрешены, а мутирующие инструменты остаются на подтверждении.

### Claude Desktop

Файл `%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "desktop-autopilot": {
      "command": "C:\\path\\to\\ai-autopilot-mcp\\.venv\\Scripts\\autopilot-mcp.exe"
    }
  }
}
```

### Cursor

Файл `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "desktop-autopilot": {
      "command": "C:/path/to/ai-autopilot-mcp/.venv/Scripts/autopilot-mcp.exe"
    }
  }
}
```

## Первый прогон

1. `list_windows_and_monitors()` — найти целевой монитор и `hwnd` окна.
2. `take_control(monitor_index=1)` — получить первый кадр и зажечь рамку HUD.
3. `get_snapshot(hwnd=...)` или `find_element(name=...)` — получить путь узла.
4. `act_on_element(action=..., path=..., dry_run=True)` — проверить, куда попадёт действие.
5. `act_on_element(...)` без `dry_run`, затем перечитать состояние.
6. `release_control()` — погасить рамку после завершения задачи.

Оператор увидит синюю рамку во время работы и жёлтую после физического перехвата.
Подробности каждого вызова — в [`docs/tools.md`](docs/tools.md).

## Как это работает

- **Семантика прежде всего.** `probe_target` классифицирует окно, `get_snapshot` читает дерево
  UIA/MSAA, `act_on_element` работает через паттерны. Курсор не нужен, окно может быть
  перекрытым или неактивным.
- **Пиксели — запасной путь.** `mouse_action`, `keyboard_action`, `scroll_screen` занимают
  единственный курсор сессии (Класс A) и доступны, только когда дерево недоступно.
- **Координаты кадра.** Снимок сжимается до ширины 1280 px (настраивается до 2560),
  демон пересчитывает точки с учётом Per-Monitor DPI. `monitor_index=1` — основной
  экран, `0` — виртуальный рабочий стол, `2+` — дополнительные мониторы.
- **Подтверждение.** Действие считается состоявшимся только после перечитывания
  состояния; у `invoke` состояния нет, и об этом говорится явно.
- **Блокировка сессии.** Захват экрана работает и при экране входа PIN-кода, поэтому
  каждый ответ несёт блок `session`; при `locked=true` кадр не является описанием цели.

## Безопасность

- Физическое движение мыши более 15 px или нажатие клавиши прерывает текущее действие
  и ставит сессию на паузу. Пауза снимается после 5 с неподвижности или комбинацией
  `Ctrl+Alt+Space` от оператора. Наблюдательные инструменты и `release_control`
  доступны во время паузы; мутирующие — нет.
- Демон отказывается вводить данные в дерево процессов хоста, чтобы агент не писал
  в собственный чат. Явные цели принимают `allow_host_input`; переопределение пишется
  в трейс. Координатные действия такого флага не имеют.
- Уровень риска (`reversible`, `medium`, `irreversible`) определяется по разрешённому
  элементу, а не по имени глагола. `dry_run` показывает адресацию до действия.
- Пароли, почта, финансы, запуск оболочки с аргументами и разрушительные команды
  терминала требуют физического `Ctrl+Alt+Enter` с подсказкой на HUD.
- Каждое действие, включая наблюдения и отказы, пишется в `logs/autopilot_trace.jsonl`.
  Текст неудачного `set_value` в трейс не попадает — только длина значения.

Обоснование: [ADR-0004](docs/adr/0004-risk-resolved-by-daemon.md),
[ADR-0012](docs/adr/0012-safety-layer-in-daemon.md),
[ADR-0013](docs/adr/0013-physical-confirmation-for-sensitive-apps.md).

## Инструменты

Полный справочник из 42 инструментов с сигнатурами, аргументами и оговорками —
[`docs/tools.md`](docs/tools.md). Краткая карта:

| Группа | Инструменты |
|---|---|
| Сессия и кадр | `take_control`, `release_control`, `get_screen_state`, `list_windows_and_monitors`, `get_cursor_state`, `get_hud_state`, `reset_user_override` |
| Физический ввод | `mouse_action`, `keyboard_action`, `scroll_screen`, `hold_key`, `wait` |
| Семантика UIA | `probe_target`, `get_snapshot`, `get_ui_elements`, `find_element`, `resolve_clickable`, `act_on_element`, `window_action`, `find_and_act` |
| Терминал и OCR | `read_terminal`, `write_terminal`, `wait_terminal`, `find_text_on_screen`, `find_text_context`, `read_screen_text`, `wait_for_text` |
| Ожидание и пакеты | `wait_for_event`, `execute_batch`, `execute_input_sequence` |
| Браузер | `get_browser_landmarks`, `get_browser_page_context` |
| Приложения и память | `launch_app`, `attach_window`, `get_attached_window`, `detach_window`, `list_app_profiles`, `get_app_profile`, `remember_task`, `recall_task`, `forget_task`, `list_tasks` |

## Ограничения

- Браузерный режим Б работает с уже открытым окном через UIA/MSAA: без CDP/BiDi,
  отладочного порта, перезапуска и закрытия вкладок. Состояние загрузки неизвестно:
  `loading=unknown`, потому что network idle не наблюдается.
- Приложения с собственным рендером ввода (Blender/GHOST, игры, canvas) не слышат
  `KEYEVENTF_UNICODE`. Для них используйте `text_mode="vkeys"` и раскладку цели.
- OCR читает надписи, но не является надёжным источником чисел и идентификаторов; при дереве
  доступности точнее `get_snapshot`.
- Доставка `keyboard_action(text=...)` не подтверждается: ответ говорит, что события
  отправлены. Когда важен результат, перечитайте поле.
- Рамка HUD и подсветка не попадают в скриншоты; их положение проверяется через
  `get_hud_state`.

## Разработка

```powershell
.venv\Scripts\python.exe -m pytest -q --no-header
.venv\Scripts\python.exe -m pytest -m live -q --no-header
.venv\Scripts\ruff.exe check .
```

`live`-тесты требуют интерактивного рабочего стола; часть из них меняет переднее окно
и по умолчанию пропущена (`AUTOPILOT_LIVE_FOCUS=1`).

- [План и история решений](docs/PLAN.md)
- [Текущее состояние и ловушки](docs/HANDOFF.md)
- [ADR](docs/adr/)
- [Глоссарий](docs/glossary.md)

CI прогоняет pytest и ruff на Windows для Python 3.11–3.13; mypy — неблокирующая job.
Релиз по тегу `v*` собирает wheel и sdist и создаёт GitHub Release. Версия живёт только
в `pyproject.toml`.

## Лицензия

MIT — [LICENSE](LICENSE).
