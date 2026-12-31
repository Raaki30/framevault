Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)

exePath = scriptDir & "\dist\FrameVault\FrameVault.exe"
venvPythonw = scriptDir & "\.venv\Scripts\pythonw.exe"
launchScript = scriptDir & "\desktop\launch_windows.py"

If fso.FileExists(exePath) Then
    WshShell.Run """" & exePath & """", 0, False
ElseIf fso.FileExists(venvPythonw) Then
    WshShell.Run """" & venvPythonw & """ """ & launchScript & """", 0, False
Else
    WshShell.Run "pythonw.exe """ & launchScript & """", 0, False
End If
