"""Tests for the declarative application profile registry.

Profiles are hints, not commands. These tests protect that boundary and the
identity rule: localized titles are weak evidence, executable and class are
strong evidence, and an empty query must not bind to an arbitrary profile.
"""
from __future__ import annotations

import pytest

from autopilot.apps import profiles as app_profiles


def test_profile_keys_are_unique_and_lookups_ignore_case():
    keys = [profile.key for profile in app_profiles.PROFILES]
    assert len(keys) == len(set(keys))
    assert app_profiles.get_profile("Browser-Firefox").key == "browser-firefox"
    assert app_profiles.get_profile("nope") is None


def test_image_name_beats_a_localized_title():
    profile, evidence = app_profiles.match_profile(
        image_name="firefox.exe", class_name="", title="Локальная вкладка"
    )
    assert profile is not None and profile.key == "browser-firefox"
    assert "image=firefox.exe" in evidence


def test_title_alone_is_not_enough_to_bind_a_profile():
    profile, evidence = app_profiles.match_profile(title="something browser")
    assert profile is None
    assert evidence == []


def test_window_class_recognizes_a_native_dialog():
    profile, evidence = app_profiles.match_profile(class_name="#32770")
    assert profile is not None and profile.key == "generic-dialog"
    assert "class=#32770" in evidence


@pytest.mark.parametrize("profile", app_profiles.PROFILES)
def test_every_profile_has_actionable_hints_without_commands(profile):
    assert profile.landmarks
    assert profile.observation_tools
    assert profile.verbs
    assert profile.traps
    for landmark in profile.landmarks:
        assert landmark.filters, f"{profile.key}/{landmark.name} has no search criteria"
        assert landmark.intent
    data = profile.to_dict()
    assert set(data) == {
        "key", "label", "match", "tree_class", "observation_tools",
        "verbs", "landmarks", "focus_hints", "traps",
    }
