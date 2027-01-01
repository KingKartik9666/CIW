# Stops this project's PostgreSQL, and a Mailpit only if it runs from this project's .tools.
. "$PSScriptRoot\env.ps1"   # also sets $root, the project folder
& pg_ctl.exe -D "$root\.tools\pgdata" -m fast stop
Get-Process mailpit -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$root\.tools\*" } | Stop-Process
