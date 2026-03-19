 = Start-Process python -ArgumentList 'main.py' -WorkingDirectory 'C:\projetos\IA_WPP_SDR' -NoNewWindow -PassThru -RedirectStandardOutput 'main-run.log' -RedirectStandardError 'main-run.err'
Start-Sleep -Seconds 15
Stop-Process -Id .Id -Force
.WaitForExit()
Get-Content 'main-run.log'
Get-Content 'main-run.err'
