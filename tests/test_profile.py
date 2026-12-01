import base64
import sqlite3

import pytest

from eden.db import Database
from eden.persona import build_system_prompt
from eden.profile import MAX_IMAGE_BYTES, ProfileImage, clean_name, parse_image
from eden.users import User, UserStore
from tests.conftest import PASS

GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
WEBP = b"RIFF" + b"\x00" * 4 + b"WEBPVP8 " + b"\x00" * 16


def data_url(data, ctype="image/gif"):
    return f"data:{ctype};base64," + base64.b64encode(data).decode()


def test_animated_gif_and_other_safe_images_keep_their_original_bytes():
    for data, ctype in ((GIF, "image/gif"), (PNG, "image/png"), (JPEG, "image/jpeg"), (WEBP, "image/webp")):
        got = parse_image(data_url(data, ctype))
        assert got.data == data and got.content_type == ctype


def test_svg_mismatched_and_oversized_images_are_rejected():
    with pytest.raises(ValueError, match="PNG, JPEG, GIF or WebP"):
        parse_image("data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode())
    with pytest.raises(ValueError, match="do not match"):
        parse_image(data_url(b"<svg onload=alert(1)>", "image/gif"))
    with pytest.raises(ValueError, match="PNG, JPEG, GIF or WebP"):
        parse_image("javascript:alert(1)")
    with pytest.raises(ValueError, match="under 2 MB"):
        parse_image(data_url(b"GIF89a" + b"\x00" * (MAX_IMAGE_BYTES + 1)))


def test_profile_names_are_short_plain_text():
    assert clean_name("  Ada \n Lovelace  ") == "Ada Lovelace"
    assert clean_name("", allow_empty=True) == ""
    with pytest.raises(ValueError, match="Enter a name"):
        clean_name("   ")
    with pytest.raises(ValueError, match="under 40"):
        clean_name("x" * 41)


def test_old_databases_gain_the_profile_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, display_name TEXT, role TEXT, "
                  "pass_hash TEXT, failed_count INTEGER DEFAULT 0, locked_until REAL DEFAULT 0, created_at REAL)")
    Database(path)
    with sqlite3.connect(path) as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
    assert {"preferred_name", "banner", "banner_type", "banner_at", "pfp", "pfp_type", "pfp_at"} <= cols


def test_profile_updates_never_touch_login_identity_and_images_can_be_cleared(services):
    users = UserStore(services.db, max_failed=3)
    user = users.create_user("ada", "Ada", "owner", PASS)
    changed = users.update_profile(user.id, display_name="A. Lovelace", preferred_name="Countess",
                                   banner=ProfileImage(GIF, "image/gif"), pfp=ProfileImage(PNG, "image/png"))
    assert (changed.name, changed.role) == ("ada", "owner")
    assert changed.display_name == "A. Lovelace" and changed.preferred_name == "Countess"
    assert users.get_media(user.id, "banner") == (GIF, "image/gif")
    assert users.get_media(user.id, "pfp") == (PNG, "image/png")
    assert users.get_media(user.id, "not-a-column") is None
    cleared = users.update_profile(user.id, banner=None)
    assert cleared.banner_at == 0 and users.get_media(user.id, "banner") is None
    assert users.get_media(user.id, "pfp") == (PNG, "image/png")
    with pytest.raises(ValueError, match="Unknown profile field"):
        users.update_profile(user.id, name="someone-else")


def test_persona_calls_the_person_by_their_preferred_name():
    user = User(1, "ada", "Ada", "owner", preferred_name="Countess")
    prompt = build_system_prompt(user, [], "Tester", "UTC", "text")
    who = prompt.split("WHO YOU ARE TALKING TO", 1)[1].split("HOW TO USE MEMORY", 1)[0]
    assert "Countess" in who and "Ada" not in who
