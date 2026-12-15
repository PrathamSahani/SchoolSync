"""Public tests for the SchoolSync take-home. Run against your running service:

    BASE_URL=http://localhost:8000 DATABASE_URL=postgresql://... pytest tests/public -v

Tests marked term1 check numbers from the term 1 seed and are skipped once term 2 is loaded.
Tests marked term2 run only after `python seed/load_seed.py --term 2`.
We run more tests than these when we review your work.
"""
import time

import pytest

import kit
from kit import GV, PROBLEM, SR, check, col, failing


# --------------------------------------------------------------------------- keeping school groups apart

def test_missing_key_is_401():
    api = kit.Api(GV, key="")
    r = api.get("/datasets/students/versions")
    assert r.status_code == 401
    assert r.headers["content-type"].startswith(PROBLEM)


def test_other_school_groups_data_is_404(gv):
    r = gv.http.get(f"{kit.BASE_URL}/v1/tenants/{SR}/datasets/students/versions")
    assert r.status_code == 404
    body = r.json()
    assert r.headers["content-type"].startswith(PROBLEM)
    assert {"type", "title", "status", "detail"} <= body.keys()


def test_suggestion_from_another_group_is_404(gv, sr):
    ds = kit.make_dataset(SR, [{"Code": "A1"}])
    res = sr.suggest(ds, [col("Code", "student_id", pid=True)])
    r = gv.http.get(f"{kit.BASE_URL}/v1/tenants/{GV}/suggestions/{res['suggestion_id']}")
    assert r.status_code == 404


# --------------------------------------------------------------------------- suggestions

def test_unknown_type_is_422(gv):
    r = gv.post("/suggestions", {"dataset": "students", "columns": [col("Roll_No", "student_id", "number")]})
    assert r.status_code == 422
    assert r.headers["content-type"].startswith(PROBLEM)


def test_dataset_with_no_rows_is_404(gv):
    r = gv.post("/suggestions", {"dataset": "no_such_table", "columns": [col("A", "other")]})
    assert r.status_code == 404


@pytest.mark.term1
def test_gv_students_leading_zeros_and_repeated_id(gv):
    res = gv.suggest("students", kit.load_suggestion(1, GV, "students")["columns"])
    assert res["decision"] == "needs_review"
    zeros = check(res, "leading_zeros", "Roll_No")
    assert zeros and not zeros["passed"] and zeros["failed"] == 2001
    dup = check(res, "id_unique")
    assert dup and not dup["passed"] and dup["failed"] == 1
    assert dup["sample_rows"] == [{"source_file": "gv_students_2026.xlsx", "source_row": 418}]


@pytest.mark.term1
def test_gv_attendance_passes_with_a_few_bad_dates(gv):
    res = gv.suggest("attendance", kit.load_suggestion(1, GV, "attendance")["columns"])
    assert res["decision"] == "approved" and res["version"] is not None
    cast = check(res, "type_cast", "Date")
    assert cast["passed"] and cast["failed"] == 125 and cast["checked"] == 250000


@pytest.mark.term1
def test_gv_exam_marks_too_many_values_fail(gv):
    res = gv.suggest("exam_marks", kit.load_suggestion(1, GV, "exam_marks")["columns"])
    assert res["decision"] == "needs_review"
    cast = check(res, "type_cast", "Marks")
    assert not cast["passed"] and cast["failed"] == 160 and cast["checked"] == 20000
    assert cast["failure_rate"] == pytest.approx(0.008)


@pytest.mark.term1
def test_sunrise_exam_marks_ambiguous_dates_and_blank_scores(sr):
    res = sr.suggest("exam_marks", kit.load_suggestion(1, SR, "exam_marks")["columns"])
    assert res["decision"] == "needs_review"
    assert ("date_ambiguous", "Exam_Date") in failing(res)
    assert check(res, "not_empty", "Score")["failed"] == 95


@pytest.mark.term1
def test_approve_refuses_while_data_checks_fail(gv):
    res = gv.suggest("students", kit.load_suggestion(1, GV, "students")["columns"])
    # Fixes the type, but the ID (Roll_No alone) still repeats.
    r = gv.post(f"/suggestions/{res['suggestion_id']}/approve",
                {"columns": [{"source_name": "Roll_No", "type": "text"}]})
    assert r.status_code == 409
    assert r.headers["content-type"].startswith(PROBLEM)


@pytest.mark.term1
def test_approve_with_fixes_saves_a_version(gv, term1_version):
    v = term1_version(GV, "students")
    detail = gv.get(f"/datasets/students/versions/{v}").json()
    roll = next(c for c in detail["columns"] if c["source_name"] == "Roll_No")
    assert roll["type"] == "text"
    assert {c["source_name"] for c in detail["columns"] if c["part_of_id"]} == {"Roll_No", "Section"}


@pytest.mark.term1
def test_same_design_twice_makes_one_version(gv):
    cols = kit.load_suggestion(1, GV, "classes")["columns"]
    a = gv.suggest("classes", cols)
    b = gv.suggest("classes", cols)
    assert a["decision"] == b["decision"] == "approved"
    assert a["version"] == b["version"]


