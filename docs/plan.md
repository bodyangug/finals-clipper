# Finals Clipper: план реализации

Автоматический клиппер для The Finals. Программа смотрит на экран, ловит элиминации (и, по желанию, смерти и другие события) и командует OBS сохранить Replay Buffer. Получаются клипы без единого нажатия.

## Контекст для Claude Code

- ОС: Windows 11, GPU NVIDIA RTX 4070 Ti, CPU i9-13900.
- Готового auto clipping для The Finals нет: Medal, Outplayed, Discord, SteelSeries и Razer его не поддерживают. Поэтому делаем свой.
- Запись и кодирование видео остаются на OBS (NVENC, Replay Buffer). Наш софт только детектит события и управляет OBS через obs-websocket.
- **OBS спрятан от пользователя:** клиппер сам запускает OBS свёрнутым в трей, когда стартует игра, и сам штатно закрывает его после выхода из игры. Для пользователя это одна программа; окно OBS открывается только для первичной настройки.
- Окружение (уже установлено): Python 3.12.10 через pyenv-win (`D:\projects\pyenvs`), uv 0.13.14 (`D:\projects\build-tools\uv`, `UV_PYTHON_PREFERENCE=only-system`, т.е. uv берёт Python только из pyenv и не качает свой), OBS Studio 33.0.3 (`C:\Program Files\obs-studio`, obs-websocket встроен), ffmpeg (Chocolatey). Игра: `D:\SteamLibrary\steamapps\common\The Finals\Discovery.exe`.
- **Жёсткое ограничение (античит):** The Finals работает под Easy Anti-Cheat. Софт должен быть полностью пассивным: только захват экрана через DXGI Desktop Duplication, как это делает OBS. Никакой инъекции в процесс игры, чтения памяти, оверлеев внутри игры и симуляции ввода.
- Язык: Python 3.12. Для захвата экрана (dxcam), CV (OpenCV) и OBS (obsws-python) у Python лучшая экосистема на Windows. На JVM это пришлось бы делать через JNI или JNA.
- Код и комментарии на английском, типизация везде (mypy strict), линтер ruff.

## Архитектура

```
 ┌──────────────┐   frames (ROI)   ┌─────────────┐  detections  ┌──────────────┐
 │ FrameSource  │ ───────────────► │  Detectors  │ ───────────► │ EventEngine  │
 │ dxcam / file │                  │ template/OCR│              │ debounce/FSM │
 └──────────────┘                  └─────────────┘              └──────┬───────┘
                                                                       │ GameEvent
 ┌──────────────┐  start/stop      ┌─────────────┐  save/rename  ┌─────▼───────┐
 │ GameWatcher  │ ───────────────► │  OBSClient  │ ◄──────────── │ ClipManager │
 │ psutil/win32 │                  │ obs-websock │ ─────────────►│ merge/delay │
 └──────┬───────┘                  └──────▲──────┘ ReplaySaved   └─────────────┘
        │ game started / exited           │ connect when ready
 ┌──────▼───────┐                         │
 │ ObsLauncher  │ ── launch hidden / graceful close ──► obs64.exe
 └──────────────┘
```

`OBSClient` и `ObsLauncher` вместе реализуют интерфейс `Recorder` (`ensure_ready`, `arm`, `save`, `disarm`, `shutdown`). `ClipManager` и `GameWatcher` работают только с `Recorder`, поэтому позже можно добавить другую реализацию (например, ffmpeg), не трогая детектор и логику клипов.

### Компоненты

1. **FrameSource**: общий интерфейс с двумя реализациями:
   - `ScreenSource`: dxcam с `region=ROI` и `target_fps=30`, отдаёт numpy BGR.
   - `VideoFileSource`: `cv2.VideoCapture` по записанному видео. Нужен для оффлайн-разработки и оценки качества: детектор тестируется без игры.
2. **Detectors**: интерфейс `detect(frame) -> Detection | None` с confidence.
   - `TemplateDetector`: `cv2.matchTemplate` (TM_CCOEFF_NORMED) по grayscale или Canny-edges ROI, с несколькими шаблонами на событие. Основной детектор, должен укладываться в < 2 мс на кадр.
   - `OcrDetector`: RapidOCR (onnxruntime) или Tesseract по маленькому ROI. Используется как подтверждение или fallback, вызывается только когда template дал «почти попадание» (зона неопределённости по порогу), а не на каждом кадре.
   - Опционально, фаза 5: `CnnDetector` — маленький классификатор (ONNX) на ROI, если шаблоны окажутся нестабильными.
