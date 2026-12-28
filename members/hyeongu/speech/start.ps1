<#
전사 서버를 켠다. 이 PC의 Tailscale IP를 찾아 넣으므로 SPEECH_HOST는 넣지 않는다.

더블클릭으로는 start.cmd(켜기)와 register.cmd(저절로 켜기 등록)를 쓴다.

    powershell -ExecutionPolicy Bypass -File start.ps1              켜기
    powershell -ExecutionPolicy Bypass -File start.ps1 -Register    Windows에 로그인할 때 저절로 켜기
    powershell -ExecutionPolicy Bypass -File start.ps1 -Unregister  저절로 켜기 취소
#>
param(
    [switch]$Register,
    [switch]$Unregister,
    [switch]$Local, # 회의 서버와 같은 PC에서만 쓸 때
    [string]$StartupFolder = [Environment]::GetFolderPath('Startup')
)

$ErrorActionPreference = 'Stop'
$shortcut = Join-Path $StartupFolder 'Dispatch 전사 서버.lnk'
$port = if ($env:SPEECH_PORT) { [int]$env:SPEECH_PORT } else { 8100 }

if ($Unregister) {
    if (Test-Path $shortcut) { Remove-Item $shortcut }
    Write-Host '이제 저절로 켜지지 않습니다. 지금 켜져 있는 서버는 그대로입니다.'
    exit 0
}

# 처음 켤 때처럼 이 터미널에만 넣은 토큰은 다음 로그인 때 없다
$saved = [Environment]::GetEnvironmentVariable('SPEECH_TOKEN', 'User')
if (-not $env:SPEECH_TOKEN) { $env:SPEECH_TOKEN = $saved }
if (-not $env:SPEECH_TOKEN -or ($Register -and -not $saved)) {
    Write-Host '처음 한 번만 묻습니다. 회의 서버 .env의 SPEECH_TOKEN과 같은 값을 붙여 넣고 Enter를 누르세요.'
    $token = "$(Read-Host 'SPEECH_TOKEN')".Trim()
    if ($token -notmatch '^[\x21-\x7e]+$') { # HTTP 헤더에 넣으므로 한글과 공백은 쓸 수 없다
        Write-Host '[실패] 토큰은 영문, 숫자, 기호로만 넣어 주세요.' -ForegroundColor Red
        exit 1
    }
    [Environment]::SetEnvironmentVariable('SPEECH_TOKEN', $token, 'User')
    $env:SPEECH_TOKEN = $token
    Write-Host '이 PC에 저장했습니다.'
}

if ($Register) {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    $link.TargetPath = (Get-Command powershell.exe).Source
    $link.Arguments = "-NoExit -ExecutionPolicy Bypass -File `"$PSCommandPath`"" + $(if ($Local) { ' -Local' })
    $link.WorkingDirectory = $PSScriptRoot
    $link.WindowStyle = 7 # 최소화한 창. 닫으면 서버가 꺼진다
    $link.Save()
    Write-Host '다음에 Windows에 로그인하면 최소화한 창으로 켜집니다. 지금 켜려면 -Register 없이 실행하세요.'
    exit 0
}

if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
    Write-Host "$port 포트가 이미 쓰이고 있습니다. 전사 서버가 켜져 있는지 확인하세요."
    exit 0
}

if ($Local) {
    $env:SPEECH_HOST = '127.0.0.1'
} else {
    $command = Get-Command tailscale -ErrorAction SilentlyContinue
    $tailscale = if ($command) { $command.Source } else { "$env:ProgramFiles\Tailscale\tailscale.exe" }
    if (-not (Test-Path $tailscale)) {
        Write-Host '[실패] Tailscale이 없습니다. 이 PC에서만 쓰려면 -Local을 붙이세요.' -ForegroundColor Red
        exit 1
    }

    # 로그인한 직후에는 Tailscale이 아직 연결되지 않았을 수 있다
    while ($true) {
        $online = $false
        try {
            $status = & $tailscale status --json | Out-String | ConvertFrom-Json
            $online = $status.BackendState -eq 'Running'
        } catch { }
        if ($online) { break }
        Write-Host 'Tailscale 연결을 기다립니다. Tailscale이 켜져 있고 로그인되어 있는지 확인하세요.'
        Start-Sleep -Seconds 10
    }
    $env:SPEECH_HOST = @(& $tailscale ip -4)[0]
}

Write-Host "전사 서버를 켭니다: $($env:SPEECH_HOST):$port (모델을 올리는 동안 기다려 주세요)"
Set-Location $PSScriptRoot
uv run python server.py
exit $LASTEXITCODE
