# Source before running project commands in Git Bash:  source .tools/env.sh
# Uses the project-local uv in .tools/uv (decision 007). Keeps Python, uv, PostgreSQL client files and temp files inside the project folder (owner rule: nothing on C:).
# The project folder is the one above this script's folder, wherever the project was cloned:
# its Git Bash form for PATH, and its Windows form (cygpath -m) for the programs that read the rest.
posix_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
root="$(cygpath -m "$posix_root")"
export UV_PYTHON_INSTALL_DIR="$root/.tools/python"
export UV_PYTHON_BIN_DIR="$root/.tools/python-bin"
export UV_PYTHON_INSTALL_BIN=0
export UV_PYTHON_NO_REGISTRY=1
export UV_CACHE_DIR="$root/.tools/uv-cache"
export TEMP="$root/.tmp" TMP="$root/.tmp" TMPDIR="$root/.tmp"
export PGPASSFILE="$root/.tools/secrets/pgpass.conf"
export PSQL_HISTORY="$root/.tools/secrets/psql_history"
export PATH="$posix_root/.tools/uv:$posix_root/.tools/pgsql/bin:$posix_root/.tools/mailpit:$PATH"
unset posix_root root   # leave only the variables above in the shell
