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


class ObjectOnlyJSONParser(JSONParser):
    # Body hamesha object {...} honi chahiye, aur koi key do baar nahi
    def parse(self, stream, media_type=None, parser_context=None):
        raw = stream.read()
        try:
            json.loads(raw, object_pairs_hook=_no_duplicate_keys)
        except DuplicateKeyError as exc:
            raise ParseError(f"Duplicate key '{exc.args[0]}' in JSON. Send each field only once.")
        except ValueError:
            pass    # baaki galat JSON ka error neeche wala parent khud dega
        data = super().parse(io.BytesIO(raw), media_type, parser_context)
        if not isinstance(data, dict):
            raise ParseError('Send a JSON object, for example {"key": "value"}.')
        return data