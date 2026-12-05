"""Read the original C1/C5 signal legs and their E1 settlements over SSH."""
from decimal import Decimal
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import subprocess


MODE = 'C1/C5'
CANDIDATES = ('C1', 'C5')
UNIVERSE = tuple(s + '_USDT' for s in 'BTC ETH SOL DOGE XRP PEPE BNB SUI ADA LINK AVAX ZEC'.split())
APPROVAL_WINDOW = 1800
COST = Decimal('.0038')
CODE_SHA = '406ea724aed3c58c5c8877fa51c8dd4d047c2df1ac0bfa3a51918aa5db64f3f0'
SIGNAL_ID = re.compile(r'C[15]-[A-Z]+_USDT-[0-9]{10}')

QUERY = '''
import hashlib, json, pathlib, sqlite3, time
request = json.loads({request!r})
root = pathlib.Path.home() / 'gate_race'
sha = hashlib.sha256((root / 'race.py').read_bytes()).hexdigest()
assert sha == request['sha']
now = int(time.time())
db = sqlite3.connect(f'file:{{root}}/race.db?mode=ro', uri=True, timeout=3)
db.row_factory = sqlite3.Row
db.execute('BEGIN')
held = request['held']
placeholders = ','.join('?' for _ in held) or 'NULL'
rows = db.execute(f"""SELECT s.id, s.cand, s.contract, s.D, s.dir, s.ready_at, s.entry_t,
    s.atr_raw, s.H, s.sig_status, s.sig_exit, s.sig_reason, e.price, p.pct,
    (SELECT b.prices FROM settlement_bars b
     WHERE s.sig_reason='timeout' AND b.source='t5' AND b.contract=s.contract AND b.t=s.sig_exit-300) AS timeout_bar
    FROM signals s JOIN entry_prices e ON e.signal_id=s.id
    JOIN signal_stop_pcts p ON p.signal_id=s.id
    WHERE s.cand IN ('C1','C5') AND s.entry_status='ok' AND
    (s.id IN ({{placeholders}}) OR (s.sig_status='open' AND s.ready_at>=? AND s.entry_t>?))
    ORDER BY s.ready_at, s.id""", (*held, request['started'], now-request['window']))
data = {{'now': now, 'rows': [dict(row) for row in rows]}}
if request['include_forward']:
    data['forward'] = {{cand: {{'samples': 0, 'hits': 0}} for cand in ('C1','C5')}}
    for cand, samples, hits in db.execute("""
        SELECT cand, COUNT(*), SUM(sig_reason='t1')
        FROM signals WHERE cand IN ('C1','C5') AND entry_status='ok' AND sig_status='done'
        GROUP BY cand
    """):
        data['forward'][cand] = {{'samples': samples, 'hits': hits}}
print(json.dumps(data))
'''


def sync(now, started, held, include_forward=False):
    keys = Path.home() / '.ssh_gate_race'
    request = json.dumps(dict(started=started, held=sorted(held), window=APPROVAL_WINDOW, sha=CODE_SHA,
                              include_forward=include_forward))
    try:
        result = subprocess.run(
            ['ssh.exe', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o',
             'StrictHostKeyChecking=yes', '-o', f'UserKnownHostsFile={keys / "known_hosts"}',
             '-o', 'ConnectTimeout=6', '-i', str(keys / 'id_ed25519'), os.environ.get('RACE_SERVER', 'user@race-server'),
             '/usr/bin/timeout 10s /usr/bin/python3 -B -'],
            input=QUERY.format(request=request), text=True, capture_output=True, timeout=18,
            check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        data = json.loads(result.stdout)
        if abs(data['now'] - now) > 60:
            raise ValueError('Server clock mismatch')
        forward = {'observed_at': data['now'], 'strategies': data['forward']} if include_forward else None
        return index(data['rows'], held), forward
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, subprocess.SubprocessError):
        return None, None


