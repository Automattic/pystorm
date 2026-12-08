import datetime
import io
import json
import threading
from collections import namedtuple

import pytest

from pystorm_a8c import serializer as serializer_module
from pystorm_a8c.exceptions import StormWentAwayError
from pystorm_a8c.serializer import JSONSerializer

Point = namedtuple("Point", "x y")


def make_serializer(input_bytes=b"", encoder="orjson"):
    # Raw BytesIO, not a TextIOWrapper: _wrap_stream re-wraps `.buffer` when it
    # sees one, which orphans the outer wrapper. Once that temporary is garbage
    # collected it closes the underlying buffer out from under the serializer.
    # sys.stdin/stdout stay referenced by the sys module, so this only bites here.
    inp = io.BytesIO(input_bytes)
    out = io.BytesIO()
    return JSONSerializer(
        inp, out, threading.RLock(), threading.RLock(), encoder=encoder
    )


def parse(serialized):
    """Check the multi-lang terminator and return the decoded message."""
    assert serialized.endswith("\nend\n")
    return json.loads(serialized[: -len("\nend\n")])


def test_wraps_stdout_is_recorded_before_the_stream_is_wrapped(monkeypatch):
    """_wrap_stream returns a NEW TextIOWrapper, so `output_stream is
    sys.stdout` is never true afterwards. Component relies on this flag to
    decide whether to redirect sys.stdout away from Storm's pipe.

    sys.stdout is patched rather than used directly: wrapping the real one
    orphans a TextIOWrapper that closes pytest's captured stdout when it is
    collected (see make_serializer above).
    """
    import sys

    fake_stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    s = JSONSerializer(io.BytesIO(), fake_stdout, threading.RLock(), threading.RLock())

    assert s.wraps_stdout is True
    assert s.output_stream is not sys.stdout
    assert make_serializer().wraps_stdout is False


def test_read_message_parses_json_terminated_by_end():
    s = make_serializer(b'{"command": "next"}\nend\n')
    assert s.read_message() == {"command": "next"}


def test_read_message_handles_multiline_payload():
    s = make_serializer(b'{"command":\n"next"}\nend\n')
    assert s.read_message() == {"command": "next"}


def test_read_message_raises_when_storm_closes_stdin():
    s = make_serializer(b"")
    with pytest.raises(StormWentAwayError):
        s.read_message()


def test_read_message_parses_task_id_list():
    s = make_serializer(b"[1, 2, 3]\nend\n")
    assert s.read_message() == [1, 2, 3]


def test_serialize_dict_appends_end_terminator():
    s = make_serializer()
    assert parse(s.serialize_dict({"command": "sync"})) == {"command": "sync"}


def test_serialize_dict_emits_namedtuple_as_array():
    # Storm expects tuple values as a JSON array, never an object.
    serialized = make_serializer().serialize_dict({"tuple": Point(1, 2)})
    assert parse(serialized) == {"tuple": [1, 2]}


def test_send_message_writes_and_flushes():
    s = make_serializer()
    s.send_message({"command": "sync"})
    s.output_stream.flush()
    assert parse(s.output_stream.buffer.getvalue().decode("utf-8")) == {
        "command": "sync"
    }


def test_send_message_propagates_unexpected_errors():
    # The old bare `except:` silently dropped messages. It must not come back.
    s = make_serializer()

    class Unserializable:
        pass

    with pytest.raises(TypeError):
        s.send_message({"bad": Unserializable()})


def test_blank_lines_are_skipped_and_counted():
    """Storm emits stray blank lines; a pathological stream should be visible
    without flooding the log."""
    s = make_serializer(b"\n" * 3 + b'{"command": "next"}\nend\n')

    assert s.read_message() == {"command": "next"}
    assert s._blank_lines_read == 3


def test_a_closed_pipe_becomes_storm_went_away():
    """IOError on write means the parent Storm process is gone."""
    s = make_serializer()

    class ClosedPipe:
        def flush(self):
            raise IOError("broken pipe")

        def write(self, _):
            raise IOError("broken pipe")

    s.output_stream = ClosedPipe()
    with pytest.raises(StormWentAwayError):
        s.send_message({"command": "sync"})


def test_an_unwrappable_stream_is_refused():
    """Returning it unwrapped would mis-encode every tuple on the wire."""
    import threading

    class NotAStream:
        pass

    with pytest.raises(TypeError, match="Cannot wrap"):
        JSONSerializer(NotAStream(), NotAStream(), threading.RLock(), threading.RLock())


@pytest.mark.parametrize("value", [2**63, -(2**63) - 1, 2**64 - 1])
def test_serialize_replaces_integers_storm_cannot_read(value):
    """Storm reads every integer into a Java Long and throws on anything wider,
    which kills the worker rather than the message. Writing null keeps the rest
    of the batch."""
    serialized = make_serializer().serialize_dict({"value": value})
    assert parse(serialized) == {"value": None}


