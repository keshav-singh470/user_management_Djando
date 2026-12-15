import logging

from django.conf import settings
from django.db import DataError, IntegrityError
from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler
from django.core.exceptions import ValidationError as DjangoValidationError

logger = logging.getLogger(__name__)


class APIError(exceptions.APIException):
    """Use in views: raise APIError('Project is already active', status_code=400)"""
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = 'The request could not be completed.'
    default_code = 'api_error'

    # `hint` is still accepted so old calls like APIError(..., hint='...') do not break,
    # but it is ignored and never sent in the response.
    def __init__(self, message=None, status_code=None, hint=None):
        super().__init__(message)
        if status_code:
            self.status_code = status_code


def _text(detail):
    if isinstance(detail, dict):
        detail = detail.get('detail', detail)
    return str(detail)

def _first_error(errors):
    """Nested dict/list me se pehla readable error message nikalta hai."""
    if isinstance(errors, dict):
        for value in errors.values():
            found = _first_error(value)
            if found:
                return found
    elif isinstance(errors, (list, tuple)):
        for item in errors:
            found = _first_error(item)
            if found:
                return found
    elif errors:
        return str(errors)
    return None


def custom_exception_handler(exc, context):
    view = context.get('view')
    request = context.get('request')
    view_name = view.__class__.__name__ if view else ''
    method = request.method if request else ''

    response = exception_handler(exc, context)

    # ---- Not handled by DRF: database error or code bug ----
    if response is None:
         
        if isinstance(exc, (DataError, RecursionError)):
            return Response({
                'success': False, 'status_code': 400,
                'message': 'The request has invalid characters or invalid data. Check what you sent.',
            }, status=status.HTTP_400_BAD_REQUEST)
        if isinstance(exc, IntegrityError):
            return Response({
                'success': False, 'status_code': 409,
                'message': 'This data conflicts with an existing record.',
            }, status=status.HTTP_409_CONFLICT)
        logger.error('Unhandled error in %s', view_name, exc_info=exc)
        body = {
            'success': False, 'status_code': 500,
            'message': 'Something went wrong on the server.',
        }
        if settings.DEBUG:
            body['debug'] = f'{type(exc).__name__}: {exc}'   # only visible locally
        return Response(body, status=500)

    code = response.status_code
    original = response.data
    body = {'success': False, 'status_code': code}

    if isinstance(exc, exceptions.ParseError):
        body['message'] = 'The request body could not be read. Send valid JSON.'

    elif isinstance(exc, exceptions.ValidationError):
        errors = original if isinstance(original, dict) else {'non_field_errors': original}
        body['message'] = _first_error(errors) or 'Validation failed.'
        body['errors'] = errors

    elif code == 401:
        err_code = original.get('code') if isinstance(original, dict) else None
        if isinstance(exc, exceptions.NotAuthenticated):
            body['message'] = 'Authentication required.'
        elif err_code == 'token_not_valid':
            body['message'] = 'Your access token is invalid or has expired.'
        else:
            body['message'] = _text(original)

    elif code == 403:
        body['message'] = _text(original)

    elif code == 404:
        body['message'] = _text(original)

    elif code == 405:
        body['message'] = f'{method} is not allowed on this URL.'

    elif code == 415:
        body['message'] = 'Unsupported content type.'

    elif code == 429:
        wait = getattr(exc, 'wait', None)
        body['message'] = (f'Too many requests. Try again after {int(wait)} seconds.'
                           if wait else 'Too many requests. Try again later.')

    else:                      # APIError (already active, invalid OTP, etc.)
        body['message'] = _text(original)

    response.data = body
    return response