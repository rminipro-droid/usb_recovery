$ErrorActionPreference = 'Stop'
py -m pip install --upgrade pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name RecuperadorUSB recovery_app.py
Write-Host "Executável criado em dist\RecuperadorUSB.exe"
