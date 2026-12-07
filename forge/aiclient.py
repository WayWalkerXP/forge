"""Talking to an OpenAI-compatible inference endpoint.

Two operations, which is all this needs:

*   ``GET /v1/models`` - what the server will answer about, used by the
    settings screen to fill the model list and, incidentally, as the one honest
    test of whether the endpoint and the key work at all.
*   ``POST /v1/chat/completions`` - one audiobook, one request.

Nothing here knows what llama.cpp, Ollama, LM Studio or OpenAI are.  They
differ in which optional parts of the protocol they implement, not in the parts
forge uses, and the one real difference - whether the server can enforce a JSON
schema - is negotiated once per client rather than configured.

Base URLs are normalised rather than trusted.  Users paste whatever the server
printed at startup: ``http://box:8080``, ``http://box:8080/v1``,
``http://box:8080/v1/`` and ``http://box:8080/v1/chat/completions`` are all the
same endpoint, and the first three concatenated naively give
``/v1/v1/chat/completions``, which 404s with a message that explains nothing.

Every failure arrives as a typed error carrying a sentence a user can act on,
and :attr:`AiError.systemic` says whether sending the next request could
possibly go any better.  A bad API key is the same answer 200 times; an unlucky
timeout on one book is not.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

import requests

from .errors import ForgeError

LOGGER = logging.getLogger(__name__)

#: Long enough for a small model on a CPU to finish a single short completion,
#: short enough that a wedged server does not hold a review session hostage.
#: Finite, above all: the default in ``requests`` is to wait forever.
DEFAULT_TIMEOUT = 120.0
#: Listing models is a database read on every server there is.
MODELS_TIMEOUT = 20.0

#: How much output one answer is allowed.  Five short fields need a couple of
#: hundred tokens, so this looks absurdly generous - and 1024 was not enough.
#: A model that thinks before it answers spends that budget on reasoning the
#: server returns in a separate `reasoning_content` field, and the answer is
#: then truncated after `{"fields": {"title` with 1024 tokens reported used
#: and sixty characters of content.  This is headroom for the thinking, not
#: room for a longer answer, and it is forge's choice rather than a setting:
#: a user who could lower it would eventually lower it into that failure.
MAX_OUTPUT_TOKENS = 8192

#: A path segment that already names an API version.
_VERSION_SEGMENT = re.compile(r"^v\d+(?:beta\d*)?$", re.IGNORECASE)

#: Paths a user may paste because it is what their server logged.
_TRAILING_ENDPOINTS = ("/chat/completions", "/completions", "/models", "/chat")

#: How the response contract is asked for, strongest first.  Negotiated down
#: once per client when the server rejects one, and then left alone: trying the
#: strongest form again for every book would be a retry loop wearing a hat.
SCHEMA_MODE = "json_schema"
OBJECT_MODE = "json_object"
PROMPT_MODE = "prompt-only"
_MODES = (SCHEMA_MODE, OBJECT_MODE, PROMPT_MODE)


class AiError(ForgeError):
    """An inference request failed.

    Not a :class:`~forge.errors.BookError`: these do not arise while converting
    a book, and the queue decides for itself which ones end it.
    """

    #: True when every later request would fail the same way.
    systemic = False


class AiConfigurationError(AiError):
    """AI is off, or there is nothing configured to send a request to."""

    systemic = True


class AiConnectionError(AiError):
    """The server could not be reached at all."""

    systemic = True


class AiTimeoutError(AiError):
    """The server took longer than the timeout.

    Not systemic: a long first request is usually a model being loaded, and the
    second one often lands.
    """


class AiAuthError(AiError):
    """The endpoint rejected the API key, or wanted one that was not sent."""

    systemic = True


class AiModelError(AiError):
    """The configured model is not one this endpoint serves."""

    systemic = True


class AiServerError(AiError):
    """The server answered with an error of its own."""


class AiResponseError(AiError):
    """The answer was not something forge could parse and trust."""


def normalize_base_url(url: str) -> str:
    """Return *url* as a base that ``/models`` can be appended to.

    Accepts what servers print and what users paste::

        http://box:8080                        -> http://box:8080/v1
        http://box:8080/                       -> http://box:8080/v1
        http://box:8080/v1                     -> http://box:8080/v1
        http://box:8080/v1/chat/completions    -> http://box:8080/v1
        http://box:8080/api/v1                 -> http://box:8080/api/v1
        box:8080                               -> ConfigurationError

    A path that already ends in a version segment is left alone, because
    plenty of servers sit behind a prefix (``/api/v1``, ``/openai/v1``) and
    appending another ``/v1`` would be forge second-guessing a working URL.
    """

    text = (url or "").strip()
    if not text:
        raise AiConfigurationError("no API base URL is configured")

    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise AiConfigurationError(
            f"the API base URL must start with http:// or https://, not {text!r}"
        )
    if not parts.netloc:
        raise AiConfigurationError(f"the API base URL has no host in it: {text!r}")

    path = parts.path
    lowered = path.rstrip("/").lower()
    for suffix in _TRAILING_ENDPOINTS:
        if lowered.endswith(suffix):
            path = path.rstrip("/")[: -len(suffix)]
            break
    path = path.rstrip("/")

    segments = [segment for segment in path.split("/") if segment]
    if not segments or not _VERSION_SEGMENT.match(segments[-1]):
        segments.append("v1")
    path = "/" + "/".join(segments)

    # Query and fragment dropped: neither belongs in a base URL, and carrying
    # one into every request is how a stray "?key=..." ends up in a log.
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def endpoint_label(url: str) -> str:
    """The endpoint as it is safe to write into the audit trail.

    Scheme, host, port and path - never userinfo, never a query string.  A URL
    in the form ``https://user:secret@host/v1`` is a credential, and this table
    is read by ``forge history``-shaped tooling and by whoever is debugging it
    next.
    """

    try:
        parts = urlsplit(normalize_base_url(url))
    except AiError:
        return ""
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


@dataclass(frozen=True)
class ChatReply:
    """One completion, and what forge had to settle for to get it."""

    text: str
    model: str
    mode: str


class AiClient:
    """An OpenAI-compatible endpoint, as far as forge needs one.

    The API key is held for the life of the client and never logged, never put
    in an exception message, and never written to the database.  Errors name
    the endpoint, which is not a secret, and say "the key was rejected", which
    is the actionable part.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        session: Any | None = None,
        mode: str = SCHEMA_MODE,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self._api_key = (api_key or "").strip() or None
        self.timeout = timeout
        self._session = session if session is not None else requests.Session()
        self._owns_session = session is None
        if mode not in _MODES:
            raise ValueError(f"unknown response mode {mode!r}")
        #: The strongest response contract this server has not refused yet.
        self.mode = mode

    # ------------------------------------------------------------- plumbing #

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "AiClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def authenticated(self) -> bool:
        return self._api_key is not None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = self._url(path)
        try:
            # verify is left at its default on purpose: a setting that turns
            # certificate checking off is a setting somebody eventually turns
            # off for the wrong endpoint.
            response = self._session.request(
                method,
                url,
                headers=self._headers(),
                json=dict(payload) if payload is not None else None,
                timeout=timeout or self.timeout,
            )
        except requests.Timeout as exc:
            raise AiTimeoutError(
                f"the inference server at {self.base_url} did not answer within "
                f"{timeout or self.timeout:.0f}s"
            ) from exc
        except requests.RequestException as exc:
            raise AiConnectionError(
                f"could not reach the inference server at {self.base_url}: {exc}"
            ) from exc

        self._check_status(response)
        try:
            return response.json()
        except ValueError as exc:
            raise AiResponseError(
                f"{self.base_url} answered with something that is not JSON: {exc}"
            ) from exc

    def _check_status(self, response: Any) -> None:
        status = response.status_code
        if status < 400:
            return
        detail = _error_detail(response)

        if status in (401, 403):
            raise AiAuthError(
                "the inference server rejected the API key"
                if self.authenticated
                else f"the inference server at {self.base_url} requires an API key"
                + (f" ({detail})" if detail else "")
            )
        if status == 404:
            raise AiConfigurationError(
                f"{self.base_url} has no OpenAI-compatible endpoint there "
                f"(404). Check the base URL - it should be the part before "
                f"/chat/completions."
            )
        if status == 429:
            raise AiServerError(
                f"the inference server is rate limiting forge (429)"
                + (f": {detail}" if detail else "")
            )
        if status >= 500:
            raise AiServerError(
                f"the inference server returned {status}" + (f": {detail}" if detail else "")
            )
        raise AiServerError(
            f"the inference server refused the request ({status})"
            + (f": {detail}" if detail else "")
        )

    # --------------------------------------------------------------- models #

    def models(self) -> list[str]:
        """Every model id the endpoint lists, sorted.

        An endpoint that answers with an empty list is not an error - it is a
        server with no model loaded - so the empty list is returned and the
        settings screen says so.
        """

        payload = self._request("GET", "models", timeout=MODELS_TIMEOUT)
        data = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(data, list):
            raise AiResponseError(
                f"{self.base_url}/models did not answer with a list of models"
            )
        ids: list[str] = []
        for item in data:
            name = item.get("id") if isinstance(item, dict) else item
            if isinstance(name, str) and name.strip():
                ids.append(name.strip())
        return sorted(set(ids))

    # ----------------------------------------------------------- completions #

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        model: str,
        schema: Mapping[str, Any] | None = None,
        schema_name: str = "response",
        max_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> ChatReply:
        """One completion, asking for JSON as firmly as the server allows.

        The request parameters are forge's, not the user's: temperature zero
        because this is a transformation and not a brainstorm, and a token
        ceiling because a model that starts writing an essay should stop rather
        than run the clock out.

        Structured output is negotiated downwards at most twice per client, and
        then the weaker form is remembered.  Three attempts for the first book
        of a run and one for every book after it; nothing here loops.
        """

        if not model.strip():
            raise AiConfigurationError("no model is selected")

        attempts = _MODES[_MODES.index(self.mode) :] if schema else (PROMPT_MODE,)
        last: AiError | None = None

        for mode in attempts:
            payload: dict[str, Any] = {
                "model": model,
                "messages": [dict(message) for message in messages],
                "temperature": 0,
                "max_tokens": max_tokens,
                "stream": False,
            }
            if mode == SCHEMA_MODE and schema is not None:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": dict(schema),
                    },
                }
            elif mode == OBJECT_MODE:
                payload["response_format"] = {"type": "json_object"}

            try:
                body = self._request("POST", "chat/completions", payload=payload)
            except AiServerError as exc:
                # Only a refusal of the request shape is worth stepping down
                # for.  A 500 or a rate limit says nothing about whether this
                # server understands json_schema.
                if mode == PROMPT_MODE or not _looks_like_a_format_refusal(exc):
                    raise
                LOGGER.info(
                    "%s would not accept response_format %s; falling back", self.base_url, mode
                )
                last = exc
                continue

            if mode != self.mode:
                LOGGER.info("using response mode %s for %s", mode, self.base_url)
                self.mode = mode
            return ChatReply(text=_content_of(body), model=_model_of(body, model), mode=mode)

        assert last is not None  # the loop either returns or raises
        raise last


