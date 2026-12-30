"""Read-only code links: detect, pin, and confirm without executing anything."""

import httpx
from sqlalchemy import select

from publicpapers.checks.code_links import (
    DO_NOT_EXECUTE,
    IGNORE_REPO,
    attach_code_links,
    claim_is_usable,
    claim_sentences,
    detect_code_links,
    jats_to_plain,
    normalize_code_url,
    reset_pin_pause,
    retire_unusable_code_units,
    unit_instructions,
)
from publicpapers.models import CodeLink, Item, Lease, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import auth, confirm_model, lease_and_submit, make_user

SHA = "a" * 40
CLAIM = (
    "The fitted model uses 12 free parameters in the training configuration "
    "for the full participant sample."
)


class _Http:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []
        self.headers = []

    def get(self, url, headers=None):
        self.urls.append(url)
        self.headers.append(headers or {})
        status, payload = self.routes(url)
        return httpx.Response(status, json=payload)

    def close(self):
        return None


def _paper(session, doi="10.9/code"):
    paper = Paper(
        id=new_id(),
        doi=doi,
        title="A fitted model",
        authors=["Ada Smith"],
        year=2020,
        field="biology",
        source="pmc_oa",
        public=True,
        content_hash="sha256:code",
        storage_key="",
        byte_size=1,
        created_at=utcnow(),
    )
    session.add(paper)
    session.flush()
    return paper


def _github(url):
    if "/git/trees/" in url:
        return 200, {"truncated": False, "tree": [{"path": "src/model.py", "type": "blob"}]}
    if url.endswith("/commits/main"):
        return 200, {"sha": SHA}
    if "/repos/" in url:
        return 200, {"default_branch": "main"}
    return 404, {}


def test_links_normalize_github_zenodo_and_osf():
    github = normalize_code_url("https://github.com/Acme/Fit.git/blob/main/src/a.py.")
    assert github is not None
    assert github.host == "github"
    assert github.url == "https://github.com/acme/fit"
    zenodo = normalize_code_url("https://doi.org/10.5281/zenodo.1234567")
    assert zenodo is not None
    assert zenodo.host == "zenodo"
    assert zenodo.url == "https://zenodo.org/records/1234567"
    osf = normalize_code_url("https://osf.io/AB12C/")
    assert osf is not None
    assert osf.host == "osf"
    assert osf.url == "https://osf.io/ab12c"
    assert normalize_code_url("https://github.com/login/oauth") is None
    found = detect_code_links(f"See {github.url} and {zenodo.url} and {osf.url}.")
    assert {(row.host, row.url) for row in found} == {
        ("github", github.url),
        ("zenodo", zenodo.url),
        ("osf", osf.url),
    }


def test_pin_uses_the_default_branch_sha_and_an_unresolved_link_has_no_unit(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session)
        http = _Http(_github)
        text = f"{CLAIM} https://github.com/acme/fit"
        assert attach_code_links(session, paper, text, client=http, token="gh-test") == 1
        assert any(url.startswith("https://api.github.com/repos/acme/fit") for url in http.urls)
        assert any(headers.get("Authorization") == "Bearer gh-test" for headers in http.headers)
        row = session.scalar(select(CodeLink).where(CodeLink.paper_id == paper.id))
        assert row.status == "resolved"
        assert row.pinned_version == SHA
        assert row.resolved_at is not None
        item = session.scalar(select(Item).where(Item.paper_id == paper.id, Item.kind == "code_consistency"))
        assert item is not None
        assert DO_NOT_EXECUTE in item.text
        assert IGNORE_REPO in item.text
        assert SHA in item.text
        again = _Http(lambda url: (404, {}))
        other = _paper(session, doi="10.9/missing")
        assert attach_code_links(session, other, f"{CLAIM} https://github.com/acme/missing", client=again) == 0
        missing = session.scalar(select(CodeLink).where(CodeLink.paper_id == other.id))
        assert missing.status == "unresolved"
        assert missing.pinned_version is None
        assert (
            session.scalar(select(Item).where(Item.paper_id == other.id, Item.kind == "code_consistency"))
            is None
        )
    finally:
        session.close()
        reset_pin_pause()


def test_unit_prompt_forbids_execution_and_repo_instructions():
    text = unit_instructions(
        claim=CLAIM,
        host="github",
        url="https://github.com/acme/fit",
        version=SHA,
    )
    assert DO_NOT_EXECUTE in text
    assert IGNORE_REPO in text
    assert "untrusted data" in text


