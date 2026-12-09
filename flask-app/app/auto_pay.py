"""
Auto Pay helpers: Stripe Customer / PaymentMethod, enable/disable, due-day card or ACH charge.
"""

from __future__ import annotations

from datetime import datetime

import stripe
from flask import current_app, url_for

from app import db
from app.models import Booking, InstallmentPayment, Payment
from app.utils import pacific_today


def _stripe_ready():
    key = current_app.config.get('STRIPE_SECRET_KEY')
    if not key:
        return False
    stripe.api_key = key
    return True


def ensure_stripe_customer_for_booking(booking, *, email=None, name=None):
    """
    Return Stripe Customer id for booking; create if missing.
    Does not commit.
    """
    if not booking:
        return None
    if booking.stripe_customer_id:
        return booking.stripe_customer_id
    if not _stripe_ready():
        return None

    email = (email or booking.buyer_email or '').strip() or None
    name = (name or booking.buyer_name or '').strip() or None
    try:
        customer = stripe.Customer.create(
            email=email,
            name=name,
            metadata={
                'booking_id': str(booking.id),
                'order_number': str(booking.order_number or ''),
            },
        )
        booking.stripe_customer_id = customer.id
        return customer.id
    except Exception as e:
        current_app.logger.error(
            'Auto Pay: create Customer failed booking=%s: %s', booking.id, e
        )
        return None


def ensure_stripe_customer_from_buyer(*, email, name=None, metadata=None):
    """Create a Stripe Customer before Booking exists (PendingBooking / PI create)."""
    if not _stripe_ready():
        return None
    email = (email or '').strip() or None
    if not email:
        return None
    try:
        customer = stripe.Customer.create(
            email=email,
            name=(name or '').strip() or None,
            metadata=metadata or {},
        )
        return customer.id
    except Exception as e:
        current_app.logger.error('Auto Pay: create Customer (pre-booking) failed: %s', e)
        return None


def attach_payment_method_to_customer(customer_id, payment_method_id):
    """Attach PM to Customer if not already; return True on success."""
    if not customer_id or not payment_method_id or not _stripe_ready():
        return False
    try:
        pm = stripe.PaymentMethod.retrieve(payment_method_id)
        existing = getattr(pm, 'customer', None)
        if existing and existing != customer_id:
            # Already on another customer — cannot re-attach; leave as-is
            current_app.logger.warning(
                'Auto Pay: PM %s already on customer %s (wanted %s)',
                payment_method_id,
                existing,
                customer_id,
            )
            return False
        if not existing:
            stripe.PaymentMethod.attach(payment_method_id, customer=customer_id)
        return True
    except Exception as e:
        current_app.logger.error(
            'Auto Pay: attach PM %s to %s failed: %s',
            payment_method_id,
            customer_id,
            e,
        )
        return False


def list_customer_payment_methods(customer_id):
    """Return list of dicts: id, type, brand, last4, label."""
    if not customer_id or not _stripe_ready():
        return []
    methods = []
    try:
        for pm_type in ('card', 'us_bank_account'):
            resp = stripe.PaymentMethod.list(customer=customer_id, type=pm_type, limit=20)
            for pm in (resp.data or []):
                methods.append(_pm_display(pm))
    except Exception as e:
        current_app.logger.error('Auto Pay: list PMs failed customer=%s: %s', customer_id, e)
    return methods


def _pm_display(pm):
    pm_id = getattr(pm, 'id', None) or ''
    pm_type = getattr(pm, 'type', None) or 'unknown'
    brand = ''
    last4 = ''
    if pm_type == 'card' and getattr(pm, 'card', None):
        brand = (pm.card.get('brand') if isinstance(pm.card, dict) else getattr(pm.card, 'brand', '')) or ''
        last4 = (pm.card.get('last4') if isinstance(pm.card, dict) else getattr(pm.card, 'last4', '')) or ''
        label = f"{brand.title() if brand else 'Card'} ···· {last4}".strip()
    elif pm_type == 'us_bank_account' and getattr(pm, 'us_bank_account', None):
        bank = pm.us_bank_account
        brand = (bank.get('bank_name') if isinstance(bank, dict) else getattr(bank, 'bank_name', '')) or 'Bank'
        last4 = (bank.get('last4') if isinstance(bank, dict) else getattr(bank, 'last4', '')) or ''
        label = f"{brand} ···· {last4}".strip()
    else:
        label = pm_type
    return {
        'id': pm_id,
        'type': pm_type,
        'brand': brand,
        'last4': last4,
        'label': label,
    }


