import json
import math
import stripe
from flask import current_app
from datetime import datetime, date, timedelta


def _normalize_metadata(metadata):
    """
    Stripe metadata only accepts string values.
    """
    if not metadata:
        return {}
    normalized = {}
    for key, value in metadata.items():
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple)):
            normalized[key] = json.dumps(value, ensure_ascii=True)
        else:
            normalized[key] = str(value)
    return normalized


def build_booking_metadata(booking, extra=None):
    """
    Build a consistent metadata payload for Stripe objects.
    """
    base = {
        'booking_id': booking.id,
        'trip_id': booking.trip_id,
        'trip_title': booking.trip.title if booking.trip else '',
        'trip_slug': booking.trip.slug if booking.trip else '',
        'client_id': booking.client_id,
        'buyer_email': booking.buyer_email,
        'buyer_name': f"{booking.buyer_first_name or ''} {booking.buyer_last_name or ''}".strip(),
    }
    if getattr(booking, 'order_number', None):
        base['order_number'] = booking.order_number
    if extra:
        base.update(extra)
    return _normalize_metadata(base)


def create_checkout_session(booking, line_items, success_url, cancel_url, mode='payment', metadata=None):
    """
    创建一个 Stripe Checkout 会话（重构版：支持 Booking 和复杂订单）
    
    Args:
        booking: Booking 对象
        line_items: 订单项列表，格式：[{'name': '...', 'amount': 100.00, 'quantity': 1}, ...]
        success_url: 支付成功后的重定向 URL
        cancel_url: 取消支付后的重定向 URL
        mode: 'payment' (一次性支付) 或 'subscription' (订阅，不常用)
        
    Returns:
        session: Stripe Session 对象
    """
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    
    if not stripe.api_key:
        current_app.logger.error("STRIPE_SECRET_KEY not configured")
        return None
    
    try:
        # 构建 line_items（Stripe 格式）
        stripe_line_items = []
        for item in line_items:
            stripe_line_items.append({
                'price_data': {
                    'currency': item.get('currency', 'usd'),
                    'product_data': {
                        'name': item.get('name', 'Trip Booking'),
                        'description': item.get('description', ''),
                    },
                    'unit_amount': int(item['amount'] * 100),  # Stripe 使用最小货币单位（美分）
                },
                'quantity': item.get('quantity', 1),
            })
        
        session_metadata = build_booking_metadata(booking, metadata) if metadata is not None else build_booking_metadata(booking)

        session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=stripe_line_items,
            mode=mode,
            success_url=success_url,
            cancel_url=cancel_url,
            customer_email=booking.buyer_email or (booking.client.email if booking.client else None),
            client_reference_id=str(booking.id),  # 将 Booking ID 作为参考
            metadata=session_metadata
        )
        return session
    except Exception as e:
        current_app.logger.error(f"Stripe Checkout Session creation failed: {str(e)}")
        return None


def create_payment_intent(
    amount,
    currency='usd',
    customer_id=None,
    metadata=None,
    *,
    setup_future_usage=None,
    payment_method=None,
    confirm=False,
    off_session=False,
    payment_method_types=None,
):
    """
    创建 Stripe Payment Intent（用于分期付款）
    
    Args:
        amount: 支付金额（美元）
        currency: 货币类型，默认 'usd'
        customer_id: Stripe Customer ID（可选）
        metadata: 元数据字典（可选）
        setup_future_usage: 'off_session' | 'on_session' | None（记住支付方式）
        
    Returns:
        payment_intent: Stripe Payment Intent 对象
    """
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    
    if not stripe.api_key:
        current_app.logger.error("STRIPE_SECRET_KEY not configured")
        return None
    
    try:
        payment_intent_params = {
            'amount': int(round(float(amount) * 100)),  # Stripe 使用最小货币单位
            'currency': currency,
            # Explicit types only (card + ACH). Avoid automatic_payment_methods
            # so Link / wallets do not appear unexpectedly.
            'payment_method_types': payment_method_types or ['card', 'us_bank_account'],
        }
        
        if customer_id:
            payment_intent_params['customer'] = customer_id

        if setup_future_usage:
            payment_intent_params['setup_future_usage'] = setup_future_usage

        if payment_method:
            payment_intent_params['payment_method'] = payment_method

        if confirm:
            payment_intent_params['confirm'] = True

        if off_session:
            payment_intent_params['off_session'] = True
        
        if metadata:
            normalized_metadata = _normalize_metadata(metadata)
            # 检查metadata大小（Stripe限制：每个值最多500字符）
            for key, value in normalized_metadata.items():
                if len(value) > 500:
                    current_app.logger.warning(
                        f"Metadata value for '{key}' exceeds 500 characters ({len(value)} chars). "
                        f"Stripe may reject this. Consider splitting the data."
                    )
            payment_intent_params['metadata'] = normalized_metadata
        
        payment_intent = stripe.PaymentIntent.create(**payment_intent_params)
        current_app.logger.info(f"Payment Intent created successfully: {payment_intent.id}")
        return payment_intent
    except stripe.error.StripeError as e:
        current_app.logger.error(
            f"Stripe API error while creating Payment Intent: {str(e)}. "
            f"Error type: {type(e).__name__}"
        )
        return None
    except Exception as e:
        current_app.logger.error(
            f"Unexpected error while creating Payment Intent: {str(e)}",
            exc_info=True
        )
        return None


def update_payment_intent_amount(payment_intent_id, amount_cents, metadata=None):
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    if not stripe.api_key:
        current_app.logger.error("STRIPE_SECRET_KEY not configured")
        return None
    try:
        params = {
            'amount': int(amount_cents),
        }
        if metadata:
            params['metadata'] = _normalize_metadata(metadata)
        return stripe.PaymentIntent.modify(payment_intent_id, **params)
    except Exception as e:
        current_app.logger.error(f"Stripe Payment Intent update failed: {str(e)}")
        return None


def retrieve_payment_intent(payment_intent_id):
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    if not stripe.api_key:
        current_app.logger.error("STRIPE_SECRET_KEY not configured")
        return None
    try:
        return stripe.PaymentIntent.retrieve(payment_intent_id)
    except Exception as e:
        current_app.logger.error(f"Stripe Payment Intent retrieve failed: {str(e)}")
        return None


def payment_intent_error_message(intent):
    """
    从 Stripe PaymentIntent（SDK 对象或 dict）提取对客可读失败原因。
    无则返回 None。
    """
    if not intent:
        return None
    err = intent.get('last_payment_error') if isinstance(intent, dict) else getattr(intent, 'last_payment_error', None)
    if not err:
        return None
    if isinstance(err, dict):
        msg = err.get('message')
    else:
        msg = getattr(err, 'message', None)
    if not msg:
        return None
    text = str(msg).strip()
    return text or None


def safe_cancel_payment_intent(payment_intent_id, reason=''):
    """
    取消 PaymentIntent；已 canceled / succeeded 等不可取消状态不视为失败。
    free_ 占位 ID 直接跳过。返回 True 表示已取消或无需取消。
    """
    if not payment_intent_id or str(payment_intent_id).startswith('free_'):
        return True

    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    if not stripe.api_key:
        current_app.logger.warning(
            f"safe_cancel_payment_intent: no STRIPE_SECRET_KEY ({reason})"
        )
        return False

    try:
        pi = stripe.PaymentIntent.retrieve(payment_intent_id)
        status = getattr(pi, 'status', None)
        if status == 'canceled':
            current_app.logger.info(
                f"PaymentIntent {payment_intent_id} already canceled ({reason})"
            )
            return True
        if status in ('succeeded', 'processing'):
            current_app.logger.info(
                f"PaymentIntent {payment_intent_id} status={status}, skip cancel ({reason})"
            )
            return True
        if status in (
            'requires_payment_method',
            'requires_confirmation',
            'requires_action',
            'requires_capture',
        ):
            stripe.PaymentIntent.cancel(payment_intent_id)
            current_app.logger.info(
                f"Cancelled PaymentIntent {payment_intent_id} ({reason})"
            )
            return True
        current_app.logger.info(
            f"PaymentIntent {payment_intent_id} status={status}, skip cancel ({reason})"
        )
        return True
    except Exception as e:
        err = str(e).lower()
        if 'already been canceled' in err or 'already canceled' in err:
            current_app.logger.info(
                f"PaymentIntent {payment_intent_id} already canceled ({reason})"
            )
            return True
        current_app.logger.warning(
            f"safe_cancel_payment_intent failed for {payment_intent_id} ({reason}): {e}"
        )
        return False


# Stripe ACH 微存款验证超时约 10 天；本地硬上限略宽，避免时钟/ webhook 抖动后误杀。
ACH_MICRODEPOSIT_HOLD_DAYS = 12
# ACH processing（已提交清算）可超过微存款窗口，仍按滚动延期。
ACH_PROCESSING_HOLD_DAYS = 14
# 报名空壳（未绑支付方式 / 未进入 3DS·微验证）：占位 TTL。微验证/processing 仍按上面延期。
EMPTY_PENDING_HOLD_MINUTES = 60
# 成单后 History 空壳 Payment：超过此时长且仍 Incomplete 则定时作废。
EMPTY_PAYMENT_SHELL_MAX_AGE_MINUTES = 60


def pending_microdeposit_hard_cap(pending, now=None):
    """Pending 自创建起最多保留至何时（对齐 Stripe 微存款超时）。"""
    now = now or datetime.utcnow()
    created = getattr(pending, 'created_at', None) or now
    return created + timedelta(days=ACH_MICRODEPOSIT_HOLD_DAYS)


def extend_pending_for_microdeposit(pending, now=None):
    """
    将 Pending expires_at 设为硬上限（created_at + 12d）。
    若已超过硬上限，返回 False（调用方应 expire）。
    """
    now = now or datetime.utcnow()
    cap = pending_microdeposit_hard_cap(pending, now=now)
    if now >= cap:
        return False
    pending.expires_at = cap
    return True


def extend_pending_for_processing(pending, now=None):
    """ACH processing：从现在起再延期 hold 天数（清算可能跨周末）。"""
    now = now or datetime.utcnow()
    pending.expires_at = now + timedelta(days=ACH_PROCESSING_HOLD_DAYS)
    return True


def expire_pending_booking_for_pi(payment_intent_id, reason='', *, cancel_pi=True, commit=True):
    """
    Stripe 微存款超时 / 付款失败时：立刻把仍 pending 的草稿标 expired，释放名额。
    返回 True 表示找到并过期了一条 Pending。
    """
    if not payment_intent_id:
        return False
    from app import db
    from app.models import PendingBooking

    pending = (
        PendingBooking.query.filter_by(
            payment_intent_id=payment_intent_id,
            status='pending',
        ).first()
    )
    if not pending:
        return False

    data = dict(pending.booking_data or {})
    data['expired_reason'] = (reason or 'payment_failed')[:200]
    data['expired_at'] = datetime.utcnow().isoformat() + 'Z'
    pending.booking_data = data
    pending.status = 'expired'
    pending.expires_at = datetime.utcnow()

    if cancel_pi:
        safe_cancel_payment_intent(
            payment_intent_id,
            reason=reason or f'expire pending id={pending.id}',
        )

    if commit:
        db.session.commit()
    current_app.logger.info(
        "Expired PendingBooking id=%s PI=%s (%s)",
        pending.id,
        payment_intent_id,
        reason or 'payment_failed',
    )
    return True


def _intent_status(intent):
    if not intent:
        return None
    if isinstance(intent, dict):
        return intent.get('status')
    return getattr(intent, 'status', None)


def payment_intent_is_empty_shell(intent):
    """
    可安全作废的空壳 PI：尚未进入 3DS / 微验证 / 清算 / 成功。
    - requires_payment_method / canceled / 无 intent → True
    - requires_action / processing / succeeded / requires_confirmation / requires_capture → False
    """
    if intent is None:
        return True
    st = _intent_status(intent)
    if st in (None, 'canceled', 'requires_payment_method'):
        return True
    return False


