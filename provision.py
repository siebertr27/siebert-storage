#!/usr/bin/env python3
"""Storage selling webhook receiver.

Stripe payment -> creates the customer's dataset, user and quota on TrueNAS,
then emails the customer their credentials through Microsoft 365.
Subscription cancellation -> disables the customer's account.
Failed payment -> Stripe retries on its own; the account is NOT locked until
the subscription is actually deleted.

All settings come from /opt/siebert-storage/.env (loaded automatically, The plan keys are
simple names (100gb, 500gb); their Stripe price ids are in the same file.)
Both systemd runs and manual runs read it.
"""

import json
import os
import secrets
import smtplib
import string
import sys
import time
from email.mime.text import MIMEText

import requests
import stripe
from flask import Flask, abort, jsonify, request


def _load_env(path="/opt/siebert-storage/.env"):
    """Load settings from the .env file so manual runs (provision.py
    --provision ...) see the same values systemd injects for the service.
    Existing environment variables win."""
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_env()

TRUENAS = os.environ["TRUENAS_HOST"].rstrip("/")  # e.g. http://192.168.10.50
TNAPI = os.environ["TRUENAS_API_KEY"]
DATASET_ROOT = os.environ.get("DATASET_ROOT", "tank/customers")
# {"100gb": {"price_id": "...", "name": "100 GB", "quota_gb": 100}, ...}
PLANS = json.loads(os.environ["PLANS_JSON"])

# Microsoft 365 SMTP (smtp.office365.com, port 587). Leave SMTP_USER blank to
# skip sending mail: credentials are still written to /opt/credentials.log.
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.office365.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER)
ALERT_TO = os.environ.get("ALERT_TO", "")  # where overcommit alerts go
# Sanity cap: total customer quota promised may not pass this fraction of
# the hosting pool, so the pool can never be sold out on paper.
MAX_COMMIT_FRACTION = float(os.environ.get("MAX_COMMIT_FRACTION", "0.8"))
# Backups are a paid add-on. A plan key ending in "-backup" (e.g. "500gb-backup")
# provisions the base plan AND the nightly offsite copy to Backblaze B2.
# The base plan alone gets local snapshots only, never the B2 copy.
B2_KEY_ID = os.environ.get("B2_KEY_ID", "")
B2_APP_KEY = os.environ.get("B2_APP_KEY", "")
B2_BUCKET = os.environ.get("B2_BUCKET", "")
BACKUP_SUFFIX = "-backup"

app = Flask(__name__)


class Overcommit(RuntimeError):
    """Payment accepted but the pool cannot cover the plan."""


def tn(method, path, payload=None):
    """One call against TrueNAS's REST API with the API key."""
    r = requests.request(
        method,
        f"{TRUENAS}/api/current{path}",
        headers={"Authorization": f"Bearer {TNAPI}"},
        json=payload,
        timeout=30,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"TrueNAS {method} {path} -> {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else None


def slug_for(email):
    """Stable, lowercase username from the buyer's email, plus a random tail."""
    base = "".join(c for c in email.split("@")[0].lower() if c.isalnum())[:20] or "cust"
    tail = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    return f"{base}-{tail}"


def make_password():
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(16))


def send_welcome(email, slug, pw, plan_name, backup=False):
    """Email the credentials. Returns True when sent, False when skipped/failed."""
    if not (SMTP_USER and SMTP_PASSWORD):
        return False
    body = (
        f"Welcome to Siebert Storage.\n\n"
        f"Your plan: {plan_name}\n"
        f"Username: {slug}\n"
        f"Password: {pw}\n\n"
        "Connect from Windows, macOS or any phone: the folder shows up like a\n"
        "regular network drive. Questions: richard.siebert@siebertrservices.com\n"
    )
    if backup:
        body += "\nOffsite backup: included. A copy of your data is kept offsite\nevery night.\n"
    msg = MIMEText(body)
    msg["Subject"] = "Your Siebert Storage account is ready"
    msg["From"] = SMTP_FROM
    msg["To"] = email
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)
        return True
    except Exception:
        return False