def test_version_change_types(gv):
    ds = kit.make_dataset(GV, [{"Code": f"S{i}", "Marks": str(i), "House": "Red"} for i in range(1, 21)])
    v1 = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer")])
    assert v1["decision"] == "approved" and v1["change_type"] == "first_version"
    v2 = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer"),
                         col("House", "house", empty=True)])
    assert v2["decision"] == "approved" and v2["change_type"] == "column_added"
    v3 = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "decimal"),
                         col("House", "house", empty=True)])
    assert v3["decision"] == "approved" and v3["change_type"] == "type_widened"
    assert [v["change_type"] for v in gv.versions(ds)] == ["first_version", "column_added", "type_widened"]


# --------------------------------------------------------------------------- builds and reading

@pytest.mark.term1
def test_gv_attendance_build_counts_every_row(built):
    t0 = time.time()
    _, job = built(GV, "attendance")
    assert time.time() - t0 < 60
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (250000, 249875, 125)


@pytest.mark.term1
def test_rejected_values_are_listed(gv, built):
    v, _ = built(GV, "attendance")
    items = gv.all_rows("attendance", v, kind="rejected")
    assert len(items) == 125
    assert all(i["column"] == "Date" and i["reason"] == "cannot_convert" for i in items)


def test_build_twice_does_not_duplicate(gv):
    # 1 value in 1,000 can't convert: the suggestion passes (0.1%) and that row is rejected at build.
    ds = kit.make_dataset(GV, [{"Code": f"S{i}", "Marks": "x" if i == 3 else str(i)} for i in range(1, 1001)])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)])
    assert v["decision"] == "approved"
    first = gv.build(ds, v["version"])
    second = gv.build(ds, v["version"])
    assert (second["rows_received"], second["rows_loaded"], second["rows_rejected"]) == (1000, 999, 1)
    assert first["rows_loaded"] == second["rows_loaded"]
    assert len(gv.all_rows(ds, v["version"])) == 999


@pytest.mark.term1
def test_rows_are_typed_and_paged(sr, built):
    v, _ = built(SR, "attendance")
    page = sr.get("/datasets/attendance/rows", params={"version": v, "limit": 3}).json()
    assert len(page["rows"]) == 3 and page["next_cursor"]
    row = page["rows"][0]
    assert row["source_file"] == "Sunrise Attendance Jun-Nov.csv" and row["source_row"] == 1
    assert row["date"] == "2026-06-15" and row["attendance_status"] is True
    nxt = sr.get("/datasets/attendance/rows", params={"version": v, "limit": 3, "cursor": page["next_cursor"]}).json()
    assert [r["source_row"] for r in nxt["rows"]] == [4, 5, 6]


def test_unbuilt_version_is_409(gv):
    ds = kit.make_dataset(GV, [{"Code": "A"}])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    r = gv.get(f"/datasets/{ds}/rows", params={"version": v})
    assert r.status_code == 409 and r.json()["type"].endswith("not_built")


# --------------------------------------------------------------------------- joins

@pytest.mark.term1
def test_sunrise_marks_to_students_is_safe(sr, built):
    built(SR, "exam_marks"), built(SR, "students")
    r = sr.join(("exam_marks", "student_id"), ("students", "student_id"))
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "many_to_one" and body["double_counts"] is False
    assert body["match_rate"] == pytest.approx(1.0) and body["decision"] == "safe"


@pytest.mark.term1
def test_gv_marks_to_students_would_double_count(gv, built):
    built(GV, "exam_marks"), built(GV, "students")
    body = gv.join(("exam_marks", "student_id"), ("students", "student_id")).json()
    assert body["right_unique"] is False and body["double_counts"] is True
    assert body["decision"] == "unsafe"


# --------------------------------------------------------------------------- term 2

@pytest.mark.term2
def test_term2_gv_marks_widen_to_decimal(gv):
    res = gv.suggest("exam_marks", kit.load_suggestion(2, GV, "exam_marks")["columns"])
    assert res["decision"] == "approved"
    saved = gv.get(f"/datasets/exam_marks/versions/{res['version']}").json()
    assert saved["change_type"] == "type_widened"


@pytest.mark.term2
def test_term2_sunrise_dropping_a_required_column_needs_a_person(sr):
    cols = kit.load_suggestion(2, SR, "students")["columns"]
    latest = sr.versions("students")[-1]
    saved = sr.get(f"/datasets/students/versions/{latest['version']}").json()
    already = "DOB" not in {c["source_name"] for c in saved["columns"]}
    res = sr.suggest("students", cols)
    if already:  # approved on an earlier run: same design, same version
        assert res["decision"] == "approved" and res["version"] == latest["version"]
        return
    assert res["decision"] == "needs_review" and res["change_type"] == "column_removed"
    done = sr.approve(res["suggestion_id"])
    assert done["decision"] == "approved" and done["change_type"] == "column_removed"
