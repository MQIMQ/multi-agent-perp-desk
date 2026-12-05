#requires -Version 5.1
<#
.SYNOPSIS
Team paper execution. Accepts the risk proposal fields plus signal_id and approval_version.
.DESCRIPTION
New proposals require the active team strategy. A legacy trigger object has
operator GTE or LTE and price. -Close takes a contract.
-ExecutionMode MakerTarget uses a strict-cross maker take-profit on new orders.
-Manage advances closed candles. -Status reads the last saved ledger
without a write lock or market refresh.
Drill proposals route automatically. Use -Drill with -Status or -Close to
address the separate drill ledger. The drill never advances market candles.
#>
[CmdletBinding(DefaultParameterSetName='Submit')]
param(
    [Parameter(Mandatory, ParameterSetName='Submit')][string]$ProposalPath,
    [Parameter(Mandatory, ParameterSetName='Close')][string]$Close,
    [Parameter(Mandatory, ParameterSetName='Status')][switch]$Status,
    [Parameter(Mandatory, ParameterSetName='Manage')][switch]$Manage,
    [Parameter(Mandatory, ParameterSetName='Snapshot')][switch]$RiskSnapshot,
    [Parameter(ParameterSetName='Snapshot')][string]$Contract,
    [Parameter(ParameterSetName='Snapshot')][string]$AuditProposalPath,
    [Parameter(Mandatory, ParameterSetName='Plan')][string]$SignalInputPath,
    [Parameter(Mandatory, ParameterSetName='MakeDrill')][string]$MakeDrillSignal,
    [Parameter(Mandatory, ParameterSetName='Switch')][ValidateSet('F4','C1/C5')][string]$SwitchStrategy,
    [Parameter(ParameterSetName='Submit')][ValidateSet('Market','MakerTarget')]
    [string]$ExecutionMode = 'Market',
    [switch]$Drill,
    [string]$TestDirectory,
    [string]$FixturePath
)
$ErrorActionPreference = 'Stop'
$runner = Join-Path $PSScriptRoot 'gate_team_paper.py'
$arguments = @(switch ($PSCmdlet.ParameterSetName) {
    'Submit' { 'submit'; '--proposal'; $ProposalPath }
    'Close' { 'close'; '--contract'; $Close.Trim().ToUpperInvariant() }
    'Status' { 'status' }
    'Manage' { 'manage' }
    'Snapshot' {
        'snapshot'
        if ($Contract) { '--contract'; $Contract }
        if ($AuditProposalPath) { '--audit-proposal'; $AuditProposalPath }
    }
    'Plan' { 'plan'; '--signal-input'; $SignalInputPath }
    'MakeDrill' { 'make-drill'; '--contract'; $MakeDrillSignal.Trim().ToUpperInvariant() }
    'Switch' { 'switch-team'; '--mode'; $SwitchStrategy }
})
if ($Drill) { $arguments += '--drill' }
if ($ExecutionMode -eq 'MakerTarget') { $arguments += @('--execution-mode','maker_target') }
if ($TestDirectory) { $arguments += @('--test-directory', $TestDirectory) }
if ($FixturePath) { $arguments += @('--fixture', $FixturePath) }

$originalProfile = $env:USERPROFILE
$originalHome = $env:HOME
try {
    if ([string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $env:USERPROFILE = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
        if ([string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
            throw 'Cannot locate the Windows user profile for paper execution'
        }
    }
    if ([string]::IsNullOrWhiteSpace($env:HOME)) { $env:HOME = $env:USERPROFILE }
    $python = Join-Path $env:USERPROFILE 'AppData\Local\Programs\Python\Python312\python.exe'
    if (!(Test-Path -LiteralPath $python)) { $python = (Get-Command python -CommandType Application).Source }
    & $python -B $runner @arguments
    $exitCode = $LASTEXITCODE
} finally {
    $env:USERPROFILE = $originalProfile
    $env:HOME = $originalHome
}
exit $exitCode
