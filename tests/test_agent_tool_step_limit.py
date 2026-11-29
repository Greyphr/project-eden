"""When the agent hits its tool-loop cap, the container log names the tools it used."""
import logging

from eden.agent import MAX_TOOL_STEPS, ChatAgent
from eden.llm.router import LLMRouter
from tests.conftest import FakeProvider, call


async def test_tool_step_cap_is_logged_and_raised(services, registry, gateway, owner, caplog):
    assert MAX_TOOL_STEPS == 6
    # One extra tool call keeps the loop running past the final offered-tool step so the `else` fires.
    g = FakeProvider("gemini", [call("gemini", "get_time", {}, cid=f"c{i}")
                                for i in range(MAX_TOOL_STEPS + 1)])
    agent = ChatAgent(services, registry, gateway, LLMRouter([g]))

    with caplog.at_level(logging.INFO, logger="eden.agent"):
        out = await agent.handle(owner, "keep checking the time")

    assert out["reply"] == "I got tangled up in tool calls. Please try again."
    assert len(g.calls) == MAX_TOOL_STEPS + 1
    assert g.calls[-1]["tools"] == []   # no tools are offered once the cap is reached
    assert out["tools_used"] == ["get_time"] * (MAX_TOOL_STEPS + 1)
    assert "Stopped after 6 tool steps; tools used: get_time" in caplog.text
