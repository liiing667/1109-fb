import abc
import functools
import logging
import typing as t
from enum import Enum

from connexion import utils
from connexion.context import operation
from connexion.datastructures import NoContent
from connexion.exceptions import NonConformingResponseHeaders, NotAcceptableProblem
from connexion.frameworks.abstract import Framework
from connexion.lifecycle import ConnexionResponse

logger = logging.getLogger(__name__)


class BaseResponseDecorator:
    def __init__(self, *, framework: t.Type[Framework], jsonifier):
        self.framework = framework
        self.jsonifier = jsonifier

    @abc.abstractmethod
    def __call__(self, function: t.Callable) -> t.Callable:
        raise NotImplementedError

    def build_framework_response(self, handler_response, *, request=None):
        data, status_code, headers = self._unpack_handler_response(handler_response)
        headers = headers or {}
        status_code = status_code or self._infer_status_code(data)

        if status_code in (204, 304) or status_code < 200:
            # These status codes must not carry a response body. Avoid serializing the data
            # altogether, and do not add a Content-Type header that would describe a body that
            # is not sent.
            data = None
            content_type = None
        else:
            content_type = self._infer_content_type(
                data, headers, status_code=status_code, request=request
            )

        if not self.framework.is_framework_response(data):
            data = self._serialize_data(data, content_type=content_type)
            headers = self._update_headers(headers, content_type=content_type)
        return self.framework.build_response(
            data, content_type=content_type, status_code=status_code, headers=headers
        )

    @staticmethod
    def _get_accept_header(request: t.Any) -> t.Optional[str]:
        if request is not None:
            headers = getattr(request, "headers", None)
            if headers is not None:
                try:
                    accept = headers.get("accept")
                except (AttributeError, TypeError):
                    accept = None
                if accept is not None:
                    return accept

        # Fall back to the request from the Connexion context. This is mainly useful when the
        # decorator is used without going through the regular decorator stack.
        try:
            from connexion.context import request as context_request

            return context_request.headers.get("accept")
        except Exception:
            return None

    @staticmethod
    def _available_content_types(status_code: t.Optional[int]) -> t.List[str]:
        content_types: t.Any = None
        try:
            get_content_types = getattr(operation, "get_content_types", None)
            if callable(get_content_types):
                resolved_content_types = get_content_types(status_code)
                if isinstance(resolved_content_types, (list, tuple)):
                    content_types = resolved_content_types
        except Exception:
            pass

        if content_types is None:
            try:
                content_types = operation.produces
            except Exception:
                content_types = []

        try:
            return [content_type for content_type in content_types if isinstance(content_type, str)]
        except TypeError:
            return []

    @staticmethod
    def _is_acceptable(content_type: str, accept: t.Optional[str]) -> bool:
        match = utils.match_accept_header([content_type], accept)
        return match is not utils._NO_ACCEPTABLE_TYPE

    @staticmethod
    def _raise_not_acceptable(accept: str, available: t.Iterable[str]) -> None:
        available = list(available)
        if available:
            detail = (
                f"None of the available response content types ({', '.join(available)}) "
                f"is acceptable according to the Accept header ({accept})."
            )
        else:
            detail = (
                f"No response content type is available that satisfies the Accept header "
                f"({accept})."
            )
        raise NotAcceptableProblem(detail=detail)

    @staticmethod
    def _allows_accept(content_type: str, accept: t.Optional[str]) -> bool:
        return BaseResponseDecorator._is_acceptable(content_type, accept)

    @classmethod
    def _infer_content_type(
        cls,
        data: t.Any,
        headers: dict,
        *,
        status_code: t.Optional[int] = None,
        request: t.Any = None,
    ) -> t.Optional[str]:
        """Infer the response content type from the returned data, headers and operation spec.

        :param data: Response data
        :param headers: Headers returned by the handler.
        :param status_code: Status code returned by the handler.
        :param request: Request that resulted in this response.

        :return: Inferred content type

        :raises: NonConformingResponseHeaders if content type cannot be deducted.
        """
        content_type = utils.extract_content_type(headers)
        accept = cls._get_accept_header(request)
        available_content_types = cls._available_content_types(status_code)

        if content_type:
            if available_content_types and not any(
                utils.media_type_matches(content_type, available_content_type)
                for available_content_type in available_content_types
            ):
                expected_content_types = available_content_types
                raise NonConformingResponseHeaders(
                    f"Returned content type ({content_type}) is not defined in operation spec "
                    f"({expected_content_types})."
                )
            if not cls._allows_accept(content_type, accept):
                cls._raise_not_acceptable(
                    t.cast(str, accept), available_content_types or [content_type]
                )
            return content_type

        if data is None or data is NoContent:
            # No body means no content type is needed.
            return None

        if not available_content_types:
            if isinstance(data, (bytes, bytearray)) or utils.is_streaming(data):
                default_content_type = "application/octet-stream"
            else:
                # TODO: don't default
                default_content_type = "application/json"
            if not cls._allows_accept(default_content_type, accept):
                cls._raise_not_acceptable(t.cast(str, accept), [default_content_type])
            return default_content_type

        acceptable_content_types = utils.get_acceptable_content_types(
            available_content_types, accept
        )
        if acceptable_content_types is not None and not acceptable_content_types:
            cls._raise_not_acceptable(t.cast(str, accept), available_content_types)

        if acceptable_content_types:
            if len(acceptable_content_types) == 1:
                return acceptable_content_types[0]

            # Only use the first content type if the client explicitly selected a media range.
            # If the client only used a wildcard, let the returned data decide between the
            # acceptable content types below.
            accepted_by_explicit_range = any(
                media_range != "*/*"
                and any(
                    utils.media_type_matches(media_range, content_type)
                    or utils.media_type_matches(content_type, media_range)
                    for content_type in acceptable_content_types
                )
                for media_range, _quality in utils.parse_accept_header(accept)
            )
            if accepted_by_explicit_range:
                return acceptable_content_types[0]

        # If the client only used a wildcard, or its explicit ranges do not match any available
        # content type, infer the content type from the returned data.
        inferred_content_types = (
            acceptable_content_types
            if acceptable_content_types is not None
            else available_content_types
        )

        if len(inferred_content_types) == 1:
            return inferred_content_types[0]

        if isinstance(data, str):
            for available_content_type in inferred_content_types:
                if "text/plain" in available_content_type:
                    return available_content_type
        elif isinstance(data, bytes) or utils.is_streaming(data):
            for available_content_type in inferred_content_types:
                if "application/octet-stream" in available_content_type:
                    return available_content_type
        else:
            for available_content_type in inferred_content_types:
                if utils.is_json_mimetype(
                    utils.normalize_mime_type(available_content_type)
                ):
                    return available_content_type

        raise NonConformingResponseHeaders(
            "Multiple response content types are defined in the operation spec, but "
            "the handler response did not specify which one to return."
        )

    def _serialize_data(self, data: t.Any, *, content_type: str) -> t.Any:
        """Serialize the data based on the content type."""
        if data is None or data is NoContent:
            return None
        if utils.is_streaming(data):
            # Streaming responses are sent as-is. Serializing them here would buffer the entire
            # response, which defeats the purpose of streaming.
            return data
        # TODO: encode responses
        mime_type, _ = utils.split_content_type(content_type)
        if utils.is_json_mimetype(mime_type):
            return self.jsonifier.dumps(data)
        if not isinstance(data, (str, bytes, bytearray)):
            return str(data)
        return data

    @staticmethod
    def _infer_status_code(data: t.Any) -> int:
        """Infer the status code from the returned data."""
        if data is None or data is NoContent:
            return 204
        return 200

    @staticmethod
    def _update_headers(
        headers: t.Dict[str, str], *, content_type: str
    ) -> t.Dict[str, str]:
        # Check if Content-Type is in headers, taking into account case-insensitivity
        for key, value in headers.items():
            if key.lower() == "content-type":
                return headers

        if content_type:
            headers["Content-Type"] = content_type
        return headers

    @staticmethod
    def _unpack_handler_response(
        handler_response: t.Union[str, bytes, dict, list, tuple],
    ) -> t.Tuple[t.Union[str, bytes, dict, list, None], t.Optional[int], dict]:
        """Unpack the handler response into data, status_code and headers.

        :param handler_response: The response returned from the handler function if it was not a
            response class.

        :return: A tuple of data, status_code and headers
        """
        data, status_code, headers = None, None, {}

        if not isinstance(handler_response, tuple):
            data = handler_response

        elif len(handler_response) == 1:
            (data,) = handler_response

        elif len(handler_response) == 2:
            data, status_code_or_headers = handler_response
            if isinstance(status_code_or_headers, int):
                # Extra int call because of int subclasses such as http.HTTPStatus (IntEnum)
                status_code = int(status_code_or_headers)
            elif isinstance(status_code_or_headers, Enum) and isinstance(
                status_code_or_headers.value, int
            ):
                status_code = status_code_or_headers.value
            else:
                headers = status_code_or_headers

        elif len(handler_response) == 3:
            data, status_code, headers = handler_response

        else:
            raise TypeError(
                "The view function did not return a valid response tuple."
                " The tuple must have the form (body), (body, status, headers),"
                " (body, status), or (body, headers)."
            )

        return data, status_code, headers