def safe_cancel_empty_shell_payment_intent(payment_intent_id, reason=''):
    """
    仅取消空壳 PI。微验证 / 3DS / processing 等一律跳过（与 safe_cancel_payment_intent 不同）。
    """
    if not payment_intent_id:
        return False
    pi_s = str(payment_intent_id)
    if pi_s.startswith('free_') or pi_s.startswith('pending_'):
        return True

    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    if not stripe.api_key:
        current_app.logger.warning(
            'safe_cancel_empty_shell: no STRIPE_SECRET_KEY (%s)', reason
        )
        return False
    try:
        pi = stripe.PaymentIntent.retrieve(payment_intent_id)
        if not payment_intent_is_empty_shell(pi):
            current_app.logger.info(
                'Skip cancel non-shell PI %s status=%s (%s)',
                payment_intent_id,
                _intent_status(pi),
                reason,
            )
            return False
        st = _intent_status(pi)
        if st == 'canceled':
            return True
        stripe.PaymentIntent.cancel(payment_intent_id)
        current_app.logger.info(
            'Cancelled empty-shell PaymentIntent %s (%s)', payment_intent_id, reason
        )
        return True
    except Exception as e:
        err = str(e).lower()
        if 'already been canceled' in err or 'already canceled' in err:
            return True
        current_app.logger.warning(
            'safe_cancel_empty_shell failed for %s (%s): %s',
            payment_intent_id,
            reason,
            e,
        )
        return False


def abandon_pending_booking(payment_intent_id, reason='client_abandon', *, commit=True):
    """
    客人离开付款页：
    1) PendingBooking 仍 pending 且 PI 为空壳 → cancelled + 取消 PI
    2) 否则若有 Payment.status=pending 且 PI 为空壳 → failed + 取消 PI
    微验证 / processing / 已完成 → 不改动。
    返回 {'abandoned': bool, 'skipped_reason': str|None, 'kind': str|None}
    """
    from app import db
    from app.models import Payment, PendingBooking

    if not payment_intent_id:
        return {'abandoned': False, 'skipped_reason': 'missing_pi', 'kind': None}

    pending = PendingBooking.query.filter_by(
        payment_intent_id=payment_intent_id,
        status='pending',
    ).first()

    pi_s = str(payment_intent_id)
    intent = None
    if not pi_s.startswith('free_') and not pi_s.startswith('pending_'):
        intent = retrieve_payment_intent(payment_intent_id)
        if intent is not None and not payment_intent_is_empty_shell(intent):
            return {
                'abandoned': False,
                'skipped_reason': f'pi_status={_intent_status(intent)}',
                'kind': None,
            }

    if pending:
        data = dict(pending.booking_data or {})
        data['cancelled_reason'] = (reason or 'client_abandon')[:200]
        data['cancelled_at'] = datetime.utcnow().isoformat() + 'Z'
        pending.booking_data = data
        pending.status = 'cancelled'
        pending.expires_at = datetime.utcnow()

        if not pi_s.startswith('free_') and not pi_s.startswith('pending_'):
            safe_cancel_empty_shell_payment_intent(
                payment_intent_id,
                reason=reason or f'abandon pending id={pending.id}',
            )

        if commit:
            db.session.commit()
        current_app.logger.info(
            'Abandoned PendingBooking id=%s PI=%s (%s)',
            pending.id,
            payment_intent_id,
            reason,
        )
        return {'abandoned': True, 'skipped_reason': None, 'kind': 'pending_booking'}

    payment = Payment.query.filter_by(
        stripe_payment_intent_id=payment_intent_id,
        status='pending',
    ).first()
    if not payment:
        return {'abandoned': False, 'skipped_reason': 'not_found', 'kind': None}

    if not pi_s.startswith('free_') and not pi_s.startswith('pending_'):
        safe_cancel_empty_shell_payment_intent(
            payment_intent_id,
            reason=reason or f'abandon payment id={payment.id}',
        )
    payment.status = 'failed'
    meta = dict(payment.payment_metadata or {})
    meta['voided_reason'] = reason or 'client_abandon'
    meta['voided_at'] = datetime.utcnow().isoformat() + 'Z'
    payment.payment_metadata = meta
    if commit:
        db.session.commit()
    current_app.logger.info(
        'Abandoned empty-shell Payment id=%s PI=%s (%s)',
        payment.id,
        payment_intent_id,
        reason,
    )
    return {'abandoned': True, 'skipped_reason': None, 'kind': 'payment'}


def cancel_sibling_empty_pending_bookings(
    trip_id,
    buyer_email,
    *,
    except_pending_id=None,
    commit=False,
):
    """
    同一行程 + 同一买家邮箱上其它空壳 PendingBooking → cancelled。
    用于再次提交报名时避免双占名额。
    """
    from app import db
    from app.models import PendingBooking

    email = (buyer_email or '').strip().lower()
    if not trip_id or not email:
        return 0

    rows = PendingBooking.query.filter(
        PendingBooking.trip_id == trip_id,
        PendingBooking.status == 'pending',
    ).all()
    n = 0
    for pb in rows:
        if except_pending_id and pb.id == except_pending_id:
            continue
        data = pb.booking_data or {}
        buyer = data.get('buyer_info') or {}
        other = (buyer.get('email') or '').strip().lower()
        if other != email:
            continue
        pi = pb.payment_intent_id
        pi_s = str(pi or '')
        intent = None
        if pi_s and not pi_s.startswith('free_') and not pi_s.startswith('pending_'):
            intent = retrieve_payment_intent(pi)
            if not payment_intent_is_empty_shell(intent):
                continue
        data = dict(data)
        data['cancelled_reason'] = 'superseded_by_new_signup'
        data['cancelled_at'] = datetime.utcnow().isoformat() + 'Z'
        pb.booking_data = data
        pb.status = 'cancelled'
        pb.expires_at = datetime.utcnow()
        if pi_s and not pi_s.startswith('free_') and not pi_s.startswith('pending_'):
            safe_cancel_empty_shell_payment_intent(
                pi,
                reason=f'superseded sibling pending id={pb.id}',
            )
        n += 1
    if n and commit:
        db.session.commit()
    if n:
        current_app.logger.info(
            'Cancelled %s sibling empty PendingBooking(s) trip=%s email=%s',
            n,
            trip_id,
            email,
        )
    return n


def void_empty_shell_pending_payments(
    booking,
    *,
    except_payment_intent_id=None,
    min_age_minutes=None,
    commit=False,
):
    """
    作废订单上可安全取消的 Payment pending 空壳（Incomplete / requires_payment_method）。
    不碰 processing / requires_action（微验证）/ 已成功。
    min_age_minutes: 仅清理创建超过该分钟数的（定时任务）；None=全部空壳（新建 intent 时）。
    """
    from app import db
    from app.models import Payment

    if not booking or not getattr(booking, 'id', None):
        return 0

    now = datetime.utcnow()
    rows = Payment.query.filter_by(booking_id=booking.id, status='pending').all()
    n = 0
    for payment in rows:
        pi = payment.stripe_payment_intent_id
        if except_payment_intent_id and pi == except_payment_intent_id:
            continue
        if min_age_minutes is not None:
            created = payment.created_at or now
            if created > now - timedelta(minutes=int(min_age_minutes)):
                continue
        if pi:
            intent = retrieve_payment_intent(pi)
            if not payment_intent_is_empty_shell(intent):
                continue
            safe_cancel_empty_shell_payment_intent(
                pi,
                reason=f'void empty shell payment {payment.id} booking {booking.id}',
            )
        payment.status = 'failed'
        meta = dict(payment.payment_metadata or {})
        meta['voided_reason'] = 'empty_shell_cleanup'
        meta['voided_at'] = now.isoformat() + 'Z'
        payment.payment_metadata = meta
        n += 1
    if n and commit:
        db.session.commit()
    if n:
        current_app.logger.info(
            'Voided %s empty-shell pending Payment(s) booking=%s',
            n,
            booking.id,
        )
    return n


def retrieve_payment_method_card_details(payment_method_id):
    """Back-compat: returns (funding, brand) for card PMs; ACH → ('ach', 'us_bank')."""
    funding, brand, _pm_type = retrieve_payment_method_details(payment_method_id)
    return funding, brand


def retrieve_payment_method_details(payment_method_id):
    """
    Returns (funding, brand, payment_method_type).
    us_bank_account → funding='ach', brand='us_bank', type='us_bank_account'
    card → card funding/brand, type='card'
    """
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    if not stripe.api_key:
        current_app.logger.error("STRIPE_SECRET_KEY not configured")
        return "unknown", "unknown", "unknown"
    try:
        payment_method = stripe.PaymentMethod.retrieve(payment_method_id)
    except Exception:
        return "unknown", "unknown", "unknown"

    pm_type = getattr(payment_method, "type", None) or "unknown"
    if pm_type == "us_bank_account":
        return "ach", "us_bank", "us_bank_account"

    card = getattr(payment_method, "card", None)
    if not card:
        return "unknown", "unknown", pm_type

    return card.get("funding", "unknown"), card.get("brand", "unknown"), "card"


def calculate_fee(base_amount_cents, funding, brand):
    # ACH: no guest surcharge. All cards (credit / debit / prepaid / any brand): 2.9%.
    funding = (funding or "").strip().lower()
    brand = (brand or "").strip().lower()
    if funding == "ach" or brand == "us_bank":
        return 0
    return int(math.ceil(int(base_amount_cents or 0) * 0.029))


def extract_stripe_charge_id(payment_intent):
    """从 PaymentIntent（dict 或 Stripe 对象）取出 latest_charge id。"""
    if not payment_intent:
        return None
    if isinstance(payment_intent, dict):
        latest = payment_intent.get('latest_charge')
        charges = (payment_intent.get('charges') or {}).get('data') or []
    else:
        latest = getattr(payment_intent, 'latest_charge', None)
        charges_obj = getattr(payment_intent, 'charges', None)
        charges = list(getattr(charges_obj, 'data', None) or []) if charges_obj else []
    if isinstance(latest, str) and latest.startswith('ch_'):
        return latest
    if latest is not None and hasattr(latest, 'id'):
        return latest.id
    if charges:
        first = charges[0]
        if isinstance(first, dict):
            return first.get('id')
        return getattr(first, 'id', None)
    return None


def payment_charged_amount(payment):
    """客户该笔实扣（美元，含手续费）。"""
    if payment.final_amount_cents is not None:
        return round(payment.final_amount_cents / 100.0, 2)
    return round(float(payment.amount or 0.0), 2)


def payment_base_amount(payment):
    """该笔基础金额（美元，不含卡费）。卡费不退。"""
    if payment.base_amount_cents is not None:
        return round(payment.base_amount_cents / 100.0, 2)
    charged = payment_charged_amount(payment)
    fee = (payment.fee_cents or 0) / 100.0
    return round(max(0.0, charged - fee), 2)


def payment_fee_amount(payment):
    """该笔卡手续费（美元），永不退还。"""
    if payment.fee_cents is not None:
        return round(payment.fee_cents / 100.0, 2)
    return round(max(0.0, payment_charged_amount(payment) - payment_base_amount(payment)), 2)


def clamp_refunded_amount(value, base):
    """强制 0 ≤ refunded ≤ base（基础美元）。"""
    try:
        x = float(value or 0.0)
    except (TypeError, ValueError):
        x = 0.0
    try:
        base_f = float(base or 0.0)
    except (TypeError, ValueError):
        base_f = 0.0
    return round(min(max(0.0, x), max(0.0, base_f)), 2)


def payment_refunded_clamped(payment):
    """该笔已退基础额（钳制到 [0, base]）。"""
    return clamp_refunded_amount(payment.refunded_amount, payment_base_amount(payment))


def payment_refundable_remaining(payment):
    """
    该笔剩余可退（基础金额口径，不含卡费）。
    refunded_amount 存的是已退的基础美元（与 Stripe 退款金额一致，因手续费不退）。
    """
    base = payment_base_amount(payment)
    already = payment_refunded_clamped(payment)
    return round(max(0.0, base - already), 2)


def installment_display_label(installment=None, *, installment_number=None, booking_id=None,
                              post_deposit_count=None):
    """
    客户/后台可见的分期名称。
    定金后仅 1 期尾款时显示 Final payment；多期仍为 Installment #n。
    """
    num = installment_number
    if num is None and installment is not None:
        num = getattr(installment, 'installment_number', None)
    if num is None or num == 0:
        return 'Deposit'

    count = post_deposit_count
    if count is None:
        bid = booking_id
        if bid is None and installment is not None:
            bid = getattr(installment, 'booking_id', None)
        count = booking_post_deposit_installment_count(bid) if bid else 0

    if count == 1:
        return 'Final payment'
    return f'Installment #{num}'