def pool_capacity_check(quota_bytes):
    """True when the pool can honestly take this much more promised quota.

    Two rules: the pool's free space must cover the new quota right now, and
    the total quota promised to all customers plus the new one must stay under
    MAX_COMMIT_FRACTION of the pool's size.
    """
    pool_name = DATASET_ROOT.split("/")[0]
    pool = next((p for p in tn("get", "/pool") if p.get("name") == pool_name), None)
    if pool is None:
        raise RuntimeError(f"pool {pool_name} not found on TrueNAS")
    stats = pool.get("stats") or {}
    total = stats.get("total") or 0
    free = stats.get("available")
    if free is None:
        free = total - (stats.get("used") or 0)
    if free < quota_bytes:
        return False
    promised = quota_bytes
    root = f"{DATASET_ROOT}/"
    for ds in tn("get", "/pool/dataset"):
        if not ds.get("name", "").startswith(root):
            continue
        q = ds.get("quota")
        q = q.get("parsed", 0) if isinstance(q, dict) else (q or 0)
        promised += q
    return total > 0 and promised <= total * MAX_COMMIT_FRACTION


def overcommit_alert(email, plan_key):
    """Tell Richard a payment came in that the pool cannot honestly cover."""
    with open("/opt/overcommit.log", "a") as f:
        f.write(json.dumps({"at": int(time.time()), "email": email,
                            "plan": plan_key}) + "\n")
    if not (SMTP_USER and SMTP_PASSWORD and ALERT_TO):
        return
    body = (
        f"A storage payment arrived that the pool cannot cover within the "
        f"{MAX_COMMIT_FRACTION:.0%} sanity cap.\n\n"
        f"Customer: {email}\nPlan: {plan_key}\n\n"
        "Free space on the pool or free up promised quota, then run:\n"
        "  ./venv/bin/python provision.py --provision <email> <plan_key>\n"
        "or refund the customer in Stripe."
    )
    msg = MIMEText(body)
    msg["Subject"] = "Siebert Storage: cannot provision, pool over the cap"
    msg["From"] = SMTP_FROM
    msg["To"] = ALERT_TO
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)
    except Exception:
        pass


def ensure_b2_credentials():
    """One B2 credential entry in TrueNAS, shared by every paying backup customer."""
    ok_creds = tn("get", "/cloudsync/credentials")
    for c in (ok_creds or []):
        if c.get("name") == "backblaze-b2":
            return c["id"]
    body = tn("post", "/cloudsync/credentials", {
        "name": "backblaze-b2",
        "provider": "B2",
        "attributes": {"account_id": B2_KEY_ID, "application_key": B2_APP_KEY},
    })
    # TODO verify keys at https://<truenas>/api/docs (Cloud Sync) for your SCALE version.
    return body["id"]


def enable_backup(slug):
    """Nightly B2 copy of one paying customer's dataset."""
    if not (B2_KEY_ID and B2_APP_KEY and B2_BUCKET):
        raise RuntimeError("backup purchased but B2_KEY_ID/B2_APP_KEY/B2_BUCKET missing in .env")
    cred_id = ensure_b2_credentials()
    name = f"b2-{slug}"
    for t in (tn("get", "/cloudsync") or []):
        if t.get("name") == name:
            return name  # already there
    tn("post", "/cloudsync", {
        "name": name,
        "description": f"Paid offsite backup for {slug}",
        "credentials": cred_id,
        "direction": "PUSH",
        "transfer_mode": "SYNC",
        "filename": f"/mnt/{DATASET_ROOT}/{slug}",
        "folder": f"{B2_BUCKET}/{slug}",
        "args": "",
        "snapshot": False,
        "schedule": {"minute": "45", "hour": "1", "dom": "*", "month": "*", "dow": "*"},
        "enabled": True,
    })
    return name


def disable_backup(slug):
    """Cancellation of a backup subscription: the offsite copy stops."""
    name = f"b2-{slug}"
    for t in (tn("get", "/cloudsync") or []):
        if t.get("name") == name:
            tn("delete", f"/cloudsync/id/{t['id']}")
            return True
    return False


