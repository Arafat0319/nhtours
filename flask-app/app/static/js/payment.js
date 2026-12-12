const {
    bookingId,
    bookingAddonId,
    installmentId,
    clientSecret,
    publishableKey,
    successUrl,
    paymentIntentId,
    baseAmountCents,
    remainingAmountCents,
    paymentPlan,
    paymentStep,
} = window.checkoutConfig || {};

const messageElement = document.getElementById("payment-message");
const placeOrderButton = document.getElementById("place-order-btn");
const payoffCheckbox = document.getElementById("payoff-checkbox");

let stripe = null;
let elements = null;
let paymentElement = null;
let lastPaymentMethodId = null;
let quoteInFlight = false;
let quoteTimer = null;
let lastQuote = null;
let isPayoffMode = false;
/** Place Order 后进入 ACH 微验证等待态（勿在 finally 里恢复 Place Order） */
let achVerifyWaiting = false;
let pendingAchVerifyUrl = null;

const ACH_MICRODEPOSIT_WAIT_MSG =
    "Your bank needs a quick verification before this ACH payment can continue. " +
    "We emailed you a verification link — please open that email and complete verification there. " +
    "You may also see a small deposit or code from Stripe in your bank activity (often within 1–2 business days). " +
    "Do not submit payment again.";

/** 触发后端补发验证邮件（webhook 丢失时的兜底） */
const triggerAchVerifyEmailNotify = (piId) => {
    if (!piId) return;
    try {
        fetch(
            "/api/payment/status?payment_intent_id=" + encodeURIComponent(piId),
            { headers: { "X-Requested-With": "XMLHttpRequest" } }
        ).catch(function () {});
    } catch (e) {
        /* ignore */
    }
};

const showAchMicrodepositWaiting = (verifyUrl, piId) => {
    achVerifyWaiting = true;
    pendingAchVerifyUrl = verifyUrl || null;
    clearMessage();

    const hint = document.getElementById("ach-payment-hint");
    if (hint) {
        hint.textContent = ACH_MICRODEPOSIT_WAIT_MSG;
        hint.classList.remove("hidden");
    } else {
        showMessage(ACH_MICRODEPOSIT_WAIT_MSG);
    }

    const paymentBox = document.getElementById("payment-element");
    if (paymentBox) {
        const wrap = paymentBox.closest(".bg-white") || paymentBox.parentElement;
        if (wrap) wrap.classList.add("hidden");
    }

    if (placeOrderButton) {
        if (pendingAchVerifyUrl) {
            placeOrderButton.disabled = false;
            placeOrderButton.textContent = "Open verification page";
        } else {
            placeOrderButton.disabled = true;
            placeOrderButton.textContent = "Check your email";
        }
    }

    triggerAchVerifyEmailNotify(piId || paymentIntentId || null);
};

function formatMoneyAmount(num) {
    const n = typeof num === 'number' ? num : parseFloat(num);
    if (isNaN(n)) return '0';
    if (Math.abs(n - Math.round(n * 100) / 100) < 1e-9) return String(Math.round(n));
    const s = n.toFixed(2);
    return s.replace(/\.?0+$/, '');
}
/** 客户可见金额一律两位小数，避免被误认为多收 */
function formatCurrency(cents) {
    const n = typeof cents === 'number' ? cents : parseFloat(cents);
    if (isNaN(n)) return '$0.00';
    return '$' + (Math.round(n) / 100).toFixed(2);
}
const formatMoney = (cents) => '$' + formatMoneyAmount(cents / 100);

const updateSummary = (quote) => {
    const summaryBase = document.getElementById("summary-base");
    const summaryFee = document.getElementById("summary-fee");
    const summaryTotal = document.getElementById("summary-total");
    
    if (summaryBase) summaryBase.textContent = formatCurrency(quote.base_amount);
    if (summaryFee) summaryFee.textContent = formatCurrency(quote.fee);
    if (summaryTotal) summaryTotal.textContent = formatCurrency(quote.final_amount);
};

const showMessage = (text) => {
    if (messageElement) {
        messageElement.textContent = text;
        messageElement.classList.remove("hidden");
    }
};

const showPreSubmitError = () => {
    showMessage("Please complete your card details before continuing.");
};