def _merge_installment_status(statuses, *, settled_via_payoff=False):
    """同日多行状态聚合：overdue > pending > paid > cancelled。"""
    norms = []
    for raw in statuses or []:
        s = (raw or 'pending')
        if s == 'cancelled' and settled_via_payoff:
            s = 'cancelled (payoff)'
        norms.append(s)
    active = [s for s in norms if not str(s).startswith('cancelled')]
    pool = active or norms
    if any(s == 'overdue' for s in pool):
        return 'overdue'
    if any(s == 'pending' for s in pool):
        return 'pending'
    if pool and all(s == 'paid' for s in pool):
        return 'paid'
    if norms and all(str(s).startswith('cancelled') for s in norms):
        return 'cancelled (payoff)' if settled_via_payoff else 'cancelled'
    return pool[0] if pool else 'pending'


def group_installments_by_due_date(installments, *, settled_via_payoff=False):
    """
    按日历日合并分期行（多套餐双轨同日 → 一组）。
    定金（installment_number==0）单独一组，不与同日分期混并。
    返回 list[dict]: is_deposit, due_date, installments, anchor, amount, status, ids
    """
    buckets = {}
    for inst in installments or []:
        num = getattr(inst, 'installment_number', None)
        try:
            num = int(num) if num is not None else 999
        except (TypeError, ValueError):
            num = 999
        is_deposit = num == 0
        due = getattr(inst, 'due_date', None)
        if is_deposit:
            key = 'deposit'
        elif due is not None:
            key = f'due:{due.isoformat() if hasattr(due, "isoformat") else due}'
        else:
            key = f'id:{getattr(inst, "id", id(inst))}'
        if key not in buckets:
            buckets[key] = {
                'is_deposit': is_deposit,
                'due_date': None if is_deposit else due,
                'installments': [],
                'installment_number': num,
            }
        b = buckets[key]
        b['installments'].append(inst)
        if not is_deposit and num < b['installment_number']:
            b['installment_number'] = num

    groups = []
    for b in buckets.values():
        rows = sorted(
            b['installments'],
            key=lambda i: (getattr(i, 'installment_number', 999) or 999, getattr(i, 'id', 0) or 0),
        )
        statuses = [getattr(i, 'status', None) or 'pending' for i in rows]
        unpaid = [
            i for i in rows
            if (getattr(i, 'status', None) or 'pending') in ('pending', 'overdue')
        ]
        anchor = unpaid[0] if unpaid else rows[0]
        amount = round(sum(float(getattr(i, 'amount', None) or 0) for i in rows), 2)
        groups.append({
            'is_deposit': b['is_deposit'],
            'due_date': b['due_date'],
            'installments': rows,
            'installment_ids': [getattr(i, 'id', None) for i in rows if getattr(i, 'id', None)],
            'anchor': anchor,
            'anchor_id': getattr(anchor, 'id', None),
            'amount': amount,
            'status': _merge_installment_status(statuses, settled_via_payoff=settled_via_payoff),
            'installment_number': 0 if b['is_deposit'] else b['installment_number'],
        })

    def _sort_key(g):
        if g['is_deposit']:
            return (0, '', 0)
        due = g.get('due_date')
        due_s = due.isoformat() if hasattr(due, 'isoformat') else (str(due) if due else '')
        return (1, due_s, g.get('installment_number') or 0)

    groups.sort(key=_sort_key)
    return groups


def format_installment_due_label(due_date):
    """客户可见的到期日文案（美式月日年）。"""
    if not due_date:
        return 'Payment'
    if hasattr(due_date, 'strftime'):
        return due_date.strftime('%b %d, %Y')
    return str(due_date)[:10]


def unpaid_installments_through(installment):
    """
    强制补齐：本单中 status 为 pending/overdue、且 installment_number ≤ 锚定期 的行（升序）。
    打开 #N 链接时应付 = 这些行金额之和。
    """
    from app.models import InstallmentPayment

    if not installment:
        return []
    booking_id = getattr(installment, 'booking_id', None)
    anchor_num = getattr(installment, 'installment_number', None)
    if not booking_id or anchor_num is None:
        return []
    rows = (
        InstallmentPayment.query.filter(
            InstallmentPayment.booking_id == booking_id,
            InstallmentPayment.status.in_(('pending', 'overdue')),
            InstallmentPayment.installment_number <= int(anchor_num),
        )
        .order_by(InstallmentPayment.installment_number.asc(), InstallmentPayment.id.asc())
        .all()
    )
    return rows


def catch_up_summary_items(installment, *, post_deposit_count=None):
    """付款页 summary_items：按 due date 合并（同日多套餐一行）。"""
    rows = unpaid_installments_through(installment)
    if not rows:
        return []
    bid = getattr(installment, 'booking_id', None)
    count = post_deposit_count
    if count is None and bid:
        count = booking_post_deposit_installment_count(bid)
    items = []
    for group in group_installments_by_due_date(rows):
        amt = float(group.get('amount') or 0.0)
        if group.get('is_deposit'):
            label = 'Deposit'
        elif count == 1:
            label = 'Final payment'
        else:
            # 客户按日期理解；多轨同日不再拆两行 Installment #n
            label = format_installment_due_label(group.get('due_date'))
            if not group.get('due_date'):
                label = installment_display_label(
                    group.get('anchor'),
                    post_deposit_count=count,
                    booking_id=bid,
                )
        ids = [i for i in (group.get('installment_ids') or []) if i]
        items.append({
            'label': label,
            'amount_cents': int(round(amt * 100)),
            'installment_id': group.get('anchor_id'),
            'installment_ids': ids,
            'installment_number': group.get('installment_number'),
            'amount': round(amt, 2),
            'due_date': group.get('due_date'),
        })
    return items


def catch_up_amount_cents(installment):
    """补齐应付基础金额（分）。"""
    return sum(int(i.get('amount_cents') or 0) for i in catch_up_summary_items(installment))


def catch_up_metadata_fields(installment, *, summary_items=None):
    """
    写入 PI / Payment metadata 的补齐字段。
    payment_step: 多期为 catch_up，单期为 installment。
    """
    items = summary_items if summary_items is not None else catch_up_summary_items(installment)
    ids = []
    for i in items:
        multi = i.get('installment_ids') or []
        if multi:
            for x in multi:
                if x is not None and int(x) not in ids:
                    ids.append(int(x))
        elif i.get('installment_id') is not None:
            iid = int(i['installment_id'])
            if iid not in ids:
                ids.append(iid)
    breakdown_bits = [
        f"{i['label']} ${float(i.get('amount') or 0):,.2f}" for i in items
    ]
    # 覆盖 >1 行（含同日两轨）即 catch_up
    multi = len(ids) > 1
    return {
        'payment_step': 'catch_up' if multi else 'installment',
        'installment_id': getattr(installment, 'id', None),
        'installment_number': getattr(installment, 'installment_number', None),
        'catch_up_ids': ','.join(str(x) for x in ids),
        'catch_up_breakdown': ' + '.join(breakdown_bits) if breakdown_bits else '',
    }


def parse_catch_up_ids(metadata):
    """从 metadata 解析覆盖的 InstallmentPayment id 列表。"""
    meta = dict(metadata or {})
    raw = (meta.get('catch_up_ids') or '').strip()
    if not raw:
        return []
    out = []
    for part in raw.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except (TypeError, ValueError):
            continue
    return out


def iter_processing_payments_for_booking(booking_id):
    """订单上 status=processing 的 Payment（ACH 等异步清算中）。"""
    from app.models import Payment

    if not booking_id:
        return []
    return (
        Payment.query.filter_by(booking_id=booking_id, status='processing')
        .order_by(Payment.id.desc())
        .all()
    )


def booking_has_processing_ach_payment(booking_id):
    """订单是否有在途 ACH/异步付款（清算完成前禁止再发起分期/payoff）。"""
    return bool(iter_processing_payments_for_booking(booking_id))


def payment_covers_installment(payment, installment):
    """该 Payment（含 catch-up / payoff）是否覆盖指定分期行。"""
    if not payment or not installment:
        return False
    if getattr(payment, 'installment_payment_id', None) == getattr(installment, 'id', None):
        return True
    if getattr(payment, 'booking_id', None) != getattr(installment, 'booking_id', None):
        return False
    meta = dict(payment.payment_metadata or {})
    step = (meta.get('payment_step') or '').strip().lower()
    if step == 'payoff':
        return True
    if getattr(installment, 'id', None) in parse_catch_up_ids(meta):
        return True
    pi = getattr(payment, 'stripe_payment_intent_id', None)
    if pi and getattr(installment, 'payment_intent_id', None) == pi:
        return True
    return False


def find_processing_ach_covering_installment(installment):
    """返回覆盖该分期的 processing Payment，否则 None。"""
    if not installment:
        return None
    for payment in iter_processing_payments_for_booking(
        getattr(installment, 'booking_id', None)
    ):
        if payment_covers_installment(payment, installment):
            return payment
    return None


def installment_has_processing_ach(installment):
    """该分期是否被在途 ACH 覆盖（提醒/逾期任务应跳过）。"""
    return find_processing_ach_covering_installment(installment) is not None


def succeeded_payment_covers_installment(installment):
    """是否已有 succeeded Payment 覆盖该分期（含 catch-up / 定金挂链 / PI）。"""
    from app.models import Payment

    if not installment or not getattr(installment, 'id', None):
        return False
    bid = getattr(installment, 'booking_id', None)
    if not bid:
        booking = getattr(installment, 'booking', None)
        bid = getattr(booking, 'id', None)
    if not bid:
        return False
    pays = Payment.query.filter(
        Payment.booking_id == bid,
        Payment.status == 'succeeded',
    ).all()
    return any(payment_covers_installment(p, installment) for p in pays)


def booking_manual_status_edit_error(booking, new_status, new_amount_paid=None):
    """
    Manage Save Changes 不得手改账本。
    new_amount_paid=None 表示不改 Paid。
    仅当状态相对库内发生变化时校验 status 转换。
    """
    if not booking:
        return 'Booking not found'
    stored = (booking.status or '').strip()
    new_status = (new_status or stored).strip()
    if stored == 'cancelled':
        return None
    if new_status == 'cancelled':
        return 'Use Cancel order to cancel this booking (not Payment Status).'

    if new_amount_paid is not None:
        try:
            new_ap = float(new_amount_paid)
        except (TypeError, ValueError):
            return 'Invalid paid amount.'
        current = float(booking.amount_paid or 0)
        if abs(new_ap - current) > 0.015:
            computed = current
            try:
                computed = float(computed_booking_amount_paid(booking) or 0)
            except Exception:
                pass
            # Manage 表单回传的是展示额；与 computed 一致视为未改账本
            if abs(new_ap - computed) > 0.015:
                return (
                    'Paid amount is calculated from the payment ledger. '
                    'Use Mark paid, Refund, or Reconcile — do not edit it here.'
                )

    allowed = ('pending', 'processing', 'deposit_paid', 'fully_paid', 'cancelled')
    if new_status not in allowed:
        return 'Invalid payment status.'
    if new_status == stored:
        return None

    try:
        info = calculate_booking_total(booking)
        due = float(info.get('amount_due') or 0)
        paid = float(info.get('amount_paid') or 0)
    except Exception:
        due = 0.0
        paid = float(booking.amount_paid or 0)

    if new_status == 'fully_paid' and due > 0.015:
        return (
            'Cannot mark Fully paid while a balance remains. '
            'Collect payment, apply a discount, or use Reconcile.'
        )
    if new_status == 'pending' and paid > 0.015:
        return (
            'Cannot set Pending while the ledger shows payments. '
            'Use Refund or Cancel order if this booking should be reopened or closed.'
        )
    if new_status == 'processing':
        bid = getattr(booking, 'id', None)
        if not bid or not booking_has_processing_ach_payment(bid):
            return (
                'Processing is reserved for in-flight bank transfers. '
                'Do not set it manually.'
            )
    if new_status == 'deposit_paid' and due <= 0.015 and paid > 0.015:
        return (
            'This order is settled on the ledger. '
            'Use Refund if you need to reopen a balance.'
        )
    return None


