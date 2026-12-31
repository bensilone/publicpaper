"""Repository security reporting files."""

from pathlib import Path


def test_dependabot_covers_pip_actions_and_docker_weekly():
    text = Path(".github/dependabot.yml").read_text(encoding="utf-8")
    assert "package-ecosystem: pip" in text
    assert "package-ecosystem: github-actions" in text
    assert "package-ecosystem: docker" in text
    assert text.count("interval: weekly") == 3


def test_security_md_points_to_github_advisories_and_the_contact_email():
    text = Path("SECURITY.md").read_text(encoding="utf-8")
    assert "https://github.com/bensilone/publicpaper/security/advisories/new" in text
    assert "personal email" in text.casefold()
    assert "contact@publicpaper.org" in text
