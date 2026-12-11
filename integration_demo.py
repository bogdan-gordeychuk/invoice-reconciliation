"""Reconcile the benchmark snapshot via a local 1C-compatible OData fixture and a Sheets API fixture."""
import csv
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import secrets
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from integrations import invoices_csv, reconcile_snapshot

OUT = Path('/out')
ODATA_PATH = '/accounting/odata/standard.odata/Document_СчетНаОплатуПокупателю'


def main():
    source = list(csv.DictReader((OUT/'invoices.csv').read_text(encoding='utf-8').splitlines()))
    documents = [{'Number': row['invoice'], 'Контрагент_Key': row['customer'],
                  'СуммаДокумента': str(Decimal(row['due_kop']) / 100)} for row in source]
    pages, sent = [], []
    example = {}
    fixture_token = secrets.token_urlsafe(24)

    class Fixture(BaseHTTPRequestHandler):
        def reply(self, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            from urllib.parse import unquote
            target = urlsplit(self.path)
            if unquote(target.path) != ODATA_PATH:
                return self.send_error(404)
            query = parse_qs(target.query)
            if query.get('$orderby') != ['Number'] or query.get('$format') != ['json']:
                return self.send_error(400)
            offset = int(query['$skip'][0])
            limit = int(query['$top'][0])
            items = documents[offset:offset+limit]
            pages.append({'skip': offset, 'rows': len(items)})
            example.update(next((row for row in items if row['Number'] == 'INV-00003'), {}))
            self.reply({'value': items})

        def do_POST(self):
            if self.path != '/v4/spreadsheets/synthetic_book:batchUpdate':
                return self.send_error(404)
            if not secrets.compare_digest(self.headers.get('Authorization',''), f'Bearer {fixture_token}'):
                return self.send_error(401)
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            sent.append(payload)
            self.reply({'replies':[{}]})

    with ThreadingHTTPServer(('127.0.0.1',0),Fixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = f'http://127.0.0.1:{server.server_port}'
        from urllib.parse import quote
        try:
            invoices, calls = invoices_csv(root+quote(ODATA_PATH), list(documents[0]), {})
            assert list(csv.DictReader(io.StringIO(invoices))) == source
            result, request = reconcile_snapshot(invoices, OUT/'payments.csv',
                'http://n8n:5678/webhook/invoice-match', OUT, 'synthetic_book', 7074, root, fixture_token)
        finally:
            server.shutdown()
            thread.join()
    assert sent == [request] and calls == len(pages)
    assert result['replay'] and not result['new_notice']
    assert (result['invoices'], result['payments'], result['auto'], result['manual']) == (1000,1000,920,92)
    changes = request['requests'][0]['updateCells']
    assert len(changes['rows']) == 93 and changes['fields'] == 'userEnteredValue'
    sample_before = [r for r in csv.DictReader((OUT/'payments.csv').read_text().splitlines())
                     if r['invoice'] == 'INV-00003']
    rows = [[x['userEnteredValue']['stringValue'] for x in r['values']] for r in changes['rows']]
    example_after = next(r for r in rows if r[0] == 'INV-00003')
    trace = {'odata': {'entity': ODATA_PATH,'pages':pages, 'invoice':example},
             'bank_transfers':sample_before, 'workflow':result,
             'sheets':{'target': 'Очередь · демо', 'rows':92, 'header':rows[0], 'case':example_after}}
    (OUT/'sheets-request.json').write_text(json.dumps(request, ensure_ascii=False),encoding='utf-8')
    (OUT/'integration-trace.json').write_text(json.dumps(trace, ensure_ascii=False,indent=2),encoding='utf-8')
    report = OUT/'index.html'
    html = report.read_text(encoding='utf-8')
    marker = 'id="integrationTrace" type="application/json">null</script>'
    trace_json = json.dumps(trace, ensure_ascii=False).replace('<',r'\u003c')
    if marker in html:
        report.write_text(html.replace(marker,marker.replace('>null<','>'+trace_json+'<')),encoding='utf-8')
    print(f"OData fixture pages: {pages}. n8n batch unchanged. Sheets updateCells: {len(rows)} rows.")


if __name__ == '__main__':
    main()
