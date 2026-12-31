Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir

' Prefer pythonw.exe (100% windowless, zero black console box!)
cmd = "pythonw.exe -X utf8 """ & dir & "\capital_bridge.py"" --with-tunnel"
On Error Resume Next
sh.Run cmd, 0, False
If Err.Number <> 0 Then
  Err.Clear
  sh.Run "python.exe -X utf8 """ & dir & "\capital_bridge.py"" --with-tunnel", 0, False
End If
