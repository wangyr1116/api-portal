# Start the local portable MySQL used by api-portal.
# If the data directory is not initialized, initialize it first.
param(
    [string]$Mysqld = "D:\llm-learning\tools\mysql-8.4.9\PFiles64\MySQL\MySQL Server 8.4\bin\mysqld.exe",
    [int]$Port = 3307
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DataDir = Join-Path $Root ".mysql-data"
$UndoDir = Join-Path $Root ".mysql-undo"
$IniPath = Join-Path $Root "my-local.ini"
$ErrorLog = Join-Path $DataDir "server-stderr.log"
$OutputLog = Join-Path $DataDir "server-stdout.log"

if (-not (Test-Path -LiteralPath $Mysqld)) {
    throw "mysqld.exe not found: $Mysqld. Pass -Mysqld with the actual path."
}

function Test-MySqlReady {
    param([int]$WaitSeconds = 1)
    Start-Sleep -Seconds $WaitSeconds
    return [bool](Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Start-MySqlProcess {
    if (Test-Path -LiteralPath $ErrorLog) { Remove-Item -LiteralPath $ErrorLog -Force }
    if (Test-Path -LiteralPath $OutputLog) { Remove-Item -LiteralPath $OutputLog -Force }

    return Start-Process -FilePath $Mysqld `
        -WorkingDirectory $DataDir `
        -ArgumentList @("--defaults-file=$IniPath", "--console") `
        -WindowStyle Hidden `
        -RedirectStandardError $ErrorLog `
        -RedirectStandardOutput $OutputLog `
        -PassThru
}

function Wait-MySqlReady {
    param([int]$Seconds = 30)
    for ($i = 0; $i -lt $Seconds; $i++) {
        if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
            return $true
        }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Backup-UndoFiles {
    param([string]$Reason)
    $files = Get-ChildItem -LiteralPath $UndoDir -Force -ErrorAction SilentlyContinue
    if (-not $files) { return $null }

    $backupDir = Join-Path $Root (".mysql-undo-backup-" + $Reason + "-" + (Get-Date -Format "yyyyMMddHHmmss"))
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
    $files | Move-Item -Destination $backupDir -Force
    Write-Host "Undo files moved to backup: $backupDir"
    return $backupDir
}

$existingListener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
if ($existingListener) {
    Write-Host "MySQL is already listening on port $Port."
    exit 0
}

$needsInitialize = -not (Test-Path -LiteralPath (Join-Path $DataDir "mysql.ibd"))
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
New-Item -ItemType Directory -Path $UndoDir -Force | Out-Null

$baseDir = (Split-Path (Split-Path $Mysqld -Parent) -Parent).Replace("\", "/")
$dataPath = $DataDir.Replace("\", "/")
$undoPath = $UndoDir.Replace("\", "/")

# innodb_undo_log_truncate=OFF avoids the observed Windows portable restart issue
# where an undo truncation marker is followed by "undo file already exists".
$iniContent = @"
[mysqld]
basedir=$baseDir
datadir=$dataPath
innodb_undo_directory=$undoPath
innodb_directories=$dataPath;$undoPath
innodb_undo_log_truncate=OFF
port=$Port
character-set-server=utf8mb4
collation-server=utf8mb4_unicode_ci
max_connections=50
"@
Set-Content -LiteralPath $IniPath -Value $iniContent -Encoding ASCII

if ($needsInitialize) {
    Write-Host "Initializing MySQL data directory: $DataDir"
    & $Mysqld "--defaults-file=$IniPath" --initialize-insecure --console
    if ($LASTEXITCODE -ne 0) {
        throw "MySQL initialization failed with exit code $LASTEXITCODE."
    }

    # MySQL 8.4.9 Windows portable first start may treat the undo files created
    # during initialization as files that still need to be created. Move those
    # initial undo files aside once; normal startup recreates them.
    Backup-UndoFiles -Reason "init" | Out-Null
}

$process = Start-MySqlProcess
if (Wait-MySqlReady -Seconds 30) {
    Write-Host "MySQL started at 127.0.0.1:$Port"
    exit 0
}

$errorText = ""
if (Test-Path -LiteralPath $ErrorLog) {
    $errorText = Get-Content -LiteralPath $ErrorLog -Raw
}

$undoAlreadyExists = (
    $errorText -match "MY-013039" -and
    $errorText -match "already exists" -and
    (Get-ChildItem -LiteralPath $UndoDir -Force -ErrorAction SilentlyContinue)
)

if ($undoAlreadyExists) {
    Write-Host "Detected known local MySQL undo-file startup issue. Backing up undo files and retrying once..."
    if (-not $process.HasExited) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
    Backup-UndoFiles -Reason "restart" | Out-Null

    $process = Start-MySqlProcess
    if (Wait-MySqlReady -Seconds 30) {
        Write-Host "MySQL started after undo-file recovery at 127.0.0.1:$Port"
        exit 0
    }
}

Write-Host "MySQL did not become ready. Last 80 stderr lines:"
if (Test-Path -LiteralPath $ErrorLog) {
    Get-Content -LiteralPath $ErrorLog -Tail 80
}
exit 1
