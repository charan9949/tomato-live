"""Grounded support assistant. Model routing is optional; rendering is factual."""
import logging
import httpx

log = logging.getLogger(__name__)

REASONS = {
    "CANCELLED": "The order has been cancelled.",
    "DELIVERED": "The order has been delivered.",
    "PAYMENT_PENDING": "Payment has not succeeded yet.",
    "AWAITING_RESTAURANT_ACCEPTANCE": "The restaurant has not accepted the paid order yet.",
    "RESTAURANT_PREPARATION": "The restaurant is preparing the order.",
    "AWAITING_RIDER": "The order is ready and the dispatch worker is looking for a rider.",
    "DISPATCH_WAIT": "The order is ready but has been waiting for a rider for at least 30 seconds.",
    "RIDER_OFFLINE": "No fresh rider GPS ping is available; the rider may be offline.",
    "RIDER_EN_ROUTE_TO_PICKUP": "The rider has accepted the offer and pickup is pending.",
    "IN_TRANSIT": "The rider has picked up the order and delivery is pending.",
}
TOOL_NAMES = ("get_order_tracking", "classify_delay_reason")


def choose_intent(settings, question):
    """Optional OpenAI-compatible function-call router. Never send order records."""
    rule = "delay" if any(word in question.lower() for word in ("late", "delay", "long", "why")) else "where"
    if not settings.support_model or not settings.support_api_key:
        return rule, "deterministic_tool_router"
    functions = [
        {"type": "function", "function": {"name": name, "description": description,
         "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}
        for name, description in (
            ("get_order_tracking", "Find the current delivery location, status and ETA."),
            ("classify_delay_reason", "Explain why the order is late or waiting."))]
    try:
        result = httpx.post(settings.support_api_base.rstrip("/")+"/chat/completions",
                            headers={"Authorization": "Bearer "+settings.support_api_key},
                            json={"model": settings.support_model, "messages": [
                                {"role": "system", "content": "Select one tool for the question. "
                                 "Do not answer or request another order; use classify_delay_reason for why/late/delay."},
                                {"role": "user", "content": question}],
                                "tools": functions, "tool_choice": "required"},
                            timeout=5, trust_env=False)
        result.raise_for_status()
        calls = result.json()["choices"][0]["message"]["tool_calls"]
        names = [call["function"]["name"] for call in calls]
        if names and all(name in TOOL_NAMES for name in names):
            return ("delay" if "classify_delay_reason" in names else "where"), "model_tool_router"
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        log.warning("Optional model router unavailable; using deterministic routing.")
    return rule, "deterministic_tool_router"


def ask(service, actor, request):
    # Authorization happens before any optional external model interaction.
    snapshot = service.tracking(actor, request.order_id)
    intent, routing = choose_intent(service.settings, request.question)
    reason = service.classify_delay_reason(request.order_id, actor, snapshot)
    # Both real server-side tools are executed for every question so the answer and
    # ops reason never depend on model prose or guessed order details.
    calls = [{"name": "get_order_tracking", "result": snapshot},
             {"name": "classify_delay_reason", "result": {"reason": reason}}]
    if intent == "delay":
        answer = f"Current status: {snapshot['status']}. Observed reason: {REASONS[reason]}"
        if reason in ("IN_TRANSIT", "RIDER_EN_ROUTE_TO_PICKUP", "RESTAURANT_PREPARATION"):
            answer += " There is not enough evidence to identify an actual cause of lateness."
    else:
        answer = f"Your order is {snapshot['status']}. {REASONS[reason]}"
    if snapshot["eta_minutes"] is not None:
        answer += f" Estimated remaining time: {snapshot['eta_minutes']} minutes (approximate)."
    else:
        answer += " No reliable ETA is available right now."
    return {"answer": answer, "order_id": request.order_id, "status": snapshot["status"],
            "delay_reason": reason, "eta_seconds": snapshot["eta_seconds"],
            "tool_calls": calls, "routing": routing}