const PAYMENT_FAILURE_FALLBACK = "Your payment could not be completed. Please try again.";
const API_ERROR_MESSAGES = {
    payment_intent_not_found:
        "We could not start this payment. Please refresh the page or reopen the payment link from your email, then try again.",
    payment_not_pending:
        "This payment session is no longer active. Please refresh the page or reopen your payment link.",
    payment_intent_locked:
        "This payment is already awaiting bank verification or processing. Please reload the page and do not submit again.",
    payment_processing:
        "A bank transfer for this order is already processing. Please wait until it clears before trying again.",
    payment_intent_update_failed:
        "We could not update this payment. Please refresh and try again.",
    addon_not_found: "We could not find this add-on payment. Please use the payment link from your email.",
    unsupported_payment_step: "We could not start this payment. Please refresh the page and try again.",
    no_balance_due: "There is no balance due on this payment.",
    booking_not_found: "We could not find this booking. Please use the payment link from your email.",
    installment_not_found: "We could not find this installment. Please use the payment link from your email.",
    "Quote failed": "We could not update this payment. Please refresh and try again.",
    "Payment update failed": "We could not update this payment. Please refresh and try again.",
};

const formatPaymentFailureMessage = (errorOrMsg) => {
    if (!errorOrMsg) return PAYMENT_FAILURE_FALLBACK;
    if (typeof errorOrMsg === "string") {
        const s = errorOrMsg.trim();
        if (!s) return PAYMENT_FAILURE_FALLBACK;
        if (API_ERROR_MESSAGES[s]) return API_ERROR_MESSAGES[s];
        if (/^[a-z][a-z0-9_]*$/.test(s) && s.indexOf("_") !== -1) {
            return PAYMENT_FAILURE_FALLBACK;
        }
        return s;
    }
    const msg = (errorOrMsg.message && String(errorOrMsg.message).trim()) || "";
    if (msg) {
        if (API_ERROR_MESSAGES[msg]) return API_ERROR_MESSAGES[msg];
        if (/^[a-z][a-z0-9_]*$/.test(msg) && msg.indexOf("_") !== -1) {
            return PAYMENT_FAILURE_FALLBACK;
        }
        return msg;
    }
    return PAYMENT_FAILURE_FALLBACK;
};

const apiErrorText = (result, fallback) => {
    if (result && result.message) return formatPaymentFailureMessage(result.message);
    if (result && result.error) return formatPaymentFailureMessage(result.error);
    return fallback || PAYMENT_FAILURE_FALLBACK;
};

const showPaymentFailed = (errorOrMsg) => {
    showMessage(formatPaymentFailureMessage(errorOrMsg));
};

const clearMessage = () => {
    if (messageElement) {
        messageElement.textContent = "";
        messageElement.classList.add("hidden");
    }
};

// 初始化 Stripe Elements
if (clientSecret && publishableKey) {
    try {
        stripe = Stripe(publishableKey);
        elements = stripe.elements({
            clientSecret,
            paymentMethodCreation: "manual",
            appearance: {
                variables: {
                    fontFamily: '"Source Sans Pro", sans-serif',
                },
            },
        });
        paymentElement = elements.create("payment", {
            paymentMethodOrder: ["card", "us_bank_account"],
            wallets: {
                applePay: "never",
                googlePay: "never",
            },
            fields: {
                billingDetails: {
                    name: "auto",
                    email: "auto",
                    phone: "auto",
                    address: "auto",
                },
            },
        });
        paymentElement.mount("#payment-element");
        paymentElement.on("change", (event) => {
            var hint = document.getElementById("ach-payment-hint");
            if (hint) {
                var type = (event && event.value && event.value.type) || "";
                hint.classList.toggle("hidden", type !== "us_bank_account");
            }
        });
    } catch (error) {
        console.error("Failed to initialize Stripe Elements:", error);
        showMessage("Payment is not ready. Please refresh the page.");
        if (placeOrderButton) {
            placeOrderButton.disabled = true;
        }
    }
} else {
    showMessage("Payment is not ready. Please refresh the page.");
    console.error("Payment initialization failed:", {
        hasPublishableKey: !!publishableKey,
        hasClientSecret: !!clientSecret,
        publishableKey: publishableKey ? publishableKey.substring(0, 20) + "..." : null,
        clientSecret: clientSecret ? clientSecret.substring(0, 20) + "..." : null
    });
    if (placeOrderButton) {
        placeOrderButton.disabled = true;
    }
}

