"""拒付后同页换卡：failed Payment + 仍开放的 Stripe PI 应可 revive。"""
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from app import db
from app.models import (
    Booking,
    BookingPackage,
    Client,
    InstallmentPayment,
    Payment,
    Trip,
    TripPackage,
)


def test_intent_revives_failed_installment_payment(app, client):
    with app.app_context():
        trip = Trip.query.first()
        pkg = TripPackage.query.filter_by(trip_id=trip.id).first() if trip else None
        if not trip or not pkg:
            return

        client_row = Client.query.filter_by(email='decline-retry@example.com').first()
        if not client_row:
            client_row = Client(name='Decline Retry', email='decline-retry@example.com')
            db.session.add(client_row)
            db.session.flush()

        old = Booking.query.filter_by(order_number='2609QA-DECLINE').first()
        if old:
            Payment.query.filter_by(booking_id=old.id).delete()
            InstallmentPayment.query.filter_by(booking_id=old.id).delete()
            BookingPackage.query.filter_by(booking_id=old.id).delete()
            db.session.delete(old)
            db.session.commit()

        booking = Booking(
            trip_id=trip.id,
            client_id=client_row.id,
            order_number='2609QA-DECLINE',
            status='deposit_paid',
            amount_paid=200.0,
            buyer_email='decline-retry@example.com',
            buyer_first_name='Decline',
            buyer_last_name='Retry',
            passenger_count=1,
        )
        db.session.add(booking)
        db.session.flush()
        db.session.add(
            BookingPackage(
                booking_id=booking.id,
                package_id=pkg.id,
                quantity=1,
                payment_plan_type='deposit_installment',
                amount_paid=200.0,
                status='deposit_paid',
                unit_price=float(pkg.price or 2000),
            )
        )
        inst = InstallmentPayment(
            booking_id=booking.id,
            installment_number=3,
            amount=500.0,
            due_date=date.today(),
            status='pending',
            payment_intent_id='pi_decline_retry_test',
        )
        db.session.add(inst)
        db.session.flush()
        pay = Payment(
            booking_id=booking.id,
            client_id=client_row.id,
            trip_id=trip.id,
            amount=500.0,
            status='failed',
            currency='usd',
            stripe_payment_intent_id='pi_decline_retry_test',
            installment_payment_id=inst.id,
            base_amount_cents=50000,
            final_amount_cents=50000,
        )
        db.session.add(pay)
        db.session.commit()
        inst_id = inst.id
        pay_id = pay.id

    fake_pi = SimpleNamespace(
        id='pi_decline_retry_test',
        status='requires_payment_method',
        amount=50000,
        currency='usd',
        metadata={},
        last_payment_error={'message': 'card_declined'},
    )

    with patch('app.routes.retrieve_payment_intent', return_value=fake_pi), patch(
        'app.routes.retrieve_payment_method_details',
        return_value=('credit', 'visa', 'card'),
    ), patch('app.routes.calculate_fee', return_value=0), patch(
        'app.routes.update_payment_intent_amount',
        return_value=fake_pi,
    ):
        resp = client.post(
            '/api/payment/intent',
            json={
                'installment_id': inst_id,
                'payment_method_id': 'pm_card_visa',
                'payment_plan': 'installment',
            },
        )

    assert resp.status_code == 200, resp.get_json()
    with app.app_context():
        revived = Payment.query.get(pay_id)
        assert revived is not None
        assert revived.status == 'pending'