3. **EventEngine**: превращает сырые детекции по кадрам в события:
   - rising edge: событие засчитывается, когда N подряд кадров выше порога (N=2–3), после чего этот тип событий замораживается, пока попап висит на экране (cooldown примерно 1–1.5 с, вынести в конфиг);
   - типы событий: `ELIMINATION`, `DEATH` (опционально), `ROUND_WIN` / `CASHOUT` (опционально, позже).
4. **ClipManager**: логика сохранения клипа.
   - `SaveReplayBuffer` в OBS сохраняет буфер на момент вызова, поэтому сохранение откладывается на `post_roll` секунд (по умолчанию 4 с), чтобы в клип попало и то, что было после килла.
   - **Склейка мультикиллов:** если в окне ожидания пришло новое событие, таймер продлевается (но не дольше `max_clip` от первого события), а счётчик киллов растёт. В итоге получается один клип «x3», а не три пересекающихся.
   - Длина Replay Buffer в OBS = `pre_roll + max_clip_extension + post_roll`, например 30 с.
   - По событию `ReplayBufferSaved` (из него приходит путь к файлу) файл переименовывается и перекладывается: `TheFinals/2026-12-11/16-20-05_elim-x3.mp4`.
5. **OBSClient**: обёртка над `obsws-python` (obs-websocket v5, встроен в OBS 28+). Нужные запросы: `GetReplayBufferStatus`, `StartReplayBuffer`, `StopReplayBuffer`, `SaveReplayBuffer`, `GetLastReplayBufferReplay`; событие `ReplayBufferSaved`. Плюс reconnect с backoff, если OBS закрыт или перезапущен.
6. **GameWatcher**: следит, запущена ли игра и в фокусе ли её окно (psutil + `win32gui.GetForegroundWindow`). Имя процесса берётся из конфига; скорее всего это `Discovery.exe`, но нужно проверить в диспетчере задач. При запуске игры стартует Replay Buffer и детекция, при выходе всё останавливается. Когда окно не в фокусе, детекция на паузе: alt-tab не должен давать ложных срабатываний.
7. **ObsLauncher**: управляет процессом OBS, чтобы пользователь его не видел.
   - Если `obs64.exe` уже запущен (пользователь открыл его сам), лаунчер его не трогает: только подключается и не закрывает при выходе из игры.
   - Иначе запускает `obs64.exe` с рабочей папкой `...\bin\64bit` (OBS без неё не находит свои файлы) и аргументами `--minimize-to-tray --disable-updater --disable-missing-files-check --profile <имя> --collection <имя>`. Профиль и коллекция сцен берутся из конфига, чтобы OBS гарантированно поднялся с настройками клиппера.
   - Ждёт, пока поднимется WebSocket (`GetVersion` отвечает), с таймаутом; при неудаче показывает ошибку в трее.
   - Закрытие только штатное: сначала `StopReplayBuffer`, затем `WM_CLOSE` в главное окно OBS (запроса «выйти» в obs-websocket v5 нет; приходит только событие `ExitStarted`). Если активен вывод, OBS спрашивает подтверждение выхода, поэтому буфер останавливается заранее. `taskkill /F` не используется: после аварийного завершения OBS при следующем запуске показывает диалог про безопасный режим, и скрытый старт ломается.
   - Закрывать OBS через `obs_close_delay_s` после выхода из игры (по умолчанию 60 с), чтобы не перезапускать его при быстром перезаходе в игру.
   - Это наш собственный процесс OBS, к игре лаунчер не прикасается, так что ограничение по античиту не нарушается.
8. **Tray UI**: pystray, иконка показывает статус (idle / armed / saving). Пункты меню: вкл/выкл, открыть папку клипов, перезагрузить конфиг. Короткий звук при сохранении клипа, отключается в конфиге.

## Конфиг (`config.toml`)