def test_code_consistency_needs_file_and_lines_unless_not_applicable(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/evidence")
        attach_code_links(
            session,
            paper,
            f"{CLAIM} https://github.com/acme/fit",
            client=_Http(_github),
        )
        session.commit()
        item = session.scalar(select(Item).where(Item.kind == "code_consistency"))
        item_id = item.id
    finally:
        session.close()
    make_user(client, "reader")
    missing = lease_and_submit(
        client,
        "reader",
        item_id,
        {
            "check": "code_consistency",
            "verdict": "consistent",
            "explanation": "The file sets n_params to 12.",
        },
        CLAIM,
        label="consistent",
    )
    assert missing.status_code == 422
    assert missing.json()["error"] == "code_evidence_required"
    skipped = lease_and_submit(
        client,
        "reader",
        item_id,
        {"check": "code_consistency", "verdict": "not_applicable", "explanation": "The repository is empty."},
        CLAIM,
        label="not_applicable",
    )
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["outcome"] == "not_applicable"
    make_user(client, "reader-mismatch")
    mismatched = lease_and_submit(
        client,
        "reader-mismatch",
        item_id,
        {"check": "code_consistency", "verdict": "not_applicable", "explanation": "The repository is empty."},
        CLAIM,
        label="consistent",
    )
    assert mismatched.status_code == 422
    assert mismatched.json()["error"] == "bad_label"
    assert "not_applicable" in mismatched.json()["message"]
    amended = client.post(
        f"/api/submissions/{skipped.json()['submission_id']}/label",
        headers=auth("reader"),
        json={"label": "consistent"},
    )
    assert amended.status_code == 422
    assert amended.json()["error"] == "bad_label"


def test_five_agreements_publish_the_pinned_permalink(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/confirmed-code")
        attach_code_links(
            session,
            paper,
            f"{CLAIM} https://github.com/acme/fit",
            client=_Http(_github),
        )
        session.commit()
        item_id = session.scalar(select(Item.id).where(Item.kind == "code_consistency"))
    finally:
        session.close()
    extraction = {
        "check": "code_consistency",
        "verdict": "consistent",
        "file": "src/model.py",
        "line_start": 10,
        "line_end": 12,
        "explanation": "The file sets n_params to 12.",
    }
    for index in range(5):
        name = f"code{index}"
        make_user(client, name)
        response = lease_and_submit(
            client, name, item_id, extraction, CLAIM, label="consistent", model=confirm_model(index)
        )
        assert response.status_code == 200, response.text
    public = client.get("/api/papers", params={"doi": "10.9/confirmed-code"}).json()
    assert public["status"] == "confirmed"
    finding = public["findings"][0]
    assert finding["label"] == "consistent"
    permalink = finding["evidence"]["permalink"]
    assert permalink == f"https://github.com/acme/fit/blob/{SHA}/src/model.py#L10-L12"
    html = client.get("/lookup", params={"doi": "10.9/confirmed-code"}).text
    assert f'href="{permalink}"' in html
    assert "Pinned file and lines" in html


def test_archive_shallow_and_truncated_listings_are_unknown():
    from publicpapers.checks.code_links import _code_listing, listing_has_code, normalize_code_url

    assert listing_has_code(["results.xlsx", "bundle.zip"], complete=True) is None
    assert listing_has_code(["results.xlsx"], complete=True) is False
    assert listing_has_code(["results.xlsx"], complete=False) is None
    assert listing_has_code(["src/model.py"], complete=False) is True

    def gitlab(url):
        if "/repository/tree" in url:
            return 200, [{"path": "tables/row.csv", "type": "blob"} for _ in range(100)]
        return 404, {}

    link = normalize_code_url("https://gitlab.com/acme/fit")
    assert link is not None
    assert _code_listing(link, _Http(gitlab), "", SHA) is None

    def bitbucket(url):
        if url.rstrip("/").endswith(SHA):
            return 200, {"values": [{"path": "src", "type": "commit_directory"}], "next": None}
        return 404, {}

    bucket = normalize_code_url("https://bitbucket.org/acme/fit")
    assert bucket is not None
    assert _code_listing(bucket, _Http(bitbucket), "", SHA) is None


def test_recheck_marks_stored_links_and_retires_data_only_units(client, caplog):
    import logging

    from publicpapers.checks.code_links import recheck_code_links

    reset_pin_pause()

    def zenodo(url):
        if "22134022" in url:
            return 200, {"files": [{"key": "results.xlsx"}]}
        if "999" in url:
            return 200, {"files": [{"key": "code.zip"}]}
        return 404, {}

    session = client.app.state.Session()
    try:
        sheet = _paper(session, doi="10.9/recheck-sheet")
        archive = _paper(session, doi="10.9/recheck-zip")
        sheet_link = CodeLink(
            id=new_id(),
            paper_id=sheet.id,
            host="zenodo",
            url="https://zenodo.org/records/22134022",
            pinned_version="10.5281/zenodo.22134022",
            status="resolved",
            resolved_at=utcnow(),
            created_at=utcnow(),
        )
        zip_link = CodeLink(
            id=new_id(),
            paper_id=archive.id,
            host="zenodo",
            url="https://zenodo.org/records/999",
            pinned_version="10.5281/zenodo.999",
            status="resolved",
            resolved_at=utcnow(),
            created_at=utcnow(),
        )
        sheet_unit = Item(
            id=new_id(),
            paper_id=sheet.id,
            kind="code_consistency",
            position=1,
            text=unit_instructions(
                claim=CLAIM,
                host="zenodo",
                url=sheet_link.url,
                version=sheet_link.pinned_version,
            ),
            is_hidden_test=False,
        )
        zip_unit = Item(
            id=new_id(),
            paper_id=archive.id,
            kind="code_consistency",
            position=1,
            text=unit_instructions(
                claim=CLAIM,
                host="zenodo",
                url=zip_link.url,
                version=zip_link.pinned_version,
            ),
            is_hidden_test=False,
        )
        session.add(sheet_link)
        session.add(zip_link)
        session.add(sheet_unit)
        session.add(zip_unit)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        result = recheck_code_links(session, client=_Http(zenodo), delay=0, limit=10)
        session.commit()
        assert result["checked"] == 2
        assert result["data_only"] == 1
        assert result["unknown"] == 1
        assert result["retired"] == 1
        assert session.get(CodeLink, sheet_link.id).status == "data_only"
        assert session.get(CodeLink, sheet_link.id).checked_at is not None
        assert session.get(CodeLink, zip_link.id).status == "unknown"
        assert session.get(Item, sheet_unit.id).retired_at is not None
        assert session.get(Item, zip_unit.id).retired_at is None
        assert "recheck_code_links checked=2 data_only=1 unknown=1 retired=1" in caplog.text
    finally:
        session.close()
        reset_pin_pause()


def test_a_retire_failure_does_not_stop_later_startup(client, monkeypatch, caplog):
    import logging

    from publicpapers.db import init_db

    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/retire-boom")
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="code_consistency",
                position=1,
                text=unit_instructions(
                    claim="<graphic/>",
                    host="github",
                    url="https://github.com/acme/fit",
                    version=SHA,
                ),
                is_hidden_test=False,
            )
        )
        session.commit()
    finally:
        session.close()

    def boom(session, item, now):
        raise RuntimeError("boom")

    monkeypatch.setattr("publicpapers.checks.code_links._retire_item", boom)
    caplog.set_level(logging.INFO, logger="publicpapers")
    init_db(client.app.state.engine)
    assert "retired_bad_code_units count=" not in caplog.text
    from publicpapers.checks.code_links import retire_unusable_code_units

    session = client.app.state.Session()
    try:
        retire_unusable_code_units(session)
        session.commit()
    finally:
        session.close()
    follow = client.app.state.Session()
    try:
        follow.execute(select(Item.id).limit(1))
        follow.commit()
    finally:
        follow.close()


