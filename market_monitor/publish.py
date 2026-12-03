"""Render a snapshot to Google Sheets without spreadsheet calculations."""
import json
from math import isfinite
from urllib.parse import quote

TABS = {'最新': 0, 'OHLCV': 1}
TITLE = ['項目', '銘柄', '市場', '価格単位', '状態', 'ソース時刻 UTC',
         '取得時刻 UTC', '出典', '主要データ JSON', '品質・欠損']
CHART_TITLE = ['銘柄', '市場', '価格単位', '足', '取得時刻 UTC', '出典', '本数', 'OHLCV JSON']
FRESHNESS = ('読取時点で取得から600秒を超える価格・OI・資金調達率は期限切れ。'
             'ソース時刻のない値は市場時刻未検証。足・オンチェーンは各データの時点を確認。')
ANALYSIS = ('確認済み事実、Python計算、上昇根拠、下落根拠、反証結果、総合判断、'
            '無効化条件、確信度、未取得・未検証、時刻・出典。両方向を検証し、'
            '騙し・流動性・短期需給・指標間矛盾を確認。根拠が足りない場合は方向判断を保留。'
            '表にない数値はPythonで計算し、実行できない場合は計算結果を提示しない。')


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def tables(snapshot):
    stamp = snapshot['completed_at']
    main = [TITLE,
            ['スナップショット', '', '', '', '手動または定期取得', '', stamp, '', '', FRESHNESS],
            ['分析ルール', '', '', '', '', '', '', '', '', ANALYSIS]]
    chart = [CHART_TITLE]
    for row in snapshot['records']:
        data = dict(row['data']) if row['data'] is not None else None
        if row['kind'] == 'candles' and data:
            bars = data.pop('candles')
            for offset in range(0, len(bars), 75):
                chunk = bars[offset:offset + 75]
                chart.append([row['asset'], row['market'], row['quote'], data['interval'],
                              row['retrieved_at'], row['source'], len(chunk),
                              compact({'fields':data['candle_fields'], 'bars':chunk})])
        if row['kind'] == 'trades' and data:
            data.pop('trade_times_ms')
            data.pop('cvd_series')
        main.append([row[k] for k in ['kind','asset','market','quote','status','observed_at',
                                     'retrieved_at','source']] + [compact(data), ' / '.join(row['warnings'])])
    for asset, check in snapshot['cross_checks'].items():
        main.append(['独立照合',asset,'spot','JPY',check['status'],'',stamp,'',compact(check),''])
    for name, reason in snapshot['gaps'].items():
        main.append([name,'','','','未取得・未検証','','','','',reason])
    return {'最新': main, 'OHLCV': chart}


def cell(value):
    if value is None or value == '':
        return {}
    if isinstance(value, (float, int)) and isfinite(value):
        return {'userEnteredValue': {'numberValue': value}}
    if len(str(value)) > 50_000:
        raise ValueError('Sheets cell size exceeded')
    return {'userEnteredValue': {'stringValue':str(value)}}


def batch(snapshot, *, full_range=True):
    requests = []
    for name, rows in tables(snapshot).items():
        values = [{'values':[cell(value) for value in row]} for row in rows]
        request = dict(rows=values, fields='userEnteredValue')
        if full_range:
            # An explicit range clears previous trailing rows in the same atomic write.
            request['range'] = dict(sheetId=TABS[name], startRowIndex=0, endRowIndex=150,
                                    startColumnIndex=0, endColumnIndex=len(rows[0]))
        else:
            request['start'] = dict(sheetId=TABS[name], rowIndex=0, columnIndex=0)
        if len(rows) > 150:
            raise ValueError('snapshot exceeds managed sheet range')
        requests.append({'updateCells':request})
    return {'requests':requests}


def publish(snapshot, spreadsheet_id, credentials_path):
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession

    credentials = Credentials.from_service_account_file(
        credentials_path, scopes=['https://www.googleapis.com/auth/spreadsheets'])
    url = f'https://sheets.googleapis.com/v4/spreadsheets/{quote(spreadsheet_id,safe="")}'
    with AuthorizedSession(credentials) as session:
        metadata = session.get(url, params={'fields':'sheets.properties'}, timeout=20)
        metadata.raise_for_status()
        actual = {s['properties']['title']:s['properties']['sheetId']
                  for s in metadata.json()['sheets']}
        if any(actual.get(name) != sheet_id for name, sheet_id in TABS.items()):
            raise ValueError('destination tabs differ from configured market workbook')
        response = session.post(f'{url}:batchUpdate', json=batch(snapshot), timeout=45)
        response.raise_for_status()
        marker = session.get(f'{url}/values/{quote("最新!G2",safe="")}', timeout=20)
        marker.raise_for_status()
        if marker.json().get('values') != [[snapshot['completed_at']]]:
            raise ValueError('published snapshot timestamp could not be verified')