```toml
[game]
process_name = "Discovery.exe"
require_foreground = true

[capture]
fps = 30
# ROI в долях экрана, чтобы не зависеть от разрешения
[capture.roi.elimination]
x = 0.40
y = 0.55
w = 0.20
h = 0.12

[detection.elimination]
templates = ["templates/elim_icon.png", "templates/elim_text.png"]
threshold = 0.82
uncertain_low = 0.70      # 0.70..0.82 → подтверждаем OCR
consecutive_frames = 2
cooldown_s = 1.2
ocr_keywords = ["ELIMINATED"]

[clip]
post_roll_s = 4
max_extension_s = 10
output_dir = "D:/Clips/TheFinals"
# {date} {time} {event} {count} {events}; без расширения — берётся у файла, который записал OBS
filename = "{time}_{event}-x{count}"

[obs]
host = "localhost"
port = 4455
password_env = "OBS_WS_PASSWORD"   # пароль не хранится в файле

[obs.process]
manage = true                       # клиппер сам запускает и закрывает OBS
exe = "C:/Program Files/obs-studio/bin/64bit/obs64.exe"
profile = "FinalsClipper"
collection = "FinalsClipper"
startup_timeout_s = 30
close_delay_s = 60                  # закрыть OBS через N секунд после выхода из игры
```

Координаты ROI в примере взяты наугад. Реальные значения определяются на калибровке (фаза 1).

## Структура проекта

```
finals-clipper/
  pyproject.toml            # uv, ruff, mypy, pytest
  config.toml
  templates/                # png-шаблоны, вырезанные на калибровке
  src/finals_clipper/
    __main__.py             # entrypoint: tray + main loop
    config.py               # pydantic-модели конфига
    events.py               # EventType, Timestamp (monotonic + wall), GameEvent
    capture.py              # FrameSource, ScreenSource, VideoFileSource
    detectors/
      base.py
      template.py
      ocr.py
    engine.py               # EventEngine (debounce/FSM)
    clips.py                # ClipScheduler (delay, merge) + ClipManager (save, rename)
    recorder.py             # интерфейс Recorder
    obs_client.py
    obs_launcher.py         # скрытый запуск и штатное закрытие OBS
    game_watcher.py
    tray.py
    logging_setup.py
  tools/
    calibrate.py            # скриншот → cv2.selectROI → сохранить ROI и шаблон
    label_video.py          # разметка таймкодов киллов в записи (хоткей во время просмотра)
    eval.py                 # прогон детектора по видео + разметке → precision/recall, задержка
  tests/
    test_config.py          # валидация конфига, ROI, шаблон имени файла
    test_engine.py          # debounce, rising edge, cooldown на синтетике
    test_clips.py           # таймеры и склейка (с фейковыми часами)
    test_obs_launcher.py    # чужой OBS не трогаем, таймаут старта, задержка закрытия (фейковый процесс)
    fixtures/               # короткие кадры с событиями и без
```

## Фазы

### Фаза 0. Подготовка (вручную, до кода)
- [ ] OBS: первый запуск вручную, пройти или пропустить мастер автонастройки (на скрытом старте он бы всплыл).
- [ ] OBS: создать профиль и коллекцию сцен `FinalsClipper` (Profile / Scene Collection → New); источник — Display Capture нужного монитора плюс звук рабочего стола.
- [ ] OBS: Settings → Output → Replay Buffer включён, длина 30 с; энкодер NVENC; качество CQP/CQ около 18–20.
- [ ] OBS: Tools → WebSocket Server Settings → включить, порт 4455, задать пароль; пароль положить в пользовательскую переменную `OBS_WS_PASSWORD`.
- [ ] OBS: Settings → General → включить сворачивание в системный трей (чтобы окно не появлялось в панели задач).
- [ ] Закрыть OBS штатно и проверить скрытый старт: `obs64.exe --minimize-to-tray --profile FinalsClipper --collection FinalsClipper` не должен показывать ни окна, ни диалогов.
- [ ] The Finals запускать в borderless или windowed fullscreen: с exclusive fullscreen DXGI duplication может работать нестабильно.
- [ ] Если в Windows включён HDR (OLED-монитор), проверить, как dxcam отдаёт цвета. Шаблоны снимать в том же режиме, в котором будет идти игра.
- [ ] Записать 3–5 матчей целиком через OBS. Это датасет для фаз 1–2.
- [ ] Наделать скриншотов момента элиминации, смерти и победы в раунде.

**Готово, когда:** есть записи матчей и скриншоты в нативном разрешении.

### Фаза 1. Калибровка и офлайн-детектор
- [ ] `tools/calibrate.py`: открыть скриншот, выделить ROI через `cv2.selectROI`, сохранить ROI в долях экрана и вырезать шаблон.
- [ ] `tools/label_video.py`: проиграть запись и отмечать хоткеем моменты киллов, результат в `labels.json`.
- [ ] `VideoFileSource` + `TemplateDetector` + `EventEngine`.
- [ ] `tools/eval.py`: precision, recall и задержку детекции против разметки (событие засчитывается, если попало в окно ±1 с).