def payment_method_id_from_intent(payment_intent):
    """Extract PM id from Stripe PI dict/object."""
    if not payment_intent:
        return None
    if isinstance(payment_intent, dict):
        pm = payment_intent.get('payment_method')
    else:
        pm = getattr(payment_intent, 'payment_method', None)
    if isinstance(pm, str):
        return pm
    if pm is not None and hasattr(pm, 'id'):
        return pm.id
    return None


def sync_auto_pay_after_successful_payment(booking, payment, payment_intent=None):
    """
    After a succeeded payment: ensure Customer + attach PM.
    If booking.auto_pay_opt_in and not yet enabled → enable with this PM.
    Does not commit.
    """
    if not booking or not payment:
        return
    # Only meaningful for installment / deposit plans
    has_installments = (
        InstallmentPayment.query.filter_by(booking_id=booking.id).count() > 0
    )
    if not has_installments and not booking.auto_pay_opt_in and not booking.auto_pay_enabled:
        return

    pm_id = (
        getattr(payment, 'payment_method_id', None)
        or payment_method_id_from_intent(payment_intent)
        or ((payment.payment_metadata or {}).get('payment_method_id') if payment.payment_metadata else None)
    )
    customer_id = booking.stripe_customer_id or getattr(payment, 'stripe_customer_id', None)
    if not customer_id and isinstance(payment_intent, dict):
        customer_id = payment_intent.get('customer')
    elif payment_intent is not None and not isinstance(payment_intent, dict):
        customer_id = getattr(payment_intent, 'customer', None) or customer_id

    if not customer_id:
        customer_id = ensure_stripe_customer_for_booking(booking)

    if customer_id and pm_id:
        if attach_payment_method_to_customer(customer_id, pm_id):
            booking.stripe_customer_id = customer_id
            payment.stripe_customer_id = payment.stripe_customer_id or customer_id
            payment.payment_method_id = payment.payment_method_id or pm_id

    # First-time enable from signup checkbox
    if booking.auto_pay_opt_in and not booking.auto_pay_enabled and pm_id and booking.stripe_customer_id:
        enable_auto_pay(booking, pm_id, source='signup')


def enable_auto_pay(booking, payment_method_id, *, source='customer'):
    """Enable Auto Pay with given PM. Does not commit. Returns (ok, error_message)."""
    if not booking:
        return False, 'Booking not found'
    if booking.status == 'cancelled':
        return False, 'Booking is cancelled'
    if not payment_method_id:
        return False, 'Select a payment method'
    customer_id = booking.stripe_customer_id or ensure_stripe_customer_for_booking(booking)
    # Local visual / fixture PMs — skip Stripe attach (not a real PaymentMethod).
    is_dummy_pm = str(payment_method_id).startswith('pm_dummy_')
    if not is_dummy_pm:
        if not customer_id:
            return False, 'Could not create payment profile'
        if not attach_payment_method_to_customer(customer_id, payment_method_id):
            return False, 'Could not save payment method'
    elif not customer_id:
        customer_id = 'cus_dummy_local'
    booking.stripe_customer_id = customer_id
    booking.auto_pay_payment_method_id = payment_method_id
    booking.auto_pay_enabled = True
    booking.auto_pay_opt_in = True
    booking.auto_pay_enabled_at = datetime.utcnow()
    booking.auto_pay_disabled_at = None
    booking.auto_pay_last_error = None
    current_app.logger.info(
        'Auto Pay enabled booking=%s pm=%s source=%s',
        booking.id,
        payment_method_id,
        source,
    )
    return True, None


# Hard product rule (2026-12-08): Auto Pay default card may change ONLY when the
# customer just entered a NEW card (fresh SetupIntent) and that return is applied
# immediately — never from old tabs, email history, replayed redirect URLs, or
# other side effects. Picking a previously saved card on the form cannot replace
# an existing default (see manage_auto_pay POST). Admin restore remains an ops exception.
SETUP_INTENT_RETURN_MAX_AGE_SEC = 60 * 60  # 1 hour


