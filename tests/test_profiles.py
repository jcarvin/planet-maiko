"""Tests for agent profile management — names, avatars, initial stats."""

from planet_maiko.agents.profiles import (
    TECH_SUFFIXES,
    _random_fallback_name,
    create_profile,
)


def test_create_profile_keeps_user_chosen_name(app, db):
    # Since b16bbd9/ab9c702 a user-picked name is kept verbatim (no suffix).
    profile = create_profile("agent-1", display_name="Glitch")
    assert profile.display_name == "Glitch"


def test_random_fallback_name_adds_tech_suffix(app, db):
    name = _random_fallback_name()
    assert any(name.endswith(suffix) for suffix in TECH_SUFFIXES)


def test_create_profile_assigns_avatar(app, db):
    profile = create_profile("agent-2")
    assert profile.avatar is not None
    assert profile.avatar != ""


def test_create_profile_is_idempotent(app, db):
    first = create_profile("agent-dup", display_name="Echo")
    second = create_profile("agent-dup", display_name="ShouldBeIgnored")
    assert first.id == second.id
    assert first.display_name == second.display_name


def test_create_profile_sets_flavor_text(app, db):
    profile = create_profile("agent-3")
    assert profile.flavor_text is not None


def test_create_profile_starts_at_zero_stats(app, db):
    profile = create_profile("agent-4")
    assert profile.tasks_completed == 0
    assert profile.tasks_failed == 0
