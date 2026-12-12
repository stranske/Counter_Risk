Attribute VB_Name = "RunnerLaunch"
Option Explicit

Private Const RUNNER_SHEET_NAME As String = "Runner"
Private Const STATUS_CELL As String = "B7"
Private Const RESULT_CELL As String = "B8"
Private Const SHELL_ERROR_BASE As Long = vbObjectError + 7100
Private Const RUN_FOLDER_FORMAT As String = "yyyy-mm-dd"
Private Const PRE_LAUNCH_STATUS As String = "Launching..."
Private Const POST_LAUNCH_STATUS As String = "Finished"
Private Const COMPLETE_STATUS As String = "Complete"
Private Const DQ_STATUS_CELL As String = "B9"
Private Const SETTINGS_TEMP_FILENAME As String = "counter-risk-runner-settings.json"
Private Const MANIFEST_FILENAME As String = "manifest.json"

Public Enum RunnerMode
    RunnerModeAllPrograms = 0
    RunnerModeExTrend = 1
    RunnerModeTrend = 2
End Enum

Public Type LaunchStatus
    Success As Boolean
    ErrorCode As Long
    Message As String
    Command As String
    ExitCode As Long
End Type

Public Sub RunAll_Click()
    RunModeClick "All"
End Sub

Public Sub RunExTrend_Click()
    RunModeClick "ExTrend"
End Sub

Public Sub RunTrend_Click()
    RunModeClick "Trend"
End Sub

Public Sub DryRunDiscovery_Click()
    On Error GoTo DryRunDiscoveryError

    Dim selectedDate As String
    Dim command As String
    Dim status As LaunchStatus

    selectedDate = ReadSelectedDate()
    WriteStatus PRE_LAUNCH_STATUS
    WriteStatus "Running..."
    command = BuildDryRunDiscoveryArguments(selectedDate)
    status = ExecuteRunnerCommand(ResolveExecutablePath(), command)
    WriteStatus POST_LAUNCH_STATUS
    If Not status.Success Then
        WriteStatus "Error"
        WriteLaunchResult status
        Exit Sub
    End If

    WriteStatus COMPLETE_STATUS
    WriteLaunchResult status
    Exit Sub

DryRunDiscoveryError:
    WriteStatus "Error"
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Public Sub AskAbout_Click()
    On Error GoTo AskAboutError

    Dim selectedDate As String
    Dim runFolder As String
    Dim operatorMessage As String

    selectedDate = ReadSelectedDate()
    runFolder = ResolveExistingOutputDir(ResolveRepoRoot(), selectedDate)
    operatorMessage = "Run Q&A for the latest run folder (" & runFolder & _
                      ") is not available from this workbook. Use counter-risk gui."
    MsgBox operatorMessage
    WriteResult operatorMessage
    Exit Sub

AskAboutError:
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Public Sub OpenOutputFolder_Click()
    On Error GoTo OpenOutputFolderError

    Dim selectedDate As String
    Dim resolvedPath As String
    Dim missingDirectoryMessage As String
    Dim fileSystem As Object
    Dim status As LaunchStatus

    selectedDate = ReadSelectedDate()
    resolvedPath = ResolveExistingOutputDir(ResolveRepoRoot(), selectedDate)
    missingDirectoryMessage = "Directory not found" & " " & resolvedPath
    If Dir$(resolvedPath, vbDirectory) = "" Then
        Set fileSystem = CreateObject("Scripting.FileSystemObject")
        If Not fileSystem.FolderExists(resolvedPath) Then
            MsgBox missingDirectoryMessage
            WriteResult "Error " & missingDirectoryMessage
            Exit Sub
        End If
    End If

    If Not DirectoryExists(resolvedPath) Then
        MsgBox missingDirectoryMessage
        WriteResult "Error " & missingDirectoryMessage
        Exit Sub
    End If

    status = OpenDirectory(resolvedPath)
    WriteLaunchResult status
    Exit Sub

