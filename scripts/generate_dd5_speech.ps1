param([string]$OutputDirectory = 'data\dungeonbot-dd5-demo')
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
Add-Type -AssemblyName System.Speech
$ddSpeaker = [System.Speech.Synthesis.SpeechSynthesizer]::new()
try {
    $ddSpeaker.SelectVoice('Microsoft Hortense Desktop')
    $ddSpeaker.Rate = -1
    $ddSpeaker.SetOutputToWaveFile((Join-Path $OutputDirectory 'speaker-fr.wav'))
    $ddSpeaker.Speak('Comment fonctionne la concentration dans Donjons et Dragons ?')
    $ddSpeaker.SetOutputToNull()
    $ddSpeaker.SelectVoice('Microsoft Zira Desktop')
    $ddSpeaker.SetOutputToWaveFile((Join-Path $OutputDirectory 'speaker-en.wav'))
    $ddSpeaker.Speak('How much damage does fireball deal?')
    $ddSpeaker.SetOutputToNull()
} finally { $ddSpeaker.Dispose() }
Write-Output 'Two synthetic test voices generated; no human recording.'
