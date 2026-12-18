"""Trial registry, publisher notices, and supplement patterns.

Network calls are mocked. A timeout or a missing field is not applicable.
"""

import httpx
import pytest

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.registry import fetch_study, nct_ids, parse_study, trial_result
from publicpapers.checks.runner import run_check
from publicpapers.checks.sheets import pattern_in_table, sheet_result
from publicpapers.grounding import assert_grounded
from publicpapers.labels import FLAG_LABELS, is_flag
from publicpapers.notices import lookup_notices, notice_result, parse_crossref_notices, parse_europepmc_notices, parse_pubmed_notices
from tests.test_api import add_paper, auth, lease_and_submit, make_user


def _rows(header, body):
    return [header, *body]


def _mean_rows():
    body = [[str(i), str(i + 4), str(i + 2)] for i in range(1, 9)]
    return _rows(["rep1", "rep2", "rep3"], body)


def test_nct_ids_keep_order_and_drop_duplicates():
    text = "See NCT01234567 and nct01234567, then NCT00000001."
    assert nct_ids(text) == ["NCT01234567", "NCT00000001"]
    assert nct_ids("no trial here") == []


def test_trial_registry_matches_and_flags():
    study = {
        "nct_id": "NCT01234567",
        "enrollment": 120,
        "enrollment_type": "ACTUAL",
        "arm_count": 2,
        "primary_outcome_count": 1,
    }
    extraction = {
        "check": "trial_registry",
        "nct_id": "NCT01234567",
        "enrollment": "120",
        "enrollment_type": "actual",
        "arm_count": "2",
        "primary_outcome_count": "1",
    }
    label, evidence = trial_result(extraction, True, study)
    assert label == "consistent"
    assert evidence["consistent"] is True

    mismatch = dict(extraction, enrollment="80")
    label, evidence = trial_result(mismatch, True, study)
    assert label == "registry_enrollment_mismatch"
    assert is_flag(label)

    arms = dict(extraction, arm_count="3", enrollment="120")
    label, _evidence = trial_result(arms, True, study)
    assert label == "registry_arm_mismatch"

    outcomes = dict(extraction, primary_outcome_count="4")
    label, _evidence = trial_result(outcomes, True, study)
    assert label == "registry_outcome_mismatch"


def test_trial_registry_does_not_compare_actual_with_anticipated():
    study = {
        "nct_id": "NCT01234567",
        "enrollment": 200,
        "enrollment_type": "ANTICIPATED",
        "arm_count": None,
        "primary_outcome_count": None,
    }
    extraction = {
        "check": "trial_registry",
        "nct_id": "NCT01234567",
        "enrollment": "120",
        "enrollment_type": "actual",
    }
    label, evidence = trial_result(extraction, True, study)
    assert label == "not_applicable"
    assert evidence["reason"] == "nothing_comparable"


def test_trial_registry_rounds_a_printed_enrollment():
    study = {
        "nct_id": "NCT01234567",
        "enrollment": 120,
        "enrollment_type": "ACTUAL",
        "arm_count": None,
        "primary_outcome_count": None,
    }
    extraction = {"check": "trial_registry", "nct_id": "NCT01234567", "enrollment": "120.0"}
    label, _evidence = trial_result(extraction, True, study)
    assert label == "consistent"


def test_trial_registry_timeout_and_missing_record_are_not_applicable():
    extraction = {"check": "trial_registry", "nct_id": "NCT01234567", "enrollment": "120"}
    label, evidence = trial_result(extraction, False, None)
    assert label == "not_applicable"
    assert evidence["reason"] == "registry_unavailable"
    label, evidence = trial_result(extraction, True, None)
    assert evidence["reason"] == "registry_not_found"