def reopen_installments_for_refunded_payment(payment):
    """
    Payment 全额退款后，把该笔覆盖的分期打回 pending/overdue。
    payoff 全额退：只重开被 payoff 取消的期，不改动更早已付清的期。
    另有 succeeded Payment 仍覆盖该期则不重开。
    """
    from app.models import InstallmentPayment, Payment
    from app.utils import pacific_today

    if not payment or (payment.status or '') != 'refunded':
        return 0
    bid = getattr(payment, 'booking_id', None)
    if not bid:
        return 0

    meta = payment.payment_metadata if isinstance(payment.payment_metadata, dict) else {}
    step = (meta.get('payment_step') or '').strip().lower()
    today = pacific_today()

    if step == 'payoff':
        targets = list(
            InstallmentPayment.query.filter_by(booking_id=bid, status='cancelled').all()
        )
    else:
        ids = set()
        if getattr(payment, 'installment_payment_id', None):
            try:
                ids.add(int(payment.installment_payment_id))
            except (TypeError, ValueError):
                pass
        ids.update(parse_catch_up_ids(meta))
        if step in ('initial', 'deposit'):
            inst0 = InstallmentPayment.query.filter_by(
                booking_id=bid, installment_number=0
            ).first()
            if inst0:
                ids.add(inst0.id)
        targets = (
            InstallmentPayment.query.filter(InstallmentPayment.id.in_(ids)).all()
            if ids
            else []
        )

    n = 0
    others = Payment.query.filter(
        Payment.booking_id == bid,
        Payment.status == 'succeeded',
        Payment.id != payment.id,
    ).all()
    for inst in targets:
        status = (inst.status or '')
        if step == 'payoff':
            if status != 'cancelled':
                continue
        elif status != 'paid':
            continue
        if any(payment_covers_installment(p, inst) for p in others):
            continue
        inst.status = 'overdue' if inst.due_date and inst.due_date < today else 'pending'
        inst.paid_at = None
        n += 1
    if n:
        current_app.logger.info(
            'Reopened %s installment(s) after refund payment_id=%s step=%s',
            n,
            getattr(payment, 'id', None),
            step or '-',
        )
    return n


def _payment_meta_dict(payment):
    meta = getattr(payment, 'payment_metadata', None)
    return dict(meta) if isinstance(meta, dict) else {}


def is_orphan_initial_payment_candidate(payment):
    """
    可挂到定金 #0 的「首笔」孤儿：无 installment 挂链、已成功/部分退，
    且不是分期/结清/附加项/Auto Pay 续扣。
    """
    if not payment:
        return False
    if getattr(payment, 'installment_payment_id', None):
        return False
    if (payment.status or '') not in ('succeeded', 'partially_refunded'):
        return False
    meta = _payment_meta_dict(payment)
    if meta.get('voided_attempt') or meta.get('hidden_from_admin_history'):
        return False
    step = (meta.get('payment_step') or '').strip().lower()
    if step in ('installment', 'payoff', 'addon'):
        return False
    flow = (meta.get('payment_flow') or '').strip().lower()
    # Auto Pay / 分期链接续扣不应挂到定金行
    if flow in ('auto_pay', 'installment'):
        return False
    return True


def find_orphan_initial_payment_for_deposit(booking, deposit=None):
    """
    为定金分期找未挂链的首笔成功 Payment（最早优先；initial/deposit 步优先）。
    若定金行已有成功挂链则返回 None。
    """
    from app.models import InstallmentPayment, Payment

    if not booking:
        return None
    deposit = deposit or InstallmentPayment.query.filter_by(
        booking_id=booking.id, installment_number=0
    ).first()
    if not deposit:
        return None
    already = (
        Payment.query.filter(
            Payment.installment_payment_id == deposit.id,
            Payment.status.in_(('succeeded', 'partially_refunded')),
        )
        .order_by(Payment.id.asc())
        .first()
    )
    if already:
        return None

    pays = (
        Payment.query.filter(
            Payment.booking_id == booking.id,
            Payment.installment_payment_id.is_(None),
            Payment.status.in_(('succeeded', 'partially_refunded')),
        )
        .order_by(Payment.id.asc())
        .all()
    )
    candidates = [p for p in pays if is_orphan_initial_payment_candidate(p)]
    if not candidates:
        return None

    def _rank(p):
        meta = _payment_meta_dict(p)
        step = (meta.get('payment_step') or '').strip().lower()
        flow = (meta.get('payment_flow') or '').strip().lower()
        score = 0
        if step in ('initial', 'deposit'):
            score += 20
        if flow in ('payment_intent', ''):
            score += 5
        # 金额接近定金时略优先
        try:
            if deposit.amount is not None and p.base_amount_cents is not None:
                if abs(int(p.base_amount_cents) - int(round(float(deposit.amount) * 100))) <= 1:
                    score += 10
            elif deposit.amount is not None and p.amount is not None:
                if abs(float(p.amount) - float(deposit.amount)) < 0.02:
                    score += 5
        except (TypeError, ValueError):
            pass
        return (-score, p.id or 0)

    candidates.sort(key=_rank)
    return candidates[0]


def link_initial_payment_to_deposit_installment(booking, payment, deposit=None):
    """
    报名首笔 Payment 挂到 installment #0，并在 metadata 记下含在首付里的 catch-up 期。
    不把同一 PI 写到多行 installment.payment_intent_id（该列唯一）。
    若同单有多条 #0，可传入 deposit= 指定目标行。
    """
    from app.models import InstallmentPayment

    if not booking or not payment:
        return False
    meta = _payment_meta_dict(payment)
    step = (meta.get('payment_step') or '').strip().lower()
    if step in ('installment', 'payoff', 'addon'):
        return False
    flow = (meta.get('payment_flow') or '').strip().lower()
    if flow in ('auto_pay', 'installment'):
        return False
    if deposit is None:
        zeros = (
            InstallmentPayment.query.filter_by(
                booking_id=booking.id, installment_number=0
            )
            .order_by(InstallmentPayment.id.asc())
            .all()
        )
        deposit = _prefer_deposit_row(zeros, orphan=payment)
    if not deposit:
        return False
    from app.models import Payment as PaymentModel

    # 定金已挂其它成功付款时，勿抢挂
    if not getattr(payment, 'installment_payment_id', None):
        other = (
            PaymentModel.query.filter(
                PaymentModel.installment_payment_id == deposit.id,
                PaymentModel.status.in_(('succeeded', 'partially_refunded')),
                PaymentModel.id != getattr(payment, 'id', None),
            )
            .first()
        )
        if other:
            return False
    changed = False
    if getattr(payment, 'installment_payment_id', None) != deposit.id:
        payment.installment_payment_id = deposit.id
        changed = True
    pi = getattr(payment, 'stripe_payment_intent_id', None)
    if pi and not getattr(deposit, 'payment_intent_id', None):
        clash = InstallmentPayment.query.filter(
            InstallmentPayment.payment_intent_id == pi,
            InstallmentPayment.id != deposit.id,
        ).first()
        if not clash:
            deposit.payment_intent_id = pi
            changed = True
    ids = parse_catch_up_ids(meta)
    # 同单多条 #0（脏数据/多人定金拆行）一并记入 catch_up，便于覆盖判定
    zero_rows = (
        InstallmentPayment.query.filter_by(
            booking_id=booking.id, installment_number=0
        ).all()
    )
    for z in zero_rows:
        if z.id not in ids:
            ids.append(z.id)
            changed = True
    if deposit.id not in ids:
        ids.append(deposit.id)
        changed = True
    # 仅把「没有自己独立成功付款」的已付期算进首笔 catch-up
    # （报名时一笔盖多期）。已有其它 Payment 挂链的期（如后来 Auto Pay）勿写入，
    # 否则 Payments 列表会把该期标成 Covered / 去掉 View。
    catch_paid = InstallmentPayment.query.filter(
        InstallmentPayment.booking_id == booking.id,
        InstallmentPayment.installment_number > 0,
        InstallmentPayment.status == 'paid',
    ).all()
    for inst in catch_paid:
        own_pay = (
            PaymentModel.query.filter(
                PaymentModel.installment_payment_id == inst.id,
                PaymentModel.id != getattr(payment, 'id', None),
                PaymentModel.status.in_(('succeeded', 'partially_refunded')),
            ).first()
        )
        if own_pay:
            continue
        if inst.id not in ids:
            ids.append(inst.id)
            changed = True
    if ids:
        meta['catch_up_ids'] = ','.join(str(i) for i in ids)
        if not step:
            meta['payment_step'] = 'initial'
        payment.payment_metadata = meta
        changed = True
    return changed


def _prefer_deposit_row(deposits, orphan=None):
    """同一 booking 多条 #0 时选一条挂链：已 paid 优先，金额贴近孤儿，再最低 id。"""
    if not deposits:
        return None
    if len(deposits) == 1:
        return deposits[0]

    def _score(d):
        score = 0
        if (d.status or '') == 'paid':
            score += 50
        if orphan is not None and d.amount is not None:
            try:
                if orphan.base_amount_cents is not None:
                    if abs(int(orphan.base_amount_cents) - int(round(float(d.amount) * 100))) <= 1:
                        score += 20
                elif orphan.amount is not None and abs(float(orphan.amount) - float(d.amount)) < 0.02:
                    score += 15
            except (TypeError, ValueError):
                pass
        return (-score, d.id or 0)

    return sorted(deposits, key=_score)[0]


def backfill_orphan_deposit_payment_links(*, dry_run=True, booking_ids=None):
    """
    全库（或指定 booking）扫描：定金 #0 无成功挂链、但有孤儿首笔 → 调用
    link_initial_payment_to_deposit_installment。
    同一 booking 若有多条 #0，只挂首选行，并记 duplicate_deposit_zero。
    返回 {linked, skipped_no_orphan, skipped_already, duplicate_deposit_zero, errors}.
    """
    from collections import defaultdict

    from app.models import Booking, InstallmentPayment, Payment

    q = InstallmentPayment.query.filter_by(installment_number=0)
    if booking_ids:
        q = q.filter(InstallmentPayment.booking_id.in_(list(booking_ids)))
    deposits = q.order_by(
        InstallmentPayment.booking_id.asc(), InstallmentPayment.id.asc()
    ).all()

    by_booking = defaultdict(list)
    for deposit in deposits:
        by_booking[deposit.booking_id].append(deposit)

    report = {
        'linked': [],
        'skipped_already': [],
        'skipped_no_orphan': [],
        'duplicate_deposit_zero': [],
        'errors': [],
    }
    for booking_id, dep_rows in by_booking.items():
        booking = Booking.query.get(booking_id)
        if not booking or (booking.status or '') == 'cancelled':
            continue
        if len(dep_rows) > 1:
            report['duplicate_deposit_zero'].append(
                {
                    'order': booking.order_number,
                    'booking_id': booking.id,
                    'deposit_ids': [d.id for d in dep_rows],
                    'statuses': [d.status for d in dep_rows],
                }
            )

        # 任一 #0 已有成功挂链 → 整单跳过（不抢挂到其它重复 #0）
        already_pay = None
        already_dep = None
        for deposit in dep_rows:
            existing = (
                Payment.query.filter(
                    Payment.installment_payment_id == deposit.id,
                    Payment.status.in_(('succeeded', 'partially_refunded')),
                )
                .first()
            )
            if existing:
                already_pay = existing
                already_dep = deposit
                break
        if already_pay:
            report['skipped_already'].append(
                {
                    'order': booking.order_number,
                    'booking_id': booking.id,
                    'deposit_id': already_dep.id,
                    'payment_id': already_pay.id,
                }
            )
            continue

        orphan = find_orphan_initial_payment_for_deposit(booking, deposit=dep_rows[0])
        if not orphan:
            paid_rows = [d for d in dep_rows if (d.status or '') == 'paid']
            if paid_rows:
                report['skipped_no_orphan'].append(
                    {
                        'order': booking.order_number,
                        'booking_id': booking.id,
                        'deposit_ids': [d.id for d in paid_rows],
                        'deposit_status': 'paid',
                        'deposit_amount': paid_rows[0].amount,
                    }
                )
            continue

        deposit = _prefer_deposit_row(dep_rows, orphan=orphan)
        row = {
            'order': booking.order_number,
            'booking_id': booking.id,
            'deposit_id': deposit.id,
            'payment_id': orphan.id,
            'amount': orphan.amount,
            'brand': orphan.brand,
            'duplicate_zeros': len(dep_rows) > 1,
        }
        try:
            if dry_run:
                report['linked'].append({**row, 'dry_run': True})
                continue
            ok = link_initial_payment_to_deposit_installment(
                booking, orphan, deposit=deposit
            )
            if ok:
                report['linked'].append({**row, 'dry_run': False})
            else:
                report['errors'].append({**row, 'error': 'link_returned_false'})
        except Exception as e:
            report['errors'].append({**row, 'error': str(e)})
    return report


# Manage Payment History：隐藏未成交尝试，避免与成功收款并列误导管理员
_ADMIN_PAYMENT_HISTORY_HIDDEN_STATUSES = frozenset({
    'failed',
    'canceled',
    'cancelled',
    'voided',
})