OpenOutputFolderError:
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Public Sub OpenSummary_Click()
    On Error GoTo OpenSummaryError

    Dim selectedDate As String
    Dim summaryPath As String
    Dim missingSummaryMessage As String
    Dim status As LaunchStatus

    selectedDate = ReadSelectedDate()
    summaryPath = ResolveDataQualitySummaryPath(ResolveRepoRoot(), selectedDate)
    missingSummaryMessage = "Summary not found" & " " & summaryPath
    If Not FileExists(summaryPath) Then
        MsgBox missingSummaryMessage
        WriteResult "Error " & missingSummaryMessage
        Exit Sub
    End If

    status = OpenFile(summaryPath)
    WriteLaunchResult status
    Exit Sub

OpenSummaryError:
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Public Sub OpenManifest_Click()
    On Error GoTo OpenManifestError

    Dim selectedDate As String
    Dim manifestPath As String
    Dim missingManifestMessage As String
    Dim status As LaunchStatus

    selectedDate = ReadSelectedDate()
    manifestPath = ResolveManifestPath(ResolveRepoRoot(), selectedDate)
    missingManifestMessage = "Manifest not found" & " " & manifestPath
    If Not FileExists(manifestPath) Then
        MsgBox missingManifestMessage
        WriteResult "Error " & missingManifestMessage
        Exit Sub
    End If

    status = OpenFile(manifestPath)
    WriteLaunchResult status
    Exit Sub

OpenManifestError:
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Public Sub OpenPPTFolder_Click()
    On Error GoTo OpenPPTFolderError

    Dim selectedDate As String
    Dim pptOutputDir As String
    Dim missingDirectoryMessage As String
    Dim status As LaunchStatus

    selectedDate = ReadSelectedDate()
    pptOutputDir = ResolvePPTOutputDir(ResolveRepoRoot(), selectedDate)
    missingDirectoryMessage = "PPT output folder not found" & " " & pptOutputDir
    If Not DirectoryExists(pptOutputDir) Then
        MsgBox missingDirectoryMessage
        WriteResult "Error " & missingDirectoryMessage
        Exit Sub
    End If

    status = OpenDirectory(pptOutputDir)
    WriteLaunchResult status
    Exit Sub

OpenPPTFolderError:
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Public Function BuildRunArguments(ByVal asOfMonth As String, ByVal mode As RunnerMode) As String
    Dim outputDir As String
    Dim parsedDate As Date

    parsedDate = ParseAsOfMonth(asOfMonth)
    outputDir = ResolveOutputDir(ResolveRepoRoot(), asOfMonth)
    BuildRunArguments = BuildCommandArguments(ModeToString(mode), parsedDate, outputDir)
End Function

Public Function BuildCommand( _
    ByVal runMode As String, _
    ByVal selectedDate As String, _
    ByVal outputDir As String _
) As String
    Dim parsedDate As Date
    Dim repoRoot As String
    Dim resolvedOutputDir As String
    Dim command As String
    Dim status As LaunchStatus

    On Error GoTo BuildCommandError

    WriteStatus PRE_LAUNCH_STATUS
    WriteStatus "Running..."

    parsedDate = ParseAsOfMonth(selectedDate)
    parsedDate = CDate(parsedDate)
    repoRoot = ResolveRepoRoot()
    resolvedOutputDir = ResolveOutputDir(repoRoot, selectedDate)
    outputDir = resolvedOutputDir

    command = BuildCommandArguments(runMode, parsedDate, resolvedOutputDir)

    status = ExecuteRunnerCommand(ResolveExecutablePath(), command)
    WriteStatus POST_LAUNCH_STATUS
    If Not status.Success Then
        Err.Raise status.ErrorCode, "RunnerLaunch.BuildCommand", status.Message
    End If

    WriteStatus "Success"
    WriteStatus COMPLETE_STATUS
    BuildCommand = command
    Exit Function

BuildCommandError:
    WriteStatus "Error"
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
    BuildCommand = ""
End Function

