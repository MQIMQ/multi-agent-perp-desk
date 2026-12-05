"""Run the isolated Windows PowerShell 5.1 paper order acceptance test."""
import argparse
import csv
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from gate_paper_3m import CST, FOUR, HOUR, ROOT, get_specs
from gate_team_paper import ACTIVE_STRATEGY, LEGACY_BREAKOUT, new_account


def main(output):
    reports = []
    warnings = []
    trailing = []

    def run(label, name, *args, gate_result=False, expected=0, log=None, command=None, env=None):
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
             *(['-Command', command] if command else ['-File', str(ROOT / name), *map(str, args)])],
            capture_output=True, encoding='utf-8', timeout=25, env=env,
        )
        (reports if log is None else log).append(f'{label} EXIT_CODE={result.returncode}\n{result.stdout}')
        if result.returncode != expected:
            raise AssertionError(f'{label}: {result.stdout} {result.stderr}')
        print(f'{label} EXIT_CODE={result.returncode}', flush=True)
        output = result.stdout.strip()
        if gate_result:
            marker, output = output.split('\n', 1)
            assert marker == ('PASS' if expected == 0 else 'FAIL')
        return json.loads(output)

    with TemporaryDirectory(prefix='gate-team-paper-') as temp:
        root = Path(temp)
        path, market = root / 'proposal.json', root / 'market.json'
        now = int(datetime.now(CST).timestamp()) // HOUR * HOUR - 2 * HOUR
        c = 'BTC_USDT'
        spec = {**get_specs()[c], 'name': c, 'mark_price': '60000',
                'market_order_slip_ratio': '0.01', 'order_price_deviate': '0.03'}

        def fixture(when, price, row=None, four_bars=None):
            market.write_text(json.dumps({
                'now': when, 'specs': {c: spec},
                'quotes': {c: {'last': price, 'mark_price': price}},
                'candles': {c: [row], f'mark_{c}': [row]} if row else {},
                'candles_4h': {c: four_bars} if four_bars else {},
            }), encoding='utf-8')

        boundary = now - now % FOUR
        fixture(boundary + 300, '60000')
        data = json.loads(market.read_text(encoding='utf-8'))
        data['candles'] = {f'mark_{c}': [[boundary - HOUR, 60000, 60100, 59900, 60000, 100]]}
        data['funding'] = {c: [{'t': boundary - HOUR, 'r': '0.0001'}]}
        market.write_text(json.dumps(data), encoding='utf-8')
        scan = r'''
$ErrorActionPreference = 'Stop'
. $env:TEAM_TEST_SCANNER
$slot = [long]$env:TEAM_TEST_SLOT
$day = $slot - ($slot % 86400)
$dir = $env:TEAM_TEST_ROOT
$synthetic = @{}
foreach ($contract in $swingContracts) {
    $daily = @(for ($i = 120; $i -ge 1; $i--) {
        $c = if ($contract -eq 'ETH_USDT') { 60000 + $i * 10 } else { 60000 - $i * 10 }
        [pscustomobject]@{ t=($day - $i * 86400); c=$c }
    })
    $history = @(for ($i = 241; $i -ge 1; $i--) {
        $c = if ($i -ne 1) { 59800 } elseif ($contract -eq 'SOL_USDT') { 59600 }
             elseif ($contract -eq 'XAU_USDT') { 59900 } else { 60000 }
        [pscustomobject]@{ t=($slot - $i * 14400); o=$c; h=($c + 100); l=($c - 100); c=$c }
    })
    $hour = @{}; $hour[$slot] = @{ o = 60000 }
    $synthetic[$contract] = @{ Daily=$daily; H4=$history; Features=@{}; Hours=$hour }
}
$inputs = @(Get-TeamSignalInputs $synthetic $slot)
if ($inputs.Count -ne 1 -or $inputs[0].contract -ne 'BTC_USDT' -or
    @(Get-TeamSignalInputs $synthetic ($slot + 3600)).Count -ne 0) { throw 'Incorrect breakout or UTC trend selection' }
$state = [pscustomobject]@{ last_slot=$slot; observed_at=($slot + 300) }
$plans = @(Get-TeamPaperPlans $inputs (Join-Path $dir 'signal-ledger') (Join-Path $dir 'market.json'))
$textFile = Join-Path $dir 'swing_signals_now.txt'
$jsonFile = Join-Path $dir 'signals_now.json'
Write-TeamSignalReports $state $plans $textFile $jsonFile ($slot + 300)
if ([IO.File]::ReadLines($textFile) | Select-Object -First 1 | Where-Object { $_ -ne 'SIGNAL' }) { throw 'Missing signal marker' }
[IO.File]::ReadAllText($jsonFile)
'''
        plans = run('signal_from_closed_candles', None, command=scan, env={**os.environ,
                    'TEAM_TEST_SCANNER': str(ROOT / 'gate_swing_paper.ps1'),
                    'TEAM_TEST_SLOT': str(boundary), 'TEAM_TEST_ROOT': str(root)})
        assert len(plans) == 1
        planned = plans[0]
        assert planned['strategy'] == ACTIVE_STRATEGY and planned['bar_closed_at'] == boundary
        assert planned['direction'] == 'LONG' and planned['timeframe'] == '4h'
        assert Decimal(planned['entry']) == 60000 and Decimal(planned['size']) > 0
        signal_book = root / 'signal-ledger'
        signal_args = ('-TestDirectory', signal_book, '-FixturePath', market)
        signal_audit = ('-Paper', '-ProposalPath', path, '-PaperTestDirectory', signal_book,
                        '-PaperFixturePath', market)
        path.write_text(json.dumps(planned), encoding='utf-8')
        approved = run('generated_proposal_approved', 'gate_risk_check.ps1', *signal_audit, gate_result=True)
        assert approved['checks']['trade_risk']['status'] == 'PASS'
        lot_step = Decimal(get_specs()[c]['order_size_step'])
        oversized = {**planned, 'size': str(Decimal(planned['size']) + lot_step), 'approval_version': 'SIM-DENIED'}
        path.write_text(json.dumps(oversized), encoding='utf-8')
        denied = run('generated_proposal_denied', 'gate_risk_check.ps1', *signal_audit,
                     gate_result=True, expected=1)
        assert denied['checks']['trade_risk']['status'] == 'FAIL'
        def risk_amounts(report):
            detail = report['checks']['trade_risk']['detail']
            loss, cap, _ = detail.split('; ', 2)
            return Decimal(loss.split('=')[1].split()[0]), Decimal(cap.split('=')[1].split()[0])
        safe_loss, cap = risk_amounts(approved)
        denied_loss, denied_cap = risk_amounts(denied)
        assert cap == denied_cap == Decimal(33) * Decimal('.005')
        assert safe_loss <= cap < denied_loss <= Decimal(33) * Decimal('.01')
        run('execution_refuses_denied_proposal', 'paper_exec.ps1', '-ProposalPath', path, *signal_args, expected=1)
        path.write_text(json.dumps({**planned, 'approval_version': 'SIM-APPROVED-V1.2'}), encoding='utf-8')
        generated_fill = run('generated_proposal_filled', 'paper_exec.ps1', '-ProposalPath', path, *signal_args)
        assert generated_fill['status'] == 'FILLED'
        fixture(boundary + HOUR, '60000', [boundary, 60000, 60050, 59950, 60000, 100])
        run('generated_position_managed', 'paper_exec.ps1', '-Manage', *signal_args)
        fixture(boundary + 2 * HOUR, '59000', [boundary + HOUR, 60000, 60000, 59000, 59000, 100])
        r = run('generated_position_stopped', 'paper_exec.ps1', '-Manage', *signal_args)
        with (signal_book / 'trades.csv').open(encoding='utf-8-sig', newline='') as stream:
            trade, = csv.DictReader(stream)
        stop, = (signal_book / 'stops_to_review.txt').read_text(encoding='utf-8').splitlines()
        assert not r['positions'] and not r['conditional_orders']
        assert trade['order_id'] == json.loads(stop)['order_id'] == generated_fill['order_id']
        assert Decimal(r['cash']) == Decimal(33) + Decimal(trade['net_usdt'])
        reports.append('generated_trade_reconciled EXIT_CODE=0\n' + stop)
        print('generated_trade_reconciled EXIT_CODE=0', flush=True)
        for name, overrides in (('short', {'direction': 'SHORT', 'stop': '60600', 'target': '57600'}),
                                ('15m', {'timeframe': '15m'}), ('no_timeframe', {'timeframe': None}),
                                ('expired', {'bar_closed_at': boundary - FOUR})):
            fixture(boundary + 300, '60000')
            path.write_text(json.dumps({**planned, **overrides, 'size': '1'}), encoding='utf-8')
            invalid = run(f'paper_{name}_audit', 'gate_risk_check.ps1', '-Paper', '-ProposalPath', path,
                          '-PaperTestDirectory', root / 'invalid', '-PaperFixturePath', market,
                          gate_result=True, expected=1)
            assert invalid['checks']['paper_strategy']['status'] == 'FAIL'

        p = dict(contract=c, direction='LONG', entry='60000', stop='59400',
                 target='62400', size='2', leverage='2', timeframe='4h', signal_id='TEST-TEAM-STOP',
                 approval_version='SIM-E2E-1', strategy=ACTIVE_STRATEGY)
        path.write_text(json.dumps(p), encoding='utf-8')
        fixture(now, '60000')
        book = root / 'ledger'
        fixture_args = ('-TestDirectory', book, '-FixturePath', market)
        r = run('risk_check_paper', 'gate_risk_check.ps1', '-Paper', '-ProposalPath', path,
                '-PaperTestDirectory', book, '-PaperFixturePath', market, gate_result=True)
        assert r['paper'] and r['result'] == 'PASS'
        fill = run('paper_exec_fill', 'paper_exec.ps1', '-ProposalPath', path, *fixture_args)
        assert fill['status'] == 'FILLED' and fill['fill_price'] == '60012.0000'
        assert len(fill['protection_orders']) == 2 and all(o['reduce_only'] for o in fill['protection_orders'])
        duplicate = run('paper_exec_duplicate', 'paper_exec.ps1', '-ProposalPath', path, *fixture_args)
        assert duplicate['duplicate'] and duplicate['order_id'] == fill['order_id']
        fixture(now + HOUR, '59200', [now, 60000, 60500, 59000, 59200, 100])
        state = run('paper_exec_manage_stop', 'paper_exec.ps1', '-Manage', *fixture_args)
        stopped = book / 'stops_to_review.txt'
        stops = stopped.read_text(encoding='utf-8').splitlines()
        assert not state['positions'] and not state['conditional_orders'] and len(stops) == 1
        stop = json.loads(stops[0])
        assert stop['exit_reason'] == 'STOP_LOSS' and stop['order_id'] == fill['order_id']
        reports.append('stops_to_review EXIT_CODE=0\n' + stops[0])
        run('hourly_retry', 'paper_exec.ps1', '-Manage', *fixture_args)
        assert stopped.read_text(encoding='utf-8').splitlines() == stops

        fixture_args = ('-TestDirectory', root / 'trigger-ledger', '-FixturePath', market)
        p.update(signal_id='TEST-TEAM-TRIGGER', trigger={'operator': 'GTE', 'price': '60100'})
        path.write_text(json.dumps(p), encoding='utf-8')
        fixture(now, '60000')
        pending = run('conditional_order', 'paper_exec.ps1', '-ProposalPath', path, *fixture_args)
        assert pending['status'] == 'PENDING'
        fixture(now + HOUR, '60100', [now, 60000, 60200, 59900, 60100, 100])
        state = run('conditional_fill', 'paper_exec.ps1', '-Manage', *fixture_args)
        assert state['orders'][pending['order_id']]['status'] == 'FILLED'
        assert len(state['conditional_orders']) == 2
        r = run('manual_paper_close', 'paper_exec.ps1', '-Close', c, *fixture_args)
        assert len(r['closed']) == 1

        # Seed loss only in the temporary book, then exercise the normal entry points.
        warning_book = root / 'warnings'
        warning_book.mkdir()
        state_path = warning_book / 'account.json'
        state = new_account(now)
        state.update(cash='31.90', equity='31.90')
        state_path.write_text(json.dumps(state), encoding='utf-8')
        fixture(now, '60000')
        p['signal_id'] = 'TEST-DAILY-ADVISORY'
        del p['trigger']
        path.write_text(json.dumps(p), encoding='utf-8')
        args = ('-TestDirectory', warning_book, '-FixturePath', market)
        risk_args = ('-Paper', '-ProposalPath', path, '-PaperTestDirectory', warning_book,
                     '-PaperFixturePath', market)
        r = run('paper_daily_limit_audit', 'gate_risk_check.ps1', *risk_args,
                gate_result=True, log=warnings)
        assert r['checks']['daily_loss']['status'] == 'WARN'
        assert '实盘会拦' in r['checks']['daily_loss']['detail']
        assert r['checks']['drawdown']['status'] == 'PASS' and r['suggested_size'] > 0
        filled = run('paper_entry_after_daily_loss', 'paper_exec.ps1', '-ProposalPath',
                     path, *args, log=warnings)
        assert filled['status'] == 'FILLED'

        state = json.loads(state_path.read_text(encoding='utf-8'))
        state['cash'] = '29.0'
        state_path.write_text(json.dumps(state), encoding='utf-8')
        r = run('paper_drawdown_audit', 'gate_risk_check.ps1', *risk_args,
                gate_result=True, log=warnings)
        assert r['checks']['drawdown']['status'] == 'WARN'
        assert '实盘会全平' in r['checks']['drawdown']['detail']
        r = run('paper_status_after_drawdown', 'paper_exec.ps1', '-Status', *args, log=warnings)
        assert r['drawdown_live_action'] == '实盘会全平'
        assert filled['order_id'] in r['positions'] and len(r['conditional_orders']) == 2
        p['signal_id'] = 'TEST-DRAWDOWN-ADVISORY'
        path.write_text(json.dumps(p), encoding='utf-8')
        after_drawdown = run('paper_entry_after_drawdown', 'paper_exec.ps1', '-ProposalPath',
                             path, *args, log=warnings)
        assert after_drawdown['status'] == 'FILLED'
        p['signal_id'] = 'TEST-THIRD-POSITION'
        path.write_text(json.dumps(p), encoding='utf-8')
        too_many = run('paper_third_position_audit', 'gate_risk_check.ps1', *risk_args,
                       gate_result=True, expected=1, log=warnings)
        assert too_many['checks']['position_limit']['status'] == 'FAIL'
        run('paper_third_position_execution', 'paper_exec.ps1', '-ProposalPath', path, *args,
            expected=1, log=warnings)
        rows = (warning_book / 'lock_events.txt').read_text(encoding='utf-8').splitlines()
        assert [json.loads(line)['kind'] for line in rows] == ['DAILY_LOSS', 'DRAWDOWN']
        assert [json.loads(line) for line in rows] == r['would_lock']
        warnings.append('would_lock ledger and log\n' + '\n'.join(rows))

        # A legacy long can exceed current directional headroom after equity falls.
        directional_book = root / 'directional'
        directional_book.mkdir()
        legacy = {**state['positions'][filled['order_id']], 'strategy': LEGACY_BREAKOUT}
        legacy_order = {**state['orders'][filled['order_id']], 'strategy': LEGACY_BREAKOUT, 'stop': '51000'}
        directional = new_account(now)
        directional.update(positions={filled['order_id']: legacy}, orders={filled['order_id']: legacy_order})
        (directional_book / 'account.json').write_text(json.dumps(directional), encoding='utf-8')
        p['signal_id'] = 'TEST-DIRECTIONAL-CAP'
        path.write_text(json.dumps(p), encoding='utf-8')
        directional_report = run('paper_directional_risk_audit', 'gate_risk_check.ps1', '-Paper', '-ProposalPath', path,
                                 '-PaperTestDirectory', directional_book, '-PaperFixturePath', market,
                                 gate_result=True, expected=1, log=warnings)
        assert directional_report['checks']['position_limit']['status'] == 'PASS'
        assert directional_report['checks']['trade_risk']['status'] == 'PASS'
        assert directional_report['checks']['directional_risk']['status'] == 'FAIL'
        blocked = run('paper_directional_risk_execution', 'paper_exec.ps1', '-ProposalPath', path,
                      '-TestDirectory', directional_book, '-FixturePath', market, expected=1, log=warnings)
        assert 'directional risk' in blocked['detail']

        p['size'] = '100'
        path.write_text(json.dumps(p), encoding='utf-8')
        r = run('paper_hard_limits_still_block', 'gate_risk_check.ps1', *risk_args,
                gate_result=True, expected=1, log=warnings)
        assert r['checks']['daily_loss']['status'] == 'WARN'
        assert r['checks']['total_exposure']['status'] == 'FAIL'

        p['size'] = '2'
        path.write_text(json.dumps(p), encoding='utf-8')
        snap, anchor = root / 'strict_snapshot.json', root / 'strict_baseline.json'
        snap.write_text(json.dumps(dict(observed_at=int(datetime.now(CST).timestamp()),
            account=dict(user='TEST-STRICT', currency='USDT', margin_mode=0, total='31.90',
                         unrealised_pnl='0', history=dict(dnw='0', cross_settle='0')),
            positions=[], orders=[], trigger_orders=[], chase_orders=[], contracts={c: spec})), encoding='utf-8')
        anchor.write_text(json.dumps(dict(account_id='TEST-STRICT', peak_equity=33,
            peak_net_transfers=0, day=datetime.now(CST).date().isoformat(), day_open_equity=33,
            day_open_net_transfers=0)), encoding='utf-8')
        r = run('non_paper_daily_limit_still_blocks', 'gate_risk_check.ps1', '-ProposalPath',
                path, '-TestSnapshotPath', snap, '-BaselinePath', anchor,
                gate_result=True, expected=1, log=warnings)
        assert not r['paper'] and r['checks']['daily_loss']['status'] == 'FAIL'

        p.update(signal_id='TEST-SHADOW-ENTRY', strategy='swing_pullback_v1')
        path.write_text(json.dumps(p), encoding='utf-8')
        r = run('pullback_entry_rejected', 'paper_exec.ps1', '-ProposalPath', path,
                '-TestDirectory', root / 'shadow-book', '-FixturePath', market,
                expected=1, log=trailing)
        assert f'require {ACTIVE_STRATEGY}' in r['detail']

        boundary = now - now % FOUR
        for direction, side in (('LONG', 1), ('SHORT', -1)):
            final_price = 60000 + side * 1000
            initial_stop = 60000 - side * 600
            target = 60000 + side * 2400
            new_stop = final_price - side * 600
            p.update(direction='LONG', signal_id=f'TEST-TRAIL-{direction}',
                     strategy=ACTIVE_STRATEGY, stop='59400', target='62400')
            path.write_text(json.dumps(p), encoding='utf-8')
            args = ('-TestDirectory', root / direction, '-FixturePath', market)
            opened = boundary - HOUR + 300
            fixture(opened, '60000')
            r = run(f'{direction}_entry', 'paper_exec.ps1', '-ProposalPath', path, *args, log=trailing)
            order_id = r['order_id']
            old = next(o for o in r['protection_orders'] if o['type'] == 'STOP_LOSS')
            if side == -1:
                # Model an existing v1 position across the switch, with its original protection.
                ledger = root / direction / 'account.json'
                account = json.loads(ledger.read_text(encoding='utf-8'))
                for row in (account['positions'][order_id], account['orders'][order_id]):
                    row.update(direction='SHORT', strategy=LEGACY_BREAKOUT, stop=str(initial_stop), target=str(target))
                account['positions'][order_id].update(side=-1, entry_price='59988', extreme='59988')
                ledger.write_text(json.dumps(account), encoding='utf-8')
            else:
                assert Decimal(old['price']) == initial_stop
            # True range stays at 200; v1.2 loads the full breakout window for the opposite exit.
            four = []
            for i in range(241):
                price = final_price - side * (240 - i) * 10
                four.append([boundary - (241 - i) * FOUR, price, price + 100, price - 100, price, 100])
            # The adverse wick predates a possible late fill. Only the close can update the trail.
            fixture(boundary, str(final_price), [boundary - HOUR, 60000, 61100, 58900, final_price, 100], four)
            r = run(f'{direction}_manage_trail', 'paper_exec.ps1', '-Manage', *args, log=trailing)
            assert Decimal(r['positions'][order_id]['stop']) == new_stop
            stop_order = next(o for o in r['conditional_orders'] if o['type'] == 'STOP_LOSS')
            assert stop_order['order_id'] == old['order_id'] and stop_order['reduce_only']
            assert Decimal(stop_order['price']) == new_stop
            take = next(o for o in r['conditional_orders'] if o['type'] == 'TAKE_PROFIT')
            assert Decimal(take['price']) == target
            trailing.append(f'{direction}: ATR=200 stop {initial_stop} -> {new_stop}, take profit={target}')
            bar = ([boundary, 60500, 60600, 60300, new_stop, 100] if side == 1 else
                   [boundary, 59500, 59700, 59400, new_stop, 100])
            fixture(boundary + HOUR, str(new_stop), bar)
            r = run(f'{direction}_trail_stop_hit', 'paper_exec.ps1', '-Manage', *args, log=trailing)
            trade = json.loads(((root / direction) / 'stops_to_review.txt').read_text(encoding='utf-8'))
            assert trade['exit_reason'] == 'STOP_LOSS' and not r['positions'] and not r['conditional_orders']
            assert Decimal(trade['exit_price']) == Decimal(new_stop) * (1 - side * Decimal('0.0002'))
            trailing.append(json.dumps(trade))

    assert not root.exists()
    output.write_text('\n'.join(reports + warnings + trailing), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'optimize' / 'round4' / 'v1_2' / 'team_e2e.txt')
    main(parser.parse_args().output)