def reward_risk(proposal, forward):
    result = dict(status='FAIL', detail='Invalid C1/C5 E1 prices or mode', net_reward_risk=None,
                  net_expectancy=None, round_trip_cost=COST, strategy=proposal.get('strategy'),
                  hits=None, samples=None, p=None, forward_observed_at=None)
    if proposal.get('paper_mode') != 'E1_REPLAY' or proposal.get('strategy') not in CANDIDATES:
        return result
    entry, stop, target = (Fraction(proposal[key]) for key in ('entry', 'stop', 'target'))
    side = 1 if proposal['direction'] == 'LONG' else -1
    if min(entry, stop, target) <= 0 or side * (entry - stop) <= 0 or side * (target - entry) <= 0:
        return result
    cost = entry * Fraction(COST)
    ratio = (side * (target - entry) - cost) / (side * (entry - stop) + cost)
    result.update(net_reward_risk=Decimal(ratio.numerator) / Decimal(ratio.denominator),
                  detail='Forward C1/C5 settlement statistics unavailable or invalid')
    if not isinstance(forward, dict) or type(forward.get('observed_at')) is not int:
        return result
    strategies = forward.get('strategies')
    counts = strategies.get(proposal['strategy']) if isinstance(strategies, dict) else None
    if not isinstance(counts, dict):
        return result
    samples, hits = counts.get('samples'), counts.get('hits')
    if type(samples) is not int or type(hits) is not int or not 0 <= hits <= samples:
        return result
    result.update(samples=samples, hits=hits, forward_observed_at=forward['observed_at'])
    if samples:
        expectancy = (hits * ratio - (samples - hits)) / samples
        result.update(p=Decimal(hits) / Decimal(samples),
                      net_expectancy=Decimal(expectancy.numerator) / Decimal(expectancy.denominator))
    if samples < 20:
        result.update(status='WARN', detail='样本不足，实盘会拦')
    elif expectancy > 0:
        result.update(status='PASS', detail='Net expectancy > 0')
    else:
        result.update(detail='Net expectancy <= 0')
    return result


def prices(row):
    entry = Fraction(row['price'])
    distance = entry * Fraction(row['pct']) * row['dir']
    return tuple(Decimal(v.numerator) / Decimal(v.denominator) for v in (entry, entry - distance, entry + distance))


def index(rows, held=()):
    result = {}
    for row in rows:
        signal = row['id']
        if (not SIGNAL_ID.fullmatch(signal) or row['cand'] not in CANDIDATES or row['contract'] not in UNIVERSE
                or signal != f"{row['cand']}-{row['contract']}-{row['D']}" or signal in result
                or row['dir'] not in (-1, 1) or row['D'] % 3600 or row['H'] != 48 * 3600
                or row['entry_t'] != (int(row['ready_at']) // 300 + 1) * 300
                or row['sig_status'] not in ('open', 'done', 'void')
                or not Decimal(str(row['atr_raw'])).is_finite() or Decimal(str(row['atr_raw'])) <= 0
                or not Fraction('.015') <= Fraction(row['pct']) <= Fraction('.06')
                or min(prices(row)) <= 0):
            raise ValueError('Invalid E1 signal row')
        if row['sig_status'] == 'done' and (
                row['sig_reason'] not in ('stop', 't1', 'timeout') or row['sig_exit'] % 300
                or not row['entry_t'] < row['sig_exit'] <= row['entry_t'] + row['H']):
            raise ValueError('Invalid E1 settlement')
        if row['sig_status'] == 'done' and row['sig_reason'] == 'timeout':
            close = Decimal(json.loads(row['timeout_bar'])[3])
            if not close.is_finite() or close <= 0 or row['sig_exit'] != row['entry_t'] + row['H']:
                raise ValueError('Invalid E1 timeout price')
        result[signal] = row
    if set(held) - result.keys():
        raise ValueError('E1 held signal absent from source')
    return result
