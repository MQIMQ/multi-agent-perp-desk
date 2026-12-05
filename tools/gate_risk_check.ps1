#requires -Version 5.1
<#
.SYNOPSIS
Read-only Gate USDT perpetual entry check. Exit 0 for PASS, 1 for FAIL.
.DESCRIPTION
Proposal JSON: contract, direction (LONG/SHORT), entry, stop, target, size, leverage.
Live mode uses GATE_SECRET_FILE and reads Gate directly. A check is valid for 60
seconds from the oldest read and is bound to the proposal fields in the output.
For audited equity history, -BaselinePath accepts an object with account_id,
peak_equity, peak_net_transfers, day (yyyy-MM-dd in Beijing), day_open_equity,
day_open_net_transfers and optional boolean day_locked and drawdown_locked.
The peak is seeded once. The day fields are used only to fill a missing baseline
for the matching day. Without an audited opening value, the script reconstructs
it only when end positions and same-day fills prove the account was flat at midnight.
-TestSnapshotPath runs offline, labels the result and uses fixture-specific state.
-Paper uses the independent team paper ledger and live public Gate quotes.
#>
[CmdletBinding()]
param(
    [string]$ProposalPath,
    [string]$BaselinePath,
    [string]$TestSnapshotPath,
    [switch]$Paper,
    [string]$PaperTestDirectory,
    [string]$PaperFixturePath
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$simulation = [bool]$TestSnapshotPath
$localSnapshot = $simulation -or $Paper
$passingStatuses = if ($Paper) { 'PASS','WARN' } else { 'PASS' }
$statePath = if ($simulation) { [IO.Path]::GetFullPath("$TestSnapshotPath.equity_peak.json") }
    else { Join-Path $PSScriptRoot 'equity_peak.json' }
$stateLock = "$statePath.lock"
$maxAgeSeconds = 60
$beijing = [TimeSpan]::FromHours(8)
$slippage = [decimal]0.0002
$riskLimit = [decimal]0.02
$exposureLimit = [decimal]1.5
$dayLimit = [decimal]0.03
$drawdownLimit = [decimal]0.10
$approvedContracts = 'BTC_USDT','ETH_USDT','SOL_USDT','NVDA_USDT','AAPL_USDT','QQQ_USDT','XAU_USDT'
$flowPaper = $false
$e1Paper = $false
$checkNames = 'proposal','whitelist','contract_spec','stop_loss','take_profit','order_size','leverage',
    'account_snapshot','trade_risk','total_exposure','net_reward_risk','daily_loss','drawdown'
if ($Paper) { $checkNames += 'paper_strategy','paper_entry','position_limit','directional_risk','stock_session' }
$checks = [ordered]@{}
foreach ($name in $checkNames) { $checks[$name] = @{ status = 'BLOCKED'; detail = 'Required data unavailable' } }
$result = [ordered]@{
    result = 'FAIL'; simulation = $localSnapshot; paper = $Paper.IsPresent; proposal = $null; snapshot_at = $null
    valid_until = $null; suggested_size = 0; checks = $checks
}

function Read-JsonObject([string]$File) {
    $raw = [IO.File]::ReadAllText($File)
    if (!$raw.TrimStart().StartsWith('{')) { throw 'Expected a JSON object' }
    $raw | ConvertFrom-Json
}

function Convert-Number($Value) {
    $number = [decimal]0
    $style = [Globalization.NumberStyles]::Float
    $culture = [Globalization.CultureInfo]::InvariantCulture
    if ($null -eq $Value -or ![decimal]::TryParse(
        [Convert]::ToString($Value, $culture), $style, $culture, [ref]$number)) { throw 'Invalid numeric field' }
    $number
}

function Get-ProposalNumber($Value) {
    try { Convert-Number $Value } catch { $null }
}

function Test-FreshSnapshot([long]$Captured) {
    $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $Captured
    $age -ge 0 -and $age -lt $maxAgeSeconds
}

function Set-Check([string]$Name, [bool]$Pass, [string]$Detail) {
    $checks[$Name] = [ordered]@{ status = if ($Pass) { 'PASS' } else { 'FAIL' }; detail = $Detail }
}

function Set-PaperThreshold([string]$Name, [bool]$Pass, [string]$Detail) {
    Set-Check $Name $Pass $Detail
    if (!$Pass) {
        $checks[$Name].status = 'WARN'
        $checks[$Name].detail += '；实盘会拦'
        if ($Name -eq 'drawdown') { $checks[$Name].detail += '，实盘会全平' }
    }
}

function Get-GateJson([string]$Resource, [string]$Query = '', [switch]$List) {
    $raw = & (Join-Path $PSScriptRoot 'gate_get.ps1') -Path "/futures/usdt/$Resource" -Query $Query -DecimalSize -TimeoutSec 5
    $prefix = if ($List) { '[' } else { '{' }
    if ($raw -isnot [string] -or !$raw.TrimStart().StartsWith($prefix)) {
        $http = [regex]::Match([string]$raw, '^HTTP [0-9]{3}').Value
        throw "Gate GET $Resource failed $http"
    }
    $data = $raw | ConvertFrom-Json
    if ($List) {
        foreach ($row in $data) { $row }
    } else { $data }
}

function Get-GatePages([string]$Resource, [string]$Query) {
    for ($offset = 0; $offset -lt 1000; $offset += 100) {
        $page = @(Get-GateJson $Resource "$Query&limit=100&offset=$offset" -List)
        $page
        if ($page.Count -lt 100) { return }
    }
    throw "Incomplete pagination for Gate $Resource"
}

function Get-GateChaseOrders {
    for ($pageNumber = 1; $pageNumber -le 10; $pageNumber++) {
        $response = Get-GateJson 'autoorder/v1/chase/list' "sort_by=1&is_finished=false&page_num=$pageNumber&page_size=100"
        $rows = if ($response.PSObject.Properties['code']) {
            if ((Convert-Number $response.code) -ne 0) { throw 'Gate chase list returned an error' }
            ,$response.data.orders
        } else { ,$response.orders }
        if ($rows -isnot [array]) { throw 'Gate chase order list is incomplete' }
        $rows
        if ($rows.Count -lt 100) { return }
    }
    throw 'Incomplete pagination for Gate chase orders'
}

function Get-ContractRule([string]$Contract) {
    if ($Contract -notmatch '^[A-Z0-9][A-Z0-9_]{0,35}_USDT$') { throw 'Invalid exposure contract' }
    if (!$contractRules.ContainsKey($Contract)) {
        $data = if ($localSnapshot) { $snapshot.contracts.$Contract } else {
            Invoke-RestMethod -Method Get -Uri "https://api.gateio.ws/api/v4/futures/usdt/contracts/$Contract" `
                -Headers @{'X-Gate-Size-Decimal' = '1'} -TimeoutSec 5
        }
        if ($data.name -cne $Contract -or $data.type -ne 'direct') { throw 'Unsupported contract type' }
        $contractRules[$Contract] = $data
    }
    $contractRules[$Contract]
}

function Get-PositionNotional($Positions) {
    $total = [decimal]0
    foreach ($position in $Positions) {
        $size = [Math]::Abs((Convert-Number $position.size))
        if ($size -eq 0) { continue }
        $mark = Convert-Number $position.mark_price
        $multiplier = Convert-Number (Get-ContractRule $position.contract).quanto_multiplier
        if ($mark -le 0 -or $multiplier -le 0) { throw 'Invalid position valuation' }
        $total += $size * $mark * $multiplier
    }
    $total
}

function Get-OrderNotional($Snapshot) {
    $total = [decimal]0
    foreach ($kind in 'orders','trigger_orders','chase_orders') {
        foreach ($order in $Snapshot.$kind) {
            $initial = if ($kind -eq 'trigger_orders') { $order.initial } else { $order }
            if ($initial.reduce_only -is [bool] -and $initial.reduce_only) { continue }
            if ($kind -ne 'chase_orders' -and ($initial.is_close -eq $true -or
                $initial.close -eq $true -or $initial.auto_size -in 'close_long','close_short')) { continue }
            $size, $price = switch ($kind) {
                'orders' { (Convert-Number $initial.left); (Convert-Number $initial.price) }
                'trigger_orders' {
                    if ($initial.amount) { Convert-Number $initial.amount } else { Convert-Number $initial.size }
                    Convert-Number $initial.price
                }
                'chase_orders' {
                    # Use full intent even when an in-flight child is also visible in orders.
                    (Convert-Number $initial.amount); (Convert-Number $initial.price_limit)
                }
            }
            if ($size -eq 0 -and $kind -eq 'orders') { continue }
            if ($size -eq 0 -or $price -lt 0) { throw 'Invalid active order valuation' }
            $protection = Get-ContractRule $initial.contract
            $mark = Convert-Number $protection.mark_price
            $multiplier = Convert-Number $protection.quanto_multiplier
            if ($mark -le 0 -or $multiplier -le 0) { throw 'Invalid active order contract price' }
            $reference = [Math]::Max($mark, $price)
            if ($kind -eq 'trigger_orders') {
                $trigger = Convert-Number $order.trigger.price
                if ($trigger -le 0) { throw 'Invalid trigger order price' }
                $reference = [Math]::Max($reference, $trigger)
            }
            if ($price -eq 0 -or $kind -eq 'chase_orders') {
                $deviation = Convert-Number $protection.order_price_deviate
                $marketSlip = Convert-Number $protection.market_order_slip_ratio
                if ($deviation -le 0 -or $marketSlip -le 0) { throw 'Missing market order price bounds' }
                $reference *= 1 + [Math]::Max($marketSlip, $deviation)
            }
            $total += [Math]::Abs($size) * $reference * $multiplier
        }
    }
    $total
}

function Get-FlatDayOpen($Snapshot, [long]$DayStart, [decimal]$Balance, [decimal]$Transfers) {
    $longs = @{}
    $shorts = @{}
    foreach ($position in $Snapshot.positions) {
        $size = Convert-Number $position.size
        if (!$position.contract) { throw 'Contract missing on position' }
        if ($size -gt 0) { $longs[$position.contract] += $size }
        if ($size -lt 0) { $shorts[$position.contract] -= $size }
    }
    $fills = @(Get-GatePages 'my_trades_timerange' "from=$DayStart")
    foreach ($fill in $fills) {
        $time = Convert-Number $fill.create_time
        if (!$fill.contract -or $time -lt $DayStart) { throw 'Incomplete same-day fill history' }
        $size = Convert-Number $fill.size
        $close = Convert-Number $fill.close_size
        if ($size -eq 0 -or ($close -ne 0 -and [Math]::Sign($close) -ne [Math]::Sign($size))) {
            throw 'Inconsistent fill size in same-day history'
        }
        $closing = [Math]::Min([Math]::Abs($size), [Math]::Abs($close))
        $opening = [Math]::Abs($size) - $closing
        if ($size -gt 0) {
            $longs[$fill.contract] -= $opening
            $shorts[$fill.contract] += $closing
        } else {
            $shorts[$fill.contract] -= $opening
            $longs[$fill.contract] += $closing
        }
    }
    if (@((@($longs.Values) + @($shorts.Values)) | Where-Object { $_ -ne 0 }).Count) { return $null }
    $changes = [decimal]0
    $netDeposits = [decimal]0
    foreach ($item in @(Get-GatePages 'account_book' "from=$DayStart")) {
        $time = Convert-Number $item.time
        if ($time -lt $DayStart) { throw 'Incomplete same-day ledger' }
        $change = Convert-Number $item.change
        switch ($item.type) {
            'dnw' { $netDeposits += $change; $changes += $change }
            { $_ -in 'pnl','fee','refr','fund','dividend' } { $changes += $change }
            { $_ -in 'point_dnw','point_fee','point_refr' } { }
            default { throw 'Unsupported same-day ledger entry' }
        }
    }
    @{ day_open_equity = $Balance - $changes; day_open_net_transfers = $Transfers - $netDeposits }
}

function Write-RiskState($Value) {
    $temp = "$statePath.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        [IO.File]::WriteAllText($temp, ($Value | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($statePath)) { [IO.File]::Replace($temp, $statePath, [NullString]::Value) }
        else { [IO.File]::Move($temp, $statePath) }
    } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}

function Update-EquityChecks($Snapshot, [long]$Captured, [decimal]$Equity, [decimal]$Balance, [decimal]$Transfers) {
    $local = [DateTimeOffset]::FromUnixTimeSeconds($Captured).ToOffset($beijing)
    $day = $local.ToString('yyyy-MM-dd')
    $dayStart = [DateTimeOffset]::new($local.Date, $beijing).ToUnixTimeSeconds()
    $accountId = [string]$Snapshot.account.user
    if (!$accountId) { throw 'Missing Gate account identity' }
    $state = if (Test-Path -LiteralPath $statePath) { Read-JsonObject $statePath } else {
        [pscustomobject]@{
            version = 1; account_id = $accountId; peak_equity = $null; peak_net_transfers = $Transfers
            peak_verified = $false; drawdown_locked = $false; day = $null
            day_open_equity = $null; day_open_net_transfers = $null; day_locked = $false; observed_at = 0
        }
    }
    if ($state.version -ne 1 -or $state.account_id -cne $accountId -or
        $state.peak_verified -isnot [bool] -or $state.drawdown_locked -isnot [bool] -or
        $state.day_locked -isnot [bool] -or $Captured -lt (Convert-Number $state.observed_at) -or
        ($state.day -and $state.day -gt $day)) { throw 'Invalid or out-of-sequence equity state' }
    $baseline = if ($BaselinePath) { Read-JsonObject $BaselinePath }
    if ($baseline -and [string]$baseline.account_id -cne $accountId) { throw 'Equity baseline account mismatch' }
    $peak = if ($null -ne $state.peak_equity) { Convert-Number $state.peak_equity } else { $Equity }
    if (!$state.peak_verified -and $baseline -and $null -ne $baseline.peak_equity) {
        $origin = Convert-Number $baseline.peak_net_transfers
        $priorObserved = $peak + $origin - (Convert-Number $state.peak_net_transfers)
        $auditedPeak = Convert-Number $baseline.peak_equity
        if ($auditedPeak -le 0) { throw 'Invalid audited equity peak' }
        $peak = [Math]::Max($priorObserved, $auditedPeak)
        $state.peak_net_transfers = $origin
        $state.peak_verified = $true
        $state.drawdown_locked = $state.drawdown_locked -or ($baseline.drawdown_locked -is [bool] -and $baseline.drawdown_locked)
    }
    $adjusted = $Equity - ($Transfers - (Convert-Number $state.peak_net_transfers))
    $state.peak_equity = [Math]::Max($adjusted, $peak)
    if ($state.peak_equity -le 0) { throw 'Nonpositive equity peak' }
    $drawdown = [Math]::Max([decimal]0, 1 - $adjusted / $state.peak_equity)
    $state.drawdown_locked = $state.drawdown_locked -or ($drawdown -ge $drawdownLimit)
    $drawdownDetail = 'drawdown={0:P4}; limit < 10%; peak_verified={1}; locked={2}' -f $drawdown,$state.peak_verified,$state.drawdown_locked
    Set-Check 'drawdown' ($state.peak_verified -and !$state.drawdown_locked) $drawdownDetail

    if ($state.day -ne $day) {
        $state.day = $day
        $state.day_open_equity = $null
        $state.day_open_net_transfers = $null
        $state.day_locked = $false
    }
    if ($null -eq $state.day_open_equity) {
        if ($baseline -and $baseline.day -ceq $day) {
            $state.day_open_equity = Convert-Number $baseline.day_open_equity
            $state.day_open_net_transfers = Convert-Number $baseline.day_open_net_transfers
            $state.day_locked = $state.day_locked -or ($baseline.day_locked -is [bool] -and $baseline.day_locked)
        } elseif (!$simulation) {
            try {
                $opening = Get-FlatDayOpen $Snapshot $dayStart $Balance $Transfers
                if ($opening) {
                    $state.day_open_equity = $opening.day_open_equity
                    $state.day_open_net_transfers = $opening.day_open_net_transfers
                } else {
                    Set-Check 'daily_loss' $false 'Overnight positions require an audited Beijing midnight equity baseline'
                }
            } catch {
                Set-Check 'daily_loss' $false 'Cannot verify Beijing midnight equity from the Gate ledger and fills'
            }
        }
    }
    if ($null -ne $state.day_open_equity) {
        $openingEquity = Convert-Number $state.day_open_equity
        if ($openingEquity -le 0) { throw 'Nonpositive day-opening equity' }
        $adjustedToday = $Equity - ($Transfers - (Convert-Number $state.day_open_net_transfers))
        $dayLoss = [Math]::Max([decimal]0, 1 - $adjustedToday / $openingEquity)
        $state.day_locked = $state.day_locked -or ($dayLoss -ge $dayLimit)
        Set-Check 'daily_loss' (!$state.day_locked) ('loss={0:P4}; limit < 3%; locked={1}' -f $dayLoss,$state.day_locked)
    }
    if (!($day -ceq [DateTimeOffset]::UtcNow.ToOffset($beijing).ToString('yyyy-MM-dd')) -or
        !(Test-FreshSnapshot $Captured)) { throw 'Snapshot expired before equity state commit' }
    $state.observed_at = $Captured
    Write-RiskState $state
}

$contractRules = @{}
$proposal = $null
$drill = $false
$proposalReadError = 'Proposal JSON could not be read'
try {
    $proposal = Read-JsonObject $ProposalPath
    if (!$Paper -and ($proposal.strategy -in 'C1','C5' -or $proposal.paper_mode -eq 'E1_REPLAY')) {
        $proposalReadError = 'C1/C5 E1 replay requires -Paper'
        throw $proposalReadError
    }
    $drillField = $proposal.PSObject.Properties['drill']
    $reserved = $proposal.signal_id -is [string] -and $proposal.signal_id.Trim() -match '^DRILL-'
    $drill = $proposal.drill -is [bool] -and $proposal.drill
    if (($drillField -and $proposal.drill -isnot [bool]) -or $reserved -ne $drill) {
        $proposalReadError = 'Drill proposals require boolean drill=true and a DRILL- signal_id'
        throw $proposalReadError
    }
    if ($drill -and (!$Paper -or $TestSnapshotPath -or $PaperTestDirectory -or $PaperFixturePath)) {
        $proposalReadError = 'Drill proposals require -Paper with the dedicated drill ledger'
        throw $proposalReadError
    }
} catch {
    Set-Check 'proposal' $false $proposalReadError
    'FAIL'
    $result | ConvertTo-Json -Depth 6
    exit 1
}
try {
    $contract = if ($proposal.contract -is [string]) { $proposal.contract.Trim().ToUpperInvariant() }
    $direction = if ($proposal.direction -is [string]) { $proposal.direction.Trim().ToUpperInvariant() }
    $entry = Get-ProposalNumber $proposal.entry
    $stop = Get-ProposalNumber $proposal.stop
    $target = Get-ProposalNumber $proposal.target
    $size = Get-ProposalNumber $proposal.size
    $leverage = Get-ProposalNumber $proposal.leverage
    $result.proposal = [ordered]@{ contract=$contract; direction=$direction; entry=$entry; stop=$stop; target=$target; size=$size; leverage=$leverage }
    if ($drill) {
        $result.drill = $true
        $result.proposal.drill = $true
        $result.proposal.drill_expires_at = $proposal.drill_expires_at
    }
    if ($Paper) {
        foreach ($field in 'signal_id','strategy','timeframe','bar_closed_at','trigger','atr','valid_until','paper_mode') {
            if ($proposal.PSObject.Properties[$field]) { $result.proposal[$field] = $proposal.$field }
        }
    }
    Set-Check 'proposal' ($contract -and $direction -in 'LONG','SHORT' -and $entry -gt 0) 'Contract, LONG/SHORT and positive entry required'
    Set-Check 'leverage' ($leverage -ge 1 -and $leverage -le 3) 'Allowed leverage 1x to 3x'
    $sign = if ($direction -eq 'LONG') { 1 } elseif ($direction -eq 'SHORT') { -1 } else { 0 }
    $stopOk = $sign -and $entry -gt 0 -and $stop -gt 0 -and ($sign * ($entry - $stop) -gt 0)
    $targetOk = $sign -and $entry -gt 0 -and $target -gt 0 -and ($sign * ($target - $entry) -gt 0)
    Set-Check 'stop_loss' $stopOk 'Positive stop required on the loss side of entry'
    Set-Check 'take_profit' $targetOk 'Positive target required on the profit side of entry'
    $pairs = Read-JsonObject (Join-Path $PSScriptRoot 'pairs.json')
    $pair = @($pairs.pairs | Where-Object { $_.contract -ceq $contract })
    $allowed = $contract -cin $approvedContracts -and $pair.Count -eq 1 -and $pair[0].enabled -is [bool] -and $pair[0].enabled
    $flowPaper = $Paper -and !$drill -and $proposal.strategy -ceq 'F4'
    $e1Paper = $Paper -and !$drill -and $proposal.strategy -cin 'C1','C5'
    if ($flowPaper) {
        $allowed = $contract -cin 'SOL_USDT','DOGE_USDT','XRP_USDT','PEPE_USDT','SUI_USDT','ADA_USDT','LINK_USDT','AVAX_USDT'
    }
    if ($e1Paper) {
        $allowed = $contract -cin 'BTC_USDT','ETH_USDT','SOL_USDT','DOGE_USDT','XRP_USDT','PEPE_USDT','BNB_USDT','SUI_USDT','ADA_USDT','LINK_USDT','AVAX_USDT','ZEC_USDT'
    }
    Set-Check 'whitelist' $allowed 'Contract must be enabled in the Gate USDT perpetual whitelist'
} catch { Set-Check 'proposal' $false 'Proposal or whitelist JSON could not be read' }

$lock = $null
$snapshotOk = $false
$accountError = 'Account snapshot or equity state is invalid'
try {
    if (($Paper -and $simulation) -or (!$Paper -and ($PaperTestDirectory -or $PaperFixturePath))) {
        throw 'Paper and test snapshot inputs cannot be mixed'
    }
    if (!$Paper) {
        $lock = [IO.File]::Open($stateLock, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    }
    $captured = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    if ($Paper) {
        $accountError = 'Paper snapshot could not be read'
        $options = @{ RiskSnapshot = $true }
        if ($drill) { $options.Drill = $true }
        if ($allowed) { $options.Contract = $contract }
        if (($flowPaper -or $e1Paper) -and $allowed) { $options.AuditProposalPath = $ProposalPath }
        if ($PaperTestDirectory) { $options.TestDirectory = $PaperTestDirectory }
        if ($PaperFixturePath) { $options.FixturePath = $PaperFixturePath }
        $json = & (Join-Path $PSScriptRoot 'paper_exec.ps1') @options
        if ($LASTEXITCODE -ne 0) { throw 'Paper snapshot unavailable' }
        $snapshot = ($json -join "`n") | ConvertFrom-Json
        $expectedAccount = if ($drill) { 'TEAM-PAPER-DRILL' } else { 'TEAM-PAPER' }
        if ($snapshot.account.user -cne $expectedAccount) { throw 'Incorrect paper account type' }
        $captured = [long](Convert-Number $snapshot.observed_at)
    } elseif ($simulation) {
        $snapshot = Read-JsonObject $TestSnapshotPath
        $timeValue = Convert-Number $snapshot.observed_at
        if ($timeValue -ne [Math]::Truncate($timeValue)) { throw 'Invalid snapshot timestamp' }
        $captured = [long]$timeValue
    } else {
        if (!$env:GATE_SECRET_FILE) {
            $accountError = 'GATE_SECRET_FILE is unavailable'
            throw 'Missing Gate credential reference'
        }
        $snapshot = [pscustomobject]@{
            account = Get-GateJson 'accounts'
            positions = @(Get-GatePages 'positions' 'holding=true')
            orders = @(Get-GatePages 'orders' 'status=open')
            trigger_orders = @(Get-GatePages 'price_orders' 'status=open')
            chase_orders = @(Get-GateChaseOrders)
        }
    }
    if (!(Test-FreshSnapshot $captured)) {
        $accountError = 'Snapshot is older than 60 seconds or has a future timestamp'
        throw 'Stale snapshot'
    }
    foreach ($collection in 'positions','orders','trigger_orders','chase_orders') {
        if ($snapshot.$collection -isnot [array]) { throw 'Missing exposure collection' }
    }
    $account = $snapshot.account
    $accountError = 'Gate account equity fields are missing or unsupported'
    if ($account.currency -cne 'USDT' -or (Convert-Number $account.margin_mode) -ne 0 -or
        (Convert-Number $account.history.cross_settle) -ne 0) { throw 'Unsupported margin account' }
    $balance = Convert-Number $account.total
    $equity = $balance + (Convert-Number $account.unrealised_pnl)
    $transfers = Convert-Number $account.history.dnw
    $result.snapshot_at = [DateTimeOffset]::FromUnixTimeSeconds($captured).ToString('o')
    $result.valid_until = [DateTimeOffset]::FromUnixTimeSeconds($captured + $maxAgeSeconds).ToString('o')
    if ($equity -le 0) { throw 'Nonpositive equity' }
    $accountError = 'Could not value every Gate position and active order'
    $positionNotional = Get-PositionNotional $snapshot.positions
    $orderNotional = Get-OrderNotional $snapshot
    if (!$localSnapshot) {
        # Re-read after the component queries to catch fills and transfers during collection.
        $accountError = 'Could not confirm the Gate account snapshot'
        $latest = Get-GateJson 'accounts'
        if ([string]$latest.user -cne [string]$account.user -or
            (Convert-Number $latest.total) -ne $balance -or
            (Convert-Number $latest.history.dnw) -ne $transfers -or
            (Convert-Number $latest.order_margin) -ne (Convert-Number $account.order_margin) -or
            (Convert-Number $latest.isolated_position_margin) -ne (Convert-Number $account.isolated_position_margin) -or
            (Convert-Number $latest.cross_initial_margin) -ne (Convert-Number $account.cross_initial_margin)) {
            $accountError = 'Gate account changed while the snapshot was being collected'
            throw 'Inconsistent snapshot'
        }
        $equity = [Math]::Min($equity, $balance + (Convert-Number $latest.unrealised_pnl))
    }
    if ($equity -le 0 -or !(Test-FreshSnapshot $captured)) { throw 'Invalid or stale equity' }
    $accountError = 'Could not validate or update the persistent equity state'
    if ($Paper) {
        $rules = Read-JsonObject (Join-Path $PSScriptRoot 'optimize\round4\v1_2\team_rules_r05.json')
        $riskLimit = Convert-Number $rules.risk.trade_risk_max
        $marketTime = Convert-Number $snapshot.paper_risk.market_time
        $barTime = Get-ProposalNumber $proposal.bar_closed_at
        $barOk = !$proposal.PSObject.Properties['bar_closed_at'] -or ($null -ne $barTime -and
            $barTime % 14400 -eq 0 -and $marketTime -ge $barTime -and $marketTime -lt ($barTime + 3600))
        $timeframeOk = $proposal.timeframe -is [string] -and $proposal.timeframe -ceq '4h'
        $drillOk = !$drill -or ($null -eq $proposal.trigger -and !$proposal.PSObject.Properties['bar_closed_at'] -and
            ($proposal.drill_expires_at -is [int] -or $proposal.drill_expires_at -is [long]) -and
            $marketTime -lt $proposal.drill_expires_at -and $proposal.drill_expires_at -le ($marketTime + 1800))
        if ($flowPaper -or $e1Paper) {
            $audit = if ($e1Paper) { $snapshot.paper_risk.e1_audit } else { $snapshot.paper_risk.f4_audit }
            $expectedMode = if ($e1Paper) { 'C1/C5' } else { 'F4' }
            Set-Check 'paper_strategy' ($snapshot.paper_risk.active_strategy -ceq $expectedMode -and
                $audit.pass -eq $true) $(if ($audit.detail) { $audit.detail } else { 'Paper strategy is inactive or proposal is ineligible' })
            $slotCap = 6
        } else {
            Set-Check 'paper_strategy' ($proposal.strategy -ceq $snapshot.paper_risk.active_strategy -and
            $direction -eq 'LONG' -and $timeframeOk -and $barOk -and $drillOk -and $contract -cin $rules.entry.eligible_contracts -and
            $proposal.signal_id -is [string] -and $proposal.signal_id.Trim().Length -gt 0 -and
            $proposal.signal_id.Trim().Length -le 160) `
            'Current v1.2 strategy, long 4h, fresh signal window and frozen contract universe required'
            $slotCap = Convert-Number $rules.risk.max_open_positions
        }
        $openPositions = Convert-Number $snapshot.paper_risk.open_positions
        $directionalCap = $equity * (Convert-Number $rules.risk.max_directional_risk)
        $directionalRoom = $directionalCap - (Convert-Number $snapshot.paper_risk.long_risk)
        Set-Check 'position_limit' ($openPositions -ge 0 -and $openPositions -lt $slotCap) `
            ('Open or reserved={0}; new total must be <= {1}' -f $openPositions,$slotCap)
        Set-Check 'stock_session' ($contract -notin 'NVDA_USDT','AAPL_USDT','QQQ_USDT' -or $snapshot.paper_risk.stock_open -eq $true) `
            'US stock contracts require the regular session'
        $paperDay = Convert-Number $snapshot.paper_risk.day_open_equity
        $paperPeak = Convert-Number $snapshot.paper_risk.peak_equity
        if ($paperDay -le 0 -or $paperPeak -lt $equity -or $snapshot.paper_risk.day_locked -isnot [bool] -or
            $snapshot.paper_risk.drawdown_locked -isnot [bool]) { throw 'Invalid paper equity state' }
        $paperLoss = [Math]::Max([decimal]0, 1 - $equity / $paperDay)
        $paperDD = [Math]::Max([decimal]0, 1 - $equity / $paperPeak)
        Set-PaperThreshold 'daily_loss' (!$snapshot.paper_risk.day_locked -and $paperLoss -lt $dayLimit) ('Paper daily loss={0:P4}' -f $paperLoss)
        Set-PaperThreshold 'drawdown' (!$snapshot.paper_risk.drawdown_locked -and $paperDD -lt $drawdownLimit) ('Paper drawdown={0:P4}' -f $paperDD)
    } else { Update-EquityChecks $snapshot $captured $equity $balance $transfers }
    $snapshotOk = $true
    $source = if ($Paper) { 'team paper' } else { 'Gate USDT' }
    Set-Check 'account_snapshot' $true ('Fresh {0} snapshot; equity={1} USDT' -f $source,$equity)
} catch { Set-Check 'account_snapshot' $false $accountError }
finally { if ($lock) { $lock.Dispose() } }

try {
    if (($flowPaper -or $e1Paper) -and $allowed) {
        $audit = if ($e1Paper) { $snapshot.paper_risk.e1_audit } else { $snapshot.paper_risk.f4_audit }
        $pass = $snapshotOk -and $audit.pass -eq $true
        $detail = if ($audit.detail) { $audit.detail } else { 'Paper strategy validation unavailable' }
        foreach ($check in 'contract_spec','order_size','paper_entry','total_exposure','trade_risk','directional_risk') {
            Set-Check $check $pass $detail
        }
        if ($e1Paper) {
            $assessment = $audit.reward_risk
            if ($assessment.status -cin 'PASS','WARN','FAIL') {
                $checks['net_reward_risk'] = $assessment
            } else {
                Set-Check 'net_reward_risk' $false 'C1/C5 E1 net reward/risk and forward statistics unavailable'
            }
        } else {
            Set-Check 'net_reward_risk' $pass $detail
        }
    } elseif ($allowed) {
        $spec = Get-ContractRule $contract
        $step = Convert-Number $pair[0].order_size_step
        $minSize = Convert-Number $spec.order_size_min
        $maxSize = Convert-Number $spec.order_size_max
        $multiplier = Convert-Number $spec.quanto_multiplier
        $tick = Convert-Number $spec.order_price_round
        $mark = Convert-Number $spec.mark_price
        $specOk = $spec.status -ceq 'trading' -and $spec.in_delisting -is [bool] -and !$spec.in_delisting -and
            $spec.is_pre_market -is [bool] -and !$spec.is_pre_market -and
            $spec.enable_decimal -is [bool] -and $spec.enable_decimal -eq $pair[0].enable_decimal -and
            $minSize -eq (Convert-Number $pair[0].order_size_min) -and $minSize -gt 0 -and $maxSize -ge $minSize -and
            $multiplier -eq (Convert-Number $pair[0].quanto_multiplier) -and $multiplier -gt 0 -and
            $tick -eq (Convert-Number $pair[0].order_price_round) -and $tick -gt 0 -and $step -gt 0 -and $mark -gt 0
        if ($Paper -and $contract -cin $rules.entry.eligible_contracts) {
            $frozen = $rules.quantity_lots.$contract
            $specOk = $specOk -and $step -eq (Convert-Number $frozen.order_size_step) -and
                $minSize -eq (Convert-Number $frozen.order_size_min) -and $spec.enable_decimal -eq $frozen.enable_decimal -and
                $tick -eq (Convert-Number $frozen.order_price_round) -and $multiplier -eq (Convert-Number $frozen.quanto_multiplier)
        }
        $pricesAligned = $entry -gt 0 -and $entry % $tick -eq 0 -and
            ($null -eq $stop -or $stop % $tick -eq 0) -and ($null -eq $target -or $target % $tick -eq 0)
        Set-Check 'contract_spec' ($specOk -and $pricesAligned) 'Current trading state and contract settings must match whitelist; prices must align to tick'
        Set-Check 'order_size' ($size -ge $minSize -and $size -le $maxSize -and $size % $step -eq 0) `
            ('Min {0}; max {1}; step {2} contracts' -f $minSize,$maxSize,$step)
        if ($specOk -and $sign -and $entry -gt 0) {
            $references = @($entry)
            if ($Paper) {
                $reference = if ($null -ne $proposal.trigger) { Get-ProposalNumber $proposal.trigger.price }
                    else { Convert-Number $spec.last_price }
                $referenceOk = $reference -gt 0 -and $stopOk -and $targetOk -and
                    $sign * ($reference - $stop) -gt 0 -and $sign * ($target - $reference) -gt 0 -and
                    ($null -eq $proposal.trigger -or ($proposal.trigger.operator -cin 'GTE','LTE' -and $reference % $tick -eq 0))
                Set-Check 'paper_entry' $referenceOk 'Public quote or trigger must be between stop and target; triggers must align to tick'
                if ($referenceOk) { $references += $reference }
            }
            $entryFill = $entry * (1 + $sign * $slippage)
            $notionalPerLot = [Math]::Max($mark, [Math]::Max($entry, $entryFill)) * $multiplier
            if ($Paper) {
                $fee = [Math]::Max([decimal]0.00075, (Convert-Number $spec.taker_fee_rate))
                $notionalPerLot = [decimal]0
                foreach ($refPrice in $references) {
                    $refFill = $refPrice * (1 + $sign * $slippage)
                    $drag = ([Math]::Max([decimal]0, $sign * ($refFill - $mark)) + $refFill * $fee) * $multiplier
                    $nominal = [Math]::Max($mark, [Math]::Max($refPrice, $refFill)) * $multiplier
                    $notionalPerLot = [Math]::Max($notionalPerLot, $nominal + $exposureLimit * $drag)
                }
            }
            if ($snapshotOk) {
                $exposureCap = $exposureLimit * $equity
                $proposedNotional = if ($size -gt 0) { $size * $notionalPerLot }
                $exposure = $positionNotional + $orderNotional + $proposedNotional
                Set-Check 'total_exposure' ($size -gt 0 -and $exposure -le $exposureCap) `
                    ('Total={0}; positions={1}; orders={2}; proposal={3}; max={4} USDT' -f $exposure,$positionNotional,$orderNotional,$proposedNotional,$exposureCap)
            }
        }
        if ($specOk -and $stopOk) {
            $fee = [Math]::Max([decimal]0.00075, (Convert-Number $spec.taker_fee_rate))
            $stopFill = $stop * (1 - $sign * $slippage)
            $riskPerLot = [decimal]0
            $rr = [decimal]::MaxValue
            foreach ($refPrice in $references) {
                $refFill = $refPrice * (1 + $sign * $slippage)
                $loss = ($sign * ($refFill - $stopFill) + $fee * ($refFill + $stopFill)) * $multiplier
                $riskPerLot = [Math]::Max($riskPerLot, $loss)
                if ($targetOk) {
                    $targetFill = $target * (1 - $sign * $slippage)
                    $reward = ($sign * ($targetFill - $refFill) - $fee * ($refFill + $targetFill)) * $multiplier
                    $rr = [Math]::Min($rr, $reward / $loss)
                }
            }
            if ($targetOk) {
                Set-Check 'net_reward_risk' ($rr -ge 2) ('Net reward/risk={0:F6}; minimum 2' -f $rr)
            }
            if ($snapshotOk) {
                $riskCap = $riskLimit * $equity
                $risk = if ($size -gt 0) { $size * $riskPerLot }
                Set-Check 'trade_risk' ($size -gt 0 -and $risk -le $riskCap) ('Loss={0} USDT; max={1} USDT; fee={2:P4}; slippage per leg={3:P4}' -f $risk,$riskCap,$fee,$slippage)
                if ($Paper) {
                    Set-Check 'directional_risk' ($size -gt 0 -and $risk -le $directionalRoom) `
                        ('Original same-direction risk plus proposal={0} USDT; max={1} USDT' -f ($directionalCap - $directionalRoom + $risk),$directionalCap)
                    $riskCap = [Math]::Min($riskCap, $directionalRoom)
                }
                $capacity = [Math]::Min($riskCap / $riskPerLot, ($exposureCap - $positionNotional - $orderNotional) / $notionalPerLot)
                $suggestion = [Math]::Floor([Math]::Min($capacity, $maxSize) / $step) * $step
                $blocking = @($checks.Keys | Where-Object {
                    $_ -notin 'order_size','trade_risk','total_exposure','directional_risk' -and $checks[$_].status -notin $passingStatuses
                })
                if ($suggestion -ge $minSize -and !$blocking.Count) { $result.suggested_size = $suggestion }
            }
        }
    }
} catch { Set-Check 'contract_spec' $false 'Live Gate contract data or proposal arithmetic unavailable' }

if ($snapshotOk -and (!(Test-FreshSnapshot $captured) -or
    [DateTimeOffset]::FromUnixTimeSeconds($captured).ToOffset($beijing).Date -ne [DateTimeOffset]::UtcNow.ToOffset($beijing).Date)) {
    Set-Check 'account_snapshot' $false 'Snapshot expired during evaluation'
    $result.suggested_size = 0
}
if (!@($checks.Values | Where-Object { $_.status -notin $passingStatuses }).Count) { $result.result = 'PASS' }
$result.result
$result | ConvertTo-Json -Depth 6
if ($result.result -eq 'PASS') { exit 0 }
exit 1
