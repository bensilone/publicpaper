"""Security headers and a CSP that matches the current pages."""

from publicpapers.security_headers import CSP, HSTS


def test_html_and_json_carry_security_headers(client):
    for path in ("/", "/join.txt", "/api/stats", "/static/style.css"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["Strict-Transport-Security"] == HSTS
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        csp = response.headers["Content-Security-Policy"]
        assert csp == CSP
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp


def test_pages_do_not_use_inline_script_or_style(client):
    home = client.get("/").text
    assert "<script src=\"/static/theme.js\">" in home
    assert "localStorage.getItem" not in home
    assert "style=" not in home
    theme = client.get("/static/theme.js")
    assert theme.status_code == 200
    assert "pp-theme" in theme.text
    submissions_js = client.get("/static/my-submissions.js")
    assert submissions_js.status_code == 200
    assert "copy-stats" in submissions_js.text


def test_github_avatars_are_allowed_by_img_src(client):
    csp = client.get("/").headers["Content-Security-Policy"]
    assert "https://github.com" in csp
    assert "https://avatars.githubusercontent.com" in csp
