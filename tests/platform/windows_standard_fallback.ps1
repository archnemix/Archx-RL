# Disposable hosted runner only: exercise fallback as a temporary non-admin.
# Never log the account, credential, synthetic identifier or temporary paths.
$ErrorActionPreference = 'Stop'
$stage = 'initialize'
$failed = $false
$created = $false
$folderCreated = $false
$secure = $null
$accountName = 'axf' + [Guid]::NewGuid().ToString('N').Substring(0, 12)
$folder = Join-Path $env:PUBLIC ('axf-' + [Guid]::NewGuid().ToString('N'))
try {
    $stage = 'create-account'
    $bytes = [byte[]]::new(32)
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    $password = 'Ax9!' + [Convert]::ToBase64String($bytes)
    [Array]::Clear($bytes, 0, $bytes.Length)
    $secure = ConvertTo-SecureString $password -AsPlainText -Force
    $password = $null
    $account = New-LocalUser -Name $accountName -Password $secure -AccountExpires (Get-Date).AddHours(1)
    $created = $true
    if (-not (Get-LocalGroupMember -SID 'S-1-5-32-545' | Where-Object { $_.SID -eq $account.SID })) {
        Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $accountName
    }
    if (Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object { $_.SID -eq $account.SID }) { throw 'unexpected group' }
    $stage = 'prepare'
    New-Item -ItemType Directory -Path $folder | Out-Null
    $folderCreated = $true
    $access = [System.Security.AccessControl.DirectorySecurity]::new()
    $access.SetAccessRuleProtection($true, $false)
    foreach ($sid in @($account.SID, [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18'),
                        [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))) {
        $access.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
            $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    Set-Acl -Path $folder -AclObject $access
    $exe = Join-Path $folder 'fixture.exe'
    Copy-Item 'build/platform/Release/archx_private_fallback.exe' $exe
    $probe = Join-Path $folder 'probe.exe'
    Copy-Item 'build/native-relocated/bin/archx-probe.exe' $probe
    Copy-Item 'build/native-relocated/bin/archx.dll' (Join-Path $folder 'archx.dll')
    $contender = Join-Path $folder 'contender.exe'
    $lockProbe = Join-Path $folder 'lock-probe.exe'
    Copy-Item 'build/platform/Release/archx_private_contention.exe' $contender
    Copy-Item 'build/platform/Release/archx_private_lock_probe.exe' $lockProbe
    $data = Join-Path $folder 'data'
    New-Item -ItemType Directory -Path $data | Out-Null
    function Start-Child([string] $file, [string] $arguments, [string] $dataRoot = $data,
                         [string] $barrier = '', [string] $participant = '') {
        $start = [System.Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $file
        $start.Arguments = $arguments
        $start.WorkingDirectory = $folder
        $start.UseShellExecute = $false
        $start.UserName = $accountName
        $start.Domain = '.'
        $start.Password = $secure
        $start.LoadUserProfile = $false
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $start.Environment.Clear()
        $start.Environment['SystemRoot'] = $env:SystemRoot
        $start.Environment['LOCALAPPDATA'] = $dataRoot
        if ($barrier) {
            $start.Environment['ARCHX_TEST_BARRIER'] = $barrier
            $start.Environment['ARCHX_TEST_PARTICIPANT'] = $participant
        }
        return [System.Diagnostics.Process]::Start($start)
    }
    function Invoke-Child([string] $file, [string] $arguments) {
        $proc = Start-Child $file $arguments
        try {
            $out = $proc.StandardOutput.ReadToEndAsync()
            $err = $proc.StandardError.ReadToEndAsync()
            if (-not $proc.WaitForExit(20000)) { $proc.Kill(); throw 'timeout' }
            if ($proc.ExitCode -ne 0 -or $out.Result.Length -gt 2048) { throw 'child failed' }
            return $out.Result.Trim()
        } finally { $proc.Dispose() }
    }
    $stage = 'standard-user-parallel-persistence'
    # Start all children against the same initially empty private directory
    # before collecting any result. Each checks that it is truly non-admin.
    # Scheduling is not synchronized, so this does not prove overlap.
    $children = [System.Collections.Generic.List[object]]::new()
    try {
        for ($i = 0; $i -lt 12; $i++) {
            $proc = Start-Child $exe '--require-standard-user'
            $children.Add([pscustomobject]@{
                Process = $proc
                Out = $proc.StandardOutput.ReadToEndAsync()
                Err = $proc.StandardError.ReadToEndAsync()
            })
        }
        $first = $null
        foreach ($child in $children) {
            if (-not $child.Process.WaitForExit(20000)) { throw 'child timeout' }
            if ($child.Process.ExitCode -ne 0 -or $child.Out.Result.Length -gt 2048) { throw 'child failed' }
            $value = $child.Out.Result.Trim()
            if ($value -cnotmatch '^[0-9a-f]{64}$') { throw 'invalid fallback' }
            if ($null -eq $first) { $first = $value }
            elseif ($first -cne $value) { throw 'inconsistent fallback' }
        }
        $second = Invoke-Child $exe '--require-standard-user'
        if ($first -cne $second) { throw 'unstable fallback' }
    } finally {
        foreach ($child in $children) {
            try { if (-not $child.Process.HasExited) { $child.Process.Kill(); $null = $child.Process.WaitForExit(5000) } }
            finally { $child.Process.Dispose() }
        }
        $first = $null; $second = $null; $value = $null
    }
    $stage = 'standard-user-coordinated-contention'
    # The first client holds the real lock while every client reaches its
    # acquisition boundary. Exercise normal release and process termination.
    foreach ($terminate in @($false, $true)) {
        $suffix = if ($terminate) { 'killed' } else { 'released' }
        $raceData = Join-Path $folder ('race-data-' + $suffix)
        $barrier = Join-Path $folder ('race-barrier-' + $suffix)
        New-Item -ItemType Directory -Path $raceData, $barrier | Out-Null
        $race = [System.Collections.Generic.List[object]]::new()
        try {
            for ($i = 0; $i -lt 8; $i++) {
                $proc = Start-Child $contender '--require-standard-user' $raceData $barrier "$i"
                $race.Add([pscustomobject]@{
                    Process = $proc
                    Out = $proc.StandardOutput.ReadToEndAsync()
                    Err = $proc.StandardError.ReadToEndAsync()
                })
            }
            function Wait-Markers([string[]] $names) {
                $clock = [System.Diagnostics.Stopwatch]::StartNew()
                while ($clock.Elapsed.TotalSeconds -lt 25) {
                    $missing = @($names | Where-Object { -not (Test-Path (Join-Path $barrier $_)) })
                    if ($missing.Count -eq 0) { return }
                    foreach ($child in $race) { if ($child.Process.HasExited) { throw 'early child exit' } }
                    Start-Sleep -Milliseconds 20
                }
                throw 'barrier timeout'
            }
            Wait-Markers @((0..7 | ForEach-Object { 'ready-' + $_ }))
            New-Item -ItemType File -Path (Join-Path $barrier 'start') | Out-Null
            Wait-Markers (@('holder') + @((0..7 | ForEach-Object { 'attempt-' + $_ })))
            $holder = -1
            if (-not [int]::TryParse((Get-Content (Join-Path $barrier 'holder') -Raw), [ref]$holder) -or
                $holder -lt 0 -or $holder -ge 8) { throw 'invalid holder' }
            if (Test-Path (Join-Path $raceData 'archx\device_id')) { throw 'unexpected ID before release' }
            $null = Invoke-Child $lockProbe ('"' + (Join-Path $raceData 'archx\lock') + '"')
            foreach ($child in $race) { if ($child.Process.HasExited) { throw 'early child completion' } }
            if ($terminate) {
                $race[$holder].Process.Kill()
                if (-not $race[$holder].Process.WaitForExit(10000)) { throw 'holder termination timeout' }
            } else { New-Item -ItemType File -Path (Join-Path $barrier 'release') | Out-Null }
            $firstValue = $null
            for ($i = 0; $i -lt 8; $i++) {
                $child = $race[$i]
                if ($terminate -and $i -eq $holder) { continue }
                if (-not $child.Process.WaitForExit(20000) -or $child.Process.ExitCode -ne 0) { throw 'child failed' }
                $value = $child.Out.Result.Trim()
                if ($value -cnotmatch '^[0-9a-f]{64}$') { throw 'invalid fallback' }
                if ($null -eq $firstValue) { $firstValue = $value }
                elseif ($firstValue -cne $value) { throw 'inconsistent fallback' }
            }
            $firstValue = $null; $value = $null
        } finally {
            foreach ($child in $race) {
                try { if (-not $child.Process.HasExited) { $child.Process.Kill(); $null = $child.Process.WaitForExit(5000) } }
                finally { $child.Process.Dispose() }
            }
            if (Test-Path (Join-Path $raceData 'archx')) {
                $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
                $null = Invoke-Child $cmd ('/d /c rmdir /s /q "' + (Join-Path $raceData 'archx') + '"')
            }
        }
    }
    Write-Output '::notice title=Standard-user contention::Coordinated release and lock-holder termination passed.'
    $stage = 'standard-user-native-collector'
    $collection = (Invoke-Child $probe 'collect') | ConvertFrom-Json
    if ($collection.platform -cne 'windows' -or $collection.signals.Count -ne 3) { throw 'invalid collection' }
    $machine = @($collection.signals | Where-Object { $_.name -ceq 'machine_id' })
    if ($machine.Count -ne 1 -or $machine[0].readable -isnot [bool]) { throw 'invalid machine metadata' }
    $category = if ($machine[0].readable) { 'available' } else { 'unavailable' }
    Write-Output "::notice title=Standard-user installation ID::$category"
    $machine = $null
    $identifier = (Invoke-Child $probe 'identify --pepper synthetic-pepper') | ConvertFrom-Json
    if ($identifier.device_hash -cnotmatch '^[0-9a-f]{64}$') { throw 'invalid result' }
    $identifier = $null; $collection = $null
    $stage = 'remove-user-owned-data'
    $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $null = Invoke-Child $cmd ('/d /c rmdir /s /q "' + (Join-Path $data 'archx') + '"')
    Write-Output '::notice title=Standard-user fallback::Twelve synthetic private-persistence clients passed without administrator membership.'
} catch {
    Write-Output "::error title=Standard-user fallback failed::Phase: $stage"
    $failed = $true
} finally {
    try {
        if ($secure -and $data -and (Test-Path (Join-Path $data 'archx')) -and (Get-Command Invoke-Child -ErrorAction SilentlyContinue)) {
            $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
            $null = Invoke-Child $cmd ('/d /c rmdir /s /q "' + (Join-Path $data 'archx') + '"')
        }
    } catch { $failed = $true }
    if ($secure) { $secure.Dispose() }
    try { if ($folderCreated) { Remove-Item $folder -Recurse -Force } } catch { $failed = $true }
    try { if ($created) { Remove-LocalUser -Name $accountName } } catch { $failed = $true }
}
if ($failed) { Write-Output '::error title=Standard-user fallback failed::Test or cleanup failed.'; exit 1 }
