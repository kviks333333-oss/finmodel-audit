"""Generic versioned Excel evidence; optional integration runs against the actual offline sidecar."""

import json
from pathlib import Path
import os
import tempfile
import unittest

from finmodel_audit.research_tools import ResearchTools, get_artifact, sandbox_request, scenario_artifact_path
from test_workbook import write_fixture


class ResearchToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "test.xlsx"
        self.rows = '<row r="1"><c r="A1" t="inlineStr"><is><t>Budget</t></is></c><c r="B1"><v>10</v></c><c r="C1"><f>B1*2</f><v>20</v></c><c r="D1"><v>0</v></c></row>'
        write_fixture(self.path, self.rows)
        self.attachment = self.root / "details.xlsx"
        write_fixture(self.attachment, self.rows.replace("<v>10</v>", "<v>19</v>"))
        self.state = self.root / "run"
        self.tools = ResearchTools(self.path, self.state, attachments={"detail.xlsx": self.attachment})

    def test_independent_inputs_must_not_depend_on_the_changed_value(self):
        self.assertTrue(self.tools.unchanged_input("main", "Model", "C1", {("main", "Model", "D1")}))
        self.assertFalse(self.tools.unchanged_input("main", "Model", "C1", {("main", "Model", "B1")}))
        self.assertTrue(self.tools.unchanged_input("detail.xlsx", "Model", "C1", {("main", "Model", "B1")}))

    def test_selected_small_rectangle_includes_last_formula_without_approving_another_read(self):
        rows = "".join(f'<row r="{n}"><c r="A{n}"><v>{n}</v></c>'
                       f'<c r="B{n}"><f>A{n}*2</f><v>{n*2}</v></c></row>' for n in range(1,21))
        write_fixture(self.path, rows)
        tools = ResearchTools(self.path, self.state)
        args = {"sheet":"Model", "range":"A1:B20"}
        for mode in ("auto","dense","populated"):
            result = tools.call("read_range", dict(args, mode=mode))
            self.assertTrue(result["complete"])
            self.assertEqual(len(result["cells"]),40)
            self.assertEqual(result["cells"][-1]["cell"],"B20")
            self.assertIn("A20", result["cells"][-1]["formula"])
        self.assertEqual(tools.call("read_range", dict(args, limit=7))["next_offset"],7)
        self.assertEqual(tools.call("read_range", dict(args, range="A1:B21"))["next_offset"],6)
        self.assertEqual(tools.call("read_range", dict(args, range="A1:B21",mode="dense"))["next_offset"],12)

    def test_read_and_search_pages_keep_formula_zero_blank_source_and_version(self):
        first = self.tools.call("read_range", {"sheet": "Model", "range": "A1:E1", "limit": 3})
        self.assertEqual(first["next_offset"], 3)
        self.assertEqual(first["cells"][2]["formula"], "=B1*2")
        other = self.tools.call("read_range", {"sheet": "Model", "range": "A1:E1", "offset": 3})
        self.assertTrue(other["complete"])
        self.assertEqual(other["cells"][0]["value"], 0)
        self.assertFalse(other["cells"][1]["present"])
        matched = self.tools.call("search", {"query": "B1*2", "field": "formula"})
        self.assertEqual(matched["cells"][0]["id"], first["cells"][2]["id"])
        attached = self.tools.call("read_range", {"source": "detail.xlsx", "sheet": "Model", "range": "B1"})
        self.assertNotEqual(attached["cells"][0]["id"], first["cells"][1]["id"])
        self.assertEqual(attached["cells"][0]["value"], 19)
        wrong = self.tools.call("overview", {"source": "main", "version": attached["source_version"]})
        self.assertFalse(wrong["complete"])
        self.assertEqual(self.tools.lookup(first["cells"][0]["id"])["value"], "Budget")
        self.assertIsNone(get_artifact(self.state, "../not-an-id"))

    def test_intersections_use_physical_heading_axes_and_record_crossed_headers_and_gaps(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Matrix"
        # Two side-by-side blocks with different owners; the second grid is transposed.
        for address, value in {"A8": "East", "B8": 12, "E8": "West", "G8": 71, "G3": 2028,
                               "G11": "Panel", "G13": "Blue", "E10": 2029, "G10": 0,
                               "F7": "Subgroup", "H10": "Offset"}.items():
            sheet[address] = value
        book.save(self.path)
        tools = ResearchTools(self.path, self.state)
        headings = {}
        for address in ("A8", "E8", "G3", "E10", "G13"):
            headings[address] = tools.call("read_range", {"sheet": "Matrix", "range": address})["cells"][0]["id"]
        restored = ResearchTools(self.path, self.state)
        reply = restored.call("read_intersections", {"sheet": "Matrix", "anchors": [
            {"row_cell": "A8", "column_cell": "G3"}, {"row_cell": "E8", "column_cell": "G3"},
            {"row_cell": "E10", "column_cell": "G13"},
        ]})
        self.assertTrue(reply["complete"], reply)
        distant, local, reverse = reply["intersections"]
        self.assertEqual([(i["value"]["cell"], i["value"]["value"]) for i in reply["intersections"]],
                         [("G8", 71), ("G8", 71), ("G10", 0)])
        self.assertEqual(distant["table_context"]["anchors"]["row_cell"]["intervening_labels"], ["E8"])
        self.assertEqual(distant["table_context"]["anchors"]["row_cell"]["blank_run"], 2)
        self.assertEqual(local["table_context"]["anchors"]["row_cell"]["intervening_labels"], [])
        self.assertEqual(reverse["table_context"]["anchors"]["column_cell"]["direction"], "below")
        self.assertEqual(reverse["table_context"]["anchors"]["column_cell"]["intervening_labels"], ["G11"])
        self.assertEqual(reverse["row_heading"]["id"], headings["E10"])
        self.assertEqual(reverse["column_heading"]["id"], headings["G13"])
        for intersection in reply["intersections"]:
            for key in ("row_heading", "column_heading", "value"):
                record = intersection[key]
                self.assertEqual(restored.lookup(record["id"]), record)
                self.assertEqual((record["source"], record["sheet"], record["source_version"]),
                                 ("main", "Matrix", restored.version))
        context = restored.call("inspect_value_context", {"value_ids": [local["value"]["id"]]})["values"][0]
        self.assertEqual(context["table_context"]["scope"], "structural_only")
        self.assertTrue(any(line["labels"][0]["cell"] == "F7" for line in context["table_context"]["row_neighbors"]))
        self.assertEqual(next(label for label in context["labels"] if label["cell"] == "A8")["intervening_labels"],
                         ["E8"])

    def test_intersections_reject_unseen_foreign_and_stale_headings_independently(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Main"
        other = book.create_sheet("Other")
        for ws in (sheet, other):
            ws["A9"], ws["D3"], ws["G3"], ws["D9"] = "Row", "Context", "Unseen", 29
        book.save(self.path)
        book.save(self.attachment)
        tools = ResearchTools(self.path, self.state, attachments={"extra": self.attachment})
        def read(source, tab, cell):
            return tools.call("read_range", {"source": source, "sheet": tab, "range": cell})

        read("main", "Main", "A9")
        read("main", "Main", "D3")
        read("main", "Main", "B9")  # Actually read, but empty.
        read("main", "Other", "G3")
        read("extra", "Main", "G3")
        anchors = [{"row_cell": "A9", "column_cell": "D3"}, {"row_cell": "A9", "column_cell": "G3"},
                   {"row_cell": "B9", "column_cell": "D3"}, {"row_cell": "A9", "column_cell": "Other!G3"},
                   {"row_cell": "D9", "column_cell": "D3"}, {"row_cell": "D3", "column_cell": "D3"}]
        reply = tools.call("read_intersections", {"sheet": "Main", "anchors": anchors})
        self.assertEqual([entry["value"]["value"] for entry in reply["intersections"]], [29])
        self.assertEqual([err["index"] for err in reply["errors"]], [1, 2, 3, 4, 5])
        self.assertIn("not previously read", reply["errors"][3]["reason"])
        for invalid in ([], anchors * 3):
            self.assertEqual(tools.call("read_intersections", {"sheet": "Main", "anchors": invalid})["error"],
                             "tool_request_incomplete")
        book["Main"]["D9"] = 30
        book.save(self.path)
        args = {"sheet": "Main", "anchors": anchors[:1]}
        self.assertIn("changed", str(tools.call("read_intersections", args)["limitations"]))
        self.assertFalse(ResearchTools(self.path, self.state).call("read_intersections", args)["intersections"])

    def test_merged_superheading_preserves_physical_owner_and_axis_without_semantic_guess(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.merge_cells("E2:H2")
        sheet["E2"], sheet["G4"], sheet["G8"], sheet["K8"] = "Bundle", "Variant", 41, "Measure"
        book.save(self.path)
        tools = ResearchTools(self.path, self.state)
        point = tools.call("read_range", {"sheet": sheet.title, "range": "G8"})["cells"][0]["id"]
        group = tools.call("inspect_value_context", {"value_ids": [point]})["values"][0]
        headers = {label["cell"]: label for label in group["labels"]}
        merged = headers["E2"]
        self.assertEqual((merged["value"], merged["merged_range"], merged["axis_cell"], merged["direction"]),
                         ("Bundle", "E2:H2", "G2", "above"))
        self.assertEqual(merged["intervening_labels"], ["G4"])
        self.assertEqual(tools.lookup(merged["id"])["cell"], "E2")
        self.assertEqual(headers["K8"]["direction"], "right")

    def test_formal_table_membership_and_blank_intersection_keep_their_meaning(self):
        from openpyxl import Workbook
        from openpyxl.worksheet.table import Table

        book = Workbook()
        sheet = book.active
        for cell, value in {"B3": "Item", "C3": "Choice", "B4": "Alpha", "B5": "Beta",
                            "C5": 7, "F4": "Second block"}.items():
            sheet[cell] = value
        sheet.add_table(Table(displayName="Matrix", ref="B3:C5"))
        book.save(self.path)
        tools = ResearchTools(self.path, self.state)
        for cell in ("F4", "C3"):
            tools.call("read_range", {"sheet": sheet.title, "range": cell})
        result = tools.call("read_intersections", {"sheet": sheet.title,
                            "anchors": [{"row_cell": "F4", "column_cell": "C3"}]})
        entry, = result["intersections"]
        self.assertEqual((entry["value"]["cell"], entry["value"]["present"], entry["value"]["value"]),
                         ("C4", False, None))
        context = entry["table_context"]
        self.assertEqual(context["excel_tables"], [{"name": "Matrix", "range": "B3:C5"}])
        self.assertFalse(context["anchors"]["row_cell"]["inside_value_tables"]["Matrix"])
        self.assertTrue(context["anchors"]["column_cell"]["inside_value_tables"]["Matrix"])

    def test_blank_intersection_exposes_transposed_duplicate_caption_options_without_selecting_one(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.merge_cells("A1:C1")
        sheet.merge_cells("F3:K3")
        cells = {"A1": "Per station", "F3": "Whole venue", "C2": "Output", "A5": "Shift A", "C5": 10,
                 "A6": "Shift B", "C6": 20, "A8": "Shift C", "C8": 50, "J8": "Shift A", "K8": "Shift B",
                 "G12": "  OUTPUT  ", "J12": 99, "K12": 88, "G13": "Output, total", "J13": 777,
                 "L9": "Shift A", "C9": 666, "K2": "=5+6"}
        for address, value in cells.items():
            sheet[address] = value
        other = book.create_sheet("Annex")
        other["L9"] = "Shift A"
        book.save(self.path)
        tools = ResearchTools(self.path, self.state)
        # The duplicate at L9 was seen only on another sheet. A related but different metric was seen on this sheet.
        for address in ("C2", "A5", "J8", "K8", "G12", "G13"):
            tools.call("read_range", {"sheet": sheet.title, "range": address})
        tools.call("read_range", {"sheet": "Annex", "range": "L9"})
        args = {"sheet": sheet.title, "anchors": [{"row_cell": "C2", "column_cell": "J8"},
                {"row_cell": "A5", "column_cell": "C2"}, {"row_cell": "C2", "column_cell": "K8"}]}
        restored = ResearchTools(self.path, self.state)
        result = restored.call("read_intersections", args)
        empty, full, uncalculated = result["intersections"]
        self.assertEqual((empty["value"]["cell"], empty["value"]["value"]), ("J2", None))
        self.assertNotIn("alternatives", full)
        self.assertNotIn("alternatives", uncalculated)
        self.assertTrue(uncalculated["value"]["formula"])
        choices = {item["value"]["cell"]: item for item in empty["alternatives"]}
        self.assertEqual({cell: choice["value"]["value"] for cell, choice in choices.items()},
                         {"C5": 10, "J12": 99, "C8": 50})
        self.assertEqual((choices["C5"]["row_heading"]["cell"], choices["C5"]["column_heading"]["cell"]),
                         ("A5", "C2"))
        self.assertEqual((choices["J12"]["row_heading"]["cell"], choices["J12"]["column_heading"]["cell"]),
                         ("G12", "J8"))
        self.assertIn("Per station", [label["value"] for label in choices["C5"]["labels"]])
        self.assertIn("Whole venue", [label["value"] for label in choices["J12"]["labels"]])
        self.assertIn("Shift C", [label["value"] for label in choices["C8"]["labels"]])
        for choice in choices.values():
            for key in ("value", "row_heading", "column_heading"):
                self.assertEqual(restored.lookup(choice[key]["id"])["cell"], choice[key]["cell"])
        repeated = restored.call("read_intersections", {"sheet": sheet.title, "anchors": [args["anchors"][0]] * 12})
        self.assertEqual(sum(len(i["alternatives"]) for i in repeated["intersections"]), 12)
        self.assertTrue(all(i["alternatives_truncated"] for i in repeated["intersections"]))

    def test_large_range_yields_compact_sampled_rows_and_pages_nonempty_cells(self):
        rows = (
            self.rows.replace(
                "</row>", '<c r="E1"><v>25</v></c><c r="F1"><v>37</v></c><c r="G1"><v>43</v></c></row>'
            )
            + '<row r="400"><c r="B400"><v>21</v></c></row>'
        )
        write_fixture(self.path, rows)
        tools = ResearchTools(self.path, self.state)
        request = {"sheet": "Model", "range": "A1:Z900"}
        first = tools.call("read_range", {**request, "limit": 1})
        self.assertEqual(
            (first["mode"], first["total"], first["grid_cells"], first["next_offset"]), ("rows", 2, 23400, 1)
        )
        row = first["rows"][0]
        self.assertEqual(row["populated"], 7)
        self.assertLessEqual(len(row["cells"]), 6)
        self.assertTrue(any("row_samples" in reason for reason in first["limitations"]))
        for cell in row["cells"]:
            full = tools.lookup(cell["id"])
            self.assertEqual(full["value"], cell["value"])
            self.assertNotIn("evidence_id", cell)
        second = tools.call("read_range", {**request, "offset": 1})
        self.assertEqual(second["rows"][0]["cells"][0]["cell"], "B400")
        exact = tools.call("read_range", {**request, "mode": "populated", "offset": 3, "limit": 2})
        self.assertEqual(
            (exact["total"], [(c["cell"], c["value"]) for c in exact["cells"]]), (8, [("D1", 0), ("E1", 25)])
        )

    def test_row_preview_preserves_text_value_between_label_and_instructions(self):
        values = ["Counterparty", "Northstar", "See the supporting agreement."]
        cells = "".join(
            f'<c r="{col}4" t="inlineStr"><is><t>{value}</t></is></c>' for col, value in zip("ABC", values)
        )
        write_fixture(self.path, f'<row r="4">{cells}</row>')
        tools = ResearchTools(self.path, self.state)
        result = tools.call("read_range", {"sheet": "Model", "range": "A1:N20"})
        self.assertTrue(result["complete"])
        (row,) = result["rows"]
        self.assertEqual([c["value"] for c in row["cells"]], values)
        entry = tools.lookup(row["cells"][1]["id"])
        self.assertEqual((entry["sheet"], entry["cell"], entry["value"]), ("Model", "B4", "Northstar"))

    def test_sparse_dense_page_keeps_blanks_and_zero_with_a_separate_row_cursor(self):
        rows = (
            '<row r="2"><c r="B2" t="inlineStr"><is><t>Overview</t></is></c></row>'
            '<row r="3"><c r="B3"><v>0</v></c></row>'
            '<row r="31"><c r="F31" t="inlineStr"><is><t>Capacity</t></is></c><c r="G31"><v>19</v></c></row>'
            '<row r="48"><c r="D48"><f>G31*2</f><v>38</v></c></row>'
        )
        write_fixture(self.path, rows)
        tools = ResearchTools(self.path, self.state)
        args = {"sheet": "Model", "range": "B2:Q60", "mode": "dense", "offset": 16, "limit": 12}
        result = tools.call("read_range", args)
        self.assertEqual(result["next_offset"], 28)
        self.assertEqual((result["cells"][0]["cell"], result["cells"][0]["value"]), ("B3", 0))
        self.assertEqual((result["cells"][-1]["cell"], result["cells"][-1]["present"]), ("M3", False))
        context = result["sparse_page_context"]
        self.assertEqual((context["dense_page_start"], context["dense_page_end"]), ("B3", "M3"))
        self.assertEqual(
            (context["populated_extent_in_range"], context["populated_rows_in_range"]), ("B2:G48", 4)
        )
        self.assertEqual(context["suggested_call"]["arguments"]["offset"], 2)
        linked = tools.call("read_range", context["suggested_call"]["arguments"])
        self.assertEqual((linked["mode"], [r["row"] for r in linked["rows"]]), ("rows", [31, 48]))
        for row in context["preview_rows"]:
            for cell in row["cells"]:
                self.assertEqual(tools.lookup(cell["id"])["value"], cell["value"])
        self.assertNotIn(
            "sparse_page_context", tools.call("read_range", {**args, "range": "B3:M3", "offset": 0})
        )
        empty = tools.call("read_range", {**args, "range": "K70:Q90", "offset": 0})["sparse_page_context"]
        self.assertIsNone(empty["populated_extent_in_range"])
        self.assertNotIn("suggested_call", empty)

    def test_linked_workbook_keeps_a_replayable_limitation_without_a_delta(self):
        write_fixture(self.path, self.rows, external=True)
        tools = ResearchTools(self.path, self.state)
        answer = tools.call(
            "scenario",
            {
                "changes": [{"sheet": "Model", "cell": "B1", "value": "13"}],
                "targets": [{"sheet": "Model", "cell": "C1"}],
            },
        )
        self.assertFalse(answer["complete"])
        self.assertIn("связей Excel: 1", answer["limitations"][0])
        record = tools.lookup(answer["id"])
        self.assertEqual(record["result"]["targets"], [])
        self.assertEqual(record["parameters"]["targets"], [{"sheet": "Model", "cell": "C1"}])
        self.assertIsNone(scenario_artifact_path(self.state, answer["id"]))

    def test_graph_explores_each_direction_and_ledger_reopens(self):
        for direction, cell, expected in [("precedents", "C1", "B1"), ("dependents", "B1", "C1")]:
            result = self.tools.call("trace", {"sheet": "Model", "cell": cell, "direction": direction})
            self.assertIn(expected, {row["cell"] for row in result["cells"]})
        old = self.tools.ledger()
        self.assertTrue(old)
        new = ResearchTools(self.path, self.state, attachments={"detail.xlsx": self.attachment})
        self.assertEqual(new.ledger(), old)
        write_fixture(self.path, self.rows.replace("Budget", "Expense"))
        self.assertEqual(ResearchTools(self.path, self.state).ledger(), {})

    @unittest.skipUnless(
        os.environ.get("RUN_REAL_RESEARCH_SANDBOX") == "1", "requires the Compose research-sandbox socket"
    )
    def test_registered_check_control_replay_and_isolation(self):
        result = self.tools.call(
            "python_check",
            {
                "name": "sum two periods",
                "description": "Independently doubles the saved base",
                "code": "def check(values, params):\n    return values['x']*2",
                "inputs": [{"name": "x", "sheet": "Model", "cell": "B1"}],
                "control_json": json.dumps({"values": {"x": 3}, "expected": 6}),
            },
        )
        self.assertEqual(result.get("result"), 20, result)
        replay = self.tools.call(
            "repeat_check",
            {"check_id": result["check_id"], "inputs": [{"name": "x", "sheet": "Model", "cell": "B1"}]},
        )
        self.assertEqual(result["id"], replay["id"])
        self.assertEqual(get_artifact(self.state, result["id"])["values"], {"x": 10})
        self.assertTrue(self.tools.lookup(result["id"])["declared_inputs_reproduced"])
        script = self.state / "checks" / (result["check_id"] + ".py")
        self.assertEqual(script.read_text(), "def check(values, params):\n    return values['x']*2")
        restored = ResearchTools(self.path, self.state, attachments={"detail.xlsx": self.attachment})
        self.assertEqual(
            restored.call(
                "repeat_check",
                {"check_id": result["check_id"], "inputs": [{"name": "x", "sheet": "Model", "cell": "B1"}]},
            )["id"],
            result["id"],
        )
        marker = self.root / "other-project.txt"
        marker.write_text("test marker")
        privacy = sandbox_request(
            "script",
            {
                "code": "def check(values, params):\n"
                "    import os, socket\n"
                "    try: socket.socket()\n"
                "    except PermissionError: network=False\n"
                "    else: network=True\n"
                "    return [os.getuid(), network, os.path.exists('/proc/self/environ'), bool(os.getenv('GIGACHAT_CREDENTIALS')), os.path.exists('/run/finmodel-sandbox/research.sock'), os.path.exists(params['marker']), os.access(WORKBOOK, os.W_OK)]",
                "values": {},
                "params": {"marker": str(marker)},
            },
            self.path,
        )
        self.assertEqual(privacy["result"], [65534, False, False, False, False, False, False])
        created = sandbox_request(
            "script",
            {
                "code": "def check(values, params):\n    from pathlib import Path\n    p=Path.cwd()/'scratch.txt'\n    p.write_text('benign marker')\n    return str(p)",
                "values": {},
                "params": {},
            },
        )["result"]
        next_run = sandbox_request(
            "script",
            {
                "code": "def check(values, params):\n    from pathlib import Path\n    return Path(params['marker']).exists()",
                "values": {},
                "params": {"marker": created},
            },
        )
        self.assertFalse(next_run["result"])
        bad = self.tools.call(
            "python_check",
            {
                "name": "bad control",
                "description": "control failing",
                "code": "def check(values, params): return 9",
                "inputs": [{"name": "x", "sheet": "Model", "cell": "B1"}],
                "control_json": '{"values":{"x":1},"expected":4}',
            },
        )
        self.assertIn("Control did not match", bad["limitations"][0])
        self.assertIn("Expected 4. The script returned 9", bad["limitations"][0])

    @unittest.skipUnless(
        os.environ.get("RUN_REAL_RESEARCH_SANDBOX") == "1", "requires the Compose research-sandbox socket"
    )
    def test_scenario_reconciles_cache_and_recalculates_copy(self):
        from openpyxl import Workbook
        from zipfile import ZipFile, ZIP_DEFLATED
        from xml.etree import ElementTree as ET

        wb = Workbook()
        wb.active.title = "Model"
        wb.active["B1"], wb.active["C1"] = 10, "=B1*2"
        source = self.root / "valid.xlsx"
        wb.save(source)
        for cached, expected in ((20, 6), (300, None)):
            path = self.root / ("cached" + str(cached) + ".xlsx")
            with ZipFile(source) as original, ZipFile(path, "w", ZIP_DEFLATED) as result:
                for item in original.infolist():
                    data = original.read(item)
                    if item.filename == "xl/worksheets/sheet1.xml":
                        parsed = ET.fromstring(data)
                        parsed.find('.//{*}c[@r="C1"]/{*}v').text = str(cached)
                        data = ET.tostring(parsed)
                    result.writestr(item, data)
            book = ResearchTools(path, self.state)
            original_bytes = path.read_bytes()
            answer = book.call(
                "scenario",
                {
                    "changes": [{"sheet": "Model", "cell": "B1", "value": 13}],
                    "targets": [{"sheet": "Model", "cell": "C1"}],
                },
            )
            self.assertIn("result", answer, answer)
            row = answer["result"]["targets"][0]
            self.assertEqual(
                (row["saved"], row["before"], row["after"], row["delta"]), (cached, 20, 26, expected)
            )
            self.assertEqual(path.read_bytes(), original_bytes)
            from openpyxl import load_workbook as read_xlsx

            saved = scenario_artifact_path(self.state, answer["id"])
            self.assertIsNotNone(saved)
            self.assertEqual(read_xlsx(saved, data_only=True)["Model"]["C1"].value, 26)
            self.assertEqual(read_xlsx(saved)["Model"]["B1"].value, 13)
            self.assertIsNone(scenario_artifact_path(self.state, "../missing"))

    def test_trace_names_dynamic_limit_and_last_page_of_entire_excel_grid(self):
        rows = self.rows.replace(
            "</row>",
            '<c r="E1"><f>LEN(Input)</f><v>6</v></c><c r="F1"><f>INDIRECT("B1")</f><v>10</v></c><c r="G1"><f>E1+1</f><v>7</v></c></row>',
        )
        write_fixture(self.path, rows)
        tools = ResearchTools(self.path, self.state)
        named = tools.call("trace", {"sheet": "Model", "cell": "E1", "direction": "precedents"})
        self.assertIn("A1", [c["cell"] for c in named["cells"]])
        capped = tools.call("trace", {"sheet": "Model", "cell": "G1", "direction": "precedents", "depth": 1})
        self.assertIn("depth_limit", capped["limitations"])
        dynamic = tools.call("trace", {"sheet": "Model", "cell": "F1", "direction": "precedents"})
        self.assertFalse(dynamic["complete"])
        self.assertTrue(any(issue["code"] == "dynamic_reference" for issue in dynamic["issues"]))
        reverse = tools.call("trace", {"sheet": "Model", "cell": "B1", "direction": "dependents"})
        self.assertIn("unresolved_formulas_elsewhere_may_reference_this_cell", reverse["limitations"])
        total = 1048576 * 16384
        page = tools.call(
            "read_range",
            {"sheet": "Model", "range": "A:XFD", "offset": total - 1, "limit": 1, "mode": "dense"},
        )
        self.assertEqual(
            (page["total"], page["cells"][0]["cell"], page["next_offset"]), (total, "XFD1048576", None)
        )

    @unittest.skipUnless(
        os.environ.get("RUN_REAL_RESEARCH_SANDBOX") == "1", "requires the Compose research-sandbox socket"
    )
    def test_registered_check_reads_attachment_and_verifies_all_declared_sources(self):
        from openpyxl import Workbook

        wb = Workbook()
        wb.active.title = "Support"
        wb.active["B2"], wb.active["C2"] = 17, 9
        wb.save(self.attachment)
        tools = ResearchTools(self.path, self.state, attachments={"detail.xlsx": self.attachment})
        code = """def check(values, params):
    if WORKBOOK:
        from openpyxl import load_workbook
        wb = load_workbook(WORKBOOK, read_only=True, data_only=True)
        support = wb["Support"][params.get("cell","B2")].value
    else:
        support = values["support"]
    return values["primary"] + support"""
        inputs = [
            {"name": "primary", "source": "main", "sheet": "Model", "cell": "B1"},
            {"name": "support", "source": "detail.xlsx", "sheet": "Support", "cell": "B2"},
        ]
        result = tools.call(
            "python_check",
            {
                "source": "detail.xlsx",
                "name": "combine books",
                "description": "Combine a main and support value",
                "code": code,
                "inputs": inputs,
                "control_json": '{"values":{"primary":2,"support":4},"expected":6}',
            },
        )
        self.assertEqual((result.get("result"), result["complete"]), (27, True), result)
        self.assertEqual({r["source"] for r in result["evidence"]}, {"main", "detail.xlsx"})
        extra = tools.call(
            "repeat_check",
            {
                "source": "detail.xlsx",
                "check_id": result["check_id"],
                "inputs": inputs,
                "parameters_json": '{"cell":"C2"}',
            },
        )
        self.assertEqual((extra["result"], extra["complete"]), (19, False))
        self.assertIn("result_not_reproduced_from_declared_cell_values", extra["limitations"])
        wb.active["B2"] = 100
        wb.save(self.attachment)
        changed = ResearchTools(self.path, self.state, attachments={"detail.xlsx": self.attachment})
        self.assertIsNone(changed.lookup(result["id"]))
        self.assertIsNone(changed.lookup(result["check_id"]))
