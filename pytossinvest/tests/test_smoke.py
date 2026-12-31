import pytossinvest


def test_version_exposed():
    assert pytossinvest.__version__ == "0.0.6"


def test_public_return_annotations_resolve():
    from typing import get_type_hints
    client = pytossinvest.TossInvestClient
    assert get_type_hints(client.get_buying_power)["return"] is pytossinvest.BuyingPower
    assert get_type_hints(client.place_order)["return"] is pytossinvest.OrderResponse
