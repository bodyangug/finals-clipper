Finals Clipper
==============

Сначала по-русски, English below.

Что это
-------
Клиппер для The Finals: пока идёт матч, сам сохраняет ваши киллы, ассисты и ревайвы
в короткие клипы. Работает как обычная запись экрана: в игру ничего не внедряет, память не читает, за вас ничего
не нажимает. Всё остаётся на компьютере, в интернет ничего не отправляется.

Что нужно
---------
- Windows 11, 64 бит. На Windows 10 (2004 и новее) клипы будут без звука.
- Видеокарта NVIDIA: на ней идёт запись.
- The Finals.

Как начать
----------
1. Распакуйте архив в любую папку, например C:\Games\FinalsClipper.
   Не запускайте прямо из архива.
2. Запустите FinalsClipper.exe. Windows может показать «Система Windows защитила ваш
   компьютер»: нажмите «Подробнее» → «Выполнить в любом случае» (у программы нет
   платной цифровой подписи).
3. Откроется браузер с мастером настройки: выберите папку для клипов и клавишу.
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
- «Обзор» — состояние: игра, запись, детектор, последние клипы;
- «Клипы» — просмотр, переименование, удаление; «Для Discord» делает копию меньше
  10 МБ и кладёт её в буфер обмена (Ctrl+V в Discord). Несколько клипов выбираются
  квадратиком на карточке (Ctrl+щелчок, Shift+щелчок — подряд, Ctrl+A — все): их можно
  разом скопировать, сделать копии для Discord или удалить;
- «Настройки» — папка клипов, длина клипов, язык, клавиша сохранения и прочее;
- «О программе» — что программа делает и чего не делает.

Если что-то не работает
-----------------------
Настройки → «Сообщить о проблеме» (или то же в меню значка) собирает zip с журналами
и настройками и показывает его в Проводнике. Пришлите его тому, от кого
получили программу. Сам отчёт никуда не отправляется.

Известные ограничения
---------------------
- Детектор настроен на экранах 2560×1440 и проверен на записях 1080p; на других
  разрешениях, сверхшироких мониторах и при изменённом масштабе интерфейса игры он может
  пропускать события. Если матч прошёл без единого клипа, программа об этом скажет.
- Запись работает только на видеокартах NVIDIA.
- Программа не подписана цифровой подписью: Windows и антивирус могут спросить,
  доверяете ли вы ей.

Где что лежит
-------------
- Программа: папка, куда вы её распаковали.
- Настройки и журналы: %APPDATA%\Finals Clipper
- Клипы: Видео\Finals Clipper (или выбранная папка). Рядом с каждым — .json с его
  событиями. Копии для Discord — в подпапке Discord.
- Буфер записи (около 200 МБ, только пока идёт игра) — в подпапке .buffer рядом с клипами.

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
Клипы остаются, пока вы их не удалите сами.


English
=======

What it is
----------
A clipper for The Finals: during a match it saves your eliminations, assists and revives
as short clips by itself. It works the way a screen recorder does: nothing is injected into the game, no memory is
read, no keys are pressed for you. Everything stays on your computer; nothing is sent
anywhere.

You need
--------
- Windows 11, 64-bit. On Windows 10 (2004 and later) clips have no sound.
- An NVIDIA graphics card: it does the recording.
- The Finals.

Getting started
---------------
1. Unzip the archive into any folder, e.g. C:\Games\FinalsClipper. Do not run it from
   inside the zip.
2. Run FinalsClipper.exe. Windows may say "Windows protected your PC": click
   "More info" → "Run anyway" (the program has no paid code signature).
3. A browser opens the set-up wizard: pick the clips folder and a key.
4. Play. The tray icon (by the clock): grey — no game, blue — the game runs, red — a match
   is on and clips are being made, orange — something is wrong, open the app's page.
5. After a match a notification lists the clips. They are in "Videos\Finals Clipper"
   (or the folder you picked).

F8 during a match saves the last 30 seconds as a clip (the key can be changed in the
settings).

The app's page
--------------
Right-click the tray icon → Open:
- Overview — the state of the game, the recording and the detector, the latest clips;
- Clips — watch, rename, delete; "For Discord" makes a copy under 10 MB and puts it on
  the clipboard (Ctrl+V in Discord). Pick several clips with the box on a card
  (Ctrl+click, Shift+click for a run, Ctrl+A for all) to copy them, make their Discord
  copies or delete them at once;
- Settings — clips folder, clip length, language, the save key and more;
- About — what the program does and does not do.

If something does not work
--------------------------
Settings → "Report a problem" (also in the tray menu) builds a zip of the logs and
settings and shows it in Explorer. Send it to whoever gave you the
program. The report itself is not sent anywhere.

Known limitations
-----------------
- The detector was tuned on 2560×1440 screens and checked on 1080p recordings; on other
  resolutions, ultrawide screens or a changed in-game HUD scale it may miss events. If a
  match ends without a single clip, the program says so.
- Recording works on NVIDIA graphics cards only.
- The program has no code signature: Windows and antivirus programs may ask whether you
  trust it.

Where things are
----------------
- The program: the folder you unzipped it to.
- Settings and logs: %APPDATA%\Finals Clipper
- Clips: Videos\Finals Clipper (or the folder you picked), each with a .json of its
  events. Discord copies are in its Discord subfolder.
- The recording buffer (about 200 MB, only while the game runs): the .buffer subfolder of the
  clips folder.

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
Your clips stay until you delete them yourself.