def payment_hidden_from_admin_history(payment):
    """作废/失败未成交记录不进 Manage Payment History（真收款仍显示）。"""
    if not payment:
        return True
    st = (getattr(payment, 'status', None) or '').strip().lower()
    if st in _ADMIN_PAYMENT_HISTORY_HIDDEN_STATUSES:
        return True
    meta = getattr(payment, 'payment_metadata', None) or {}
    if isinstance(meta, dict) and (
        meta.get('hidden_from_admin_history')
        or meta.get('voided_attempt')
        or meta.get('admin_hidden')
    ):
        return True
    return False


def payment_step_label(payment):
    """收据/Manage：Initial / Installment #n / Catch-up 区间 / Payoff。"""
    meta = dict(payment.payment_metadata or {})
    step = (meta.get('payment_step') or '').strip().lower()
    if step == 'payoff':
        return 'Payoff'

    # 多期补齐：优先用 metadata 展示 Installment #1–#2
    catch_ids = parse_catch_up_ids(meta)
    if step == 'catch_up' or len(catch_ids) > 1:
        breakdown = (meta.get('catch_up_breakdown') or '').strip()
        labels = []
        for bit in breakdown.split(' + ') if breakdown else []:
            lab = bit.rsplit(' $', 1)[0].strip() if ' $' in bit else bit.strip()
            if lab:
                labels.append(lab)
        if len(labels) >= 2:
            first, last = labels[0], labels[-1]
            if first.startswith('Installment #') and last.startswith('Installment #'):
                return f'{first}–#{last.split("#")[-1]}'
            if first != last:
                return f'{first} + {last}' if len(labels) == 2 else f'{first}–{last}'
            return first
        if labels:
            return labels[0]
        return 'Catch-up'

    # 关联分期行时按期号标（含 failed；勿因 metadata 空/误写 initial 显示成 Initial）
    inst = getattr(payment, 'installment_payment', None)
    if inst is None and getattr(payment, 'installment_payment_id', None):
        try:
            from app.models import InstallmentPayment
            inst = InstallmentPayment.query.get(payment.installment_payment_id)
        except Exception:
            inst = None

    num = getattr(inst, 'installment_number', None) if inst is not None else None
    if num is None:
        num = meta.get('installment_number')

    linked_installment = (
        inst is not None
        or step == 'installment'
        or (meta.get('payment_flow') or '').strip().lower() == 'installment'
        or meta.get('installment_id') not in (None, '', 0, '0')
    )
    if linked_installment:
        if num is not None and str(num) != '':
            try:
                num_int = int(num)
            except (TypeError, ValueError):
                return 'Installment'
            if num_int == 0:
                return 'Initial' if step in ('initial', 'booking', '') else 'Deposit'
            bid = getattr(payment, 'booking_id', None) or (
                getattr(inst, 'booking_id', None) if inst else None
            )
            return installment_display_label(
                installment_number=num_int,
                booking_id=bid,
            )
        return 'Installment'

    if step in ('addon', 'addon_purchase') or (meta.get('payment_type') or '') == 'addon_purchase':
        label = (meta.get('addon_name') or '').strip()
        return f'Add-on: {label}' if label else 'Add-on'

    if step in ('initial', '', 'booking'):
        return 'Initial'
    return step.replace('_', ' ').title() or 'Payment'


def ledger_payments_for_booking(booking):
    """计入账本的 Payment 行（成功/部分退/全退）。"""
    from app.models import Payment

    rows = (
        Payment.query.filter(
            Payment.booking_id == booking.id,
            Payment.status.in_(('succeeded', 'partially_refunded', 'refunded')),
        )
        .order_by(Payment.paid_at.asc(), Payment.created_at.asc(), Payment.id.asc())
        .all()
    )
    return rows


def computed_booking_amount_paid(booking):
    """Σ(payment 基础 − 已退基础)；与 Booking.amount_paid 应对齐。"""
    total = 0.0
    for payment in ledger_payments_for_booking(booking):
        base = payment_base_amount(payment)
        refunded = payment_refunded_clamped(payment)
        total += max(0.0, base - refunded)
    return round(total, 2)


def booking_refunded_total(booking):
    """订单已退基础金额合计（Σ payment.refunded_amount，钳制后）。"""
    total = 0.0
    for payment in ledger_payments_for_booking(booking):
        total += payment_refunded_clamped(payment)
    return round(total, 2)


def booking_has_refund(booking):
    """是否有过基础额退款（部分或全额）。"""
    for payment in ledger_payments_for_booking(booking):
        if payment_refunded_clamped(payment) > 0.001:
            return True
        if (payment.status or '') in ('refunded', 'partially_refunded'):
            return True
    return False


def booking_refundable_remaining_total(booking):
    """订单剩余可退基础金额合计。"""
    total = 0.0
    for payment in ledger_payments_for_booking(booking):
        if (payment.status or '') not in ('succeeded', 'partially_refunded', 'refunded'):
            continue
        total += payment_refundable_remaining(payment)
    return round(total, 2)


def booking_refund_display_kind(booking):
    """
    退款展示分类（相对已收款，非行程全价）：
    - None：无退款
    - 'fully_refunded'：已收基础额已全部退完（无可退余额）
    - 'partially_refunded'：退过款但仍有可退余额
    """
    refunded = booking_refunded_total(booking)
    if refunded <= 0.001 and not booking_has_refund(booking):
        return None
    if refunded <= 0.001:
        # 状态标了退款但金额异常时，仍按有退款处理
        remaining = booking_refundable_remaining_total(booking)
        return 'fully_refunded' if remaining <= 0.001 else 'partially_refunded'
    remaining = booking_refundable_remaining_total(booking)
    if remaining <= 0.001:
        return 'fully_refunded'
    return 'partially_refunded'


def unpaid_manual_addons_total(booking):
    """
    Manage 后加、尚未入账成功的附加项金额合计。
    不并入分期 / Payoff / Auto Pay；须走独立付款链接。
    """
    total = 0.0
    try:
        rows = booking.addons.all()
    except Exception:
        rows = list(getattr(booking, 'addons', []) or [])
    for ba in rows:
        if (getattr(ba, 'source', None) or 'booking') != 'admin_manual':
            continue
        status = (getattr(ba, 'payment_status', None) or 'paid').strip().lower()
        if status == 'paid':
            continue
        qty = int(ba.quantity or 1)
        total += booking_addon_unit_price(ba) * qty
    return round(total, 2)


def booking_unpaid_schedule_amount(booking):
    """
    分期表仍标 pending/overdue 的金额 + 未付 Manage 后加附加项。
    全额退款并重开分期后，应用此口径补足 amount_due（避免 paid 已扣退款又减 refunded 把尾款算成 $0）。
    """
    from app.models import InstallmentPayment

    if not booking or not getattr(booking, 'id', None):
        return 0.0
    rows = (
        InstallmentPayment.query.filter(
            InstallmentPayment.booking_id == booking.id,
            InstallmentPayment.status.in_(('pending', 'overdue')),
        ).all()
    )
    sched = round(sum(float(r.amount or 0.0) for r in rows), 2)
    return round(sched + unpaid_manual_addons_total(booking), 2)


def booking_balance_due(booking, expected=None):
    """
    客户仍应付金额（Balance due）。
    善意退款且分期未重开：due = expected − paid − refunded（不把已退再收一遍）。
    退款后分期已重开未付：至少不低于未付分期/附加项合计（见 booking_unpaid_schedule_amount）。
    """
    if (getattr(booking, 'status', None) or '') == 'cancelled':
        return None
    if expected is None:
        totals = calculate_booking_total(booking)
        return round(float(totals.get('amount_due') or 0.0), 2)
    paid = float(booking.amount_paid) if booking.amount_paid is not None else 0.0
    refunded = booking_refunded_total(booking)
    accounting = round(max(0.0, float(expected) - paid - refunded), 2)
    schedule = booking_unpaid_schedule_amount(booking)
    return round(max(accounting, schedule), 2)


def booking_payoff_due(booking):
    """
    Payoff / 结清应付（基础美元）。
    与 Manage Balance due 一致，但排除未付的 Manage 后加附加项
    （那些须走独立 Add-on 付款链接，不并入分期 Payoff）。
    切勿用 total − amount_paid（退款后 amount_paid 已扣减，会把退款额再收一遍）。
    """
    due = booking_balance_due(booking)
    if due is None:
        return 0.0
    excl = unpaid_manual_addons_total(booking)
    return round(max(0.0, float(due) - excl), 2)


def booking_has_overdue_amount(booking, today=None):
    """
    当前仍有应付，且存在已过 due_date 的未付分期。
    日历日按美西（与催款一致）。
    """
    from app.models import InstallmentPayment
    from app.utils import pacific_today

    if (booking.status or '') == 'cancelled':
        return False
    if (booking.status or '') == 'fully_paid':
        return False

    today = today or pacific_today()
    past_due = (
        InstallmentPayment.query.filter(
            InstallmentPayment.booking_id == booking.id,
            InstallmentPayment.status.in_(('pending', 'overdue')),
            InstallmentPayment.due_date.isnot(None),
            InstallmentPayment.due_date < today,
        )
        .first()
    )
    if not past_due:
        return False
    try:
        due = float(calculate_booking_total(booking).get('amount_due') or 0)
    except Exception:
        due = 1.0
    return due > 0.001


def booking_payment_display_status(booking, today=None):
    """
    后台 Payment Status 展示态（不改库内 booking.status）。
    优先级：cancelled > fully_refunded / partially_refunded
           > processing（有在途 ACH/异步付款）
           > overdue
           > fully_paid+未付 Manual → deposit_paid
           > mixed+仍有欠款 → partially_paid
           > 库内 status

    列表筛选 data-status 与徽章同源；ACH 清算中不得仍标 Overdue/Deposit Paid，
    否则选 Processing 会漏单。
    """
    stored = (getattr(booking, 'status', None) or 'pending').strip() or 'pending'
    if stored == 'cancelled':
        return 'cancelled'
    kind = booking_refund_display_kind(booking)
    if kind:
        return kind

    # ACH / 异步清算中：优先于 overdue（分期已过 due 但钱在路上）
    try:
        bid = getattr(booking, 'id', None)
        if bid and booking_has_processing_ach_payment(bid):
            return 'processing'
    except Exception:
        pass

    if booking_has_overdue_amount(booking, today=today):
        return 'overdue'

    # 免费结账标 fully_paid 后又加未付 Manual：库内 status 仍可能是 fully_paid，
    # 展示上勿假装已结清（与 amount_due / unpaid_manual 对齐）。
    if stored == 'fully_paid':
        try:
            amount_due = float(calculate_booking_total(booking).get('amount_due') or 0)
        except Exception:
            amount_due = 0.0
        if amount_due > 0.001 and unpaid_manual_addons_total(booking) > 0.001:
            return 'deposit_paid'

    # 混单（全款产品 + 分期产品）：已付一部分且仍有尾款时，勿显示 Deposit Paid
    if stored not in ('fully_paid',):
        try:
            ptype = booking_payment_type_display(booking)
            is_mixed = (ptype or {}).get('key') == 'mixed'
        except Exception:
            is_mixed = False
        if is_mixed:
            amount_paid = float(getattr(booking, 'amount_paid', 0) or 0)
            try:
                amount_due = float(calculate_booking_total(booking).get('amount_due') or 0)
            except Exception:
                amount_due = 0.0
            if amount_paid > 0.001 and amount_due > 0.001:
                return 'partially_paid'

    return stored


def payment_is_payoff(payment):
    """该笔成功收款是否为 Payoff（看 payment_metadata.payment_step）。"""
    if not payment:
        return False
    meta = dict(getattr(payment, 'payment_metadata', None) or {})
    step = (meta.get('payment_step') or '').strip().lower()
    if step == 'payoff':
        return True
    # 兼容旧数据 / 其它字段
    return (meta.get('payment_type') or '').strip().lower() == 'payoff'


def booking_has_payoff(booking):
    """订单是否有过成功的 Payoff 收款。"""
    if not booking or not getattr(booking, 'id', None):
        return False
    from app.models import Payment

    for payment in Payment.query.filter(
        Payment.booking_id == booking.id,
        Payment.status.in_(('succeeded', 'partially_refunded', 'refunded')),
    ).all():
        if payment_is_payoff(payment):
            return True
    return False


