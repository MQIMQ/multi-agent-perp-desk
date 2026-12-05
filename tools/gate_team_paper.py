"""Team paper ledger and hourly execution. Uses only public Gate GETs."""
import argparse
from contextlib import contextmanager
import csv
from datetime import datetime
from decimal import Decimal
import hashlib
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from ipaddress import ip_address
import json
import msvcrt
from pathlib import Path
import sys
from urllib.parse import urlsplit
from uuid import uuid4

import gate_strategy_research as gate
import gate_team_e1 as e1
import gate_team_f4 as f4
from gate_paper_3m import CST, D, HOUR, FOUR, ROOT, get_specs, round_tick, stock_open

HOME = ROOT / 'team_paper'
DRILL = HOME / 'drill'
CASH = D(33)
SLIP = D(gate.SLIP)
MAKER_TARGET_FEE = D('.0002')
LEGACY_BREAKOUT = 'breakout40_v1'
ACTIVE_STRATEGY = 'breakout40_v1_2'
TEAM_MODES = (f4.STRATEGY, e1.MODE)
E1_EXTRA_SPECS = {
    'BNB_USDT': dict(quanto_multiplier='0.001', order_price_round='0.05', enable_decimal=False),
    'ZEC_USDT': dict(quanto_multiplier='0.01', order_price_round='0.01', enable_decimal=False),
}
TRADE_COLUMNS = ('order_id', 'trade_status', 'signal_id', 'approval_version', 'strategy', 'contract',
                 'direction', 'opened_at', 'closed_at', 'size', 'entry_price',
                 'exit_price', 'fees_usdt', 'funding_usdt', 'net_usdt', 'exit_reason',
                 'e1_reference_entry_at', 'e1_recorded_exit_at')
EQUITY_COLUMNS = ('at', 'equity', 'day_open_equity', 'peak_equity', 'day_locked', 'drawdown_locked')


def timestamp(t):
    return datetime.fromtimestamp(t, CST).isoformat()


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'), parse_float=Decimal)


RULES = load(ROOT / 'optimize' / 'round4' / 'v1_2' / 'team_rules_r05.json')


def json_text(data):
    return json.dumps(data, ensure_ascii=True, indent=2, default=str)


def write(path, callback, encoding='utf-8'):
    temp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temp.open('w', encoding=encoding, newline='') as stream:
            callback(stream)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def csv_write(path, fields, rows):
    def save(stream):
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)
    write(path, save, 'utf-8-sig')


@contextmanager
def locked(directory, wait=False):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'account.lock').open('a+b') as file:
        file.seek(0)
        try:
            # A wake can arrive just before the publishing cycle releases the paper ledger.
            mode = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK
            msvcrt.locking(file.fileno(), mode, 1)
        except OSError as exc:
            raise ValueError('Paper account is busy; retry') from exc
        try:
            yield
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


class Market:
    def __init__(self, fixture=None):
        self.fixture = fixture
        self.use_e1_quotes = False
        self.now = int(fixture['now'] if fixture else datetime.now(CST).timestamp())
        self.quoted_at = int(datetime.now(CST).timestamp())
        self.whitelist = get_specs()
        self.specs = {}
        self.quotes = {}
        if fixture:
            self.specs, self.quotes = fixture['specs'], fixture['quotes']

    def refresh(self, contracts):
        if not contracts:
            return
        if not self.fixture:
            get = f4.get if self.use_e1_quotes or any(c in f4.UNIVERSE for c in contracts) else gate.get
            self.specs = {x['name']: x for x in get('contracts') if x['name'] in contracts}
            self.quoted_at = int(datetime.now(CST).timestamp())
            self.quotes = {x['contract']: x for x in get('tickers') if x['contract'] in contracts}
        for contract in contracts:
            self.price(contract)
            self.price(contract, 'mark_price')
            self.rule(contract)

    def include_f4(self):
        self.whitelist.update(f4.specs())

    def include_e1(self):
        self.use_e1_quotes = True
        self.include_f4()
        self.whitelist.update({
            c: dict(enabled=True, order_size_min='1', order_size_step='1', **fields)
            for c, fields in E1_EXTRA_SPECS.items()
        })

    def f4_candles(self, contract, start, end, interval='15m'):
        seconds = {'4h': FOUR, '15m': f4.BAR, '1m': 60}[interval]
        key = 'candles_' + interval
        if self.fixture:
            rows = self.fixture.get(key, {}).get(contract, [])
        else:
            rows = []
            for begin in range(start, end, 1400 * seconds):
                data = f4.get('candlesticks', contract=contract, interval=interval,
                              **{'from': begin, 'to': min(end, begin + 1400 * seconds) - 1})
                rows.extend([int(r['t']), r['o'], r['h'], r['l'], r['c'], r.get('v', 0)] for r in data)
        bars = {int(row[0]): list(map(D, row[1:])) for row in rows if start <= int(row[0]) < end}
        for o, high, low, close, volume in bars.values():
            if not all(x.is_finite() for x in (o, high, low, close, volume)) or not (
                0 < low <= min(o, close) <= max(o, close) <= high and volume >= 0
            ):
                raise ValueError(f'Invalid {interval} F4 candle for {contract}')
        return bars

    def f4_funding(self, contract, start, end):
        if self.fixture:
            rows = self.fixture.get('funding', {}).get(contract, [])
        else:
            rows = []
            for begin in range(start, end, 30 * 86400):
                rows.extend(f4.get('funding_rate', contract=contract, limit=1000,
                                   **{'from': begin, 'to': min(end, begin + 30 * 86400) - 1}))
        return {int(r['t']) // f4.BAR * f4.BAR: (int(r['t']), D(r['r'])) for r in rows
                if start <= int(r['t']) < end}

    def rule(self, contract):
        s, approved = self.specs[contract], self.whitelist[contract]
        if s['name'] != contract or s['type'] != 'direct' or any(
            D(s[k]) != D(approved[k]) for k in ('quanto_multiplier', 'order_size_min', 'order_price_round')
        ) or s['enable_decimal'] is not approved['enable_decimal']:
            raise ValueError(f'{contract} specification needs verification')
        return s

    def entry_funding_fresh(self, contract, slot):
        start, end = slot - RULES['entry']['max_funding_age_hours'] * HOUR, slot - HOUR
        rows = (self.fixture.get('funding', {}).get(contract, []) if self.fixture else
                gate.get('funding_rate', contract=contract, limit=100,
                         **{'from': start, 'to': end}))
        times = [int(row['t']) for row in rows if start <= int(row['t']) <= end and
                 D(row['r']).is_finite()]
        if not times:
            return False
        settlement = max(times) // HOUR * HOUR
        self.candles('mark_' + contract, settlement, slot)
        return True

    def price(self, contract, key='last'):
        price = D(self.quotes[contract][key])
        if not price.is_finite() or price <= 0:
            raise ValueError(f'{contract} missing public quote')
        return price

    def candles(self, contract, start, end, interval='1h'):
        seconds = FOUR if interval == '4h' else HOUR
        if self.fixture:
            key = 'candles_4h' if interval == '4h' else 'candles'
            rows = self.fixture.get(key, {}).get(contract, [])
        else:
            rows = gate.fetch_candles(contract, interval, seconds, start, end - seconds)
        data = {int(row[0]): row for row in rows if start <= int(row[0]) and int(row[0]) + seconds <= end}
        if set(data) != set(range(start, end, seconds)):
            raise ValueError(f'Incomplete closed {interval} candles for {contract}')
        for row in data.values():
            o, high, low, close = map(D, row[1:5])
            if not 0 < low <= min(o, close) <= max(o, close) <= high:
                raise ValueError(f'Invalid candle for {contract}')
        return data

    def funding(self, contract, start, end, marks):
        if self.fixture:
            rows = [row for row in self.fixture.get('funding', {}).get(contract, [])
                    if start <= int(row['t']) < end]
        else:
            rows = []
            for first in range(start, end, 30 * 86400):
                rows.extend(gate.get('funding_rate', contract=contract, limit=1000,
                                     **{'from': first, 'to': min(end, first + 30 * 86400) - 1}))
        result = {}
        for row in rows:
            event = int(row['t'])
            slot = event // HOUR * HOUR
            if slot in result or slot not in marks or not 0 <= event - slot <= 60:
                raise ValueError(f'Invalid funding settlement for {contract}')
            result[slot] = (event, D(row['r']) * D(marks[slot][1]))
        if not self.fixture and end - start >= 8 * HOUR:
            boundaries = [start, *sorted(result), end]
            if not result or any(b - a > 8 * HOUR for a, b in zip(boundaries, boundaries[1:])):
                raise ValueError(f'Incomplete funding settlement history for {contract}')
        return result