Private Function BuildCommandArguments( _
    ByVal runMode As String, _
    ByVal parsedDate As Date, _
    ByVal outputDir As String _
) As String
    Dim settingsPath As String
    settingsPath = ResolveSettingsFilePath()
    WriteSettingsFile settingsPath, BuildSettingsJson()

    BuildCommandArguments = "run --config " & _
                            QuoteArg(ResolveConfigPath(ResolveRunnerMode(runMode))) & _
                            " --as-of-date " & QuoteArg(Format$(parsedDate, "yyyy-mm-dd")) & _
                            " --output-dir " & QuoteArg(outputDir) & _
                            " --settings " & QuoteArg(settingsPath)
End Function

Private Function BuildDryRunDiscoveryArguments(ByVal selectedDate As String) As String
    Dim settingsPath As String
    Dim parsedDate As Date
    Dim strictPolicy As String
    Dim formattingProfile As String

    settingsPath = ResolveSettingsFilePath()
    WriteSettingsFile settingsPath, BuildSettingsJson()
    parsedDate = ParseAsOfMonth(selectedDate)
    strictPolicy = ReadSettingValue("RunnerSetting_StrictPolicy", "warn")
    formattingProfile = ReadSettingValue("RunnerSetting_FormattingProfile", "default")

    ' Match the Tk GUI default dry-run path: all-programs config, settings JSON,
    ' --dry-run-discovery, and the selected month-end.
    BuildDryRunDiscoveryArguments = "run --config " & _
                                    QuoteArg(ResolveConfigPath(RunnerModeAllPrograms)) & _
                                    " --settings " & QuoteArg(settingsPath) & _
                                    " --dry-run-discovery" & _
                                    " --as-of-month " & QuoteArg(Format$(parsedDate, "yyyy-mm-dd")) & _
                                    " --strict-policy " & QuoteArg(strictPolicy) & _
                                    " --formatting-profile " & QuoteArg(formattingProfile)
End Function

Public Function BuildExecutableCommand( _
    ByVal executablePath As String, _
    ByVal asOfMonth As String, _
    ByVal mode As RunnerMode _
) As String
    BuildExecutableCommand = QuoteArg(executablePath) & " " & BuildRunArguments(asOfMonth, mode)
End Function

Public Function ResolveOutputDir(ByVal repoRoot As String, ByVal selectedDate As String) As String
    Dim parsedDate As Date
    Dim configuredOutputRoot As String
    Dim outputRoot As String
    Dim baseName As String
    Dim suffixIndex As Long
    Dim candidate As String

    parsedDate = ParseAsOfMonth(selectedDate)
    configuredOutputRoot = ReadSettingValue("RunnerSetting_OutputRoot", "runs")
    outputRoot = ResolveOutputRootPath(repoRoot, configuredOutputRoot)
    baseName = Format$(parsedDate, RUN_FOLDER_FORMAT)

    For suffixIndex = 0 To 9999
        candidate = outputRoot & "\" & BuildRunFolderName(baseName, suffixIndex)
        If Not DirectoryExists(candidate) Then
            ResolveOutputDir = candidate
            Exit Function
        End If
    Next suffixIndex

    Err.Raise vbObjectError + 7004, "RunnerLaunch.ResolveOutputDir", _
              "Unable to resolve unique output directory for " & baseName
End Function

Public Function ResolveExistingOutputDir(ByVal repoRoot As String, ByVal selectedDate As String) As String
    Dim parsedDate As Date
    Dim configuredOutputRoot As String
    Dim outputRoot As String
    Dim baseName As String
    Dim suffixIndex As Long
    Dim candidate As String
    Dim latestExisting As String

    parsedDate = ParseAsOfMonth(selectedDate)
    configuredOutputRoot = ReadSettingValue("RunnerSetting_OutputRoot", "runs")
    outputRoot = ResolveOutputRootPath(repoRoot, configuredOutputRoot)
    baseName = Format$(parsedDate, RUN_FOLDER_FORMAT)

    For suffixIndex = 0 To 9999
        candidate = outputRoot & "\" & BuildRunFolderName(baseName, suffixIndex)
        If DirectoryExists(candidate) Then
            latestExisting = candidate
        Else
            Exit For
        End If
    Next suffixIndex

    If LenB(latestExisting) > 0 Then
        ResolveExistingOutputDir = latestExisting
    Else
        ResolveExistingOutputDir = outputRoot & "\" & baseName
    End If
