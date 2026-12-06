"""``GET /settings``, ``GET /settings/{section}`` and ``GET /microphone-profiles``.

The settings are read through the services' own models: defaults where a row
or a field is missing, the stored values otherwise, a ``409 settings_invalid``
for a stored section its model rejects, and nothing that must stay on the
station.
"""

import json
import re
from typing import Any

import httpx
import pytest
from silvasonic.api.redaction import is_secret_key
from silvasonic.api.routes.settings import SECTIONS
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.schemas.settings import station_only_fields

from ._factories import Station, microphone, profile

PREFIX = "/api/v1"

#: Values a stored ``sync`` section may hold that must never be answered.
SECRETS = ("enc:gAAAAuser", "enc:gAAAApass", "plain-secret-key", "oauth-token-json", "/keys/id")


def _defaults(name: str) -> dict[str, Any]:
    model = SECTIONS[name]
    return model().model_dump(mode="json", exclude=set(station_only_fields(model)))


def _keys(value: Any) -> set[str]:
    """Every key of a JSON document, at any depth."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


@pytest.mark.integration
class TestSettingsDefaults:
    """Without rows every section is its model's defaults."""

    async def test_all_sections_are_their_defaults(self, client: httpx.AsyncClient) -> None:
        """Every served section, in the models' order, and no invalid one."""
        response = await client.get(f"{PREFIX}/settings")
        assert response.status_code == 200
        body = response.json()
        assert body.pop("invalid_sections") == {}
        assert list(body) == list(SECTIONS)
        for name in SECTIONS:
            assert body[name] == _defaults(name), name

    @pytest.mark.parametrize("section", ["station", "auth"])
    async def test_station_and_auth_are_no_settings_sections(
        self, client: httpx.AsyncClient, section: str
    ) -> None:
        """``station`` is served as ``GET /station``; ``auth`` is never served."""
        assert section not in (await client.get(f"{PREFIX}/settings")).json()
        response = await client.get(f"{PREFIX}/settings/{section}")
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

    async def test_one_section_carries_an_etag(self, client: httpx.AsyncClient) -> None:
        """The version shown: revision 0 for a missing row, the same on a second read."""
        first = await client.get(f"{PREFIX}/settings/recording")
        second = await client.get(f"{PREFIX}/settings/recording")
        assert first.status_code == 200
        assert first.json() == _defaults("recording")
        assert re.fullmatch(r'"0-[0-9a-f]{16}"', first.headers["etag"])
        assert first.headers["etag"] == second.headers["etag"]

    @pytest.mark.parametrize("section", ["weather", "notifications", "no-such-section"])
    async def test_a_section_without_a_model_is_not_found(
        self, client: httpx.AsyncClient, section: str
    ) -> None:
        """A name of the contract the station has no settings for, or any other name."""
        response = await client.get(f"{PREFIX}/settings/{section}")
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "not_found"


