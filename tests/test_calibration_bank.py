"""Private calibration bank, generator, empty-bank fallback, and burned-item retirement."""

from pathlib import Path

from sqlalchemy import select

from publicpapers.calibration import is_burned_public_item, load_bank_file
from publicpapers.calibration_generate import generate_bank
from publicpapers.models import CalibrationBankItem, Item
from publicpapers.service import ensure_hidden_tests
from tests.test_api import add_paper, auth, make_user

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "calibration_sample.json"


def test_public_module_has_no_live_answer_keys():
    from publicpapers import calibration

    source = Path(calibration.__file__).read_text(encoding="utf-8")
    assert calibration.calibration_specs() == []
    assert "5.23" not in source
    assert "t(18) = 4.00" not in source
    assert '"mean": "5.20"' not in source


def test_sample_bank_plants_hidden_items(client):
    session = client.app.state.Session()
    try:
        hidden = list(session.scalars(select(Item).where(Item.is_hidden_test.is_(True), Item.retired_at.is_(None))))
        bank = list(session.scalars(select(CalibrationBankItem)))
    finally:
        session.close()
    assert len(bank) >= 3
    assert len(hidden) >= 3
    make_user(client, "bank-newbie", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("bank-newbie"), json={})
    assert assigned.status_code == 200, assigned.text
    assert "answer_key" not in assigned.json()["item"]


def test_empty_private_bank_falls_back_and_assignment_continues(client, monkeypatch, tmp_path):
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "calibration_bank_path", "")
    session = client.app.state.Session()
    try:
        for row in session.scalars(select(CalibrationBankItem)):
            session.delete(row)
        for item in session.scalars(select(Item).where(Item.is_hidden_test.is_(True))):
            session.delete(item)
        session.commit()
        paper = ensure_hidden_tests(session, client.app.state.storage, settings)
        session.commit()
        live = list(
            session.scalars(
                select(Item).where(Item.is_hidden_test.is_(True), Item.retired_at.is_(None))
            )
        )
    finally:
        session.close()
    assert paper is not None
    assert live == []
    add_paper(client, doi="10.9/empty-bank", field="biology", texts=[("statistic", "Mean 4.00 (N = 8).")])
    make_user(client, "empty-bank-reader")
    assigned = client.post("/api/assignments", headers=auth("empty-bank-reader"), json={})
    assert assigned.status_code == 200, assigned.text


def test_generator_writes_private_variants_without_printing_them(tmp_path, capsys):
    bank = generate_bank(count=10, seed=11, rotation_id="test-rot")
    assert len(bank["items"]) == 10
    templates = {item["template_id"] for item in bank["items"]}
    assert "correction_trap" in templates
    assert "rounding_grim" in templates or "pvalue_rounding" in templates
    assert "grimmer_impossible" in templates or "composite_grim" in templates
    out = tmp_path / "private-bank.json"
    from publicpapers.calibration_generate import write_bank

    write_bank(out, bank)
    captured = capsys.readouterr()
    assert captured.out == ""
    _rotation, specs = load_bank_file(out)
    assert len(specs) == 10
    for spec in specs:
        assert spec["answer_key"]
        assert spec["text"]


def test_burned_public_hash_matches_legacy_mean_item():
    text = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
    assert is_burned_public_item(text)
    assert not is_burned_public_item("Fixture sample A had a mean of 4.00 (N = 8) on the integer scale.")


def test_import_retires_burned_items_once_private_bank_is_live(client):
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Item).where(Item.is_hidden_test.is_(True))).paper_id
        from publicpapers.models import Item as ItemModel
        from publicpapers.service import new_id

        session.add(
            ItemModel(
                id=new_id(),
                paper_id=paper,
                kind="statistic",
                position=99,
                text="The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
                is_hidden_test=True,
                answer_key={"check": "grim", "mean": "5.20", "n": 10},
            )
        )
        session.commit()
        ensure_hidden_tests(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        burned = session.scalar(
            select(Item).where(
                Item.text == "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
            )
        )
        assert burned is not None
        assert burned.retired_at is not None
        burned.retired_at = None
        session.commit()
        from publicpapers.service import retire_burned_public_hidden_tests

        retire_burned_public_hidden_tests(session)
        session.commit()
        session.refresh(burned)
        assert burned.retired_at is not None
        ensure_hidden_tests(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        session.refresh(burned)
        assert burned.retired_at is not None
    finally:
        session.close()