End Function

Public Function ResolveDataQualitySummaryPath(ByVal repoRoot As String, ByVal selectedDate As String) As String
    ResolveDataQualitySummaryPath = ResolveExistingOutputDir(repoRoot, selectedDate) & "\DATA_QUALITY_SUMMARY.txt"
End Function

Public Function ResolveManifestPath(ByVal repoRoot As String, ByVal selectedDate As String) As String
    ResolveManifestPath = ResolveExistingOutputDir(repoRoot, selectedDate) & "\" & MANIFEST_FILENAME
End Function

Public Function ResolvePPTOutputDir(ByVal repoRoot As String, ByVal selectedDate As String) As String
    ResolvePPTOutputDir = ResolveExistingOutputDir(repoRoot, selectedDate)
End Function

Private Function BuildRunFolderName(ByVal baseName As String, ByVal suffixIndex As Long) As String
    If suffixIndex = 0 Then
        BuildRunFolderName = baseName
    Else
        BuildRunFolderName = baseName & "_" & CStr(suffixIndex)
    End If
End Function

Private Function ResolveOutputRootPath(ByVal repoRoot As String, ByVal outputRootSetting As String) As String
    Dim normalizedOutputRoot As String
    normalizedOutputRoot = NormalizePathSeparators(outputRootSetting)
    If LenB(normalizedOutputRoot) = 0 Then
        normalizedOutputRoot = "runs"
    End If

    If Left$(normalizedOutputRoot, 2) = "\\" Or IsAbsoluteWindowsPath(normalizedOutputRoot) Then
        ResolveOutputRootPath = normalizedOutputRoot
        Exit Function
    End If

    ResolveOutputRootPath = NormalizePathSeparators(repoRoot) & "\" & normalizedOutputRoot
End Function

Private Function IsAbsoluteWindowsPath(ByVal candidatePath As String) As Boolean
    IsAbsoluteWindowsPath = (Len(candidatePath) >= 2 And Mid$(candidatePath, 2, 1) = ":")
End Function

Public Function ExecuteRunnerCommand(ByVal executablePath As String, ByVal command As String) As LaunchStatus
    Dim status As LaunchStatus
    Dim shellCommand As String
    Dim exitCode As Long

    On Error GoTo ExecuteRunnerCommandError

    If LenB(Trim$(executablePath)) = 0 Then
        executablePath = ResolveExecutablePath()
    End If

    shellCommand = BuildExecutableShellCommand(executablePath, command)
    exitCode = ExecuteShellCommand(shellCommand)
    status = BuildSuccessStatus(shellCommand, exitCode)
    If exitCode <> 0 Then
        status.Success = False
        status.ErrorCode = SHELL_ERROR_BASE + exitCode
        status.Message = "Process exited with code " & CStr(exitCode)
    End If

    ExecuteRunnerCommand = status
    Exit Function

ExecuteRunnerCommandError:
    ExecuteRunnerCommand = BuildErrorStatus(command, Err.Number, Err.Description)
End Function

Private Function ResolveWorkflowConfigFileForRunnerArguments(ByVal mode As RunnerMode) As String
    Dim relativeConfig As String

    Select Case mode
        Case RunnerModeAllPrograms
            relativeConfig = "config\all_programs.yml"
        Case RunnerModeExTrend
            relativeConfig = "config\ex_trend.yml"
        Case RunnerModeTrend
            relativeConfig = "config\trend.yml"
        Case Else
            Err.Raise vbObjectError + 7000, "RunnerLaunch.ResolveWorkflowConfigFileForRunnerArguments", _
                      "Unsupported run mode value: " & CStr(mode)
    End Select

    ResolveWorkflowConfigFileForRunnerArguments = NormalizePathSeparators(ResolveBundleRelativePath(relativeConfig))
End Function

