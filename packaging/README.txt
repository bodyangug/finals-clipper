Finals Clipper
==============

Сначала по-русски, English below.

Что это
-------
Клиппер для The Finals: пока идёт матч, сам сохраняет ваши киллы, ассисты и ревайвы
в короткие клипы. Работает через OBS Studio (его replay buffer) и снимки экрана,
как обычная запись экрана: в игру ничего не внедряет, память не читает, за вас ничего
не нажимает. Всё остаётся на компьютере, в интернет ничего не отправляется.

Что нужно
---------
- Windows 10 или 11, 64 бит.
- OBS Studio 31 или новее: https://obsproject.com (обычная установка или Steam).
- The Finals.
- Видеокарта с кодировщиком видео (NVIDIA, AMD, Intel): на ней OBS пишет игру, а клиппер
  сжимает клипы. Без неё OBS пишет на процессоре (игре достаётся меньше), а клипы
  не сжимаются и остаются большими (около 250 МБ на 15 секунд).

Как начать
----------
1. Распакуйте архив в любую папку, например C:\Games\FinalsClipper.
   Не запускайте прямо из архива.
2. Запустите FinalsClipper.exe. Windows может показать «Система Windows защитила ваш
   компьютер»: нажмите «Подробнее» → «Выполнить в любом случае» (у программы нет
   платной цифровой подписи).
3. Откроется браузер с мастером настройки: выберите папку для клипов и нажмите
   «Настроить OBS». Если OBS открыт, закройте его перед этим.
4. Свой OBS перед игрой закрывайте: клиппер сам запускает OBS со своим профилем, когда
   начинается игра, и закрывает после. Открытый вами OBS он использует как есть, и
   клипов может не быть, если в его профиле нет буфера повтора.
5. Играйте. Значок программы в трее (у часов): серый — игры нет, синий — игра
   запущена, красный — идёт матч и клипы пишутся, оранжевый — что-то не так,
   откройте страницу программы.
6. После матча придёт уведомление со списком клипов. Клипы лежат в папке
   «Видео\Finals Clipper» (или той, что выбрали).

F8 во время матча сохраняет последние 30 секунд как клип (клавишу можно поменять
в настройках).

Без OBS (пробно)
----------------
Если OBS ставить не хочется, на втором шаге мастера выберите «Встроенная запись, без
OBS» (или Настройки → Сессия → «Чем захватывать игру»). Тогда клиппер сам снимает окно
игры средствами Windows и пишет звук только игры. Нужна видеокарта NVIDIA; звук игры —
с Windows 11. Это новая функция: если клипы дёргаются или без звука, вернитесь на OBS и
пришлите отчёт о проблеме.

Страница программы
------------------
Правый клик по значку в трее → «Открыть». Там:
- «Обзор» — состояние: игра, OBS, детектор, последние клипы;
- «Клипы» — просмотр, переименование, удаление; «Для Discord» делает копию меньше
  10 МБ и кладёт её в буфер обмена (Ctrl+V в Discord). Несколько клипов выбираются
  квадратиком на карточке (Ctrl+щелчок, Shift+щелчок — подряд, Ctrl+A — все): их можно
  разом скопировать, сделать копии для Discord или удалить;
- «Настройки» — папка клипов, длина клипов, язык, клавиша сохранения и прочее;
- «О программе» — что программа делает и чего не делает.

Если что-то не работает
-----------------------
Настройки → «Сообщить о проблеме» (или то же в меню значка) собирает zip с журналами
и настройками, без паролей, и показывает его в Проводнике. Пришлите его тому, от кого
получили программу. Сам отчёт никуда не отправляется.

Известные ограничения
---------------------
- Детектор настроен на экранах 2560×1440 и проверен на записях 1080p; на других
  разрешениях, сверхшироких мониторах и при изменённом масштабе интерфейса игры он может
  пропускать события. Если матч прошёл без единого клипа, программа об этом скажет.
- Нужен OBS 31 или новее; проверено на OBS 33.
- Программа не подписана цифровой подписью: Windows и антивирус могут спросить,
  доверяете ли вы ей.

Где что лежит
-------------
- Программа: папка, куда вы её распаковали.
- Настройки и журналы: %APPDATA%\Finals Clipper
- Клипы: Видео\Finals Clipper (или выбранная папка). Рядом с каждым — .json с его
  событиями. Копии для Discord — в подпапке Discord.
- Файлы OBS (сохранённый буфер): папка «<папка клипов> - записи» рядом с клипами;
  клиппер удаляет из неё то, что нарезал.
- OBS: программа добавляет в OBS свой профиль и коллекцию сцен «FinalsClipper»
  и включает WebSocket-сервер с паролем. Ваши профили и сцены не меняются; изменённые
  файлы OBS сначала копируются в %APPDATA%\obs-studio\finals-clipper-backup-*.
- Пароль WebSocket: в переменной Windows OBS_WS_PASSWORD вашей учётной записи и в
  настройках OBS.

Как обновить
------------
Выйдите из программы (значок → «Выход»), удалите старую папку программы и распакуйте
новую на её место (в ту же папку, иначе автозапуск будет искать старую). Настройки и
клипы останутся.

Как удалить
-----------
1. Правый клик по значку в трее → «Выход».
2. Если включали автозапуск: выключите его в настройках до удаления
   (или удалите ярлык Finals Clipper из папки shell:startup).
