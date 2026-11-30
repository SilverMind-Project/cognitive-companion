<#
.SYNOPSIS
  The Windows half of scripts/ccwin: builds and tests the companion Android shell on the
  shared Windows build PC, as its non-admin build account, over SSH.

.DESCRIPTION
  Deployed to <Root>\bin by `scripts/ccwin install-remote`; never run by hand from a
  desktop session. Every command is one SSH session, and Windows OpenSSH kills every
  process a session started when it ends (the session's job object). So nothing here
  outlives the call: Gradle runs without a daemon, an emulator is started and killed
  inside the command that needs it, and the adb server (with its device connections)
  is restarted per call, which is why device commands reconnect the recorded devices.

  Shared protocol with the other projects that use this PC (their runners use the same
  root, given as -Root by scripts/ccwin from its local settings):
    <Root>\locks\in_use.flag    The owner is using the PC: refuse to start anything.
    <Root>\locks\runner.lock    One job at a time. Held open (not merely present) for
                                 the whole job, so a killed session releases it.
    <Root>\runs\<run-id>\       Everything a job produced; `ccwin fetch` copies it back.

  Output is plain text on stdout, errors on stderr, and the exit code is the contract:
    0 ok, 1 the job failed (build or test failure), 64 usage, 70 harness error,
    73 the PC is marked in use, 74 another job holds the runner lock,
    76 an interactive desktop session is active (power-off refused without -Force).
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('doctor', 'status', 'sync', 'gradle', 'test-instrumented', 'adb', 'avd-setup', 'wear-build', 'shutdown', 'sleep')]
    [string]$Command,
    [Parameter(Mandatory = $true)]
    [string]$Root,
    [string]$RunId = '',
    [string]$Workspace = 'nanai',
    [string]$Repo = 'cognitive-companion',
    [string]$Commit = '',
    [string]$Tasks = '',
    # wear-build: comma-separated Wear OS projects of the continuous-tracking repository.
    [string]$Projects = '',
    [ValidateSet('', 'tablet', 'tv')]
    [string]$Avd = '',
    [string]$Device = '',
    [string]$TabletAvd = '',
    [string]$TvAvd = '',
    [int]$WaitSeconds = 0,
    [int]$BootTimeoutSeconds = 420,
    [switch]$ReadSecrets,
    [switch]$Force,
    [int]$DelaySeconds = 3,
    # adb arguments, NUL-separated then base64: passed as one value so that an adb
    # flag such as -s is never taken for one of this script's parameters.
    [string]$ArgsBase64 = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RootDir = $Root.TrimEnd('\')
$LockDir = Join-Path $RootDir 'locks'
$InUseFlag = Join-Path $LockDir 'in_use.flag'
$RunnerLock = Join-Path $LockDir 'runner.lock'
$RunsRoot = Join-Path $RootDir 'runs'
$StagingDir = Join-Path $RootDir "staging\$Workspace"
$RepoDir = Join-Path $RootDir "repos\$Workspace\$Repo"
$AndroidDir = Join-Path $RepoDir 'frontend\android'
$DevicesFile = Join-Path $RootDir '.android\ccwin-devices.txt'
$LatestFile = Join-Path $RunsRoot 'ccwin-latest.txt'
$DeskHelperStatus = 'http://127.0.0.1:17420/status'
$EmulatorPort = 5584
$EmulatorSerial = "emulator-$EmulatorPort"
$AvdNames = @{ tablet = $TabletAvd; tv = $TvAvd }

# What `wear-build` assembles in each continuous-tracking Wear OS project, and the
# outputs it keeps. Fixed here (not passed in) so the PC only ever runs these tasks.
$WearTasks = @{
    'wear-companion' = ':app:lintBleOnlyDebug :app:lintDualModeDebug :app:assembleBleOnlyDebug :app:assembleDualModeDebug'
    'wear-uwb-probe' = ':app:assembleDebug'
}
$CompanionOutputs = @{
    'app\build\reports'             = 'reports\app'
    'app\build\test-results'        = 'test-results\app'
    'app\build\outputs\apk'         = 'apk'
    'app\build\outputs\androidTest-results' = 'androidTest-results'
    'app\build\intermediates\lint_intermediate_text_report' = 'lint-text'
    'companion-core\build\reports'      = 'reports\companion-core'
    'companion-core\build\test-results' = 'test-results\companion-core'
}
$WearOutputs = @{
    'app\build\reports'     = 'reports\app'
    'app\build\outputs\apk' = 'apk'
    'core\build\reports'    = 'reports\core'
}

$ExitJobFailed = 1
$ExitUsage = 64
$ExitHarness = 70
$ExitInUse = 73
$ExitLocked = 74
$ExitInteractive = 76

function Write-Err([string]$Message) { [Console]::Error.WriteLine($Message) }
function Write-Out([string]$Message) { [Console]::Out.WriteLine($Message) }

function Fail([int]$Code, [string]$Message) {
    Write-Err "ERROR: $Message"
    exit $Code
}

# -NoProfile skips the build account's profile, so the toolchain comes from machine scope: the
# Windows guide sets it there for every account. Reading it here (not hardcoding paths)
# means a moved SDK or JDK needs no change to this script.
function Initialize-Toolchain {
    foreach ($name in 'JAVA_HOME', 'ANDROID_HOME', 'ANDROID_AVD_HOME', 'GRADLE_USER_HOME') {
        $value = [Environment]::GetEnvironmentVariable($name, 'Machine')
        if (-not $value) { Fail $ExitHarness "machine environment variable $name is not set (see the Windows setup guide, Part 6)" }
        Set-Item -Path "env:$name" -Value $value
    }
    $env:ANDROID_SDK_ROOT = $env:ANDROID_HOME
    $env:ANDROID_USER_HOME = Join-Path $RootDir '.android'
    $env:TEMP = Join-Path $RootDir '.temp'
    $env:TMP = $env:TEMP
    $env:GIT_LFS_SKIP_SMUDGE = '1'
    $env:Path = @(
        (Join-Path $env:JAVA_HOME 'bin'),
        (Join-Path $env:ANDROID_HOME 'platform-tools'),
        (Join-Path $env:ANDROID_HOME 'emulator'),
        (Join-Path $env:ANDROID_HOME 'cmdline-tools\latest\bin'),
        [Environment]::GetEnvironmentVariable('Path', 'Machine')
    ) -join ';'
}

# Runs a native tool with stderr folded into stdout (Windows PowerShell 5.1 would
# otherwise wrap stderr lines as error records), streaming each line and, when given,
# appending it to a UTF-8 log (with -Quiet, only to the log). Returns its exit code.
function Invoke-Native([string]$CommandLine, [string]$LogPath = '', [switch]$Quiet) {
    $writer = $null
    if ($LogPath) { $writer = New-Object System.IO.StreamWriter($LogPath, $true, (New-Object System.Text.UTF8Encoding($false))) }
    try {
        & cmd.exe /d /s /c "`"$CommandLine 2>&1`"" | ForEach-Object {
            if (-not $Quiet) { [Console]::Out.WriteLine($_) }
            if ($writer) { $writer.WriteLine($_) }
        }
        return $LASTEXITCODE
    } finally {
        if ($writer) { $writer.Dispose() }
    }
}

# Same as Invoke-Native but returns the output instead of streaming it.
function Get-NativeOutput([string]$CommandLine) {
    $lines = & cmd.exe /d /s /c "`"$CommandLine 2>&1`""
    return [pscustomobject]@{ Code = $LASTEXITCODE; Text = (($lines | ForEach-Object { "$_" }) -join "`n").Trim() }
}

function Test-OwnerInUse {
    if (Test-Path $InUseFlag) { return $true }
    # The desk helper (xrflight DT-08) is optional: absent or slow means "not in use",
    # so its absence can never block a job, and the flag file stays authoritative.
    try {
        $response = Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 -Uri $DeskHelperStatus
        return [bool](($response.Content | ConvertFrom-Json).in_use)
    } catch {
        return $false
    }
}

function Assert-NotInUse {
    if (Test-OwnerInUse) { Fail $ExitInUse 'Windows PC is marked IN USE by owner; refusing to start job.' }
}

function Test-InteractiveSession {
    $explorers = @(Get-Process -Name 'explorer' -ErrorAction SilentlyContinue | Where-Object { $_.SessionId -gt 0 })
    return ($explorers.Count -gt 0)
}

# The lock is an open handle, not a marker file: if the SSH session is killed the OS
# closes the handle and the next job proceeds, so a lock can never go stale. The file
# keeps the holder's JSON for `status`; readers may open it (FileShare.Read) but no
# second writer can.
function Enter-RunnerLock {
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ($true) {
        try {
            $stream = [System.IO.File]::Open($RunnerLock, 'OpenOrCreate', 'ReadWrite', 'Read')
            $holder = @{
                holder     = $Repo
                workspace  = $Workspace
                run_id     = $RunId
                command    = $Command
                started_at = (Get-Date).ToUniversalTime().ToString('o')
            } | ConvertTo-Json -Compress
            $bytes = [System.Text.Encoding]::UTF8.GetBytes($holder)
            $stream.SetLength(0)
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush()
            return $stream
        } catch [System.IO.IOException] {
            if ((Get-Date) -ge $deadline) {
                Fail $ExitLocked "another job holds the runner lock: $(Get-LockHolder)"
            }
            Start-Sleep -Seconds 5
        }
    }
}

function Get-LockHolder {
    if (-not (Test-Path $RunnerLock)) { return 'none' }
    try {
        $reader = [System.IO.File]::Open($RunnerLock, 'Open', 'Read', 'ReadWrite')
        try {
            $text = (New-Object System.IO.StreamReader($reader)).ReadToEnd()
        } finally { $reader.Dispose() }
    } catch { return 'unreadable' }
    # A free lock still holds the last holder's JSON; only a failed exclusive open
    # means it is held now.
    try {
        $probe = [System.IO.File]::Open($RunnerLock, 'Open', 'ReadWrite', 'Read')
        $probe.Dispose()
        return "free (last: $text)"
    } catch [System.IO.IOException] {
        return "held: $text"
    }
}

function New-RunDir {
    if (-not $RunId) { Fail $ExitUsage 'missing -RunId' }
    if ($RunId -notmatch '^[A-Za-z0-9._-]+$') { Fail $ExitUsage "invalid run id '$RunId'" }
    $dir = Join-Path $RunsRoot $RunId
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    Set-Content -Path $LatestFile -Value $RunId -Encoding ascii
    return $dir
}

function Assert-Synced {
    if (-not (Test-Path (Join-Path $AndroidDir 'gradlew.bat'))) {
        Fail $ExitHarness "no synced checkout at $RepoDir; run 'scripts/ccwin sync' first"
    }
}

# --- adb ----------------------------------------------------------------------------

# The adb server dies with each session, and with it every `adb connect`. Pairing
# survives (the shared adbkey), so reconnecting the recorded devices is enough.
function Connect-RecordedDevices {
    if (-not (Test-Path $DevicesFile)) { return }
    foreach ($target in Get-Content $DevicesFile) {
        $target = $target.Trim()
        if ($target) { $null = Get-NativeOutput "adb connect $target" }
    }
}

function Save-RecordedDevice([string]$Target) {
    $known = @()
    if (Test-Path $DevicesFile) { $known = @(Get-Content $DevicesFile | Where-Object { $_.Trim() }) }
    if ($known -notcontains $Target) {
        Add-Content -Path $DevicesFile -Value $Target -Encoding ascii
    }
}

# --- emulator -----------------------------------------------------------------------

function Start-Avd([string]$Name, [string]$RunDir) {
    $avdDir = Join-Path $env:ANDROID_AVD_HOME "$Name.avd"
    # The emulator resolves an AVD through <name>.ini in ANDROID_AVD_HOME, not the folder.
    if (-not (Test-Path $avdDir) -or -not (Test-Path (Join-Path $env:ANDROID_AVD_HOME "$Name.ini"))) {
        Fail $ExitHarness "AVD $Name is not bootable by this account; run 'scripts/ccwin avd-setup'"
    }
    $log = Join-Path $RunDir "emulator-$Name.log"
    # Headless and wiped: every run starts from the same device state, so a run never
    # depends on what an earlier one left behind (a stored key, a granted permission).
    $arguments = @(
        '-avd', $Name, '-port', $EmulatorPort, '-no-window', '-no-boot-anim',
        '-no-snapshot', '-wipe-data', '-gpu', 'swiftshader_indirect', '-camera-front', 'emulated'
    )
    $process = Start-Process -FilePath (Join-Path $env:ANDROID_HOME 'emulator\emulator.exe') `
        -ArgumentList $arguments -RedirectStandardOutput $log -RedirectStandardError "$log.err" `
        -WindowStyle Hidden -PassThru
    Write-Out "emulator: started $Name (pid $($process.Id), serial $EmulatorSerial)"
    return $process
}

function Wait-AvdBoot([System.Diagnostics.Process]$Process) {
    $deadline = (Get-Date).AddSeconds($BootTimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($Process.HasExited) { Fail $ExitJobFailed "emulator exited during boot (code $($Process.ExitCode)); see emulator log" }
        $boot = Get-NativeOutput "adb -s $EmulatorSerial shell getprop sys.boot_completed"
        if ($boot.Code -eq 0 -and $boot.Text -eq '1') {
            # Animations make instrumented UI checks flaky; a wiped device restores them.
            foreach ($setting in 'window_animation_scale', 'transition_animation_scale', 'animator_duration_scale') {
                $null = Get-NativeOutput "adb -s $EmulatorSerial shell settings put global $setting 0"
            }
            Write-Out 'emulator: boot completed'
            return
        }
        Start-Sleep -Seconds 5
    }
    Fail $ExitJobFailed "emulator did not finish booting in $BootTimeoutSeconds s"
}

function Stop-Avd([System.Diagnostics.Process]$Process) {
    if ($null -eq $Process) { return }
    $null = Get-NativeOutput "adb -s $EmulatorSerial emu kill"
    if (-not $Process.WaitForExit(30000)) {
        Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
    }
    Write-Out 'emulator: stopped'
}

# --- gradle -------------------------------------------------------------------------

function Invoke-Gradle(
    [string]$TaskList,
    [string]$RunDir,
    [hashtable]$ExtraEnv = @{},
    [string]$ProjectDir = $AndroidDir,
    [string]$LogName = 'gradle.log'
) {
    $log = Join-Path $RunDir $LogName
    $saved = @{}
    foreach ($key in $ExtraEnv.Keys) {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $ExtraEnv[$key], 'Process')
    }
    Push-Location $ProjectDir
    try {
        # No daemon: the session's job object would kill it anyway, and a daemon left
        # from another project's Gradle version would only cost memory.
        return Invoke-Native "gradlew.bat --no-daemon --console=plain $TaskList" $log
    } finally {
        Pop-Location
        foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key], 'Process') }
    }
}