def provision(email, plan_key):
    wants_backup = plan_key.endswith(BACKUP_SUFFIX)
    base_key = plan_key[: -len(BACKUP_SUFFIX)] if wants_backup else plan_key
    if base_key not in PLANS:
        raise KeyError(f"unknown plan {plan_key!r} (base {base_key!r} not in PLANS_JSON)")
    plan = PLANS[base_key]
    slug = slug_for(email)
    ds = f"{DATASET_ROOT}/{slug}"

    # Sanity check first: never sell space the pool does not have.
    if not pool_capacity_check(plan["quota_gb"] * 1024 ** 3):
        overcommit_alert(email, plan_key)
        raise Overcommit(plan_key)

    # 1. The customer's own dataset (TODO: verify payload keys against your
    #    SCALE version at https://<truenas>/api/docs before first live run).
    tn("post", "/pool/dataset", {
        "name": ds,
        "type": "FILESYSTEM",
        "dataset_properties": {"casesensitivity": "SENSITIVE"},
    })

    # 2. Quota on that dataset, so one customer can never eat the pool.
    tn("post", "/pool/dataset/set_quota", {
        "name": ds,
        "quota": plan["quota_gb"] * 1024 ** 3,
        "quota_type": "DATASET",
    })

    # 3. The customer's user. No shell, SMB access to their own folder only.
    pw = make_password()
    tn("post", "/user", {
        "username": slug,
        "full_name": email,
        "password": pw,
        "smb": True,
        "shell": "/usr/bin/nologin",
        "home": f"/mnt/{ds}",
        "home_mode": "0700",
    })

    # Always keep a local 0600 record; the welcome email rides on top of it.
    with open("/opt/credentials.log", "a") as f:
        f.write(json.dumps({"email": email, "plan": plan["name"], "dataset": ds,
                            "username": slug, "password": pw}) + "\n")
    os.chmod("/opt/credentials.log", 0o600)

    backup_task = None
    if wants_backup:
        backup_task = enable_backup(slug)

    sent = send_welcome(email, slug, pw, plan["name"], backup=backup_task is not None)
    return {"username": slug, "plan": plan["name"],
            "backup": backup_task, "welcome_sent": sent}


def disable(slug):
    for u in tn("get", "/user"):
        if u.get("username") == slug:
            tn("put", f"/user/id/{u['id']}", {"enabled": False})
            return True
    return False


@app.get("/healthz")
def healthz():
    return jsonify(ok=True)


HANDLED = ("checkout.session.completed",
           "customer.subscription.deleted",
           "invoice.payment_failed")


@app.post("/stripe/webhook")
def webhook():
    try:
        event = stripe.Webhook.construct_event(
            request.data,
            request.headers.get("stripe-signature", ""),
            os.environ["STRIPE_WEBHOOK_SECRET"],
        )
    except Exception:
        abort(400)

    # stripe-python v17+ returns typed objects whose items have no .get();
    # convert to plain dicts so the branches below read like a normal event.
    event = event.to_dict() if hasattr(event, "to_dict") else event

    kind = event["type"]

    # Everything we do not act on (account.updated and the rest of Stripe's
    # catalog) gets an immediate 200 so Stripe never retries it.
    if kind not in HANDLED:
        return jsonify(ok=True)

    try:
        meta = event["data"]["object"].get("metadata") or {}
        if kind == "checkout.session.completed":
            email = (event["data"]["object"].get("customer_details") or {}).get("email") \
                or event["data"]["object"].get("customer_email")
            if email and meta.get("plan") in PLANS:
                try:
                    provision(email, meta["plan"])
                except Overcommit:
                    # Already alerted. Answer 200 so Stripe does not
                    # retry-storm; provisioning happens manually once space
                    # exists.
                    pass

        elif kind == "customer.subscription.deleted":
            # Only a true cancellation locks the customer out.
            if meta.get("username"):
                disable(meta["username"])
                if (meta.get("plan") or "").endswith(BACKUP_SUFFIX):
                    disable_backup(meta["username"])

        elif kind == "invoice.payment_failed":
            # Stripe retries on its own schedule. Nothing is locked here; a
            # failed payment only gets logged so you can keep an eye on it.
            with open("/opt/payment-failures.log", "a") as f:
                f.write(json.dumps({"at": event["created"],
                                    "customer": event["data"]["object"].get("customer_email")
                                    or event["data"]["object"].get("customer")}) + "\n")
    except Exception:
        # An unexpected error must never answer 500: Stripe would retry it
        # forever. Log the full traceback for a manual rerun instead.
        app.logger.exception("webhook handler error for %s %s", kind, event.get("id"))

    return jsonify(ok=True)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--provision":
        print(provision(sys.argv[2], sys.argv[3]))
    else:
        app.run(host="0.0.0.0", port=8000)
