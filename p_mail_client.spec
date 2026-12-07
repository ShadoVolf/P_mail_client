# -*- mode: python ; coding: utf-8 -*-
"""Спецификация PyInstaller для сборки P_Mail_Client.

Сборка (из корня репозитория):

    python -m pip install pyinstaller          # или -r requirements-dev.txt
    pyinstaller p_mail_client.spec             # onedir: dist/P_Mail_Client/
    dist/P_Mail_Client/P_Mail_Client           # запуск (Linux) / P_Mail_Client.exe (Windows)

Режим ONEFILE=True собирает один файл dist/P_Mail_Client (медленнее
стартует: при каждом запуске распаковывается во временную папку).
Режим по умолчанию (ONEFILE=False) -- папка с exe и зависимостями:
быстрее и надёжнее для DearPyGui.

Рабочие файлы приложение ищет в каталоге запуска: ``config.json``
(создаётся окном «Настройки»), необязательный каталог ``extensions/``
со своими расширениями и ``dozor_rules.json``, локальный кэш
``client_data/cache.db``. Запускайте exe из его собственной папки,
чтобы относительные пути разрешались корректно. Пример конфигурации
``config.example.json`` зашит в сборку и подхватывается через
``sys._MEIPASS`` даже при пустом рабочем каталоге.

``mysql.connector.locales.*`` подгружается динамическим __import__,
поэтому все подмодули mysql.connector собраны в hiddenimports.
"""

from PyInstaller.utils.hooks import collect_submodules

#: Собрать один исполняемый файл вместо папки (True/False).
ONEFILE = False

#: Имя приложения (exe в dist/).
APP_NAME = "P_Mail_Client"

#: Файл иконки (например, "icon.ico"); None -- без иконки.
ICON = None


a = Analysis(
    # точка входа: python -m p_mail_client
    ["p_mail_client/__main__.py"],
    pathex=[],
    binaries=[],
    # пример конфигурации едет внутрь сборки (дефолты первого запуска)
    datas=[("config.example.json", "."), ("fonts", "fonts")],
    # mysql.connector грузит locales динамически -- собираем всё
    hiddenimports=collect_submodules("mysql.connector"),
    hookspath={},
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name=APP_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,  # GUI-приложение (DearPyGui)
        icon=ICON,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name=APP_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,  # GUI-приложение (DearPyGui)
        icon=ICON,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name=APP_NAME,
    )
