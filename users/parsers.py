import io
import json

from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


class DuplicateKeyError(ValueError):
    pass


def _no_duplicate_keys(pairs):
    # JSON object ki har key sirf ek baar honi chahiye
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise DuplicateKeyError(key)
        seen[key] = value
    return seen


def _has_null_char(value):
    # Kisi bhi level par \u0000 ho to True (nested object/list me bhi)
    if isinstance(value, str):
        return '\x00' in value
    if isinstance(value, dict):
        return any(_has_null_char(k) or _has_null_char(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_null_char(v) for v in value)
    return False


class ObjectOnlyJSONParser(JSONParser):
    # Body hamesha object {...} ho, koi key do baar na aaye, aur null character na ho
    def parse(self, stream, media_type=None, parser_context=None):
        raw = stream.read()
        try:
            json.loads(raw, object_pairs_hook=_no_duplicate_keys)
        except DuplicateKeyError as exc:
            raise ParseError(f"Duplicate key '{exc.args[0]}' in JSON. Send each field only once.")
        except ValueError:
            pass    # galat JSON ka error neeche wala parent parser khud dega
        data = super().parse(io.BytesIO(raw), media_type, parser_context)
        if not isinstance(data, dict):
            raise ParseError('Send a JSON object, for example {"key": "value"}.')
        if _has_null_char(data):
            raise ParseError('Text cannot contain the null character.')
        return data