def booking_ids_with_payoff(booking_ids):
    """批量：有成功 Payoff 的 booking_id 集合。"""
    from app.models import Payment

    ids = [int(i) for i in (booking_ids or []) if i is not None]
    if not ids:
        return set()
    out = set()
    for payment in Payment.query.filter(
        Payment.booking_id.in_(ids),
        Payment.status.in_(('succeeded', 'partially_refunded', 'refunded')),
    ).all():
        if payment_is_payoff(payment):
            out.add(payment.booking_id)
    return out


def reconcile_booking_ledger(booking, *, check_stripe=False):
    """
    核对：amount_paid 是否等于 Σ(base − refunded)；异常 refunded_amount。
    check_stripe=True 时再拉 Stripe Charge.amount_refunded 与本地已退对比。
    """
    stored = round(float(booking.amount_paid or 0.0), 2)
    computed = computed_booking_amount_paid(booking)
    delta = round(stored - computed, 2)
    anomalies = []
    for payment in ledger_payments_for_booking(booking):
        base = payment_base_amount(payment)
        raw = round(float(payment.refunded_amount or 0.0), 2)
        clamped = clamp_refunded_amount(raw, base)
        meta = dict(payment.payment_metadata or {})
        history = meta.get('refund_history') or []
        if abs(raw - clamped) > 0.001:
            anomalies.append({
                'payment_id': payment.id,
                'issue': 'refunded_amount_out_of_range',
                'refunded_amount': raw,
                'base': base,
                'clamped': clamped,
            })
        if clamped > 0.001 and not history:
            anomalies.append({
                'payment_id': payment.id,
                'issue': 'missing_refund_history',
                'refunded_amount': clamped,
            })
        if check_stripe:
            stripe_issue = compare_payment_refund_to_stripe(payment)
            if stripe_issue:
                anomalies.append(stripe_issue)

    if check_stripe:
        anomalies.extend(find_stripe_succeeded_local_mismatch(booking))

    return {
        'booking_id': booking.id,
        'order_number': getattr(booking, 'order_number', None),
        'stored_amount_paid': stored,
        'computed_amount_paid': computed,
        'delta': delta,
        'ok': abs(delta) < 0.015 and not anomalies,
        'anomalies': anomalies,
        'checked_stripe': bool(check_stripe),
    }


def find_stripe_succeeded_local_mismatch(booking):
    """
    本地 pending/processing/failed 但 Stripe PI 已 succeeded → 硬异常（2612MT-027 类）。
    """
    from app.models import Payment

    out = []
    rows = Payment.query.filter(
        Payment.booking_id == booking.id,
        Payment.status.in_(('pending', 'processing', 'failed')),
        Payment.stripe_payment_intent_id.isnot(None),
    ).all()
    for payment in rows:
        pi_id = payment.stripe_payment_intent_id
        if not pi_id or not str(pi_id).startswith('pi_'):
            continue
        intent = retrieve_payment_intent(pi_id)
        st = None
        if intent:
            st = intent.get('status') if isinstance(intent, dict) else getattr(intent, 'status', None)
        if st == 'succeeded':
            out.append({
                'payment_id': payment.id,
                'issue': 'stripe_succeeded_local_not',
                'local_status': payment.status,
                'stripe_status': st,
                'pi': pi_id,
            })
    return out


def heal_payment_from_stripe_succeeded(payment_id):
    """
    本地未 succeeded、Stripe 已 succeeded → 走对应入账 handler（幂等、防双加）。
    返回 True 表示已尝试 heal。
    """
    from app.models import Payment

    if not payment_id:
        return False
    payment = Payment.query.get(payment_id)
    if not payment or not payment.stripe_payment_intent_id:
        return False
    if (payment.status or '') == 'succeeded':
        return False
    intent = retrieve_payment_intent(payment.stripe_payment_intent_id)
    if not intent:
        return False
    st = intent.get('status') if isinstance(intent, dict) else getattr(intent, 'status', None)
    if st != 'succeeded':
        return False

    if isinstance(intent, dict):
        pi_dict = intent
    else:
        pi_dict = {
            'id': getattr(intent, 'id', payment.stripe_payment_intent_id),
            'amount': getattr(intent, 'amount', 0),
            'currency': getattr(intent, 'currency', 'usd'),
            'metadata': dict(getattr(intent, 'metadata', None) or {}),
            'payment_method_types': list(
                getattr(intent, 'payment_method_types', None) or []
            ),
            'latest_charge': getattr(intent, 'latest_charge', None),
        }
    meta = pi_dict.get('metadata') or {}
    step = (meta.get('payment_step') or '').strip().lower()
    ptype = (meta.get('payment_type') or '').strip().lower()
    try:
        if step == 'addon' or ptype == 'addon_purchase':
            from app.addon_payment import handle_addon_payment_succeeded
            handle_addon_payment_succeeded(pi_dict)
        else:
            # 延迟导入避免循环
            from app.routes import (
                handle_booking_payment_intent_succeeded,
                handle_payment_intent_succeeded,
                _payment_intent_is_installment_flow,
            )
            if step == 'payoff':
                handle_booking_payment_intent_succeeded(pi_dict)
            elif _payment_intent_is_installment_flow(pi_dict):
                handle_payment_intent_succeeded(pi_dict)
            else:
                handle_booking_payment_intent_succeeded(pi_dict)
                handle_payment_intent_succeeded(pi_dict)
        current_app.logger.info(
            'healed payment_id=%s from Stripe succeeded (was local %s)',
            payment_id,
            payment.status,
        )
        return True
    except Exception as e:
        current_app.logger.warning(
            'heal_payment_from_stripe_succeeded failed pay=%s: %s', payment_id, e
        )
        try:
            from app import db
            db.session.rollback()
        except Exception:
            pass
        return False


def compare_payment_refund_to_stripe(payment):
    """
    对比本地已退基础额与 Stripe Charge.amount_refunded（换算为基础口径）。
    无 PI / 拉失败时返回 anomaly 或 None（跳过）。
    """
    pi_id = getattr(payment, 'stripe_payment_intent_id', None)
    if not pi_id or not str(pi_id).startswith('pi_'):
        return None
    if (payment.status or '') not in ('succeeded', 'partially_refunded', 'refunded'):
        return None

    intent = retrieve_payment_intent(pi_id)
    if not intent:
        return {
            'payment_id': payment.id,
            'issue': 'stripe_retrieve_failed',
            'error': 'PaymentIntent retrieve returned empty',
        }

    charge_id = extract_stripe_charge_id(intent)
    amount_refunded_cents = None
    try:
        if isinstance(intent, dict):
            charges = (intent.get('charges') or {}).get('data') or []
            latest = charges[0] if charges else None
            if latest:
                amount_refunded_cents = latest.get('amount_refunded')
        else:
            charges_obj = getattr(intent, 'charges', None)
            data = getattr(charges_obj, 'data', None) if charges_obj else None
            if data:
                latest = data[0]
                amount_refunded_cents = getattr(latest, 'amount_refunded', None)
            # expand latest_charge if needed
            if amount_refunded_cents is None:
                latest_charge = getattr(intent, 'latest_charge', None)
                if latest_charge and not isinstance(latest_charge, str):
                    amount_refunded_cents = getattr(latest_charge, 'amount_refunded', None)
    except Exception as e:
        return {
            'payment_id': payment.id,
            'issue': 'stripe_retrieve_failed',
            'error': str(e)[:200],
        }

    if amount_refunded_cents is None and charge_id:
        try:
            stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
            if stripe.api_key:
                ch = stripe.Charge.retrieve(charge_id)
                amount_refunded_cents = getattr(ch, 'amount_refunded', None)
                if amount_refunded_cents is None and isinstance(ch, dict):
                    amount_refunded_cents = ch.get('amount_refunded')
        except Exception as e:
            return {
                'payment_id': payment.id,
                'issue': 'stripe_retrieve_failed',
                'error': str(e)[:200],
            }

    if amount_refunded_cents is None:
        return None

    stripe_charged = round(float(amount_refunded_cents) / 100.0, 2)
    stripe_base = stripe_refunded_as_base(payment, stripe_charged)
    local = payment_refunded_clamped(payment)
    diff = round(local - stripe_base, 2)
    if abs(diff) < 0.02:
        return None
    if diff > 0:
        return {
            'payment_id': payment.id,
            'issue': 'local_ahead_of_stripe_refund',
            'local_refunded': local,
            'stripe_refunded_base': stripe_base,
            'stripe_refunded_charged': stripe_charged,
            'severity': 'manual_review',
        }
    return {
        'payment_id': payment.id,
        'issue': 'local_behind_stripe_refund',
        'local_refunded': local,
        'stripe_refunded_base': stripe_base,
        'stripe_refunded_charged': stripe_charged,
        'severity': 'sync_from_stripe',
    }


def build_receipt_ledger_sections(booking):
    """
    收据用：Payment history / Installment schedule / Refunds。
    金额均为基础美元（不含卡费），除非字段名标明 charged/fee。
    """
    from app.models import InstallmentPayment

    payment_history = []
    refunds = []
    for payment in ledger_payments_for_booking(booking):
        base = payment_base_amount(payment)
        fee = payment_fee_amount(payment)
        charged = payment_charged_amount(payment)
        refunded = payment_refunded_clamped(payment)
        raw_refunded = round(float(payment.refunded_amount or 0.0), 2)
        net = round(max(0.0, base - refunded), 2)
        paid_at = payment.paid_at or payment.created_at
        meta = dict(payment.payment_metadata or {})
        payment_history.append({
            'id': payment.id,
            'date': paid_at,
            'type_label': payment_step_label(payment),
            'base': base,
            'fee': fee,
            'charged': charged,
            'refunded': refunded,
            'net': net,
            'status': payment.status,
            'catch_up_breakdown': (meta.get('catch_up_breakdown') or '').strip() or None,
            'catch_up_ids': (meta.get('catch_up_ids') or '').strip() or None,
            'via_auto_pay': str(meta.get('auto_pay') or '').strip() in ('1', 'true', 'True'),
        })
        history = list(meta.get('refund_history') or [])
        if history:
            for entry in history:
                try:
                    amt = float(entry.get('amount') or 0)
                except (TypeError, ValueError):
                    amt = 0.0
                if amt <= 0:
                    continue
                refunds.append({
                    'payment_id': payment.id,
                    'amount': round(amt, 2),
                    'reason': entry.get('reason') or '',
                    'at': entry.get('at'),
                    'stripe_refund_id': entry.get('stripe_refund_id'),
                })
        elif refunded > 0.001:
            refunds.append({
                'payment_id': payment.id,
                'amount': refunded,
                'reason': payment.refund_reason or (
                    'Recorded refund' if abs(raw_refunded - refunded) < 0.001
                    else f'Recorded refund (clamped from ${raw_refunded:,.2f})'
                ),
                'at': payment.refunded_at.isoformat() + 'Z' if payment.refunded_at else None,
                'stripe_refund_id': None,
            })

    book_date = booking.created_at.date() if getattr(booking, 'created_at', None) else None
    # 被补齐覆盖、但非 Payment 锚定期的分期 → schedule 备注
    covered_non_anchor_ids = set()
    for payment in ledger_payments_for_booking(booking):
        meta = dict(payment.payment_metadata or {})
        catch_ids = parse_catch_up_ids(meta)
        if len(catch_ids) < 2:
            continue
        anchor = getattr(payment, 'installment_payment_id', None)
        for cid in catch_ids:
            if anchor is None or cid != anchor:
                covered_non_anchor_ids.add(cid)

    installment_schedule = []
    rows = (
        InstallmentPayment.query.filter_by(booking_id=booking.id)
        .order_by(InstallmentPayment.installment_number.asc(), InstallmentPayment.id.asc())
        .all()
    )
    post_deposit_count = booking_post_deposit_installment_count(booking.id)
    # 客户收据按 due date 合并（与 Manage / 催款一致）；库内仍可双轨
    for group in group_installments_by_due_date(rows):
        note = None
        status = group.get('status') or 'pending'
        status_label = status.replace('_', ' ').title()
        members = group.get('installments') or []
        # 追缴计入首付 / catch-up 覆盖：组内任一行有备注则带上
        notes = []
        for inst in members:
            if (
                inst.installment_number
                and inst.installment_number > 0
                and inst.status == 'paid'
                and book_date
                and inst.due_date
                and inst.due_date < book_date
            ):
                notes.append('Included in initial payment')
            elif inst.id in covered_non_anchor_ids and inst.status == 'paid':
                notes.append('Included in catch-up payment')
        if notes:
            # 去重保序
            seen = set()
            uniq = []
            for n in notes:
                if n not in seen:
                    seen.add(n)
                    uniq.append(n)
            note = '; '.join(uniq)
            if 'initial' in note:
                status_label = 'Paid (in initial)'
            elif 'catch-up' in note:
                status_label = 'Paid (in catch-up)'
        if group.get('is_deposit'):
            label = 'Deposit'
            status_label = f'Deposit — {status_label}' if 'Deposit' not in status_label else status_label
        else:
            label = installment_display_label(
                group.get('anchor'),
                installment_number=group.get('installment_number'),
                post_deposit_count=post_deposit_count,
                booking_id=booking.id,
            )
        paid_ats = [getattr(i, 'paid_at', None) for i in members if getattr(i, 'paid_at', None)]
        installment_schedule.append({
            'number': group.get('installment_number'),
            'label': label,
            'amount': group.get('amount') or 0.0,
            'due_date': (
                None if group.get('is_deposit')
                else (group.get('due_date') or (
                    getattr(members[0], 'due_date', None) if members else None
                ))
            ),
            'status': status,
            'status_label': status_label,
            'note': note,
            'paid_at': max(paid_ats) if paid_ats else None,
            'installment_ids': group.get('installment_ids') or [],
        })

    return {
        'payment_history': payment_history,
        'installment_schedule': installment_schedule,
        'refunds': refunds,
    }