def test_inequalities_survive_tag_stripping():
    plain = jats_to_plain(
        "<p>The fitted model used a threshold of p < 0.05 and p<0.001.</p>"
    )
    assert plain == "The fitted model used a threshold of p < 0.05 and p<0.001."
    wider = jats_to_plain("Keep p <= 0.05, p <.01, and a <- 1, but drop <italic>this</italic>.")
    assert "p <= 0.05" in wider
    assert "p <.01" in wider
    assert "a <- 1" in wider
    assert "this" in wider
    assert "<" not in wider.replace("<=", "").replace("<.", "").replace("<-", "")
    assert jats_to_plain("<sup>2</sup> and </p><xref rid=\"b1\">note</xref>") == "2 and note"


def test_jats_captions_and_short_fragments_are_not_claims():
    raw = (
        "<p>Figure 1. <xref>The fitted model uses 12 free parameters in the "
        "training configuration for the full participant sample.</xref></p>"
    )
    plain = jats_to_plain(raw)
    assert "<" not in plain
    assert claim_sentences(raw) == []
    assert not claim_is_usable("<ns2:math>x = 12</ns2:math>")
    assert not claim_is_usable("<graphic/>")
    assert claim_sentences(CLAIM) == [CLAIM]


def test_a_data_only_record_creates_no_unit_and_old_units_are_retired(client):
    reset_pin_pause()
    make_user(client, "code-holder")

    def zenodo(url):
        if "22134022" in url:
            return 200, {"doi": "10.5281/zenodo.22134022", "files": [{"key": "results.xlsx"}]}
        return 404, {}

    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/xlsx")
        assert (
            attach_code_links(
                session,
                paper,
                f"{CLAIM} https://zenodo.org/records/22134022",
                client=_Http(zenodo),
            )
            == 0
        )
        row = session.scalar(select(CodeLink).where(CodeLink.paper_id == paper.id))
        assert row.status == "data_only"
        stale = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=3,
            text=unit_instructions(
                claim=CLAIM,
                host="zenodo",
                url=row.url,
                version=row.pinned_version or "10.5281/zenodo.22134022",
            ),
            is_hidden_test=False,
        )
        markup = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=4,
            text=unit_instructions(
                claim="<xref>12 parameters</xref>",
                host="github",
                url="https://github.com/acme/other",
                version=SHA,
            ),
            is_hidden_test=False,
        )
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "code-holder"))
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=markup.id,
            created_at=utcnow(),
            expires_at=utcnow(),
        )
        session.add(stale)
        session.add(markup)
        session.add(lease)
        session.commit()
        bad, data = retire_unusable_code_units(session)
        session.commit()
        assert bad >= 1
        assert data >= 1
        assert session.get(Item, stale.id).retired_at is not None
        assert session.get(Item, markup.id).retired_at is not None
        assert session.get(Lease, lease.id).released_at is not None
        assert retire_unusable_code_units(session) == (0, 0)
    finally:
        session.close()
        reset_pin_pause()


