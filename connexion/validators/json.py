import json
import logging
import typing as t

import jsonschema
from jsonschema import Draft4Validator, ValidationError
from starlette.types import Scope

from connexion.exceptions import BadRequestProblem, NonConformingResponseBody
from connexion.json_schema import (
    Draft4RequestValidator,
    Draft4ResponseValidator,
    format_error_with_path,
)
from connexion.validators import (
    AbstractRequestBodyValidator,
    AbstractResponseBodyValidator,
)

logger = logging.getLogger(__name__)


class JSONRequestBodyValidator(AbstractRequestBodyValidator):
    """Request body validator for json content types."""

    # Errors are formatted lazily and only until the configured request message
    # budget is reached. This keeps the response (and the work needed to build
    # it) bounded for very large, invalid batches.
    MAX_ERROR_MESSAGE_LENGTH: t.Optional[int] = None

    def __init__(
        self,
        *,
        schema: dict,
        required=False,
        nullable=False,
        encoding: str,
        strict_validation: bool,
        **kwargs,
    ) -> None:
        super().__init__(
            schema=schema,
            required=required,
            nullable=nullable,
            encoding=encoding,
            strict_validation=strict_validation,
        )

    @property
    def _validator(self):
        return Draft4RequestValidator(
            self._schema, format_checker=Draft4Validator.FORMAT_CHECKER
        )

    async def _parse(
        self, stream: t.AsyncGenerator[bytes, None], scope: Scope
    ) -> t.Any:
        bytes_body = b"".join([message async for message in stream])
        body = bytes_body.decode(self._encoding)

        if not body:
            return None

        try:
            return json.loads(body)
        except json.decoder.JSONDecodeError as e:
            raise BadRequestProblem(detail=str(e))

    @staticmethod
    def _first_duplicate(items: t.Sequence[t.Any]) -> t.Optional[t.Tuple[int, int]]:
        """Return the indexes of the first duplicate pair in ``items``.

        ``jsonschema`` reports a ``uniqueItems`` violation on the containing
        array, without pointing at the duplicate entries. Given that the error
        is about a relationship between two items, resolving the first pair
        makes the error actionable and, importantly, keeps its location stable
        when other rows are corrected.
        """
        seen: t.Dict[str, int] = {}
        for index, item in enumerate(items):
            try:
                key = json.dumps(
                    item,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    default=str,
                )
            except (TypeError, ValueError):  # pragma: no cover - defensive
                key = repr(item)
            previous = seen.get(key)
            if previous is not None:
                return previous, index
            seen[key] = index
        return None

    @classmethod
    def _format_error(
        cls, exception: ValidationError
    ) -> t.Tuple[t.Tuple[t.Any, ...], str]:
        """Format a validation error and return its (stable) location."""
        path = list(exception.path)
        message = exception.message
        duplicate_of = None

        if exception.validator == "uniqueItems" and isinstance(
            exception.instance, list
        ):
            duplicate_pair = getattr(exception, "duplicate_indexes", None)
            if duplicate_pair is None:
                duplicate_pair = cls._first_duplicate(exception.instance)
            if duplicate_pair is not None:
                duplicate_of, duplicate_index = duplicate_pair
                path.append(duplicate_index)
                # ``jsonschema`` includes a repr of the complete array in this
                # message. Large batches would otherwise waste the diagnostic
                # budget on one unreadable line.
                if len(message) > 512:
                    message = "Array has non-unique elements"

        error_path = ".".join(str(item) for item in path)
        error_path_msg = f" - '{error_path}'" if error_path else ""
        duplicate_msg = ""
        if duplicate_of is not None:
            duplicate_path = ".".join(
                str(item) for item in (*exception.path, duplicate_of)
            )
            duplicate_msg = f" (duplicate of item '{duplicate_path}')"
        detail = f"{message}{duplicate_msg}{error_path_msg}"

        return tuple(path), detail

    @staticmethod
    def _sort_key(location: t.Tuple[t.Any, ...]) -> t.Tuple[t.Any, ...]:
        """Sort errors by their location, keeping indexes in numeric order."""
        return tuple(
            (0, item) if isinstance(item, int) else (1, str(item)) for item in location
        )

    def _validate(self, body: t.Any) -> t.Optional[dict]:
        if not self._nullable and body is None:
            raise BadRequestProblem("Request body must not be empty")

        budget = self.MAX_ERROR_MESSAGE_LENGTH
        if budget is None:
            # Reuse the existing, configurable request message budget. This
            # applies to both the body replay chunks and the diagnostics built
            # while rejecting an oversized invalid batch.
            budget = self.MAX_MESSAGE_LENGTH
        if budget is not None:
            budget = max(0, budget)
        formatted_errors: t.List[t.Tuple[t.Tuple[t.Any, ...], str]] = []
        used = 0
        omitted = False

        for exception in self._validator.iter_errors(body):
            location, detail = self._format_error(exception)

            # Do not retain arbitrarily large messages from custom validators.
            if budget is not None:
                detail = detail[: max(0, budget)]

            addition = len(detail) + (1 if formatted_errors else 0)
            if budget is not None and (budget == 0 or used + addition > budget):
                if not formatted_errors:
                    # Still reject the request even if the configured budget
                    # is smaller than a single diagnostic.
                    formatted_errors.append((location, detail))
                omitted = True
                break

            formatted_errors.append((location, detail))
            used += addition

        if not formatted_errors:
            return None

        formatted_errors.sort(key=lambda item: self._sort_key(item[0]))
        detail = "\n".join(error for _, error in formatted_errors)

        if omitted:
            omitted_message = "\n... additional errors omitted"
            if budget is None or len(detail) + len(omitted_message) <= budget:
                detail += omitted_message
            elif budget >= len(omitted_message):
                detail = (
                    detail[: budget - len(omitted_message)].rstrip("\n")
                    + omitted_message
                )
            else:
                detail = detail[: max(0, budget)]

        logger.info(
            f"Validation error: {detail}",
            extra={"validator": "body"},
        )
        raise BadRequestProblem(detail=detail)