@pytest.mark.integration
class TestStoredSettings:
    """A stored row is shown as its model reads it."""

    async def test_stored_values_and_defaults_for_missing_fields(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A row with some fields: those as stored, the rest as defaults."""
        await station.add(
            SettingsSection(section="recording", value={"max_microphones": 3}),
            SettingsSection(section="bats", value={"min_confidence": 0.8, "thread_count": 2}),
        )
        recording = (await client.get(f"{PREFIX}/settings/recording")).json()
        assert recording == {**_defaults("recording"), "max_microphones": 3}
        body = (await client.get(f"{PREFIX}/settings")).json()
        assert body["bats"] == {**_defaults("bats"), "min_confidence": 0.8, "thread_count": 2}
        assert body["recording"] == recording

    async def test_etag_names_the_revision(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A stored row's ETag starts with its revision."""
        await station.add(SettingsSection(section="storage", value={}))
        response = await client.get(f"{PREFIX}/settings/storage")
        assert response.headers["etag"].startswith('"1-')

    async def test_an_invalid_section_is_settings_invalid(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """409 with one entry per rejected field and none of the stored values."""
        await station.add(
            SettingsSection(
                section="birdnet", value={"overlap_s": 7.25, "processing_order": "random"}
            )
        )
        response = await client.get(f"{PREFIX}/settings/birdnet")
        assert response.status_code == 409
        assert response.headers["content-type"].startswith("application/problem+json")
        problem = response.json()
        assert problem["code"] == "settings_invalid"
        assert problem["instance"] == f"{PREFIX}/settings/birdnet"
        assert {error["pointer"] for error in problem["errors"]} == {
            "/overlap_s",
            "/processing_order",
        }
        assert {error["code"] for error in problem["errors"]} == {"out_of_range", "not_allowed"}
        assert "7.25" not in response.text
        assert "random" not in response.text
        assert response.headers["etag"] == '"1-invalid"'

    @pytest.mark.parametrize(
        ("value", "pointer", "stored"),
        [
            (
                {"warning_percent": 91.5, "critical_percent": 81.5, "emergency_percent": 95.5},
                "",
                ("91.5", "81.5", "95.5"),
            ),
            ({"index_interval_s": -7.25}, "/index_interval_s", ("-7.25",)),
        ],
        ids=["threshold-order", "index-interval"],
    )
    async def test_a_validator_message_is_not_repeated(
        self,
        client: httpx.AsyncClient,
        station: Station,
        value: dict[str, float],
        pointer: str,
        stored: tuple[str, ...],
    ) -> None:
        """A validator's own message quotes the stored values: code and pointer only."""
        await station.add(SettingsSection(section="storage", value=value))
        for path in ("/settings", "/settings/storage"):
            response = await client.get(PREFIX + path)
            body = response.json()
            problem = body["invalid_sections"]["storage"] if path == "/settings" else body
            assert [(error["pointer"], error["code"]) for error in problem["errors"]] == [
                (pointer, "invalid")
            ], path
            assert all("detail" not in error for error in problem["errors"]), path
            for text in stored:
                assert text not in response.text, (path, text)

    async def test_an_invalid_section_leaves_the_others(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``GET /settings`` names it under ``invalid_sections`` and serves the rest."""
        await station.add(
            SettingsSection(
                section="storage",
                value={"warning_percent": 90, "critical_percent": 80, "emergency_percent": 95},
            ),
            SettingsSection(section="recording", value={"max_microphones": 2}),
        )
        response = await client.get(f"{PREFIX}/settings")
        assert response.status_code == 200
        body = response.json()
        assert "storage" not in body
        assert body["recording"]["max_microphones"] == 2
        problem = body["invalid_sections"]["storage"]
        assert (problem["status"], problem["code"]) == (409, "settings_invalid")
        assert problem["instance"] == f"{PREFIX}/settings/storage"
        # A rule across fields names the section as a whole.
        assert [error["pointer"] for error in problem["errors"]] == [""]
        alone = await client.get(f"{PREFIX}/settings/storage")
        assert alone.json()["errors"] == problem["errors"]

    async def test_a_section_that_is_no_object_is_settings_invalid(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A row whose value is not an object is no section either."""
        await station.add(SettingsSection(section="recording", value=[1, 2]))
        response = await client.get(f"{PREFIX}/settings/recording")
        assert (response.status_code, response.json()["code"]) == (409, "settings_invalid")


@pytest.mark.integration
class TestSettingsSecrets:
    """Nothing secret leaves the station."""

    async def test_the_upload_target_and_its_credentials_stay(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """No target field, no secret-looking key, no encrypted value, in objects and lists."""
        await station.add(
            SettingsSection(
                section="sync",
                value={
                    "bandwidth_limit_bytes_per_s": None,
                    "archive": {"release_silent": ["mic-1", "enc:gAAAAlisted"]},
                    "remote_type": "s3",
                    "remote_name": "station-archive",
                    "remote_config": {
                        "url": "https://cloud.example.org/dav",
                        "user": SECRETS[0],
                        "pass": SECRETS[1],
                        "secret_access_key": SECRETS[2],
                        "token": SECRETS[3],
                        "key_file": SECRETS[4],
                        "key_file_pass": SECRETS[1],
                        "password2": SECRETS[2],
                    },
                },
            )
        )
        for path in ("/settings", "/settings/sync"):
            response = await client.get(PREFIX + path)
            assert response.status_code == 200, path
            text = response.text
            for secret in (*SECRETS, "enc:", "cloud.example.org", "station-archive"):
                assert secret not in text, (path, secret)
            keys = _keys(response.json())
            assert not {key for key in keys if is_secret_key(key)}, path
            assert not keys & {"remote_type", "remote_name", "remote_config"}, path
        sync = (await client.get(f"{PREFIX}/settings/sync")).json()
        assert sync["bandwidth_limit_bytes_per_s"] is None
        # An encrypted value inside a list goes too, the list stays.
        archive = {**_defaults("sync")["archive"], "release_silent": ["mic-1"]}
        assert sync == {
            **_defaults("sync"),
            "bandwidth_limit_bytes_per_s": None,
            "archive": archive,
        }

    async def test_an_invalid_sync_section_names_no_value(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """The problem of a rejected section repeats none of what is stored."""
        await station.add(
            SettingsSection(
                section="sync",
                value={"poll_interval_s": 0, "remote_config": {"pass": SECRETS[1]}},
            )
        )
        for path in ("/settings", "/settings/sync"):
            response = await client.get(PREFIX + path)
            assert SECRETS[1] not in response.text, path
            assert "enc:" not in json.dumps(response.json()), path


@pytest.mark.integration
class TestMicrophoneProfiles:
    """``GET /microphone-profiles``: the stored profiles as the Recorder reads them."""

    async def test_profiles_with_use_and_origin(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """By slug; ``in_use`` when a microphone names it, defaults filled in."""
        await station.add(
            profile(),
            profile("rode_nt_usb", sample_rate_hz=48000),
            microphone(profile_slug="ultramic_384_evo"),
        )
        response = await client.get(f"{PREFIX}/microphone-profiles")
        assert response.status_code == 200
        body = response.json()
        assert body["next_cursor"] is None
        items = {item["slug"]: item for item in body["items"]}
        assert list(items) == ["rode_nt_usb", "ultramic_384_evo"]
        ultramic = items["ultramic_384_evo"]
        assert (ultramic["built_in"], ultramic["in_use"]) == (True, True)
        assert (ultramic["name"], ultramic["description"]) == (
            "UltraMic 384K EVO",
            "A built-in profile",
        )
        assert ultramic["audio"]["sample_rate_hz"] == 384000
        assert ultramic["processing"]["gain_db"] == 0.0
        assert ultramic["stream"]["segment_duration_s"] == 10
        assert items["rode_nt_usb"]["in_use"] is False

    async def test_a_profile_that_does_not_validate_is_left_out(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A broken profile is logged and left out; the others are listed."""
        await station.add(profile(), profile("broken", sample_rate_hz=-1))
        body = (await client.get(f"{PREFIX}/microphone-profiles")).json()
        assert [item["slug"] for item in body["items"]] == ["ultramic_384_evo"]

    async def test_no_profiles(self, client: httpx.AsyncClient) -> None:
        """A station without profiles answers an empty page."""
        response = await client.get(f"{PREFIX}/microphone-profiles")
        assert response.json() == {"items": [], "next_cursor": None}
