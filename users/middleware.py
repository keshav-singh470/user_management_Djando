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
        # Galat URL par HTML page ki jagah JSON
        if (response.status_code == 404 and request.path.startswith('/api/')
                and 'json' not in response.get('Content-Type', '')):
            return _error(404, f'URL {request.path} does not exist. Check the URL.')
        return response

    def process_exception(self, request, exception):
        if not request.path.startswith('/api/'):
            return None
        # Database jo value le hi nahi sakta, wo client ki galti hai
        if isinstance(exception, (DataError, RecursionError)):
            return _error(400, 'The request has invalid characters or invalid data. Check what you sent.')
        # Anjaan error: log mein poori detail, user ko saaf message
        logger.exception('API error on %s %s', request.method, request.path)
        return _error(500, 'Something went wrong on the server. Please try again.')