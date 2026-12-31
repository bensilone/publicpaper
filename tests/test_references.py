from publicpapers.checks.references import (
    ResolvedWork,
    reference_result,
    work_from_crossref,
    work_from_openalex,
)
from publicpapers.labels import (
    CONSISTENT,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
)


def _work(**kwargs):
    base = dict(
        found=True,
        doi="10.5555/sleep",
        title="Sleep and serotonin in healthy adults",
        authors=["Jane Doe", "Alan Roe"],
        year=2014,
        retracted=False,
        source="crossref",
    )
    base.update(kwargs)
    return ResolvedWork(**base)


def _extraction(**kwargs):
    base = dict(
        title="Sleep and serotonin in healthy adults",
        authors=["Jane Doe", "Alan Roe"],
        year=2014,
        doi="10.5555/sleep",
    )
    base.update(kwargs)
    return base


def test_exact_record_matches():
    label, evidence = reference_result(_extraction(), _work())
    assert label == CONSISTENT
    assert evidence["title_matches"] is True
    assert evidence["year_matches"] is True
    assert evidence["authors_match"] is True


def test_year_and_title_mismatches():
    # A one-year gap is print versus online, or Crossref versus PubMed.
    label, evidence = reference_result(_extraction(year=2015), _work())
    assert label == CONSISTENT
    assert evidence["year_matches"] is True
    label, _ = reference_result(_extraction(year=2017), _work())
    assert label == REFERENCE_METADATA_MISMATCH
    # Without a DOI, a different title is still a mismatch. A resolved DOI
    # whose authors and year match does not flag on the title alone.
    label, _ = reference_result(
        _extraction(title="A theory of glacial motion", doi=None),
        _work(),
    )
    assert label == REFERENCE_METADATA_MISMATCH


def test_unresolved_and_retracted():
    label, _ = reference_result(_extraction(), ResolvedWork(found=False))
    assert label == REFERENCE_UNRESOLVED
    label, evidence = reference_result(_extraction(), _work(retracted=True))
    assert label == RETRACTED_CITATION
    assert evidence["retracted"] is True


