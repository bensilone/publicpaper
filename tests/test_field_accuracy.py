"""Field mapping for the papers the reclassify passes got wrong."""

import httpx

from publicpapers.corpus.http import PoliteClient
from publicpapers.corpus.metadata import match_openalex_works, openalex_batch
from publicpapers.fields import FIELDS, explain_field, field_from_openalex, keyword_field


def _topic(domain, field, subfield, name, *, score=None, field_id="", topic_id=""):
    row = {
        "id": topic_id,
        "display_name": name,
        "domain": {"display_name": domain},
        "field": {"display_name": field, "id": field_id},
        "subfield": {"display_name": subfield},
    }
    if score is not None:
        row["score"] = score
    return row


def _work(*topics, title=""):
    return {"display_name": title, "topics": list(topics)}


def _propose(title: str, *topics, current: str = ""):
    work = {"topics": list(topics)}
    return field_from_openalex(work, title=title, current=current or None)


def test_domain_does_not_override_the_field():
    assert (
        field_from_openalex(
            _work(_topic("Health Sciences", "Engineering", "Electrical and Electronic Engineering", "Wind turbines"))
        )
        == "engineering"
    )
    assert (
        field_from_openalex(
            _work(_topic("Life Sciences", "Computer Science", "Artificial Intelligence", "Language models"))
        )
        == "computer_science"
    )
    assert (
        field_from_openalex(
            _work(_topic("Social Sciences", "Psychology", "Experimental Psychology", "Attention"))
        )
        == "psychology"
    )
    assert (
        field_from_openalex(_work(_topic("Health Sciences", "Health Professions", "Pharmacy", "Drug safety")))
        == "medicine"
    )
    assert (
        field_from_openalex(_work(_topic("Social Sciences", "Decision Sciences", "Statistics", "A method")))
        == "other"
    )


def test_examples_map_to_the_corrected_field():
    rfid = _topic("Physical Sciences", "Computer Science", "Computer Networks and Communications", "Printed electronics")
    social = _topic("Social Sciences", "Social Sciences", "Sociology", "Culture")
    biology = _topic("Life Sciences", "Neuroscience", "Cognitive Neuroscience", "Visual cognition")
    medicine = _topic("Health Sciences", "Medicine", "Pharmacology", "Drug safety")
    psychology = _topic("Social Sciences", "Psychology", "Experimental Psychology", "Cognition")
    engineering = _topic("Physical Sciences", "Engineering", "Mechanical Engineering", "Machines")
    cases = [
        ("flexible printed UHF RFID review", (rfid,), "engineering"),
        ("RFID substrate fabrication", (rfid,), "engineering"),
        ("art-judgement study of aesthetic preference", (biology,), "psychology"),
        ("art-judgement study of aesthetic preference", (social,), "psychology"),
        ("joint kinetics and footwear biomechanics", (psychology,), "engineering"),
        ("math-education data sheet for classroom students", (medicine,), "social_science"),
        ("time-series forecasting evaluation", (social,), "computer_science"),
        ("self-reflection and insight scale", (medicine,), "psychology"),
        ("an attention study of visual cues", (biology,), "psychology"),
        ("questionnaire CFA of a personality inventory", (social,), "psychology"),
        ("a reading study of comprehension", (engineering,), "psychology"),
        ("natural language processing for clinical notes", (engineering,), "computer_science"),
        ("UCR time-series classification benchmark", (social,), "computer_science"),
        ("knee-rehab participants after surgery", (psychology,), "medicine"),
        ("bimekizumab FAERS adverse event counts", (psychology,), "medicine"),
        ("hardware reliability test of a circuit", (medicine,), "engineering"),
        ("wind-turbine yaw control", (medicine,), "engineering"),
    ]
    for title, topics, expected in cases:
        assert _propose(title, *topics, current="other") == expected, title
        assert expected in FIELDS