# Copies every report and artifact a Gradle run may have produced, pass or fail, so a
# failure can be read on Linux after `ccwin fetch`.
function Save-GradleOutputs(
    [string]$RunDir,
    [string]$ProjectDir = $AndroidDir,
    [hashtable]$Sources = $CompanionOutputs,
    [string]$Prefix = ''
) {
    $manifest = Join-Path $StagingDir 'sync-manifest.json'
    if (-not $Prefix -and (Test-Path $manifest)) { Copy-Item $manifest (Join-Path $RunDir 'sync-manifest.json') -Force }
    foreach ($relative in $Sources.Keys) {
        $from = Join-Path $ProjectDir $relative
        if (Test-Path $from) {
            $to = Join-Path $RunDir $Sources[$relative]
            if ($Prefix) { $to = Join-Path (Join-Path $RunDir $Prefix) $Sources[$relative] }
            New-Item -ItemType Directory -Force -Path $to | Out-Null
            Copy-Item -Path (Join-Path $from '*') -Destination $to -Recurse -Force
        }
    }
}

# --- commands -----------------------------------------------------------------------

function Invoke-Doctor {
    Initialize-Toolchain
    Write-Out "host=$(hostname) user=$(whoami) powershell=$($PSVersionTable.PSVersion)"
    foreach ($name in 'JAVA_HOME', 'ANDROID_HOME', 'ANDROID_AVD_HOME', 'GRADLE_USER_HOME') {
        $value = (Get-Item "env:$name").Value
        Write-Out ("{0}={1} exists={2}" -f $name, $value, (Test-Path $value))
    }
    $java = Get-NativeOutput 'java -version'
    Write-Out "java: $(($java.Text -split "`n")[0])"
    $adb = Get-NativeOutput 'adb version'
    Write-Out "adb: $(($adb.Text -split "`n")[0])"
    $git = Get-NativeOutput 'git --version'
    Write-Out "git: $($git.Text)"
    $accel = Get-NativeOutput 'emulator -accel-check'
    Write-Out "accel: $((($accel.Text -split "`n") | Where-Object { $_ -match 'usable|not' }) -join ' ')"
    foreach ($kind in $AvdNames.Keys | Sort-Object) {
        $avd = $AvdNames[$kind]
        if (-not $avd) { continue }
        Write-Out ("avd {0}={1} exists={2}" -f $kind, $avd, (Test-Path (Join-Path $env:ANDROID_AVD_HOME "$avd.avd")))
    }
    $drive = [System.IO.DriveInfo]::new([System.IO.Path]::GetPathRoot($RootDir))
    Write-Out ("disk {0} free={1}GB" -f $drive.Name, [int]($drive.AvailableFreeSpace / 1GB))
    Write-Out "in_use=$(Test-OwnerInUse)"
    Write-Out "runner_lock=$(Get-LockHolder)"
    Write-Out "interactive_session=$(Test-InteractiveSession)"
    $privs = Get-NativeOutput 'whoami /priv'
    $shutdownLine = ($privs.Text -split "`n" | Where-Object { $_ -match 'SeShutdownPrivilege' } | Select-Object -First 1)
    Write-Out "shutdown_privilege=$(if ($shutdownLine) { $shutdownLine.Trim() } else { 'missing' })"
    $remoteShutdownLine = ($privs.Text -split "`n" | Where-Object { $_ -match 'SeRemoteShutdownPrivilege' } | Select-Object -First 1)
    Write-Out "remote_shutdown_privilege=$(if ($remoteShutdownLine) { $remoteShutdownLine.Trim() } else { 'missing (grant SeRemoteShutdownPrivilege to this account as Admin for SSH shutdown)' })"
    $synced = 'none'
    if (Test-Path (Join-Path $RepoDir '.git')) {
        $head = Get-NativeOutput "git -C `"$RepoDir`" rev-parse HEAD"
        if ($head.Code -eq 0) { $synced = $head.Text }
    }
    Write-Out "synced_commit=$synced"
    Connect-RecordedDevices
    $devices = Get-NativeOutput 'adb devices'
    $attached = $devices.Text -split "`n" | Where-Object { $_ -match '^\S+\s+(device|offline|unauthorized)\b' }
    Write-Out "devices: $(if ($attached) { ($attached | ForEach-Object { $_.Trim() }) -join '; ' } else { 'none' })"
}

function Invoke-Status {
    Write-Out "in_use=$(Test-OwnerInUse)"
    Write-Out "runner_lock=$(Get-LockHolder)"
    Write-Out "interactive_session=$(Test-InteractiveSession)"
    if (Test-Path $LatestFile) { Write-Out "latest_run=$(Get-Content $LatestFile)" }
}

# Checks out exactly $Commit from a staged git bundle into $RepoDir, sparse to the
# given paths, so the rest of the repository (and its Git LFS models) stays off the PC.
function Update-BundleCheckout([string]$Bundle, [string]$Ref, [string[]]$SparsePaths) {
    if ($Commit -notmatch '^[0-9a-f]{40}$') { Fail $ExitUsage "-Commit must be a full commit id (got '$Commit')" }
    if (-not (Test-Path $Bundle)) { Fail $ExitHarness "missing staged file $Bundle" }
    if (-not (Test-Path (Join-Path $RepoDir '.git'))) {
        New-Item -ItemType Directory -Force -Path $RepoDir | Out-Null
        if ((Invoke-Native "git -C `"$RepoDir`" init --quiet") -ne 0) { Fail $ExitHarness 'git init failed' }
        $null = Invoke-Native "git -C `"$RepoDir`" config core.longpaths true"
    }
    $null = Invoke-Native "git -C `"$RepoDir`" sparse-checkout set --cone $($SparsePaths -join ' ')"
    if ((Invoke-Native "git -C `"$RepoDir`" fetch --quiet --force `"$Bundle`" +${Ref}:${Ref}") -ne 0) {
        Fail $ExitHarness 'git fetch from the bundle failed'
    }
    if ((Invoke-Native "git -C `"$RepoDir`" checkout --quiet --force --detach $Commit") -ne 0) {
        Fail $ExitHarness "git checkout $Commit failed"
    }
    # Remove untracked, non-ignored leftovers; build outputs (ignored) stay for speed.
    $null = Invoke-Native "git -C `"$RepoDir`" clean -ffdq"
    $head = (Get-NativeOutput "git -C `"$RepoDir`" rev-parse HEAD").Text
    if ($head -ne $Commit) { Fail $ExitHarness "checkout is at $head, expected $Commit" }
}

# Unpacks the bundle and the cap-sync outputs that `ccwin sync` staged, and checks out
# exactly the commit it built. Only frontend/android is checked out (sparse): Gradle
# needs nothing else.
function Invoke-Sync {
    Initialize-Toolchain
    $deps = Join-Path $StagingDir 'cap-android-deps.tar.gz'
    if (-not (Test-Path $deps)) { Fail $ExitHarness "missing staged file $deps" }
    Update-BundleCheckout (Join-Path $StagingDir 'repo.bundle') 'refs/ccwin/build' @('frontend/android')

    # The generated cap-sync outputs are replaced wholesale, so one that a later sync no
    # longer produces cannot linger.
    $frontend = Join-Path $RepoDir 'frontend'
    foreach ($generated in 'android\capacitor-cordova-android-plugins', 'android\app\src\main\assets\public', 'node_modules\@capacitor') {
        $path = Join-Path $frontend $generated
        if (Test-Path $path) { Remove-Item -Recurse -Force $path }
    }
    if ((Invoke-Native "tar -xzf `"$deps`" -C `"$frontend`"") -ne 0) { Fail $ExitHarness 'extracting the cap-sync outputs failed' }
    Write-Out "synced $Workspace/$Repo at $Commit"
}

# Checks out the continuous-tracking commit that `ccwin wear-build` staged (only its
# Wear OS projects) and assembles each requested project's debug APKs. Every project
# is built even when an earlier one fails, so one run reports them all.
function Invoke-WearBuild {
    $requested = @($Projects -split ',' | Where-Object { $_ })
    if (-not $requested) { Fail $ExitUsage 'missing -Projects' }
    foreach ($project in $requested) {
        if (-not $WearTasks.ContainsKey($project)) { Fail $ExitUsage "unknown Wear OS project '$project'" }
    }
    Initialize-Toolchain
    Update-BundleCheckout (Join-Path $StagingDir 'cts-repo.bundle') 'refs/ccwin/wear-build' @($WearTasks.Keys | Sort-Object)
    $runDir = New-RunDir
    $failed = $false
    foreach ($project in $requested) {
        $projectDir = Join-Path $RepoDir $project
        $code = Invoke-Gradle $WearTasks[$project] $runDir -ProjectDir $projectDir -LogName "gradle-$project.log"
        Save-GradleOutputs $runDir -ProjectDir $projectDir -Sources $WearOutputs -Prefix $project
        Write-Out "run=$RunId project=$project gradle_exit=$code"
        if ($code -ne 0) { $failed = $true }
    }
    if ($failed) { exit $ExitJobFailed }
}

function Invoke-GradleCommand {
    if (-not $Tasks) { Fail $ExitUsage 'missing -Tasks' }
    Initialize-Toolchain
    Assert-Synced
    $runDir = New-RunDir
    $code = Invoke-Gradle $Tasks $runDir
    Save-GradleOutputs $runDir
    Write-Out "run=$RunId gradle_exit=$code"
    if ($code -ne 0) { exit $ExitJobFailed }
}

# Test arguments arrive on stdin as NAME=VALUE lines, never on a command line, and
# reach the test as Gradle instrumentation arguments in this process's environment.
# A NAME ending in "Key" is a secret: its value is scrubbed from every output the run
# leaves on disk (see Remove-Secrets).
$script:SecretValues = @()

# Reads a file even while another process holds it open for writing (a log).
function Read-BytesShared([string]$Path) {
    $stream = [System.IO.File]::Open($Path, 'Open', 'Read', 'ReadWrite')
    try {
        $buffer = New-Object byte[] $stream.Length
        $read = 0
        while ($read -lt $buffer.Length) {
            $count = $stream.Read($buffer, $read, $buffer.Length - $read)
            if ($count -le 0) { break }
            $read += $count
        }
        return , $buffer
    } finally {
        $stream.Dispose()
    }
}

function Read-TestArguments {
    $result = @{}
    if (-not $ReadSecrets) { return $result }
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        if ($line -match '^([A-Za-z][A-Za-z0-9_]*)=(.*)$') {
            # Copied out first: the next -match would overwrite $Matches.
            $name = $Matches[1]
            $value = $Matches[2]
            $result["ORG_GRADLE_PROJECT_android.testInstrumentationRunnerArguments.$name"] = $value
            if ($name -match 'Key$' -and $value) { $script:SecretValues += $value }
        }
    }
    return $result
}

# Android's test platform logs its whole configuration, instrumentation arguments
# included, into androidTest-results/**/utp.*.log. Every secret is overwritten in place
# with asterisks of the same length (byte for byte, through Latin-1, so a binary
# result file keeps its structure) in the build outputs and the run folder, and the
# run fails if any copy survives.
function Remove-Secrets([string[]]$Roots) {
    if ($script:SecretValues.Count -eq 0) { return }
    $latin1 = [System.Text.Encoding]::GetEncoding(28591)
    $scrubbed = 0
    foreach ($root in $Roots) {
        if (-not (Test-Path $root)) { continue }
        foreach ($file in Get-ChildItem -Path $root -Recurse -File -ErrorAction SilentlyContinue) {
            if ($file.Length -gt 200MB) { continue }
            $text = $latin1.GetString((Read-BytesShared $file.FullName))
            $changed = $false
            foreach ($secret in $script:SecretValues) {
                if ($text.Contains($secret)) {
                    $text = $text.Replace($secret, ('*' * $secret.Length))
                    $changed = $true
                }
            }
            if ($changed) {
                [System.IO.File]::WriteAllBytes($file.FullName, $latin1.GetBytes($text))
                $scrubbed++
            }
        }
    }
    Write-Out "secrets: scrubbed from $scrubbed file(s)"
}

function Assert-NoSecrets([string[]]$Roots) {
    if ($script:SecretValues.Count -eq 0) { return }
    $latin1 = [System.Text.Encoding]::GetEncoding(28591)
    foreach ($root in $Roots) {
        if (-not (Test-Path $root)) { continue }
        foreach ($file in Get-ChildItem -Path $root -Recurse -File -ErrorAction SilentlyContinue) {
            if ($file.Length -gt 200MB) { continue }
            $text = $latin1.GetString((Read-BytesShared $file.FullName))
            foreach ($secret in $script:SecretValues) {
                if ($text.Contains($secret)) { Fail $ExitHarness "a secret survived in $($file.FullName)" }
            }
        }
    }
}

function Invoke-TestInstrumented {
    if (-not $Avd -and -not $Device) { Fail $ExitUsage 'give -Avd tablet|tv or -Device <serial>' }
    Initialize-Toolchain
    Assert-Synced
    $secrets = Read-TestArguments
    $runDir = New-RunDir
    $emulator = $null
    $serial = $Device
    $code = $ExitJobFailed
    try {
        if ($Avd) {
            if (-not $AvdNames[$Avd]) { Fail $ExitUsage "no AVD name given for '$Avd'" }
            $emulator = Start-Avd $AvdNames[$Avd] $runDir
            $serial = $EmulatorSerial
            Wait-AvdBoot $emulator
        } else {
            Connect-RecordedDevices
        }
        $null = Invoke-Native "adb -s $serial logcat -c"
        $secrets['ANDROID_SERIAL'] = $serial
        $code = Invoke-Gradle "$Tasks" $runDir $secrets
        $null = Invoke-Native "adb -s $serial logcat -d -v threadtime" (Join-Path $runDir 'logcat.txt') -Quiet
    } finally {
        $outputs = @((Join-Path $AndroidDir 'app\build\outputs'), (Join-Path $AndroidDir 'app\build\reports'))
        Remove-Secrets $outputs
        Save-GradleOutputs $runDir
        # The emulator holds its log open until it exits.
        Stop-Avd $emulator
        Remove-Secrets @($runDir)
    }
    Assert-NoSecrets ($outputs + $runDir)
    Write-Out "run=$RunId target=$serial gradle_exit=$code"
    if ($code -ne 0) { exit $ExitJobFailed }
}

function Invoke-Adb {
    $Rest = @()
    if ($ArgsBase64) {
        $decoded = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($ArgsBase64))
        $Rest = @($decoded.TrimEnd([char]0) -split [char]0)
    }
    if ($Rest.Count -eq 0) { Fail $ExitUsage 'missing adb arguments' }
    Initialize-Toolchain
    if ($Rest[0] -eq 'connect' -and $Rest.Count -ge 2) { Save-RecordedDevice $Rest[1] }
    if ($Rest[0] -eq 'disconnect' -and $Rest.Count -ge 2 -and (Test-Path $DevicesFile)) {
        $keep = @(Get-Content $DevicesFile | Where-Object { $_.Trim() -and $_.Trim() -ne $Rest[1] })
        Set-Content -Path $DevicesFile -Value $keep -Encoding ascii
    }
    Connect-RecordedDevices
    # adb runs directly with an argument array, not through cmd.exe: an `adb shell`
    # command such as "getprop a; dumpsys x | grep y" must reach the device as one
    # argument, and cmd.exe would split it at the pipe. Its stderr records are written
    # as plain lines (with Stop, Windows PowerShell 5.1 would throw on the first).
    $ErrorActionPreference = 'Continue'
    & adb @Rest 2>&1 | ForEach-Object { [Console]::Out.WriteLine("$_") }
    exit $LASTEXITCODE
}

