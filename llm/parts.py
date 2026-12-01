"""Part, Message, and StreamEvent value types.

Parts represent the structured content of model interactions: text,
reasoning, tool calls, tool results, and attachments. A Message wraps a
list of Parts with a role. StreamEvent wraps a streaming chunk with type
information so consumers can distinguish text from reasoning from tool
call fragments as they arrive.

These types are pure values — identity (ids, parent links, storage keys)
is a storage concern that lives elsewhere. Two Messages with identical
content are equal.
"""

import base64
from dataclasses import dataclass, field
from typing import Any

from .models import Attachment
from .serialization import (
    AttachmentDict,
    AttachmentPartDict,
    MessageDict,
    PartDict,
    ReasoningPartDict,
    TextPartDict,
    ToolCallPartDict,
    ToolResultPartDict,
)


def _attachment_to_dict(att: Attachment) -> AttachmentDict:
    d: dict[str, Any] = {}
    if att.type:
        d["type"] = att.type
    if att.url:
        d["url"] = att.url
    if att.path:
        d["path"] = att.path
    if att.content:
        d["content"] = base64.b64encode(att.content).decode("ascii")
    return d  # type: ignore[return-value]


def _attachment_from_dict(d: AttachmentDict) -> Attachment:
    raw_content = d.get("content")
    content_bytes: bytes | None = None
    if isinstance(raw_content, str):
        content_bytes = base64.b64decode(raw_content)
    return Attachment(
        type=d.get("type"),
        path=d.get("path"),
        url=d.get("url"),
        content=content_bytes,
    )


@dataclass
class Part:
    """Base class for all parts. Role lives on the enclosing Message."""

    def to_dict(self) -> PartDict:
        raise NotImplementedError

    @staticmethod
    def from_dict(d: PartDict) -> "Part":
        if d["type"] == "text":
            return TextPart(
                text=d["text"],
                provider_metadata=d.get("provider_metadata"),
            )
        if d["type"] == "reasoning":
            return ReasoningPart(
                text=d["text"],
                redacted=d.get("redacted", False),
                provider_metadata=d.get("provider_metadata"),
            )
        if d["type"] == "tool_call":
            return ToolCallPart(
                name=d["name"],
                arguments=d["arguments"],
                tool_call_id=d.get("tool_call_id"),
                server_executed=d.get("server_executed", False),
                provider_metadata=d.get("provider_metadata"),
            )
        if d["type"] == "tool_result":
            return ToolResultPart(
                name=d["name"],
                output=d["output"],
                tool_call_id=d.get("tool_call_id"),
                server_executed=d.get("server_executed", False),
                exception=d.get("exception"),
                attachments=[
                    _attachment_from_dict(a) for a in d.get("attachments", [])
                ],
                provider_metadata=d.get("provider_metadata"),
            )
        if d["type"] == "attachment":
            att_dict = d.get("attachment")
            attachment = _attachment_from_dict(att_dict) if att_dict else None
            return AttachmentPart(
                attachment=attachment,
                provider_metadata=d.get("provider_metadata"),
            )
        raise ValueError(f"Unknown part type: {d['type']!r}")


@dataclass
class TextPart(Part):
    text: str = ""
    provider_metadata: dict[str, Any] | None = None

    def to_dict(self) -> TextPartDict:
        d: dict[str, Any] = {"type": "text", "text": self.text}
        if self.provider_metadata:
            d["provider_metadata"] = self.provider_metadata
        return d  # type: ignore[return-value]


@dataclass
class ReasoningPart(Part):
    """Reasoning/thinking tokens from the model.

    `redacted=True, text=""` is the marker for the opaque-reasoning
    case (OpenAI GPT-5 series, Gemini without `includeThoughts`) where
    the provider reports that reasoning happened but withholds the
    content. The actual token total lives on response.token_details
    (e.g. `reasoning_tokens`); the Part only records the structural
    fact that reasoning occurred.
    """

    text: str = ""
    redacted: bool = False
    provider_metadata: dict[str, Any] | None = None

    def to_dict(self) -> ReasoningPartDict:
        d: dict[str, Any] = {"type": "reasoning", "text": self.text}
        if self.redacted:
            d["redacted"] = True
        if self.provider_metadata:
            d["provider_metadata"] = self.provider_metadata
        return d  # type: ignore[return-value]


