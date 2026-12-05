"""Synthetic NSE files in each published layout. Made up for tests, not real market data."""

from __future__ import annotations

import io
import zipfile
from datetime import date

UDIFF_HEADER = (
    "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,"
    "FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,"
    "LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,"
    "TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4"
)

STOCKS = [  # isin, symbol, series, open, high, low, close, prev, volume
    ("INE000A01011", "AAA", "EQ", 100.0, 105.0, 99.0, 104.0, 100.0, 1000),
    ("INE000B01011", "BBB", "EQ", 50.0, 51.0, 48.5, 49.0, 50.5, 2000),
    ("INE000C01011", "CCC", "BE", 20.0, 20.0, 19.0, 19.5, 20.0, 300),
    ("INE000D01011", "DDD", "SM", 75.0, 75.0, 75.0, 75.0, 74.0, 1200),
]


def udiff(d: date, stocks=STOCKS, extra_rows: list[str] | None = None) -> bytes:
    lines = [UDIFF_HEADER]
    for i, (isin, sym, ser, o, h, lo, c, p, v) in enumerate(stocks, start=1):
        lines.append(
            f"{d:%Y-%m-%d},{d:%Y-%m-%d},CM,NSE,STK,{1000 + i},{isin},{sym},{ser},,,,,{sym} LTD,"
            f"{o},{h},{lo},{c},{c},{p},,{c},,,{v},{v * c},{v // 10 or 1},F1,1,,,,,"
        )
    lines += extra_rows or []
    return ("\n".join(lines) + "\n").encode()


def legacy(d: date, stocks=STOCKS) -> bytes:
    lines = [
        "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,"
        "TOTALTRADES,ISIN,"
    ]
    for isin, sym, ser, o, h, lo, c, p, v in stocks:
        lines.append(
            f"{sym},{ser},{o},{h},{lo},{c},{c},{p},{v},{v * c},{d:%d-%b-%Y}".upper()
            + f",{v // 10 or 1},{isin},"
        )
    return ("\n".join(lines) + "\n").encode()


def mto(d: date, stocks=STOCKS) -> bytes:
    lines = [
        "Security Wise Delivery Position - Compulsory Rolling Settlement",
        f"10,MTO,{d:%d%m%Y},123456789,0000123",
        f"Trade Date <{d:%d-%b-%Y}>,Settlement Type <N>".upper().replace("TRADE DATE", "Trade Date")
        .replace("SETTLEMENT TYPE", "Settlement Type"),
        "Record Type,Sr No,Name of Security,Quantity Traded,Deliverable Quantity(gross across "
        "client level),% of Deliverable Quantity to Traded Quantity",
    ]  # fmt: skip
    for i, (_, sym, ser, *_, v) in enumerate(stocks, start=1):
        deliv = v // 2
        lines.append(f"20,{i},{sym},{ser},{v},{deliv},{deliv / v * 100:.2f}")
    return ("\n".join(lines) + "\n").encode()


def zipped(name: str, content: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, content)
    return buf.getvalue()
