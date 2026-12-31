; Custom NSIS installer/uninstaller hooks for WolfeDen Desktop (wp-kzl.2)
; User state under %USERPROFILE%\.wolfepack and %USERPROFILE%\.claude is
; strictly preserved by default during upgrades, repairs, and uninstalls.

!macro customInstall
  ; Placeholder for future repair/hook-merge verification via bundled setup.
  ; Existing ~/.wolfepack and ~/.claude directories are never clobbered.
  DetailPrint "WolfeDen Desktop installed. Existing ~/.wolfepack user data preserved."
!macroend

!macro customUnInstall
  ; Remove autostart registry entry written by Electron setLoginItemSettings if present.
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "WolfeDen"
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "dev.wolfepack.desktop"
  ; Preserve user data (~/.wolfepack, ~/.claude) by default per RFC Section 4.3 & 5.1.
  DetailPrint "Preserving user data under $PROFILE\.wolfepack and $PROFILE\.claude."
!macroend
