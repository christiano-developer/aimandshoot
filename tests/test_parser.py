"""
test_parser.py — Tests for XML response extraction and parse_response().
"""
from __future__ import annotations
import pytest
from aimandshoot.prompts.parser import ParseError, ParsedResponse, extract_tag, parse_response

VALID_RESPONSE = """
<task_result>
Created models.
<write_file path="src/models.py">
class TodoItem: pass
</write_file>
</task_result>
<plan_diff>
<subplan_update>- [x] Set up models</subplan_update>
<next_task>Configure DB</next_task>
</plan_diff>
<outcome_summary>
<what_was_done>Created TodoItem model.</what_was_done>
<files_changed>- src/models.py</files_changed>
</outcome_summary>
"""

class TestSuccessfulParse:
    def test_parse_valid(self):
        r = parse_response(VALID_RESPONSE)
        assert isinstance(r, ParsedResponse)

    def test_task_result(self):
        r = parse_response(VALID_RESPONSE)
        assert "TodoItem" in r.task_result.raw

    def test_plan_diff(self):
        r = parse_response(VALID_RESPONSE)
        assert r.plan_diff.subplan_update is not None
        assert "Configure DB" in r.plan_diff.next_task

    def test_outcome(self):
        r = parse_response(VALID_RESPONSE)
        assert "TodoItem" in r.outcome_summary.what_was_done

    def test_files_changed(self):
        r = parse_response(VALID_RESPONSE)
        assert "src/models.py" in r.outcome_summary.files_changed

    def test_no_flag(self):
        assert not parse_response(VALID_RESPONSE).has_flag

    def test_prose_detected(self):
        r = parse_response("Sure!\n" + VALID_RESPONSE)
        assert r.prose_stripped

class TestFlagDetection:
    def test_flag_present(self):
        resp = VALID_RESPONSE.replace("</outcome_summary>",
            "<flag>Ambiguous</flag>\n</outcome_summary>")
        r = parse_response(resp)
        assert r.has_flag
        assert "Ambiguous" in r.outcome_summary.flag

class TestMasterPlanChange:
    def test_changed_true(self):
        resp = VALID_RESPONSE.replace("</plan_diff>",
            "<master_plan_changed>true</master_plan_changed>\n</plan_diff>")
        assert parse_response(resp).master_plan_changed

    def test_changed_false_default(self):
        assert not parse_response(VALID_RESPONSE).master_plan_changed

class TestParseErrors:
    def test_empty(self):
        with pytest.raises(ParseError): parse_response("")

    def test_whitespace(self):
        with pytest.raises(ParseError): parse_response("  \n ")

    def test_missing_task_result(self):
        with pytest.raises(ParseError, match="task_result"):
            parse_response("<plan_diff>x</plan_diff><outcome_summary>x</outcome_summary>")

    def test_missing_plan_diff(self):
        with pytest.raises(ParseError, match="plan_diff"):
            parse_response("<task_result>x</task_result><outcome_summary>x</outcome_summary>")

    def test_missing_outcome(self):
        with pytest.raises(ParseError, match="outcome_summary"):
            parse_response("<task_result>x</task_result><plan_diff>x</plan_diff>")

    def test_no_xml(self):
        with pytest.raises(ParseError):
            parse_response("Just text.")

class TestEdgeCases:
    def test_extra_whitespace(self):
        resp = "<task_result>\n  code  \n</task_result>\n<plan_diff>\n  x\n</plan_diff>\n<outcome_summary>\n  y\n</outcome_summary>"
        r = parse_response(resp)
        assert "code" in r.task_result.raw

    def test_angle_brackets_in_code(self):
        resp = "<task_result>if x < 10:</task_result><plan_diff>x</plan_diff><outcome_summary>y</outcome_summary>"
        r = parse_response(resp)
        assert "x < 10" in r.task_result.raw

    def test_case_insensitive(self):
        resp = "<TASK_RESULT>stuff</TASK_RESULT><Plan_Diff>x</Plan_Diff><Outcome_Summary>y</Outcome_Summary>"
        assert parse_response(resp).task_result.raw == "stuff"

class TestExtractTag:
    def test_finds(self):
        assert extract_tag("<n>v</n>", "n") == "v"

    def test_missing(self):
        assert extract_tag("no tags", "n") is None
