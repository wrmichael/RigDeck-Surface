@echo off
echo RigDeck Surface - write the live ISO to a USB stick (8GB+, stick will be ERASED)
echo.
echo This helper does NOT write anything. Use one of these:
echo   1. balenaEtcher: https://etcher.balena.io  - Flash from file, pick rigdeck-surface.iso, pick USB stick, Flash
echo   2. Rufus: https://rufus.ie - select rigdeck-surface.iso, START, choose "DD Image mode" if asked
echo.
echo Then on the Surface Pro 2: shut down, insert stick, hold Volume Down, press Power.
echo If Windows boots instead: Volume Up + Power for UEFI, Secure Boot = Disabled, USB first.
echo The internal drive is not modified - this is a live system with no installer.
echo.
pause
