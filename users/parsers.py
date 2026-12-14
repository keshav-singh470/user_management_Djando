from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


class ObjectOnlyJSONParser(JSONParser):
    # Body hamesha object {...} honi chahiye, array aaye to 400
    def parse(self, stream, media_type=None, parser_context=None):
        data = super().parse(stream, media_type, parser_context)
        if not isinstance(data, dict):
            raise ParseError('Send a JSON object, for example {"key": "value"}.')
        return data