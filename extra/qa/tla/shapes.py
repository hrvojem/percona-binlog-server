"""Extract (storage shape -> recovery decision) pairs from TLC state dumps."""
import json, re, sys

def tla(v):
    v = re.sub(r'\[k \|-> "(\w)", n \|-> (\d+)\]', r'("\1",\2)', v)
    v = re.sub(r'\[n \|-> (\d+), k \|-> "(\w)"\]', r'("\2",\1)', v)
    v = v.replace('<<', '[').replace('>>', ']').replace('TRUE', 'True').replace('FALSE', 'False')
    v = re.sub(r'\{\s*\}', 'set()', v)
    return eval(v)

def states(path):
    cur = {}
    for line in open(path):
        line = line.rstrip('\n')
        if line.startswith('State '):
            if cur: yield cur
            cur = {}
        elif line.startswith('/\\ '):
            k, v = line[3:].split(' = ', 1)
            cur[k] = v
        elif cur and line.strip():
            k = list(cur)[-1]; cur[k] += ' ' + line.strip()
    if cur: yield cur

out = {}
for path in sys.argv[1:]:
    for st in states(path):
        if tla(st['pc']) not in ('rec_trunc', 'init_s', 'failed'):
            continue
        s = {k: tla(st[k]) for k in ('vDx', 'vD', 'vM', 'vIx', 'vI', 'vS', 'gc', 'trunc', 'pc')}
        shape = {
            'data': {n: len(s['vD'][n - 1]) for n in sorted(s['vDx'])},
            'meta': {n: m for n, m in enumerate(s['vM'], 1) if m},
            'index': s['vI'] if s['vIx'] else None,
            'smeta': s['vS'],
        }
        key = json.dumps(shape, sort_keys=True)
        if s['pc'] == 'failed':
            dec = {'ok': False}
        else:
            dec = {'ok': True, 'gc': sorted(s['gc']), 'trunc': s['trunc'], 'init': s['pc'] == 'init_s'}
        old = out.get(key)
        # rec_trunc states keep their gc/trunc only until RecTrunc / RecGc run,
        # so the same shape may appear with a partly consumed gc set: keep the
        # first state reached directly by Start (the largest gc set)
        if old is None or (dec['ok'] and old['ok'] and len(dec['gc']) > len(old['gc'])):
            out[key] = dec
        elif old['ok'] != dec['ok']:
            sys.exit(f'inconsistent decision for {key}')
json.dump([{'shape': json.loads(k), 'expect': d} for k, d in out.items()], sys.stdout, indent=0)
