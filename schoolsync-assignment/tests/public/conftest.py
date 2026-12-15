import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import kit  # noqa: E402

# The approvals a person would make for the term 1 suggestions that need review.
TERM1_FIXES = {
    ("green_valley", "students"): [{"source_name": "Roll_No", "type": "text"},
                                   {"source_name": "Section", "part_of_id": True}],
    ("green_valley", "exam_marks"): [{"source_name": "Marks", "empty_values": ["AB"]},
                                     {"source_name": "Subject", "part_of_id": True},
                                     {"source_name": "Exam", "part_of_id": True}],
    ("sunrise", "classes"): [{"source_name": "Std", "type": "text"}],
    ("sunrise", "exam_marks"): [{"source_name": "Score", "can_be_empty": True}],
}


def pytest_configure(config):
    config.addinivalue_line("markers", "term1: needs only term 1 seed data (skipped once term 2 is loaded)")
    config.addinivalue_line("markers", "term2: needs term 2 seed data (run seed/load_seed.py --term 2 first)")
    config.addinivalue_line("markers", "bonus: the optional activate / rollback endpoints")


_term2 = None


def pytest_runtest_setup(item):
    global _term2
    marks = {m.name for m in item.iter_markers()}
    if marks & {"term1", "term2"}:
        if _term2 is None:
            _term2 = kit.term2_loaded()
        if "term1" in marks and _term2:
            pytest.skip("term 2 data is loaded; this test checks term 1 numbers")
        if "term2" in marks and not _term2:
            pytest.skip("load term 2 first: python seed/load_seed.py --term 2")


@pytest.fixture(scope="session")
def gv():
    return kit.Api(kit.GV)


@pytest.fixture(scope="session")
def sr():
    return kit.Api(kit.SR)


@pytest.fixture(scope="session")
def apis(gv, sr):
    return {kit.GV: gv, kit.SR: sr}


@pytest.fixture(scope="session")
def term1_version(apis):
    """Make sure the term 1 design of a seed table is saved, approving it like a person would.

    Safe to call again: the same design returns the version that already exists.
    """
    cache = {}

    def get(tenant: str, dataset: str) -> int:
        if (tenant, dataset) in cache:
            return cache[(tenant, dataset)]
        api = apis[tenant]
        res = api.suggest(dataset, kit.load_suggestion(1, tenant, dataset)["columns"])
        if res["decision"] == "needs_review":
            res = api.approve(res["suggestion_id"], TERM1_FIXES.get((tenant, dataset), []))
        assert res["decision"] == "approved", res
        cache[(tenant, dataset)] = res["version"]
        return res["version"]

    return get


@pytest.fixture(scope="session")
def built(apis, term1_version):
    """Build the term 1 version of a seed table once per test session."""
    cache = {}

    def get(tenant: str, dataset: str) -> tuple[int, dict]:
        if (tenant, dataset) not in cache:
            v = term1_version(tenant, dataset)
            cache[(tenant, dataset)] = (v, apis[tenant].build(dataset, v))
        return cache[(tenant, dataset)]

    return get
