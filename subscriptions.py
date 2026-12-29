"""MOVENTA subscription settings and user-facing terms."""

import config

TRIAL_DAYS = 7
TRIAL_SECONDS = TRIAL_DAYS * 24 * 60 * 60
SUBSCRIPTION_PERIOD_SECONDS = 30 * 24 * 60 * 60
PAID_PLAN = "premium"
# Retired IDs are only for stored invoices and existing recurring mandates.
RETIRED_PRICES = {"pro": 499, "legacy": 500}

PLANS = {
    "free": {
        "name": "Free",
        "price_rub": 0,
        "features": (
            "profile",
            "diary",
            "basic_stats",
            "progress",
        ),
    },
    PAID_PLAN: {
        "name": "Premium",
        "price_rub": 299,
        "features": (
            "profile",
            "diary",
            "basic_stats",
            "progress",
            "map",
            "forecast",
            "observations",
            "weather",
            "long_forecast",
            "advanced_analytics",
            "notifications",
        ),
    },
}


def access_plan(plan_id: str) -> str:
    """Map historic entitlements without modifying stored subscription rows."""
    return PAID_PLAN if plan_id in RETIRED_PRICES else plan_id


def plan_price(plan_id: str) -> int:
    """Price of a current plan or an existing historical agreement."""
    if plan_id in RETIRED_PRICES:
        return RETIRED_PRICES[plan_id]
    plan = PLANS.get(plan_id)
    if not plan:
        raise ValueError("Unsupported subscription plan")
    return plan["price_rub"]


def checkout_amount_kopeks(plan_id: str, discount_percent: int = 0) -> int:
    return plan_price(plan_id) * (100 - discount_percent)


def payment_amount_kopeks(payment) -> int:
    # Old invoices predate the amount column and were issued at the base price.
    amount = payment["amount_kopeks"] if "amount_kopeks" in payment.keys() else None
    return checkout_amount_kopeks(payment["plan_id"]) if amount is None else amount


def format_payment_amount(amount_kopeks: int) -> str:
    rubles, kopeks = divmod(amount_kopeks, 100)
    return f"{rubles}.{kopeks:02d}"


def plan_features(plan_id: str) -> tuple[str, ...]:
    """Return server-enforced features for a plan."""
    plan = PLANS.get(access_plan(plan_id))
    if not plan:
        raise ValueError("Unsupported subscription plan")
    return plan["features"]


def has_feature(plan_id: str, feature: str) -> bool:
    return feature in plan_features(plan_id)

_RENEWAL_TERMS = (
    "• Для автопродления способ оплаты сохраняется в ЮKassa с согласия "
    "пользователя. Повторные списания можно отменить в профиле MOVENTA.\n"
    if config.YOOKASSA_RECURRING_ENABLED
    else "• Оплата разовая: автоматических списаний нет, для нового периода "
    "нужно оплатить подписку вручную.\n"
)

TERMS_TEXT_RU = (
    "Условия MOVENTA\n\n"
    + "• Тариф Free предоставляется бесплатно. Тариф Premium стоит "
    f"{plan_price(PAID_PLAN)} ₽ за 30 дней.\n"
    + _RENEWAL_TERMS
    + "• Оплаченный период начинается после текущего оплаченного периода, "
    "если он ещё действует, иначе сразу после оплаты.\n"
    + (
        "• После отмены автопродления новых списаний не будет, а доступ "
        "сохранится до оплаченной даты.\n"
        if config.YOOKASSA_RECURRING_ENABLED
        else ""
    )
    + "• Для вопросов по оплате отправьте команду /paysupport.\n\n"
    + "Нажимая кнопку оплаты, пользователь подтверждает согласие с этими условиями."
)