Private Function ResolveBundleRelativePath(ByVal relativePath As String) As String
    Dim bundleRoot As String
    Dim candidatePath As String
    Dim repoRootPath As String

    bundleRoot = Trim$(Environ$("COUNTER_RISK_BUNDLE_ROOT"))
    If LenB(bundleRoot) > 0 Then
        candidatePath = JoinPath(bundleRoot, relativePath)
        If FileExists(candidatePath) Or DirectoryExists(candidatePath) Then
            ResolveBundleRelativePath = candidatePath
            Exit Function
        End If
    End If

    repoRootPath = JoinPath(ResolveRepoRoot(), relativePath)
    ResolveBundleRelativePath = repoRootPath
End Function

Private Function JoinPath(ByVal rootPath As String, ByVal relativePath As String) As String
    Dim normalizedRoot As String
    Dim normalizedRelative As String

    normalizedRoot = NormalizePathSeparators(rootPath)
    normalizedRelative = NormalizePathSeparators(relativePath)

    If LenB(normalizedRoot) = 0 Then
        JoinPath = normalizedRelative
        Exit Function
    End If

    If Right$(normalizedRoot, 1) = "\" Then
        JoinPath = normalizedRoot & normalizedRelative
    Else
        JoinPath = normalizedRoot & "\" & normalizedRelative
    End If
End Function

Private Function ResolveConfigPath(ByVal mode As RunnerMode) As String
    ResolveConfigPath = ResolveWorkflowConfigFileForRunnerArguments(mode)
End Function

Private Function ResolveRunnerMode(ByVal runMode As String) As RunnerMode
    Select Case UCase$(Trim$(runMode))
        Case "ALL"
            ResolveRunnerMode = RunnerModeAllPrograms
        Case "EXTREND", "EX_TREND", "EX TREND"
            ResolveRunnerMode = RunnerModeExTrend
        Case "TREND"
            ResolveRunnerMode = RunnerModeTrend
        Case Else
            Err.Raise vbObjectError + 7002, "RunnerLaunch.ResolveRunnerMode", _
                      "Unsupported run mode value: " & runMode
    End Select
End Function

Private Function ModeToString(ByVal mode As RunnerMode) As String
    Select Case mode
        Case RunnerModeAllPrograms
            ModeToString = "All"
        Case RunnerModeExTrend
            ModeToString = "ExTrend"
        Case RunnerModeTrend
            ModeToString = "Trend"
        Case Else
            Err.Raise vbObjectError + 7003, "RunnerLaunch.ModeToString", _
                      "Unsupported run mode value: " & CStr(mode)
    End Select
End Function

Private Function ParseAsOfMonth(ByVal asOfMonth As String) As Date
    Dim parsedDate As Date
    If Not IsDate(asOfMonth) Then
        Err.Raise vbObjectError + 7001, "RunnerLaunch.ParseAsOfMonth", _
                  "As-of month must be a valid date value."
    End If

    parsedDate = CDate(asOfMonth)
    ParseAsOfMonth = DateSerial(Year(parsedDate), Month(parsedDate) + 1, 0)
End Function

Private Function QuoteArg(ByVal value As String) As String
    QuoteArg = Chr$(34) & value & Chr$(34)
End Function

Private Sub RunModeClick(ByVal runMode As String)
    On Error GoTo RunModeClickError

    Dim selectedDate As String
    Dim outputDir As String
    Dim command As String

    selectedDate = ReadSelectedDate()
    outputDir = ResolveOutputDir(ResolveRepoRoot(), selectedDate)
    command = BuildCommand(runMode, selectedDate, outputDir)
    If LenB(command) = 0 Then
        WriteDataQualityStatusForSelectedDate selectedDate
        Exit Sub
    End If
    WriteResult "Success"
    WriteDataQualityStatusForSelectedDate selectedDate
    Exit Sub

RunModeClickError:
    WriteDataQualityStatusForSelectedDate selectedDate
    WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description
End Sub

