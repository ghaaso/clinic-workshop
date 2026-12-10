"""The development .env reader (gate finding G00-06): inline comments and quotes are handled
the way Docker Compose reads the same file, and malformed lines are refused, not guessed."""

import os
from pathlib import Path

import pytest

from clinic.envfile import EnvFileError, load_env_file, parse_line


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("KEY=value", ("KEY", "value")),
        ("  KEY = value  ", ("KEY", "value")),
        ("KEY=value # an inline comment", ("KEY", "value")),
        ("KEY=value\t# a tab starts no comment", ("KEY", "value\t# a tab starts no comment")),
        ("KEY=a#b", ("KEY", "a#b")),
        ("KEY=", ("KEY", "")),
        ("KEY=a=b", ("KEY", "a=b")),
        ('KEY="quoted value"', ("KEY", "quoted value")),
        ("KEY='single # not a comment'", ("KEY", "single # not a comment")),
        ('KEY="value" # comment after the quote', ("KEY", "value")),
        ('KEY="it\'s"', ("KEY", "it's")),
    ],
)
def test_values_follow_the_comment_and_quote_rules_shared_with_compose(
    line: str, expected: tuple[str, str]
) -> None:
    assert parse_line(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("KEY='pa$$word'", ("KEY", "pa$$word")),
        (r"KEY='a\nb'", ("KEY", r"a\nb")),
        ('KEY="a-b"', ("KEY", "a-b")),
    ],
)
def test_single_quotes_keep_dollar_and_backslash_literal(
    line: str, expected: tuple[str, str]
) -> None:
    assert parse_line(line) == expected


@pytest.mark.parametrize("line", ["KEY=pa$$word", 'KEY="pa$word"', r'KEY="a\nb"', "KEY=${OTHER}"])
def test_values_that_compose_would_read_differently_are_refused(line: str) -> None:
    with pytest.raises(EnvFileError, match="single quotes"):
        parse_line(line, number=3)


@pytest.mark.parametrize("line", ["", "   ", "# comment", "   # indented comment"])
def test_blank_and_comment_lines_are_skipped(line: str) -> None:
    assert parse_line(line) is None


@pytest.mark.parametrize(
    ("line", "fragment"),
    [
        ("NO_EQUALS_SIGN", "expected KEY=value"),
        ("1KEY=value", "expected KEY=value"),
        ("MY-KEY=value", "expected KEY=value"),
        ("=value", "expected KEY=value"),
        ('KEY="unterminated', "unterminated"),
        ("KEY='unterminated", "unterminated"),
        ("KEY=\"mismatched'", "unterminated"),
        ('KEY="value"junk', "after the closing quote"),
        ('KEY="value" junk', "after the closing quote"),
        ('KEY="value"# comment', "must follow whitespace"),
    ],
)
def test_malformed_lines_are_refused(line: str, fragment: str) -> None:
    with pytest.raises(EnvFileError, match=fragment) as excinfo:
        parse_line(line, number=7)
    assert "line 7" in str(excinfo.value)


def test_loading_never_overrides_the_environment(
    scratch_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = scratch_dir / ".env"
    env_file.write_text(
        "# synthetic\nCLINIC_ENVFILE_PROBE_A=from-file # note\nCLINIC_ENVFILE_PROBE_B=from-file\n",
        encoding="utf-8",
    )
    # Set then delete, so monkeypatch restores the variable's absence afterwards.
    monkeypatch.setenv("CLINIC_ENVFILE_PROBE_A", "x")
    monkeypatch.delenv("CLINIC_ENVFILE_PROBE_A")
    monkeypatch.setenv("CLINIC_ENVFILE_PROBE_B", "already-set")
    load_env_file(env_file)
    assert os.environ["CLINIC_ENVFILE_PROBE_A"] == "from-file"
    assert os.environ["CLINIC_ENVFILE_PROBE_B"] == "already-set"


def test_a_missing_file_is_not_an_error(scratch_dir: Path) -> None:
    load_env_file(scratch_dir / "absent.env")


def test_the_example_template_parses() -> None:
    example = Path(__file__).resolve().parents[3] / ".env.example"
    for number, line in enumerate(example.read_text(encoding="utf-8").splitlines(), start=1):
        parse_line(line, number=number)
