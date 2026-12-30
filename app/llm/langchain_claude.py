"""LangChain pieces of the model layer: Claude through Portkey, the offline stand-in and a strict output parser."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager

import anthropic
from langchain_anthropic import ChatAnthropic
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.output_parsers import BaseOutputParser
from pydantic import BaseModel, ValidationError

# Tests substitute a fake gateway here.
TRANSPORT = None


class StrictJsonParser(BaseOutputParser[BaseModel]):
    """LangChain's JSON parsers complete cut-off JSON; a truncated answer has to be rejected instead."""

    target: type[BaseModel]

    def parse(self, text: str) -> BaseModel:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise OutputParserException("The model did not return JSON.")
        try:
            return self.target.model_validate_json(match.group(0))
        except ValidationError as exc:
            raise OutputParserException(str(exc)) from exc


def to_messages(system: str | list[dict], history: list[dict]) -> list[BaseMessage]:
    kinds = {"user": HumanMessage, "assistant": AIMessage}
    return [SystemMessage(content=system), *(kinds[m["role"]](content=m["content"]) for m in history)]


def offline_model(reply: dict) -> FakeListChatModel:
    return FakeListChatModel(responses=[json.dumps(reply)])


@contextmanager
def portkey_claude(model: str, *, base_url: str, headers: dict, api_key: str, timeout: float, max_tokens: int,
                   temperature: float | None, effort: str | None) -> Iterator[tuple[ChatAnthropic, dict]]:
    """Yields the chat model and a dict filled with the headers of its latest gateway response."""
    response_headers: dict = {}

    def only_gateway_credentials(request):
        # The SDK sends keys as a bearer token and can pick them up from the machine; send only what Portkey needs.
        request.headers.pop("authorization", None)
        request.headers.pop("x-api-key", None)
        if api_key:
            request.headers["x-api-key"] = api_key

    def remember(response):
        response_headers.clear()
        response_headers.update(response.headers)

    transport = {"transport": TRANSPORT} if TRANSPORT else {}
    hooks = {"request": [only_gateway_credentials], "response": [remember]}
    with anthropic.DefaultHttpxClient(event_hooks=hooks, **transport) as http_client:
        yield ChatAnthropic(
            model=model, base_url=base_url.rstrip("/").removesuffix("/v1"), api_key=api_key or "held-by-portkey",
            default_headers=headers, max_tokens=max_tokens, max_retries=0, timeout=timeout, temperature=temperature,
            output_config={"effort": effort} if effort else None, http_client=http_client,
        ), response_headers
