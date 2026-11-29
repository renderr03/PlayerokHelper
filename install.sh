#!/usr/bin/env bash
set -euo pipefail
umask 077
echo "PlayerokHelper — установка [1/6]: подготовка системы"
SHOPBOT_AUTOSTART="${SHOPBOT_AUTOSTART:-1}"
if [[ "$SHOPBOT_AUTOSTART" != "0" && "$SHOPBOT_AUTOSTART" != "1" ]]; then
    echo "SHOPBOT_AUTOSTART должен быть 1 (по умолчанию) или 0." >&2
    exit 1
fi
if [[ "$SHOPBOT_AUTOSTART" == "1" ]] && { ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; }; then
    echo "Для автозапуска нужен сервер Linux с systemd. Для Docker или ручного запуска задайте SHOPBOT_AUTOSTART=0." >&2
    exit 1
fi
SHOPBOT_PYTHON_EXPLICIT="${SHOPBOT_PYTHON+x}"
SHOPBOT_PYTHON="${SHOPBOT_PYTHON:-python3}"
shopbot_python_version_ok() {
    command -v "$1" >/dev/null 2>&1 && "$1" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' >/dev/null 2>&1
}
shopbot_choose_python() {
    if [[ -n "$SHOPBOT_PYTHON_EXPLICIT" ]]; then
        shopbot_python_version_ok "$SHOPBOT_PYTHON"
        return
    fi
    local candidate
    for candidate in python3 python3.12 python3.11 python3.13; do
        if shopbot_python_version_ok "$candidate"; then
            SHOPBOT_PYTHON="$candidate"
            return 0
        fi
    done
    return 1
}
shopbot_python_modules_ok() {
    "$SHOPBOT_PYTHON" -c 'import ssl, sqlite3, venv, ensurepip' >/dev/null 2>&1
}
shopbot_prepare_system() {
    local needs_packages=0 dependency
    if ! shopbot_choose_python || ! shopbot_python_modules_ok; then
        needs_packages=1
    fi
    for dependency in git curl; do
        command -v "$dependency" >/dev/null 2>&1 || needs_packages=1
    done
    if [[ ! -s /etc/ssl/certs/ca-certificates.crt && ! -s /etc/pki/tls/certs/ca-bundle.crt && ! -s /etc/ssl/cert.pem ]]; then
        needs_packages=1
    fi
    if [[ "$needs_packages" == "0" ]]; then
        echo "Python, venv, Git, curl и сертификаты уже установлены."
        return
    fi
    if [[ "$(uname -s)" != "Linux" || ! -r /etc/os-release ]]; then
        echo "Автоустановка зависимостей поддерживает Ubuntu/Debian. Используйте Ubuntu 24.04+ или Debian 12+." >&2
        exit 1
    fi
    # This is a root-owned OS file, never a file supplied by the repository.
    local ID="" ID_LIKE="" VERSION_ID=""
    . /etc/os-release
    if [[ "$ID" != "ubuntu" && "$ID" != "debian" && " ${ID_LIKE:-} " != *" debian "* ]]; then
        echo "Для автоустановки выберите Ubuntu 24.04+ или Debian 12+. Готовое окружение Python 3.11+ можно использовать с SHOPBOT_AUTOSTART=0." >&2
        exit 1
    fi
    if ! command -v apt-get >/dev/null 2>&1; then
        echo "В системе отсутствует apt-get. Автоустановка рассчитана на стандартный образ Ubuntu/Debian." >&2
        exit 1
    fi
    local -a privilege=()
    if [[ "$(id -u)" != "0" ]]; then
        if ! command -v sudo >/dev/null 2>&1; then
            echo "Для установки системных пакетов запустите установщик от root или пользователя с sudo." >&2
            exit 1
        fi
        echo "Для установки зависимостей sudo может запросить пароль пользователя сервера."
        sudo -v
        privilege=(sudo)
    fi
    local -a apt_options=(-o DPkg::Lock::Timeout=120 -o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
    echo "Устанавливаю Python, venv, pip, Git, curl, сертификаты и системные библиотеки…"
    if ! "${privilege[@]}" env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get "${apt_options[@]}" update; then
        echo "Не удалось загрузить список системных пакетов. Проверьте сеть VPS и доступность репозиториев, затем повторите ту же команду установки." >&2
        exit 1
    fi
    if ! "${privilege[@]}" env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get "${apt_options[@]}" install -y --no-install-recommends python3 python3-venv python3-pip git curl ca-certificates libstdc++6; then
        echo "Системные зависимости не установлены. Устраните ошибку apt-get выше и повторите установку." >&2
        exit 1
    fi
    hash -r
    if ! shopbot_choose_python; then
        if [[ -n "$SHOPBOT_PYTHON_EXPLICIT" ]]; then
            echo "Выбранный SHOPBOT_PYTHON недоступен или старше Python 3.11. Укажите установленный Python 3.11+." >&2
        else
            echo "В репозиториях этой ОС нет подходящего Python 3.11+. Для автоматической установки используйте Ubuntu 24.04+ или Debian 12+. Системный Python не заменялся." >&2
        fi
        exit 1
    fi
    if ! shopbot_python_modules_ok; then
        local python_minor
        python_minor="$("$SHOPBOT_PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
        if [[ ! "$python_minor" =~ ^3\.[0-9]+$ ]] || ! "${privilege[@]}" env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get "${apt_options[@]}" install -y --no-install-recommends "python${python_minor}-venv"; then
            echo "Не удалось подготовить venv выбранной версии Python. Используйте штатный Python Ubuntu 24.04+ / Debian 12+." >&2
            exit 1
        fi
        shopbot_python_modules_ok || { echo "В Python отсутствуют ssl, sqlite3 или ensurepip. Используйте стандартный образ Ubuntu/Debian." >&2; exit 1; }
    fi
}
shopbot_prepare_system
shopbot_git() {
    if command -v timeout >/dev/null 2>&1; then
        timeout 180 git -c http.lowSpeedLimit=100 -c http.lowSpeedTime=30 "$@"
    else
        git -c http.lowSpeedLimit=100 -c http.lowSpeedTime=30 "$@"
    fi
}
echo "[2/6] Подготовка проекта; загрузка из GitHub может занять несколько минут"
SHOPBOT_REPOSITORY="https://github.com/renderr03/PlayerokHelper.git"
SHOPBOT_SCRIPT_PATH="${BASH_SOURCE[0]:-}"
SHOPBOT_SOURCE_DIR=""
if [[ -n "$SHOPBOT_SCRIPT_PATH" && -f "$SHOPBOT_SCRIPT_PATH" ]]; then
    SHOPBOT_SOURCE_DIR="$(cd -- "$(dirname -- "$SHOPBOT_SCRIPT_PATH")" && pwd)"
fi

if [[ -n "$SHOPBOT_SOURCE_DIR" && -f "$SHOPBOT_SOURCE_DIR/pyproject.toml" && -d "$SHOPBOT_SOURCE_DIR/src/shopbot" ]]; then
    SHOPBOT_TARGET="$SHOPBOT_SOURCE_DIR"
else
    SHOPBOT_TARGET="${SHOPBOT_INSTALL_DIR:-${HOME}/PlayerokHelper}"
    command -v git >/dev/null 2>&1 || {
        echo "Нужен git. Для Ubuntu 24.04 / Debian 12: sudo apt-get install git python3 python3-venv" >&2
        exit 1
    }
    if [[ -e "$SHOPBOT_TARGET" ]]; then
        if [[ -e "$SHOPBOT_TARGET/.updates/request.json" || -e "$SHOPBOT_TARGET/.updates/maintenance.json" ]]; then
            echo "Обновление из Telegram уже выполняется или требует восстановления. Проверьте службу обновлятора." >&2
            exit 1
        fi
        if [[ ! -d "$SHOPBOT_TARGET/.git" ]]; then
            echo "Папка $SHOPBOT_TARGET уже существует и не является клоном проекта. Выберите другую через SHOPBOT_INSTALL_DIR." >&2
            exit 1
        fi
        SHOPBOT_ORIGIN="$(git -C "$SHOPBOT_TARGET" remote get-url origin)"
        if [[ "$SHOPBOT_ORIGIN" != "$SHOPBOT_REPOSITORY" && "$SHOPBOT_ORIGIN" != "git@github.com:renderr03/PlayerokHelper.git" ]]; then
            echo "Папка принадлежит другому репозиторию. Установка остановлена." >&2
            exit 1
        fi
        if [[ "$(git -C "$SHOPBOT_TARGET" branch --show-current)" != "main" ]]; then
            echo "Перед обновлением переключите репозиторий на main." >&2
            exit 1
        fi
        git -C "$SHOPBOT_TARGET" diff --quiet && git -C "$SHOPBOT_TARGET" diff --cached --quiet || {
            echo "Есть изменённые файлы проекта. Сохраните их перед обновлением; настройки и данные не удаляются." >&2
            exit 1
        }
        shopbot_git -C "$SHOPBOT_TARGET" pull --ff-only origin main
    else
        shopbot_git clone --depth 1 --branch main "$SHOPBOT_REPOSITORY" "$SHOPBOT_TARGET"
    fi
fi


cd -- "$SHOPBOT_TARGET"
"$SHOPBOT_PYTHON" -c 'import shutil; raise SystemExit(0 if shutil.disk_usage(".").free >= 512*1024*1024 else "Для установки нужно не менее 512 МиБ свободного места")'
if [[ -e .updates/request.json || -e .updates/maintenance.json ]]; then
    echo "Выполняется обновление из Telegram или требуется восстановление. Проверьте /version и службу обновлятора перед установкой." >&2
    exit 1
fi
if [[ ! -x .venv/bin/python ]]; then
    echo "[3/6] Создание Python-окружения"
    "$SHOPBOT_PYTHON" -m venv .venv || {
        echo "Не удалось создать окружение. Для Ubuntu 24.04 / Debian 12 установите python3-venv." >&2
        exit 1
    }
fi
if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    echo "Подготавливаю pip в окружении приложения…"
    .venv/bin/python -m ensurepip --upgrade
fi
echo "[4/6] Установка пакетов"
.venv/bin/python -m pip install --disable-pip-version-check -c constraints.txt .
echo "[5/6] Настройка: вводите токен только после соответствующего приглашения"
.venv/bin/playerokhelper setup --directory "$SHOPBOT_TARGET"
.venv/bin/playerokhelper telegram-check
echo "PlayerokHelper установлен в: $SHOPBOT_TARGET"
if [[ "${SHOPBOT_AUTOSTART:-1}" == "1" ]]; then
    echo "[6/6] Запуск службы и обновлятора"
    .venv/bin/playerokhelper install-service --directory "$SHOPBOT_TARGET"
elif [[ "${SHOPBOT_AUTOSTART:-1}" == "0" ]]; then
    echo "Автозапуск отключён через SHOPBOT_AUTOSTART=0."
    echo "Запуск вручную: bash \"$SHOPBOT_TARGET/start.sh\""
else
    echo "SHOPBOT_AUTOSTART должен быть 1 (по умолчанию) или 0." >&2
    exit 1
fi
echo "Готово. Откройте бота в Telegram и нажмите «Начать». Настройки и обновления доступны кнопками."