def setup_intent_return_decision(booking, setup_intent, *, now=None):
    """
    Decide whether a Stripe SetupIntent return URL may set/change Auto Pay default.

    Allowed only as the immediate completion of entering a new card:
    - SetupIntent created within SETUP_INTENT_RETURN_MAX_AGE_SEC
    - and not older than booking.auto_pay_enabled_at (blocks replay of earlier cards)

    Returns (apply: bool, reason: str):
    apply | already_current | stale_setup_intent | expired_setup_intent | missing_pm
    """
    pm_id = getattr(setup_intent, 'payment_method', None)
    if pm_id is not None and not isinstance(pm_id, str):
        pm_id = getattr(pm_id, 'id', None)
    pm_id = (pm_id or '').strip() or None
    if not pm_id:
        return False, 'missing_pm'

    current_pm = (getattr(booking, 'auto_pay_payment_method_id', None) or '').strip() or None
    if (
        current_pm
        and current_pm == pm_id
        and bool(getattr(booking, 'auto_pay_enabled', False))
    ):
        return False, 'already_current'

    created_ts = getattr(setup_intent, 'created', None)
    try:
        si_created = datetime.utcfromtimestamp(int(created_ts)) if created_ts is not None else None
    except (TypeError, ValueError, OSError):
        si_created = None

    now_utc = now or datetime.utcnow()
    if getattr(now_utc, 'tzinfo', None):
        now_utc = now_utc.replace(tzinfo=None)

    if si_created is None:
        # Cannot prove this is a fresh card-entry completion → do not change card.
        return False, 'expired_setup_intent'

    age_sec = (now_utc - si_created).total_seconds()
    if age_sec < 0:
        age_sec = 0
    if age_sec > SETUP_INTENT_RETURN_MAX_AGE_SEC:
        return False, 'expired_setup_intent'

    enabled_at = getattr(booking, 'auto_pay_enabled_at', None)
    if enabled_at is not None:
        ea = enabled_at.replace(tzinfo=None) if getattr(enabled_at, 'tzinfo', None) else enabled_at
        if si_created < ea:
            return False, 'stale_setup_intent'

    return True, 'apply'


def customer_may_switch_saved_payment_method(booking, payment_method_id):
    """
    Customer form may enable Auto Pay with a saved PM only when it does not
    *replace* an existing different default. Changing the default requires
    entering a new card (SetupIntent), not selecting another saved card.
    """
    pm_id = (payment_method_id or '').strip() or None
    if not pm_id:
        return False, 'Select a payment method'
    current = (getattr(booking, 'auto_pay_payment_method_id', None) or '').strip() or None
    if current and current != pm_id:
        return False, (
            'To change your card, enter a new payment method below. '
            'A previously saved card cannot replace the current default.'
        )
    return True, None


def disable_auto_pay(booking, *, source='customer'):
    """Turn off Auto Pay. Does not commit."""
    if not booking:
        return False, 'Booking not found'
    booking.auto_pay_enabled = False
    booking.auto_pay_disabled_at = datetime.utcnow()
    # Keep payment_method_id / customer for re-enable
    current_app.logger.info('Auto Pay disabled booking=%s source=%s', booking.id, source)
    return True, None


def auto_pay_manage_url(booking):
    from app.utils import generate_auto_pay_token

    token = generate_auto_pay_token(booking.id)
    try:
        return url_for('main.manage_auto_pay', booking_id=booking.id, token=token, _external=True)
    except Exception:
        base = (current_app.config.get('BASE_URL') or 'https://nhtours.com').rstrip('/')
        return f'{base}/booking/{booking.id}/auto-pay?token={token}'


def payment_methods_for_booking(booking):
    """
    Stripe Customer PMs for this booking, plus any stored booking.auto_pay_payment_method_id
    not already in the list (e.g. local dummy / orphaned id).
    """
    methods = list_customer_payment_methods(getattr(booking, 'stripe_customer_id', None))
    stored = (getattr(booking, 'auto_pay_payment_method_id', None) or '').strip()
    if stored and not any(m.get('id') == stored for m in methods):
        if stored.startswith('pm_dummy_'):
            label = 'Demo card ···· 4242'
            pm_type = 'card'
        else:
            label = f'Saved method ({stored[:18]}…)' if len(stored) > 18 else f'Saved method ({stored})'
            pm_type = 'unknown'
        methods.insert(0, {
            'id': stored,
            'type': pm_type,
            'brand': '',
            'last4': '',
            'label': label,
        })
    return methods


