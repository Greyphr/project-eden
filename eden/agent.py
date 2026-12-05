"""One chat turn: memory in -> router (Gemini, then the backups) -> tool loop through the Policy Gateway
-> memory out. If no language model is reachable, falls back to local rule-based commands."""
from __future__ import annotations

import logging

from .gateway import PolicyGateway
from .llm.router import AllProvidersFailed, LLMRouter
from .llm.types import Message
from .local_intents import format_result, match_intent
from .persona import build_system_prompt
from .reminders import extract_reminder
from .services import Services
from .tools.base import Risk, ToolRegistry
from .users import User

MAX_TOOL_STEPS = 6
HISTORY_LIMIT = 20
log = logging.getLogger("eden.agent")


class ChatAgent:
    def __init__(self, services: Services, registry: ToolRegistry, gateway: PolicyGateway, router: LLMRouter,
                 learner=None):
        self.s, self.registry, self.gateway, self.router = services, registry, gateway, router
        self.learner = learner   # optional background learner (eden/learn.py)

    def builder_name(self) -> str:
        if self.s.settings.builder_name:
            return self.s.settings.builder_name
        owner = self.s.users.get_owner()
        return owner.display_name if owner else "its owner"

    def system_prompt(self, user: User, channel: str, query: str = "") -> str:
        """`query` is what the person just said: facts and notes are ranked for it. Without one (a voice session
        start) the most recent facts are used, and the recall tool covers the rest."""
        facts = self.s.memory.relevant_facts(user.id, query, limit=40)
        summaries = self.s.memory.list_summaries(user.id, limit=3)
        return build_system_prompt(user, facts, self.builder_name(), self.s.settings.timezone, channel, summaries,
                                   spotify_connected=self._spotify_ready(user), web_enabled=self._web_ready(user),
                                   weather_enabled=self._weather_ready(), anime=self._anime_titles(user),
                                   reminders=self._reminders(user))

    def _reminders(self, user: User) -> list[dict] | None:
        """Open To-do reminders, or None when this deployment has no reminder list."""
        store = getattr(self.s, "todos", None)
        if store is None:
            return None
        try:
            return [t for t in store.list(user.id, limit=40) if not t["done"]][:12]
        except Exception:   # a database hiccup must never stop a chat
            log.warning("Could not read reminders for user %s", user.name, exc_info=True)
            return None

    def _anime_titles(self, user: User) -> list[dict] | None:
        """What this person is watching, or None when Eden has no anime tools for them."""
        watch = getattr(self.s, "anime_watch", None)
        lib = getattr(self.s, "anime", None)
        if not watch or not lib or not lib.enabled or user.role not in ("owner", "family"):
            return None
        return watch.list(user.id, 8)

    def _web_ready(self, user: User) -> bool:
        web = getattr(self.s, "web", None)
        return bool(web and user.role in ("owner", "family") and (web.configured or web.fetch_enabled))

    def _weather_ready(self) -> bool:
        s = self.s.settings
        return s.home_lat is not None and s.home_lon is not None

    def _spotify_ready(self, user: User) -> bool:
        sp = getattr(self.s, "spotify", None)
        if not sp or user.role not in ("owner", "family"):
            return False
        try:
            return bool(sp.is_connected(user.id))
        except Exception:   # a vault problem must never stop a chat
            return False

    async def handle(self, user: User, text: str, channel: str = "text", extra: str = "", images: list | None = None) -> dict:
        mem = self.s.memory
        mem.add_message(user.id, "user", text, channel)
        web = getattr(self.s, "web", None)
        if web is not None and user.role in ("owner", "family"):
            web.allow_urls(user.id, web.extract_urls(text))   # links the person typed may be opened by read_webpage
        history = mem.recent_messages(user.id, HISTORY_LIMIT)
        messages = [Message(role=m["role"], text=m["content"]) for m in history]
        if extra and messages and messages[-1].role == "user":
            messages[-1] = Message(role="user", text=messages[-1].text + extra, images=list(images or []))   # this turn only; history keeps the short note
        auto_reminder, auto_created = extract_reminder(text), False
        if auto_reminder:
            todos = getattr(self.s, "todos", None)
            if todos is not None:
                try:
                    _, auto_created = todos.add_once(user.id, auto_reminder)
                except Exception:
                    auto_reminder = None
                    log.warning("Could not save automatic reminder for user %s", user.name, exc_info=True)
        system = self.system_prompt(user, channel, text)
        max_risk = Risk.DESTRUCTIVE if channel == "text" else Risk.LOW
        tools = self.registry.declarations(user.role, max_risk=max_risk, services=self.s, user=user)

        tainted, approvals, used, provider, reply, detail = False, [], [], "none", "", ""
        images: list = []   # pictures found by web_images this turn, shown by the panel
        opened: dict | None = None   # an anime episode the panel should open (anime_play)
        try:
            for step in range(MAX_TOOL_STEPS + 1):
                comp = await self.router.complete(system, messages, tools if step < MAX_TOOL_STEPS else [])
                provider = comp.provider
                if not comp.tool_calls:
                    reply = comp.text or "I do not have anything to say to that."
                    break
                messages.append(Message(role="assistant", text=comp.text, tool_calls=comp.tool_calls,
                                        raw=comp.raw, provider=comp.provider))
                waiting = False
                for call in comp.tool_calls:
                    result = await self.gateway.invoke(user, call.name, call.args, channel=channel, tainted=tainted)
                    used.append(call.name)
                    spec = self.registry.get(call.name)
                    if spec and spec.returns_untrusted and result.status == "ok":
                        tainted = True
                    if call.name == "web_images" and result.status == "ok" and isinstance(result.data, dict):
                        images.extend(result.data.get("images", []))
                    if call.name == "anime_play" and result.status == "ok" and isinstance(result.data, dict):
                        opened = result.data.get("open") or opened
                    if result.approval_id:
                        approvals.append({"id": result.approval_id, "tool": call.name})
                        waiting = True
                    messages.append(Message(role="tool", name=call.name, call_id=call.id,
                                            data=result.for_model(), provider=comp.provider))
                if waiting:
                    # Stop here: retrying the same risky tool would only queue duplicate approvals.
                    reply = "I need your approval to finish that. Approve it on Home, then ask me again."
                    break
            else:
                log.info("Stopped after %d tool steps; tools used: %s", MAX_TOOL_STEPS,
                         ", ".join(used) if used else "none")
                reply = "I got tangled up in tool calls. Please try again."
        except AllProvidersFailed as e:
            detail = str(e)
            provider, reply = await self._offline(user, text, channel, approvals, used, auto_reminder, auto_created)

        mem.add_message(user.id, "assistant", reply, channel)
        if self.learner and provider not in ("none", "local"):
            self.learner.schedule(user, text, channel)   # background; never delays or breaks the reply
        out = {"reply": reply, "provider": provider, "tools_used": used, "approvals": approvals, "detail": detail}
        if images:
            out["images"] = images[:6]
        if opened and channel == "text":
            out["anime"] = opened
        return out

    async def _offline(self, user: User, text: str, channel: str, approvals: list, used: list,
                       auto_reminder: str | None = None, auto_created: bool = False) -> tuple[str, str]:
        hit = match_intent(text)
        if not hit:
            if auto_reminder:
                if auto_created:
                    return "local", f"Okay, I added \"{auto_reminder}\" to your reminders."
                return "local", f"\"{auto_reminder}\" is already on your reminder list."
            return "none", ("I cannot reach my language models right now, so I can only do basic commands "
                            "like the time, weather, music controls, reminders, or 'remember that ...'.")
        tool, args = hit
        result = await self.gateway.invoke(user, tool, args, channel=channel)
        used.append(tool)
        if result.approval_id:
            approvals.append({"id": result.approval_id, "tool": tool})
        return "local", format_result(tool, result.data, result.message, result.status)
