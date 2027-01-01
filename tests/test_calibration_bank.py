"""Private calibration bank, generator, empty-bank fallback, and burned-item retirement."""

import json
import logging
from pathlib import Path

from sqlalchemy import select

from publicpapers.calibration import is_burned_public_item, load_bank_file
from publicpapers.calibration_generate import generate_bank
from publicpapers.models import CalibrationBankItem, Contributor, Item
from publicpapers.service import ensure_hidden_tests
from tests.test_api import add_paper, auth, make_user

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "calibration_sample.json"
ROTATE = Path(__file__).resolve().parent / "fixtures" / "calibration_rotate.json"
CLI_SECRET_MARKERS = (
    '"mean": "4.00"',
    '"mean": "4.12"',
    '"mean": "6.00"',
    '"mean": "6.12"',
    "Fixture sample A",
    "Fixture sample B",
    "Fixture contrast",
    "Fixture rotate sample C",
    "Fixture rotate sample D",
    "Fixture rotate contrast",
)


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


def _assert_no_api_secrets(blob: str) -> None:
    lowered = blob.casefold()
    assert "answer_key" not in lowered
    assert "is_hidden_test" not in lowered
    assert "hidden_test" not in lowered


def _assert_no_cli_secrets(blob: str) -> None:
    _assert_no_api_secrets(blob)
    for marker in CLI_SECRET_MARKERS:
        assert marker not in blob


def _cli_env(monkeypatch, database_url: str, storage_dir: Path) -> None:
    from publicpapers.config import get_settings

    monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", database_url)
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_DIR", str(storage_dir))
    monkeypatch.delenv("PUBLICPAPERS_CALIBRATION_BANK_PATH", raising=False)
    get_settings.cache_clear()