const requestQuote = async (silent = false) => {
    if (quoteInFlight || !elements || !stripe) {
        console.log("requestQuote blocked:", { quoteInFlight, hasElements: !!elements, hasStripe: !!stripe });
        return false;
    }
    quoteInFlight = true;
    clearMessage();

    console.log("Submitting elements...");
    const { error: submitError } = await elements.submit();
    if (submitError) {
        console.error("Elements submit error:", submitError);
        quoteInFlight = false;
        if (!silent) {
            showPreSubmitError();
        }
        return false;
    }

    console.log("Creating payment method...");
    const { error, paymentMethod } = await stripe.createPaymentMethod({
        elements,
    });

    if (error) {
        console.error("Payment method creation error:", error);
        quoteInFlight = false;
        if (!silent) {
            showPreSubmitError();
        }
        return false;
    }

    if (!paymentMethod || !paymentMethod.id) {
        console.error("Payment method is null or has no id:", paymentMethod);
        quoteInFlight = false;
        if (!silent) {
            showPreSubmitError();
        }
        return false;
    }

    console.log("Payment method created:", paymentMethod.id);

    if (paymentMethod.id === lastPaymentMethodId) {
        quoteInFlight = false;
        return true;
    }

    lastPaymentMethodId = paymentMethod.id;

    try {
        // 如果勾选了 payoff，使用剩余余额作为基础金额，并且优先使用 booking_id
        const currentPaymentStep = isPayoffMode ? 'payoff' : (paymentStep || null);
        const currentBaseAmount = isPayoffMode && remainingAmountCents ? remainingAmountCents : baseAmountCents;
        
        // 在 payoff 模式下，如果同时有 booking_id 和 installment_id，优先使用 booking_id
        const requestBody = {
            booking_id: (isPayoffMode && bookingId) ? bookingId : (bookingId || null),
            installment_id: (isPayoffMode && bookingId) ? null : (installmentId || null),  // payoff 模式下不使用 installment_id
            payment_method_id: paymentMethod.id,
            payment_step: currentPaymentStep,
            base_amount_cents: currentBaseAmount || null,  // 用于测试场景或 payoff 模式
            payment_intent_id: paymentIntentId || null,
            booking_addon_id: bookingAddonId || null,
        };
        console.log("Sending quote request:", requestBody);
        const response = await fetch("/api/payment/quote", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(requestBody),
        });
        console.log("Quote response status:", response.status, response.statusText);
        const result = await response.json();
        if (!response.ok) {
            throw new Error(apiErrorText(result, "Quote failed"));
        }
        console.log("Quote received:", result);
        lastQuote = result;
        updateSummary(result);
    } catch (err) {
        console.error("Quote request failed:", err);
        if (!silent) {
            showPaymentFailed(err);
        }
    } finally {
        quoteInFlight = false;
    }
    return true;
};

// 勾选框事件监听器
if (payoffCheckbox) {
    let payoffUpdateTimer = null;
    
    payoffCheckbox.addEventListener("change", async (e) => {
        isPayoffMode = e.target.checked;
        
        // 立即更新基础金额显示，提供即时反馈
        const currentBaseAmount = isPayoffMode && remainingAmountCents ? remainingAmountCents : baseAmountCents;
        
        // 立即更新 summary_items 中的金额显示
        const summaryItemAmount = document.getElementById("summary-item-amount");
        if (summaryItemAmount) {
            if (isPayoffMode && remainingAmountCents) {
                summaryItemAmount.textContent = formatMoney(remainingAmountCents);
            } else {
                const baseAmount = summaryItemAmount.getAttribute("data-base-amount");
                if (baseAmount) {
                    summaryItemAmount.textContent = formatMoney(parseInt(baseAmount));
                } else {
                    summaryItemAmount.textContent = formatMoney(baseAmountCents);
                }
            }
        }
        
        // 立即更新 total（使用当前 fee，如果有的话）
        const currentFee = lastQuote ? lastQuote.fee : 0;
        const finalAmount = currentBaseAmount + currentFee;
        updateSummary({
            base_amount: currentBaseAmount,
            fee: currentFee,
            final_amount: finalAmount,
        });
        
        // 清除之前的定时器
        if (payoffUpdateTimer) {
            clearTimeout(payoffUpdateTimer);
        }
        
        // 延迟重新计算 fee（防抖处理，避免频繁请求）
        payoffUpdateTimer = setTimeout(async () => {
            // 如果之前有 payment method，直接使用它重新计算 fee
            if (lastPaymentMethodId) {
                try {
                    const currentPaymentStep = isPayoffMode ? 'payoff' : (paymentStep || null);
                    const requestBody = {
                        booking_id: (isPayoffMode && bookingId) ? bookingId : (bookingId || null),
                        installment_id: (isPayoffMode && bookingId) ? null : (installmentId || null),
                        payment_method_id: lastPaymentMethodId,
                        payment_step: currentPaymentStep,
                        base_amount_cents: currentBaseAmount || null,
                    };
                    const response = await fetch("/api/payment/quote", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(requestBody),
                    });
                    const result = await response.json();
                    if (response.ok) {
                        lastQuote = result;
                        updateSummary(result);
                        return;
                    }
                } catch (err) {
                    console.error("Quote request error:", err);
                }
            }
            
            // 如果卡片信息已填写，尝试获取新的 payment method 并重新计算 fee
            if (paymentElement && elements && stripe && !lastPaymentMethodId) {
                try {
                    const { error: submitError } = await elements.submit();
                    if (!submitError) {
                        const { error, paymentMethod } = await stripe.createPaymentMethod({
                            elements,
                        });
                        if (!error && paymentMethod && paymentMethod.id) {
                            lastPaymentMethodId = paymentMethod.id;
                            await requestQuote(true);
                            return;
                        }
                    }
                } catch (err) {
                    console.log("Could not get payment method:", err);
                }
            }
        }, 100); // 100ms 防抖延迟
    });
}

