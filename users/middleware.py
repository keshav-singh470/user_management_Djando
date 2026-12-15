import logging

from django.db import DataError
from django.http import JsonResponse

logger = logging.getLogger(__name__)


def _error(status, message):
    return JsonResponse({'success': False, 'status_code': status, 'message': message}, status=status)


class ApiSafetyMiddleware:
    """API par HTML error page ya crash ki jagah JSON message do."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # /api/ par koi bhi error (403, 404, 405...) HTML me aaye to JSON bana do
        if (request.path.startswith('/api/') and response.status_code >= 400
                and 'json' not in response.get('Content-Type', '')):
            code = response.status_code
            if code == 404:
                message = f'URL {request.path} does not exist. Check the URL.'
            elif code == 405:
                message = f'{request.method} is not allowed on this URL.'
            elif code == 403:
                message = 'This request was blocked. Check that the URL and method are correct.'
            else:
                message = 'The request could not be completed.'
            return _error(code, message)
        return response

    def process_exception(self, request, exception):
        if not request.path.startswith('/api/'):
            return None
        # Database jo value le hi nahi sakta, wo client ki galti hai
        if isinstance(exception, (DataError, RecursionError)):
            return _error(400, 'The request has invalid characters or invalid data. Check what you sent.')
        logger.exception('API error on %s %s', request.method, request.path)
        return _error(500, 'Something went wrong on the server. Please try again.')