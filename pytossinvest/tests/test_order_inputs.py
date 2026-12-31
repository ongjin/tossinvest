import json
from decimal import Decimal, InvalidOperation

import pytest
import respx

from pytossinvest import TossInvestClient

BASE = "https://openapi.example.test"


@pytest.mark.parametrize(("method", "kwargs", "error"), [
    ("place_order", {"symbol": "AAPL", "side": "BUY", "quantity": "1", "price": 12.34}, TypeError),
    ("place_order", {"symbol": "AAPL", "side": "BUY", "order_amount": True}, TypeError),
    ("place_order", {"symbol": "AAPL", "side": "BUY", "quantity": "0"}, ValueError),
    ("modify_order", {"order_id": "o1", "quantity": "NaN"}, InvalidOperation),
    ("modify_order", {"order_id": "o1", "price": "-1"}, ValueError),
])
def test_invalid_order_never_sends(respx_mock, method, kwargs, error):
    with TossInvestClient("cid", "secret", base_url=BASE) as client:
        with pytest.raises(error):
            getattr(client, method)(order_type="LIMIT", **kwargs)
    assert not respx_mock.calls


@pytest.mark.parametrize(("method", "target"), [
    ("create_conditional_order", {"symbol": "AAPL"}),
    ("modify_conditional_order", {"conditional_order_id": "co1"}),
])
@pytest.mark.parametrize(("field", "value", "error"), [
    ("quantity", 1.0, TypeError),
    ("first", {"orderSide": "SELL", "triggerPrice": 12.34}, TypeError),
    ("second", {"orderSide": "SELL", "triggerPrice": "10", "orderPrice": "Infinity"}, InvalidOperation),
])
def test_invalid_condition_never_sends(respx_mock, method, target, field, value, error):
    args = dict(type="OCO", quantity="1", order_type="LIMIT", expire_date="2027-01-01",
                first={"orderSide": "SELL", "triggerPrice": "20", "orderPrice": "20"},
                second={"orderSide": "SELL", "triggerPrice": "10", "orderPrice": "10"})
    args[field] = value
    with TossInvestClient("cid", "secret", base_url=BASE) as client:
        with pytest.raises(error):
            getattr(client, method)(**target, **args)
    assert not respx_mock.calls


@respx.mock
def test_decimal_order_values_on_wire():
    respx.post(f"{BASE}/oauth2/token").respond(json={
        "access_token": "tok", "token_type": "Bearer", "expires_in": 3600})
    orders = respx.post(f"{BASE}/api/v1/orders").respond(json={"result": {"orderId": "o1"}})
    conditions = respx.post(f"{BASE}/api/v1/conditional-orders").respond(
        json={"result": {"conditionalOrderId": "c1"}})
    leg = {"orderSide": "SELL", "triggerPrice": Decimal("12.30"), "orderPrice": "12.25"}
    with TossInvestClient("cid", "secret", base_url=BASE, account_seq=1) as client:
        client.place_order(symbol="AAPL", side="BUY", order_type="LIMIT",
                           quantity=1, price=Decimal("12.30"))
        client.create_conditional_order(symbol="AAPL", type="SINGLE", quantity=1,
                                        order_type="LIMIT", expire_date="2027-01-01", first=leg)

    order = json.loads(orders.calls.last.request.content)
    assert (order["quantity"], order["price"]) == ("1", "12.30")
    condition = json.loads(conditions.calls.last.request.content)
    assert condition["quantity"] == "1"
    assert condition["first"] == {**leg, "triggerPrice": "12.30"}
    assert isinstance(leg["triggerPrice"], Decimal)


