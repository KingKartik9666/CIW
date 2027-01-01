# Starts PostgreSQL (localhost:5432) and Mailpit (SMTP localhost:1025, web localhost:8025). Data and logs stay in .tools.
. "$PSScriptRoot\env.ps1"   # also sets $root, the project folder
& pg_ctl.exe -D "$root\.tools\pgdata" status *> $null
if ($LASTEXITCODE -ne 0) { & pg_ctl.exe -D "$root\.tools\pgdata" -l "$root\.tools\pglog\postgres.log" -o '-p 5432 -c listen_addresses=localhost' -w start }
if (-not (Get-Process mailpit -ErrorAction SilentlyContinue)) {
  # Start-Process joins the arguments into one line, so the database path keeps its own quotes.
  Start-Process -FilePath "$root\.tools\mailpit\mailpit.exe" -ArgumentList '--database',"`"$root\.tools\mailpit\mailpit.db`"",'--smtp','localhost:1025','--listen','localhost:8025' -WindowStyle Hidden -RedirectStandardOutput "$root\.tools\mailpit\mailpit.log" -RedirectStandardError "$root\.tools\mailpit\mailpit.err.log"
}
