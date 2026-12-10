#!/bin/python
# SPDX-FileCopyrightText: 2022 Leroy Hopson <copyright@leroy.nix.nz>
#
# SPDX-License-Identifier: CC0-1.0

import re
import requests
import json
import csv
import sqlite3
import dateutil.parser
import pandas as pd
import math
import warnings
from collections import deque
from datetime import datetime, timedelta, timezone
from io import StringIO
from requests.adapters import HTTPAdapter, Retry
from tabula import read_pdf
from urllib.error import HTTPError

USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/79.0.3945.79 Safari/537.36'
HEADERS = {'User-Agent': USER_AGENT, 'Accept-Langage': 'en-NZ'}

con = sqlite3.connect("quotes.db")
cur = con.cursor()

# Use a requests Session in order to enable retries.
session = requests.Session()
retries = Retry(total=5, backoff_factor=1)
session.mount("https://", HTTPAdapter(max_retries=retries))

cur.execute('''CREATE TABLE IF NOT EXISTS quotes
               (symbol text, date text, price real)''')
cur.execute(
    "CREATE UNIQUE INDEX IF NOT EXISTS symbol_date_idx ON quotes (symbol, date)")
con.commit()


def _numeric_parts(raw):
    parts = re.split(r"[/\-. ]", str(raw).strip())
    return [int(p) for p in parts[:2]] if all(p.isdigit() for p in parts[:2]) else None


def infer_day_first(column):
    """Work out NZ (day first) vs US (month first) order from a whole column.

    Any value whose first part is > 12 must be day first, and any whose second
    part is > 12 must be month first. Returns None if the column is ambiguous
    or inconsistent.
    """
    day_first = month_first = False
    for raw in column:
        parts = _numeric_parts(raw)
        if not parts:
            continue
        day_first |= parts[0] > 12
        month_first |= parts[1] > 12
    if day_first == month_first:
        return None
    return day_first


def date_formats(day_first=None):
    orders = {True: ("dm",), False: ("md",), None: ("md", "dm")}[day_first]
    formats = [
        f"%{o[0]}{sep}%{o[1]}{sep}%{y}"
        for sep in ("/", "-", ".", " ")
        for o in orders
        for y in ("Y", "y")
    ]
    # Formats with a month name or a leading year are unambiguous.
    formats += [
        f"%d{sep}%{m}{sep}%{y}"
        for sep in ("/", "-", " ")
        for m in ("b", "B")
        for y in ("Y", "y")
    ]
    return formats + ["%Y-%m-%d", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y",
                      "%d %b, %Y"]


def parse_latest_date(raw, column=(), max_future_days=2):
    """Parse the date of a *latest* price whose format keeps changing.

    NZ vs US order is inferred from the whole column of dates when possible.
    If the column does not settle it, every order is tried and the candidate
    closest to today wins. Future dates are rejected, and the raw value is
    included in the error so failures are easy to diagnose.
    """
    raw = str(raw).strip()
    today = datetime.today()
    candidates = set()
    for fmt in date_formats(infer_day_first(column)):
        try:
            candidates.add(datetime.strptime(raw, fmt))
        except ValueError:
            pass
    candidates = [c for c in candidates
                  if (c - today).days <= max_future_days]
    assert candidates, f"Could not parse date {raw!r} in any known format."
    return min(candidates, key=lambda c: abs((c - today).days))


# FND40819.NZ Foundation Series Total World Fund
res = session.get(
    "https://www.fundrock.com/fundrock-new-zealand/frnz-documents-and-reporting/",
    headers=HEADERS)
table = pd.read_html(res.content)[2]
for fund in table.iterrows():
    if fund[1][0] != "Foundation Series Total World Fund":
        continue
    price = fund[1][2]
    date = parse_latest_date(fund[1][1], column=table[1])
    assert date and price, "Could not determine date and/or price."
    con.execute("REPLACE INTO quotes VALUES('FND40819.NZ', ?, ?)",
                [date.strftime('%Y-%m-%d'), price])
    con.commit()

# FND1423.NZ Harbour NZ Index Shares Fund
res = session.get("https://www.harbourasset.co.nz/our-funds/index-shares/",
                  headers=HEADERS, timeout=120)
table = pd.read_html(StringIO(res.text))[2]
for _, row in table.iterrows():
    date, price = row["Date"], row["Unit Price NZD"]
    if not str(date)[:2] == '20':  # skip footnote row
        continue
    assert date and price, "Could not determine date and/or price."
    con.execute("REPLACE INTO quotes VALUES('FND1423.NZ', ?, ?)", [date, price])
    con.commit()

# FUEMAV30.VN MAFM VN30 ETF
# FUEVN100.VN VinaCapital VN100 ETF
session.get("https://finance.vietstock.vn/FUEVN100-vn100-etf.htm", headers=HEADERS)
cookies = {c.name: c.value for c in session.cookies}
end_ts = int(datetime.now().timestamp())
start_ts = int((datetime.now() - timedelta(days=30)).timestamp())
for symbol, code in [('FUEMAV30', 'FUEMAV30.VN'), ('FUEVN100', 'FUEVN100.VN')]:
    res = session.get(
        f"https://api.vietstock.vn/ta/history?symbol={symbol}&resolution=D&from={start_ts}&to={end_ts}&countback=30",
        headers={**HEADERS, 'Referer': 'https://finance.vietstock.vn/'},
        cookies=cookies,
    )
    data = res.json()
    if isinstance(data, str):
        data = json.loads(data)
    assert data.get('s') == 'ok', f"Unexpected API response for {symbol}: {data}"
    for ts, price in zip(data['t'], data['c']):
        date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d')
        assert date and price, "Could not determine date and/or price."
        con.execute("REPLACE INTO quotes VALUES(?, ?, ?)", [code, date, price])
        con.commit()

