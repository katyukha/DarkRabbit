import inspect
import json
from collections.abc import Callable, Iterator
from typing import NamedTuple


def dark_rabbit_handler(
    name: str,
    correlation_id_path: str | None = None,
    app_id_path: str | None = None,
) -> Callable:
    """Mark specified method ad capable of handling dark rabbit events

    Paths are dot-separated (for example ``payload.id``) and expect the body
    to be a JSON object; for any other body the event is stored without the
    value. They are used only when message properties do not provide one.

    :param str name: human-readable name of the handler
    :param str correlation_id_path: path to the value in the message body,
        that have to be used as correlation ID of the event.
    :param str app_id_path: path to the value in the message body, that
        have to be used as app ID (the sender) of the event.
    """

    def wrapper(fn: Callable) -> Callable:
        # TODO: Check signature
        # mypy cannot type attributes added to a function object
        fn.__dark_rabbit_handler_name__ = name  # type: ignore[attr-defined]
        fn.__dark_rabbit_correlation_id_path__ = (  # type: ignore[attr-defined]
            correlation_id_path
        )
        fn.__dark_rabbit_app_id_path__ = app_id_path  # type: ignore[attr-defined]
        return fn

    return wrapper


def extract_body_value(body: str | bytes, path: str) -> str | None:
    """Find value in JSON body of the message by dot-separated path.

    Runs before the event is stored, so it never raises: body that is not
    JSON, missing key or non-scalar value just mean there is no value.

    :return str|None: value as string or None if it cannot be found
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


def is_dark_rabbit_handler(func: object) -> bool:
    """Check if method (func) is handler for Dark Rabbit Events"""
    if not callable(func):
        return False
    if hasattr(func, "__dark_rabbit_handler_name__"):
        return True
    return False


class DarkHandler(NamedTuple):
    method_name: str
    name: str


def find_dark_rabbit_handlers(cls: type) -> Iterator[DarkHandler]:
    for method_name, __ in inspect.getmembers(cls, is_dark_rabbit_handler):
        handler_name = getattr(cls, method_name).__dark_rabbit_handler_name__
        yield DarkHandler(method_name, handler_name)
