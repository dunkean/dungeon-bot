param(
    [string]$Distribution = 'Ubuntu-22.04',
    [string]$ProjectPath = (Split-Path $PSScriptRoot -Parent),
    [string]$LlmUrl = 'http://127.0.0.1:11434/v1',
    [string]$LlmModel = 'qwen3:4b',
    [switch]$Install,
    [switch]$Demo
)
$ErrorActionPreference = 'Stop'
$hostScript = if ($Install) { 'scripts/install_local_host.sh' } else { 'scripts/start_local_host.sh' }
if ($Install) {
    & wsl.exe -d $Distribution --cd $ProjectPath -- bash $hostScript
    if ($LASTEXITCODE -ne 0) { throw 'Installation interrompue. Consultez le message ci-dessus.' }
} else {
    $hostArgs = @('--no-browser', '--llm-url', $LlmUrl, '--llm-model', $LlmModel)
    if ($Demo) { $hostArgs += '--demo' }
    $hostBrowserJob = Start-Job -ScriptBlock {
        for ($hostAttempt = 0; $hostAttempt -lt 60; $hostAttempt++) {
            try {
                $hostResponse = Invoke-WebRequest 'http://127.0.0.1:8095/' -UseBasicParsing -TimeoutSec 2
                if ($hostResponse.StatusCode -eq 200) {
                    Start-Process 'http://127.0.0.1:8095'
                    break
                }
            } catch { }
            Start-Sleep -Milliseconds 500
        }
    }
    try {
        & wsl.exe -d $Distribution --cd $ProjectPath -- bash $hostScript @hostArgs
        if ($LASTEXITCODE -ne 0) { throw 'DungeonBot Hôte a quitté avec une erreur.' }
    } finally {
        Stop-Job $hostBrowserJob -ErrorAction SilentlyContinue
        Remove-Job $hostBrowserJob -Force -ErrorAction SilentlyContinue
    }
}