def test_fetch_study_uses_the_client_and_survives_a_timeout():
    payload = {
        "protocolSection": {
            "identificationModule": {"nctId": "NCT01234567"},
            "designModule": {"enrollmentInfo": {"count": 40, "type": "ACTUAL"}},
            "armsInterventionsModule": {"armGroups": [{}, {}]},
            "outcomesModule": {"primaryOutcomes": [{}]},
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/NCT01234567")
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        available, study = fetch_study("NCT01234567", client)
    assert available is True
    assert study["enrollment"] == 40
    assert study["arm_count"] == 2
    assert study["primary_outcome_count"] == 1

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with httpx.Client(transport=httpx.MockTransport(down)) as client:
        available, study = fetch_study("NCT01234567", client)
    assert available is False
    assert study is None


def test_parse_study_leaves_missing_fields_empty():
    study = parse_study({"protocolSection": {"identificationModule": {"nctId": "NCT00000001"}}})
    assert study["enrollment"] is None
    assert study["arm_count"] is None
    assert study["primary_outcome_count"] is None


def test_trial_numbers_must_be_in_the_quote():
    quote = "Trial NCT01234567 enrolled 120 participants in 2 arms."
    extraction = normalize_extraction(
        {
            "check": "trial_registry",
            "nct_id": "NCT01234567",
            "enrollment": "120",
            "enrollment_type": "actual",
            "arm_count": "2",
        },
        "statistic",
    )
    assert_grounded(extraction, quote, quote, "statistic")
    missing = dict(extraction, nct_id="NCT99999999")
    with pytest.raises(ExtractionError) as caught:
        assert_grounded(missing, quote, quote, "statistic")
    assert caught.value.code == "number_not_in_quote"


def test_publisher_notice_parsers():
    crossref = parse_crossref_notices(
        {
            "title": ["A paper"],
            "update-to": [{"type": "erratum", "DOI": "10.1/err"}],
            "relation": {"is-retracted-by": [{"id": "10.1/ret", "id-type": "doi"}]},
        }
    )
    kinds = {row["kind"] for row in crossref}
    assert kinds == {"erratum", "retraction"}
    epmc = parse_europepmc_notices(
        {
            "isRetracted": "Y",
            "commentCorrectionList": {
                "commentCorrection": [{"type": "Expression of concern in", "doi": "10.1/eoc"}]
            },
        }
    )
    assert {row["kind"] for row in epmc} == {"retraction", "expression_of_concern"}
    pubmed = parse_pubmed_notices({"pubtype": ["Retracted Publication", "Journal Article"]})
    assert pubmed[0]["kind"] == "retraction"
    assert parse_pubmed_notices({"pubtype": ["Journal Article"]}) == []


def test_notice_result_orders_retraction_first():
    found = {
        "ok": True,
        "notices": [
            {"kind": "correction", "source": "crossref", "summary": "Crossref records a correction for this paper.", "notice_doi": ""},
            {"kind": "retraction", "source": "europepmc", "summary": "Europe PMC records a retraction for this paper.", "notice_doi": ""},
        ],
    }
    label, evidence = notice_result("10.1/example", found)
    assert label == "publisher_retraction"
    assert label in FLAG_LABELS
    assert "retraction" in evidence["summary"]
    label, evidence = notice_result("10.1/example", {"ok": True, "notices": []})
    assert label == "consistent"
    label, evidence = notice_result("10.1/example", {"ok": False, "notices": []})
    assert label == "not_applicable"
    label, _evidence = notice_result(None, None)
    assert label == "not_applicable"


def test_lookup_notices_reads_mocked_sources_and_ignores_timeouts():
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "api.crossref.org":
            return httpx.Response(
                200,
                json={"message": {"relation": {"has-expression-of-concern": [{"id": "10.1/eoc"}]}}},
            )
        if host == "www.ebi.ac.uk":
            return httpx.Response(200, json={"resultList": {"result": [{"pmid": "55", "isRetracted": "N"}]}})
        if "esummary" in request.url.path:
            return httpx.Response(200, json={"result": {"55": {"pubtype": ["Journal Article"]}}})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        found = lookup_notices("10.1000/example", client)
    assert found["ok"] is True
    assert found["notices"][0]["kind"] == "expression_of_concern"

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    with httpx.Client(transport=httpx.MockTransport(down)) as client:
        found = lookup_notices("10.1000/example", client)
    assert found == {"ok": False, "notices": []}


def test_a_submitted_notice_is_stored_and_shown(client, monkeypatch):
    text = "The analysis included every enrolled participant."
    item_id = add_paper(client, doi="10.9/notice-paper", field="biology", texts=[("statistic", text)])[0]
    notices = [
        {
            "kind": "correction",
            "source": "crossref",
            "summary": "Crossref records a correction for this paper.",
            "notice_doi": "10.9/correction",
        }
    ]
    monkeypatch.setattr(
        "publicpapers.notices.lookup_notices",
        lambda doi, client=None: {"ok": True, "notices": notices},
    )
    make_user(client, "notice-bot")
    response = lease_and_submit(
        client,
        "notice-bot",
        item_id,
        {"check": "editorial_notice"},
        text,
    )
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "publisher_correction"
    public = client.get("/api/papers", params={"doi": "10.9/notice-paper"}).json()
    assert public["notices"][0]["summary"] == "Crossref records a correction for this paper."
    assert public["notices"][0]["notice_doi"] == "10.9/correction"
    page = client.get("/lookup", params={"doi": "10.9/notice-paper"}).text
    assert "Publisher notices" in page
    assert "Crossref records a correction" in page


def test_assignment_lists_a_printed_nct_id(client):
    text = "Registered as NCT01234567 before enrollment."
    add_paper(client, doi="10.9/nct-paper", field="biology", texts=[("statistic", text)])
    make_user(client, "nct-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("nct-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    assigned = client.post("/api/assignments", headers=auth("nct-bot"), json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["nct_ids"] == ["NCT01234567"]
    assert assigned.json()["item"]["notices"] == []
    assert "10.9/nct-paper" not in assigned.text


def test_replicate_mean_offset_and_scale():
    mean = pattern_in_table(_mean_rows())
    assert mean["label"] == "replicate_mean_match"
    offset = pattern_in_table(_rows(["a", "b"], [[str(i), str(i + 5)] for i in range(1, 9)]))
    assert offset["label"] == "column_offset_duplicate"
    scale = pattern_in_table(_rows(["a", "b"], [[str(i), str(i * 3)] for i in range(1, 9)]))
    assert scale["label"] == "column_scale_duplicate"


def test_sheet_patterns_skip_rounding_summaries_units_and_constants():
    # The integer half-up of each mean is printed, but the mean itself is *.5.
    # Those columns are also not a constant offset or a constant scale.
    rounded = _rows(
        ["a", "b", "c"],
        [
            ["1", "4", "3"],
            ["2", "7", "5"],
            ["3", "8", "6"],
            ["5", "12", "9"],
            ["6", "15", "11"],
            ["9", "20", "15"],
            ["10", "23", "17"],
            ["11", "30", "21"],
        ],
    )
    assert pattern_in_table(rounded) is None
    labeled = _rows(
        ["rep1", "rep2", "mean"],
        [[str(i), str(i * i), str((i + i * i) // 2)] for i in range(1, 9)],
    )
    assert pattern_in_table(labeled) is None
    units = _rows(["mass_g", "mass_mg"], [[str(i), str(i * 1000)] for i in range(1, 9)])
    assert pattern_in_table(units) is None
    constant = _rows(["a", "b"], [["1", "1"] for _ in range(8)])
    assert pattern_in_table(constant) is None
    short = _rows(["a", "b"], [[str(i), str(i + 5)] for i in range(1, 4)])
    assert pattern_in_table(short) is None


def test_a_row_can_be_the_mean_of_two_other_rows():
    first = [str(i) for i in range(1, 9)]
    second = [str(i + 4) for i in range(1, 9)]
    third = [str(i + 2) for i in range(1, 9)]
    found = pattern_in_table([first, second, third])
    assert found["label"] == "replicate_mean_match"
    assert "Row 3" in found["summary"]


def test_sheet_result_reads_a_mocked_file(monkeypatch):
    body = "\n".join(["a,b"] + [f"{i},{i + 5}" for i in range(1, 9)]).encode()
    monkeypatch.setattr("publicpapers.checks.sheets.fetch_public_url", lambda url: body)
    label, evidence = sheet_result(
        {
            "check": "sheet_pattern",
            "location": "Supplementary file 1",
            "file_url": "https://example.org/supplement.csv",
        }
    )
    assert label == "column_offset_duplicate"
    assert evidence["consistent"] is False

    def down(_url):
        raise ExtractionError("source_unavailable", "down")

    monkeypatch.setattr("publicpapers.checks.sheets.fetch_public_url", down)
    label, evidence = sheet_result(
        {
            "check": "sheet_pattern",
            "location": "Supplementary file 1",
            "file_url": "https://example.org/missing.csv",
        }
    )
    assert label == "not_applicable"
    assert evidence["reason"] == "source_unavailable"


def test_a_clean_sheet_is_consistent(monkeypatch):
    body = "\n".join(["a,b"] + [f"{i},{i * i}" for i in range(1, 9)]).encode()
    monkeypatch.setattr("publicpapers.checks.sheets.fetch_public_url", lambda url: body)
    label, evidence = run_check(
        normalize_extraction(
            {
                "check": "sheet_pattern",
                "location": "Supplementary file 1",
                "file_url": "https://example.org/supplement.csv",
            },
            "table",
        )
    )
    assert label == "consistent"
    assert evidence["consistent"] is True


def test_sheet_location_must_be_in_the_quote():
    extraction = normalize_extraction(
        {
            "check": "sheet_pattern",
            "location": "Supplementary file 1",
            "file_url": "https://example.org/supplement.csv",
        },
        "table",
    )
    quote = "Supplementary file 1. Replicate measurements are deposited."
    assert_grounded(extraction, quote, quote, "table", check_files=False)
    with pytest.raises(ExtractionError) as caught:
        assert_grounded(extraction, "No file name here at all.", "No file name here at all.", "table", check_files=False)
    assert caught.value.code == "quote_not_in_source"
