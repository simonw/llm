"""Distinguish an interrupted chat stream from a compatible endpoint's [DONE]."""

from openai import AsyncStream, Stream
from openai.types.chat import ChatCompletionChunk


# The SDK consumes [DONE] before yielding typed chunks. Observe its decoded
# SSE events so that providers which send only [DONE] still work.
class _ChatStream(Stream[ChatCompletionChunk]):
    saw_done = False

    def _iter_events(self):
        for event in super()._iter_events():
            if event.data.startswith("[DONE]"):
                self.saw_done = True
            yield event


class _AsyncChatStream(AsyncStream[ChatCompletionChunk]):
    saw_done = False

    async def _iter_events(self):
        async for event in super()._iter_events():
            if event.data.startswith("[DONE]"):
                self.saw_done = True
            yield event
