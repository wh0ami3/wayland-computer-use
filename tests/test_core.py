"""Tests for the parts that need no compositor, no portal and no display.

Everything here runs in CI on a bare container. The portal and KWin paths are
exercised by hand on a real session — see the note at the bottom.
"""

import pytest

from wayland_computer_use import BTN, KEYSYM, char_keysym
from wayland_computer_use.core import _glide_points, _type_delays


class TestCharKeysym:
    """The whole reason this library exists in one function."""

    @pytest.mark.parametrize("ch", ["a", "Z", "0", " ", "~", "!"])
    def test_ascii_maps_to_itself(self, ch):
        # Basic Latin keysyms are identical to their codepoints.
        assert char_keysym(ch) == ord(ch)

    @pytest.mark.parametrize("ch", ["п", "Ж", "ё", "λ", "中", "é", "ß", "→"])
    def test_non_ascii_uses_the_unicode_rule(self, ch):
        # This is the case ydotool cannot type and several MCP servers drop
        # silently while reporting success.
        assert char_keysym(ch) == 0x01000000 | ord(ch)

    def test_the_whole_russian_alphabet_is_representable(self):
        lower = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
        for ch in lower + lower.upper():
            sym = char_keysym(ch)
            assert sym & 0x01000000, f"{ch} lost its Unicode marker"
            assert sym & 0x00FFFFFF == ord(ch), f"{ch} lost its codepoint"

    def test_boundaries_of_the_ascii_window(self):
        assert char_keysym(chr(0x20)) == 0x20        # space, inside
        assert char_keysym(chr(0x7E)) == 0x7E        # tilde, inside
        assert char_keysym(chr(0x7F)) == 0x0100007F  # DEL, outside


class TestGlide:
    def test_last_point_is_exactly_the_target(self):
        # Everything else may wobble; the final position may not.
        pts = _glide_points(0, 0, 500, 300)
        assert pts[-1][0] == 500
        assert pts[-1][1] == 300

    def test_short_hop_is_a_single_jump(self):
        # Under three pixels an arc is pointless and costs a round trip.
        assert _glide_points(100, 100, 101, 101) == [(101, 101, 0.0)]

    def test_longer_distance_takes_more_steps_and_more_time(self):
        short = _glide_points(0, 0, 50, 0)
        long = _glide_points(0, 0, 1500, 0)
        assert len(long) > len(short)
        assert sum(p[2] for p in long) > sum(p[2] for p in short)

    def test_duration_is_capped(self):
        # A cursor crossing a 4K screen must not take four seconds.
        pts = _glide_points(0, 0, 3840, 2160)
        assert sum(p[2] for p in pts) <= 0.95

    def test_path_is_deterministic_with_a_fixed_rnd(self):
        a = _glide_points(0, 0, 400, 400, rnd=lambda: 0.5)
        b = _glide_points(0, 0, 400, 400, rnd=lambda: 0.5)
        assert a == b


class TestTypeDelays:
    def test_one_delay_per_character(self):
        assert len(_type_delays("Привет, мир!")) == 12

    def test_empty_text_yields_no_delays(self):
        assert _type_delays("") == []

    def test_every_delay_is_positive(self):
        assert all(d > 0 for d in _type_delays("hello world"))

    def test_space_is_slower_than_a_letter(self):
        # Fixed rnd so the comparison is about the rule, not about luck.
        letter = _type_delays("a", rnd=lambda: 0.5)[0]
        space = _type_delays(" ", rnd=lambda: 0.5)[0]
        assert space > letter

    def test_punctuation_is_slower_than_a_letter(self):
        letter = _type_delays("a", rnd=lambda: 0.5)[0]
        comma = _type_delays(",", rnd=lambda: 0.5)[0]
        assert comma > letter

    def test_typing_speed_stays_humanly_plausible(self):
        # ~30 chars should land in the low seconds, not in half a minute.
        total = sum(_type_delays("the quick brown fox jumps over"))
        assert 1.0 < total < 8.0


class TestTables:
    def test_mouse_buttons_match_evdev(self):
        # linux/input-event-codes.h
        assert BTN == {"left": 0x110, "right": 0x111, "middle": 0x112}

    def test_function_keys_are_contiguous(self):
        assert KEYSYM["f1"] == 0xFFBE
        assert KEYSYM["f12"] == 0xFFBE + 11

    def test_modifier_aliases_agree(self):
        assert KEYSYM["ctrl"] == KEYSYM["control"]
        assert KEYSYM["esc"] == KEYSYM["escape"]
        assert KEYSYM["enter"] == KEYSYM["return"]
        assert KEYSYM["super"] == KEYSYM["meta"] == KEYSYM["win"]


# Not covered here, and honestly so: PortalInput (needs a live
# xdg-desktop-portal session and a consent dialog), LinuxComputer.screenshot
# (needs Spectacle and a compositor) and LinuxComputer.focus (needs KWin and
# journald). Those are verified by hand on Arch Linux with KDE Plasma 6.
