"""Public pages advertise a 1200×630 link preview image."""

import struct

PAGES = ("/", "/how-it-works", "/findings", "/lookup", "/leaderboard")


def test_public_pages_emit_the_large_preview_image(client):
    origin = "http://localhost:8000"
    image = f"{origin}/static/og-image.png"
    for path in PAGES:
        page = client.get(path)
        assert page.status_code == 200, path
        text = page.text
        assert f'property="og:image" content="{image}"' in text, path
        assert 'property="og:image:width" content="1200"' in text, path
        assert 'property="og:image:height" content="630"' in text, path
        assert 'property="og:image:type" content="image/png"' in text, path
        assert f'name="twitter:image" content="{image}"' in text, path
        assert 'name="twitter:card" content="summary_large_image"' in text, path
        assert 'name="twitter:card" content="summary"' not in text, path
        assert image.startswith("http://") or image.startswith("https://")
        assert image.endswith("/static/og-image.png")


def test_preview_image_is_a_public_png(client):
    response = client.get("/static/og-image.png")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")
    data = response.content
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert data[12:16] == b"IHDR"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (1200, 630)
    assert len(data) < 300_000