3. Удалите папку программы и папку %APPDATA%\Finals Clipper (там же журналы и отчёты).
4. В OBS при желании удалите профиль и коллекцию сцен «FinalsClipper»
   (Профиль / Коллекция сцен → Удалить), выключите WebSocket-сервер
   (Сервис → Настройки WebSocket-сервера) и удалите папки
   %APPDATA%\obs-studio\finals-clipper-backup-*.
5. Удалите переменную OBS_WS_PASSWORD: Пуск → «Изменение переменных среды текущего
   пользователя» → выберите её → «Удалить».
6. Папка «… - записи» рядом с клипами больше не нужна.
Клипы остаются, пока вы их не удалите сами.


English
=======

What it is
----------
A clipper for The Finals: during a match it saves your eliminations, assists and revives
as short clips by itself. It works through OBS Studio (its replay buffer) and screen
capture, the way a screen recorder does: nothing is injected into the game, no memory is
read, no keys are pressed for you. Everything stays on your computer; nothing is sent
anywhere.

You need
--------
- Windows 10 or 11, 64-bit.
- OBS Studio 31 or newer: https://obsproject.com (a normal install, or from Steam).
- The Finals.
- A graphics card with a video encoder (NVIDIA, AMD, Intel): OBS records the game on it,
  and the clipper compresses clips on it. Without one OBS records on the CPU (leaving
  less to the game) and clips stay uncompressed and large (about 250 MB per 15 s).

Getting started
---------------
1. Unzip the archive into any folder, e.g. C:\Games\FinalsClipper. Do not run it from
   inside the zip.
2. Run FinalsClipper.exe. Windows may say "Windows protected your PC": click
   "More info" → "Run anyway" (the program has no paid code signature).
3. A browser opens the set-up wizard: pick the clips folder and press "Set up OBS".
   Close OBS first if it is open.
4. Close your own OBS before playing: the clipper starts OBS with its own profile when
   the game starts and closes it after. An OBS you opened yourself is used as it is, and
   there may be no clips if its profile has no replay buffer.
5. Play. The tray icon (by the clock): grey — no game, blue — the game runs, red — a match
   is on and clips are being made, orange — something is wrong, open the app's page.
6. After a match a notification lists the clips. They are in "Videos\Finals Clipper"
   (or the folder you picked).

F8 during a match saves the last 30 seconds as a clip (the key can be changed in the
settings).

Without OBS (experimental)
--------------------------
If you would rather not install OBS, pick "Built-in recording, no OBS" on the wizard's
second step (or Settings → Session → "What captures the game"). The clipper then captures
the game's window itself, through Windows, with the game's sound only. Needs an NVIDIA
graphics card; the game's sound needs Windows 11. It is new: if clips stutter or have no
sound, go back to OBS and send a problem report.

The app's page
--------------
Right-click the tray icon → Open:
- Overview — the state of the game, OBS and the detector, the latest clips;
- Clips — watch, rename, delete; "For Discord" makes a copy under 10 MB and puts it on
  the clipboard (Ctrl+V in Discord). Pick several clips with the box on a card
  (Ctrl+click, Shift+click for a run, Ctrl+A for all) to copy them, make their Discord
  copies or delete them at once;
- Settings — clips folder, clip length, language, the save key and more;
- About — what the program does and does not do.

If something does not work
--------------------------
Settings → "Report a problem" (also in the tray menu) builds a zip of the logs and
settings, without passwords, and shows it in Explorer. Send it to whoever gave you the
program. The report itself is not sent anywhere.

Known limitations
-----------------
- The detector was tuned on 2560×1440 screens and checked on 1080p recordings; on other
  resolutions, ultrawide screens or a changed in-game HUD scale it may miss events. If a
  match ends without a single clip, the program says so.
- OBS 31 or newer is needed; tested on OBS 33.
- The program has no code signature: Windows and antivirus programs may ask whether you
  trust it.

Where things are
----------------
- The program: the folder you unzipped it to.
- Settings and logs: %APPDATA%\Finals Clipper
- Clips: Videos\Finals Clipper (or the folder you picked), each with a .json of its
  events. Discord copies are in its Discord subfolder.
- OBS's files (the saved buffer): a "<clips folder> - recordings" folder beside the
  clips; the clipper deletes what it has cut from there.
- OBS: the program adds its own profile and scene collection "FinalsClipper" to OBS and
  turns on the WebSocket server with a password. Your own profiles and scenes are not
  changed; OBS files it changes are first copied to
  %APPDATA%\obs-studio\finals-clipper-backup-*.
- The WebSocket password: in the Windows variable OBS_WS_PASSWORD of your account, and in
  OBS's settings.

Updating
--------
Quit the program (tray icon → Quit), delete the old program folder and unzip the new one
in its place (the same folder, or starting with Windows will look for the old one). Your
settings and clips stay.

Uninstalling
------------
1. Right-click the tray icon → Quit.
2. If you turned on starting with Windows, turn it off in the settings first (or delete
   the Finals Clipper shortcut from the shell:startup folder).
3. Delete the program's folder and %APPDATA%\Finals Clipper (logs and reports too).
4. In OBS, if you like, remove the "FinalsClipper" profile and scene collection
   (Profile / Scene Collection → Remove), turn the WebSocket server off
   (Tools → WebSocket Server Settings) and delete the
   %APPDATA%\obs-studio\finals-clipper-backup-* folders.
5. Remove the OBS_WS_PASSWORD variable: Start → "Edit environment variables for your
   account" → select it → Delete.
6. The "… - recordings" folder beside the clips is no longer needed.
Your clips stay until you delete them yourself.
