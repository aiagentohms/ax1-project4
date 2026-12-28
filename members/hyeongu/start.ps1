<#
DB, 회의 서버, Funnel을 한 번에 켠다. 끌 때는 Ctrl+C를 한 번 누른다.

start.cmd를 더블클릭하거나 아래 명령을 쓴다.

    powershell -ExecutionPolicy Bypass -File members/hyeongu/start.ps1

이미 켜져 있으면 새로 켜지 않고 상태만 보여 준다.
#>
param(
    [switch]$NoFunnel, # Slack 없이 쓸 때
    [int]$Port = 8000
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path "$PSScriptRoot/../..").Path
$local = "http://127.0.0.1:$Port/health"

function Show-Ok($text) { Write-Host "[정상] $text" -ForegroundColor Green }
function Show-Warning($text) { Write-Host "[경고] $text" -ForegroundColor Yellow }
function Stop-WithError($text) { Write-Host "[실패] $text" -ForegroundColor Red; exit 1 }

function Test-Health($url, $headers = @{}) {
    try {
        (Invoke-WebRequest $url -Headers $headers -TimeoutSec 5 -UseBasicParsing).StatusCode -eq 200
    } catch { $false }
}

function Read-EnvValue($name) {
    $file = "$PSScriptRoot/.env"
    if (-not (Test-Path $file)) { return $null }
    $line = Get-Content $file -Encoding UTF8 | Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -Last 1
    if ($line) { ($line -split '=', 2)[1].Trim().Trim('"', "'") }
}

function Show-Speech {
    $url = Read-EnvValue 'SPEECH_URL'
    if (-not $url) { return Show-Warning '전사 서버 설정(SPEECH_URL)이 없습니다. 대본만 올릴 수 있습니다.' }

    $headers = @{ Authorization = "Bearer $(Read-EnvValue 'SPEECH_TOKEN')" }
    if (Test-Health "$($url.TrimEnd('/'))/health" $headers) { return Show-Ok '전사 서버' }

    Show-Warning '전사 서버에 연결되지 않습니다. 대본만 올릴 수 있습니다. 전사 서버가 켜져 있는지, 토큰이 같은지 확인하세요.'
}

# 이 PC에서는 공개 주소가 Tailscale 내부 주소로 바뀐다. 밖에서 들어오는 길을 보려고 공개 DNS로 찾는다
function Test-Funnel {
    try {
        $name = (tailscale status --json | Out-String | ConvertFrom-Json).Self.DNSName.TrimEnd('.')
        $dns = curl.exe -s -m 5 -H 'accept: application/dns-json' "https://cloudflare-dns.com/dns-query?name=$name&type=A"
        $ip = ($dns | ConvertFrom-Json).Answer | Where-Object type -eq 1 | Select-Object -First 1 -ExpandProperty data
        if (-not $ip) { return $false }

        $code = curl.exe -s -m 10 -o NUL -w '%{http_code}' --resolve "${name}:443:$ip" "https://$name/health"
        return $code -eq '200'
    } catch { return $false }
}

function Show-Funnel($connected) {
    if ($connected) { return Show-Ok 'Funnel: Slack에서 이 서버로 들어올 수 있습니다.' }

    Show-Warning 'Funnel이 연결되지 않습니다. Slack에서 명령과 버튼을 눌러도 반응이 없습니다.'
    Show-Warning '강의장 네트워크라면 Ctrl+C로 끄고, 휴대폰 핫스팟에 연결한 뒤 다시 켜세요.'
}

if (Test-Health $local) {
    Show-Ok "회의 서버가 이미 켜져 있습니다. 상태만 확인합니다."
    Show-Speech
    if (-not $NoFunnel) { Show-Funnel (Test-Funnel) }
    exit 0
}
if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
    Stop-WithError "$Port 포트를 다른 프로그램이 쓰고 있습니다."
}

$ErrorActionPreference = 'Continue' # docker가 stderr에 쓰는 안내를 오류로 보지 않는다
docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Docker Desktop을 켭니다. 1~2분 걸릴 수 있습니다.'
    docker desktop start
}
$ErrorActionPreference = 'Stop'

docker compose -f "$PSScriptRoot/compose.yaml" up -d --wait
if ($LASTEXITCODE -ne 0) { Stop-WithError 'DB를 켜지 못했습니다. Docker Desktop을 직접 켠 뒤 다시 하세요.' }
Show-Ok 'DB'
Show-Speech

$server = $funnel = $null
$failed = $false
$log = Join-Path $env:TEMP "dispatch-funnel-$PID"

try {
    $run = "run --project members/hyeongu uvicorn hyeongu.server:app --port $Port"
    $server = Start-Process uv -ArgumentList $run -WorkingDirectory $root -NoNewWindow -PassThru
    $null = $server.Handle # 이 줄이 없으면 끝난 뒤 ExitCode가 비어 있다

    while (-not (Test-Health $local)) {
        if ($server.HasExited) { throw '회의 서버가 켜지지 않았습니다. 위의 오류를 확인하세요.' }
        Start-Sleep -Milliseconds 500
    }
    Show-Ok "회의 서버 (포트 $Port)"

    if ($NoFunnel) {
        $server.WaitForExit()
        return
    }

    $connected = $false
    try {
        $funnel = Start-Process tailscale -ArgumentList "funnel $Port" -NoNewWindow -PassThru `
            -RedirectStandardOutput "$log.out" -RedirectStandardError "$log.err"

        # 처음 켜면 연결까지 시간이 걸린다
        for ($i = 0; $i -lt 6 -and -not $connected -and -not $funnel.HasExited; $i++) {
            Start-Sleep -Seconds 3
            $connected = Test-Funnel
        }
        if ($funnel.HasExited) { Get-Content "$log.out", "$log.err" | Write-Host }
    } catch { Show-Warning "Funnel을 켜지 못했습니다. $($_.Exception.Message)" }
    Show-Funnel $connected
    Write-Host '끌 때는 Ctrl+C를 누르세요. 분석이나 등록 중에 끄면 그 회의는 실패로 끝납니다.'

    # 쓰는 동안 네트워크가 바뀌면 알린다
    while (-not $server.WaitForExit(60000)) {
        $now = Test-Funnel
        if ($now -ne $connected) { Show-Funnel $now }
        $connected = $now
    }
} catch {
    Write-Host "[실패] $($_.Exception.Message)" -ForegroundColor Red
    $failed = $true
} finally {
    if ($funnel -and -not $funnel.HasExited) { Stop-Process -Id $funnel.Id }
    Remove-Item "$log.out", "$log.err" -ErrorAction SilentlyContinue
    if ($server -and -not $server.HasExited) {
        Write-Host '회의 서버가 하던 일을 마치고 꺼지기를 기다립니다.'
        $server.WaitForExit()
    }
}

if ($failed) { exit 1 }
