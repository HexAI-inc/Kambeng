"""A stand-in for HPG at the HTTP level, so tests cover what Kambeng really sends."""

import json
from functools import partial
from types import SimpleNamespace

import httpx


class FakeGateway:
    """Keeps the payouts it accepted.

    stores_key=False is an HPG that ignores the idempotency-key: every request
    it receives makes a payout. stores_key=True returns the first payout for a
    repeated key, or 409 when the details differ."""

    def __init__(self, monkeypatch, *, stores_key: bool):
        self.stores_key = stores_key
        self.payouts: list[dict] = []
        self.sent: list[dict] = []
        self.lookups = 0
        # None, "lost_request" (never arrives), "lost_reply" (arrives, answer
        # doesn't), or an HTTP status to answer with instead of paying.
        self.send_fault: str | int | None = None
        self.lookup_fault: int | None = None

        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(self._handle))
        monkeypatch.setattr("app.services.hexai_service.httpx", SimpleNamespace(AsyncClient=client))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/payouts/verify-recipient"):
            return httpx.Response(200, json={"data": {"name_match": True}})
        if request.url.path.endswith("/payouts/send"):
            return self._send(request)
        if request.url.path.endswith("/client/transactions"):
            return self._list(request)
        for payout in self.payouts:
            if request.url.path.endswith(f"/client/transactions/{payout['id']}"):
                return httpx.Response(200, json=payout)
        return httpx.Response(404, json={"error": "Transaction not found"})

    def _send(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        key = request.headers.get("idempotency-key")
        self.sent.append({"key": key, "reference": body["client_reference"], "amount": body["amount"]})
        if self.send_fault == "lost_request":
            raise httpx.ConnectTimeout("no route", request=request)
        if isinstance(self.send_fault, int):
            return httpx.Response(self.send_fault, json={"status": "error", "code": "test_fault", "message": "Test fault"})

        payout = next((p for p in self.payouts if self.stores_key and p["idempotencyKey"] == key), None)
        if payout and (payout["amount_gmd"], payout["customerPhone"]) != (body["amount"], body["recipient_mobile"]):
            return httpx.Response(409, json={"status": "error", "code": "idempotency_key_reused", "message": "Key reused"})
        if payout is None:
            payout = {
                "id": f"tx-{len(self.payouts) + 1}", "clientReference": body["client_reference"], "idempotencyKey": key,
                "amount_gmd": body["amount"], "customerPhone": body["recipient_mobile"], "status": "PROCESSING",
            }
            self.payouts.append(payout)
        if self.send_fault == "lost_reply":
            raise httpx.ReadTimeout("no reply", request=request)
        return httpx.Response(200, json={"status": "success", "data": {
            "transaction_id": payout["id"], "client_reference": payout["clientReference"], "status": payout["status"],
        }})

    def _list(self, request: httpx.Request) -> httpx.Response:
        self.lookups += 1
        if self.lookup_fault:
            return httpx.Response(self.lookup_fault, json={"error": "Internal server error"})
        assert request.url.params["type"] == "PAYOUT"
        search = request.url.params["search"]
        found = [p for p in self.payouts if search in p["clientReference"]]
        return httpx.Response(200, json={"data": found, "pagination": {"total": len(found), "page": 1, "pages": 1}})