**Готово, когда:** на размеченных записях recall ≥ 95%, не больше 1 ложного срабатывания на матч, обработка ROI < 5 мс на кадр.

### Фаза 2. Повышение точности (только если фаза 1 не дотянула)
- [ ] Несколько шаблонов на событие (разные оружия, цвета, размеры попапа) и multi-scale matching.
- [ ] Matching по краям (Canny), а не по яркости: так меньше зависимость от фона и взрывов.
- [ ] Подключить OCR-подтверждение в зоне неопределённости.
- [ ] Отдельно проверить сложные случаи: спектатор или killcam, повтор раунда, меню, лобби, тренировочный полигон.

### Фаза 3. Живой режим
- [ ] `ScreenSource` (dxcam) с тем же пайплайном.
- [ ] `OBSClient` и `ClipManager` с отложенным сохранением и склейкой.
- [ ] `GameWatcher`: auto start/stop Replay Buffer, пауза детекции вне фокуса.
- [ ] `ObsLauncher`: скрытый запуск OBS при старте игры, ожидание WebSocket, штатное закрытие с задержкой после выхода; OBS, открытый пользователем вручную, не трогается.
- [ ] Логирование событий и confidence в файл: потом пригодится для подстройки порогов.
- [ ] Режим `--dry-run`: только лог событий, без сохранения клипов.

**Готово, когда:** в живом матче клипы появляются в нужной папке с правильными именами, мультикилл даёт один клип, падение FPS в игре незаметно (проверить через оверлей NVIDIA до и после); при этом окно OBS ни разу не появилось, а после выхода из игры процесс OBS завершился сам.

### Фаза 4. Удобство
- [ ] Tray UI, звук при сохранении клипа.
- [ ] Ручной хоткей «сохранить сейчас» (глобальный, через `keyboard` или `pynput`). Он только слушает клавиши и ничего не нажимает в игре.
- [ ] Автозапуск при старте Windows (ярлык в shell:startup).
- [ ] Сборка в один exe через PyInstaller.
- [ ] Чистка старых клипов по лимиту места (опционально).

### Фаза 5. Опционально
- [ ] Дополнительные события: смерть, победа в раунде, кэшаут, каждое со своим ROI и шаблонами.
- [ ] CNN-классификатор: из записей собрать кадры ROI с меткой «есть событие / нет», обучить маленькую сеть (MobileNetV3-small, экспорт в ONNX), инференс на CPU или CUDA через onnxruntime.
- [ ] Метаданные клипа в sidecar JSON: число киллов, время, режим. По ним потом удобно искать.
- [ ] Ночной «супер-кат»: склеить клипы дня в один ролик через ffmpeg.

## Риски и решения

| Риск | Что делаем |
|---|---|
| UI игры меняется с патчами | шаблоны и ROI лежат в конфиге, `calibrate.py` позволяет переснять их за минуту |
| Ложные срабатывания на взрывах и разрушениях | rising edge + N кадров + cooldown, matching по краям, OCR-подтверждение |
| HDR, гамма, цветовой профиль | шаблоны снимаются в том же режиме; matching по grayscale или краям |
| OBS не запущен или перезапущен | лаунчер поднимает его сам; reconnect с backoff, статус в трее |
| Скрытый OBS показал диалог (мастер первого запуска, безопасный режим после краша, подтверждение выхода) | первый запуск делается вручную в фазе 0; закрытие только штатное после `StopReplayBuffer`; если WebSocket не поднялся за таймаут — уведомление в трее с предложением открыть OBS |
| Пользователь сам открыл OBS (например, для стрима) | лаунчер не закрывает процесс, который не запускал |
| Нагрузка на систему | захват только ROI, 30 fps, OCR лишь в зоне неопределённости |
| Античит | только пассивный захват экрана, никаких взаимодействий с процессом игры |

## С чего начать в Claude Code

1. Скелет проекта (uv, ruff, mypy, pytest) и `config.py`.
2. `engine.py` и `clips.py` с тестами на синтетике: эти части не зависят от игры и OBS.
3. `tools/calibrate.py` и `tools/eval.py`. Дальше я дам скриншоты и записи из фазы 0.