class DefaultsJSONRequestBodyValidator(JSONRequestBodyValidator):
    """Request body validator for json content types which fills in default values. This Validator
    intercepts the body, makes changes to it, and replays it for the next ASGI application.
    """

    MUTABLE_VALIDATION = True
    """This validator might mutate to the body."""

    @property
    def _validator(self):
        validator_cls = self.extend_with_set_default(Draft4RequestValidator)
        return validator_cls(
            self._schema, format_checker=Draft4Validator.FORMAT_CHECKER
        )

    # via https://python-jsonschema.readthedocs.io/
    @staticmethod
    def extend_with_set_default(validator_class):
        validate_properties = validator_class.VALIDATORS["properties"]

        def set_defaults(validator, properties, instance, schema):
            for property, subschema in properties.items():
                if "default" in subschema:
                    instance.setdefault(property, subschema["default"])

            yield from validate_properties(validator, properties, instance, schema)

        return jsonschema.validators.extend(
            validator_class, {"properties": set_defaults}
        )


class JSONResponseBodyValidator(AbstractResponseBodyValidator):
    """Response body validator for json content types."""

    @property
    def validator(self) -> Draft4Validator:
        return Draft4ResponseValidator(
            self._schema, format_checker=Draft4Validator.FORMAT_CHECKER
        )

    def _parse(self, stream: t.Generator[bytes, None, None]) -> t.Any:
        body = b"".join(stream).decode(self._encoding)

        if not body:
            return None

        try:
            return json.loads(body)
        except json.decoder.JSONDecodeError as e:
            raise NonConformingResponseBody(str(e))

    def _validate(self, body: dict):
        try:
            self.validator.validate(body)
        except ValidationError as exception:
            error_path_msg = format_error_with_path(exception=exception)
            logger.warning(
                f"Validation error: {exception.message}{error_path_msg}",
                extra={"validator": "body"},
            )
            raise NonConformingResponseBody(
                detail=f"Response body does not conform to specification. {exception.message}{error_path_msg}"
            )


class TextResponseBodyValidator(JSONResponseBodyValidator):
    def _parse(self, stream: t.Generator[bytes, None, None]) -> str:  # type: ignore
        body = b"".join(stream).decode(self._encoding)

        try:
            return json.loads(body)
        except json.decoder.JSONDecodeError:
            return body
