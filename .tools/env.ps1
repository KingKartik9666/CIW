# Dot-source before running project commands:  . '.\.tools\env.ps1'
# Uses the project-local uv in .tools/uv (decision 007). Keeps Python, uv, PostgreSQL client files and temp files inside the project folder (owner rule: nothing on C:).
# The project folder is the one above this script's folder, wherever the project was cloned.
$root = Split-Path -Parent $PSScriptRoot
$env:UV_PYTHON_INSTALL_DIR = "$root\.tools\python"
$env:UV_PYTHON_BIN_DIR     = "$root\.tools\python-bin"
$env:UV_PYTHON_INSTALL_BIN = '0'
$env:UV_PYTHON_NO_REGISTRY = '1'
$env:UV_CACHE_DIR          = "$root\.tools\uv-cache"
$env:TEMP = "$root\.tmp"; $env:TMP = "$root\.tmp"
$env:PGPASSFILE   = "$root\.tools\secrets\pgpass.conf"
$env:PSQL_HISTORY = "$root\.tools\secrets\psql_history"
$env:PATH = "$root\.tools\uv;$root\.tools\pgsql\bin;$root\.tools\mailpit;$env:PATH"
