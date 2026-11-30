$batch = "$PSScriptRoot\start_jarvis_services.bat"
# Run the services batch silently
Start-Process -FilePath $batch -WindowStyle Hidden -Wait
# Launch the Companion UI
$ui = "$PSScriptRoot\dist\JARVIS Companion.exe"
Start-Process -FilePath $ui -WindowStyle Normal