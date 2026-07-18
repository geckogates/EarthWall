' Launches the EarthWall GUI with no console window at all (not even a flash).
' Usage: double-click run_gui.vbs
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = scriptDir & "\venv\Scripts\pythonw.exe"

Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = scriptDir
shell.Run """" & pythonw & """ -m earthwall.gui", 0, False
