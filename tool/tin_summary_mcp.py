"""MCP tool for checking a summary against the verified TiN export."""

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys

from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from checks.contract import load_reference, strong


mcp = FastMCP("tin-summary")


def load_export() -> list[dict]:
    reference, pages = load_reference(ROOT)
    rows = json.loads((ROOT / "data/normalized.json").read_text(encoding="utf-8"))
    issues = strong(rows, reference, pages)
    if issues:
        raise ValueError(f"Эталонная таблица не прошла проверку: {issues}")
    return rows


def expected_summary(rows: list[dict]) -> dict:
    def conflict(group: str) -> list[dict]:
        fields = ("id", "page", "kind", "values", "unit")
        return [
            {field: row[field] for field in fields}
            for row in sorted(rows, key=lambda row: row["id"])
            if row["conflict_group"] == group
        ]

    return {
        "total_rows": len(rows),
        "analysis_ready": sum(row["analysis_ready"] for row in rows),
        "pulse_energy": conflict("pulse_energy"),
        "fragment_diameter": conflict("fragment_diameter"),
        "not_reported": sorted(row["id"] for row in rows if row["status"] == "not_reported"),
    }


def audit_summary(summary: object, expected: dict) -> dict:
    if not isinstance(summary, dict) or set(summary) != set(expected):
        issues = [f"Ожидаются ровно пять полей: {', '.join(expected)}"]
    else:
        issues = [
            f"{name}: получено {summary[name]!r}, ожидается {value!r}"
            for name, value in expected.items()
            if type(summary[name]) is not type(value) or summary[name] != value
        ]
    return {"ok": not issues, "issues": issues, "expected": expected}


@mcp.tool()
def verify_tin_summary(summary_path: str) -> dict:
    """Проверяет JSON-сводку по таблице лазерного синтеза TiN. Вызывай для проверки числа записей, диапазонов энергии, диаметра и пропусков. Принимает путь data/example_summary.json или bus/draft_N.json. Возвращает вердикт, расхождения и эталонные значения."""
    if summary_path == "data/example_summary.json":
        directory = ROOT / "data"
    elif re.fullmatch(r"bus/draft_[1-9][0-9]*\.json", summary_path):
        directory = Path(os.environ.get("HW3_BUS_DIR", ROOT / "bus"))
    else:
        raise ValueError("Разрешена только учебная сводка или JSON-черновик из bus/")
    target = directory / Path(summary_path).name
    if not target.is_file() or target.resolve().parent != directory.resolve():
        raise ValueError(f"Сводка не найдена в папке проекта: {summary_path}")
    with target.open("rb") as stream:
        content = stream.read(65_537)
    if len(content) > 65_536:
        raise ValueError("Сводка слишком большая")
    return audit_summary(json.loads(content), expected_summary(load_export()))


def selftest() -> None:
    rows = load_export()
    expected = expected_summary(rows)
    assert audit_summary(expected, expected)["ok"]

    wrong = deepcopy(expected)
    wrong["pulse_energy"][1]["values"] = ["10", "100"]
    assert not audit_summary(wrong, expected)["ok"]
    assert audit_summary(wrong, expected)["issues"][0].startswith("pulse_energy:")

    wrong = deepcopy(expected)
    wrong["not_reported"] = []
    assert not audit_summary(wrong, expected)["ok"]
    assert not verify_tin_summary("data/example_summary.json")["ok"]

    try:
        verify_tin_summary("../conditions.csv")
    except ValueError:
        pass
    else:
        raise AssertionError("Проверка отклонения пути не прошла")
    print(f"PASS: {len(rows)} строк проверены; верная сводка принята, масштаб и пропуск обнаружены")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--verify", metavar="SUMMARY_PATH")
    args = parser.parse_args()
    if args.selftest:
        selftest()
    elif args.verify:
        result = verify_tin_summary(args.verify)
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0 if result["ok"] else 1)
    else:
        mcp.run(transport="stdio")