def test_import_cli_writes_bank_without_printing_keys(tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from publicpapers.app import create_app
    from publicpapers.config import Settings, get_settings
    from publicpapers.jobs.calibration import main as calibration_main

    database_url = f"sqlite+pysqlite:///{tmp_path / 'import.db'}"
    storage_dir = tmp_path / "store"
    settings = Settings(
        database_url=database_url,
        storage_backend="local",
        storage_dir=str(storage_dir),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        calibration_bank_path="",
        calibration_tests=3,
        test_item_rate=0,
        discovery_rate=0,
        lookup_notices=False,
        github_client_id="",
        github_client_secret="",
    )
    application = create_app(settings)
    with TestClient(application):
        _cli_env(monkeypatch, database_url, storage_dir)
        try:
            assert calibration_main(["import", "--file", str(SAMPLE)]) == 0
            printed = capsys.readouterr().out
            assert "imported inserted=" in printed
            assert "inserted_ids=" in printed
            _assert_no_cli_secrets(printed)
            session = application.state.Session()
            try:
                rows = list(session.scalars(select(CalibrationBankItem)))
                live = list(
                    session.scalars(
                        select(Item).where(Item.is_hidden_test.is_(True), Item.retired_at.is_(None))
                    )
                )
            finally:
                session.close()
            assert len(rows) == 4
            assert len(live) == 4
        finally:
            get_settings.cache_clear()


def test_rotate_cli_prints_counts_and_ids_only(tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from publicpapers.app import create_app
    from publicpapers.config import Settings, get_settings
    from publicpapers.jobs.calibration import main as calibration_main

    database_url = f"sqlite+pysqlite:///{tmp_path / 'rotate.db'}"
    storage_dir = tmp_path / "store"
    settings = Settings(
        database_url=database_url,
        storage_backend="local",
        storage_dir=str(storage_dir),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        calibration_bank_path=str(SAMPLE),
        calibration_tests=3,
        test_item_rate=0,
        discovery_rate=0,
        lookup_notices=False,
        github_client_id="",
        github_client_secret="",
    )
    application = create_app(settings)
    with TestClient(application):
        _cli_env(monkeypatch, database_url, storage_dir)
        try:
            assert calibration_main(["rotate", "--file", str(ROTATE)]) == 0
            printed = capsys.readouterr().out
            assert "rotated deactivated=" in printed
            assert "inserted=3" in printed
            assert "deactivated_ids=" in printed
            assert "inserted_ids=" in printed
            _assert_no_cli_secrets(printed)
        finally:
            get_settings.cache_clear()


def test_rotate_preserves_history_and_open_lease_scoring(client):
    from publicpapers.calibration import load_bank_file, rotate_bank_specs
    from publicpapers.service import new_id, utcnow

    make_user(client, "rotate-holder", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("rotate-holder"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    _assert_no_api_secrets(assigned.text)
    session = client.app.state.Session()
    try:
        item = session.get(Item, body["item"]["id"])
        assert item is not None and item.is_hidden_test is True
        answer = dict(item.answer_key)
        quote = item.text
        old_ids = {row.id for row in session.scalars(select(CalibrationBankItem))}
        person = session.scalar(select(Contributor).where(Contributor.github_login == "rotate-holder"))
        before_correct = int(person.test_correct or 0)
        before_total = int(person.test_total or 0)
        person_id = person.id
        _rotation, specs = load_bank_file(ROTATE)
        rotate_bank_specs(session, specs, now=utcnow(), new_id=new_id)
        ensure_hidden_tests(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        rows = list(session.scalars(select(CalibrationBankItem)))
        assert old_ids.issubset({row.id for row in rows})
        inactive = [row for row in rows if row.id in old_ids]
        assert inactive
        assert all(not row.active and row.retired_at is not None for row in inactive)
        active = [row for row in rows if row.active and row.retired_at is None]
        assert {row.slug for row in active} == {"rotate-grim-ok", "rotate-grim-flag", "rotate-t-ok"}
        person = session.get(Contributor, person_id)
        assert int(person.test_correct or 0) == before_correct
        assert int(person.test_total or 0) == before_total
        planted_old = session.get(Item, body["item"]["id"])
        assert planted_old is not None
        assert planted_old.answer_key == answer
        assert planted_old.retired_at is not None
    finally:
        session.close()

    submitted = client.post(
        "/api/submissions",
        headers=auth("rotate-holder"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": quote,
            "extraction": answer,
            "label": "consistent",
        },
    )
    assert submitted.status_code == 200, submitted.text
    _assert_no_api_secrets(submitted.text)
    session = client.app.state.Session()
    try:
        person = session.get(Contributor, person_id)
        assert int(person.test_total or 0) == before_total + 1
        assert int(person.test_correct or 0) == before_correct + 1
    finally:
        session.close()


def test_hidden_scoring_matches_fixture_key(client):
    make_user(client, "score-holder", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("score-holder"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    session = client.app.state.Session()
    try:
        item = session.get(Item, body["item"]["id"])
        answer = dict(item.answer_key)
        quote = item.text
        from publicpapers.service import _score_hidden

        person = session.scalar(select(Contributor).where(Contributor.github_login == "score-holder"))
        assert _score_hidden(person, item, answer) is True
        wrong = dict(answer)
        if "n" in wrong:
            wrong["n"] = int(wrong["n"]) + 1
        elif "df" in wrong:
            wrong["df"] = int(wrong["df"]) + 1
        assert _score_hidden(person, item, wrong) is False
    finally:
        session.close()
    good = client.post(
        "/api/submissions",
        headers=auth("score-holder"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": quote,
            "extraction": answer,
            "label": "consistent",
        },
    )
    assert good.status_code == 200, good.text
    me = client.get("/api/me", headers=auth("score-holder"))
    assert me.status_code == 200
    payload = me.json()
    assert payload["test_total"] == 1
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "score-holder"))
        assert int(person.test_correct or 0) == 1
        assert int(person.test_total or 0) == 1
    finally:
        session.close()
    _assert_no_api_secrets(good.text)
    _assert_no_api_secrets(me.text)


def test_public_api_never_returns_answer_keys_or_test_flags(client):
    make_user(client, "api-hidden", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("api-hidden"), json={})
    assert assigned.status_code == 200, assigned.text
    _assert_no_api_secrets(assigned.text)
    item_id = assigned.json()["item"]["id"]
    lease_id = assigned.json()["lease_id"]
    paths = [
        client.get("/api/me", headers=auth("api-hidden")),
        client.get("/api/me/leases", headers=auth("api-hidden")),
        client.get("/api/assignments", headers=auth("api-hidden")),
        client.get(f"/api/assignments/{lease_id}/context", headers=auth("api-hidden")),
        client.get(f"/api/items/{item_id}", headers=auth("api-hidden")),
        client.get("/api/stats"),
        client.get("/api/leaderboard"),
    ]
    for response in paths:
        assert response.status_code in {200, 404, 405}, response.text
        _assert_no_api_secrets(response.text)
        if response.headers.get("content-type", "").startswith("application/json"):
            dumped = json.dumps(response.json())
            _assert_no_api_secrets(dumped)


def test_empty_bank_boot_logs_warning_and_does_not_load_public_keys(tmp_path, caplog):
    from fastapi.testclient import TestClient

    from publicpapers.app import create_app
    from publicpapers.config import Settings

    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'empty.db'}",
        storage_backend="local",
        storage_dir=str(tmp_path / "store"),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        calibration_bank_path="",
        calibration_tests=3,
        test_item_rate=0.1,
        discovery_rate=0,
        lookup_notices=False,
        github_client_id="",
        github_client_secret="",
    )
    with caplog.at_level(logging.WARNING, logger="publicpapers"):
        application = create_app(settings)
        with TestClient(application) as local:
            health = local.get("/health")
            assert health.status_code == 200
            session = application.state.Session()
            try:
                bank = list(session.scalars(select(CalibrationBankItem)))
                hidden = list(session.scalars(select(Item).where(Item.is_hidden_test.is_(True))))
            finally:
                session.close()
            make_user(local, "empty-boot", calibrated=True)
            add_paper(local, doi="10.9/empty-boot", field="biology", texts=[("statistic", "Mean 4.00 (N = 8).")])
            assigned = local.post("/api/assignments", headers=auth("empty-boot"), json={})
            assert assigned.status_code == 200, assigned.text
            _assert_no_api_secrets(assigned.text)
    assert bank == []
    assert hidden == []
    text = caplog.text
    assert "calibration bank empty" in text
    assert "no hidden items are planted" in text
    _assert_no_cli_secrets(text)
    source = Path(__file__).resolve().parents[1] / "publicpapers" / "calibration.py"
    module = source.read_text(encoding="utf-8")
    assert "calibration_specs" in module
    assert '"mean": "5.20"' not in module


def test_empty_bank_keeps_already_planted_items(client, monkeypatch, caplog):
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "calibration_bank_path", "")
    session = client.app.state.Session()
    try:
        planted = list(
            session.scalars(select(Item).where(Item.is_hidden_test.is_(True), Item.retired_at.is_(None)))
        )
        for row in session.scalars(select(CalibrationBankItem)):
            session.delete(row)
        session.commit()
        with caplog.at_level(logging.WARNING, logger="publicpapers"):
            ensure_hidden_tests(session, client.app.state.storage, settings)
            session.commit()
        live = list(
            session.scalars(select(Item).where(Item.is_hidden_test.is_(True), Item.retired_at.is_(None)))
        )
    finally:
        session.close()
    assert planted
    assert {item.id for item in live} == {item.id for item in planted}
    assert "keeping already planted hidden items" in caplog.text
    _assert_no_cli_secrets(caplog.text)
