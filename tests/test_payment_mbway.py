import json

import pytest
import responses
from django.test import RequestFactory
from django_scopes import scopes_disabled
from pretix.base.models import OrderPayment
from pretix.base.payment import PaymentException

from pretix_eupago.payment import MBWAY_URL, EupagoMBWAY

from .conftest import make_payment


@pytest.fixture
def provider(event):
    event.settings.set("eupago_api_key", "test-api-key")
    event.settings.set("eupago_sandbox", True)
    return EupagoMBWAY(event)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "raw_phone,expected",
    [
        ("912345678", "912345678"),
        ("351912345678", "912345678"),
        ("+351912345678", "912345678"),
        (" 912 345 678 ", "912345678"),
        ("00351 912-345-678", "912345678"),
        ("+351\t912.345.678", "912345678"),
        ("912 345 678", "912345678"),
    ],
)
@responses.activate
def test_execute_payment_normalizes_phone(provider, order, raw_phone, expected):
    payment = make_payment(
        order, provider.identifier, info=json.dumps({"phone": raw_phone})
    )
    responses.add(
        responses.POST,
        MBWAY_URL["sandbox"],
        json={"transactionStatus": "Success", "transactionID": "abc-123"},
        status=201,
    )

    provider.execute_payment(RequestFactory().post("/"), payment)

    sent = json.loads(responses.calls[0].request.body)["payment"]
    assert sent["customerPhone"] == expected
    assert sent["countryCode"] == "+351"
    info = json.loads(payment.info)
    assert info["phone"] == expected
    assert info["transactionID"] == "abc-123"
    assert info["identifier"] == f"{order.code}-{payment.pk}"
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING


@pytest.mark.django_db
def test_execute_payment_without_phone_raises(provider, order):
    payment = make_payment(order, provider.identifier, info=json.dumps({}))
    request = RequestFactory().post("/")
    request.session = {}

    with pytest.raises(PaymentException):
        provider.execute_payment(request, payment)


@pytest.mark.django_db
@responses.activate
def test_execute_payment_falls_back_to_session_phone(provider, order):
    payment = make_payment(order, provider.identifier, info=json.dumps({}))
    responses.add(
        responses.POST,
        MBWAY_URL["sandbox"],
        json={"transactionStatus": "Success", "transactionID": "abc-123"},
        status=201,
    )

    request = RequestFactory().post("/")
    request.session = {f"payment_{provider.identifier}_phone": "912345678"}

    provider.execute_payment(request, payment)

    info = json.loads(payment.info)
    assert info["phone"] == "912345678"


@pytest.mark.django_db
@responses.activate
def test_execute_payment_http_error_raises(provider, order):
    payment = make_payment(
        order, provider.identifier, info=json.dumps({"phone": "912345678"})
    )
    responses.add(
        responses.POST, MBWAY_URL["sandbox"], json={"error": "server error"}, status=500
    )

    with pytest.raises(PaymentException):
        provider.execute_payment(RequestFactory().post("/"), payment)


@pytest.mark.django_db
@pytest.mark.parametrize("raw_phone", ["+44 7700 900123", "212345678", "91234"])
@responses.activate
def test_execute_payment_rejects_non_portuguese_mobile(provider, order, raw_phone):
    payment = make_payment(
        order, provider.identifier, info=json.dumps({"phone": raw_phone})
    )

    with pytest.raises(PaymentException):
        provider.execute_payment(RequestFactory().post("/"), payment)
    assert len(responses.calls) == 0  # never sent to euPago with a made-up +351


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status,body",
    [
        (
            400,
            {
                "transactionStatus": "Rejected",
                "code": "PHONE_NOT_REGISTERED",
                "text": "x",
            },
        ),
        (200, {"transactionStatus": "Rejected"}),
        (201, {"transactionStatus": "Success"}),  # no transactionID
        (200, {}),
    ],
)
@responses.activate
def test_execute_payment_refused_request_raises(provider, order, status, body):
    payment = make_payment(
        order, provider.identifier, info=json.dumps({"phone": "912345678"})
    )
    responses.add(responses.POST, MBWAY_URL["sandbox"], json=body, status=status)

    with pytest.raises(PaymentException, match="registered with MB WAY"):
        provider.execute_payment(RequestFactory().post("/"), payment)
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED


@pytest.mark.django_db
def test_payment_prepare_rejects_invalid_phone(provider, order):
    payment = make_payment(order, provider.identifier)
    request = RequestFactory().post(
        "/",
        data={
            "payment": provider.identifier,
            "payment_eupago_mbway-phone": "+44 7700 900123",
        },
    )
    request.session = {}

    assert provider.payment_prepare(request, payment) is False


@pytest.mark.django_db
def test_payment_prepare_stores_phone(provider, order):
    payment = make_payment(order, provider.identifier)
    request = RequestFactory().post(
        "/",
        data={
            "payment": provider.identifier,
            "payment_eupago_mbway-phone": "+351 912 345 678",
        },
    )
    request.session = {}

    assert provider.payment_prepare(request, payment) is True
    assert json.loads(payment.info) == {"phone": "912345678"}
    assert provider.payment_is_valid_session(request) is True


@pytest.mark.django_db
@responses.activate
def test_pay_from_order_page_reaches_eupago(event, order, client):
    """
    Paying from the order page (approved orders, retries, method changes) goes through
    pretix's own views, which check payment_is_valid_session before execute_payment.
    """
    event.settings.set("eupago_api_key", "test-key")
    event.settings.set("payment_eupago_mbway__enabled", True)
    responses.add(
        responses.POST,
        MBWAY_URL["production"],
        json={"transactionStatus": "Success", "transactionID": "abc-123"},
    )
    base = f"/{event.organizer.slug}/{event.slug}/order/{order.code}/{order.secret}"

    resp = client.post(
        f"{base}/pay/change",
        {"payment": "eupago_mbway", "payment_eupago_mbway-phone": "912 345 678"},
    )
    with scopes_disabled():
        payment = order.payments.get()
    confirm_url = f"{base}/pay/{payment.pk}/confirm"
    assert resp.status_code == 302
    assert resp["Location"].endswith(confirm_url)

    resp = client.get(confirm_url)
    assert resp.status_code == 200
    assert "912345678" in resp.content.decode()

    client.post(confirm_url)
    payment.refresh_from_db()
    assert len(responses.calls) == 1
    assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert payment.info_data["transactionID"] == "abc-123"


@pytest.mark.django_db
def test_payment_prepare_invalid_form_returns_false(provider, order):
    payment = make_payment(order, provider.identifier)
    request = RequestFactory().post("/", data={"payment": provider.identifier})
    request.session = {}

    assert provider.payment_prepare(request, payment) is False


@pytest.mark.django_db
def test_matching_id_and_api_payment_details(provider, order):
    payment = make_payment(
        order, provider.identifier, info=json.dumps({"transactionID": "abc-123"})
    )

    assert provider.matching_id(payment) == "abc-123"
    assert provider.api_payment_details(payment) == {"transaction_id": "abc-123"}


@pytest.mark.django_db
def test_shred_payment_info_redacts_phone(provider, order):
    payment = make_payment(
        order,
        provider.identifier,
        info=json.dumps({"phone": "912345678", "transactionID": "abc-123"}),
    )

    provider.shred_payment_info(payment)

    info = json.loads(payment.info)
    assert info["phone"] == "*** redacted ***"
    assert info["transactionID"] == "abc-123"