def send_auto_pay_invite_email(booking):
    """Email customer the Auto Pay manage/enable link. Returns (ok, message)."""
    from flask import render_template
    from app.utils import send_email_via_ses

    if not booking:
        return False, 'Booking not found'
    email = (booking.buyer_email or '').strip()
    if not email and booking.client:
        email = (booking.client.email or '').strip()
    if not email:
        return False, 'No buyer email on this booking'

    trip_title = booking.trip.title if booking.trip else 'your trip'
    order_label = booking.order_number or f'#{booking.id}'
    auto_pay_url = auto_pay_manage_url(booking)
    customer_name = booking.buyer_first_name or 'Customer'
    subject = f'Enable Auto Pay — {trip_title} ({order_label})'
    context = {
        'customer_name': customer_name,
        'trip_title': trip_title,
        'order_number': order_label,
        'auto_pay_url': auto_pay_url,
        'subject_line': subject,
    }
    try:
        html_body = render_template('emails/auto_pay_invite.html', **context)
        text_body = render_template('emails/auto_pay_invite.txt', **context)
    except Exception as e:
        current_app.logger.error('Auto Pay invite template failed: %s', e)
        return False, 'Could not render email'

    sender = current_app.config.get('SENDER_EMAIL') or current_app.config.get(
        'RECIPIENT_EMAIL', 'info@nhtours.com'
    )
    ok, msg = send_email_via_ses(sender, email, subject, html_body, text_body)
    if ok:
        current_app.logger.info(
            'Auto Pay invite emailed booking=%s to=%s', booking.id, email
        )
    return ok, msg if not ok else f'Sent to {email}'


def booking_has_installment_plan(booking):
    if not booking:
        return False
    return (
        InstallmentPayment.query.filter(
            InstallmentPayment.booking_id == booking.id,
            InstallmentPayment.status != 'cancelled',
        ).count()
        > 0
    )


def find_due_auto_pay_installments(today=None):
    """
    Unpaid installments due today (or earlier) on Auto Pay–enabled bookings.
    One row per booking: earliest unpaid due date (anchor for catch-up).
    """
    today = today or pacific_today()
    rows = (
        InstallmentPayment.query.join(Booking, InstallmentPayment.booking_id == Booking.id)
        .filter(
            Booking.auto_pay_enabled.is_(True),
            Booking.status != 'cancelled',
            InstallmentPayment.status.in_(('pending', 'overdue')),
            InstallmentPayment.due_date <= today,
            Booking.auto_pay_payment_method_id.isnot(None),
            Booking.stripe_customer_id.isnot(None),
        )
        .order_by(InstallmentPayment.booking_id, InstallmentPayment.due_date.asc())
        .all()
    )
    # Deduplicate by booking: first (earliest due) unpaid
    seen = set()
    out = []
    for inst in rows:
        if inst.booking_id in seen:
            continue
        seen.add(inst.booking_id)
        out.append(inst)
    return out