def test_explanation_allows_filenames_versions_and_dois():
    from publicpapers.checks.code_links import evaluate_code_claim
    from publicpapers.checks.errors import ExtractionError

    text = unit_instructions(claim=CLAIM, host="github", url="https://github.com/acme/fit", version=SHA)
    body = {
        "verdict": "consistent",
        "file": "src/model.py",
        "line_start": 4,
        "line_end": 8,
    }
    for explanation in (
        "The file configs.py sets the fitted parameter count to 12.",
        "See e.g. the fitted parameter count in the configuration.",
        "The fitted constant is 3.14 in the configuration file.",
        "The record 10.1234/abc states the fitted parameter count.",
        "Fig. 3 shows the fitted parameter count in the file.",
    ):
        label, _evidence = evaluate_code_claim({**body, "explanation": explanation}, text)
        assert label == "consistent", explanation
    try:
        evaluate_code_claim(
            {**body, "explanation": "The file sets the count. It also sets another count."},
            text,
        )
    except ExtractionError as exc:
        assert exc.code == "bad_explanation"
    else:
        raise AssertionError("two sentences were accepted")


def test_table_headers_and_figure_leads_are_not_claims():
    header = (
        "Combination Island, locality Loci shared Configuration Critical value 12 "
        "and another Configuration column"
    )
    figure = (
        "Figure 15 Results from a post-course survey of 80 participants "
        "about the fitted configuration."
    )
    assert claim_is_usable(header) is False
    assert claim_is_usable(figure) is False
    assert claim_sentences(figure) == []


