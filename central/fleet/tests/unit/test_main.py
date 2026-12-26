"""The command line: ``serve`` by default, and the three token commands."""

import uuid

import pytest
from silvasonic.fleet.__main__ import build_parser


@pytest.mark.unit
class TestCommandLine:
    def test_no_argument_serves(self) -> None:
        assert build_parser().parse_args([]).command is None

    def test_serve_can_be_named(self) -> None:
        assert build_parser().parse_args(["serve"]).command == "serve"

    def test_token_create_needs_a_name(self) -> None:
        args = build_parser().parse_args(["token", "create", "--name", "Garten Nord"])
        assert (args.command, args.action, args.name) == ("token", "create", "Garten Nord")
        with pytest.raises(SystemExit):
            build_parser().parse_args(["token", "create"])

    def test_token_revoke_takes_an_id(self) -> None:
        token_id = uuid.uuid4()
        args = build_parser().parse_args(["token", "revoke", str(token_id)])
        assert (args.action, args.id) == ("revoke", token_id)

    def test_token_revoke_refuses_what_is_no_id(self) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["token", "revoke", "garten-nord"])

    def test_token_needs_an_action(self) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["token"])