@dataclass
class ToolCallPart(Part):
    """A request by the model to call a tool.

    `server_executed=True` marks calls the provider executed on the
    server (Anthropic web search, Gemini code execution) rather than
    the LLM tool framework.
    """

    name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    tool_call_id: str | None = None
    server_executed: bool = False
    provider_metadata: dict[str, Any] | None = None

    def to_dict(self) -> ToolCallPartDict:
        d: dict[str, Any] = {
            "type": "tool_call",
            "name": self.name,
            "arguments": self.arguments,
        }
        if self.tool_call_id is not None:
            d["tool_call_id"] = self.tool_call_id
        if self.server_executed:
            d["server_executed"] = True
        if self.provider_metadata:
            d["provider_metadata"] = self.provider_metadata
        return d  # type: ignore[return-value]


@dataclass
class ToolResultPart(Part):
    """The result of a tool call."""

    name: str = ""
    output: str = ""
    tool_call_id: str | None = None
    server_executed: bool = False
    attachments: list[Any] = field(default_factory=list)
    exception: str | None = None
    provider_metadata: dict[str, Any] | None = None

    def to_dict(self) -> ToolResultPartDict:
        d: dict[str, Any] = {
            "type": "tool_result",
            "name": self.name,
            "output": self.output,
        }
        if self.tool_call_id is not None:
            d["tool_call_id"] = self.tool_call_id
        if self.server_executed:
            d["server_executed"] = True
        if self.exception is not None:
            d["exception"] = self.exception
        if self.attachments:
            d["attachments"] = [_attachment_to_dict(a) for a in self.attachments]
        if self.provider_metadata:
            d["provider_metadata"] = self.provider_metadata
        return d  # type: ignore[return-value]


@dataclass
class AttachmentPart(Part):
    """An inline attachment (image, audio, file)."""

    attachment: Attachment | None = None
    provider_metadata: dict[str, Any] | None = None

    def to_dict(self) -> AttachmentPartDict:
        d: dict[str, Any] = {"type": "attachment"}
        if self.attachment:
            d["attachment"] = _attachment_to_dict(self.attachment)
        if self.provider_metadata:
            d["provider_metadata"] = self.provider_metadata
        return d  # type: ignore[return-value]


@dataclass
class Message:
    """A single turn in a conversation: role + list of parts.

    `parts` contains one or more Part objects. `provider_metadata`
    carries opaque provider-specific data attached to the message as a
    whole; part-level data lives on the individual Part's
    `provider_metadata`.
    """

    role: str
    parts: list[Part] = field(default_factory=list)
    provider_metadata: dict[str, Any] | None = None

    def to_dict(self) -> MessageDict:
        d: dict[str, Any] = {
            "role": self.role,
            "parts": [p.to_dict() for p in self.parts],
        }
        if self.provider_metadata:
            d["provider_metadata"] = self.provider_metadata
        return d  # type: ignore[return-value]

    @staticmethod
    def from_dict(d: MessageDict) -> "Message":
        return Message(
            role=d["role"],
            parts=[Part.from_dict(p) for p in d.get("parts", [])],
            provider_metadata=d.get("provider_metadata"),
        )


def _trailing_pending_tool_call_parts(messages: list[Message]) -> list[ToolCallPart]:
    """Find local calls in the latest assistant turn that still need results."""
    results: list[ToolResultPart] = []
    for message in reversed(messages):
        if message.role != "tool":
            break
        results.extend(
            part for part in message.parts if isinstance(part, ToolResultPart)
        )
    else:
        return []
    if message.role != "assistant":
        return []

    matched_ids = {result.tool_call_id for result in results if result.tool_call_id}
    # Older histories can lack IDs. Consume one result per matching name.
    unmatched_names = [result.name for result in results if not result.tool_call_id]
    pending: list[ToolCallPart] = []
    for part in message.parts:
        if not isinstance(part, ToolCallPart) or part.server_executed:
            continue
        if part.tool_call_id:
            if part.tool_call_id in matched_ids:
                continue
        elif part.name in unmatched_names:
            unmatched_names.remove(part.name)
            continue
        pending.append(part)
    return pending


