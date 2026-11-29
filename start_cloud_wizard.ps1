[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$proj = 'C:\Users\NOAH\.gemini\antigravity\scratch\tg-video-finder'
Set-Location $proj

function Test-ServerAlive {
    try {
        $out = & curl.exe -s --noproxy '*' --max-time 2 'http://127.0.0.1:8765/health'
        return ($out -match '"status":"ok"')
    } catch { return $false }
}

if (-not (Test-ServerAlive)) {
    Write-Host "正在后台静默启动 TG 搜视频服务（关闭本窗口也不会中断网页）..." -ForegroundColor Cyan
    $logOut = Join-Path $proj 'data\server_out.log'
    $logErr = Join-Path $proj 'data\server_err.log'
    Start-Process -FilePath (Join-Path $proj '.venv\Scripts\python.exe') `
        -ArgumentList 'run.py','--setup' `
        -WorkingDirectory $proj `
        -WindowStyle Hidden `
        -RedirectStandardOutput $logOut `
        -RedirectStandardError $logErr

    for ($i = 0; $i -lt 25; $i++) {
        Start-Sleep -Milliseconds 400
        if (Test-ServerAlive) { break }
    }
}

if (Test-ServerAlive) {
    Write-Host "✅ 服务已就绪！正在打开浏览器可视化向导页：http://127.0.0.1:8765/setup" -ForegroundColor Green
    Start-Process 'http://127.0.0.1:8765/setup'
    Start-Sleep -Seconds 2
} else {
    Write-Host "❌ 启动失败，请查看 data\server_err.log" -ForegroundColor Red
    Read-Host "按回车键关闭"
}