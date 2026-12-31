Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir

localApp = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%")
progFiles = sh.ExpandEnvironmentStrings("%ProgramFiles%")

candidates = Array( _
  localApp & "\Programs\Python\Python312\pythonw.exe", _
  localApp & "\Programs\Python\Python313\pythonw.exe", _
  localApp & "\Programs\Python\Python311\pythonw.exe", _
  localApp & "\Programs\Python\Python310\pythonw.exe", _
  progFiles & "\Python312\pythonw.exe", _
  progFiles & "\Python313\pythonw.exe", _
  progFiles & "\Python311\pythonw.exe", _
  localApp & "\Programs\Python\Python312\python.exe" _
)

pyExe = ""
For Each p In candidates
  If fso.FileExists(p) Then
    pyExe = """" & p & """"
    Exit For
  End If
Next

If pyExe = "" Then
  pyExe = "pythonw.exe"
End If

cmd = pyExe & " -X utf8 """ & dir & "\capital_bridge.py"" --with-tunnel"
On Error Resume Next
sh.Run cmd, 0, False
If Err.Number <> 0 Then
  Err.Clear
  sh.Run "python.exe -X utf8 """ & dir & "\capital_bridge.py"" --with-tunnel", 0, False
End If