Private Function ResolveExecutablePath() As String
    Dim repoRoot As String
    Dim bundledExecutablePath As String

    repoRoot = ResolveRepoRoot()
    bundledExecutablePath = JoinPath(repoRoot, "bin\counter-risk.exe")
    If FileExists(bundledExecutablePath) Then
        ResolveExecutablePath = bundledExecutablePath
        Exit Function
    End If

    ' Development fallback when no bundled executable exists under bin\.
    ResolveExecutablePath = JoinPath(repoRoot, "dist\counter-risk.exe")
End Function

Private Function ResolveRepoRoot() As String
    ResolveRepoRoot = NormalizePathSeparators(ThisWorkbook.Path)
End Function

Private Function BuildExecutableShellCommand(ByVal executablePath As String, ByVal command As String) As String
    BuildExecutableShellCommand = QuoteArg(executablePath) & " " & command
End Function

Private Function ExecuteShellCommand(ByVal shellCommand As String) As Long
    Dim shellObject As Object

    Set shellObject = CreateObject("WScript.Shell")
    ExecuteShellCommand = CLng(shellObject.Run(shellCommand, 0, True))
End Function

Private Function OpenDirectory(ByVal directoryPath As String) As LaunchStatus
    Dim status As LaunchStatus
    Dim shellObject As Object
    Dim openCommand As String

    On Error GoTo OpenDirectoryError
    Set shellObject = CreateObject("WScript.Shell")
    openCommand = BuildOpenFolderCommand(directoryPath)
    shellObject.Run openCommand, 1, False
    status = BuildSuccessStatus(openCommand, 0)
    OpenDirectory = status
    Exit Function

OpenDirectoryError:
    OpenDirectory = BuildErrorStatus(directoryPath, Err.Number, Err.Description)
End Function

Private Function OpenFile(ByVal filePath As String) As LaunchStatus
    Dim status As LaunchStatus
    Dim shellObject As Object
    Dim openCommand As String

    On Error GoTo OpenFileError
    Set shellObject = CreateObject("WScript.Shell")
    openCommand = BuildOpenFileCommand(filePath)
    shellObject.Run openCommand, 1, False
    status = BuildSuccessStatus(openCommand, 0)
    OpenFile = status
    Exit Function

OpenFileError:
    OpenFile = BuildErrorStatus(filePath, Err.Number, Err.Description)
End Function

Private Function BuildOpenFolderCommand(ByVal directoryPath As String) As String
    Dim platformName As String
    platformName = Application.OperatingSystem

    If InStr(1, platformName, "Windows", vbTextCompare) > 0 Then
        BuildOpenFolderCommand = "cmd /c start " & Chr$(34) & Chr$(34) & " " & QuoteArg(directoryPath)
        Exit Function
    End If
    If InStr(1, platformName, "Mac", vbTextCompare) > 0 Then
        BuildOpenFolderCommand = "open " & QuoteArg(directoryPath)
        Exit Function
    End If

    BuildOpenFolderCommand = "xdg-open " & QuoteArg(directoryPath)
End Function

Private Function BuildOpenFileCommand(ByVal filePath As String) As String
    Dim platformName As String
    platformName = Application.OperatingSystem

    If InStr(1, platformName, "Windows", vbTextCompare) > 0 Then
        BuildOpenFileCommand = "cmd /c start " & Chr$(34) & Chr$(34) & " " & QuoteArg(filePath)
        Exit Function
    End If
    If InStr(1, platformName, "Mac", vbTextCompare) > 0 Then
        BuildOpenFileCommand = "open " & QuoteArg(filePath)
        Exit Function
    End If

    BuildOpenFileCommand = "xdg-open " & QuoteArg(filePath)
End Function

Private Function DirectoryExists(ByVal directoryPath As String) As Boolean
    DirectoryExists = LenB(Dir$(directoryPath, vbDirectory)) <> 0
End Function

Private Function FileExists(ByVal filePath As String) As Boolean
    FileExists = LenB(Dir$(filePath, vbNormal)) <> 0
End Function