function Invoke-AvdSetup {
    if (-not $TabletAvd -or -not $TvAvd) { Fail $ExitUsage 'avd-setup needs -TabletAvd and -TvAvd (CCWIN_TABLET_AVD, CCWIN_TV_AVD)' }
    Initialize-Toolchain
    & (Join-Path $PSScriptRoot 'avd-setup.ps1') -TabletAvd $TabletAvd -TvAvd $TvAvd
    exit $LASTEXITCODE
}

function Assert-PowerOffAllowed([string]$Action) {
    if ((Test-InteractiveSession) -and (-not $Force)) {
        Fail $ExitInteractive "an interactive Windows desktop session is active (explorer.exe); refusing $Action without -Force."
    }
}

function Invoke-Shutdown {
    if ($DelaySeconds -lt 0 -or $DelaySeconds -gt 300) { Fail $ExitUsage '-DelaySeconds must be between 0 and 300' }
    Assert-PowerOffAllowed 'shutdown'
    $args = @('/s', '/t', "$DelaySeconds", '/d', 'p:4:1', '/c', 'ccwin: authorized shutdown')
    if ($Force) { $args += '/f' }
    $output = & shutdown.exe @args 2>&1
    $code = $LASTEXITCODE
    if ($code -eq 5) {
        Fail $ExitHarness 'shutdown.exe returned Access Denied (5): grant SeRemoteShutdownPrivilege to this non-admin account in Windows Local Security Policy (OpenSSH uses a NETWORK logon).'
    }
    if ($code -ne 0) {
        Fail $ExitHarness ("shutdown.exe failed (exit $code): " + (($output | ForEach-Object { "$_" }) -join ' ').Trim())
    }
    Write-Out "shutdown: initiated (delay=${DelaySeconds}s, force=$([bool]$Force))"
}

