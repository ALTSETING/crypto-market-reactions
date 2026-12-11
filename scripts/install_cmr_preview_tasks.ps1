param(
    [ValidatePattern('^[a-zA-Z0-9._-]+$')][string]$Release = 'candidate',
    [string]$PythonDirectory = 'python\tools',
    [ValidatePattern('^node-v[0-9.]+-win-x64$')][string]$NodeDirectory = 'node-v24.19.0-win-x64'
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'windows_cmr_batch_logon.ps1')
$root = 'C:\ProgramData\CMR-Macro'
$taskPath = '\CMR\'
$commandRoot = (Resolve-Path -LiteralPath $root).Path

function Resolve-CmrPath([string]$Path) {
    $item = (Resolve-Path -LiteralPath (Join-Path $commandRoot $Path)).Path
    if (-not $item.StartsWith($commandRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Path outside the CMR Preview workspace'
    }
    return $item
}

function Grant-CmrAccess([string]$Path, [string]$Sid, [string]$Rights) {
    & icacls.exe $Path /grant "*${Sid}:$Rights" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'CMR Preview ACL update failed' }
}

function Register-CmrTask([string]$Name, [string]$Account, $Action, [string[]]$Runtime, [string]$Secret, [string]$Writable) {
    $description = "CMR Macro Preview $Name"
    $user = Get-LocalUser -Name $Account -ErrorAction SilentlyContinue
    if ($user -and $user.Description -ne $description) { throw 'CMR Preview account name is occupied' }

    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $password = [Convert]::ToBase64String($bytes) + 'cM7!'
    $secure = ConvertTo-SecureString $password -AsPlainText -Force
    if ($user) {
        Set-LocalUser -Name $Account -Password $secure
    } else {
        $user = New-LocalUser -Name $Account -Password $secure -Description $description -PasswordNeverExpires
    }
    $sid = $user.SID.Value
    Enable-CmrPreviewBatchLogon $Account

    Grant-CmrAccess $commandRoot $sid '(RX)'
    Grant-CmrAccess (Split-Path -Parent $Secret) $sid '(RX)'
    Grant-CmrAccess $Secret $sid '(R)'
    foreach ($directory in $Runtime) { Grant-CmrAccess $directory $sid '(OI)(CI)(RX)' }
    Grant-CmrAccess $Writable $sid '(OI)(CI)(M)'

    Register-ScheduledTask -TaskPath $taskPath -TaskName $description -Action $Action -Trigger $trigger `
        -Settings $settings -User "$env:COMPUTERNAME\$Account" -Password $password -RunLevel Limited -Force | Out-Null
}

$releasePath = Resolve-CmrPath $Release
$python = Resolve-CmrPath $PythonDirectory
$node = Resolve-CmrPath $NodeDirectory
$site = Resolve-CmrPath "$Release\frontend"
$next = Resolve-CmrPath "$Release\frontend\node_modules\next\dist\bin\next"
$collectorSecret = Resolve-CmrPath 'secrets\collector-preview.json'
$siteSecret = Resolve-CmrPath 'secrets\frontend-preview.env'
$cache = Join-Path $site '.next\cache'
$logs = Join-Path $commandRoot 'collector-logs'
New-Item -ItemType Directory -Force -Path $cache,$logs | Out-Null

$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
try { $null = $scheduler.GetFolder($taskPath.TrimEnd('\')) }
catch { $null = $scheduler.GetFolder('\').CreateFolder('CMR') }
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

$siteAction = New-ScheduledTaskAction -Execute (Join-Path $node 'node.exe') -WorkingDirectory $site `
    -Argument ('--env-file="{0}" "{1}" start -H 127.0.0.1 -p 3071' -f $siteSecret, $next)
$collectorAction = New-ScheduledTaskAction -Execute (Join-Path $python 'python.exe') -WorkingDirectory $releasePath `
    -Argument ('-m cmr_data.live --config "{0}" --log-file "{1}"' -f $collectorSecret, (Join-Path $logs 'collector.log'))

Register-CmrTask 'Website' 'cmr_prev_site' $siteAction @($node, $releasePath) $siteSecret $cache
Register-CmrTask 'Collector' 'cmr_prev_collect' $collectorAction @((Split-Path -Parent $python), $releasePath) $collectorSecret $logs

Start-ScheduledTask -TaskPath $taskPath -TaskName 'CMR Macro Preview Website'
Start-ScheduledTask -TaskPath $taskPath -TaskName 'CMR Macro Preview Collector'
Get-ScheduledTask -TaskPath $taskPath -TaskName 'CMR Macro Preview Website','CMR Macro Preview Collector' |
    Select-Object TaskName, State