def test_author_forms_normalize_to_surname_plus_initial():
    from publicpapers.checks.references import canonical_author
    from publicpapers.fingerprint import fingerprint

    forms = ["Cavender-Bares J", "J. Cavender-Bares", "Jeannine Cavender-Bares"]
    assert {canonical_author(name) for name in forms} == {"cavender-bares j"}
    label, evidence = reference_result(
        _extraction(authors=["Cavender-Bares J"]),
        _work(authors=["Jeannine Cavender-Bares"]),
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    label, _ = reference_result(
        _extraction(authors=["J. Cavender-Bares"]),
        _work(authors=["Cavender-Bares, Jeannine"]),
    )
    assert label == CONSISTENT
    digests = [
        fingerprint(
            {
                "check": "reference",
                "title": "Sleep and serotonin in healthy adults",
                "authors": [name],
                "year": 2014,
                "doi": "10.5555/sleep",
            },
            "reference",
        )
        for name in forms
    ]
    assert len(set(digests)) == 1


def test_surname_first_without_a_comma_matches_either_order():
    """Majer Olivia is the same author as Olivia Majer. Title, DOI, and year already matched."""
    from publicpapers.checks.references import authors_match

    record = ["Olivia Majer", "John Smith", "Ada Lovelace", "Alan Roe", "Grace Hopper"]
    surname_first = ["Majer Olivia", "Smith John", "Lovelace Ada", "Roe Alan", "Hopper Grace"]
    label, evidence = reference_result(
        _extraction(
            title="Sleep and serotonin in healthy adults",
            authors=surname_first,
            year=2019,
            doi="10.5555/majer",
        ),
        _work(authors=record, year=2019, doi="10.5555/majer"),
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert evidence["authors_jaccard"] == 1.0
    assert evidence["title_matches"] is True
    assert evidence["year_matches"] is True
    for printed in ("Majer, Olivia", "Majer O.", "O. Majer", "Olivia Majer", "Majer Olivia"):
        ok, score, matched, printed_count = authors_match([printed], ["Olivia Majer"], et_al=False)
        assert ok is True, printed
        assert score == 1.0
        assert (matched, printed_count) == (1, 1)
    ok, score, matched, printed_count = authors_match(["Ann Lee"], ["Lee Wong"], et_al=False)
    assert ok is False
    assert score == 0.0
    assert (matched, printed_count) == (0, 1)
    ok, _score, _matched, _printed = authors_match(
        ["Johannes van der Waals"], ["van der Waals, Johannes"], et_al=False
    )
    assert ok is True


def test_accented_surnames_fold_before_comparison():
    from publicpapers.checks.references import canonical_author, fold_text
    from publicpapers.grounding import assert_grounded

    quote = "Pagani, Lévesque-Seck, Fitzpatrick 2016"
    assert canonical_author("Lévesque-Seck F.") == "levesque-seck f"
    assert canonical_author("Levesque-Seck F.") == "levesque-seck f"
    assert canonical_author("Lévesque–Seck F.") == "levesque-seck f"
    assert fold_text("Lévesque-Seck") in fold_text(quote)
    for authors in (["Lévesque-Seck F."], ["Levesque-Seck F."]):
        assert_grounded(
            {
                "check": "reference",
                "title": "Pagani",
                "authors": authors,
                "year": 2016,
            },
            quote,
            quote,
            "reference",
        )
    assert canonical_author("O’Brien F.") == "o'brien f"
    assert canonical_author("Johannes van der Waals") == "van der waals j"
    assert canonical_author("Иванов И.") == "иванов и"
    assert_grounded(
        {
            "check": "reference",
            "title": "Particles",
            "authors": ["O'Brien F.", "Иванов И."],
            "year": 2010,
        },
        "O’Brien F. and Иванов И. Particles. 2010.",
        "O’Brien F. and Иванов И. Particles. 2010.",
        "reference",
    )


def test_translated_title_is_not_a_mismatch_when_doi_authors_and_year_match():
    printed = "Effect of kickboxing training on quality of life"
    record = "Sakatlık yaşamış kadın sporcularda kickboks antrenmanlarının yaşam kalitesi"
    label, evidence = reference_result(
        _extraction(
            title=printed,
            authors=["Oktay Şahin"],
            year=2026,
            doi="10.70736/jrolss.2304",
        ),
        _work(
            title=record,
            authors=["Oktay Şahin"],
            year=2026,
            doi="10.70736/jrolss.2304",
            alternate_titles=[],
        ),
    )
    assert label == CONSISTENT
    assert evidence["translated_title"] is True
    mismatch, _ = reference_result(
        _extraction(
            title=printed,
            authors=["Oktay Şahin"],
            year=2016,
            doi="10.70736/jrolss.2304",
        ),
        _work(
            title=record,
            authors=["Oktay Şahin"],
            year=2026,
            doi="10.70736/jrolss.2304",
        ),
    )
    assert mismatch == REFERENCE_METADATA_MISMATCH
    label, evidence = reference_result(
        _extraction(title="Sleep and serotonin in healthy adults"),
        _work(
            title="Uyku ve serotonin",
            alternate_titles=["Sleep and serotonin in healthy adults"],
        ),
    )
    assert label == CONSISTENT
    assert evidence["title_matches"] is True
    assert evidence["translated_title"] is False
    authors_fail, _ = reference_result(
        _extraction(
            title="A completely different english title",
            authors=["Mina Cho"],
            doi="10.5555/sleep",
        ),
        _work(doi="10.5555/sleep"),
    )
    assert authors_fail == REFERENCE_METADATA_MISMATCH


def test_crossref_and_openalex_keep_alternate_titles():
    crossref = work_from_crossref(
        {
            "DOI": "10.1/translated",
            "title": ["Turkish title"],
            "original-title": ["English title of the paper"],
            "subtitle": ["a longer english subtitle for the same paper"],
            "short-title": ["Short"],
            "author": [{"given": "Ada", "family": "Lovelace"}],
            "issued": {"date-parts": [[2011]]},
        }
    )
    assert crossref.title == "Turkish title"
    assert crossref.alternate_titles == [
        "English title of the paper",
        "a longer english subtitle for the same paper",
        "Short",
    ]
    openalex = work_from_openalex(
        {
            "doi": "https://doi.org/10.1/translated",
            "title": "Turkish title",
            "alternate_titles": ["English title of the paper"],
            "publication_year": 2011,
            "authorships": [],
        }
    )
    assert openalex.alternate_titles == ["English title of the paper"]


def test_printed_year_is_the_cited_work_year():
    label, evidence = reference_result(_extraction(year=2006), _work(year=2006))
    assert label == CONSISTENT
    assert evidence["printed_year"] == 2006
    assert evidence["cited_work_year"] == 2006
    # A later citing paper does not enter this function. Sending that year
    # instead of the year printed in the reference is a mismatch.
    label, evidence = reference_result(_extraction(year=2019), _work(year=2006))
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["cited_work_year"] == 2006
    assert evidence["printed_year"] == 2019


def test_et_al_accepts_a_prefix_of_the_author_list():
    label, _ = reference_result(
        _extraction(authors=["Doe J", "et al."]),
        _work(authors=["Jane Doe", "Alan Roe", "Mina Cho"]),
    )
    assert label == CONSISTENT


def test_subtitle_still_matches():
    label, _ = reference_result(
        _extraction(title="Sleep and serotonin in healthy adults: a review"),
        _work(),
    )
    assert label == CONSISTENT


def test_crossref_and_openalex_parsers_share_the_retraction_list():
    message = {
        "DOI": "10.1000/ABC",
        "title": ["A retracted report"],
        "author": [{"given": "Ada", "family": "Lovelace"}],
        "issued": {"date-parts": [[2011]]},
        "update-to": [{"type": "retraction", "DOI": "10.1000/notice"}],
    }
    work = work_from_crossref(message)
    assert work.retracted is True
    assert work.year == 2011
    assert work.authors == ["Lovelace, Ada"]

    openalex = work_from_openalex(
        {
            "doi": "https://doi.org/10.1000/abc",
            "title": "A retracted report",
            "publication_year": 2011,
            "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
            "is_retracted": False,
        },
        retraction_dois={"10.1000/abc"},
    )
    assert openalex.retracted is True
    assert openalex.authors == ["Ada Lovelace"]


_HINOJOSA = {
    "DOI": "10.1111/mec.15682",
    "title": ["Rapid colour shift by reproductive character displacement in Cupido butterflies"],
    "author": [
        {"given": "Joan C.", "family": "Hinojosa"},
        {"given": "Darina", "family": "Koubínová"},
        {"given": "Vlad", "family": "Dincă"},
        {"given": "Juan", "family": "Hernández\u2010Roldán"},
        {"given": "Miguel L.", "family": "Munguira"},
        {"given": "Enrique", "family": "García\u2010Barros"},
        {"given": "Marta", "family": "Vila"},
        {"given": "Nadir", "family": "Alvarez"},
        {"given": "Marko", "family": "Mutanen"},
        {"given": "Roger", "family": "Vila"},
    ],
    "issued": {"date-parts": [[2020, 11, 6]]},
}


def test_hinojosa_et_al_matches_the_crossref_authors():
    """DOI 10.1111/mec.15682. The citation prints three names and et al."""
    from publicpapers.checks.references import authors_match, canonical_author

    work = work_from_crossref(_HINOJOSA)
    assert work.authors[0] == "Hinojosa, Joan C."
    assert work.authors[1] == "Koubínová, Darina"
    assert work.authors[2] == "Dincă, Vlad"
    printed = ["Hinojosa, J. C.", "Koubínová D.", "Dincă V."]
    quote = "Hinojosa, J. C., Koubínová D., Dincă V., et al. 2020"
    label, evidence = reference_result(
        _extraction(
            title=work.title,
            authors=printed,
            year=2020,
            doi="10.1111/mec.15682",
        ),
        work,
        quote=quote,
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert evidence["authors_printed_matched"] == "3/3"
    assert evidence["authors_jaccard"] == 1.0
    plain = ["Hinojosa, J. C.", "Koubinova D.", "Dinca V."]
    ok, score, matched, count = authors_match(plain, work.authors, et_al=True)
    assert (ok, score, matched, count) == (True, 1.0, 3, 3)
    # The same three leading names, even with no et al. marker, are a shortened list.
    label, evidence = reference_result(
        _extraction(title=work.title, authors=printed, year=2020, doi="10.1111/mec.15682"),
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert evidence["authors_printed_matched"] == "3/3"
    # A name that is not on the record still fails, even with et al.
    label, evidence = reference_result(
        _extraction(
            title=work.title,
            authors=["Hinojosa, J. C.", "Koubínová D.", "Smith, Z.", "et al."],
            year=2020,
            doi="10.1111/mec.15682",
        ),
        work,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_match"] is False
    assert evidence["authors_printed_matched"] == "2/3"
    assert canonical_author("Hernández\u2010Roldán, J.") == canonical_author("Juan Hernandez-Roldan")
    assert canonical_author("García\u2010Barros, E.") == "garcia-barros e"
    assert canonical_author("Østergaard, A.") == canonical_author("Ostergaard A.")
    assert canonical_author("Straße, K.") == canonical_author("Strasse K.")
    assert canonical_author("Maria da Silva") == canonical_author("da Silva, Maria")
    for phrase in ("and others", "y col."):
        assert citation_phrase_matches(work, phrase)


def citation_phrase_matches(work, phrase: str):
    from publicpapers.checks.references import authors_match

    ok, score, matched, count = authors_match(
        ["Hinojosa, J. C.", "Koubínová D.", "Dincă V.", phrase],
        work.authors,
        et_al=True,
    )
    assert (ok, score, matched, count) == (True, 1.0, 3, 3)
    return True


def test_abbreviated_author_list_reports_the_printed_count():
    """The 006b1e73 shape: one printed author, five on the record, formerly jaccard 0.2."""
    record = ["Ada Lovelace", "Alan Roe", "Mina Cho", "Grace Hopper", "Joan Smith"]
    label, evidence = reference_result(
        _extraction(authors=["Lovelace, A.", "et al."], year=2014),
        _work(authors=record),
    )
    assert label == CONSISTENT
    assert evidence["authors_printed_matched"] == "1/1"
    assert evidence["authors_jaccard"] == 1.0
    # The old full-list overlap of that one name against five authors was 0.2.
    from publicpapers.checks.references import authors_match

    ok, full, matched, count = authors_match(["Lovelace, A."], record, et_al=False)
    assert (ok, matched, count) == (True, 1, 1)
    assert round(full, 4) == 1.0


def test_hyphenated_initials_match_the_quote_and_crossref():
    """M.-C. is an initial, and S.H. is the same given name as S.-H."""
    from publicpapers.checks.errors import ExtractionError
    from publicpapers.checks.references import authors_match, family_name, squash_initials, work_from_crossref
    from publicpapers.grounding import assert_grounded

    assert family_name("Chalbot M.-C. G.") == "chalbot"
    forms = ("M.-C.", "M. -C.", "M-C", "M C")
    assert len({squash_initials(form) for form in forms}) == 1
    quote_forms = (
        "Chalbot M.-C. G. Air pollution and health. 2011.",
        "Chalbot M. -C. G. Air pollution and health. 2011.",
        "Chalbot M-C G. Air pollution and health. 2011.",
        "Chalbot M C G. Air pollution and health. 2011.",
    )
    extraction = {
        "check": "reference",
        "title": "Air pollution and health",
        "authors": ["Chalbot M.-C. G."],
        "year": 2011,
    }
    for quote in quote_forms:
        assert_grounded(extraction, quote, quote, "reference")
    try:
        assert_grounded(
            {**extraction, "authors": ["Nobody Q."]},
            quote_forms[0],
            quote_forms[0],
            "reference",
        )
    except ExtractionError as exc:
        assert exc.code == "number_not_in_quote"
    else:
        raise AssertionError("a name that is not in the quote was accepted")

    message = {
        "DOI": "10.1000/hong",
        "title": ["A paper with five authors"],
        "author": [
            {"given": "Ada", "family": "Lovelace"},
            {"given": "Alan", "family": "Roe"},
            {"given": "Mina", "family": "Cho"},
            {"given": "Grace", "family": "Hopper"},
            {"given": "S.-H.", "family": "Hong"},
        ],
        "issued": {"date-parts": [[2018]]},
    }
    work = work_from_crossref(message)
    assert work.authors[-1] == "Hong, S.-H."
    printed = ["Ada Lovelace", "Alan Roe", "Mina Cho", "Grace Hopper", "Hong S.H."]
    label, evidence = reference_result(
        _extraction(title=work.title, authors=printed, year=2018, doi="10.1000/hong"),
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_printed_matched"] == "5/5"
    assert evidence["authors_match"] is True
    for form in ("S.H.", "S.-H.", "S H", "SH"):
        ok, _score, matched, count = authors_match([f"Hong {form}"], ["S.-H. Hong"], et_al=True)
        assert (ok, matched, count) == (True, 1, 1), form
    ok, _score, matched, count = authors_match(["Hong Z.Q."], ["S.-H. Hong"], et_al=True)
    assert ok is False
    assert (matched, count) == (0, 1)
    wrong = printed[:-1] + ["Hong Z.Q.", "et al."]
    label, evidence = reference_result(
        _extraction(title=work.title, authors=wrong, year=2018, doi="10.1000/hong"),
        work,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_printed_matched"] == "4/5"
    assert evidence["authors_match"] is False


def test_multiword_family_names_match_structured_records():
    """Initials can sit on either side of a compound surname or a particle."""
    from publicpapers.checks.references import authors_match, family_name, work_from_crossref

    assert family_name("M. Carensia Gunawan") == "carensia gunawan"
    assert family_name("Taghavi Pourianazar N") == "taghavi pourianazar"
    assert family_name("De Oliveira JA") == "de oliveira"
    assert family_name("Van Der Berg AB") == "van der berg"

    cases = [
        (
            ["A. Dalimunthe", "M. Carensia Gunawan", "Z. Dhiya Utari"],
            ["Aminah Dalimunthe", "Mega Carensia Gunawan", "Zahirah Dhiya Utari"],
            3,
        ),
        (
            ["Taghavi Pourianazar N", "Abdullah N"],
            ["Negar Taghavi Pourianazar", "Narin Abdullah"],
            2,
        ),
        (
            ["Goulardins JB", "Marques JCB", "De Oliveira JA"],
            ["Juliana B. Goulardins", "Joana C. B. Marques", "Jorge A. De Oliveira"],
            3,
        ),
    ]
    for printed, record, count in cases:
        ok, _score, matched, printed_count = authors_match(printed, record, et_al=False)
        assert (ok, matched, printed_count) == (True, count, count), printed

    message = {
        "DOI": "10.1000/names",
        "title": ["Compound surnames"],
        "author": [
            {"given": "Aminah", "family": "Dalimunthe"},
            {"given": "Mega", "family": "Carensia Gunawan"},
            {"given": "Zahirah", "family": "Dhiya Utari"},
        ],
        "issued": {"date-parts": [[2020]]},
    }
    work = work_from_crossref(message)
    ok, _score, matched, printed_count = authors_match(
        ["A. Dalimunthe", "M. Carensia Gunawan", "Z. Dhiya Utari"],
        work.authors,
        et_al=False,
    )
    assert (ok, matched, printed_count) == (True, 3, 3)

    ok, _score, matched, printed_count = authors_match(
        ["A. Smith", "M. Jones"],
        ["Aminah Dalimunthe", "Mega Carensia Gunawan", "Zahirah Dhiya Utari"],
        et_al=False,
    )
    assert (ok, matched, printed_count) == (False, 0, 2)
    ok, _score, matched, printed_count = authors_match(
        ["M. Carensia Gunawan"],
        ["Zoe Carensia Gunawan"],
        et_al=False,
    )
    assert matched == 0
    ok, _score, matched, printed_count = authors_match(
        ["De Oliveira JA"],
        ["Jorge A. Silva"],
        et_al=False,
    )
    assert matched == 0
    ok, _score, matched, printed_count = authors_match(
        ["Taghavi Pourianazar N"],
        ["Negar Smith"],
        et_al=False,
    )
    assert matched == 0
