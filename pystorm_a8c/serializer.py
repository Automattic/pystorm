import io
import json
import logging
import sys

from pystorm_a8c.exceptions import StormWentAwayError

try:
    import orjson

    # Keeps it working as the standard library does.
    _ORJSON_OPTIONS = (
        orjson.OPT_NON_STR_KEYS
        | orjson.OPT_PASSTHROUGH_DATETIME
        | orjson.OPT_PASSTHROUGH_DATACLASS
    )
except ImportError:
    orjson = None

log = logging.getLogger(__name__)

# Storm reads every integer in our JSON into a Java Long. A value outside this
# range makes it throw, which kills the worker rather than the one message.
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


def _replace_out_of_range(value):
    """Return `value` with every integer Storm cannot read replaced by None."""
    if isinstance(value, dict):
        return {k: _replace_out_of_range(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_replace_out_of_range(v) for v in value]
    # bool is a subclass of int and always serializes to true or false.
    if isinstance(value, int) and not isinstance(value, bool):
        if value < INT64_MIN or value > INT64_MAX:
            log.warning("Replaced integer Storm cannot read with None: %s", value)
            return None
    return value


def _orjson_default(o):
    """Keeps behavior compatible with `json` from standard library."""
    if isinstance(o, bytes):
        return o.decode("utf-8")

    if isinstance(o, tuple):
        return list(o)

    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _dumps(value, encoder):
    if encoder == "json":
        return json.dumps(value, cls=_SimpleJSONCompatibleEncoder)

    return orjson.dumps(value, default=_orjson_default, option=_ORJSON_OPTIONS).decode(
        "utf-8"
    )


def _loads(text, encoder):
    if encoder == "json":
        return json.loads(text)

    return orjson.loads(text)


class _SimpleJSONCompatibleEncoder(json.JSONEncoder):
    """simplejson, which pystorm used, decoded bytes as UTF-8; json refuses them."""

    def default(self, o):
        if isinstance(o, bytes):
            return o.decode("utf-8")
        return super().default(o)


class JSONSerializer:
    """Storm multi-lang JSON line protocol.

    Messages are newline-delimited JSON terminated by a line containing
    exactly ``end``.
    """

    def __init__(
        self, input_stream, output_stream, reader_lock, writer_lock, encoder="orjson"
    ):
        #: Whether a stray ``print()`` would land in Storm's pipe. Recorded
        #: before wrapping, because ``_wrap_stream`` returns a *new* object
        #: that never compares equal to ``sys.stdout``.
        self.wraps_stdout = output_stream is sys.stdout
        self.input_stream = self._wrap_stream(input_stream)
        self.output_stream = self._wrap_stream(output_stream)
        self._reader_lock = reader_lock
        self._writer_lock = writer_lock
        self._blank_lines_read = 0
        self._encoder = encoder if orjson is not None else "json"

    @staticmethod
    def _wrap_stream(stream):
        """Reopen a stream in UTF-8 text mode."""
        if hasattr(stream, "buffer"):
            return io.TextIOWrapper(stream.buffer, encoding="utf-8")
        if hasattr(stream, "readable"):
            return io.TextIOWrapper(stream, encoding="utf-8")
        raise TypeError(
            f"Cannot wrap {stream!r} as UTF-8: it has neither .buffer nor "
            f".readable, and an unwrapped stream would mis-encode every tuple."
        )

    def read_message(self):
        """Read one complete multi-lang message.

        :returns: a ``dict`` (a command) or a ``list`` (task IDs)
        :raises StormWentAwayError: if Storm closed the stream
        """
        message = []
        with self._reader_lock:
            while True:
                line = self.input_stream.readline()
                if not line:
                    raise StormWentAwayError()
                line = line.rstrip("\n")
                if line == "end":
                    break
                if line == "":
                    # Storm emits stray blank lines; log periodically rather
                    # than per line.
                    self._blank_lines_read += 1
                    if self._blank_lines_read % 1000 == 0:
                        log.warning(
                            "Read %d blank lines from Storm",
                            self._blank_lines_read,
                        )
                    continue
                message.append(line)
        return _loads("\n".join(message), self._encoder)

    def serialize_dict(self, msg_dict):
        """Serialize a message to the multi-lang wire format."""
        serialized = _dumps(_replace_out_of_range(msg_dict), self._encoder)
        return f"{serialized}\nend\n"

    def send_message(self, msg_dict):
        """Write a message to Storm.

        :raises StormWentAwayError: if the pipe is closed
        """
        serialized = self.serialize_dict(msg_dict)
        with self._writer_lock:
            try:
                self.output_stream.flush()
                self.output_stream.write(serialized)
                self.output_stream.flush()
            except IOError as e:
                raise StormWentAwayError() from e
