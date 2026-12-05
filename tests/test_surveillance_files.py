"""WP B4: surveillance list readers, on synthetic CSVs in plausible layouts."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from pi.config import load_all
from pi.guard import rules as guard
from pi.ingest import surveillance_files as sf
from pi.ingest.parsers import ParseError
from pi.store.clock import IST

D = date(2026, 11, 20)
AT = datetime(2026, 11, 23, 19, tzinfo=IST)
RULES = load_all(Path(__file__).resolve().parents[1] / "config").rules.guard


def parse(text: str, name: str = "gsm_20-11-2026.csv"):
    return sf.parse(text.encode(), name)


def stages(out) -> list[tuple[str, str | None, str]]:
    if isinstance(out, list):
        return [r for o in out for r in stages(o)]
    return list(zip(out.frame["symbol"], out.frame["isin"], out.frame["stage"], strict=True))


def test_canonical_pattern_equals_the_guards() -> None:
    assert guard.STAGE.pattern == sf.CANONICAL_STAGE


def test_gsm_roman_and_arabic_stages() -> None:
    out = parse(
        "Sr No,Symbol,Security Name,ISIN,GSM Stage\n"
        "1,AAA,Aaa Ltd,INE000A01011,Stage I\n"
        "2,BBB,Bbb Ltd,INE000B01011,Stage 3\n"
        "3,CCC,Ccc Ltd,,VI\n"
        "4,DDD,Ddd Ltd,INE000D01011,4\n"
    )
    assert (out.source, out.fmt, out.trade_date) == ("surveillance_gsm", sf.FMT, D)
    assert stages(out) == [
        ("AAA", "INE000A01011", "GSM-1"),
        ("BBB", "INE000B01011", "GSM-3"),
        ("CCC", None, "GSM-6"),
        ("DDD", "INE000D01011", "GSM-4"),
    ]
    assert out.frame.columns == ["list_date", "symbol", "isin", "stage"]


def test_esm_list_with_generic_stage_column() -> None:
    text = "Symbol,ISIN,Stage\nAAA,INE000A01011,Stage II\nBBB,INE000B01011,1\n"
    out = parse(text, "ESM-20112026.csv")
    assert out.source == "surveillance_esm"
    assert [s for *_, s in stages(out)] == ["ESM-2", "ESM-1"]


def test_asm_from_column_names() -> None:
    out = parse(
        "Symbol,ISIN,Long Term ASM Stage,Short Term ASM Stage\n"
        "AAA,INE000A01011,Stage II,\n"
        "BBB,INE000B01011,,1\n"
        "CCC,INE000C01011,IV,Stage II\n",
        "asm_2026-11-20.csv",
    )
    assert [(o.source, o.frame.height) for o in out] == [
        ("surveillance_asm_lt", 2),
        ("surveillance_asm_st", 2),
    ]
    assert sorted((s, st) for s, _, st in stages(out)) == [
        ("AAA", "ASM-LT-2"),
        ("BBB", "ASM-ST-1"),
        ("CCC", "ASM-LT-4"),
        ("CCC", "ASM-ST-2"),
    ]


def test_asm_from_labels() -> None:
    out = parse(
        "Symbol,ISIN,Stage\nAAA,INE000A01011,LTASM Stage II\nBBB,INE000B01011,ST-ASM Stage 1\n"
        "CCC,INE000C01011,Long Term ASM Stage III\n",
        "list-20112026.csv",
    )
    assert sorted(o.source for o in out) == ["surveillance_asm_lt", "surveillance_asm_st"]
    assert sorted(s for *_, s in stages(out)) == ["ASM-LT-2", "ASM-LT-3", "ASM-ST-1"]


def test_asm_single_term_file_gives_one_parsed() -> None:
    out = parse("Symbol,ISIN,Stage\nAAA,INE000A01011,LTASM Stage II\n", "asm_20112026.csv")
    assert not isinstance(out, list)
    assert out.source == "surveillance_asm_lt"


@pytest.mark.parametrize(
    ("title", "name", "source"),
    [
        ("Long Term ASM list\n", "asm_20-11-2026.csv", "surveillance_asm_lt"),
        ("", "asm_st_20-11-2026.csv", "surveillance_asm_st"),
        ("", "LT_ASM_20-11-2026.csv", "surveillance_asm_lt"),
        ("", "asm_longterm_20-11-2026.csv", "surveillance_asm_lt"),
        ("", "asm_shortterm_20-11-2026.csv", "surveillance_asm_st"),
    ],
)
def test_asm_term_from_title_or_filename(title: str, name: str, source: str) -> None:
    out = parse(f"{title}Symbol,ISIN,ASM Stage\nAAA,INE000A01011,Stage 1\n", name)
    assert out.source == source


def test_asm_term_conflict_raises() -> None:
    with pytest.raises(ParseError, match="title says"):
        parse("Short Term ASM\nSymbol,ISIN,Stage\nAAA,,1\n", "asm_lt_20-11-2026.csv")


def test_gsm_stage_zero() -> None:
    assert stages(parse("Symbol,ISIN,GSM Stage\nAAA,INE000A01011,Stage 0\n"))[0][2] == "GSM-0"


def test_list_kind_matches_whole_tokens() -> None:
    one = "Symbol,ISIN,Stage\nAAA,INE000A01011,Stage 1\n"
    with pytest.raises(ParseError, match="cannot tell"):
        parse(one, "plasma_20-11-2026.csv")
    assert parse(one, "esm_list.csv-20-11-2026").source == "surveillance_esm"


def test_per_row_date_column_falls_back() -> None:
    text = (
        "Symbol,ISIN,GSM Stage,Date\nAAA,INE000A01011,1,01/10/2026\nBBB,INE000B01011,2,05/11/2026\n"
    )
    assert parse(text, "gsm_20-11-2026.csv").trade_date == D
    assert parse("Title 21-11-2026\n" + text, "gsm_20-11-2026.csv").trade_date == date(2026, 11, 21)
    # "Effective Date" is no longer a list-date column
    eff = "Symbol,ISIN,GSM Stage,Effective Date\nAAA,INE000A01011,1,01/10/2026\n"
    assert parse(eff, "gsm_20-11-2026.csv").trade_date == D


def test_asm_without_term_raises() -> None:
    with pytest.raises(ParseError, match="long-term or short-term"):
        parse("Symbol,ISIN,ASM Stage\nAAA,INE000A01011,Stage II\n", "asm_20-11-2026.csv")


@pytest.mark.parametrize("label", ["Stage VII", "Stage 7", "Stage X", "Foo", "Stage I II"])
def test_unknown_label_raises_naming_it(label: str) -> None:
    with pytest.raises(ParseError, match=f"'{label}'"):
        parse(f"Symbol,ISIN,GSM Stage\nAAA,INE000A01011,{label}\n")


def test_out_of_range_for_list_raises() -> None:
    with pytest.raises(ParseError, match="Stage 3"):
        parse("Symbol,ISIN,Stage\nAAA,INE000A01011,Stage 3\n", "esm_20-11-2026.csv")


def test_ambiguous_list_type_raises() -> None:
    one = "Symbol,ISIN,Stage\nAAA,INE000A01011,Stage 1\n"
    with pytest.raises(ParseError, match="cannot tell"):
        parse(one, "surveillance_20-11-2026.csv")
    with pytest.raises(ParseError, match="cannot tell"):
        parse(one, "gsm_asm_20-11-2026.csv")
    with pytest.raises(ParseError, match="ambiguous"):
        parse("Symbol,ISIN,GSM Stage,ESM Stage\nAAA,INE000A01011,1,\n", "x_20-11-2026.csv")
    with pytest.raises(ParseError, match="filename"):
        parse("Symbol,ISIN,GSM Stage\nAAA,INE000A01011,1\n", "esm_20-11-2026.csv")


def test_no_date_raises() -> None:
    with pytest.raises(ParseError, match="no list date"):
        parse("Symbol,ISIN,GSM Stage\nAAA,INE000A01011,1\n", "gsm.csv")


@pytest.mark.parametrize("name", ["gsm_20-11-2026.csv", "GSM20112026.csv", "gsm_2026-11-20.csv"])
def test_date_from_filename_forms(name: str) -> None:
    assert parse("Symbol,ISIN,GSM Stage\nAAA,INE000A01011,1\n", name).trade_date == D


def test_date_from_header_lines_and_column() -> None:
    body = "Symbol,ISIN,GSM Stage\nAAA,INE000A01011,1\n"
    assert parse(f"GSM list as on 20-Nov-2026\n\n{body}", "gsm_01-01-2020.csv").trade_date == D
    col = parse("Symbol,ISIN,GSM Stage,As On Date\nAAA,INE000A01011,1,20/11/2026\n", "gsm.csv")
    assert col.trade_date == D
    with pytest.raises(ParseError, match="several dates"):
        parse(f"as on 20-11-2026 and 21-11-2026\n{body}", "gsm.csv")


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ("Symbol,ISIN,GSM Stage\n", "no data"),
        ("Symbol,ISIN,GSM Stage\nAAA,INE000A01011,1\nAAA,INE000A01011,Stage I\n", "duplicate"),
        ("Symbol,ISIN,GSM Stage\nAAA,BADISIN,1\n", "bad ISIN"),
        ("Symbol,ISIN,GSM Stage\n,INE000A01011,1\n", "without a symbol"),
        ("Symbol,ISIN,GSM Stage\nAAA,INE000A01011,\n", "no stage"),
        ("Foo,Bar\n1,2\n", "no header"),
    ],
)
def test_strictness(bad: str, why: str) -> None:
    with pytest.raises(ParseError, match=why):
        parse(bad)


def test_every_produced_stage_is_accepted_by_the_guard() -> None:
    produced = []
    for kind, label in [("gsm", f"Stage {n}") for n in range(1, 7)] + [("esm", "I"), ("esm", "2")]:
        text = f"Symbol,ISIN,Stage\nAAA,INE000A01011,{label}\n"
        produced += stages(parse(text, f"{kind}_20-11-2026.csv"))
    asm = "Symbol,ISIN,Long Term ASM Stage,Short Term ASM Stage\n" + "".join(
        f"S{n},,{n},{min(n, 2)}\n" for n in range(1, 5)
    )
    produced += stages(parse(asm, "asm_20-11-2026.csv"))
    assert len({s for *_, s in produced}) == 6 + 2 + 4 + 2
    base = guard.TradeContext(security_id=1, action="SELL", qty=1, price=1.0, at=AT, credited_qty=1)
    for *_, stage in produced:
        guard.check(replace(base, surveillance=(stage,)), RULES)  # raises on a bad spelling


def test_detect() -> None:
    gsm = "Sr No,Symbol,ISIN,GSM Stage"
    assert sf.detect(gsm, gsm + "\n1,AAA,INE000A01011,1\n")
    assert sf.detect("GSM list", "GSM list\n\n" + gsm + "\n")
    bhav = "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,ISIN"
    assert not sf.detect(bhav, bhav + "\nAAA,EQ,1,1,1,1,1,1,1,20-NOV-2026,INE000A01011\n")
    udiff = "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs"
    assert not sf.detect(udiff, udiff + "\n")
    mto = "Security Wise Delivery Position - Compulsory Rolling Settlement"
    head = (
        f"{mto}\n10,MTO,20112026,0001\nRecord Type,Sr No,Name of Security,Type,Qty,Deliverable,%\n"
    )
    assert not sf.detect(mto, head)
