import json
import time

from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    DefaultHttpxClient,
    OpenAI,
)

from baseagent.kernel.errors import (
    ModelTimeoutError,
    ResponseParseError,
    TransientError,
)

from ._common import default_timeout, generation_params, http_error, positive_seconds, without_provider_blocks
from .reservation import ReservationUnavailable, TokenReservation, request_digest
from .response import ModelResponse, TokenUsage


HARNESS_NOTICE = "[Notice from the agent harness]\n"


def single_system(messages):
    """Messages with exactly one leading system message, for chat templates that reject others.

    Leading system messages are joined into the first. A system message later in the conversation
    (a harness notice) is sent as a user message marked as coming from the harness. Returns the same
    list when there is nothing to change.
    """
    if not isinstance(messages, list):
        return messages
    lead = 0
    while lead < len(messages) and isinstance(messages[lead], dict) and messages[lead].get("role") == "system":
        lead += 1
    later = any(isinstance(m, dict) and m.get("role") == "system" for m in messages[lead:])
    if lead <= 1 and not later:
        return messages
    result = []
    if lead:
        result.append({**messages[0], "content": "\n\n".join(
            str(m.get("content") or "") for m in messages[:lead] if m.get("content"))})
    for message in messages[lead:]:
        if isinstance(message, dict) and message.get("role") == "system":
            result.append({"role": "user", "content": HARNESS_NOTICE + str(message.get("content") or "")})
        else:
            result.append(message)
    return result


REASONING_KEYS = ("reasoning", "reasoning_content")


def without_reasoning(message):
    """The assistant message without its reasoning text (only when it has some)."""
    data = message.model_dump(exclude_none=True) if hasattr(message, "model_dump") else message
    if not isinstance(data, dict) or not any(key in data for key in REASONING_KEYS):
        return message
    return {key: value for key, value in data.items() if key not in REASONING_KEYS}