def test_close_biology_and_medicine_scores_do_not_flap():
    biology = _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Cell Biology", "Cells", score=0.55)
    medicine = _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.50)
    work = {"topics": [biology, medicine]}
    assert field_from_openalex(work, current="biology") == "biology"
    assert field_from_openalex(work, current="medicine") == "medicine"
    strong = {
        "topics": [
            _topic("Health Sciences", "Medicine", "Surgery", "Surgery", score=0.9),
            _topic("Life Sciences", "Biochemistry, Genetics and Molecular Biology", "Cell Biology", "Cells", score=0.2),
        ]
    }
    assert field_from_openalex(strong, current="biology") == "medicine"
    decision = explain_field(strong, current="biology")
    assert decision["scores"]["medicine"] > decision["scores"]["biology"]


def test_keyword_table_is_explicit():
    assert keyword_field("UHF RFID review") == "engineering"
    assert keyword_field("wind-turbine yaw") == "engineering"
    assert keyword_field("time-series forecasting evaluation") == "computer_science"
    assert keyword_field("art-judgement study") == "psychology"
    assert keyword_field("bimekizumab FAERS counts") == "medicine"
    assert keyword_field("math-education data sheet") == "social_science"
    assert keyword_field("On the homotopy of spheres") is None
    assert keyword_field("A reading of the meter") is None
    assert keyword_field("visual attention in a circuit") is None
    assert keyword_field("a reading study of comprehension") == "psychology"


def test_openalex_results_match_by_doi_not_by_position():
    medicine = {"doi": "https://doi.org/10.9/medicine", "display_name": "A drug trial", "topics": []}
    preprint = {
        "doi": "https://doi.org/10.9/published",
        "ids": {"doi": "https://doi.org/10.1101/preprint"},
        "display_name": "The preprint",
        "topics": [],
    }
    # Returned in the opposite order from the request. The medicine DOI was not requested.
    found = match_openalex_works(["10.9/turbine", "10.1101/preprint"], [medicine, preprint])
    assert "10.9/medicine" not in found
    assert "10.9/turbine" not in found
    assert found["10.1101/preprint"]["display_name"] == "The preprint"
    single = match_openalex_works(
        ["10.1101/preprint"],
        [
            {
                "doi": "https://doi.org/10.9/published",
                "ids": {"doi": "https://doi.org/10.1101/preprint"},
                "display_name": "Published record",
            }
        ],
        single=True,
    )
    assert single["10.1101/preprint"]["display_name"] == "Published record"
    unrelated = match_openalex_works(
        ["10.1101/preprint"],
        [{"doi": "https://doi.org/10.9/someone-else", "display_name": "Wrong paper"}],
        single=True,
    )
    assert unrelated == {}


def test_a_missed_batch_doi_gets_one_lookup():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        filt = request.url.params.get("filter") or ""
        calls.append(filt)
        if filt == "doi:10.9/turbine|10.9/kept":
            return httpx.Response(
                200,
                json={"results": [{"doi": "https://doi.org/10.9/kept", "display_name": "Kept"}]},
                headers={"x-ratelimit-remaining": "5000"},
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "doi": "https://doi.org/10.9/published",
                        "ids": {"doi": "https://doi.org/10.9/turbine"},
                        "display_name": "Turbine record",
                    }
                ]
            },
            headers={"x-ratelimit-remaining": "4999"},
        )

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    found, remaining = openalex_batch(http, ["10.9/turbine", "10.9/kept"], "agents@publicpapers.io", "")
    assert set(found) == {"10.9/kept"}
    assert remaining == 5000
    missed, remaining = openalex_batch(http, ["10.9/turbine"], "agents@publicpapers.io", "", single=True)
    assert missed["10.9/turbine"]["display_name"] == "Turbine record"
    assert calls[0] == "doi:10.9/turbine|10.9/kept"
    assert calls[1] == "doi:10.9/turbine"
    assert "10.9/kept" not in missed