class SyncResponseDecorator(BaseResponseDecorator):
    def __call__(self, function: t.Callable) -> t.Callable:
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            """
            This method converts a handler response to a framework response.
            The handler response can be a ConnexionResponse, a framework response, a tuple or an
            object.
            """
            handler_response = function(*args, **kwargs)
            if self.framework.is_framework_response(handler_response):
                return handler_response
            elif isinstance(handler_response, ConnexionResponse):
                return self.framework.connexion_to_framework_response(handler_response)
            else:
                request = args[0] if args else None
                return self.build_framework_response(handler_response, request=request)

        return wrapper


class AsyncResponseDecorator(BaseResponseDecorator):
    def __call__(self, function: t.Callable) -> t.Callable:
        @functools.wraps(function)
        async def wrapper(*args, **kwargs):
            """
            This method converts a handler response to a framework response.
            The handler response can be a ConnexionResponse, a framework response, a tuple or an
            object.
            """
            handler_response = await function(*args, **kwargs)
            if self.framework.is_framework_response(handler_response):
                return handler_response
            elif isinstance(handler_response, ConnexionResponse):
                return self.framework.connexion_to_framework_response(handler_response)
            else:
                request = args[0] if args else None
                return self.build_framework_response(handler_response, request=request)

        return wrapper


class NoResponseDecorator(BaseResponseDecorator):
    """Dummy decorator to skip response serialization."""

    def __call__(self, function: t.Callable) -> t.Callable:
        return lambda request: function(request)
