"""Corpus XML reads, and passages that must not be our own instructions."""

import logging

from publicpapers.checks.code_links import claim_is_usable, unit_instructions
from publicpapers.config import Settings
from publicpapers.corpus.materialize import corpus_bucket_name, corpus_storage
from publicpapers.discovery import (
    _stored_corpus_xml,
    passage_is_acceptable,
    question_item_text,
    retire_reference_question_items,
    select_question_passage,
)
from publicpapers.models import Item, Paper
from publicpapers.service import new_id
from publicpapers.textrepair import repair_text
from tests.test_api import add_paper, auth, make_user


def test_corpus_bucket_defaults_when_the_env_var_is_unset(monkeypatch):
    captured = {}

    def fake_build(backend, directory, bucket):
        captured["backend"] = backend
        captured["bucket"] = bucket
        return object()

    monkeypatch.setattr("publicpapers.corpus.materialize.build_storage", fake_build)
    settings = Settings(storage_backend="gcs", gcs_bucket="papers-bucket", corpus_bucket="")
    assert corpus_bucket_name(settings) == "publicpapers-517500-corpus"
    corpus_storage(settings)
    assert captured["bucket"] == "publicpapers-517500-corpus"
    explicit = Settings(storage_backend="gcs", corpus_bucket="other-corpus", gcs_bucket="papers-bucket")
    assert corpus_bucket_name(explicit) == "other-corpus"


def test_xml_read_failure_warns_with_the_error_type(monkeypatch, caplog):
    class Missing:
        xml_key = "corpus/xml/missing.xml"

    class Boom:
        def get_bytes(self, key):
            raise FileNotFoundError(key)

    monkeypatch.setattr(
        "publicpapers.corpus.materialize.corpus_storage",
        lambda settings: Boom(),
    )
    caplog.set_level(logging.WARNING, logger="publicpapers")
    data, error = _stored_corpus_xml(Missing(), Settings())
    assert data == b""
    assert error == "FileNotFoundError"
    assert "question_pool xml_read_failed error=FileNotFoundError" in caplog.text


def test_instruction_text_is_never_a_passage(client, caplog):
    prose = "Results. " + ("The treated group improved after adjustment for age and site. " * 8)
    instructions = unit_instructions(
        claim="The fitted model uses 12 free parameters in the training configuration.",
        host="github",
        url="https://github.com/author/model",
        version="a" * 40,
    )
    assert select_question_passage([("code_consistency", instructions), ("statistic", prose)]) is not None
    assert "Do not run" not in (select_question_passage([("code_consistency", instructions)]) or "")
    assert select_question_passage([("statistic", instructions)]) is None
    assert passage_is_acceptable(instructions) is False
    add_paper(client, doi="10.9/instr", field="biology", texts=[("statistic", "A short note.")])
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/instr"))
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="question_extraction",
                position=3,
                text=question_item_text(instructions),
                is_hidden_test=False,
            )
        )
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        assert retire_reference_question_items(session) == 1
        session.commit()
        assert "retired_instruction_question_items count=1" in caplog.text
        stored = session.scalar(select(Item).where(Item.kind == "question_extraction"))
        assert stored.retired_at is not None
        assert retire_reference_question_items(session) == 0
    finally:
        session.close()


def test_captions_preamble_and_claims():
    assert select_question_passage(
        [("statistic", "Extended Data Table 1. The fitted value is 12 for the configuration.")]
    ) is None
    assert select_question_passage(
        [("statistic", "( d ) Correlation of the fitted parameter 12 with the model output.")]
    ) is None
    assert claim_is_usable("Figure 15 Results from a post-course survey of 80 participants.") is False
    assert claim_is_usable("Extended Data Table 1 lists the 12 fitted parameters of the model.") is False
    assert claim_is_usable("(a) The fitted model uses 12 parameters in the training configuration.") is False
    assert claim_is_usable(
        "Participants provided consent and ethics approval covered the 12 fitted parameters of the model."
    ) is False
    assert claim_is_usable(
        "The fitted model uses 12 free parameters in the training configuration for the full participant sample."
    ) is True
    preamble = (
        r"\documentclass{article} \usepackage{amsmath,wasysym,amsfonts} "
        r"minimal amsmath wasysym amsfonts amssymb document"
    )
    assert select_question_passage([("statistic", preamble)]) is None
    from publicpapers.discovery import snap_to_sentences

    fragment = "improved after adjustment. " + (
        "The treated group improved after adjustment for age and site. " * 6
    )
    chosen = select_question_passage([("statistic", "Results. " + fragment)])
    assert chosen is not None
    assert not chosen[0].islower()
    assert chosen.endswith(".")
    assert not chosen.lower().startswith("improved after")


def test_mojibake_is_repaired_and_item_status_is_public(client):
    assert "â" not in repair_text("childrenâ€™s")
    assert repair_text("childrenâ€™s").startswith("children")
    assert "â" not in repair_text("humanâ€“machine")
    assert "â" not in repair_text("W&Bâ€™s")
    assert repair_text("Î³") == "γ"
    assert repair_text(repair_text("childrenâ€™s")) == repair_text("childrenâ€™s")
    add_paper(
        client,
        doi="10.9/chateau",
        field="biology",
        texts=[("question_extraction", "Passage: The château housed 12 samples after the move.")],
    )
    session = client.app.state.Session()
    try:
        from publicpapers.discovery import repair_garbled_units

        repaired, retired = repair_garbled_units(session)
        assert repaired == 0
        assert retired == 0
    finally:
        session.close()
    item_id = add_paper(
        client,
        doi="10.9/status-item",
        field="biology",
        texts=[("statistic", "The mean was 5.20 (N = 10).")],
    )[0]
    make_user(client, "status-reader")
    body = client.get(f"/api/items/{item_id}", headers=auth("status-reader")).json()
    assert body["status"] == "open"
    assert "text" not in body
    session = client.app.state.Session()
    try:
        from publicpapers.service import utcnow

        item = session.get(Item, item_id)
        item.retired_at = utcnow()
        session.commit()
    finally:
        session.close()
    again = client.get(f"/api/items/{item_id}", headers=auth("status-reader")).json()
    assert again["status"] == "retired"
