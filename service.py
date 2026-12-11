"""Internal demo API. Only synthetic snapshots in RUB, no billing mutations."""
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).parent
OUT = Path('/out')
MATCH = (ROOT / 'match.sql').read_text()
REASONS = {
    'exact': ('Совпадение', 'Закрыто автоматически'),
    'split': ('Оплата частями', 'Закрыто по сумме переводов'),
    'missing': ('Нет платежа', 'Проверить срок и выписку, не отключать автоматически'),
    'under': ('Недоплата', 'Проверить остаток и возможный второй перевод'),
    'over': ('Переплата', 'Уточнить зачёт или возврат'),
    'payer': ('Другой плательщик', 'Проверить договор и основание оплаты'),
    'double': ('Двойная оплата', 'Сопоставить два банковских ID, проверить возврат'),
    'no_ref': ('Нет номера счёта', 'Запросить назначение платежа'),
    'unknown': ('Неизвестный счёт', 'Проверить номер и период выгрузки'),
}
AUTO = ('exact', 'split')


def parse(text, invoice):
    if not isinstance(text, str):
        raise ValueError('Expected CSV text')
    rows = csv.reader(io.StringIO(text.lstrip('\ufeff')), strict=True)
    header = ['invoice', 'customer', 'due_kop'] if invoice else ['tx', 'invoice', 'payer', 'paid_kop']
    if next(rows, []) != header:
        raise ValueError('CSV header: ' + ','.join(header))
    result, repeats = {}, 0
    for row in rows:
        if len(row) != len(header):
            raise ValueError('Invalid CSV row')
        key, *_, customer, amount = row
        ref = row[0] if invoice else row[1]
        if not re.fullmatch(r'C-[0-9]{1,14}', customer):
            raise ValueError('Invalid customer')
        if (invoice or ref) and not re.fullmatch(r'INV-[0-9]{1,14}', ref):
            raise ValueError('Invalid invoice')
        if not invoice and not re.fullmatch(r'TX-[0-9]{1,14}', key):
            raise ValueError('Invalid payment ID')
        if not re.fullmatch('[1-9][0-9]{0,11}', amount):
            raise ValueError('Amount must be a positive integer in kopecks')
        entry = (customer, int(amount)) if invoice else (ref or None, customer, int(amount))
        if key in result:
            if invoice or result[key] != entry:
                raise ValueError('Repeated invoice or conflicting transaction ID')
            repeats += 1
        result[key] = entry
    if not result and invoice:
        raise ValueError('No invoices')
    return result, repeats


def reconcile(data):
    inv, _ = parse(data['invoices'], True)
    pay, repeated = parse(data['payments'], False)
    batch = hashlib.sha256(json.dumps([inv, pay], sort_keys=True).encode()).hexdigest()
    with psycopg.connect() as db, db.cursor() as cur:
        cur.execute('INSERT INTO batches(id,repeated_rows) VALUES (%s,%s) ON CONFLICT DO NOTHING RETURNING id',
                    (batch, repeated))
        fresh = bool(cur.fetchone())
        if fresh:
            with cur.copy('COPY invoices(batch,ref,customer,due) FROM STDIN') as copy:
                for key, values in inv.items():
                    copy.write_row((batch, key, *values))
            with cur.copy('COPY payments(batch,tx,ref,payer,amount) FROM STDIN') as copy:
                for key, values in pay.items():
                    copy.write_row((batch, key, *values))
            cur.execute(MATCH, {'id': batch})
        cur.execute('SELECT reason,count(*) FROM decisions WHERE batch=%s GROUP BY reason', (batch,))
        counts = dict(cur.fetchall())
    auto = sum(counts.get(k, 0) for k in AUTO)
    return dict(batch=batch, manual=sum(counts.values())-auto, auto=auto, replay=not fresh,
                invoices=len(inv), payments=len(pay), repeated=repeated, counts=counts)


def export_csv(rows):
    buf = io.StringIO()
    out = csv.writer(buf, delimiter=';')
    out.writerow(['Задача', 'Счёт', 'Клиент', 'Плательщик', 'Начислено, ₽', 'Поступило, ₽',
                  'Поступило минус начислено, ₽', 'Операции', 'Причина', 'Следующий шаг'])
    def rub(n):
        return '' if n is None else f"{'-' if n < 0 else ''}{abs(n)//100},{abs(n)%100:02d}"
    for r in rows:
        due, paid = r['due'], r['paid']
        out.writerow([r['case_id'], r['ref'], r['customer'], r['payer'], rub(due), rub(paid),
                      rub(paid-due if due is not None else None), ', '.join(r['operations']),
                      *REASONS[r['reason']]])
    return buf.getvalue()


def finalize(data, branch):
    batch = data['batch']
    with psycopg.connect(row_factory=dict_row) as db:
        reviews = db.execute("""SELECT * FROM decisions WHERE batch=%s AND reason NOT IN ('exact','split')
                                ORDER BY reason,case_id""", (batch,)).fetchall()
        count = len(reviews)
        if count != data['manual'] or branch != ('review' if count else 'clear'):
            raise ValueError('Wrong workflow branch')
        inserted = db.execute("""INSERT INTO notices(batch,branch,manual) VALUES (%s,%s,%s)
                               ON CONFLICT DO NOTHING RETURNING batch""", (batch, branch, count)).fetchone()
        if inserted:
            folder = OUT / 'batches'
            folder.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', dir=folder, encoding='utf-8-sig',
                                             newline='', delete=False) as f:
                f.write(export_csv(reviews))
            os.replace(f.name, folder / (batch + '.csv'))
    return {**data, 'branch': branch, 'new_notice': bool(inserted)}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/health':
            self.reply(200, {'ok': True})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path not in ('/match', '/review', '/clear'):
            return self.send_error(404)
        try:
            n = int(self.headers['Content-Length'] or 0)
            if not 0 < n <= 2_000_000:
                raise ValueError('Missing or oversized request')
            data = json.loads(self.rfile.read(n))
            result = reconcile(data) if self.path == '/match' else finalize(data, self.path[1:])
        except (KeyError, ValueError, TypeError, csv.Error) as exc:
            return self.reply(400, {'error': str(exc)})
        except Exception:
            traceback.print_exc()
            return self.reply(500, {'error': 'Batch failed'})
        self.reply(200, result)


if __name__ == '__main__':
    with psycopg.connect() as db:
        db.execute((ROOT / 'schema.sql').read_text())
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