function Invoke-Sleep([System.IDisposable]$LockHandle) {
    Assert-PowerOffAllowed 'sleep'
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class CcwinPowerNative {
    [DllImport("powrprof.dll", SetLastError = true)]
    public static extern bool SetSuspendState(bool hibernate, bool forceCritical, bool disableWakeEvent);
}
"@
    Write-Out "sleep: entering standby (S3, force=$([bool]$Force))"
    [Console]::Out.Flush()
    if ($null -ne $LockHandle) { $LockHandle.Dispose() }
    Start-Sleep -Milliseconds 300
    $ok = [CcwinPowerNative]::SetSuspendState($false, $false, $false)
    if (-not $ok) {
        Fail $ExitHarness "SetSuspendState failed (Win32 error $([System.Runtime.InteropServices.Marshal]::GetLastWin32Error()))"
    }
}

# --- dispatch -----------------------------------------------------------------------

New-Item -ItemType Directory -Force -Path $LockDir, $RunsRoot, $StagingDir | Out-Null
switch ($Command) {
    'doctor' { Invoke-Doctor; exit 0 }
    'status' { Invoke-Status; exit 0 }
}

# Everything below starts work on the PC: respect the owner, then take the lock for the
# rest of this session.
Assert-NotInUse
$lock = Enter-RunnerLock
try {
    switch ($Command) {
        'sync' { Invoke-Sync }
        'gradle' { Invoke-GradleCommand }
        'test-instrumented' { Invoke-TestInstrumented }
        'adb' { Invoke-Adb }
        'avd-setup' { Invoke-AvdSetup }
        'wear-build' { Invoke-WearBuild }
        'shutdown' { Invoke-Shutdown }
        'sleep' { Invoke-Sleep $lock; $lock = $null }
    }
} catch {
    Write-Err "ERROR: $($_.Exception.Message)"
    Write-Err $_.ScriptStackTrace
    exit $ExitHarness
} finally {
    if ($null -ne $lock) { $lock.Dispose() }
}
exit 0
