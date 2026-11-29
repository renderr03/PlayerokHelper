#!/usr/bin/env bash
# Exercise real apt + pip in a clean distro. No Telegram credentials or service.
set -euo pipefail
if bash install.sh </dev/null > /tmp/install.log 2>&1; then
    echo "Installation unexpectedly succeeded without private console input" >&2
    exit 1
fi
tail -20 /tmp/install.log
.venv/bin/python - <<'PY'
import pathlib
import subprocess
import sys

import aiogram
import cryptography
import curl_cffi
import httpx
import PIL
import shopbot.runtime

text = pathlib.Path('/tmp/install.log').read_text()
assert '[5/6] Настройка:' in text, 'Installer failed before private setup'
assert 'Настройки не сохранены: проверьте консоль' in text
assert 'Готово.' not in text
assert not pathlib.Path('.env').exists()
subprocess.run([sys.executable, '-m', 'pip', 'check'], check=True)
print('CLEAN_INSTALL_REACHED_PRIVATE_SETUP', sys.version.split()[0], 'aiogram', aiogram.__version__)
PY