def new_account(now):
    return {'version': 1, 'cash': str(CASH), 'equity': str(CASH), 'day': timestamp(now)[:10],
            'day_open_equity': str(CASH), 'peak_equity': str(CASH), 'day_locked': False,
            'drawdown_locked': False, 'last_hour': now // HOUR * HOUR, 'positions': {},
            'orders': {}, 'conditional_orders': [], 'trades': [], 'equity_history': [], 'would_lock': []}


def strategy(account):
    return account.get('active_strategy', ACTIVE_STRATEGY)


def activate_f4(directory, account, now, note):
    if strategy(account) == f4.STRATEGY:
        raise ValueError('F4 is already active')
    fields = ('cash', 'equity', 'day_open_equity', 'peak_equity')
    if (position_slots(account) or account['conditional_orders'] or account['trades']
            or any(D(account[k]) != 33 for k in fields)):
        raise ValueError('Expected the flat 33 USDT team ledger without trade history')
    path = directory / 'account.json'
    backup = directory / ('state_33u_backup_' + datetime.fromtimestamp(now, CST).strftime('%Y%m%d%H%M') + '.json')
    original = path.read_bytes()
    with backup.open('xb') as output:
        output.write(original)
    account.update({k: D(100) for k in fields}, active_strategy=f4.STRATEGY,
                   strategy_started_at=now, day=timestamp(now)[:10], day_locked=False,
                   drawdown_locked=False, last_f4_bar=now // f4.BAR * f4.BAR)
    observe(account, {}, now, True)
    save(directory, account)
    with (directory / 'account_events.log').open('a', encoding='utf-8') as log:
        log.write(timestamp(now) + ' ' + note + ' | 33 -> 100 USDT | F4\n')
    return {**account_status(account, False, now), 'backup': str(backup),
            'backup_sha256': hashlib.sha256(original).hexdigest()}


def switch_team(directory, account, now, mode):
    previous = strategy(account)
    if previous not in TEAM_MODES:
        raise ValueError('Team switch requires an initialized 100 USDT ledger')
    if previous == mode:
        return account_status(account, False, now)
    original = (directory / 'account.json').read_bytes()
    backup = directory / f'account_pre_switch_{now}_{uuid4().hex[:8]}.json'
    with backup.open('xb') as output:
        output.write(original)
    write(directory / 'signals_now.json', lambda file: file.write('[]\n'))
    write(ROOT / 'swing_signals_now.txt', lambda file: file.write('NONE\nSTRATEGY_SWITCH\n'))
    account.update(active_strategy=mode, strategy_started_at=now)
    save(directory, account)
    with (directory / 'account_events.log').open('a', encoding='utf-8') as log:
        log.write(f'{timestamp(now)} | {previous} -> {mode} | {backup.name}\n')
    return {**account_status(account, False, now), 'switched_at': timestamp(now), 'backup': str(backup),
            'backup_sha256': hashlib.sha256(original).hexdigest()}


def positions_equity(account, marks):
    return D(account['cash']) + sum(
        p['side'] * (marks[p['contract']] - D(p['entry_price'])) * D(p['units'])
        for p in account['positions'].values()
    )


def observe(account, marks, t, record=False):
    equity = positions_equity(account, marks)
    day = timestamp(t)[:10]
    if day != account['day']:
        if day < account['day']:
            raise ValueError('Paper account time moved backwards')
        account.update(day=day, day_open_equity=equity, day_locked=False)
    peak = max(D(account['peak_equity']), equity)
    account.update(equity=equity, peak_equity=peak)
    for kind, flag, reference, threshold in (
        ('DAILY_LOSS', 'day_locked', D(account['day_open_equity']), D('.03')),
        ('DRAWDOWN', 'drawdown_locked', peak, D('.10')),
    ):
        if not account[flag] and equity <= reference * (1 - threshold):
            account[flag] = True
            account['would_lock'].append({
                'event': 'would_lock', 'kind': kind, 'at': timestamp(t), 'beijing_day': day,
                'equity': equity, 'reference_equity': reference,
                'loss_pct': (1 - equity / reference) * 100 if reference > 0 else None,
                'threshold_pct': threshold * 100,
            })
    if record:
        row = {'at': timestamp(t), **{key: account[key] for key in EQUITY_COLUMNS[1:]}}
        if account['equity_history'] and account['equity_history'][-1]['at'] == row['at']:
            account['equity_history'][-1] = row
        else:
            account['equity_history'].append(row)
    return equity


def snapshot(account, market):
    return {
        'observed_at': market.quoted_at,
        'account': {'user': 'TEAM-PAPER-DRILL' if account.get('drill') else 'TEAM-PAPER',
                    'currency': 'USDT', 'margin_mode': 0,
                    'total': account['cash'], 'unrealised_pnl': D(account['equity']) - D(account['cash']),
                    'history': {'dnw': 0, 'cross_settle': 0}},
        'positions': [{'contract': p['contract'], 'size': p['side'] * D(p['size']),
                       'mark_price': market.price(p['contract'], 'mark_price')} for p in account['positions'].values()],
        'orders': [], 'trigger_orders': [
            {'initial': {'contract': p['contract'], 'size': p['size'], 'price': p['entry']},
             'trigger': {'price': p['trigger']['price']}} for p in account['orders'].values()
            if p['status'] == 'PENDING'
        ], 'chase_orders': [],
        'contracts': {c: {**s, 'mark_price': market.price(c, 'mark_price'), 'last_price': market.price(c)}
                      for c, s in market.specs.items()},
        'paper_risk': {
            **{k: account[k] for k in ('day_open_equity', 'peak_equity', 'day_locked', 'drawdown_locked')},
            'open_positions': position_slots(account),
            'long_risk': directional_risk(account, market, 'LONG'),
            'stock_open': stock_open(market.now), 'market_time': market.now,
            'active_strategy': strategy(account),
        },
    }


def is_drill_proposal(p):
    flag = p.get('drill', False)
    signal = p.get('signal_id')
    reserved = isinstance(signal, str) and signal.strip().upper().startswith('DRILL-')
    if type(flag) is not bool or flag != reserved:
        raise ValueError('Drill proposals require boolean drill=true and a DRILL- signal_id')
    return flag


def normalize(p):
    needed = ('contract', 'direction', 'signal_id', 'approval_version')
    if any(not isinstance(p.get(k), str) or not p[k].strip() for k in needed):
        raise ValueError('Contract, direction, signal_id and approval_version are required')
    result = {k: p[k].strip() for k in needed}
    if is_drill_proposal(p):
        if p.get('trigger') is not None or 'bar_closed_at' in p:
            raise ValueError('Drill proposals use market quotes without a candle or trigger')
        expiry = p.get('drill_expires_at')
        if type(expiry) is not int:
            raise ValueError('Drill expiry must be a Unix timestamp in seconds')
        result.update(drill=True, drill_expires_at=expiry)
    result['strategy'] = str(p.get('strategy', ''))
    result['contract'] = result['contract'].upper()
    result['direction'] = result['direction'].upper()
    if result['direction'] not in ('LONG', 'SHORT'):
        raise ValueError('Direction must be LONG or SHORT')
    if len(result['signal_id']) > 160 or len(result['approval_version']) > 80:
        raise ValueError('Signal identifier or approval version too long')
    for key in ('entry', 'stop', 'target', 'size', 'leverage'):
        number = D(p[key])
        if not number.is_finite() or number <= 0:
            raise ValueError(f'Invalid {key}')
        result[key] = str(number.normalize())
    if 'timeframe' in p:
        result['timeframe'] = p['timeframe']
    if 'bar_closed_at' in p:
        bar = D(p['bar_closed_at'])
        if not bar.is_finite() or bar != bar.to_integral_value():
            raise ValueError('Invalid signal bar timestamp')
        result['bar_closed_at'] = int(bar)
    if 'atr' in p:
        atr = D(p['atr'])
        if not atr.is_finite() or atr <= 0:
            raise ValueError('Invalid ATR')
        result['atr'] = str(atr.normalize())
    if result['strategy'] in e1.CANDIDATES:
        for field in ('valid_until', 'paper_mode'):
            if not isinstance(p.get(field), str):
                raise ValueError(f'C1/C5 proposal requires {field}')
            result[field] = p[field]
    if p.get('trigger') is not None:
        op, price = p['trigger']['operator'], D(p['trigger']['price'])
        if op not in ('GTE', 'LTE') or not price.is_finite() or price <= 0:
            raise ValueError('Trigger needs GTE or LTE and a positive price')
        result['trigger'] = {'operator': op, 'price': str(price.normalize())}
    return result


def pending_orders(account, exclude=None):
    return (order for order_id, order in account['orders'].items()
            if order_id != exclude and order['status'] == 'PENDING')


def position_slots(account, exclude=None):
    return len(account['positions']) + sum(1 for _ in pending_orders(account, exclude))


def stop_loss(side, fill, stop, fee, units):
    stop_fill = stop * (1 - side * SLIP)
    return (side * (fill - stop_fill) + fee * (fill + stop_fill)) * units


def directional_risk(account, market, direction, exclude=None):
    total = D(0)
    for order_id, p in account['positions'].items():
        if p['direction'] == direction:
            initial_stop = D(account['orders'][order_id]['stop'])
            total += stop_loss(p['side'], D(p['entry_price']), initial_stop, D(p['fee_rate']), D(p['units']))
    for p in pending_orders(account, exclude):
        if p['direction'] == direction:
            spec = market.rule(p['contract'])
            side = 1 if direction == 'LONG' else -1
            reference = side * max(side * D(p['entry']), side * D(p['trigger']['price']))
            units = D(p['size']) * D(spec['quanto_multiplier'])
            total += stop_loss(side, reference * (1 + side * SLIP), D(p['stop']),
                               max(D(gate.FEE), D(spec['taker_fee_rate'])), units)
    return total


def entry_policy(p, now, active=ACTIVE_STRATEGY):
    if p['strategy'] in e1.CANDIDATES:
        if (active != e1.MODE or p['contract'] not in e1.UNIVERSE or p.get('timeframe') != '1h'
                or p.get('paper_mode') != 'E1_REPLAY' or p.get('trigger') or p.get('target_execution')
                or not p.get('atr') or D(p['leverage']) != 3):
            raise ValueError('C1/C5 requires an active E1 replay, a 1h signal and 3x leverage')
        expiry = int(datetime.fromisoformat(p['valid_until']).timestamp())
        if not p['bar_closed_at'] <= now < expiry:
            raise ValueError('C1/C5 approval window expired')
        return
    if p['strategy'] == f4.STRATEGY:
        slot = p.get('bar_closed_at', -1)
        if (active != f4.STRATEGY or p['contract'] not in f4.UNIVERSE or p.get('timeframe') != '4h'
                or not slot >= 0 or slot % FOUR or not f4.BUFFER <= now - slot < f4.BAR
                or p.get('trigger') or p.get('target_execution') or not p.get('atr')):
            raise ValueError('F4 requires an eligible 4h signal within the first 15 minutes')
        return
    if active in TEAM_MODES:
        raise ValueError('v1.2 is retired for new team paper entries')
    if p['strategy'] != ACTIVE_STRATEGY:
        raise ValueError(f'New team paper entries require {ACTIVE_STRATEGY}')
    if p['direction'] != 'LONG' or p.get('timeframe') != '4h':
        raise ValueError('v1.2 requires long 4h breakout signals')
    if p['contract'] not in RULES['entry']['eligible_contracts']:
        raise ValueError('Contract outside frozen v1.2 universe')
    if p.get('drill') and not now < p['drill_expires_at'] <= now + 30 * 60:
        raise ValueError('Drill quote expired; generate new examples')
    if 'bar_closed_at' in p:
        slot = p['bar_closed_at']
        if slot % FOUR or not slot <= now < slot + HOUR:
            raise ValueError('Signal is outside the first hour after its 4h close')


def risk(account, market, p, raw_fill=None, marks=None, exclude=None, at=None, suggest=False):
    c = p['contract']
    spec, approved = market.rule(c), market.whitelist[c]
    if spec['status'] != 'trading' or spec.get('in_delisting') is not False or spec.get('is_pre_market') is not False:
        raise ValueError('Contract not open for trading')
    t = market.now if at is None else at
    if c in gate.STOCKS and not stock_open(t):
        raise ValueError('US stock market closed')
    side = 1 if p['direction'] == 'LONG' else -1
    entry, stop, target, size, leverage = (D(p[k]) for k in ('entry','stop','target','size','leverage'))
    current = p['strategy'] == ACTIVE_STRATEGY
    flow = p['strategy'] == f4.STRATEGY
    replay = p['strategy'] in e1.CANDIDATES
    if current:
        frozen = RULES['quantity_lots'][c]
        for field in ('order_price_round', 'quanto_multiplier', 'order_size_min'):
            if D(spec[field]) != D(frozen[field]):
                raise ValueError('Venue contract settings differ from the frozen lots')
        if frozen['enable_decimal'] is not spec['enable_decimal'] or D(approved['order_size_step']) != D(frozen['order_size_step']):
            raise ValueError('Venue contract step differs from the frozen lots')
    tick, mult, step = D(spec['order_price_round']), D(spec['quanto_multiplier']), D(approved['order_size_step'])
    if ((not replay and any(v % tick for v in (entry, stop, target)))
            or not D(spec['order_size_min']) <= size <= D(spec['order_size_max']) or size % step):
        raise ValueError('Invalid contract price tick or size step')
    if not 1 <= leverage <= 3:
        raise ValueError('Leverage must be between 1x and 3x')
    if p.get('trigger') and D(p['trigger']['price']) % tick:
        raise ValueError('Trigger does not align to price tick')
    reference = entry if raw_fill is None else D(raw_fill)
    if not side * (reference - stop) > 0 or not side * (target - reference) > 0:
        raise ValueError('Stop and target must straddle entry')
    fee, units = max(D(gate.FEE), D(spec['taker_fee_rate'])), size * mult
    fill, target_fill = reference * (1 + side * SLIP), target * (1 - side * SLIP)
    if replay:
        fill = reference
        fee = e1.COST / 2
        loss_per_lot = (side * (entry - stop) + entry * e1.COST) * mult
    elif flow:
        fill = round_tick(fill, tick, side > 0)
        distance = side * (fill - stop)
        if not D('.25') * D(p['atr']) <= distance <= D('.20') * fill:
            raise ValueError('F4 stop distance outside frozen ATR and price bounds')
        stop_fill = round_tick(stop * (1 - side * SLIP), tick, side < 0)
        loss_per_lot = (side * (fill - stop_fill) + fee * (fill + stop_fill)) * mult
    else:
        loss_per_lot = stop_loss(side, fill, stop, fee, mult)
    gain_per_lot = (side * (target_fill - fill) - fee * (target_fill + fill)) * mult
    if marks is None:
        marks = {key: market.price(key, 'mark_price') for key in market.quotes}
    if flow and side * (marks[c] - stop) <= 0:
        raise ValueError('F4 public mark has already crossed the proposed stop')
    equity = positions_equity(account, marks)
    exposure = sum(marks[x['contract']] * D(x['units']) for x in account['positions'].values())
    for order in pending_orders(account, exclude):
        symbol = order['contract']
        exposure += max(marks[symbol], D(order['entry']), D(order['trigger']['price'])) * D(order['size']) * D(
            market.rule(symbol)['quanto_multiplier'])
    nominal_per_lot = max(marks[c], reference, fill) * mult
    if equity <= 0 or loss_per_lot <= 0 or (not (flow or replay) and gain_per_lot < 2 * loss_per_lot):
        raise ValueError('Paper equity or net reward/risk rejected')
    limit = RULES['risk']
    risk_budget = equity * (f4.RISK if flow or replay else D(limit['trade_risk_max']))
    if flow or replay:
        if position_slots(account, exclude) >= f4.MAX_POSITIONS or any(
            x['contract'] == c for x in account['positions'].values()
        ) or any(
            x['contract'] == c for x in pending_orders(account, exclude)
        ):
            raise ValueError('Team paper permits at most six positions and one per contract')
        if replay:
            drag = (max(D(0), side * (fill - marks[c])) + fee * fill) * mult
        else:
            liquidation = round_tick(marks[c] * (1 - side * SLIP), tick, side < 0)
            drag = (max(D(0), side * (fill - liquidation)) + fee * (fill + liquidation)) * mult
        nominal_per_lot += f4.EXPOSURE * drag
    if current:
        entry_drag = (max(D(0), side * (fill - marks[c])) + fill * fee) * mult
        nominal_per_lot += D(limit['nominal_exposure_max']) * entry_drag
        if position_slots(account, exclude) >= limit['max_open_positions']:
            raise ValueError('Paper position limit: at most 2 open or reserved positions')
        direction_budget = equity * D(limit['max_directional_risk']) - directional_risk(account, market, p['direction'], exclude)
        if not suggest and size * loss_per_lot > direction_budget:
            raise ValueError('Paper directional risk exceeds 4% of equity')
        risk_budget = min(risk_budget, direction_budget)
    exposure_budget = equity * D('1.5') - exposure
    if suggest:
        cap = min(risk_budget / loss_per_lot, exposure_budget / nominal_per_lot, D(spec['order_size_max']))
        return max(D(0), cap // step * step)
    if size * loss_per_lot > risk_budget or size * nominal_per_lot > exposure_budget:
        raise ValueError(f'Paper risk rejected: loss={size * loss_per_lot}; risk_budget={risk_budget}; exposure={exposure + size * nominal_per_lot}')
    return side, units, fill, fee


def fill_order(account, market, order_id, raw, at, marks=None):
    p = account['orders'][order_id]
    if p['strategy'] in (ACTIVE_STRATEGY, f4.STRATEGY, *e1.CANDIDATES):
        entry_policy(p, at, strategy(account) if not account.get('drill') else ACTIVE_STRATEGY)
    side, units, fill, fee_rate = risk(account, market, p, raw, marks, order_id, at)
    fee = fill * units * fee_rate
    account['cash'] = D(account['cash']) - fee
    p.update(status='FILLED', fill_price=fill, filled_at=at, protection_status='ARMED')
    account['positions'][order_id] = {
        **p, 'side': side, 'units': units, 'entry_price': fill, 'opened_at': at,
        'entry_fee': fee, 'fee_rate': fee_rate, 'funding': D(0), 'extreme': fill,
    }
    if p['strategy'] == f4.STRATEGY:
        tick = D(market.rule(p['contract'])['order_price_round'])
        target = round_tick(2 * fill - D(p['stop']), tick, side < 0)
        rule = market.whitelist[p['contract']]
        lots, minimum = D(p['size']), D(rule['order_size_min'])
        half = round_tick(lots / 2, D(rule['order_size_step']), False)
        t1_lots = half if min(half, lots - half) >= minimum else lots
        p['actual_t1'] = target
        account['positions'][order_id].update(target=target, tick=tick, initial_size=p['size'], t1_hit=False,
                                             t1_lots=t1_lots, realized_gross=D(0), realized_exit_fee=D(0))


def close_position(account, order_id, raw, at, reason, *, maker=False):
    p = account['positions'].pop(order_id)
    replay = p['strategy'] in e1.CANDIDATES
    exit_price = D(raw) if maker or replay else D(raw) * (1 - p['side'] * SLIP)
    if p['strategy'] == f4.STRATEGY:
        exit_price = round_tick(exit_price, D(p['tick']), p['side'] < 0)
    fee_base = D(p['entry_price']) if replay else exit_price
    fee = fee_base * D(p['units']) * (MAKER_TARGET_FEE if maker else D(p['fee_rate']))
    gross = p['side'] * (exit_price - D(p['entry_price'])) * D(p['units'])
    total_fee = D(p['entry_fee']) + D(p.get('realized_exit_fee', 0)) + fee
    net = gross + D(p.get('realized_gross', 0)) - total_fee + D(p['funding'])
    account['cash'] = D(account['cash']) + gross - fee
    account['orders'][order_id].update(status='CLOSED', protection_status='CANCELED_OR_FILLED')
    trade = {k: p[k] for k in ('signal_id', 'approval_version', 'strategy', 'contract', 'direction', 'size', 'entry_price')}
    trade.update(order_id=order_id, opened_at=timestamp(p['opened_at']), closed_at=timestamp(at),
                 size=p.get('initial_size', p['size']), exit_price=exit_price, fees_usdt=total_fee, funding_usdt=p['funding'],
                 net_usdt=net, exit_reason=reason)
    if replay:
        trade['e1_reference_entry_at'] = timestamp(p['e1_entry_at'])
    account['trades'].append(trade)
    return trade


def symbols(account):
    return {p['contract'] for p in account['positions'].values()} | {
        p['contract'] for p in account['orders'].values() if p['status'] == 'PENDING'
    }


def advance(account, market):
    start, end = account['last_hour'], market.now // HOUR * HOUR
    managed_elsewhere = (f4.STRATEGY, *e1.CANDIDATES)
    required = {p['contract'] for p in account['positions'].values() if p['strategy'] not in managed_elsewhere} | {
        p['contract'] for p in pending_orders(account) if p['strategy'] != f4.STRATEGY
    }
    if start > end:
        raise ValueError('Paper account cursor is ahead of market time')
    if start == end or not required:
        account['last_hour'] = end
        return
    hours = {c: market.candles(c, start, end) for c in required}
    marks = {c: market.candles('mark_' + c, start, end) for c in required}
    funding = {c: market.funding(c, start, end, marks[c]) for c in required}
    for t in range(start, end, HOUR):
        at = t + HOUR
        mark = {c: market.price(c, 'mark_price') for c in symbols(account)}
        mark.update({c: D(marks[c][t][4]) for c in required})
        quotes = {c: D(hours[c][t][4]) for c in required}
        for order_id, p in list(account['positions'].items()):
            if p['strategy'] in managed_elsewhere:
                continue
            c = p['contract']
            event, basis = funding[c].get(t, (t, D(0)))
            if event >= p['opened_at']:
                payment = -p['side'] * D(p['units']) * basis
                account['cash'] = D(account['cash']) + payment
                p['funding'] = D(p['funding']) + payment
            stop, target = D(p['stop']), D(p['target'])
            long = p['side'] == 1
            if p['opened_at'] <= t:
                o, high, low = map(D, hours[c][t][1:4])
                if (long and low <= stop) or (not long and high >= stop):
                    close_position(account, order_id, min(o, stop) if long else max(o, stop), at - 1, 'STOP_LOSS')
                    continue
                maker = p.get('target_execution') == 'maker_target'
                target_cross = high - target if long else target - low
                if target_cross > 0 or (target_cross == 0 and not maker):
                    close_position(account, order_id, target, at - 1, 'TAKE_PROFIT', maker=maker)
                    continue
            if p['strategy'] in (LEGACY_BREAKOUT, ACTIVE_STRATEGY) and p['opened_at'] < at and at % FOUR == 0:
                current = p['strategy'] == ACTIVE_STRATEGY
                lookback = RULES['profile']['days'] * 6
                width = lookback + 1 if current else 120
                series = market.candles(c, at - width * FOUR, at, '4h')
                closed = [series[stamp] for stamp in sorted(series)]
                if current and D(closed[-1][4]) < min(D(bar[3]) for bar in closed[:-1]):
                    quote = market.price(c) if at == end else D(hours[c][at][1])
                    close_position(account, order_id, quote, at, 'OPPOSITE_BREAKOUT')
                    continue
                atr = D(gate.atr([list(map(float, bar)) for bar in closed[-120:]]))
                side, tick = p['side'], D(market.rule(c)['order_price_round'])
                extreme = side * max(side * D(p['extreme']), side * D(closed[-1][4]))
                distance = D(RULES['exits']['trail_atr']) if current else D(3)
                new_stop = round_tick(extreme - side * distance * atr, tick, side == -1)
                p.update(extreme=extreme, stop=side * max(side * stop, side * new_stop))
                if side * (quotes[c] - D(p['stop'])) <= 0:
                    close_position(account, order_id, quotes[c], at - 1, 'STOP_TRAIL')
        observe(account, mark, at - 1)
        observe(account, mark, at)
        for order_id, p in account['orders'].items():
            if p['status'] != 'PENDING' or p['placed_at'] > t:
                continue
            c, rule = p['contract'], p['trigger']
            _, hi, lo = map(D, hours[c][t][1:4])
            trigger = D(rule['price'])
            if (rule['operator'] == 'GTE' and hi >= trigger) or (rule['operator'] == 'LTE' and lo <= trigger):
                # For the newest completed bar use the fresh quote at confirmation.
                newest = at == end
                execution_t = market.now if newest else at
                execution_quote = market.price(c) if newest else quotes[c]
                execution_marks = {k: market.price(k, 'mark_price') for k in mark} if newest else mark
                try:
                    fill_order(account, market, order_id, execution_quote, execution_t, execution_marks)
                except ValueError as exc:
                    p.update(status='REJECTED', reason=str(exc))
                observe(account, execution_marks, execution_t)
        final_marks = {k: market.price(k, 'mark_price') for k in mark} if at == end else mark
        observe(account, final_marks, market.now if at == end else at, True)
        account['last_hour'] = at


def partial_f4(account, market, order_id, position, at):
    spec = market.whitelist[position['contract']]
    multiplier = D(spec['quanto_multiplier'])
    lots = D(position['size'])
    half = D(position['t1_lots'])
    position['t1_hit'] = True
    if half == lots:
        close_position(account, order_id, position['target'], at, 'T1_FULL')
        return
    side = position['side']
    price = round_tick(D(position['target']) * (1 - side * SLIP), D(position['tick']), side < 0)
    units = half * multiplier
    gross = side * (price - D(position['entry_price'])) * units
    fee = price * units * D(position['fee_rate'])
    account['cash'] = D(account['cash']) + gross - fee
    position.update(size=lots - half, units=(lots - half) * multiplier, stop=position['entry_price'],
                    extreme=price, realized_gross=gross, realized_exit_fee=fee)
    account['orders'][order_id].update(t1_hit_at=at, t1_fill=price, t1_size=half)


def aggregate_f4(rows, require_volume=False):
    bars = [row for _, row in sorted(rows.items()) if not require_volume or row[4] > 0]
    if bars:
        return [bars[0][0], max(b[1] for b in bars), min(b[2] for b in bars),
                bars[-1][3], sum(b[4] for b in bars)]


def advance_f4(account, market):
    end = (market.now - 60) // f4.BAR * f4.BAR
    held = {p['contract'] for p in account['positions'].values() if p['strategy'] == f4.STRATEGY}
    if not held:
        if strategy(account) == f4.STRATEGY:
            account['last_f4_bar'] = end
        return
    start = account['last_f4_bar']
    if start >= end:
        return
    trades = {c: market.f4_candles(c, start, end) for c in held}
    marks = {c: market.f4_candles('mark_' + c, start, end) for c in held}
    funding = {c: market.f4_funding(c, start, end) for c in held}
    for t in range(start, end, f4.BAR):
        at = t + f4.BAR
        active = [(key, p) for key, p in account['positions'].items()
                  if p['strategy'] == f4.STRATEGY and p['opened_at'] < at]
        candles = {}
        wait = False
        for key, p in active:
            c = p['contract']
            mark, trade = marks[c].get(t), trades[c].get(t)
            if p['opened_at'] > t:
                first = (p['opened_at'] + 59) // 60 * 60
                if first >= at:
                    continue
                raw_mark = market.f4_candles('mark_' + c, first, at, '1m')
                if set(raw_mark) != set(range(first, at, 60)):
                    wait = True
                    break
                mark = aggregate_f4(raw_mark)
                trade = aggregate_f4(market.f4_candles(c, first, at, '1m'), require_volume=True)
            elif not mark and ((trade and trade[4] > 0) or not any(later > t for later in marks[c])):
                wait = True
                break
            candles[key] = (mark, trade if trade and trade[4] > 0 else None)
        if wait:
            break
        trailing = {}
        if at % FOUR == 0:
            for _, p in active:
                if not p['t1_hit']:
                    continue
                c = p['contract']
                rows = market.f4_candles(c, at - 1320 * FOUR, at, '4h')
                if at - FOUR not in rows or len(rows) < 15:
                    raise ValueError(f'Missing F4 trailing ATR inputs for {c}')
                ordered = [[stamp, *rows[stamp]] for stamp in sorted(rows)]
                atr = f4.trailing_atr(ordered)
                if not atr.is_finite() or atr <= 0:
                    raise ValueError(f'Invalid F4 trailing ATR for {c}')
                trailing[c] = (rows[at - FOUR][3], atr)
        for key, p in active:
            if key not in candles:
                continue
            c, side = p['contract'], p['side']
            mark, trade = candles[key]
            if not mark:
                reference = D(p.get('last_trade_close', p['entry_price']))
                close_position(account, key, reference * (1 - side * D('.01')), t, 'DATA_GAP')
                continue
            if trade:
                p['last_trade_close'] = trade[3]
            stop, target = D(p['stop']), D(p['target'])
            reason = ('STOP_LOSS' if not p['t1_hit'] else
                      'BREAKEVEN' if stop == D(p['entry_price']) else 'STOP_TRAIL')
            if side * (mark[0] - stop) <= 0:
                close_position(account, key, trade[0] if trade else mark[0], t, reason)
                continue
            if t in funding[c] and funding[c][t][0] >= p['opened_at']:
                _event, rate = funding[c][t]
                payment = -side * D(p['units']) * rate * mark[0]
                account['cash'] = D(account['cash']) + payment
                p['funding'] = D(p['funding']) + payment
            worst = mark[2] if side > 0 else mark[1]
            if side * (worst - stop) <= 0:
                close_position(account, key, stop, at, reason)
                continue
            already_hit = p['t1_hit']
            if trade and not already_hit and side * (trade[1 if side > 0 else 2] - target) >= 0:
                partial_f4(account, market, key, p, at)
                if key not in account['positions']:
                    continue
            if at >= p['opened_at'] + f4.MAX_HOLD:
                close_position(account, key, trade[3] if trade else mark[3], at, 'TIMEOUT')
                continue
            if already_hit and c in trailing:
                close, atr = trailing[c]
                extreme = side * max(side * D(p['extreme']), side * close)
                candidate = round_tick(extreme - side * 2 * atr, D(p['tick']), side < 0)
                p.update(extreme=extreme, stop=side * max(side * stop, side * candidate))
        account['last_f4_bar'] = at


def save(directory, account):
    account['conditional_orders'] = [
        {'order_id': f'{order_id}-{kind}', 'parent_order_id': order_id, 'contract': p['contract'],
         'type': kind, 'price': p[field], 'size': p.get('t1_lots', p['size']) if kind == 'TAKE_PROFIT' else p['size'],
         'reduce_only': True,
         **({'execution_mode': 'maker_target'} if kind == 'TAKE_PROFIT' and
            p.get('target_execution') == 'maker_target' else {})}
        for order_id, p in account['positions'].items()
        for kind, field in (('STOP_LOSS', 'stop'), ('TAKE_PROFIT', 'target'))
        if kind != 'TAKE_PROFIT' or not p.get('t1_hit')
    ]
    write(directory / 'account.json', lambda f: f.write(json_text(account) + '\n'))
    trades = [{**row, 'trade_status': 'CLOSED'} for row in account['trades']]
    for order_id, p in account['positions'].items():
        trades.append({
            **{key: p[key] for key in ('signal_id', 'approval_version', 'strategy', 'contract',
                                     'direction', 'size', 'entry_price')},
            'order_id': order_id, 'trade_status': 'OPEN', 'opened_at': timestamp(p['opened_at']),
            'fees_usdt': p['entry_fee'], 'funding_usdt': p['funding'],
            'e1_reference_entry_at': timestamp(p['e1_entry_at']) if 'e1_entry_at' in p else '',
        })
    csv_write(directory / 'trades.csv', TRADE_COLUMNS, trades)
    csv_write(directory / 'equity.csv', EQUITY_COLUMNS, account['equity_history'])
    stops = [t for t in account['trades'] if t['exit_reason'] in ('STOP_LOSS', 'STOP_TRAIL', 'BREAKEVEN')]
    write(directory / 'stops_to_review.txt', lambda f: f.writelines(
        json.dumps(t, default=str, ensure_ascii=True) + '\n' for t in stops))
    write(directory / 'lock_events.txt', lambda f: f.writelines(
        json.dumps(event, default=str, ensure_ascii=True) + '\n' for event in account['would_lock']))


def plan_signals(account, market, candidates, marks):
    known = {p['signal_id'] for p in account['orders'].values()}
    plans = []
    for row in candidates:
        c, slot = row['contract'], int(row['bar_closed_at'])
        signal = f'{ACTIVE_STRATEGY}:{c}:{slot}'
        if signal in known or any(p['contract'] == c for p in account['positions'].values()):
            continue
        spec = market.rule(c)
        tick, minimum = D(spec['order_price_round']), D(spec['order_size_min'])
        atr = D(row['atr'])
        entry = round_tick(D(row['entry_quote']), tick, True)
        stop = round_tick(entry - atr * D(RULES['exits']['initial_stop_atr']), tick, False)
        target = entry + (entry - stop) * RULES['exits']['target_stop_distance_multiple']
        p = dict(signal_id=signal, strategy=ACTIVE_STRATEGY, contract=c, direction='LONG', timeframe='4h',
                 bar_closed_at=slot, entry=entry, stop=stop, target=target, size=minimum,
                 leverage=RULES['risk']['leverage'])
        try:
            entry_policy(p, market.now)
            if not 0 < stop < entry or atr <= 0 or not market.entry_funding_fresh(c, slot):
                continue
            size = min(risk(account, market, p, marks=marks, suggest=True),
                       risk(account, market, p, market.price(c), marks=marks, suggest=True))
        except ValueError:
            continue
        if size >= minimum:
            plans.append({**p, 'size': size, 'valid_until': timestamp(slot + HOUR)})
    return plans


def load_plans(directory):
    try:
        return load(directory / 'signals_now.json')
    except FileNotFoundError:
        return []


def post_c1c5(signal_ids):
    connection = None
    try:
        url = urlsplit((ROOT / 'scan_webhook.txt').read_text(encoding='utf-8-sig').strip())
        host = url.hostname
        if (url.scheme not in ('http', 'https') or not host or url.username is not None
                or url.password is not None or url.fragment):
            return 0
        if host != 'localhost' and not ip_address(host).is_loopback:
            return 0
        protocol = HTTPSConnection if url.scheme == 'https' else HTTPConnection
        connection = protocol(host, url.port, timeout=5)
        path = (url.path or '/') + ('?' + url.query if url.query else '')
        body = json.dumps(dict(source='gate_paper_c1c5', signal_ids=signal_ids, strategy=e1.MODE))
        connection.request('POST', path, body, {'Content-Type': 'application/json; charset=utf-8'})
        return connection.getresponse().status
    except (OSError, ValueError, HTTPException):
        return 0
    finally:
        if connection is not None:
            connection.close()


def notify_c1c5(directory, plans, now):
    eligible = [p['signal_id'] for p in plans if p['strategy'] in e1.CANDIDATES and
                now < int(datetime.fromisoformat(p['valid_until']).timestamp())]
    if not eligible:
        return None
    path = directory / 'c1c5_notifications.json'
    try:
        state = load(path)
    except FileNotFoundError:
        state = {}
    signal_ids = [sid for sid in dict.fromkeys(eligible)
                  if state.get(sid, {}).get('attempts', 0) < 2 and not state.get(sid, {}).get('delivered')]
    if not signal_ids:
        return None
    # Reserve attempts before POST so a restart cannot add extra retries.
    for sid in signal_ids:
        state[sid] = dict(attempts=state.get(sid, {}).get('attempts', 0) + 1, delivered=False)
    write(path, lambda file: file.write(json_text(state) + '\n'))
    status = post_c1c5(signal_ids)
    delivered = 200 <= status < 300
    for sid in signal_ids:
        state[sid].update(delivered=delivered, http_status=status)
    write(path, lambda file: file.write(json_text(state) + '\n'))
    outcome = 'OK' if delivered else 'FAILED'
    with (directory / 'c1c5_notifications.log').open('a', encoding='utf-8') as log:
        log.write(f'{timestamp(now)} C1C5_NOTIFY_{outcome} http_status={status} signal_ids={",".join(signal_ids)}\n')
    return dict(http_status=status, signal_count=len(signal_ids), delivered=delivered)


def plan_f4(directory, account, market, candidates, marks):
    now = market.now
    known = {p['signal_id'] for p in account['orders'].values()}
    prior = {p['signal_id']: p for p in load_plans(directory) if p['strategy'] == f4.STRATEGY}
    plans = []
    for row in candidates:
        c, slot = row['contract'], row['bar_closed_at']
        signal = f'{f4.STRATEGY}:{c}:{slot}'
        if signal in known or any(p['contract'] == c for p in account['positions'].values()):
            continue
        if signal in prior:
            plans.append(prior[signal])
            continue
        spec = market.rule(c)
        tick, minimum = D(spec['order_price_round']), D(spec['order_size_min'])
        side = 1 if row['direction'] == 'LONG' else -1
        entry = round_tick(market.price(c), tick, side > 0)
        stop = round_tick(D(row['stop']), tick, side < 0)
        fill = round_tick(entry * (1 + side * SLIP), tick, side > 0)
        target = round_tick(2 * fill - stop, tick, side < 0)
        p = dict(signal_id=signal, strategy=f4.STRATEGY, contract=c, direction=row['direction'],
                 timeframe='4h', bar_closed_at=slot, entry=entry, stop=stop, target=target,
                 size=minimum, leverage=RULES['risk']['leverage'], atr=row['atr'])
        try:
            entry_policy(p, now, f4.STRATEGY)
            size = min(risk(account, market, p, marks=marks, suggest=True),
                       risk(account, market, p, market.price(c), marks=marks, suggest=True))
        except ValueError:
            continue
        if size >= minimum:
            plans.append({**p, 'size': size, 'valid_until': timestamp(slot + f4.BAR)})
    return plans


def verify_f4_plan(directory, proposal):
    raw = next((p for p in load_plans(directory) if p.get('signal_id') == proposal['signal_id']), None)
    if not raw:
        raise ValueError('Signal is absent from the current F4 proposals')
    expected = normalize({**raw, 'approval_version': proposal['approval_version']})
    if any(proposal.get(k) != expected.get(k) for k in f4.MATCH_FIELDS):
        raise ValueError('Approved F4 fields differ from the published proposal')


def check_f4_submission(directory, account, market, proposal):
    now = market.now if market.fixture else int(datetime.now(CST).timestamp())
    entry_policy(proposal, now, strategy(account))
    verify_f4_plan(directory, proposal)
    if not market.fixture:
        candidates, _ = f4.shadow_candidates(now, account['strategy_started_at'])
        if not any(r['contract'] == proposal['contract'] for r in candidates):
            raise ValueError('F4 source is unavailable, PARTIAL, EXCLUDED or expired')


def audit_f4(directory, account, market, proposal_path, marks):
    try:
        raw = load(proposal_path)
        proposal = normalize({**raw, 'approval_version': 'AUDIT'})
        check_f4_submission(directory, account, market, proposal)
        risk(account, market, proposal, marks=marks)
        risk(account, market, proposal, market.price(proposal['contract']), marks=marks)
        return {'pass': True, 'detail': 'Published F4 proposal passed the 0.5% risk, 150% exposure, 6 slots and 1R target checks'}
    except (ValueError, ArithmeticError, KeyError) as exc:
        return {'pass': False, 'detail': str(exc)}


def e1_proposal(row):
    entry, stop, target = e1.prices(row)
    return dict(signal_id=row['id'], strategy=row['cand'], contract=row['contract'],
                direction='LONG' if row['dir'] == 1 else 'SHORT', timeframe='1h',
                bar_closed_at=row['D'], entry=entry, stop=stop, target=target, leverage=3,
                atr=D(row['atr_raw']), valid_until=timestamp(row['entry_t'] + e1.APPROVAL_WINDOW),
                paper_mode='E1_REPLAY')


def eligible_e1(row, now, started):
    return (row['sig_status'] == 'open' and row['ready_at'] >= started
            and row['entry_t'] + 300 <= now < row['entry_t'] + e1.APPROVAL_WINDOW)


def plan_e1(directory, account, market, rows, marks):
    known = {p['signal_id'] for p in account['orders'].values()}
    prior = {p['signal_id']: p for p in load_plans(directory) if p.get('strategy') in e1.CANDIDATES}
    plans = []
    for row in rows:
        signal = row['id']
        if signal in known:
            continue
        try:
            minimum = D(market.rule(row['contract'])['order_size_min'])
            plan = {**e1_proposal(row), 'size': minimum}
            if signal in prior:
                plan['size'] = prior[signal]['size']
                risk(account, market, plan, marks=marks)
            else:
                plan['size'] = risk(account, market, plan, marks=marks, suggest=True)
            if plan['size'] and D(plan['size']) >= minimum:
                plans.append(plan)
        except (ArithmeticError, KeyError, ValueError):
            continue
    return plans


def check_e1(directory, account, market, proposal, rows, marks):
    now = market.now if market.fixture else int(datetime.now(CST).timestamp())
    entry_policy(proposal, now, strategy(account))
    row = rows.get(proposal['signal_id']) if rows is not None else None
    published = next((p for p in load_plans(directory) if p.get('signal_id') == proposal['signal_id']), None)
    if not row or not published or not eligible_e1(row, now, account['strategy_started_at']):
        raise ValueError('C1/C5 signal unavailable, unpublished, expired or already settled')
    expected = normalize({**e1_proposal(row), 'size': published['size'],
                          'approval_version': proposal['approval_version']})
    if proposal != expected:
        raise ValueError('C1/C5 proposal differs from the published E1 signal or approved size')
    risk(account, market, proposal, marks=marks)
    return row


def audit_e1(directory, account, market, proposal_path, rows, marks, forward):
    audit = {}
    try:
        proposal = normalize({**load(proposal_path), 'approval_version': 'AUDIT'})
        audit['reward_risk'] = e1.reward_risk(proposal, forward)
        check_e1(directory, account, market, proposal, rows, marks)
        return {**audit, 'pass': True, 'detail': 'C1/C5 E1 source and size verified; 0.5% risk, 150% exposure, 6 slots'}
    except (ValueError, ArithmeticError, KeyError, TypeError) as exc:
        return {**audit, 'pass': False, 'detail': str(exc)}


def advance_e1(account, rows, now):
    if rows is None:
        return
    for key, position in list(account['positions'].items()):
        if position['strategy'] not in e1.CANDIDATES:
            continue
        row = rows[position['signal_id']]
        if row['sig_status'] == 'open':
            continue
        if row['sig_status'] == 'void':
            account['cash'] = D(account['cash']) + D(position['entry_fee'])
            account['positions'].pop(key)
            account['orders'][key].update(status='VOID', protection_status='CANCELED',
                                          reason=row['sig_reason'], settled_recorded_at=now)
            continue
        reason = row['sig_reason']
        exit_price = (position['stop'] if reason == 'stop' else position['target'] if reason == 't1'
                      else json.loads(row['timeout_bar'])[3])
        trade = close_position(account, key, exit_price, row['sig_exit'],
                               {'stop': 'STOP_LOSS', 't1': 'TAKE_PROFIT', 'timeout': 'TIMEOUT'}[reason])
        trade['e1_recorded_exit_at'] = timestamp(now)
        account['orders'][key].update(e1_exit_at=row['sig_exit'], settled_recorded_at=now)


def drill_directory(*, read_only=False):
    if DRILL.resolve() != HOME.resolve() / 'drill':
        raise ValueError('Drill directory must not redirect')
    names = ('account.json',) if read_only else (
        'account.json', 'account.lock', 'trades.csv', 'equity.csv',
        'stops_to_review.txt', 'lock_events.txt')
    for name in names:
        path = DRILL / name
        if path.is_symlink() or (path.exists() and (path.resolve() != path.parent.resolve() / name or
                                                   not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError(f'Drill ledger file must be separate: {name}')
    return DRILL


def load_account(directory, drill, now):
    try:
        account = load(directory / 'account.json')
    except FileNotFoundError:
        account = new_account(now)
        if drill:
            account['drill'] = True
    if account['version'] != 1:
        raise ValueError('Unsupported paper ledger version')
    if account.get('drill', False) is not drill:
        raise ValueError('Paper account type does not match the selected ledger')
    account.setdefault('would_lock', [])
    return account


NO_OPEN_WARN_HOURS = 24
STALE_STRATEGY_HOURS = 48


def strategy_alert_level(silent_seconds):
    if silent_seconds >= STALE_STRATEGY_HOURS * HOUR:
        return 'STALE_STRATEGY'
    if silent_seconds >= NO_OPEN_WARN_HOURS * HOUR:
        return 'WARN'
    return 'OK'


def account_status(account, drill, now=None):
    status = {k: account[k] for k in ('cash', 'equity', 'day_open_equity', 'peak_equity',
              'day_locked', 'drawdown_locked', 'would_lock', 'positions', 'orders',
              'conditional_orders', 'last_hour')}
    if status['drawdown_locked']:
        status['drawdown_live_action'] = '实盘会全平'
    if drill:
        return {**status, 'drill': True}
    active = strategy(account)
    if active in TEAM_MODES:
        now = now if now is not None else int(datetime.now(CST).timestamp())
        activation = account['strategy_started_at']
        strategies = e1.CANDIDATES if active == e1.MODE else (f4.STRATEGY,)
        opened = max((p['filled_at'] for p in account['orders'].values()
                      if p['strategy'] in strategies and (p.get('filled_at') or 0) >= activation), default=None)
        silent_seconds = max(0, now - max(activation, opened or activation))
        status.update(active_strategy=active,
                      last_open_at=timestamp(opened) if opened else None,
                      hours_since_last_open=round(silent_seconds / HOUR, 2) if opened else None,
                      hours_with_no_open=round(silent_seconds / HOUR, 2),
                      strategy_alert=strategy_alert_level(silent_seconds))
    return status


def make_drill_signals(directory, account, market, contract, marks):
    if position_slots(account):
        raise ValueError('Close existing drill positions before generating another drill')
    spec = market.rule(contract)
    tick, minimum = D(spec['order_price_round']), D(spec['order_size_min'])
    step, mult = D(market.whitelist[contract]['order_size_step']), D(spec['quanto_multiplier'])
    quote = market.price(contract)
    entry = round_tick(quote, tick, True)
    stop = round_tick(entry * D('.96'), tick, False)
    target = entry + (entry - stop) * RULES['exits']['target_stop_distance_multiple']
    fee = max(D(gate.FEE), D(spec['taker_fee_rate']))
    per_lot = stop_loss(1, entry * (1 + SLIP), stop, fee, mult)
    equity = positions_equity(account, marks)
    run_id = 'DRILL-' + uuid4().hex[:16].upper()
    expiry = market.now + 30 * 60
    p = dict(drill=True, strategy=ACTIVE_STRATEGY, contract=contract, direction='LONG', timeframe='4h',
             entry=entry, stop=stop, target=target, size=minimum, leverage=RULES['risk']['leverage'],
             drill_expires_at=expiry, valid_until=timestamp(expiry))
    allowed_size = max(minimum, (equity * D('.005') / per_lot) // step * step)
    denied_size = max(allowed_size + step, (equity * D('.015') / per_lot) // step * step)
    if denied_size * per_lot <= equity * D(RULES['risk']['trade_risk_max']):
        denied_size = ((equity * D(RULES['risk']['trade_risk_max']) / per_lot) // step + 1) * step
    allowed = {**p, 'signal_id': run_id + '-PASS', 'size': allowed_size}
    denied = {**p, 'signal_id': run_id + '-FAIL', 'size': denied_size}
    entry_policy(allowed, market.now)
    risk(account, market, allowed, marks=marks)
    risk(account, market, allowed, quote, marks=marks)
    run = directory / run_id
    run.mkdir()
    for filename, proposal in (('pass.json', allowed), ('fail.json', denied)):
        write(run / filename, lambda stream: stream.write(json_text(proposal) + '\n'))
    return {'drill': True, 'contract': contract, 'quote': quote, 'quoted_at': timestamp(market.quoted_at),
            'valid_until': p['valid_until'], 'equity': equity, 'pass_proposal': str(run / 'pass.json'),
            'fail_proposal': str(run / 'fail.json'), 'pass_risk_pct': 100 * allowed_size * per_lot / equity,
            'fail_risk_pct': 100 * denied_size * per_lot / equity}


def action(args):
    p = None
    if args.command == 'submit':
        raw = load(args.proposal)
        if not isinstance(raw, dict):
            raise ValueError('Proposal must be a JSON object')
        p = normalize(raw)
        if args.execution_mode == 'maker_target':
            p['target_execution'] = 'maker_target'
    proposal_drill = bool(p and p.get('drill'))
    drill = proposal_drill or args.drill or args.command == 'make-drill'
    if drill and (args.test_directory or args.fixture or args.command in ('plan', 'manage') or
                  (args.command == 'submit' and not proposal_drill)):
        raise ValueError('Incompatible drill operation or ledger override')
    directory = (drill_directory(read_only=args.command == 'status') if drill else
                 Path(args.test_directory).resolve() if args.test_directory else HOME)
    production = HOME.resolve()
    if args.test_directory and (directory == production or production in directory.parents or directory in production.parents):
        raise ValueError('Test directory must be separate from the production paper account')
    if args.fixture and not args.test_directory:
        raise ValueError('Fixtures require a separate test directory')
    if args.command == 'status':
        # Read the last atomically saved account. Management owns all updates.
        account = load_account(directory, drill, int(datetime.now(CST).timestamp()))
        return account_status(account, drill)
    if args.command == 'activate-f4':
        if args.drill or args.test_directory or args.fixture or not args.note:
            raise ValueError('F4 cutover requires the production paper account and a ledger note')
        now = int(datetime.now(CST).timestamp())
        with locked(directory):
            return activate_f4(directory, load_account(directory, False, now), now, args.note)
    if args.command == 'switch-team':
        if drill or args.test_directory or args.fixture or not args.mode:
            raise ValueError('Strategy switch requires the normal team paper ledger and --mode')
        with locked(directory):
            now = int(datetime.now(CST).timestamp())
            return switch_team(directory, load_account(directory, False, now), now, args.mode)
    market = Market(load(args.fixture) if args.fixture else None)
    with locked(directory, wait=args.command == 'snapshot'):
        account = load_account(directory, drill, market.now)
        active = strategy(account)
        held_e1 = {p['signal_id'] for p in account['positions'].values() if p['strategy'] in e1.CANDIDATES}
        if active == e1.MODE or held_e1:
            market.include_e1()
        elif active == f4.STRATEGY or any(p['strategy'] == f4.STRATEGY for p in account['positions'].values()):
            market.include_f4()
        if args.command == 'f4-cycle' and active != f4.STRATEGY:
            raise ValueError('F4 is not active in this paper account')
        for order in account['orders'].values():
            eligible = () if active in TEAM_MODES else (LEGACY_BREAKOUT, ACTIVE_STRATEGY)
            if order['status'] == 'PENDING' and order.get('strategy') not in eligible:
                order.update(status='CANCELED', reason='STRATEGY_SHADOW_ONLY',
                             protection_status='NOT_ARMED')
        candidate = p['contract'] if p else args.contract
        if args.command == 'make-drill' and candidate not in RULES['entry']['eligible_contracts']:
            raise ValueError('Drill contract is outside the frozen v1.2 universe')
        if candidate and candidate not in market.whitelist:
            if args.command == 'snapshot':
                candidate = ''
            else:
                raise ValueError('Contract outside paper whitelist')
        candidates = load(args.signal_input) if args.command == 'plan' else []
        cycle = args.command in ('f4-cycle', 'team-cycle')
        source_state = 'OK'
        rows = {}
        forward = None
        needs_e1 = bool(held_e1 or (active == e1.MODE and
                        (cycle or args.command == 'submit' or args.audit_proposal)))
        if needs_e1:
            started = account['strategy_started_at'] if active == e1.MODE else 2**62
            include_forward = bool(active == e1.MODE and
                                   (args.audit_proposal or (p and p['strategy'] in e1.CANDIDATES)))
            if market.fixture:
                fixture_rows = market.fixture.get('e1_rows', [])
                rows = e1.index(fixture_rows, held_e1) if fixture_rows is not None else None
                if include_forward and rows is not None:
                    forward = market.fixture.get('e1_forward')
            else:
                rows, forward = e1.sync(market.now, started, held_e1, include_forward)
            if rows is None:
                source_state = 'SERVER_SYNC_FAILED'
                if cycle and active == e1.MODE:
                    write(directory / 'signals_now.json', lambda file: file.write('[]\n'))
                    reports = directory if args.test_directory else ROOT
                    write(reports / 'swing_signals_now.txt', lambda file: file.write('NONE\nSERVER_SYNC_FAILED\n'))
            elif cycle and active == e1.MODE:
                candidates = [r for r in rows.values() if eligible_e1(r, market.now, started)]
        if cycle and active == f4.STRATEGY:
            candidates, source_state = f4.shadow_candidates(market.now, account['strategy_started_at'])
            if rows is None:
                source_state = 'SERVER_SYNC_FAILED'
        required = symbols(account) | ({candidate} if candidate else set()) | {row['contract'] for row in candidates}
        market.refresh(required)
        if not drill:
            advance(account, market)
            advance_f4(account, market)
            advance_e1(account, rows, market.now)
        if int(datetime.now(CST).timestamp()) - market.quoted_at >= 50:
            market.refresh(required)
        if int(datetime.now(CST).timestamp()) - market.quoted_at >= 60:
            raise ValueError('Public paper quotes expired')
        quotes = {c: market.price(c) for c in required}
        marks = {c: market.price(c, 'mark_price') for c in required}
        # Save hourly management first so a rejected new proposal cannot roll it back.
        observe(account, marks, market.now, not account['equity_history'] or args.command == 'manage')
        save(directory, account)
        if args.command == 'snapshot':
            result = snapshot(account, market)
            if active == f4.STRATEGY:
                if args.audit_proposal:
                    result['paper_risk']['f4_audit'] = audit_f4(directory, account, market, args.audit_proposal, marks)
            if active == e1.MODE and args.audit_proposal:
                result['paper_risk']['e1_audit'] = audit_e1(directory, account, market, args.audit_proposal,
                                                          rows, marks, forward)
            return result
        if args.command == 'make-drill':
            return make_drill_signals(directory, account, market, candidate, marks)
        if args.command == 'plan':
            if active in TEAM_MODES:
                raise ValueError('The old v1.2 planner is retired for this paper account')
            return plan_signals(account, market, candidates, marks)
        if args.command == 'manage':
            return {**account_status(account, drill), **({'source_state': source_state} if needs_e1 else {})}
        if cycle:
            if active not in TEAM_MODES:
                raise ValueError('No active team paper strategy')
            plans = (plan_e1(directory, account, market, candidates, marks) if active == e1.MODE else
                     plan_f4(directory, account, market, candidates, marks))
            publish_at = market.now if market.fixture else int(datetime.now(CST).timestamp())
            plans = [p for p in plans if publish_at < int(datetime.fromisoformat(p['valid_until']).timestamp())]
            write(directory / 'signals_now.json', lambda file: file.write(json_text(plans) + '\n'))
            status = account_status(account, drill, publish_at)
            universe = e1.UNIVERSE if active == e1.MODE else f4.UNIVERSE
            label = 'C1/C5 演练' if active == e1.MODE else f4.STRATEGY
            heading = 'SIGNAL' if plans else 'NONE'
            report = [heading, f'Generated {timestamp(publish_at)}',
                      f'{label} proposals={len(plans)} source_signals={len(candidates)} status={source_state}',
                      'Proposals: team_paper/signals_now.json']
            reports = directory if args.test_directory else ROOT
            write(reports / 'swing_signals_now.txt', lambda file: file.write('\n'.join(report) + '\n'))
            summary = '\n'.join((
                f'团队模拟盘 {label} | {timestamp(publish_at)}',
                f'现金 {status["cash"]} USDT | 权益 {status["equity"]} USDT',
                f'信号源 {label} | {source_state}',
                '品种 ' + ', '.join(universe),
                '距上次开单小时数 ' + (str(status['hours_since_last_open'])
                                        if status['last_open_at'] else 'NA（尚无成交）'),
                f'本策略未开单小时数 {status["hours_with_no_open"]:.2f} | 状态 {status["strategy_alert"]}',
                f'告警门槛 WARN {NO_OPEN_WARN_HOURS} 小时 | STALE_STRATEGY {STALE_STRATEGY_HOURS} 小时',
                f'持仓 {len(status["positions"])} | 提案 {len(plans)} | 影子触发 {len(candidates)}',
            )) + '\n'
            for path in (directory / 'summary.txt', reports / 'paper_summary.txt'):
                write(path, lambda file: file.write(summary), 'utf-8-sig')
            notification = None
            if active == e1.MODE and not args.test_directory:
                notification = notify_c1c5(directory, plans, int(datetime.now(CST).timestamp()))
            return dict(signal_source=active, universe=universe, v1_2_enabled=False,
                        signals=len(plans), shadow_signals=len(candidates), source_state=source_state,
                        **({'notification': notification} if notification is not None else {}), **status)
        if args.command == 'close':
            if any(pos['contract'] == candidate and pos['strategy'] in e1.CANDIDATES
                   for pos in account['positions'].values()):
                raise ValueError('C1/C5 exits are managed by E1 settlement')
            closed = [close_position(account, key, quotes[candidate], market.now, 'MANUAL_CLOSE')
                      for key, pos in list(account['positions'].items()) if pos['contract'] == candidate]
            for order in account['orders'].values():
                if order['contract'] == candidate and order['status'] == 'PENDING':
                    order.update(status='CANCELED', reason='MANUAL_CLOSE')
            result = {'contract': candidate, 'closed': closed}
            if drill:
                result['drill'] = True
        else:
            prefix = 'D-' if drill else 'P-'
            order_id = prefix + hashlib.sha256(p['signal_id'].encode('utf-8')).hexdigest()[:20]
            existing = account['orders'].get(order_id)
            if existing:
                fields = set(p) | {'trigger', 'target_execution'}
                if existing['strategy'] == LEGACY_BREAKOUT:
                    fields.difference_update(('timeframe', 'bar_closed_at'))
                if any(existing.get(k) != p.get(k) for k in fields):
                    raise ValueError('Existing signal_id has different proposal or approval parameters')
                return {'order_id': order_id, 'duplicate': True, **existing}
            entry_policy(p, market.now, active)
            if p['strategy'] == f4.STRATEGY:
                check_f4_submission(directory, account, market, p)
            row = check_e1(directory, account, market, p, rows, marks) if p['strategy'] in e1.CANDIDATES else None
            if row:
                reward_risk = e1.reward_risk(p, forward)
                if reward_risk['status'] == 'FAIL':
                    raise ValueError(reward_risk['detail'])
            risk(account, market, p, marks=marks)
            if p.get('trigger'):
                risk(account, market, p, raw_fill=D(p['trigger']['price']), marks=marks)
            if p['strategy'] == f4.STRATEGY and not market.fixture:
                market.now = int(datetime.now(CST).timestamp())
            account['orders'][order_id] = {**p, 'status': 'PENDING', 'placed_at': market.now,
                                          'protection_status': 'WAITING_FOR_FILL'}
            if not p.get('trigger'):
                fill_order(account, market, order_id, D(p['entry']) if row else quotes[candidate], market.now, marks)
                if row:
                    for record in (account['orders'][order_id], account['positions'][order_id]):
                        record['e1_entry_at'] = row['entry_t']
            result = {'order_id': order_id, 'duplicate': False, **account['orders'][order_id]}
        observe(account, marks, market.now, True)
        save(directory, account)
        if args.command == 'submit':
            result.update(account['orders'][order_id])
            result['protection_orders'] = [r for r in account['conditional_orders'] if r['parent_order_id'] == order_id]
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('status', 'snapshot', 'submit', 'manage', 'close', 'plan',
                                            'make-drill', 'activate-f4', 'f4-cycle', 'team-cycle', 'switch-team'))
    parser.add_argument('--mode', choices=TEAM_MODES)
    parser.add_argument('--note')
    parser.add_argument('--audit-proposal')
    parser.add_argument('--proposal')
    parser.add_argument('--contract', default='')
    parser.add_argument('--test-directory')
    parser.add_argument('--fixture')
    parser.add_argument('--signal-input')
    parser.add_argument('--drill', action='store_true')
    parser.add_argument('--execution-mode', choices=('market', 'maker_target'), default='market')
    args = parser.parse_args()
    try:
        print(json_text(action(args)))
    except Exception as exc:
        print(json_text({'result': 'FAIL', 'detail': str(exc)}))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
