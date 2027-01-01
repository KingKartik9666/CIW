# Installs this project's tools into .tools (TR-ENV-01, TR-NFR-06; versions from decision 007):
# uv, PostgreSQL, Mailpit and gitleaks, then Python with uv, then (the first time only) an empty
# PostgreSQL cluster. Windows x64 only. Safe to run again: a tool already at its pinned version
# is skipped. Run it from the project folder:  .\.tools\install-tools.ps1
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # PowerShell 5.1 downloads and unpacks far faster without the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12   # GitHub needs TLS 1.2; PowerShell 5.1 may not offer it by default
. "$PSScriptRoot\env.ps1"   # the project variables; also sets $root, the project folder

function Stop-Install($message) {
  Write-Host $message
  exit 1
}

# The PostgreSQL programs need vcruntime140.dll, which their archive does not bring. Installing
# it needs administrator rights, so this script only checks for it.
if (-not (Test-Path "$env:WINDIR\System32\vcruntime140.dll")) {
  Stop-Install 'PostgreSQL needs the Microsoft Visual C++ Redistributable (x64). Install it from https://aka.ms/vc14/vc_redist.x64.exe (Microsoft), then run this script again.'
}

$downloads = "$root\.tools\downloads"
New-Item -ItemType Directory -Force "$root\.tmp", $downloads | Out-Null

# Each archive, its SHA-256 as the publisher lists it (uv and PostgreSQL: the .sha256 file next
# to the archive; Mailpit: the asset digest on the release page; gitleaks: its checksums file),
# the folder it unpacks into, and a command whose output shows the version.
$tools = @(
  @{ Url = 'https://github.com/astral-sh/uv/releases/download/0.13.17/uv-x86_64-pc-windows-msvc.zip'
     Sha256 = '36f0b1614657755db8782842a627bc56f293a6275cfc5d14fa2d62b215646a55'
     Into = "$root\.tools\uv"
     Program = "$root\.tools\uv\uv.exe"; Arguments = @('--version'); Version = 'uv 0.13.17' },
  @{ Url = 'https://get.enterprisedb.com/postgresql/postgresql-17.12-4-windows-x64-binaries.zip'
     Sha256 = 'a8cc32b7b87f849fe02f53a07a08f5f3fea1941bd607d347f1454e0502806a08'
     Into = "$root\.tools"   # the archive holds the folder pgsql
     Program = "$root\.tools\pgsql\bin\postgres.exe"; Arguments = @('--version'); Version = '(PostgreSQL) 17.12' },
  @{ Url = 'https://github.com/axllent/mailpit/releases/download/v1.35.1/mailpit-windows-amd64.zip'
     Sha256 = '9d2c3cff5066130b4ec441a6d4e8bc53bc291ad9eaaab640ae120f912d708d27'
     Into = "$root\.tools\mailpit"
     Program = "$root\.tools\mailpit\mailpit.exe"; Arguments = @('version', '--no-release-check'); Version = 'v1.35.1' },
  @{ Url = 'https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_windows_x64.zip'
     Sha256 = 'd29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e'
     Into = "$root\.tools\gitleaks"
     Program = "$root\.tools\gitleaks\gitleaks.exe"; Arguments = @('version'); Version = '8.30.1' }
)

foreach ($tool in $tools) {
  $name = Split-Path -Leaf $tool.Url
  if ((Test-Path $tool.Program) -and (((& $tool.Program $tool.Arguments) -join ' ') -like "*$($tool.Version)*")) {
    Write-Host "$name : already installed, skipped"
    continue
  }
  $archive = "$downloads\$name"
  if (-not (Test-Path $archive)) {
    Write-Host "$name : downloading"
    # Into a .part file first, so a broken download never takes the archive's name.
    Invoke-WebRequest -Uri $tool.Url -OutFile "$archive.part" -UseBasicParsing
    Move-Item "$archive.part" $archive
  }
  # -ne ignores case: Get-FileHash gives capital letters, the pins small ones.
  if ((Get-FileHash -Algorithm SHA256 $archive).Hash -ne $tool.Sha256) {
    Stop-Install "$name does not match its pinned SHA-256. Delete $archive and run this script again."
  }
  Write-Host "$name : unpacking"
  Expand-Archive -Path $archive -DestinationPath $tool.Into -Force
}

# Python into .tools\python, where env.ps1 points uv (UV_PYTHON_INSTALL_DIR). uv.toml's
# python-downloads = "manual" still allows this explicit install.
Write-Host 'Python 3.14.11 : installing with uv'
& uv python install 3.14.11
if ($LASTEXITCODE -ne 0) { Stop-Install 'uv could not install Python 3.14.11.' }

# The first time only: an empty cluster in .tools\pgdata. Its superuser password is random and
# is kept only in .tools\secrets\pgpass.conf (PGPASSFILE); it is never shown. Locale C and UTF8,
# as on the development machine's cluster.
if (-not (Test-Path "$root\.tools\pgdata")) {
  Write-Host 'PostgreSQL : creating the cluster in .tools\pgdata'
  New-Item -ItemType Directory -Force "$root\.tools\secrets", "$root\.tools\pglog" | Out-Null
  $bytes = New-Object byte[] 24
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $password = -join ($bytes | ForEach-Object { $_.ToString('x2') })
  Set-Content -Path $env:PGPASSFILE -Value "localhost:5432:*:postgres:$password" -Encoding ASCII
  # initdb reads the password from a file, so it never appears on a command line.
  $passwordFile = "$root\.tmp\initdb-password.txt"
  Set-Content -Path $passwordFile -Value $password -Encoding ASCII
  try {
    & initdb.exe -D "$root\.tools\pgdata" -U postgres --auth=scram-sha-256 -E UTF8 --locale=C "--pwfile=$passwordFile"
  } finally {
    Remove-Item $passwordFile
  }
  if ($LASTEXITCODE -ne 0) { Stop-Install 'initdb could not create .tools\pgdata.' }
}

Write-Host 'Done. Next (README section 2): . .\.tools\env.ps1 ; .\.tools\start-services.ps1 ; uv run python tasks.py setup'
