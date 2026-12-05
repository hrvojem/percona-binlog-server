#!/usr/bin/env python3
"""Run PBS storage recovery on every storage shape the TLA+ model reaches
after a crash and compare its decision with the model's.

usage: conform.py <shapes.json> <binlog_server> <source storage dir> <workdir>

<source storage dir> may be 'synthetic': binlog bytes are then made up
(the magic payload and filler), which is enough because recovery reads
sizes, never events.

The source storage provides real binlog bytes for binlog.000001..4. A model
data file of length 0 / 1 / 2 units becomes an empty file / the 4-byte magic
payload / the whole source binlog; a metadata size of 1 / 2 units becomes 4 /
the whole binlog size. 'fetch' builds the storage (running the recovery)
before it connects, so pointing it at a closed port runs the recovery only.
"""
import json, os, shutil, subprocess, sys

shapes_path, binsrv, src, work = sys.argv[1:5]
work = os.path.abspath(work)
shapes = json.load(open(shapes_path))
if src == 'synthetic':
    # recovery never parses events: the binlog magic and filler bytes do
    src_bytes = {n: b'\xfebin' + bytes([n]) * (1000 + 37 * n)
                 for n in range(1, 5)}
    meta_tpl = {'version': 1, 'size': 0,
                'min_timestamp': '2026-01-01T00:00:00',
                'max_timestamp': '2026-01-01T00:00:01',
                'last_sequence_number': 1}
else:
    src_bytes = {n: open(f'{src}/binlog.{n:06d}', 'rb').read()
                 for n in range(1, 5)}
    meta_tpl = json.load(open(f'{src}/binlog.000001.json'))

def unit_bytes(n, units):
    return {0: b'', 1: src_bytes[n][:4], 2: src_bytes[n]}[units]

def meta_size(n, units):
    return {1: 4, 2: len(src_bytes[n])}[units]

def build(shape, d):
    st = f'{d}/storage'
    os.makedirs(st)
    if shape['smeta']:
        open(f'{st}/metadata.json', 'w').write('{"version":1,"mode":"position"}')
    for n, u in shape['data'].items():
        open(f'{st}/binlog.{int(n):06d}', 'wb').write(unit_bytes(int(n), u))
    for n, u in shape['meta'].items():
        m = dict(meta_tpl, size=meta_size(int(n), u))
        open(f'{st}/binlog.{int(n):06d}.json', 'w').write(json.dumps(m))
    if shape['index'] is not None:
        open(f'{st}/binlog.index', 'w').write(
            ''.join(f'./binlog.{n:06d}\n' for n in shape['index']))
    os.makedirs(f'{d}/ls')
    cfg = {
        'instance': {'local_settings_path': f'{d}/ls'},
        'logger': {'level': 'info', 'file': f'{d}/binsrv.log'},
        'connection': {'host': '127.0.0.1', 'port': 1, 'user': 'rpl',
                       'password': '', 'connect_timeout': 2,
                       'read_timeout': 2, 'write_timeout': 2},
        'replication': {'server_id': 4242, 'idle_time': 1,
                        'verify_checksum': True, 'mode': 'position'},
        'replication_source': {
            'port': 65535, 'server_id': 142,
            'server_uuid': '00000000-0000-0000-0000-00000000008e',
            'read_timeout': 60, 'write_timeout': 60,
            'require_secure_transport': False,
            'authentication': {'user': 'unused', 'password': 'unused',
                               'plugin': 'caching_sha2_password'}},
        'storage': {'backend': 'file', 'uri': f'file://{st}'},
    }
    json.dump(cfg, open(f'{d}/cfg.json', 'w'))
    return st

def expected_objects(shape, exp):
    data = {int(n): u for n, u in shape['data'].items()}
    meta = {int(n): u for n, u in shape['meta'].items()}
    for k, n in exp['gc']:
        (data if k == 'D' else meta).pop(n, None)
    if exp['trunc']:
        data[exp['trunc']] = meta[exp['trunc']]
    objs = {f'binlog.{n:06d}': len(unit_bytes(n, u)) for n, u in data.items()}
    objs.update({f'binlog.{n:06d}.json': None for n in meta})
    if shape['index'] is not None:
        objs['binlog.index'] = None
    objs['metadata.json'] = None
    return objs

def actual_objects(st):
    return {f: (os.path.getsize(f'{st}/{f}') if not f.endswith(('.json', '.index')) else None)
            for f in os.listdir(st)}

results = []
for i, case in enumerate(shapes):
    shape, exp = case['shape'], case['expect']
    d = f'{work}/c{i:03d}'
    shutil.rmtree(d, ignore_errors=True)
    st = build(shape, d)
    p = subprocess.run([binsrv, 'fetch', f'{d}/cfg.json'], capture_output=True,
                       text=True, timeout=60)
    log = open(f'{d}/binsrv.log').read() if os.path.exists(f'{d}/binsrv.log') else ''
    text = p.stdout + p.stderr + log
    # the recovery passed if the operation reached the connection attempt
    passed = 'unable to establish connection to mysql server' in text
    errors = [l for l in text.splitlines() if 'error' in l.lower()][:3]
    r = {'case': i, 'shape': shape, 'expect_ok': exp['ok'], 'real_passed_recovery': passed,
         'errors': errors}
    if exp['ok'] and passed:
        want, got = expected_objects(shape, exp), actual_objects(st)
        r['objects_match'] = want == got
        if want != got:
            r['want'], r['got'] = want, got
    r['agree'] = (exp['ok'] == passed) and r.get('objects_match', True)
    results.append(r)
    print(json.dumps(r), flush=True)
bad = [r for r in results if not r['agree']]
print(json.dumps({'cases': len(results), 'disagree': len(bad),
                  'disagreeing': [r['case'] for r in bad]}))