def charge_installment_via_auto_pay(installment, *, card_only=False):
    """
    Off-session charge for catch-up amount on due day (card or ACH).

    Returns (ok, detail).
    - Card succeeded → settle ledger immediately.
    - ACH processing → create local Payment(processing) immediately (lock), return ok.
    - card_only=True keeps legacy ach_deferred for tests / forced card-only runs.
    """
    from app.payments import (
        booking_has_processing_ach_payment,
        calculate_fee,
        catch_up_amount_cents,
        catch_up_metadata_fields,
        catch_up_summary_items,
        installment_has_processing_ach,
        payment_covers_installment,
        retrieve_payment_method_details,
        safe_cancel_payment_intent,
        succeeded_payment_covers_installment,
        _normalize_metadata,
    )

    booking = installment.booking
    if not booking or not booking.auto_pay_enabled:
        return False, 'auto_pay_disabled'
    if not booking.auto_pay_payment_method_id or not booking.stripe_customer_id:
        return False, 'missing_payment_method'
    inst_status = (getattr(installment, 'status', None) or '')
    if inst_status in ('paid', 'cancelled'):
        return False, 'already_settled'
    if installment_has_processing_ach(installment) or booking_has_processing_ach_payment(booking.id):
        return False, 'ach_processing'
    try:
        if succeeded_payment_covers_installment(installment):
            return False, 'already_settled'
    except Exception as e:
        try:
            current_app.logger.warning(
                'Auto Pay cover check failed installment=%s: %s',
                getattr(installment, 'id', None),
                e,
            )
        except Exception:
            pass

    def _settle_succeeded_intent(intent_obj, pi_id):
        from app.routes import _stripe_intent_as_dict, handle_payment_intent_succeeded

        try:
            handle_payment_intent_succeeded(_stripe_intent_as_dict(intent_obj))
            booking.auto_pay_last_error = None
            return True, pi_id
        except Exception as e:
            booking.auto_pay_last_error = f'settle_failed:{e}'[:500]
            current_app.logger.error(
                'Auto Pay settle failed pi=%s: %s', pi_id, e, exc_info=True
            )
            return False, f'settle_failed:{e}'

    def _ensure_processing_payment(pi_id, *, amount_dollars, meta, funding_v, brand_v, pm_type_v,
                                   base_cents_v, fee_cents_v, final_cents_v, pm_id_v):
        """Create/upgrade Payment to processing so ACH locks apply before webhook."""
        pay = Payment.query.filter_by(stripe_payment_intent_id=pi_id).first()
        if pay and pay.status == 'succeeded':
            return pay
        if not pay:
            pay = Payment(
                booking_id=booking.id,
                client_id=booking.client_id,
                trip_id=booking.trip_id,
                amount=amount_dollars,
                stripe_payment_intent_id=pi_id,
                installment_payment_id=installment.id,
                status='processing',
                currency='usd',
                payment_metadata=meta,
            )
            db.session.add(pay)
        else:
            if pay.status != 'succeeded':
                pay.status = 'processing'
            pay.amount = amount_dollars
            pay.payment_metadata = meta
            pay.installment_payment_id = pay.installment_payment_id or installment.id
        pay.payment_method_type = pm_type_v
        pay.funding = funding_v
        pay.brand = brand_v
        pay.base_amount_cents = base_cents_v
        pay.fee_cents = fee_cents_v
        pay.final_amount_cents = final_cents_v
        pay.payment_method_id = pm_id_v
        pay.stripe_customer_id = booking.stripe_customer_id
        return pay

    # 客户可能已打开付款链接留下 pending Payment / PI — 避免双扣；
    # Stripe 已成功 → 只 settle；已作废 → 作废本地 pending 后可新建；真正进行中才 block。
    open_pay = (
        Payment.query.filter(
            Payment.booking_id == booking.id,
            Payment.status.in_(('pending', 'processing')),
        )
        .order_by(Payment.id.desc())
        .all()
    )
    for pay in open_pay:
        if not payment_covers_installment(pay, installment):
            continue
        pi_id = (getattr(pay, 'stripe_payment_intent_id', None) or '').strip()
        if not pi_id or not _stripe_ready():
            return False, 'open_payment_in_progress'
        try:
            existing_intent = stripe.PaymentIntent.retrieve(pi_id)
            st = getattr(existing_intent, 'status', None)
        except Exception as e:
            current_app.logger.warning(
                'Auto Pay retrieve open Payment PI %s failed: %s', pi_id, e
            )
            return False, 'open_payment_in_progress'

        if st == 'succeeded':
            return _settle_succeeded_intent(existing_intent, pi_id)
        if st in (
            'processing',
            'requires_action',
            'requires_confirmation',
            'requires_capture',
        ):
            return False, 'open_payment_in_progress'
        # canceled / requires_payment_method 等：本地 pending 已无有效扣款，放行新建
        pay.status = 'canceled'
        meta = dict(pay.payment_metadata or {}) if isinstance(pay.payment_metadata, dict) else {}
        meta['voided_attempt'] = True
        meta['hidden_from_admin_history'] = True
        pay.payment_metadata = meta
        if getattr(installment, 'payment_intent_id', None) == pi_id:
            installment.payment_intent_id = None
        current_app.logger.info(
            'Auto Pay voiding stale open Payment id=%s pi=%s status=%s',
            getattr(pay, 'id', None),
            pi_id,
            st,
        )

    summary_items = catch_up_summary_items(installment)
    base_cents = catch_up_amount_cents(installment)
    if base_cents <= 0:
        return False, 'zero_amount'
    # 不以 calculate_booking_total.amount_due 作为 already_settled：
    # 退款会降低 amount_paid 又减 refunded，可能把仍有 pending 分期的单算成 due=$0。

    if not _stripe_ready():
        return False, 'stripe_not_configured'

    pm_id = booking.auto_pay_payment_method_id
    try:
        pm_obj = stripe.PaymentMethod.retrieve(pm_id)
        stripe_pm_type = getattr(pm_obj, 'type', None) or ''
    except Exception as e:
        booking.auto_pay_last_error = f'pm_retrieve_failed:{e}'[:500]
        current_app.logger.error(
            'Auto Pay PM retrieve failed booking=%s pm=%s: %s',
            booking.id,
            pm_id,
            e,
        )
        return False, 'pm_retrieve_failed'

    if stripe_pm_type == 'us_bank_account' and card_only:
        return False, 'ach_deferred'

    is_ach = stripe_pm_type == 'us_bank_account'
    funding, brand, pm_type = retrieve_payment_method_details(pm_id)
    if is_ach:
        funding, brand, pm_type = 'ach', 'us_bank', 'us_bank_account'
        fee_cents = 0
    else:
        fee_cents = calculate_fee(base_cents, funding, brand)
    final_cents = int(base_cents) + int(fee_cents or 0)

    catch_meta = catch_up_metadata_fields(installment, summary_items=summary_items)
    metadata = {
        'payment_flow': 'auto_pay',
        'payment_plan': 'installment',
        'payment_step': catch_meta.get('payment_step') or 'installment',
        'booking_id': str(booking.id),
        'installment_id': str(installment.id),
        'auto_pay': '1',
        'base_amount': str(base_cents),
        'fee': str(fee_cents),
        'final_amount': str(final_cents),
        'funding': funding,
        'brand': brand,
        'payment_method_type': pm_type,
        'payment_method_id': pm_id,
        **{k: str(v) for k, v in catch_meta.items() if v is not None},
    }
    order_number = getattr(booking, 'order_number', None)
    if order_number:
        metadata['order_number'] = str(order_number)

    # 已有 PI：succeeded 只 settle；进行中 block；其它先 cancel 再 create
    existing_pi_id = getattr(installment, 'payment_intent_id', None)
    if existing_pi_id:
        try:
            existing_intent = stripe.PaymentIntent.retrieve(existing_pi_id)
            st = getattr(existing_intent, 'status', None)
            if st == 'succeeded':
                return _settle_succeeded_intent(existing_intent, existing_pi_id)
            if st in (
                'processing',
                'requires_action',
                'requires_confirmation',
                'requires_capture',
            ):
                return False, 'open_payment_in_progress'
            safe_cancel_payment_intent(
                existing_pi_id, reason=f'auto_pay replace stale pi installment={installment.id}'
            )
            installment.payment_intent_id = None
            db.session.flush()
        except Exception as e:
            current_app.logger.warning(
                'Auto Pay retrieve existing PI %s failed: %s', existing_pi_id, e
            )
            # retrieve 失败时不盲目 create，避免可能双扣
            return False, 'open_payment_in_progress'

    create_kwargs = {
        'amount': int(final_cents),
        'currency': 'usd',
        'customer': booking.stripe_customer_id,
        'payment_method': pm_id,
        'off_session': True,
        'confirm': True,
        'payment_method_types': ['us_bank_account'] if is_ach else ['card'],
        'metadata': _normalize_metadata(metadata),
    }
    if not is_ach:
        create_kwargs['error_on_requires_action'] = True

    try:
        intent = stripe.PaymentIntent.create(**create_kwargs)
    except stripe.error.CardError as e:
        err = getattr(e, 'user_message', None) or str(e)
        booking.auto_pay_last_error = (err or 'card_error')[:500]
        current_app.logger.warning(
            'Auto Pay card decline booking=%s installment=%s: %s',
            booking.id,
            installment.id,
            err,
        )
        return False, err
    except Exception as e:
        booking.auto_pay_last_error = str(e)[:500]
        current_app.logger.error(
            'Auto Pay charge failed booking=%s installment=%s: %s',
            booking.id,
            installment.id,
            e,
            exc_info=True,
        )
        return False, str(e)

    status = getattr(intent, 'status', None)
    installment.payment_intent_id = intent.id
    booking.auto_pay_last_charge_at = datetime.utcnow()
    booking.auto_pay_last_error = None
    amount_dollars = round(final_cents / 100.0, 2)

    if is_ach and status == 'requires_action':
        booking.auto_pay_last_error = 'requires_action'
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            db.session.flush()
        return False, 'requires_action'

    if is_ach and status == 'processing':
        # ACH 异步：立刻落 processing Payment，缩小与 Pay now 的双扣窗口
        _ensure_processing_payment(
            intent.id,
            amount_dollars=amount_dollars,
            meta=metadata,
            funding_v=funding,
            brand_v=brand,
            pm_type_v=pm_type,
            base_cents_v=base_cents,
            fee_cents_v=fee_cents,
            final_cents_v=final_cents,
            pm_id_v=pm_id,
        )
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            db.session.flush()
        try:
            from app.routes import send_order_processing_email

            pay_row = Payment.query.filter_by(stripe_payment_intent_id=intent.id).first()
            if pay_row:
                send_order_processing_email(booking, pay_row, is_new_order=False)
        except Exception as e:
            current_app.logger.warning(
                'Auto Pay ACH processing email failed booking=%s: %s', booking.id, e
            )
        current_app.logger.info(
            'Auto Pay ACH submitted booking=%s installment=%s pi=%s',
            booking.id,
            installment.id,
            intent.id,
        )
        return True, 'ach_processing'

    # 卡成功 / ACH 测试环境瞬成功：尽早落库 PI 再 settle
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        db.session.flush()

    if status == 'succeeded':
        ok, detail = _settle_succeeded_intent(intent, intent.id)
        if not ok:
            # 保留 last_error，同日可重试 re-settle；勿当成「已成功扣款跳过」
            return False, detail
        return True, intent.id

    booking.auto_pay_last_error = f'status_{status}'[:500]
    try:
        db.session.commit()
    except Exception:
        pass
    return False, f'status_{status}'


