Option Explicit
Const CurrentUser = &H80000001
Const Packages = "Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
Dim shell, files, registry, keys, folder, runtime, browser, server, candidate, engine, dataDir, windowExe, existingPid, waitStep
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
Set registry = GetObject("winmgmts:\\.\root\default:StdRegProv")
registry.EnumKey CurrentUser, Packages, keys
folder = files.GetParentFolderName(WScript.ScriptFullName)

Function PackagedFile(prefix, relativePath)
    Dim key, root, item
    PackagedFile = ""
    If Not IsArray(keys) Then Exit Function
    For Each key In keys
        If StrComp(Left(key, Len(prefix)), prefix, vbTextCompare) = 0 Then
            registry.GetStringValue CurrentUser, Packages & "\" & key, "PackageRootFolder", root
            If Not IsNull(root) Then
                item = files.BuildPath(root, relativePath)
                If files.FileExists(item) Then
                    PackagedFile = item
                    Exit Function
                End If
            End If
        End If
    Next
End Function

Function OnPath(fileName)
    Dim directory, item
    OnPath = ""
    For Each directory In Split(shell.ExpandEnvironmentStrings("%PATH%"), ";")
        If Len(directory) > 3 Then
            item = files.BuildPath(Replace(directory, """", ""), fileName)
            If files.FileExists(item) Then
                OnPath = item
                Exit Function
            End If
        End If
    Next
End Function

Function Quote(value)
    Quote = """" & value & """"
End Function

Function NormalizePath(value)
    NormalizePath = LCase(Replace(CStr(value), "/", "\"))
End Function

Function FindRunningWindowPid(exePathTarget)
    Dim wmi, items, item, target, exePath, cmdLine
    FindRunningWindowPid = 0
    target = NormalizePath(exePathTarget)
    On Error Resume Next
    Set wmi = GetObject("winmgmts:\\.\root\cimv2")
    Set items = wmi.ExecQuery("SELECT ProcessId, ExecutablePath, CommandLine FROM Win32_Process WHERE Name = 'GearBotWindow.exe'")
    If Err.Number = 0 Then
        For Each item In items
            exePath = ""
            cmdLine = ""
            If Not IsNull(item.ExecutablePath) Then exePath = NormalizePath(item.ExecutablePath)
            If Not IsNull(item.CommandLine) Then cmdLine = NormalizePath(item.CommandLine)
            If (exePath = target Or InStr(cmdLine, target) > 0) And InStr(cmdLine, "--focus") = 0 Then
                FindRunningWindowPid = item.ProcessId
                Exit For
            End If
        Next
    End If
    On Error GoTo 0
End Function

Function HasStartingServer(serverScript)
    Dim wmi, items, item, target, cmdLine
    HasStartingServer = False
    target = NormalizePath(serverScript)
    On Error Resume Next
    Set wmi = GetObject("winmgmts:\\.\root\cimv2")
    Set items = wmi.ExecQuery("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name = 'node.exe'")
    If Err.Number = 0 Then
        For Each item In items
            If Not IsNull(item.CommandLine) Then
                cmdLine = NormalizePath(item.CommandLine)
                If InStr(cmdLine, target) > 0 And InStr(cmdLine, "--desktop") > 0 Then
                    HasStartingServer = True
                    Exit For
                End If
            End If
        Next
    End If
    On Error GoTo 0
End Function

windowExe = files.BuildPath(folder, "desktop\GearBotWindow.exe")
server = files.BuildPath(folder, "src\server.mjs")

existingPid = FindRunningWindowPid(windowExe)
If existingPid > 0 Then
    shell.Run Quote(windowExe) & " --focus " & existingPid, 0, True
    WScript.Quit 0
End If
If HasStartingServer(server) Then
    For waitStep = 1 To 15
        WScript.Sleep 200
        existingPid = FindRunningWindowPid(windowExe)
        If existingPid > 0 Then
            shell.Run Quote(windowExe) & " --focus " & existingPid, 0, True
            WScript.Quit 0
        End If
    Next
End If

runtime = OnPath("node.exe")
If runtime <> "" Then
    If shell.Run(Quote(runtime) & " -e " & Quote("process.exit(Number(process.versions.node.split('.')[0])>=24?0:1)"), 0, True) <> 0 Then runtime = ""
End If
If runtime = "" Then runtime = PackagedFile("OpenAI.CodexPrimaryRuntime", "dependencies\node\bin\node.exe")
browser = ""
For Each candidate In Array( _
    "%ProgramFiles%\Google\Chrome\Application\chrome.exe", _
    "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe", _
    "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")
    candidate = shell.ExpandEnvironmentStrings(candidate)
    If files.FileExists(candidate) Then
        browser = candidate
        Exit For
    End If
Next

If runtime = "" Or Not files.FileExists(windowExe) Then
    MsgBox "GearBot requires Node.js 24 and the desktop folder from the software package.", vbExclamation, "GearBot"
    WScript.Quit 1
End If
engine = PackagedFile("OpenAI.Codex_", "app\resources\codex.exe")
If engine = "" Then engine = OnPath("codex.exe")
If engine <> "" Then shell.Environment("Process")("GEARBOT_CODEX_EXE") = engine
If shell.Environment("Process")("GEARBOT_DATA_DIR") = "" Then
    dataDir = files.BuildPath(files.GetParentFolderName(folder), "gearbot-data")
    If files.FolderExists(dataDir) Then
        shell.Environment("Process")("GEARBOT_DATA_DIR") = dataDir
    End If
End If
shell.Run Quote(runtime) & " " & Quote(server) & " --desktop " & Quote(browser), 0, False
