Option Explicit
Const CurrentUser = &H80000001
Const Packages = "Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
Dim shell, files, registry, keys, folder, runtime, browser, server, candidate, engine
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

If runtime = "" Or Not files.FileExists(files.BuildPath(folder, "desktop\GearBotWindow.exe")) Then
    MsgBox "GearBot requires Node.js 24 and the desktop folder from the software package.", vbExclamation, "GearBot"
    WScript.Quit 1
End If
engine = PackagedFile("OpenAI.Codex_", "app\resources\codex.exe")
If engine = "" Then engine = OnPath("codex.exe")
If engine <> "" Then shell.Environment("Process")("GEARBOT_CODEX_EXE") = engine
server = files.BuildPath(folder, "src\server.mjs")
shell.Run Quote(runtime) & " " & Quote(server) & " --desktop " & Quote(browser), 0, False
