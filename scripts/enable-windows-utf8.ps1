# enable-windows-utf8.ps1
#
# Make Python on this Windows machine default to UTF-8.
#
#   powershell -ExecutionPolicy Bypass -File scripts\enable-windows-utf8.ps1
#       -> sets user env PYTHONUTF8=1 / PYTHONIOENCODING=utf-8 (no admin, safest)
#
#   powershell -ExecutionPolicy Bypass -File scripts\enable-windows-utf8.ps1 -SystemWide
#       -> sets system ANSI/OEM code page to 65001 (admin + reboot; same as
#          "Beta: Use Unicode UTF-8 for worldwide language support"; legacy
#          Win32 apps may show mojibake)

param([switch]$SystemWide)

if ($SystemWide) {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\Nls\CodePage'
    Set-ItemProperty -Path $key -Name ACP -Value '65001'
    Set-ItemProperty -Path $key -Name OEMCP -Value '65001'
    Write-Host 'ACP/OEMCP -> 65001. Reboot Windows to apply.'
} else {
    [Environment]::SetEnvironmentVariable('PYTHONUTF8', '1', 'User')
    [Environment]::SetEnvironmentVariable('PYTHONIOENCODING', 'utf-8', 'User')
    Write-Host 'Set user env PYTHONUTF8=1 and PYTHONIOENCODING=utf-8. New terminals will pick it up.'
}
