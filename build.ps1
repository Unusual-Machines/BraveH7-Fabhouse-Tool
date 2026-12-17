# Builds dist\BraveH7FabhouseTesting-<version>\ from VERSION in app.py.
# That folder holds your config.json and its tokens: for this PC only. To release it,
# run scripts\publish_release.py, which ships a config.json with every token blank.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$Name = 'BraveH7FabhouseTesting'
if (-not (Test-Path 'config.json')) { throw 'config.json is missing: run the app once, then set site and logs_token.' }
$Version = [regex]::Match((Get-Content app.py -Raw), '(?m)^VERSION = "([\d.]+)"').Groups[1].Value
if (-not $Version) { throw 'VERSION not found in app.py' }
$Folder = "$Name-$Version"
$Out = Join-Path $PSScriptRoot "dist\$Folder"
if (Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith("$Out\") }) { throw "$Name is running from dist. Close it first." }
if (Test-Path "$Out\logs") { throw "$Out\logs holds test results. Move it somewhere safe first." }

$NuitkaArgs = @('-m', 'nuitka', '--msvc=latest', '--assume-yes-for-downloads', '--standalone',
    '--windows-console-mode=disable', '--enable-plugin=pyside6',
    '--windows-icon-from-ico=resources/RRLogo.ico', '--output-dir=dist', "--output-filename=$Name.exe",
    '--include-data-dir=firmware=firmware', '--include-data-dir=resources=resources',
    # Nuitka skips .exe and .dll in data folders, so name them.
    '--include-data-files=dependencies/dfu-util/dfu-util.exe=dependencies/dfu-util/dfu-util.exe',
    '--include-data-files=dependencies/dfu-util/libusb-1.0.dll=dependencies/dfu-util/libusb-1.0.dll',
    'app.py')
$ErrorActionPreference = 'Continue'  # PowerShell 5.1 treats any stderr line as an error under Stop
& python @NuitkaArgs
if ($LASTEXITCODE -ne 0) { throw "Nuitka failed with exit code $LASTEXITCODE" }
$ErrorActionPreference = 'Stop'
if (Test-Path $Out) { Remove-Item -Recurse -Force $Out }
Rename-Item 'dist\app.dist' $Folder
Copy-Item 'config.json' $Out
# The updater swaps only a folder that carries this mark, and checks the version in it.
Set-Content -Path "$Out\$Name.install" -Value $Version -Encoding ascii
Write-Host "Done: $Out"