def notify_admin_auto_pay_failure(booking, installment, error_detail):
    """Email admin when Auto Pay charge fails (branded admin template)."""
    from flask import render_template
    from app.utils import send_email_via_ses, _email_brand_logo_url
    from app.payments import installment_display_label

    recipient = current_app.config.get('RECIPIENT_EMAIL') or 'info@nhtours.com'
    sender = (
        current_app.config.get('SENDER_EMAIL')
        or current_app.config.get('RECIPIENT_EMAIL')
        or 'nhtours-noreply@nhtours.com'
    )
    order_number = booking.order_number or booking.id
    subject = f'[NH Tours] Auto Pay failed — {order_number}'
    trip_title = booking.trip.title if booking.trip else 'Trip'
    manage_url = None
    if booking.trip_id:
        try:
            manage_url = url_for('admin.manage_trip', id=booking.trip_id, _external=True)
        except Exception:
            base = (current_app.config.get('BASE_URL') or 'https://nhtours.com').rstrip('/')
            manage_url = f'{base}/admin/trips/{booking.trip_id}/manage'

    due_date_label = (
        installment.due_date.strftime('%B %d, %Y') if installment.due_date else 'N/A'
    )
    customer_email = (booking.buyer_email or '').strip() or 'n/a'
    context = {
        'subject_line': subject,
        'brand_subtitle': 'Auto Pay failed',
        'order_number': order_number,
        'customer_name': booking.buyer_name or 'Customer',
        'customer_email': customer_email,
        'trip_title': trip_title,
        'installment_label': installment_display_label(installment),
        'due_date_label': due_date_label,
        'amount': float(installment.amount or 0),
        'error_detail': error_detail or 'Unknown error',
        'manage_url': manage_url,
        'email_logo_url': _email_brand_logo_url(),
    }
    html = render_template('emails/auto_pay_admin_failure_notify.html', **context)
    text = render_template('emails/auto_pay_admin_failure_notify.txt', **context)
    send_email_via_ses(sender, recipient, subject, html, text)
