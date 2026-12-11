"""Reproducible synthetic snapshots. Expected outcomes never enter the webhook."""
import csv
import io
import json
import math
import random
import shutil
import statistics as st
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from psycopg.rows import dict_row

from service import AUTO, OUT, REASONS, export_csv

URL = 'http://n8n:5678/webhook/invoice-match'
SEED = 20261211
N = 20


def csv_text(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\n')
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def make(seed, scale=1):
    rng = random.Random(seed)
    kinds = ['exact'] * (1000 - 100*scale)
    for reason, n in [('split',20), ('under',20), ('over',10), ('payer',8), ('double',5), ('missing',37)]:
        kinds += [reason] * (n*scale)
    rng.shuffle(kinds)
    invoices, payments, expected = [], [], {}

    def transfer(ref, party, amount):
        tx = f'TX-{len(payments)+1:05d}'
        payments.append([tx, ref, party, amount])
        return tx

    for i, kind in enumerate(kinds, 1):
        ref = f'INV-{i:05d}'
        customer = f'C-{rng.randint(1,200):04d}'
        due = rng.randint(15_000, 5_000_000)
        invoices.append([ref, customer, due])
        expected[ref] = kind
        if kind == 'missing':
            continue
        if kind == 'split':
            part = rng.randint(1, due-1)
            transfer(ref, customer, part)
            transfer(ref, customer, due-part)
        elif kind == 'double':
            transfer(ref, customer, due)
            transfer(ref, customer, due)
        elif kind == 'payer':
            transfer(ref, 'C-0999', due)
        elif kind == 'under':
            transfer(ref, customer, due-rng.randint(1,10_000))
        elif kind == 'over':
            transfer(ref, customer, due+rng.randint(1,10_000))
        else:
            transfer(ref, customer, due)
    for i in range(12*scale):
        ref = '' if i < 5*scale else f'INV-{90000+i}'
        tx = transfer(ref, f'C-{rng.randint(1,200):04d}', rng.randint(15_000, 5_000_000))
        expected[tx] = 'unknown' if ref else 'no_ref'
    rng.shuffle(invoices)
    rng.shuffle(payments)
    assert len(invoices) == len(payments) == 1000
    payload = {'invoices': csv_text(['invoice','customer','due_kop'], invoices),
               'payments': csv_text(['tx','invoice','payer','paid_kop'], payments)}
    return payload, expected, {tx:amount for tx,_,_,amount in payments}


def post(payload, url=URL):
    req = Request(url, json.dumps(payload).encode(), {'Content-Type':'application/json'})
    start = time.perf_counter_ns()
    try:
        with urlopen(req, timeout=45) as response:
            raw = response.read()
    except HTTPError as err:
        if err.code != 400:
            print(err.code, err.read().decode()[:600])
        raise
    ms = (time.perf_counter_ns()-start)/1e6
    return json.loads(raw), round(ms, 3)


def validate(db, result, expected, amounts):
    batch = result['batch']
    rows = db.execute("""SELECT case_id,ref,customer,payer,due,paid,operations,reason
                         FROM decisions WHERE batch=%s ORDER BY reason,case_id""",(batch,)).fetchall()
    assert {r['case_id']:r['reason'] for r in rows} == expected
    assert result['counts'] == dict(Counter(expected.values()))
    assert result['auto'] == sum(k in AUTO for k in expected.values())
    assert result['payments'] == result['invoices'] == 1000
    used = [t for row in rows for t in row['operations']]
    assert len(used) == len(set(used)) == len(amounts) and set(used)==set(amounts)
    assert all(sum(amounts[t] for t in r['operations']) == r['paid'] for r in rows)
    assert sum(r['paid'] for r in rows)==sum(amounts.values())
    manual = [r for r in rows if r['reason'] not in AUTO]
    assert result['manual']==len(manual)
    assert result['branch']==('review' if manual else 'clear')
    assert db.execute('SELECT count(*) AS n FROM notices WHERE batch=%s',(batch,)).fetchone()['n']==1
    with (OUT / 'batches' / (batch+'.csv')).open(encoding='utf-8-sig',newline='') as f:
        report = list(csv.reader(f,delimiter=';'))
    assert [r[0] for r in report[1:]] == [r['case_id'] for r in manual]
    return rows


def main():
    assert __debug__, 'Run Python without -O'
    timings = []
    with psycopg.connect(row_factory=dict_row, autocommit=True) as db:
        pg = db.execute("SHOW server_version").fetchone()['server_version']
        for i in range(-1,N):
            sample, truth, amounts = make(SEED+i)
            result, ms = post(sample)
            assert not result['replay'] and result['new_notice'], 'Use a fresh database'
            details = validate(db, result, truth, amounts)
            print('warmup' if i==-1 else i+1, ms, result['auto'], result['manual'], flush=True)
            if i<0:
                warmup = ms
                continue
            timings.append([i+1,SEED+i,ms,result['auto'],result['manual'],result['batch']])
            if i==0:
                master, answers, transfers, cases, primary = sample, truth, amounts, details, result
        scenarios = {}
        for name, scale in [('clean',0), ('stress',2)]:
            sample, truth, amounts = make(SEED,scale)
            result, _ = post(sample)
            validate(db, result, truth, amounts)
            scenarios[name] = result
        replay, _ = post(master)
        assert replay['replay'] and not replay['new_notice'] and replay['batch']==primary['batch']
        validate(db, replay, answers, transfers)
        first = master['payments'].splitlines()[1]
        dupe = {**master,'payments':master['payments'] + first + '\n'}
        duplicate, _ = post(dupe)
        assert duplicate['repeated']==1 and duplicate['replay']
        assert duplicate['batch']==primary['batch'] and not duplicate['new_notice']
        lines = master['payments'].splitlines()
        shuffled = {**master, 'payments':'\n'.join([lines[0], *reversed(lines[1:])])+'\n'}
        reordered, _ = post(shuffled)
        assert reordered['batch']==primary['batch'] and not reordered['new_notice']
        validate(db, duplicate, answers, transfers)
        # The same bank ID with different amounts must stop ingestion before matching.
        invalid = {**master,'payments':master['payments'] + first.rsplit(',',1)[0] + ',1\n'}
        before = db.execute('SELECT count(*) AS n FROM batches').fetchone()
        try:
            post(invalid,'http://127.0.0.1:8080/match')
        except HTTPError as err:
            assert err.code==400 and b'conflicting transaction ID' in err.read()
        else:
            raise AssertionError('Conflicting transfer was accepted')
        assert db.execute('SELECT count(*) AS n FROM batches').fetchone()==before
    times = [r[2] for r in timings]
    result = dict(primary=primary, scenarios=scenarios, timings=times, warmup=warmup,
                  median=round(st.median(times),3), p95=sorted(times)[math.ceil(.95*N)-1],
                  min=min(times), max=max(times), seed=SEED, n=N, postgres=pg,
                  python=sys.version.split()[0], psycopg=psycopg.__version__,
                  checks={'decisions_per_run':len(cases),'manual_payment_ids':sum(
                      len(r['operations']) for r in cases if r['reason'] not in AUTO),
                      'paid_kop':sum(transfers.values()),'repeat_new_notices':0,'reordered_new_notices':0,
                      'duplicate_rows_ignored':duplicate['repeated'],'conflict_http_status':400})
    for name,text in master.items():
        (OUT/(name+'.csv')).write_text(text)
    queue = OUT / 'batches' / (primary['batch'] + '.csv')
    shutil.copyfile(queue,OUT/'review.csv')
    (OUT/'all.csv').write_text(export_csv(cases),encoding='utf-8-sig',newline='')
    (OUT/'runs.csv').write_text(csv_text(['run','seed','ms','auto','manual','sha256'],timings))
    (OUT/'metrics.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    (OUT/'cases.json').write_text(json.dumps(cases,ensure_ascii=False))
    (OUT/'notice.txt').write_text(f"Проверка завершена. Автоматически закрыто {primary['auto']} счетов. "
                                 f"Количество задач в очереди review.csv составляет {primary['manual']}.\n")
    make_report(result, cases)
    print(f"Median {result['median']} ms, p95 {result['p95']} ms. Output: out/index.html")


def make_report(metrics, cases):
    data = json.dumps(dict(metrics=metrics, cases=cases, reasons=REASONS), ensure_ascii=False)
    page = Path(__file__).with_name('report.html').read_text()
    (OUT/'index.html').write_text(page.replace('__REPORT_DATA__',data.replace('<',r'\u003c')))


if __name__ == '__main__':
    main()
