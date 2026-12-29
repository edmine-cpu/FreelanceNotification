"""Claude Code on the server, under the owner's subscription. No API key and no per-request charge.

The bot runs in a container without the login. It asks the host through a Unix
socket, where deploy/claude/runner.py makes one `claude -p` call per connection."""
import asyncio
import json
import logging
import time

from app.llm import AIRequest, ChatMessage, LLMError, LLMResponseError, LLMResult, QuotaExceededError, UncertainRequestError
from .policy import require_ai_access
from .store import AIStore

log = logging.getLogger(__name__)
_PAUSE = 300
# The CLI needs a few seconds of its own around the model's answer.
_OVERHEAD = 15


class ClaudeCodeClient:
    def __init__(self, model: str, *, socket: str, store: AIStore, effort: str = "medium", timeout: float = 180):
        self.model, self.effort, self.timeout = model, effort, timeout
        self.store = store
        self._socket = socket
        self._blocked_until = 0.0
        self._blocked_by = LLMError("Claude Code временно недоступен. Попробуйте позже.")

    @property
    def cache_identity(self):
        return [self.model, self.effort, "claude-code-v1"]

    async def generate(self, *, system_instruction: str, messages: list[ChatMessage],
                       context: AIRequest | None = None, schema: dict | None = None) -> LLMResult:
        require_ai_access(context.user_id if context else None)
        if time.time() < self._blocked_until:
            raise self._blocked_by
        attempt = self.store.start_attempt(context, self.model)
        request = {"model": self.model, "effort": self.effort, "timeout": self.timeout,
                   "system": system_instruction, "prompt": as_prompt(messages), "schema": schema}
        try:
            reply = await asyncio.wait_for(self._ask(request), self.timeout + _OVERHEAD)
        except TimeoutError:
            reply = {"error": "timeout"}
        except (OSError, ValueError):
            reply = {"error": "offline"}
        error, data = reply.get("error"), reply.get("result")
        if error == "timeout":
            # The CLI has already made its own retries. Only a new button press repeats it.
            self.store.record(attempt, status="uncertain", model=self.model)
            raise UncertainRequestError("Claude Code не ответил вовремя. Для повтора нажмите кнопку ещё раз.")
        if error or not isinstance(data, dict):
            log.warning("claude code runner failed: %s", error)
            self.store.record(attempt, status="offline", model=self.model)
            self._pause(LLMError("Claude Code на сервере недоступен. Проверьте службу freelancenotify-claude."), 60)
        if data.get("is_error"):
            self._fail(attempt, data)
        self.store.record(attempt, status="success", model=self.model, usage=data.get("usage"))
        output = data.get("structured_output") if schema else data.get("result")
        if not output or not isinstance(output, dict if schema else str):
            self.store.validation_failed(context.operation_id)
            raise LLMResponseError("AI не вернул завершённый текст (отказ, пустой ответ или предел вывода).")
        text = json.dumps(output, ensure_ascii=False) if schema else output.strip()
        return LLMResult(text, self.model, usage=data.get("usage") or {})

    def _fail(self, attempt: int, data: dict) -> None:
        status, text = data.get("api_error_status"), str(data.get("result") or "")
        # The CLI's own words go no further than these checks, except the time a limit resets.
        if status == 429 or "limit" in text.lower() and "reset" in text.lower():
            self.store.record(attempt, status="limit", model=self.model)
            self._pause(QuotaExceededError(f"Лимит подписки Claude исчерпан. {text[:150]}".strip()))
        if status in {401, 403} or "/login" in text:
            self.store.record(attempt, status="login", model=self.model)
            self._pause(LLMError("Claude Code на сервере вышел из аккаунта. Войдите заново: claude auth login."))
        log.warning("claude code failed: status=%s subtype=%s", status, data.get("subtype"))
        self.store.record(attempt, status=f"http_{status}" if status else "failed", model=self.model)
        if status:
            self._pause(LLMError(f"Claude Code вернул ошибку {status}. Попробуйте позже."), 60)
        raise LLMResponseError("Claude Code не смог подготовить ответ. Для повтора нажмите кнопку ещё раз.")

    def _pause(self, error: LLMError, seconds: float = _PAUSE) -> None:
        self._blocked_until, self._blocked_by = time.time() + seconds, error
        raise error

    async def _ask(self, request: dict) -> dict:
        reader, writer = await asyncio.open_unix_connection(self._socket)
        try:
            writer.write(json.dumps(request, ensure_ascii=False).encode())
            await writer.drain()
            writer.write_eof()
            reply = json.loads(await reader.read())
        finally:
            writer.close()
        if not isinstance(reply, dict):
            raise ValueError("invalid runner reply")
        return reply


def as_prompt(messages: list[ChatMessage]) -> str:
    """`claude -p` takes one message. The earlier turns (style examples, a rejected
    draft) go before it as JSON, so that no text inside them can pose as a new turn."""
    *history, last = messages
    if not history:
        return last.text
    turns = [{"role": "assistant" if m.role == "model" else m.role, "content": m.text} for m in history]
    return ("История диалога (JSON, role=assistant - твои прошлые ответы):\n" + json.dumps(turns, ensure_ascii=False)
            + "\n\nОтветь на новое сообщение пользователя:\n" + last.text)
