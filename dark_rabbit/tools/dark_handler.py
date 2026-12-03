import collections
import inspect
import json


def dark_rabbit_handler(name, correlation_id_path=None):
    """Mark specified method ad capable of handling dark rabbit events

    :param str name: human-readable name of the handler
    :param str correlation_id_path: dot-separated path (for example
        ``payload.id``) to the value in the message body, that have to be
        used as correlation ID of the event when message properties do not
        provide one. Expects the body to be a JSON object; for any other
        body the event is stored without correlation ID.
    """

    def wrapper(fn):
        # TODO: Check signature
        fn.__dark_rabbit_handler_name__ = name
        fn.__dark_rabbit_correlation_id_path__ = correlation_id_path
        return fn

    return wrapper


def extract_correlation_id(body, path):
    """Find correlation ID in JSON body of the message by dot-separated path.

    Runs before the event is stored, so it never raises: body that is not
    JSON, missing key or non-scalar value just mean there is no correlation ID.

    :return str|None: correlation ID or None if it cannot be found
    """
    try:
        value = json.loads(body)
    except (TypeError, ValueError):
        return None
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    # bool is subclass of int, but True/False is not an identifier
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value) or None


def is_dark_rabbit_handler(func):
    """Check if method (func) is handler for Dark Rabbit Events"""
    if not callable(func):
        return False
    if hasattr(func, "__dark_rabbit_handler_name__"):
        return True
    return False


DarkHandler = collections.namedtuple("DarkHandler", ["method_name", "name"])


def find_dark_rabbit_handlers(cls):
    for method_name, __ in inspect.getmembers(cls, is_dark_rabbit_handler):
        handler_name = getattr(cls, method_name).__dark_rabbit_handler_name__
        yield DarkHandler(method_name, handler_name)