def normalize_parts(items: Any) -> list[Part]:
    """Normalize helper inputs to a list of Part objects.

    Accepts str (→ TextPart), Attachment (→ AttachmentPart), Part
    (passed through), or a list/tuple of those (flattened one level).
    """
    out: list[Part] = []
    for item in items:
        if isinstance(item, Part):
            out.append(item)
        elif isinstance(item, str):
            out.append(TextPart(text=item))
        elif isinstance(item, Attachment):
            out.append(AttachmentPart(attachment=item))
        elif isinstance(item, (list, tuple)):
            out.extend(normalize_parts(item))
        else:
            raise TypeError(f"Cannot convert {item!r} to an llm Part")
    return out


def system(*items: Any, provider_metadata: dict[str, Any] | None = None) -> Message:
    "Build a Message with role='system'."
    return Message(
        role="system",
        parts=normalize_parts(items),
        provider_metadata=provider_metadata,
    )


def user(*items: Any, provider_metadata: dict[str, Any] | None = None) -> Message:
    "Build a Message with role='user'."
    return Message(
        role="user",
        parts=normalize_parts(items),
        provider_metadata=provider_metadata,
    )


def assistant(*items: Any, provider_metadata: dict[str, Any] | None = None) -> Message:
    "Build a Message with role='assistant'."
    return Message(
        role="assistant",
        parts=normalize_parts(items),
        provider_metadata=provider_metadata,
    )


def tool_message(
    *items: Any, provider_metadata: dict[str, Any] | None = None
) -> Message:
    "Build a Message with role='tool' (typically wrapping ToolResultParts)."
    return Message(
        role="tool",
        parts=normalize_parts(items),
        provider_metadata=provider_metadata,
    )


@dataclass
class StreamEvent:
    """A streaming event from a model response.

    `part_index` groups events into parts. When left at its default of
    `None`, the framework allocates an index automatically: consecutive
    same-family text/reasoning events concatenate, tool-call events
    group by `tool_call_id`, and `tool_result` always starts its own
    part. Pass an explicit integer only to override the default
    grouping (e.g. forcing a single TextPart across non-adjacent text
    bursts).

    `redacted=True` (only meaningful on `type="reasoning"` events with
    an empty `chunk`) signals that opaque reasoning happened — content
    withheld by the provider, token total on response.token_details.
    The framework hoists redacted reasoning Parts to the start of the
    assembled message regardless of when they were emitted in the
    stream, so UIs can render them before the visible content.

    `provider_metadata` carries opaque provider data (Anthropic
    `signature`, Gemini `thoughtSignature`, OpenAI `encrypted_content`)
    that must be echoed back on the next request; the framework merges
    it onto the finalized Part (last non-None wins per top-level key).
    A reasoning event with an empty `chunk` and `redacted=False` still
    assembles into a ReasoningPart when it carries provider_metadata —
    the metadata-only form used for opaque reasoning state such as an
    Anthropic omitted-thinking signature or `redacted_thinking` data.
    Unlike `redacted=True` markers, metadata-only reasoning Parts are
    not hoisted: they keep their emitted position, because providers
    require opaque blocks replayed in their original order.

    `message_index` is for providers that emit multiple assistant
    messages in a single response (OpenAI Responses server-side tool
    execution interleaves multiple `message` output items with tool
    calls); most plugins leave it at 0 and get a single assistant
    Message. Events with distinct indexes assemble into distinct
    Messages, in first-seen order.
    """

    type: str  # "text" / "reasoning" / "tool_call_name" /
    # "tool_call_args" / "tool_result"
    chunk: str
    part_index: int | None = None
    tool_call_id: str | None = None
    server_executed: bool = False
    tool_name: str | None = None
    redacted: bool = False
    provider_metadata: dict[str, Any] | None = None
    message_index: int = 0
