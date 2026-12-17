Option Explicit

Dim fso, shell, scriptDir, psPath, cmd, i, arg

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
psPath = fso.BuildPath(scriptDir, "launch-wolfeden.ps1")

cmd = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & psPath & """"
For i = 0 To WScript.Arguments.Count - 1
    arg = WScript.Arguments(i)
    If InStr(arg, " ") > 0 Or InStr(arg, """") > 0 Then
        arg = """" & Replace(arg, """", "\""") & """"
    End If
    cmd = cmd & " " & arg
Next

shell.Run cmd, 0, False
