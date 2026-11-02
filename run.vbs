' EchoBridge launcher - starts the GUI with NO console window.
'
' Double-click this instead of run.bat. WSH runs pythonw.exe with window
' style 0 (hidden), so no black cmd box ever appears.
'
' run.bat      -> quick launch, a cmd window flashes for a split second
' run-debug.bat-> keeps the console open so you can read log output
Option Explicit

Dim ws, fso, here, pyw
Set ws = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

here = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = here & "\.venv\Scripts\pythonw.exe"

If Not fso.FileExists(pyw) Then
    MsgBox "pythonw.exe not found:" & vbCrLf & pyw & vbCrLf & vbCrLf & _
           "Create the virtualenv first (see README).", 16, "EchoBridge"
    WScript.Quit 1
End If

ws.CurrentDirectory = here
' Child process inherits this, same as "set PYTHONPATH=...\src" in run.bat
ws.Environment("PROCESS")("PYTHONPATH") = here & "\src"
ws.Run """" & pyw & """ -m echobridge run", 0, False