# FND78.NZ Mercer Macquarie NZ Cash Fund
res = session.get(
    "https://digital.feprecisionplus.com/mercer-nz/en-au/MercerNZ/DownloadTool/GetPriceHistory?jsonString=%7B%22GrsProjectId%22%3A%2217200147%22%2C%22ProjectName%22%3A%22mercer-nz%22%2C%22ToolId%22%3A16%2C%22LanguageId%22%3A%227%22%2C%22LanguageCode%22%3A%22en-au%22%2C%22UnitHistoryFilters%22%3A%7B%22CitiCode%22%3A%22XOCV%22%2C%22Universe%22%3A%22GL%22%2C%22TypeCode%22%3A%22FGL%3AXOCV%22%2C%22BaseCurrency%22%3A%22NZD%22%2C%22PriceType%22%3A2%2C%22TimePeriod%22%3A%221%22%7D%7D", headers=HEADERS)
data = res.json()
for item in data['DataList']:
    price = item['Price']['Price']['Amount']
    date = dateutil.parser.parse(
        item['Price']['PriceDate']).strftime('%Y-%m-%d')
    assert date and price, "Could not determine date and/or price."
    con.execute("REPLACE INTO quotes VALUES('FND78.NZ', ?, ?)",
                [date, price])
    con.commit()

# FND452.NZ UniSaver Growth
res = session.get(
    "https://www.unisaver.co.nz/investments/latest-returns/#compare",
    headers=HEADERS)
table = pd.read_html(StringIO(res.text))[0]
date = datetime.strptime(
    table.columns[1], 'Current price %d/%m/%Y').strftime('%Y-%m-%d')
price = float(table[table.columns[1]][1].replace('$', ''))
assert date and price, "Could not determine date and/or price."
con.execute("REPLACE INTO quotes VALUES('FND452.NZ', ?, ?)", [date, price])
con.commit()
headers = {'Origin': 'https://www.youraccountonline.com'}
data = {
    "Request": {
        "Resource": "Superfacts",
        "Action": "GetPubUnitPriceHistory",
        "ParamData": {
            "UPHistStartDate": (
                datetime.now() -
                timedelta(
                    days=45)).strftime("%d/%m/%Y"),
            "FullHistory": True,
            "ClientCode": "NZUSS",
            "DatabaseCode": "UNINZ"}}}
res = session.post(
    "https://secure.superfacts.com/sfsvc/v5/jsonutilsvc/JSONUtilityService.svc/ProcessPubRequest",
    headers=(
        HEADERS | headers),
    data=json.dumps(data))
res.encoding = 'utf-8-sig'
unit_prices = res.json()['ResultData']['UnitPriceData']['UnitPrices']
for unit_price in unit_prices:
    if unit_price['Code'] == 'USGROW_DEF':
        date = datetime.strptime(
            unit_price['EffectiveStartDate'],
            '%d/%m/%Y').strftime('%Y-%m-%d')
        price = float(unit_price['ExitPrice'])
        assert date and price, "Could not determine date and/or price."
        con.execute(
            "REPLACE INTO quotes VALUES('FND452.NZ', ?, ?)", [
                date, price])
        con.commit()

# FND8205.NZ Mercer NZ Shares Passive Fund
res = session.get(
    "https://digital.feprecisionplus.com/mercer-nz/en-au/MercerNZ/DownloadTool/GetPriceHistory?jsonString=%7B%22GrsProjectId%22%3A%2217200147%22%2C%22ProjectName%22%3A%22mercer-nz%22%2C%22ToolId%22%3A16%2C%22LanguageId%22%3A%227%22%2C%22LanguageCode%22%3A%22en-au%22%2C%22UnitHistoryFilters%22%3A%7B%22CitiCode%22%3A%22WTCZ%22%2C%22Universe%22%3A%22GL%22%2C%22TypeCode%22%3A%22FGL%3AWTCZ%22%2C%22BaseCurrency%22%3A%22NZD%22%2C%22PriceType%22%3A2%2C%22TimePeriod%22%3A%221%22%7D%7D", headers=HEADERS)
data = res.json()
for item in data['DataList']:
    price = item['Price']['Price']['Amount']
    date = dateutil.parser.parse(
        item['Price']['PriceDate']).strftime('%Y-%m-%d')
    assert date and price, "Could not determine date and/or price."
    con.execute("REPLACE INTO quotes VALUES('FND8205.NZ', ?, ?)",
                [date, price])
    con.commit()

# FND43092.NZ Hedeged Global Bond Fund
res = session.get(
    "https://d1g0vrcwq8cgqg.cloudfront.net/unit-prices/invhedgedglobalbond.csv",
    headers=HEADERS)
data = csv.reader(res.text.splitlines())
header = next(data)
for row in data:
    date = datetime.strptime(row[0], '%d-%m-%Y').strftime('%Y-%m-%d')
    price = row[1]
    assert date and price, "Could not determine date and/or price."
    con.execute("REPLACE INTO quotes VALUES('FND43092.NZ', ?, ?)",
                [date, price])
con.commit()

# FND9381.NZ NZ Bond Fund
res = session.get(
    "https://d1g0vrcwq8cgqg.cloudfront.net/unit-prices/nzbond.csv",
    headers=HEADERS)
data = csv.reader(res.text.splitlines())
header = next(data)
for row in data:
    date = datetime.strptime(row[0], '%d-%m-%Y').strftime('%Y-%m-%d')
    price = row[1]
    assert date and price, "Could not determine date and/or price."
    con.execute("REPLACE INTO quotes VALUES('FND9381.NZ', ?, ?)",
                [date, price])
con.commit()

con.close()