@pytest.mark.parametrize("values", [
    dict(order_type="MARKET", price="1", quantity="1"),
    dict(order_type="LIMIT", quantity="1"),
    dict(order_type="MARKET", price=None),
    dict(order_type="LIMIT", price="2", order_amount="100"),
    dict(order_type="MARKET", quantity="1", order_amount="100"),
    dict(order_type="MARKET", order_amount="100", time_in_force="CLS"),
    dict(order_type="LIMIT", quantity="1", price="1_000"),
    dict(order_type="LIMIT", quantity="1", price=Decimal("1E+30")),
])
def test_invalid_order_shape_rejected_before_auth(respx_mock, values):
    with TossInvestClient("cid", "secret", base_url=BASE) as client:
        with pytest.raises(ValueError):
            client.place_order(symbol="AAPL", side="BUY", **values)
    assert not respx_mock.calls


@respx.mock
def test_amount_order_omits_quantity_only_fields():
    respx.post(f"{BASE}/oauth2/token").respond(json={"access_token": "tok", "expires_in": 3600})
    route = respx.post(f"{BASE}/api/v1/orders").respond(json={"result": {"orderId": "o1"}})
    with TossInvestClient("cid", "secret", base_url=BASE, account_seq=1) as client:
        client.place_order(symbol="AAPL", side="BUY", order_type="MARKET", order_amount="10.50")
    body = json.loads(route.calls.last.request.content)
    assert body["orderAmount"] == "10.50"
    assert not body.keys() & {"quantity", "price", "timeInForce"}


@pytest.mark.parametrize("order_type, price", [("LIMIT", None), ("MARKET", "3")])
def test_invalid_modify_price_rejected_before_auth(respx_mock, order_type, price):
    with TossInvestClient("cid", "secret", base_url=BASE) as client:
        with pytest.raises(ValueError):
            client.modify_order("order", order_type=order_type, quantity="2", price=price)
    assert not respx_mock.calls


@pytest.mark.parametrize("method,path,kwargs,bad_receipt", [
    ("place_order", "orders", dict(symbol="AAPL", side="BUY"), {"orderId": " "}),
    ("place_order", "orders", dict(symbol="AAPL", side="BUY", client_order_id="expected"),
     {"orderId": "o1", "clientOrderId": "different"}),
    ("place_order", "orders", dict(symbol="AAPL", side="BUY"), {"private": "masked"}),
    ("modify_order", "orders/o1/modify", dict(order_id="o1"), None),
    ("cancel_order", "orders/o1/cancel", dict(order_id="o1"), []),
    ("create_conditional_order", "conditional-orders", dict(symbol="AAPL"), {"orderId": "o1"}),
    ("modify_conditional_order", "conditional-orders/c1/modify",
     dict(conditional_order_id="c1"), {"conditionalOrderId": 42}),
])
def test_write_requires_a_matching_broker_receipt(respx_mock, method, path, kwargs, bad_receipt):
    from pytossinvest.errors import TossInvestError

    respx_mock.post(f"{BASE}/oauth2/token").respond(json={"access_token": "tok", "expires_in": 3600})
    route = respx_mock.post(f"{BASE}/api/v1/{path}").respond(json={"result": bad_receipt})
    if method != "cancel_order":
        kwargs = dict(kwargs, quantity="1", order_type="MARKET")
    if "conditional" in method:
        kwargs.update(type="SINGLE", expire_date="2027-01-31",
                      first={"orderSide": "SELL", "triggerPrice": "5"})
    with TossInvestClient("cid", "secret", base_url=BASE, account_seq=1) as client:
        with pytest.raises(TossInvestError, match="invalid-response") as exc:
            getattr(client, method)(**kwargs)
    assert exc.value.http_status == 200
    assert "masked" not in str(exc.value)
    lookup = "list_conditional_orders" if "conditional" in method else "list_orders"
    assert lookup in str(exc.value)
    assert route.call_count == 1


def test_invalid_oauth_response_is_not_reported_as_a_submitted_order(respx_mock):
    from pytossinvest import OAuthError

    respx_mock.post(f"{BASE}/oauth2/token").respond(json={"expires_in": 3600})
    with TossInvestClient("cid", "secret", base_url=BASE, account_seq=1) as client:
        with pytest.raises(OAuthError, match="invalid-response"):
            client.place_order(symbol="AAPL", side="BUY", order_type="MARKET", quantity="1")
    assert len(respx_mock.calls) == 1