def _error_detail(response: Any) -> str:
    """The server's own complaint, trimmed to something printable."""

    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("type")
            if isinstance(message, str):
                return message.strip()[:300]
        if isinstance(error, str):
            return error.strip()[:300]
        for key in ("message", "detail"):
            if isinstance(body.get(key), str):
                return str(body[key]).strip()[:300]
    text = getattr(response, "text", "") or ""
    return " ".join(text.split())[:300]


_FORMAT_WORDS = (
    "response_format",
    "json_schema",
    "json schema",
    "structured output",
    "guided",
    "grammar",
    "not supported",
    "unsupported",
    "unknown field",
    "invalid_request_error",
)


def _looks_like_a_format_refusal(exc: AiError) -> bool:
    """True when a 4xx reads like "I do not do structured output".

    Matched on the server's words rather than on a status code, because they
    all choose a different code for it: llama.cpp 400s, some proxies 422, one
    returns 500 with a perfectly clear message.
    """

    text = str(exc).casefold()
    return any(word in text for word in _FORMAT_WORDS)


def _content_of(body: Any) -> str:
    """The assistant text out of a chat completion, or a clear error."""

    if not isinstance(body, dict):
        raise AiResponseError("the inference server did not return a completion object")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AiResponseError("the inference server returned no choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise AiResponseError("the inference server returned a malformed choice")

    # Checked before the content, not only when the content is empty.  A
    # truncated answer usually *has* content - a JSON object that stops in the
    # middle of a key - and reporting that as malformed JSON sends whoever
    # reads it looking for a broken model instead of a token budget.
    if first.get("finish_reason") == "length":
        raise AiResponseError(
            "the model ran out of output tokens before finishing its answer"
        )

    message = first.get("message")
    content: Any = None
    if isinstance(message, dict):
        content = message.get("content")
    if content is None:
        # Some servers answer a chat request in the legacy completion shape.
        content = first.get("text")
    if isinstance(content, list):
        # The multi-part content form: {"type": "text", "text": "..."}.
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text")
        ]
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise AiResponseError("the inference server returned an empty answer")
    return content


def _model_of(body: Any, fallback: str) -> str:
    name = body.get("model") if isinstance(body, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else fallback


def json_payload(text: str) -> Any:
    """Parse *text* as JSON, tolerating the wrappers models put around it.

    A fenced block or a sentence of preamble is not malformed JSON, it is JSON
    with something in front of it, and refusing the whole answer over that
    would make every endpoint without schema enforcement unusable.  Anything
    beyond that - truncation, two objects, prose instead of an answer - is a
    failure and is reported as one.
    """

    body = (text or "").strip()
    if not body:
        raise AiResponseError("the model returned nothing")

    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", body)
        if "```" in body:
            body = body[: body.index("```")]
        body = body.strip()

    try:
        return json.loads(body)
    except ValueError:
        pass

    # The first balanced {...} run, which is what a model that said "Sure!"
    # first leaves behind.
    start = body.find("{")
    if start != -1:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(body)):
            char = body[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(body[start : index + 1])
                    except ValueError:
                        break
    raise AiResponseError("the model's answer was not valid JSON")