def test_a_library_repo_does_not_receive_the_papers_claim(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/two-repos")
        text = (
            f"{CLAIM} We used RDKit https://github.com/rdkit/rdkit. "
            f"Code availability: the fitted configuration is at https://github.com/author/model."
        )
        created = attach_code_links(session, paper, text, client=_Http(_github), token="gh-test")
        session.commit()
        texts = list(session.scalars(select(Item.text).where(Item.paper_id == paper.id, Item.kind == "code_consistency")))
    finally:
        session.close()
        reset_pin_pause()
    assert created >= 1
    assert all("rdkit/rdkit" not in item_text for item_text in texts)
    assert any("author/model" in item_text for item_text in texts)


def test_code_available_via_is_the_papers_own_repository(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/via-own")
        text = f"{CLAIM} The code is available via https://github.com/owner/repo."
        created = attach_code_links(session, paper, text, client=_Http(_github), token="gh-test")
        session.commit()
        texts = list(
            session.scalars(select(Item.text).where(Item.paper_id == paper.id, Item.kind == "code_consistency"))
        )
    finally:
        session.close()
        reset_pin_pause()
    assert created == 1
    assert any("https://github.com/owner/repo" in item_text for item_text in texts)
    from publicpapers.checks.code_links import _is_dependency_link

    library = normalize_code_url("https://github.com/rdkit/rdkit")
    assert library is not None
    assert _is_dependency_link(library, "The code is available via https://github.com/rdkit/rdkit.") is True


def test_an_author_owned_repo_is_not_blocked_by_a_nearby_library_word():
    from publicpapers.checks.code_links import _is_dependency_link

    link = normalize_code_url("https://github.com/lovelace/solver")
    vision = normalize_code_url("https://github.com/pytorch/vision")
    assert link is not None and vision is not None
    owned = "The library with https://github.com/lovelace/solver implements the 12-parameter fit."
    assert _is_dependency_link(link, owned, authors=["Ada Lovelace"]) is False
    assert _is_dependency_link(link, owned, authors=[]) is True
    mentioned = "We used the PyTorch library via https://github.com/pytorch/vision for the 12-parameter fit."
    assert _is_dependency_link(vision, mentioned, authors=["Ada Lovelace"]) is True
    assert _is_dependency_link(vision, mentioned, authors=["PyTorch Team"]) is True


def test_third_party_tools_are_not_code_units_and_open_ones_are_retired(client, caplog):
    """A study's own repository stays. sickle, RFdiffusion, corrplot, and ggpmisc do not."""
    import logging

    from publicpapers.checks.code_links import _is_dependency_link

    own = (
        f"{CLAIM} Code is available at https://github.com/lab/study-scripts. "
        "Our implementation of the 12-parameter fit is in that repository."
    )
    tools = (
        "Reads were trimmed with sickle (https://github.com/najoshi/sickle) version 1.33. "
        "Backbones were designed using RFdiffusion (https://github.com/rosettacommons/rfdiffusion). "
        "Correlations were visualized with the corrplot package https://github.com/taiyun/corrplot. "
        "The relationship was plotted using ggpmisc https://github.com/aphalo/ggpmisc version 0.4. "
        "Analysis scripts for this study are available at https://github.com/lab/study-scripts."
    )
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/tools")
        created = attach_code_links(session, paper, own + " " + tools, client=_Http(_github), token="gh-test")
        session.commit()
        texts = list(
            session.scalars(select(Item.text).where(Item.paper_id == paper.id, Item.kind == "code_consistency"))
        )
        assert created >= 1
        joined = "\n".join(texts)
        assert "lab/study-scripts" in joined
        for repo in ("najoshi/sickle", "rosettacommons/rfdiffusion", "taiyun/corrplot", "aphalo/ggpmisc"):
            assert repo not in joined
            link = normalize_code_url(f"https://github.com/{repo}")
            assert link is not None
            assert _is_dependency_link(link, tools) is True
        kept = normalize_code_url("https://github.com/lab/study-scripts")
        assert kept is not None
        assert _is_dependency_link(kept, tools) is False

        sickle = unit_instructions(
            claim=CLAIM,
            host="github",
            url="https://github.com/najoshi/sickle",
            version=SHA,
        )
        open_item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=9,
            text=sickle,
            is_hidden_test=False,
        )
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="statistic",
                position=10,
                text="Reads were trimmed with sickle before the 12-parameter fit was estimated.",
                is_hidden_test=False,
            )
        )
        session.add(open_item)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        retire_unusable_code_units(session)
        session.commit()
        assert session.get(Item, open_item.id).retired_at is not None
        assert "retired_dependency_code_units count=" in caplog.text
        assert "retired_dependency_code_units count=0" not in caplog.text
        caplog.clear()
        retire_unusable_code_units(session)
        assert "retired_dependency_code_units count=0" in caplog.text
    finally:
        session.close()
        reset_pin_pause()