Private Function BuildSuccessStatus(ByVal command As String, ByVal exitCode As Long) As LaunchStatus
    Dim status As LaunchStatus

    status.Success = True
    status.ErrorCode = 0
    status.Message = "Success"
    status.Command = command
    status.ExitCode = exitCode
    BuildSuccessStatus = status
End Function

Private Function BuildErrorStatus( _
    ByVal command As String, _
    ByVal errorCode As Long, _
    ByVal errorMessage As String _
) As LaunchStatus
    Dim status As LaunchStatus

    status.Success = False
    status.ErrorCode = errorCode
    status.Message = errorMessage
    status.Command = command
    status.ExitCode = -1
    BuildErrorStatus = status
End Function

Private Sub WriteDataQualityStatusForSelectedDate(ByVal selectedDate As String)
    Dim runFolder As String
    runFolder = ResolveExistingOutputDir(ResolveRepoRoot(), selectedDate)
    WriteDataQualityStatus runFolder
End Sub

Private Sub WriteDataQualityStatus(ByVal outputDir As String)
    Dim summaryPath As String
    Dim statusColor As String
    summaryPath = outputDir & "\DATA_QUALITY_SUMMARY.txt"
    If Not FileExists(summaryPath) Then
        Exit Sub
    End If
    statusColor = ReadOverallStatusColor(summaryPath)
    WriteDataQualityStatusCell statusColor
End Sub

Public Function ReadOverallStatusColor(ByVal summaryPath As String) As String
    Dim fileNumber As Integer
    Dim lineText As String
    Dim upperLine As String

    ReadOverallStatusColor = ""
    If Not FileExists(summaryPath) Then
        Exit Function
    End If

    fileNumber = FreeFile
    Open summaryPath For Input As #fileNumber
    Do While Not EOF(fileNumber)
        Line Input #fileNumber, lineText
        upperLine = UCase$(lineText)
        If InStr(1, upperLine, "(GREEN)", vbBinaryCompare) > 0 Then
            ReadOverallStatusColor = "GREEN"
            Close #fileNumber
            Exit Function
        End If
        If InStr(1, upperLine, "(RED)", vbBinaryCompare) > 0 Then
            ReadOverallStatusColor = "RED"
            Close #fileNumber
            Exit Function
        End If
        If InStr(1, upperLine, "(YELLOW)", vbBinaryCompare) > 0 Then
            ReadOverallStatusColor = "YELLOW"
            Close #fileNumber
            Exit Function
        End If
    Loop
    Close #fileNumber
End Function

Private Sub WriteDataQualityStatusCell(ByVal statusColor As String)
    Dim cell As Range
    Set cell = ThisWorkbook.Worksheets(RUNNER_SHEET_NAME).Range(DQ_STATUS_CELL)

    Select Case UCase$(Trim$(statusColor))
        Case "GREEN"
            cell.Value = "GREEN - Safe to send"
            cell.Interior.Color = RGB(0, 176, 80)
        Case "YELLOW"
            cell.Value = "YELLOW - Review warnings"
            cell.Interior.Color = RGB(255, 192, 0)
        Case "RED"
            cell.Value = "RED - Do not send"
            cell.Interior.Color = RGB(255, 0, 0)
        Case Else
            cell.Value = ""
            cell.Interior.ColorIndex = xlNone
    End Select
End Sub

Private Function ResolveSettingsFilePath() As String
    Dim tempRoot As String
    tempRoot = NormalizePathSeparators(Environ$("TEMP"))
    If LenB(tempRoot) = 0 Then
        tempRoot = NormalizePathSeparators(ResolveRepoRoot())
    End If
    ResolveSettingsFilePath = tempRoot & "\" & SETTINGS_TEMP_FILENAME
End Function

Private Sub WriteSettingsFile(ByVal filePath As String, ByVal payload As String)
    Dim fileNumber As Integer
    Dim normalizedPath As String
    normalizedPath = NormalizePathSeparators(filePath)

    On Error GoTo WriteSettingsFileError
    fileNumber = FreeFile
    Open normalizedPath For Output As #fileNumber
    Print #fileNumber, payload
    Close #fileNumber
    Exit Sub