if (paymentElement) {
    paymentElement.on("change", (event) => {
        console.log("Payment element changed:", { complete: event.complete, empty: event.empty });
        if (!event.complete) {
            lastPaymentMethodId = null;
            lastQuote = null;
            const currentBaseAmount = isPayoffMode && remainingAmountCents ? remainingAmountCents : baseAmountCents;
            updateSummary({
                base_amount: currentBaseAmount ?? 0,
                fee: 0,
                final_amount: currentBaseAmount ?? 0,
            });
            return;
        }
        if (quoteTimer) {
            clearTimeout(quoteTimer);
        }
        quoteTimer = setTimeout(() => {
            console.log("Triggering quote request...");
            requestQuote(true);
        }, 500);
    });
}

if (placeOrderButton) {
    placeOrderButton.addEventListener("click", async (e) => {
        e.preventDefault();

        // 已进入微验证等待：可选再打开 Stripe 验证页（主路径仍是邮件）
        if (achVerifyWaiting) {
            if (pendingAchVerifyUrl) {
                window.location.href = pendingAchVerifyUrl;
            }
            return;
        }

        clearMessage();

        if (!stripe || !elements) {
            showMessage("Payment is not ready. Please refresh the page.");
            return;
        }

        if (!lastQuote) {
            await requestQuote(false);
            if (!lastQuote) {
                showPreSubmitError();
                return;
            }
        }

        placeOrderButton.disabled = true;
        placeOrderButton.textContent = "Processing...";

        try {
            // 使用和 Quote 一样的逻辑处理 payoff 模式
            const currentPaymentStep = isPayoffMode ? 'payoff' : (paymentStep || null);
            const currentInstallmentId = (isPayoffMode && bookingId) ? null : (installmentId || null);
            
            const response = await fetch("/api/payment/intent", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    booking_id: bookingId || null,
                    installment_id: currentInstallmentId,
                    payment_method_id: lastPaymentMethodId,
                    payment_plan: paymentPlan || "full",
                    payment_step: currentPaymentStep,
                    payment_intent_id: paymentIntentId || null,
                    booking_addon_id: bookingAddonId || null,
                }),
            });
            const result = await response.json();
            if (!response.ok) {
                if (
                    result.error === "payment_intent_locked"
                    || result.error === "payment_not_pending"
                    || result.error === "payment_intent_not_found"
                ) {
                    showMessage(apiErrorText(result, "Please refresh the page and try again."));
                    setTimeout(function () { window.location.reload(); }, 1200);
                    return;
                }
                throw new Error(apiErrorText(result, "Payment update failed"));
            }

            const { error, paymentIntent } = await stripe.confirmPayment({
                elements,
                confirmParams: {
                    return_url: successUrl,
                },
                redirect: "if_required",
            });

            if (error) {
                showPaymentFailed(error);
                return;
            }
            if (paymentIntent && paymentIntent.status === "processing") {
                window.location.href = successUrl + (successUrl.indexOf("?") >= 0 ? "&" : "?") + "ach_processing=1";
                return;
            }
            if (paymentIntent && paymentIntent.status === "succeeded") {
                window.location.href = successUrl;
                return;
            }
            // ACH 微存款：停在本页说明「会发验证邮件」（原设计）；可选打开 Stripe 验证页
            if (paymentIntent && paymentIntent.status === "requires_action") {
                const na = paymentIntent.next_action || {};
                const md = na.verify_with_microdeposits || {};
                const verifyUrl =
                    na.type === "verify_with_microdeposits"
                        ? (md.hosted_verification_url || null)
                        : null;
                showAchMicrodepositWaiting(
                    verifyUrl,
                    (paymentIntent && paymentIntent.id) || paymentIntentId || null
                );
                return;
            }
            showMessage("Payment is not complete yet. Please check your email or try again.");
        } catch (err) {
            showPaymentFailed(err);
        } finally {
            if (placeOrderButton && !achVerifyWaiting) {
                placeOrderButton.disabled = false;
                placeOrderButton.textContent = "Place Order";
            }
        }
    });
}

// 离开付款页：作废空壳（微验证等待中不调用）
window.addEventListener("pagehide", function () {
    if (!paymentIntentId || achVerifyWaiting) return;
    try {
        var body = JSON.stringify({
            payment_intent_id: paymentIntentId,
            reason: "checkout_pagehide",
        });
        if (navigator.sendBeacon) {
            navigator.sendBeacon(
                "/api/payment/abandon-pending",
                new Blob([body], { type: "application/json" })
            );
        }
    } catch (e) {
        /* ignore */
    }
});
