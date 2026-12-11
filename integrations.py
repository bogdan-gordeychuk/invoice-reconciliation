"""Read invoices using 1C OData, reconcile through n8n, replace a Google Sheets tab."""
import argparse
import base64
import csv
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(url, body=None, headers=None):
    req = Request(url, json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                  {'Accept': 'application/json', 'Content-Type': 'application/json', **(headers or {})})
    with build_opener(NoRedirect()).open(req, timeout=60) as response:
        return json.load(response, parse_float=Decimal)


def csv_text(header, rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue()


def normalize_id(value, pattern, mapping):
    raw = str(value).strip()
    key = mapping.get(raw, raw)
    if not re.fullmatch(pattern, key):
        raise ValueError(f'Provide an explicit mapping for the identifier {raw!r}')
    return key


def invoices_csv(url, fields, maps, auth=None):
    """Use server continuation when present, otherwise ordered $skip / $top."""
    limit = 500
    origin = urlsplit(url)
    origin = origin._replace(path=quote(origin.path, safe='/%-._~()'))
    if origin.scheme != 'https' and origin.hostname not in ('127.0.0.1', 'localhost'):
        raise ValueError('1C OData requires HTTPS except for the local test')
    if not origin.hostname or origin.username or origin.password or origin.fragment:
        raise ValueError('Invalid OData URL')
    query = dict(parse_qsl(origin.query))
    query.update({'$format': 'json', '$select': ','.join(fields),
                  '$orderby': fields[0], '$top': limit, '$skip': 0})
    headers = {'Authorization': 'Basic ' + base64.b64encode(auth.encode()).decode()} if auth else {}
    seen_urls, seen_refs, rows = set(), set(), []
    endpoint = lambda: urlunsplit(origin._replace(query=urlencode(query)))
    page_url = endpoint()
    while page_url:
        target = urlsplit(page_url)
        if ((target.scheme, target.netloc, target.path) != (origin.scheme, origin.netloc, origin.path)
                or page_url in seen_urls):
            raise ValueError('Invalid or repeated OData page URL')
        seen_urls.add(page_url)
        data = request_json(page_url, headers=headers)
        records = data['value']
        for document in records:
            ref = normalize_id(document[fields[0]], r'INV-[0-9]{1,14}', maps.get('invoices', {}))
            payer = normalize_id(document[fields[1]], r'C-[0-9]{1,14}', maps.get('customers', {}))
            amount = Decimal(str(document[fields[2]])) * 100
            if ref in seen_refs or not amount.is_finite() or amount != amount.to_integral_value() or amount <= 0:
                raise ValueError(f'Duplicate or invalid amount for {ref}')
            seen_refs.add(ref)
            rows.append((ref, payer, int(amount)))
        next_page = data.get('@odata.nextLink') or data.get('odata.nextLink')
        if next_page:
            page_url = urljoin(page_url, next_page)
        elif len(records) >= limit:
            query['$skip'] = len(rows)
            page_url = endpoint()
        else:
            page_url = None
    return csv_text(('invoice', 'customer', 'due_kop'), rows), len(seen_urls)


def sheets_request(csv_path, batch, sheet_id):
    """UpdateCells clears stale values across the dedicated tab in the same request."""
    with csv_path.open(encoding='utf-8-sig', newline='') as file:
        data = list(csv.reader(file, delimiter=';'))
    if not data:
        raise ValueError('Missing queue header')
    data[0].append('ID пакета')
    for row in data[1:]:
        row.append(batch)
    rows = [{'values': [{'userEnteredValue': {'stringValue': cell}} for cell in row]} for row in data]
    return {'requests': [{'updateCells': {
        'range': {'sheetId': sheet_id, 'startRowIndex': 0, 'startColumnIndex': 0,
                  'endColumnIndex': len(data[0])},
        'rows': rows, 'fields': 'userEnteredValue'
    }}]}, len(data) - 1


def reconcile_snapshot(invoices, payments_path, webhook, out, book, tab, google_root, token):
    result = request_json(webhook, {'invoices': invoices, 'payments': payments_path.read_text(encoding='utf-8-sig')})
    batch = result['batch']
    if not re.fullmatch(r'[0-9a-f]{64}', batch):
        raise ValueError('Invalid batch identifier returned by n8n')
    request, count = sheets_request(out / 'batches' / (batch + '.csv'), batch, tab)
    if count != result['manual']:
        raise ValueError('Queue length differs from the reconciliation result')
    if book:
        if tab < 0 or not re.fullmatch(r'[A-Za-z0-9_-]+', book) or not token:
            raise ValueError('Spreadsheet ID and OAuth token are required')
        request_json(f'{google_root}/v4/spreadsheets/{book}:batchUpdate', request,
                     {'Authorization': 'Bearer ' + token})
    return result, request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--odata-url', required=True, help='1C OData entity URL, optionally with a snapshot $filter')
    parser.add_argument('--fields', nargs=3, default=['Number', 'Контрагент_Key', 'СуммаДокумента'],
                        metavar=('INVOICE', 'CUSTOMER', 'TOTAL'))
    parser.add_argument('--map', type=Path, help='JSON map from source identifiers to invoice and customer IDs')
    parser.add_argument('--payments', type=Path, required=True)
    parser.add_argument('--out', type=Path, default=Path('out'))
    parser.add_argument('--webhook', default='http://127.0.0.1:15678/webhook/invoice-match')
    parser.add_argument('--sheet', required=True, help='Google spreadsheet ID')
    parser.add_argument('--tab', required=True, type=int, help='Numeric gid of a dedicated output tab')
    args = parser.parse_args()
    maps = json.loads(args.map.read_text(encoding='utf-8-sig')) if args.map else {}
    data, pages = invoices_csv(args.odata_url, args.fields, maps, os.environ.get('ONE_C_BASIC'))
    result, _ = reconcile_snapshot(data, args.payments, args.webhook, args.out, args.sheet, args.tab,
                                   'https://sheets.googleapis.com', os.environ.get('GOOGLE_SHEETS_TOKEN'))
    print(json.dumps({**result, 'odata_requests': pages, 'sheets_written': True}, ensure_ascii=False))


if __name__ == '__main__':
    main()
