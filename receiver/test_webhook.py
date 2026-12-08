#!/usr/bin/env python3
"""Fire a fully signed FAKE webhook event at the receiver, no money involved.

Uses the STRIPE_WEBHOOK_SECRET already saved in /opt/siebert-storage/.env to
build a signature Stripe itself would accept, then POSTs the event through the
public tunnel URL so the whole chain (tunnel -> signature check -> handler) is
exercised. The handler cannot tell it apart from a real event, so it will
actually provision the address you give it: use your own email, and delete the
test user + dataset in TrueNAS afterward.

Usage:
  ./venv/bin/python test_webhook.py you@example.com            # signup path
  ./venv/bin/python test_webhook.py --delete <username>        # lockout path
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import stripe
except ImportError:
    stripe = None

ENV_PATH = "/opt/siebert-storage/.env"
# Test through the public chain, not localhost, so the tunnel is in the test too.
URL = "https://webhook.siebertrservices.com/stripe/webhook"
LOCAL = "http://127.0.0.1:8080/stripe/webhook"


def load_env(path=ENV_PATH):
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def sign(payload, secret):
    ts = int(time.time())
    signed = f"{ts}.{payload}"
    expected = stripe.WebhookSignature._compute_signature(signed, secret)
    return f"t={ts},v1={expected}"


def post(event, secret):
    payload = json.dumps(event)
    header = sign(payload, secret)
    req = urllib.request.Request(
        URL,
        data=payload.encode(),
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": header,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode()
            print(f"HTTP {r.status} {body}")
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} {e.read().decode()[:300]}")
        sys.exit(1)


def base_event(kind, obj):
    return {
        "id": f"evt_test_{int(time.time())}",
        "object": "event",
        "api_version": "2024-06-20",
        "created": int(time.time()),
        "livemode": False,
        "pending_webhooks": 1,
        "request": {"id": None, "idempotency_key": None},
        "type": kind,
        "data": {"object": obj},
    }


def main():
    env = load_env()
    secret = env.get("STRIPE_WEBHOOK_SECRET", "")
    if not secret:
        sys.exit("no STRIPE_WEBHOOK_SECRET in .env")
    if stripe is None:
        sys.exit("run with the receiver venv: ./venv/bin/python test_webhook.py")

    args = sys.argv[1:]
    global URL
    if "--local" in args:
        # Some containers cannot resolve/reach their own public hostname from
        # inside (DNS hairpin). --local hits the receiver directly instead;
        # the public chain is verified separately from outside.
        args.remove("--local")
        URL = LOCAL
    if args and args[0] == "--delete":
        if len(args) < 2:
            sys.exit("usage: test_webhook.py --delete <username>")
        username = args[1]
        plan = env.get("TEST_PLAN", "100gb")
        obj = {
            "id": "sub_test_delete",
            "object": "subscription",
            "metadata": {"service": "siebert-storage",
                         "plan": plan,
                         "username": username},
        }
        print(f"Sending fake customer.subscription.deleted for '{username}' ...")
        post(base_event("customer.subscription.deleted", obj), secret)
        return

    email = args[0] if args else "you@example.com"
    plan = args[1] if len(args) > 1 else "100gb"
    obj = {
        "id": "cs_test_fake",
        "object": "checkout.session",
        "customer_email": email,
        "customer_details": {"email": email},
        "metadata": {"service": "siebert-storage", "plan": plan,
                     "backup": "false"},
    }
    print(f"Sending fake checkout.session.completed for {email} plan={plan} ...")
    post(base_event("checkout.session.completed", obj), secret)
    print("If that returned HTTP 200, the full chain works: tunnel, "
          "signature check, and the real provisioning handler. Delete the "
          "test user and dataset in TrueNAS when you are done.")


if __name__ == "__main__":
    main()
