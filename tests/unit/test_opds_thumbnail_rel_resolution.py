# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web-NextGen contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Regression tests: the OPDS thumbnail rel served the full-size original.

OPDS defines two distinct cover rels -- ``http://opds-spec.org/image`` for the
full image and ``.../image/thumbnail`` for a thumbnail. Both used to resolve
through a single ``feed_get_cover`` view carrying all four legacy calibre-web
cover routes::

    /opds/cover/<id>
    /opds/cover_90_90/<id>
    /opds/cover_240_240/<id>
    /opds/thumb_240_240/<id>

The view ignored which of them the client asked for and called
``get_book_cover(book_id)`` with no resolution. ``get_book_cover_internal``
gates its thumbnail-cache lookup on ``if resolution:``, so every path fell
through to the unresized ``cover.jpg`` on disk.

Because both rels resolved through one endpoint, ``feed.xml`` emitted the same
URL for each, which made the thumbnail rel inert: a client asking for a
thumbnail got the full publisher cover -- routinely 1-2 MB -- and every feed
entry carried those bytes twice. ``json.txt`` collided the same way on its
``cover`` / ``thumbnail`` keys.

The fix splits the view so each rel gets its own URL, and serves
``COVER_THUMBNAIL_SMALL`` from the thumbnail path.

Note on advertised URLs: Werkzeug builds ``url_for`` from the
first-registered rule, and decorators apply bottom-up, so the *bottom-most*
``@opds.route`` is the one that appears in the feed. The thumbnail view lists
``/opds/thumbnail/`` last on purpose -- advertising ``thumb_240_240`` would
put a size in the URL that isn't the size actually served, recreating the
mismatch being fixed. The legacy paths stay registered for clients that
hardcode them; none is emitted by any template.

Pinned below:

1. The two rels resolve to *different* URLs, and to the intended ones
   (behavioural, against the real blueprint's url_map). This also guards the
   decorator ordering described above.
2. Every legacy path still routes, each to the endpoint its name implies
   (backward compatibility).
3. ``feed_get_thumbnail`` requests ``COVER_THUMBNAIL_SMALL`` while
   ``feed_get_cover`` still requests no resolution (behavioural, with
   ``get_book_cover`` stubbed).
4. ``feed.xml`` and ``json.txt`` address each rel/key separately
   (source-pins).

On ``main`` assertions 1, 3 (the thumbnail half) and 4 fail, and the
``/opds/thumbnail/`` row of 2 fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from flask import url_for

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
FEED_XML = REPO_ROOT / "cps" / "templates" / "feed.xml"
JSON_TXT = REPO_ROOT / "cps" / "templates" / "json.txt"


@pytest.fixture(scope="module")
def opds_module():
    import cps.opds as opds  # noqa: WPS433 (import inside fixture is intentional)

    return opds


@pytest.fixture(scope="module")
def opds_app(opds_module):
    """A bare Flask app with the real OPDS blueprint registered.

    Registering the blueprint only installs its url rules -- no view runs --
    so this exercises the genuine url_map without standing up the full
    Calibre-Web app.
    """
    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(opds_module.opds)
    return app


# ---------------------------------------------------------------------------
# 1. The two rels no longer collide on one URL
# ---------------------------------------------------------------------------

def test_image_and_thumbnail_rels_resolve_to_different_urls(opds_app):
    with opds_app.test_request_context("/"):
        image = url_for("opds.feed_get_cover", book_id=1)
        thumbnail = url_for("opds.feed_get_thumbnail", book_id=1)

    assert image != thumbnail, (
        "both OPDS rels advertise the same URL, so the thumbnail rel cannot "
        "be served at a different size than the full image"
    )
    assert image == "/opds/cover/1"
    assert thumbnail == "/opds/thumbnail/1", (
        "the advertised thumbnail URL must not name a size we don't serve; "
        "check @opds.route ordering (bottom-most rule is the advertised one)"
    )


# ---------------------------------------------------------------------------
# 2. Legacy paths still route (clients hardcode these; none are advertised)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "path,endpoint",
    [
        ("/opds/cover/1", "opds.feed_get_cover"),
        ("/opds/thumbnail/1", "opds.feed_get_thumbnail"),
        ("/opds/thumb_240_240/1", "opds.feed_get_thumbnail"),
        ("/opds/cover_240_240/1", "opds.feed_get_thumbnail"),
        ("/opds/cover_90_90/1", "opds.feed_get_thumbnail"),
    ],
)
def test_cover_paths_route_to_the_endpoint_their_name_implies(opds_app, path, endpoint):
    adapter = opds_app.url_map.bind("localhost")
    matched_endpoint, _args = adapter.match(path)
    assert matched_endpoint == endpoint


# ---------------------------------------------------------------------------
# 3. Each view asks get_book_cover for the right resolution
# ---------------------------------------------------------------------------

@pytest.fixture()
def recorded_cover_calls(opds_module, monkeypatch):
    """Stub the cover helper and the exposure guard, recording call args."""
    calls: list[tuple] = []

    def _fake_get_book_cover(*args, **kwargs):
        calls.append((args, kwargs))
        return "cover-response-sentinel"

    monkeypatch.setattr(opds_module, "get_book_cover", _fake_get_book_cover)
    monkeypatch.setattr(
        opds_module, "abort_unless_opds_book_exposed", lambda book_id: None
    )
    return calls


def test_thumbnail_view_requests_the_small_cached_tier(
    opds_module, recorded_cover_calls
):
    # __wrapped__ steps past @requires_basic_auth_if_no_ano (functools.wraps),
    # so no request context or credentials are needed.
    result = opds_module.feed_get_thumbnail.__wrapped__(1)

    assert result == "cover-response-sentinel"
    assert recorded_cover_calls == [
        ((1, opds_module.constants.COVER_THUMBNAIL_SMALL), {})
    ], "thumbnail rel must request a cached thumbnail, not the original"


def test_cover_view_still_requests_the_original(opds_module, recorded_cover_calls):
    result = opds_module.feed_get_cover.__wrapped__(1)

    assert result == "cover-response-sentinel"
    assert recorded_cover_calls == [((1,), {})], (
        "the full-image rel must keep serving the unresized cover"
    )


# ---------------------------------------------------------------------------
# 4. The feed templates address the two endpoints separately
# ---------------------------------------------------------------------------

def test_feed_xml_points_each_rel_at_its_own_endpoint():
    lines = FEED_XML.read_text(encoding="utf-8").splitlines()

    image_line = next(
        line for line in lines if 'rel="http://opds-spec.org/image"' in line
    )
    thumbnail_line = next(
        line for line in lines if 'rel="http://opds-spec.org/image/thumbnail"' in line
    )

    assert "opds.feed_get_cover" in image_line
    assert "opds.feed_get_thumbnail" in thumbnail_line


def test_json_feed_points_each_key_at_its_own_endpoint():
    lines = JSON_TXT.read_text(encoding="utf-8").splitlines()

    cover_line = next(line for line in lines if '"cover"' in line)
    thumbnail_line = next(line for line in lines if '"thumbnail"' in line)

    assert "opds.feed_get_cover" in cover_line
    assert "opds.feed_get_thumbnail" in thumbnail_line