WriteSettingsFileError:
    If fileNumber > 0 Then
        Close #fileNumber
    End If
    Err.Raise Err.Number, "RunnerLaunch.WriteSettingsFile", Err.Description
End Sub

Private Function BuildSettingsJson() As String
    BuildSettingsJson = "{" & _
                        Chr$(34) & "input_root" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerSetting_InputRoot", "inputs")) & Chr$(34) & "," & _
                        Chr$(34) & "discovery_mode" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerSetting_DiscoveryMode", "discover")) & Chr$(34) & "," & _
                        Chr$(34) & "strict_policy" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerSetting_StrictPolicy", "warn")) & Chr$(34) & "," & _
                        Chr$(34) & "formatting_profile" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerSetting_FormattingProfile", "default")) & Chr$(34) & "," & _
                        Chr$(34) & "output_root" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerSetting_OutputRoot", "runs")) & Chr$(34) & "," & _
                        Chr$(34) & "path_mosers_all_programs_xlsx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_MosersAllPrograms", "")) & Chr$(34) & "," & _
                        Chr$(34) & "path_mosers_ex_trend_xlsx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_MosersExTrend", "")) & Chr$(34) & "," & _
                        Chr$(34) & "path_mosers_trend_xlsx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_MosersTrend", "")) & Chr$(34) & "," & _
                        Chr$(34) & "path_hist_all_programs_3yr_xlsx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_HistAllPrograms3yr", "")) & Chr$(34) & "," & _
                        Chr$(34) & "path_hist_ex_llc_3yr_xlsx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_HistExLlc3yr", "")) & Chr$(34) & "," & _
                        Chr$(34) & "path_hist_llc_3yr_xlsx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_HistLlc3yr", "")) & Chr$(34) & "," & _
                        Chr$(34) & "path_monthly_pptx" & Chr$(34) & ":" & Chr$(34) & JsonEscape(ReadSettingValue("RunnerConfig_MonthlyPptx", "")) & Chr$(34) & _
                        "}"
End Function

Private Function ReadSettingValue(ByVal settingName As String, ByVal fallbackValue As String) As String
    On Error GoTo ReadSettingValueFallback
    ReadSettingValue = CStr(ThisWorkbook.Names(settingName).RefersToRange.Value)
    If LenB(Trim$(ReadSettingValue)) = 0 Then
        ReadSettingValue = fallbackValue
    End If
    Exit Function

ReadSettingValueFallback:
    ReadSettingValue = fallbackValue
End Function

Private Function JsonEscape(ByVal rawValue As String) As String
    JsonEscape = Replace(rawValue, "\", "\\")
    JsonEscape = Replace(JsonEscape, Chr$(34), "\" & Chr$(34))
End Function

Private Function NormalizePathSeparators(ByVal rawPath As String) As String
    Dim normalizedPath As String

    normalizedPath = Trim$(rawPath)
    normalizedPath = Replace(normalizedPath, "/", "\")
    Do While Len(normalizedPath) > 3 And Right$(normalizedPath, 1) = "\"
        normalizedPath = Left$(normalizedPath, Len(normalizedPath) - 1)
    Loop
    NormalizePathSeparators = normalizedPath
End Function

Private Sub WriteStatus(ByVal statusText As String)
    ThisWorkbook.Worksheets(RUNNER_SHEET_NAME).Range(STATUS_CELL).Value = statusText
End Sub

Private Sub WriteResult(ByVal resultText As String)
    ThisWorkbook.Worksheets(RUNNER_SHEET_NAME).Range(RESULT_CELL).Value = resultText
End Sub

Private Sub WriteLaunchResult(ByRef status As LaunchStatus)
    If status.Success Then
        WriteResult "Success"
        Exit Sub
    End If

    WriteResult "Error " & CStr(status.ErrorCode) & ": " & status.Message
End Sub

Private Function ReadSelectedDate() As String
    ReadSelectedDate = CStr(ThisWorkbook.Worksheets(RUNNER_SHEET_NAME).Range("B3").Value)
End Function