def booking_deposit_reserved(booking, deposit_hint=None):
    """订单上默认保留不退的定金（基础金额）。"""
    if deposit_hint is None:
        deposit_hint = 0.0
        for bp in booking.booking_packages:
            cfg = (bp.package.payment_plan_config if bp.package else None) or {}
            dep = cfg.get('deposit_amount') or cfg.get('deposit')
            if dep is not None:
                try:
                    deposit_hint = float(dep) * (int(bp.quantity) if bp.quantity else 1)
                    break
                except (TypeError, ValueError):
                    pass
    try:
        deposit_hint = float(deposit_hint or 0.0)
    except (TypeError, ValueError):
        deposit_hint = 0.0
    paid = round(float(booking.amount_paid or 0.0), 2)
    return round(min(max(0.0, deposit_hint), paid), 2)


def payment_max_refund(payment, booking, include_deposit=False, deposit_hint=None):
    """
    管理员可退上限（基础金额）：
    - 不超过该笔剩余基础可退
    - 默认不含定金：不超过 booking.amount_paid − 定金保留
    - 勾选 include_deposit 后可退满该笔剩余
    """
    pay_remaining = payment_refundable_remaining(payment)
    if include_deposit:
        return pay_remaining
    reserved = booking_deposit_reserved(booking, deposit_hint=deposit_hint)
    booking_cap = round(max(0.0, float(booking.amount_paid or 0.0) - reserved), 2)
    return round(min(pay_remaining, booking_cap), 2)


def stripe_refunded_as_base(payment, stripe_refunded_charged):
    """
    Stripe Charge.amount_refunded（实扣口径累计）→ 本地应记的基础已退。
    手续费不退：超过 base 的部分（卡费）忽略，不扣 Booking.amount_paid。
    """
    base = payment_base_amount(payment)
    return round(min(max(0.0, float(stripe_refunded_charged or 0.0)), base), 2)


def charged_refund_to_base(payment, refund_amount):
    """
    兼容旧调用：将实扣口径退款映射为基础金额（手续费部分截断）。
    新代码优先用 stripe_refunded_as_base 做累计换算。
    """
    return stripe_refunded_as_base(payment, refund_amount)


def process_refund(payment_intent_id, amount, reason=None):
    """
    通过 Stripe PaymentIntent 发起退款（金额为美元基础金额，不含卡费）。

    Returns:
        (refund, error_message): 成功时 (Refund, None)；失败时 (None, str)
    """
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')

    if not stripe.api_key:
        return None, 'STRIPE_SECRET_KEY not configured'

    if not payment_intent_id or not str(payment_intent_id).startswith('pi_'):
        return None, 'Invalid payment_intent_id (expected pi_…)'

    try:
        amount_cents = int(round(float(amount) * 100))
        if amount_cents <= 0:
            return None, 'Refund amount must be positive'

        params = {
            'payment_intent': payment_intent_id,
            'amount': amount_cents,
        }
        if reason:
            params['reason'] = 'requested_by_customer'
            params['metadata'] = {'refund_reason': reason[:500]}

        refund = stripe.Refund.create(**params)
        current_app.logger.info(f"Refund created: {refund.id} for amount ${amount} on {payment_intent_id}")
        return refund, None

    except stripe.error.StripeError as e:
        current_app.logger.error(f"Stripe refund failed: {str(e)}")
        return None, str(e)
    except Exception as e:
        current_app.logger.error(f"Unexpected error during refund: {str(e)}")
        return None, str(e)


def installment_has_other_unpaid(installment, all_installments=None):
    """
    当前期之外是否还有未付分期。
    无其他未付时（即最后一期）付款页不展示 PAY OFF。
    """
    from app.models import InstallmentPayment

    if not installment:
        return False
    if all_installments is None:
        booking_id = getattr(installment, 'booking_id', None)
        if not booking_id:
            return False
        all_installments = InstallmentPayment.query.filter_by(booking_id=booking_id).all()
    return any(
        getattr(i, 'id', None) != getattr(installment, 'id', None)
        and (getattr(i, 'status', None) or '') in ('pending', 'overdue')
        for i in (all_installments or [])
    )


def booking_post_deposit_installment_count(booking_id):
    """定金之后的期数：按 due_date 去重（多套餐同日合并视为一期）。"""
    from app import db
    from app.models import InstallmentPayment
    from sqlalchemy import func

    if not booking_id:
        return 0
    distinct_dates = (
        db.session.query(func.count(func.distinct(InstallmentPayment.due_date)))
        .filter(
            InstallmentPayment.booking_id == booking_id,
            InstallmentPayment.installment_number > 0,
            InstallmentPayment.due_date.isnot(None),
        )
        .scalar()
    )
    null_due = (
        InstallmentPayment.query.filter(
            InstallmentPayment.booking_id == booking_id,
            InstallmentPayment.installment_number > 0,
            InstallmentPayment.due_date.is_(None),
        ).count()
    )
    return int(distinct_dates or 0) + int(null_due or 0)


def booking_is_multi_period_plan(booking_id):
    """
    真正的多期分期：定金后有 **大于 1 期** 尾款。
    定金 + 单笔尾款（deposit + balance）不算 Installment Payments 分类。
    """
    return booking_post_deposit_installment_count(booking_id) > 1


def _booking_ids_with_post_deposit_count(count_op, count_value, booking_ids=None):
    """按定金后期数（due_date 去重）筛选 booking_id。count_op: 'eq' | 'gt'。"""
    from app import db
    from app.models import InstallmentPayment
    from sqlalchemy import func

    period_expr = func.count(func.distinct(InstallmentPayment.due_date))
    having = (
        period_expr == count_value
        if count_op == 'eq'
        else period_expr > count_value
    )
    q = (
        db.session.query(InstallmentPayment.booking_id)
        .filter(
            InstallmentPayment.installment_number > 0,
            InstallmentPayment.due_date.isnot(None),
        )
        .group_by(InstallmentPayment.booking_id)
        .having(having)
    )
    if booking_ids is not None:
        ids = list(booking_ids)
        if not ids:
            return set()
        q = q.filter(InstallmentPayment.booking_id.in_(ids))
    return {row[0] for row in q.all() if row[0] is not None}


def multi_period_booking_ids(booking_ids=None):
    """定金后 >1 期 → Installment Payments。"""
    return _booking_ids_with_post_deposit_count('gt', 1, booking_ids=booking_ids)


def single_balance_booking_ids(booking_ids=None):
    """定金后恰好 1 期尾款（Final payment）→ Full Payments。"""
    return _booking_ids_with_post_deposit_count('eq', 1, booking_ids=booking_ids)


def booking_payments_plan_kind(booking_id):
    """
    订单在 Payments 页的归属：
    - multi: 定金后 >1 期 → Installment
    - deposit_balance: 定金 + 1 笔尾款 → Full
    - one_time: 无分期尾款（一次付清等）→ Full
    """
    n = booking_post_deposit_installment_count(booking_id)
    if n > 1:
        return 'multi'
    if n == 1:
        return 'deposit_balance'
    return 'one_time'


def validate_package_payment_plan_type(package, requested_type, *, allow_full_override=False):
    """
    Validate client payment_plan_type against TripPackage.payment_plan_config.
    Returns (normalized_type, error_message|None).
    allow_full_payment defaults to True when omitted (legacy configs).
    allow_full_override: signup coupon forces pay-in-full even if the package
    is installment-only.
    """
    if not package:
        return None, 'Package not found'
    plan = (requested_type or 'full').strip()
    if plan not in ('full', 'deposit_installment'):
        return None, f'Invalid payment plan for package "{package.name}"'
    ppc = package.payment_plan_config or {}
    enabled = bool(ppc.get('enabled'))
    allow_full = ppc.get('allow_full_payment', True)
    if plan == 'deposit_installment':
        if not enabled:
            return None, f'Package "{package.name}" does not offer installment payments'
        return 'deposit_installment', None
    if enabled and allow_full is False and not allow_full_override:
        return None, f'Package "{package.name}" requires installment payment'
    return 'full', None


def booking_payment_type_display(booking):
    """
    Manage Booking「Payment Type」展示（比 Full/Installment 更细）：
    - Full：一次付清
    - Deposit + Final：定金 + 单笔尾款
    - Installment (N)：定金后 N 期尾款（N>1）
    - Mixed：同一单里既有全款又有分期套餐
    若尚无分期行但套餐选了 deposit_installment，显示 Installment（计划待生成）。
    返回 dict: { key, label }；key 用于样式。
    """
    if not booking:
        return {'key': 'full', 'label': 'Full'}
    try:
        packages = list(booking.booking_packages) if booking.booking_packages else []
    except Exception:
        packages = []
    has_full = any((getattr(bp, 'payment_plan_type', None) or 'full') != 'deposit_installment' for bp in packages)
    has_inst = any((getattr(bp, 'payment_plan_type', None) or '') == 'deposit_installment' for bp in packages)
    if has_full and has_inst:
        return {'key': 'mixed', 'label': 'Mixed'}

    kind = booking_payments_plan_kind(booking.id)
    n = booking_post_deposit_installment_count(booking.id)
    if kind == 'multi':
        return {'key': 'installment', 'label': f'Installment ({n})'}
    if kind == 'deposit_balance':
        return {'key': 'deposit_final', 'label': 'Deposit + Final'}
    # one_time：看套餐是否声明了分期计划（Manual / 尚未建 schedule）
    if has_inst:
        return {'key': 'installment', 'label': 'Installment'}
    return {'key': 'full', 'label': 'Full'}


def cancel_unpaid_installments(booking):
    """
    订单取消 / Payoff 后：未付分期（pending/overdue）标为 cancelled，并尽量取消关联 Stripe PI。
    已付分期不动。调用方负责 commit。
    """
    from app.models import InstallmentPayment

    if not booking or not getattr(booking, 'id', None):
        return 0
    rows = InstallmentPayment.query.filter(
        InstallmentPayment.booking_id == booking.id,
        InstallmentPayment.status.in_(('pending', 'overdue')),
    ).all()
    for inst in rows:
        if getattr(inst, 'payment_intent_id', None):
            safe_cancel_payment_intent(
                inst.payment_intent_id,
                reason=f'booking {booking.id} cancelled installment {inst.id}',
            )
        inst.status = 'cancelled'
    return len(rows)


def void_stale_pending_payments(booking, except_payment_intent_id=None):
    """
    结清（Payoff / 全款）后清理残留 pending Payment（如打开分期页未完成付款）。
    取消关联 Stripe PI，本地标 failed。调用方负责 commit。
    """
    from app.models import Payment

    if not booking or not getattr(booking, 'id', None):
        return 0
    rows = Payment.query.filter_by(booking_id=booking.id, status='pending').all()
    n = 0
    for payment in rows:
        pi = payment.stripe_payment_intent_id
        if except_payment_intent_id and pi == except_payment_intent_id:
            continue
        if pi:
            safe_cancel_payment_intent(
                pi,
                reason=f'booking {booking.id} void stale pending payment {payment.id}',
            )
        payment.status = 'failed'
        n += 1
    return n


