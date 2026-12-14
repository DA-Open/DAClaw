"""The daily product must retrieve a verified native receipt before handoff."""
import pytest

from environments.benchmarks.harness_product.extended_tau2 import product_bridge


@pytest.mark.asyncio
async def test_native_receipt_uses_daily_permission_and_tool_paths(tmp_path):
    receipt = {"order_id": "#W1234567", "status": "cancelled"}
    row, reply = await product_bridge(tmp_path, receipt)
    assert row["verified"]
    assert row["product_routes"].count("POST /memories") == 1
    assert "POST /conversations/{cid}/messages" in row["product_routes"]
    assert row["task"]["usage"]["tool_calls"] == 2
    assert reply.read_text(encoding="utf-8") == "The simulated order #W1234567 is cancelled."


@pytest.mark.asyncio
async def test_invalid_native_receipt_cannot_enter_product(tmp_path):
    with pytest.raises(ValueError, match="invalid synthetic order receipt"):
        await product_bridge(tmp_path, {"order_id": "not-an-order", "status": "cancelled"})
    assert not (tmp_path / "product.json").exists()
    assert not (tmp_path / "product-reply.txt").exists()
