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
- OBS Studio 30 или новее: https://obsproject.com (обычная установка).
- The Finals.
- Видеокарта NVIDIA, AMD или Intel желательна: клипы сжимаются на ней. Без неё тоже
  работает, только медленнее.

Как начать
----------
1. Распакуйте архив в любую папку, например C:\Games\FinalsClipper.
   Не запускайте прямо из архива.
2. Запустите FinalsClipper.exe. Windows может показать «Система Windows защитила ваш
   компьютер»: нажмите «Подробнее» → «Выполнить в любом случае» (у программы нет
   платной цифровой подписи).
3. Откроется браузер с мастером настройки: выберите папку для клипов и нажмите
   «Настроить OBS». Если OBS открыт, закройте его перед этим.
4. Играйте. Значок программы в трее (у часов): серый — игры нет, синий — игра
   запущена, красный — идёт матч и клипы пишутся, оранжевый — что-то не так,
   откройте страницу программы.
5. После матча придёт уведомление со списком клипов. Клипы лежат в папке
   «Видео\Finals Clipper» (или той, что выбрали).

F8 во время матча сохраняет последние 30 секунд как клип (клавишу можно поменять
в настройках).

Страница программы
------------------
Правый клик по значку в трее → «Открыть». Там:
- «Обзор» — состояние: игра, OBS, детектор, последние клипы;
- «Клипы» — просмотр, переименование, удаление; «Для Discord» делает копию меньше
  10 МБ и кладёт её в буфер обмена (Ctrl+V в Discord);
- «Настройки» — папка клипов, длина клипов, язык, клавиша сохранения и прочее;
- «О программе» — что программа делает и чего не делает.

Если что-то не работает
-----------------------
Настройки → «Сообщить о проблеме» (или то же в меню значка) собирает zip с журналами
и настройками, без паролей, и показывает его в Проводнике. Пришлите его разработчику.

Где что лежит
-------------
- Программа: папка, куда вы её распаковали.
- Настройки и журналы: %APPDATA%\Finals Clipper
- Клипы: Видео\Finals Clipper (или выбранная папка).
- OBS: программа добавляет в OBS свой профиль и коллекцию сцен «FinalsClipper»
  и включает WebSocket-сервер. Ваши профили и сцены не меняются.

Как удалить
-----------
1. Правый клик по значку в трее → «Выход».
2. Если включали автозапуск: выключите его в настройках до удаления
   (или удалите ярлык Finals Clipper из папки shell:startup).
3. Удалите папку программы и папку %APPDATA%\Finals Clipper.
4. В OBS при желании удалите профиль и коллекцию сцен «FinalsClipper».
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
- OBS Studio 30 or newer: https://obsproject.com (a normal install).
- The Finals.
- An NVIDIA, AMD or Intel GPU helps: clips are compressed on it. Without one it still
  works, more slowly.

Getting started
---------------
1. Unzip the archive into any folder, e.g. C:\Games\FinalsClipper. Do not run it from
   inside the zip.
2. Run FinalsClipper.exe. Windows may say "Windows protected your PC": click
   "More info" → "Run anyway" (the program has no paid code signature).
3. A browser opens the set-up wizard: pick the clips folder and press "Set up OBS".
   Close OBS first if it is open.
4. Play. The tray icon (by the clock): grey — no game, blue — the game runs, red — a match
   is on and clips are being made, orange — something is wrong, open the app's page.
5. After a match a notification lists the clips. They are in "Videos\Finals Clipper"
   (or the folder you picked).

F8 during a match saves the last 30 seconds as a clip (the key can be changed in the
settings).

The app's page
--------------
Right-click the tray icon → Open:
- Overview — the state of the game, OBS and the detector, the latest clips;
- Clips — watch, rename, delete; "For Discord" makes a copy under 10 MB and puts it on
  the clipboard (Ctrl+V in Discord);
- Settings — clips folder, clip length, language, the save key and more;
- About — what the program does and does not do.

If something does not work
--------------------------
Settings → "Report a problem" (also in the tray menu) builds a zip of the logs and
settings, without passwords, and shows it in Explorer. Send it to the developer.

Where things are
----------------
- The program: the folder you unzipped it to.
- Settings and logs: %APPDATA%\Finals Clipper
- Clips: Videos\Finals Clipper (or the folder you picked).
- OBS: the program adds its own profile and scene collection "FinalsClipper" to OBS and
  turns on the WebSocket server. Your own profiles and scenes are not changed.

Uninstalling
------------
1. Right-click the tray icon → Quit.
2. If you turned on starting with Windows, turn it off in the settings first (or delete
   the Finals Clipper shortcut from the shell:startup folder).
3. Delete the program's folder and %APPDATA%\Finals Clipper.
4. In OBS, delete the "FinalsClipper" profile and scene collection if you like.
Your clips stay until you delete them yourself.