def apply_refund_to_ledger(payment, booking, refund_amount, reason=None, stripe_refund_id=None,
                           cancel_booking=False, manual_only=False):
    """
    将一笔退款写入 Payment + Booking（调用方负责 commit）。

    refund_amount: 基础金额美元（不含卡费）。卡费永不计入。
    """
    refund_amount = round(float(refund_amount), 2)
    remaining = payment_refundable_remaining(payment)
    if refund_amount <= 0:
        raise ValueError('Refund amount must be positive')
    if refund_amount > remaining + 0.001:
        raise ValueError(f'Refund amount ${refund_amount:.2f} exceeds remaining ${remaining:.2f}')

    base = payment_base_amount(payment)
    already = payment_refunded_clamped(payment)
    # 不变量：0 ≤ refunded_amount ≤ base，且必须有 refund_history
    payment.refunded_amount = clamp_refunded_amount(already + refund_amount, base)
    payment.refunded_at = datetime.utcnow()
    if reason:
        payment.refund_reason = (reason or '')[:200]

    meta = dict(payment.payment_metadata or {})
    history = list(meta.get('refund_history') or [])
    history.append({
        'amount': refund_amount,
        'reason': reason or '',
        'stripe_refund_id': stripe_refund_id,
        'manual_only': bool(manual_only),
        'excludes_fee': True,
        'at': datetime.utcnow().isoformat() + 'Z',
    })
    meta['refund_history'] = history
    if stripe_refund_id:
        meta['last_stripe_refund_id'] = stripe_refund_id
    payment.payment_metadata = meta

    if payment.refunded_amount >= base - 0.001:
        payment.status = 'refunded'
        payment.refunded_amount = base
    else:
        payment.status = 'partially_refunded'

    # 基础金额退款，直接扣 Booking.amount_paid
    booking.amount_paid = max(0.0, round(float(booking.amount_paid or 0.0) - refund_amount, 2))

    if booking.amount_paid <= 0.001:
        booking.amount_paid = 0.0

    # 仅在显式勾选 Cancel booking 时取消；全额退完不自动 cancelled
    if cancel_booking:
        booking.status = 'cancelled'
        cancel_unpaid_installments(booking)
        try:
            void_stale_pending_payments(booking)
        except Exception:
            pass
        try:
            for bp in booking.booking_packages.all():
                if (bp.status or '') not in ('cancelled',):
                    bp.status = 'cancelled'
        except Exception:
            pass
        try:
            from app.auto_pay import disable_auto_pay
            disable_auto_pay(booking, source='admin_refund_cancel')
        except Exception:
            pass
    elif booking.status == 'fully_paid':
        booking.status = 'deposit_paid' if booking.amount_paid > 0.001 else 'pending'

    # 全额退回后付加购行：恢复 unpaid，可再发收款链接（部分退仍保持 paid）
    # 同期：该笔覆盖的分期打回 pending/overdue（payoff 则重开被取消的期）
    if payment.status == 'refunded':
        _reopen_manual_addons_for_refunded_payment(payment)
        reopen_installments_for_refunded_payment(payment)

    return {
        'refund_amount': refund_amount,
        'base_reduction': refund_amount,
        'payment_refunded_amount': payment.refunded_amount,
        'booking_amount_paid': booking.amount_paid,
        'booking_status': booking.status,
    }


def _reopen_manual_addons_for_refunded_payment(payment):
    """Payment 全额退款后，把关联的 manual BookingAddOn 从 paid 打回 unpaid。"""
    from app.models import BookingAddOn

    if not payment or not payment.id:
        return
    linked = BookingAddOn.query.filter_by(payment_id=payment.id).all()
    meta = payment.payment_metadata if isinstance(payment.payment_metadata, dict) else {}
    ba_id = meta.get('booking_addon_id')
    if ba_id is not None:
        try:
            ba_id = int(ba_id)
        except (TypeError, ValueError):
            ba_id = None
        if ba_id:
            extra = BookingAddOn.query.get(ba_id)
            if extra is not None and extra not in linked:
                linked.append(extra)
    for ba in linked:
        if (getattr(ba, 'source', None) or 'booking') != 'admin_manual':
            continue
        ba.payment_status = 'unpaid'
        ba.payment_id = None
        ba.stripe_payment_intent_id = None


def booking_package_unit_price(bp):
    """订单套餐单价：优先 BookingPackage.unit_price 快照，否则 live TripPackage.price。"""
    if bp is None:
        return 0.0
    snap = getattr(bp, 'unit_price', None)
    if snap is not None:
        try:
            return float(snap)
        except (TypeError, ValueError):
            pass
    pkg = getattr(bp, 'package', None)
    if pkg is not None and getattr(pkg, 'price', None) is not None:
        try:
            return float(pkg.price)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def booking_addon_unit_price(ba):
    """订单附加项单价：优先 price_at_booking 快照，否则 live TripAddOn.price。"""
    if ba is None:
        return 0.0
    snap = getattr(ba, 'price_at_booking', None)
    if snap is not None:
        try:
            return float(snap)
        except (TypeError, ValueError):
            pass
    addon = getattr(ba, 'addon', None)
    if addon is not None and getattr(addon, 'price', None) is not None:
        try:
            return float(addon.price)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def booking_addon_is_manual(ba):
    """Manage 后加附加项（独立付款链接，不吃报名折扣码）。"""
    return (getattr(ba, 'source', None) or 'booking').strip() == 'admin_manual'


def booking_signup_subtotal(booking):
    """
    报名结构小计：套餐 + 非 admin_manual 附加项。
    折扣码只作用于这一块（与「后加不加 promo」一致）。
    """
    subtotal = 0.0
    try:
        packages = booking.booking_packages.all()
    except Exception:
        packages = list(getattr(booking, 'booking_packages', []) or [])
    for bp in packages:
        package_price = booking_package_unit_price(bp)
        quantity = int(bp.quantity) if bp.quantity else 1
        subtotal += package_price * quantity

    try:
        addons = booking.addons.all()
    except Exception:
        addons = list(getattr(booking, 'addons', []) or [])
    for addon in addons:
        if booking_addon_is_manual(addon):
            continue
        addon_price = booking_addon_unit_price(addon)
        quantity = int(addon.quantity) if addon.quantity else 1
        subtotal += addon_price * quantity
    return round(subtotal, 2)


def booking_manual_addons_subtotal(booking):
    """全部 admin_manual 行价合计（含已付 / 未付；结构口径）。"""
    total = 0.0
    try:
        addons = booking.addons.all()
    except Exception:
        addons = list(getattr(booking, 'addons', []) or [])
    for addon in addons:
        if not booking_addon_is_manual(addon):
            continue
        addon_price = booking_addon_unit_price(addon)
        quantity = int(addon.quantity) if addon.quantity else 1
        total += addon_price * quantity
    return round(total, 2)


def calculate_booking_total(booking):
    """
    计算 Booking 的总金额（包括套餐、附加项、折扣）

    口径：
    - 折扣码只扣「报名结构」= 套餐 + source!=admin_manual 的附加项
    - Manage 后加（admin_manual）永远叠在折扣之后，不参与 promo
    - total = max(0, signup_subtotal - discount) + manual_subtotal

    Returns:
        dict: subtotal / signup_subtotal / manual_subtotal / discount /
              discount_applied / total / amount_paid / amount_refunded / amount_due
    """
    signup_subtotal = booking_signup_subtotal(booking)
    manual_subtotal = booking_manual_addons_subtotal(booking)
    subtotal = round(signup_subtotal + manual_subtotal, 2)

    discount = float(booking.discount_amount) if booking.discount_amount else 0.0
    discount_applied = min(max(0.0, discount), signup_subtotal)
    trip_total = max(0.0, signup_subtotal - discount)
    total = round(trip_total + manual_subtotal, 2)

    amount_paid = float(booking.amount_paid) if booking.amount_paid else 0.0
    amount_refunded = booking_refunded_total(booking)
    # 善意退款且未重开分期：减去 refunded，避免把已退再收一遍。
    # 若分期已重开为未付：schedule 义务仍在，取 max，否则 012 类会出现 due=$0 但仍有 #2 pending。
    accounting_due = max(0.0, total - amount_paid - amount_refunded)
    schedule_due = booking_unpaid_schedule_amount(booking)
    amount_due = round(max(accounting_due, schedule_due), 2)

    return {
        'subtotal': subtotal,
        'signup_subtotal': signup_subtotal,
        'manual_subtotal': manual_subtotal,
        'discount': discount,
        'discount_applied': round(discount_applied, 2),
        'total': total,
        'amount_paid': amount_paid,
        'amount_refunded': amount_refunded,
        'amount_due': amount_due,
    }


def calculate_initial_payment_amount(booking, payment_plan='full'):
    """
    计算首付款金额（追缴模式：Catch-up Mode）
    
    根据设计文档，如果用户报名时，分期计划中的某些期数已经过期（DueDate < Today），
    则这些过期的金额必须合并到首付款中一次性支付。
    
    公式：首付款 = 定金 + 所有过期分期的金额 + 所有附加项金额
    
    Args:
        booking: Booking 对象
        payment_plan: 支付计划类型 ('full' 或 'deposit_installment')
        
    Returns:
        dict: {
            'initial_amount': 首付款金额,
            'deposit': 定金金额,
            'overdue_installments': 过期分期金额总和,
            'addons': 附加项金额总和,
            'overdue_details': 过期分期详情列表
        }
    """
    today = date.today()
    initial_amount = 0.0
    deposit_amount = 0.0
    overdue_installments_total = 0.0
    addons_total = 0.0
    overdue_details = []
    
    # 如果是全款支付，返回总金额
    if payment_plan == 'full':
        total_info = calculate_booking_total(booking)
        return {
            'initial_amount': total_info['total'],
            'deposit': 0.0,
            'overdue_installments': 0.0,
            'addons': total_info['subtotal'] - sum(
                booking_package_unit_price(bp) * (int(bp.quantity) if bp.quantity else 1)
                for bp in booking.booking_packages.all()
            ),
            'overdue_details': []
        }
    
    # 计算附加项金额
    for addon in booking.addons.all():
        addon_price = booking_addon_unit_price(addon)
        quantity = int(addon.quantity) if addon.quantity else 1
        addons_total += addon_price * quantity
    
    # 遍历所有 BookingPackage，检查分期付款计划
    for bp in booking.booking_packages.all():
        if not bp.package:
            continue
            
        # 检查是否有分期付款计划
        if bp.payment_plan_type == 'deposit_installment' and bp.package.payment_plan_config:
            config = bp.package.payment_plan_config
            if config and config.get('enabled'):
                # 获取定金金额
                deposit = config.get('deposit_amount', 0.0) or config.get('deposit', 0.0)
                deposit_amount += float(deposit) * (int(bp.quantity) if bp.quantity else 1)
                
                # 检查分期付款计划中的过期分期
                installments = config.get('installments', [])
                for inst_data in installments:
                    due_date_str = inst_data.get('date')
                    if not due_date_str:
                        continue
                    
                    try:
                        due_date = datetime.strptime(due_date_str, '%Y-%m-%d').date()
                        inst_amount = float(inst_data.get('amount', 0.0))
                        quantity = int(bp.quantity) if bp.quantity else 1
                        
                        # 如果到期日期 < 今天，则过期，需要合并到首付款
                        if due_date < today:
                            overdue_amount = inst_amount * quantity
                            overdue_installments_total += overdue_amount
                            overdue_details.append({
                                'package_name': bp.package.name,
                                'due_date': due_date_str,
                                'amount': inst_amount,
                                'quantity': quantity,
                                'total': overdue_amount
                            })
                    except (ValueError, TypeError) as e:
                        current_app.logger.error(f"Invalid installment date or amount: {due_date_str}, {str(e)}")
                        continue
        else:
            # 如果没有分期付款计划，使用套餐全价（快照）作为首付款
            package_price = booking_package_unit_price(bp)
            quantity = int(bp.quantity) if bp.quantity else 1
            deposit_amount += package_price * quantity
    
    # 计算首付款总额：定金 + 过期分期 + 附加项
    initial_amount = deposit_amount + overdue_installments_total + addons_total
    
    current_app.logger.info(
        f"Initial payment calculated for booking {booking.id}: "
        f"deposit={deposit_amount}, overdue={overdue_installments_total}, "
        f"addons={addons_total}, total={initial_amount}"
    )
    
    return {
        'initial_amount': initial_amount,
        'deposit': deposit_amount,
        'overdue_installments': overdue_installments_total,
        'addons': addons_total,
        'overdue_details': overdue_details
    }