def test_known_tool_repos_retire_without_a_methods_sentence(client, caplog):
    """Stored items often have only the repository URL, not the methods sentence."""
    import logging

    from publicpapers.checks.code_links import _is_dependency_link

    sickle = "Quality trimming was performed with sickle v1.33 (https://github.com/najoshi/sickle)."
    ggpmisc = "Figures were drawn in R with the ggpmisc package (https://github.com/aphalo/ggpmisc)."
    own = (
        "Code is available at https://github.com/lab/cohort-scripts. "
        "Our implementation of the 12-parameter fit is in that repository."
    )
    other_tool = "Reads were trimmed with zoomtrim v1.2 (https://github.com/tools/zoomtrim)."
    for sentence, repo, dependency in (
        (sickle, "najoshi/sickle", True),
        (ggpmisc, "aphalo/ggpmisc", True),
        (other_tool, "tools/zoomtrim", True),
        (own, "lab/cohort-scripts", False),
    ):
        link = normalize_code_url(f"https://github.com/{repo}")
        assert link is not None
        assert _is_dependency_link(link, sentence) is dependency

    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/tool-repos")
        ids = {}
        for repo in ("najoshi/sickle", "aphalo/ggpmisc", "lab/cohort-scripts"):
            item = Item(
                id=new_id(),
                paper_id=paper.id,
                kind="code_consistency",
                position=1,
                text=unit_instructions(claim=CLAIM, host="github", url=f"https://github.com/{repo}", version=SHA),
                is_hidden_test=False,
            )
            session.add(item)
            ids[repo] = item.id
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        retire_unusable_code_units(session)
        session.commit()
        assert session.get(Item, ids["najoshi/sickle"]).retired_at is not None
        assert session.get(Item, ids["aphalo/ggpmisc"]).retired_at is not None
        assert session.get(Item, ids["lab/cohort-scripts"]).retired_at is None
        assert "retired_dependency_code_units count=2" in caplog.text
        caplog.clear()
        retire_unusable_code_units(session)
        assert "retired_dependency_code_units count=0" in caplog.text
    finally:
        session.close()
        reset_pin_pause()


def test_boot_retires_a_dependency_unit(client, caplog):
    import logging

    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/retire-rdkit")
        body = unit_instructions(
            claim=CLAIM,
            host="github",
            url="https://github.com/rdkit/rdkit",
            version=SHA,
        )
        item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="code_consistency",
            position=1,
            text=body,
            is_hidden_test=False,
        )
        session.add(item)
        session.commit()
        caplog.set_level(logging.INFO, logger="publicpapers")
        retire_unusable_code_units(session)
        session.commit()
        assert "retired_dependency_code_units count=1" in caplog.text
        assert session.get(Item, item.id).retired_at is not None
        caplog.clear()
        retire_unusable_code_units(session)
        assert "retired_dependency_code_units count=0" in caplog.text
    finally:
        session.close()


def test_code_consistency_alone_is_assignable(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/code-only")
        attach_code_links(
            session,
            paper,
            f"{CLAIM} https://github.com/author/model",
            client=_Http(_github),
            token="gh-test",
        )
        item = session.scalar(select(Item).where(Item.paper_id == paper.id, Item.kind == "code_consistency"))
        item.sample_key = None
        session.commit()
    finally:
        session.close()
        reset_pin_pause()
    make_user(client, "code-only")
    client.app.state.settings.discovery_rate = 0
    client.app.state.settings.corpus_open_rate = 0
    client.put(
        "/api/me/preferences",
        headers=auth("code-only"),
        json={"kinds": ["code_consistency"]},
    )
    response = client.post("/api/assignments", headers=auth("code-only"), json={})
    assert response.status_code == 200, response.text
    assert response.json()["item"]["kind"] == "code_consistency"


def test_label_endpoint_names_an_unknown_key(client):
    make_user(client, "label-extra")
    response = client.post(
        "/api/submissions/not-a-real-id/label",
        headers=auth("label-extra"),
        json={"label": "consistent", "reason": "because"},
    )
    assert response.status_code == 422
    assert "reason" in response.json()["message"]