@pytest.mark.parametrize("value", [2**63 - 1, -(2**63), 0, 1789559340000])
def test_serialize_keeps_integers_storm_can_read(value):
    """The boundaries themselves fit, so only what Java cannot hold is replaced."""
    serialized = make_serializer().serialize_dict({"value": value})
    assert parse(serialized) == {"value": value}


def test_serialize_reaches_integers_inside_the_emitted_tuple():
    """The value can arrive nested in a batch, not at the top level."""
    msg = {
        "command": "emit",
        "tuple": [
            "a-stream",
            [{"id": "first", "value": 2**64}, {"id": "second", "value": 7}],
            None,
        ],
    }
    events = parse(make_serializer().serialize_dict(msg))["tuple"][1]
    assert events[0] == {"id": "first", "value": None}
    assert events[1] == {"id": "second", "value": 7}


def test_serialize_keeps_long_digit_runs_inside_strings():
    """Identifiers can be longer than any integer and must survive untouched."""
    identifier = "08988130376555764913840025431799009902"
    serialized = make_serializer().serialize_dict({"id": identifier})
    assert parse(serialized) == {"id": identifier}


def test_serialize_keeps_booleans_as_booleans():
    """bool subclasses int, so the range check must skip it."""
    serialized = make_serializer().serialize_dict({"yes": True, "no": False})
    assert parse(serialized) == {"yes": True, "no": False}


def test_serialize_decodes_bytes_as_utf8():
    """pystorm's simplejson decoded bytes as UTF-8, and topologies still emit
    them. json refuses bytes, which kills the worker."""
    msg = {"value": "café".encode("utf-8")}

    serialized = make_serializer().serialize_dict(msg)

    assert parse(serialized) == {"value": "café"}


def test_serialize_reaches_bytes_inside_the_emitted_tuple():
    """The pixels spout emits events whose canonical hashes are bytes."""
    event = {
        "apikey": "example.com",
        "metadata.canonical_hash": b"Ab12Cd",
        "metadata.canonical_hash64": b"Ab12Cd34Ef",
    }
    msg = {"command": "emit", "tuple": ["a-stream", [event], None]}

    serialized = make_serializer().serialize_dict(msg)

    events = parse(serialized)["tuple"][1]
    assert events == [
        {
            "apikey": "example.com",
            "metadata.canonical_hash": "Ab12Cd",
            "metadata.canonical_hash64": "Ab12Cd34Ef",
        }
    ]


needs_orjson = pytest.mark.skipif(
    serializer_module.orjson is None, reason="orjson is not installed on this Python"
)


ENCODED_MESSAGES = {
    "emit": {"command": "emit", "tuple": ["a-stream", [1, 2.5, True, None], "id"]},
    "bytes": {"value": b"Ab12Cd"},
    "namedtuple": {"tuple": Point(1, 2)},
    "integer keys": {"counts": {1: "a", 2: "b"}},
    "non-ascii text": {"text": "caf\u00e9"},
    "integer storm cannot read": {"value": 2**64},
}

DECODED_MESSAGES = {
    "command": b'{"command": "next"}\nend\n',
    "task ids": b"[1, 2, 3]\nend\n",
    "tuple": b'{"id": "-123", "tuple": [1, 2.5, null, true]}\nend\n',
    "non-ascii text": b'{"text": "caf\xc3\xa9", "escaped": "caf\\u00e9"}\nend\n',
}


@needs_orjson
@pytest.mark.parametrize("msg", ENCODED_MESSAGES.values(), ids=list(ENCODED_MESSAGES))
def test_orjson_encodes_like_the_standard_library(msg):
    with_orjson = make_serializer().serialize_dict(msg)
    with_json = make_serializer(encoder="json").serialize_dict(msg)

    assert parse(with_orjson) == parse(with_json)


@needs_orjson
@pytest.mark.parametrize("raw", DECODED_MESSAGES.values(), ids=list(DECODED_MESSAGES))
def test_orjson_decodes_like_the_standard_library(raw):
    with_orjson = make_serializer(raw).read_message()
    with_json = make_serializer(raw, encoder="json").read_message()

    assert with_orjson == with_json


@needs_orjson
def test_orjson_writes_nan_as_null():
    """
    When a message holds NaN
    Then orjson writes null, where the standard library wrote NaN, which is not JSON
    """
    serialized = make_serializer().serialize_dict({"value": float("nan")})

    assert parse(serialized) == {"value": None}


@pytest.mark.parametrize(
    "encoder", [pytest.param("orjson", marks=needs_orjson), "json"]
)
def test_datetimes_are_refused(encoder):
    with pytest.raises(TypeError):
        make_serializer(encoder=encoder).serialize_dict(
            {"when": datetime.datetime(2026, 12, 7)}
        )
