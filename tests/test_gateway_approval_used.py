"""An approval is single-use even when the tool it granted fails unexpectedly."""
from tests.conftest import PASS


async def test_approval_is_marked_used_when_execution_raises(gateway, owner, services, monkeypatch):
    aid = (await gateway.invoke(owner, "forget_all_facts", {}, channel="text")).approval_id

    async def boom(*_args, **_kwargs):
        raise RuntimeError("internal detail that must not reach the panel")

    monkeypatch.setattr(gateway, "_execute", boom)
    result = await gateway.approve(owner, aid, PASS)
    assert result.status == "error"
    assert result.message == "The tool failed."
    assert "internal detail" not in str(result.for_model())

    with services.db.connect() as c:
        status = c.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()["status"]
    assert status == "used"
    assert (await gateway.approve(owner, aid, PASS)).status == "denied"