class Model:
    def __init__(self, model_name: str, api_key: str, base_url: str | None = None, *, token_counter=None, max_completion_tokens=512, request_bound=None, token_estimator=None, timeout=None, generation=None, extra_body=None, max_tokens=None, system_messages="keep", reasoning="keep"):
        """``timeout`` None: 600 s for a self-hosted endpoint (loopback, private, Tailscale), else 30 s.
        ``max_tokens``: completion cap sent with every request that has no reservation cap of its own
        (None sends none, so the server decides).
        ``system_messages``: "keep" sends messages as they are; "merge" sends one leading system
        message (for chat templates such as Qwen's that reject any other) - see single_system().
        ``reasoning``: "keep" stores a reply's reasoning field (sent back on later requests, which DeepSeek
        thinking mode needs); "drop" removes ``reasoning`` / ``reasoning_content`` from non-streamed
        replies, like the default stream assembler. Reasoning token counts are kept either way."""
        if extra_body is not None and not isinstance(extra_body, dict):
            raise ValueError("extra_body must be a JSON object")
        if system_messages not in ("keep", "merge"):
            raise ValueError("system_messages must be keep or merge")
        if reasoning not in ("keep", "drop"):
            raise ValueError("reasoning must be keep or drop")
        self.system_messages = system_messages
        self.reasoning = reasoning
        if max_tokens is not None and (type(max_tokens) is not int or max_tokens < 1):
            raise ValueError("max_tokens must be a positive integer")
        self.extra_body = json.loads(json.dumps(extra_body, allow_nan=False))
        self.model_name = model_name
        self.token_estimator = token_estimator
        self.timeout = positive_seconds(default_timeout(base_url) if timeout is None else timeout)
        self.max_tokens = max_tokens
        self.generation_params = generation_params(generation, {"temperature", "top_p", "stop", "seed", "frequency_penalty", "presence_penalty"})
        if token_estimator is not None and (token_counter is not None or request_bound is not None):
            raise ValueError("estimated and strict counters cannot be combined")
        self.token_counter = token_counter
        self.request_bound = request_bound
        self._bound_verified = False
        if request_bound is not None:
            if token_counter is not None or request_bound.model_name != model_name:
                raise ValueError("request bound must match the model and cannot be combined with a token counter")
            request_bound.validate_endpoint(base_url)
            max_completion_tokens = request_bound.max_completion_tokens
        if type(max_completion_tokens) is not int or max_completion_tokens < 1:
            raise ValueError("completion token cap must be a positive integer")
        self.max_completion_tokens = max_completion_tokens
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            timeout=self.timeout,
            http_client=DefaultHttpxClient(follow_redirects=False, trust_env=False),
        )

    def complete(self, messages, tools=None):
        return self.complete_with_timeout(messages, tools)

    def estimate_request(self, messages, tools):
        if self.token_estimator is None:
            raise ReservationUnavailable("adapter has no local tokenizer estimator")
        return self.token_estimator.reserve_request(messages, tools, self.max_completion_tokens)

    def reserve_request(self, messages, tools):
        if self.request_bound is not None:
            return self.request_bound.reserve_request(messages, tools)
        if self.token_counter is None:
            raise ReservationUnavailable("adapter needs a trusted provider-specific prompt token upper-bound counter")
        prompt = self.token_counter(messages, tools)
        if type(prompt) is not int or prompt < 0:
            raise ReservationUnavailable("token counter returned an invalid prompt bound")
        return TokenReservation(prompt + self.max_completion_tokens, self.max_completion_tokens, request_digest(messages, tools))

    def complete_reserved(self, messages, tools, *, reservation, cancellation, timeout=None):
        reservation.validate(messages, tools)
        cancellation.check()
        if self.request_bound is not None:
            if reservation != self.request_bound.reserve_request(messages, tools):
                raise ReservationUnavailable("reservation does not match the pinned capacity profile")
            started = time.monotonic()
            if not self._bound_verified:
                self.request_bound.verify(self.client, timeout=min(5.0, timeout) if timeout is not None else 5.0)
                self._bound_verified = True
            cancellation.check()
            if timeout is not None:
                timeout -= time.monotonic() - started
                if timeout <= 0:
                    raise TimeoutError("deadline elapsed during model metadata verification")
        return self.complete_with_timeout(messages, tools, timeout=timeout, max_completion_tokens=reservation.max_completion_tokens)

    def request_kwargs(self, messages, tools=None, *, timeout=None, max_completion_tokens=None, stream=False):
        """The chat.completions.create arguments for one request; streamed and whole requests share them."""
        messages = without_provider_blocks(messages)
        if self.system_messages == "merge":
            messages = single_system(messages)
        kwargs = {"model": self.model_name, "messages": messages}
        if stream:
            kwargs.update(stream=True, stream_options={"include_usage": True})
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if timeout is not None:
            kwargs["timeout"] = min(self.timeout, positive_seconds(timeout))
        if max_completion_tokens is None:
            max_completion_tokens = self.max_tokens
        if max_completion_tokens is not None:
            kwargs["max_tokens"] = max_completion_tokens
        kwargs.update(self.generation_params)
        if self.extra_body is not None:
            kwargs["extra_body"] = self.extra_body
        return kwargs

    def complete_with_timeout(self, messages, tools=None, *, timeout=None, max_completion_tokens=None):
        kwargs = self.request_kwargs(messages, tools, timeout=timeout, max_completion_tokens=max_completion_tokens)
        try:
            response = self.client.chat.completions.create(**kwargs)
        except APITimeoutError:
            raise ModelTimeoutError("model transport timed out") from None
        except APIConnectionError:
            raise TransientError("model transport connection failed") from None
        except APIStatusError as exc:
            raise http_error(exc.status_code, exc.body, exc.response.headers) from None
        except (json.JSONDecodeError, APIResponseValidationError):
            raise ResponseParseError("model response is not valid chat completion JSON") from None
        usage = None
        reasoning_tokens = 0
        if getattr(response, "usage", None) is not None:
            try:
                usage = TokenUsage(response.usage.prompt_tokens, response.usage.completion_tokens, response.usage.total_tokens)
                details = getattr(response.usage, "completion_tokens_details", None)
                reasoning_tokens = getattr(details, "reasoning_tokens", None)
                if reasoning_tokens is None:
                    reasoning_tokens = getattr(response.usage, "reasoning_tokens", 0) or 0
            except (AttributeError, TypeError, ValueError):
                pass
        try:
            message = response.choices[0].message
            if self.reasoning == "drop":
                message = without_reasoning(message)
            ModelResponse(message, usage, reasoning_tokens).to_dict()
        except (AttributeError, IndexError, TypeError, ValueError):
            raise ResponseParseError("model response has an invalid message envelope") from None
        return ModelResponse(message, usage, reasoning_tokens)

    def complete_with_control(self, messages, tools=None, *, cancellation, timeout=None):
        cancellation.check()
        try:
            return self.complete_with_timeout(messages, tools, timeout=timeout)
        except Exception:
            cancellation.check()
            raise


    def complete_stream(self, messages, tools=None):
        return self.complete_stream_with_timeout(messages, tools)

    def complete_stream_with_timeout(self, messages, tools=None, *, timeout=None, max_completion_tokens=None):
        """Yield StreamDelta values; return ModelResponse via StopIteration.value."""
        from .streaming import StreamAssembler

        kwargs = self.request_kwargs(messages, tools, timeout=timeout, max_completion_tokens=max_completion_tokens,
                                     stream=True)
        try:
            stream = self.client.chat.completions.create(**kwargs)
        except APITimeoutError:
            raise ModelTimeoutError("model transport timed out") from None
        except APIConnectionError:
            raise TransientError("model transport connection failed") from None
        except APIStatusError as exc:
            raise http_error(exc.status_code, exc.body, exc.response.headers) from None
        except (json.JSONDecodeError, APIResponseValidationError):
            raise ResponseParseError("model response is not valid chat completion JSON") from None
        assembler = StreamAssembler()
        try:
            for chunk in stream:
                for delta in assembler.ingest_openai_chunk(chunk):
                    yield delta
        except APITimeoutError:
            raise ModelTimeoutError("model transport timed out") from None
        except APIConnectionError:
            raise TransientError("model transport connection failed") from None
        except APIStatusError as exc:
            raise http_error(exc.status_code, exc.body, exc.response.headers) from None
        except (json.JSONDecodeError, APIResponseValidationError):
            raise ResponseParseError("model response is not valid chat completion JSON") from None
        try:
            response = assembler.response()
            response.to_dict()
        except (AttributeError, IndexError, TypeError, ValueError):
            raise ResponseParseError("model stream assembled an invalid message envelope") from None
        return response

    def complete_stream_with_control(self, messages, tools=None, *, cancellation, timeout=None):
        cancellation.check()
        stream = self.complete_stream_with_timeout(messages, tools, timeout=timeout)
        try:
            while True:
                cancellation.check()
                yield next(stream)
        except StopIteration as finished:
            cancellation.check()
            return finished.value
        except Exception:
            cancellation.check()
            raise

    def open_stream(self, messages, tools=None, *, timeout=None, keep_reasoning=False):
        """A streamed request whose connection another thread may close (side chat stop, docs/side.md).

        Iterate the returned ``ModelStream`` for StreamDelta values, then read ``response()``. Unlike
        complete_stream_with_control, nothing here discards a response that already arrived.
        """
        kwargs = self.request_kwargs(messages, tools, timeout=timeout, stream=True)
        try:
            stream = self.client.chat.completions.create(**kwargs)
        except APITimeoutError:
            raise ModelTimeoutError("model transport timed out") from None
        except APIConnectionError:
            raise TransientError("model transport connection failed") from None
        except APIStatusError as exc:
            raise http_error(exc.status_code, exc.body, exc.response.headers) from None
        except (json.JSONDecodeError, APIResponseValidationError):
            raise ResponseParseError("model response is not valid chat completion JSON") from None
        return ModelStream(stream, keep_reasoning=keep_reasoning)

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __repr__(self):
        return f"<{type(self).__name__}>"



class ModelStream:
    """One streamed chat completion: iterate deltas, then ``response()``; ``close()`` from any thread."""

    def __init__(self, stream, *, keep_reasoning=False):
        from .streaming import StreamAssembler
        self._stream = stream
        self._assembler = StreamAssembler(keep_reasoning=keep_reasoning)
        self.closed = False

    def __iter__(self):
        try:
            for chunk in self._stream:
                yield from self._assembler.ingest_openai_chunk(chunk)
        except APITimeoutError:
            raise ModelTimeoutError("model transport timed out") from None
        except APIStatusError as exc:
            raise http_error(exc.status_code, exc.body, exc.response.headers) from None
        except (json.JSONDecodeError, APIResponseValidationError):
            raise ResponseParseError("model response is not valid chat completion JSON") from None
        except Exception:
            # A connection closed by close() (or dropped) surfaces as a transport error here.
            raise TransientError("model stream ended before completion") from None

    def response(self):
        try:
            response = self._assembler.response()
            response.to_dict()
        except (AttributeError, IndexError, TypeError, ValueError):
            raise ResponseParseError("model stream assembled an invalid message envelope") from None
        return response

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self._stream.close()
        except Exception:  # noqa: BLE001 -- closing a dropped connection must not raise.
            pass
