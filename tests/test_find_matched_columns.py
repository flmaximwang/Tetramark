"""``tm find`` auto-added matched columns and red match highlighting (Tetramark-pik).

Real Dolt, never a mock.  Verifies:

* matched aliquot event messages auto-add an ``event`` column listing every
  matching message (joined with ``"; "`` when several events match), with zero
  extra SQL queries;
* matched kind fields, core ``notes``, ``name``, ``aliases`` and ``id`` are
  tracked across all matching columns on the same object;
* table output highlights matched spans in bold red (``\\x1b[1;31m...\\x1b[0m``)
  when ``FORCE_COLOR=1`` is set, stays plain when non-TTY or ``NO_COLOR=1``;
* multi-line ``notes`` surfaces the matching line so the highlight stays visible;
* ``-E`` regex and ``find.rewrites`` highlight the matching pattern / rewrite
  query;
* ``--hide-columns`` suppresses auto-added columns (e.g. ``--hide-columns event``);
* CSV and projected JSON keep their exact column contracts without ANSI codes.
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from conftest import PRESETS
from tetramark.cli.app import app
from tetramark.cli.find import FIND_COLUMNS
from tetramark.core.ledger import Ledger, open as open_ledger

PRESETS_FOR_TEST = [str(PRESETS / "chain")]
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
RED_WRAP_RE = re.compile(r"\x1b\[1;31m([^\x1b]+)\x1b\[0m")


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, dolt_env: dict[str, str]) -> None:
    for key, value in dolt_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("CLICOLOR_FORCE", raising=False)


def invoke(ledger: Ledger, *args: str, env: dict[str, str] | None = None) -> Any:
    return CliRunner().invoke(
        app, ["--ledger", str(ledger.path), "find", *args], env=env
    )


def invoke_csv(ledger: Ledger, *args: str) -> Any:
    return CliRunner().invoke(
        app, ["--ledger", str(ledger.path), "--format", "csv", "find", *args]
    )


def count_queries(
    monkeypatch: pytest.MonkeyPatch, ledger: Ledger
) -> list[list[Any]]:
    calls: list[list[Any]] = []
    driver_cls = type(ledger.driver)
    original = driver_cls.query_many

    def counted(
        self: Any, statements: list[tuple[str, Any]], *, fill_columns: bool = True
    ) -> list[list[dict[str, Any]]]:
        calls.append(list(statements))
        return original(self, statements, fill_columns=fill_columns)

    monkeypatch.setattr(driver_cls, "query_many", counted)
    return calls


@pytest.fixture
def matched_data(ledger_factory, cli_env) -> dict[str, Any]:
    ledger = ledger_factory(PRESETS_FOR_TEST, name="find-matched-cols")
    box = ledger.boxes.add("grid96", "BOX-1")

    plasmid = ledger.entities.add(
        "plasmid",
        name="pTarget-GFP",
        values={
            "backbone": "puc",
            "sequence": "ATGGTGAGCAAG",
            "notes": "line1 plain\nline2 has pTarget-GFP backup\nline3 tail",
        },
    )
    ledger.aliases.add("entity", plasmid["id"], "GFP-alias")

    item = ledger.entities.add(
        "item",
        name="BSA-stock",
        values={"category": "reagent", "notes": "stored for WangHuan"},
    )
    lot = ledger.stocks.add(
        "lot",
        entity=item["id"],
        values={"supplier": "Sigma-Aldrich", "notes": "cold room"},
        aliquots=2,
        box="BOX-1",
        slots=("A1", "A2"),
        quantity=10,
        unit="uL",
    )
    aq1, aq2 = lot["aliquots"]
    # Two matching events on aq1, one on aq2.
    ledger.aliquots.move(aq1, box="BOX-1", slot="B1", message="王欢借走复溶")
    ledger.aliquots.use(aq1, message="王欢实验消耗")
    ledger.aliquots.move(aq2, box="BOX-1", slot="B2", message="交给王欢测活")

    return {
        "ledger": ledger,
        "box": box,
        "plasmid": plasmid,
        "item": item,
        "lot": lot,
        "aq1": aq1,
        "aq2": aq2,
    }


def test_event_match_adds_event_column_and_highlights_red(
    matched_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = matched_data["ledger"]
    calls = count_queries(monkeypatch, ledger)

    # Plain (non-TTY) table output: event column is added, no ANSI codes.
    plain = invoke(ledger, "王欢", env={"NO_COLOR": "1"})
    assert plain.exit_code == 0, plain.output
    assert "\x1b[" not in plain.output
    header_cols = plain.output.splitlines()[0].split()
    assert header_cols == FIND_COLUMNS + ["event"]
    assert "王欢借走复溶; 王欢实验消耗" in plain.output
    assert "交给王欢测活" in plain.output
    # Zero extra SQL: open read + single search batch.
    assert len(calls) == 2

    # Color-forced output: matched spans wrapped in bold red.
    colored = invoke(ledger, "王欢", env={"FORCE_COLOR": "1"})
    assert colored.exit_code == 0, colored.output
    red_spans = RED_WRAP_RE.findall(colored.output)
    assert red_spans
    assert all(span == "王欢" for span in red_spans)
    # 3 occurrences of "王欢" across the two aliquots' event messages.
    assert len(red_spans) == 3
    # Stripping ANSI yields the same readable text.
    assert "王欢借走复溶; 王欢实验消耗" in ANSI_RE.sub("", colored.output)


def test_hide_columns_suppresses_auto_added_event_column(
    matched_data: dict[str, Any],
) -> None:
    ledger = matched_data["ledger"]
    result = invoke(ledger, "王欢", "--hide-columns", "event")
    assert result.exit_code == 0, result.output
    header_cols = result.output.splitlines()[0].split()
    assert "event" not in header_cols
    assert header_cols == FIND_COLUMNS


def test_csv_and_json_preserve_column_contracts(
    matched_data: dict[str, Any],
) -> None:
    ledger = matched_data["ledger"]

    csv_res = invoke_csv(ledger, "王欢")
    assert csv_res.exit_code == 0, csv_res.output
    assert "\x1b[" not in csv_res.output
    csv_header = next(csv.reader(io.StringIO(csv_res.output)))
    assert csv_header == FIND_COLUMNS

    json_res = invoke(ledger, "王欢", "--json")
    assert json_res.exit_code == 0, json_res.output
    rows = json.loads(json_res.output)
    by_id = {row["id"]: row for row in rows}
    assert by_id[matched_data["aq1"]]["event"] == "王欢借走复溶; 王欢实验消耗"
    assert by_id[matched_data["aq1"]]["matched_fields"] == {
        "event": "王欢借走复溶; 王欢实验消耗"
    }
    assert by_id[matched_data["aq2"]]["event"] == "交给王欢测活"


def test_multi_column_match_adds_all_matched_columns_and_highlights_notes_line(
    matched_data: dict[str, Any],
) -> None:
    ledger = matched_data["ledger"]
    # "pTarget-GFP" matches BOTH name and line 2 of notes on the same plasmid.
    colored = invoke(ledger, "pTarget-GFP", env={"FORCE_COLOR": "1"})
    assert colored.exit_code == 0, colored.output
    plain_text = ANSI_RE.sub("", colored.output)
    header_cols = plain_text.splitlines()[0].split()
    assert header_cols == FIND_COLUMNS + ["name", "notes"]
    # Line 2 of notes was surfaced so the highlight is visible.
    assert "line2 has pTarget-GFP backup" in plain_text
    red_spans = RED_WRAP_RE.findall(colored.output)
    # Highlighted in both name and notes columns.
    assert red_spans.count("pTarget-GFP") == 2


def test_kind_field_alias_and_id_matches_highlighted(
    matched_data: dict[str, Any],
) -> None:
    ledger = matched_data["ledger"]

    # Kind field match (supplier).
    supplier_res = invoke(ledger, "Sigma-Aldrich", env={"FORCE_COLOR": "1"})
    assert supplier_res.exit_code == 0, supplier_res.output
    plain = ANSI_RE.sub("", supplier_res.output)
    assert plain.splitlines()[0].split() == FIND_COLUMNS + ["supplier"]
    assert RED_WRAP_RE.findall(supplier_res.output) == ["Sigma-Aldrich"]

    # Alias match (aliases).
    alias_res = invoke(ledger, "GFP-alias", env={"FORCE_COLOR": "1"})
    assert alias_res.exit_code == 0, alias_res.output
    plain = ANSI_RE.sub("", alias_res.output)
    assert plain.splitlines()[0].split() == FIND_COLUMNS + ["aliases"]
    assert RED_WRAP_RE.findall(alias_res.output) == ["GFP-alias"]

    # Exact id match: id is already in FIND_COLUMNS (not duplicated) and highlighted.
    lot_id = matched_data["lot"]["id"]
    id_res = invoke(ledger, lot_id, env={"FORCE_COLOR": "1"})
    assert id_res.exit_code == 0, id_res.output
    plain = ANSI_RE.sub("", id_res.output)
    assert plain.splitlines()[0].split() == FIND_COLUMNS
    assert RED_WRAP_RE.findall(id_res.output) == [lot_id]


def test_regex_and_rewrite_highlight_matched_spans(
    matched_data: dict[str, Any],
) -> None:
    ledger = matched_data["ledger"]

    # Regex -E match on event message.
    regex_res = invoke(ledger, "-E", "王欢.*复溶", env={"FORCE_COLOR": "1"})
    assert regex_res.exit_code == 0, regex_res.output
    plain = ANSI_RE.sub("", regex_res.output)
    assert plain.splitlines()[0].split() == FIND_COLUMNS + ["event"]
    assert RED_WRAP_RE.findall(regex_res.output) == ["王欢借走复溶"]

    # Configure a find.rewrites rule and verify rewrite fallback highlights the
    # rewritten query term.
    config_path = ledger.path / "ledger.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["find"] = {
        "rewrites": [
            {
                "name": "strip-prefix",
                "pattern": r"^FIND-(.+)$",
                "replacement": r"\1",
            }
        ]
    }
    config_path.write_text(
        yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
    )
    reopened = open_ledger(ledger.path)
    try:
        rw_res = invoke(reopened, "FIND-Aldrich", env={"FORCE_COLOR": "1"})
    finally:
        reopened.close()
    assert rw_res.exit_code == 0, rw_res.output
    plain = ANSI_RE.sub("", rw_res.output)
    header_line = next(
        line for line in plain.splitlines() if line.startswith("rank")
    )
    assert "supplier" in header_line.split()
    assert RED_WRAP_RE.findall(rw_res.output) == ["Aldrich"]
