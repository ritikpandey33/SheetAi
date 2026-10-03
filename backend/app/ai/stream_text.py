"""
The answer text of a planner reply, decoded while the reply is still arriving.

The planner's reply is a JSON envelope — {"explanation": "...", "actions": [...]}
— so the raw token stream is not something a person should see. What they
should see, token by token, is the `explanation` string inside it. This finds
that string and decodes it incrementally, escapes included, without waiting
for the JSON to close.

It is display only. The text the user is left with is always the final,
parsed and server-checked explanation (the `done` event replaces whatever was
streamed), so a mis-decoded fragment can at worst flicker, never stick.
"""
import re

_KEY = re.compile(r'"explanation"\s*:\s*"')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", '"': '"', "\\": "\\", "/": "/"}


class ExplanationStream:
    """Feed raw model output chunks; get back the newly decoded answer text.

    A reply that does not start like JSON (the planner's retry runs without
    JSON mode, and the model may answer in plain prose) is passed through as
    it comes.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._mode: str | None = None  # None until the first visible char: "json" | "prose"
        self._pos: int | None = None   # where decoding resumes inside the string
        self._closed = False

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk
        if self._mode is None:
            visible = self._buf.lstrip()
            if not visible:
                return ""
            # "`" covers a ```json fence around the object.
            self._mode = "json" if visible[0] in "{`" else "prose"
            if self._mode == "prose":
                return visible
        if self._mode == "prose":
            return chunk
        if self._closed:
            return ""
        if self._pos is None:
            m = _KEY.search(self._buf)
            if not m:
                return ""
            self._pos = m.end()
        return self._decode()

    def _decode(self) -> str:
        b, i, out = self._buf, self._pos, []
        while i < len(b):
            c = b[i]
            if c == '"':
                self._closed = True
                i += 1
                break
            if c != "\\":
                out.append(c)
                i += 1
                continue
            if i + 1 >= len(b):
                break  # the escape's second half hasn't arrived
            e = b[i + 1]
            if e != "u":
                out.append(_ESCAPES.get(e, e))
                i += 2
                continue
            if i + 6 > len(b):
                break
            try:
                code = int(b[i + 2:i + 6], 16)
            except ValueError:
                i += 2
                continue
            if 0xD800 <= code < 0xDC00:
                # A surrogate pair (emoji and the like) is two \u escapes.
                if i + 12 > len(b):
                    break
                if b[i + 6:i + 8] == "\\u":
                    try:
                        low = int(b[i + 8:i + 12], 16)
                    except ValueError:
                        low = 0
                    if 0xDC00 <= low < 0xE000:
                        out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                        i += 12
                        continue
                i += 6  # a lone surrogate can't be shown; drop it
                continue
            out.append(chr(code))
            i += 6
        self._pos = i
        return "".join(out)
