"""
Payment blueprint — M-Pesa Send Money (manual verification).

Routes:
  GET/POST /payment/mpesa/<booking_id>        — show payment instructions + submit txn code
  GET      /payment/mpesa/status/<booking_id> — payment status page
  POST     /payment/mpesa/verify/<booking_id> — admin verifies transaction (mark paid/failed)
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from bson import ObjectId
from flask import Blueprint, request, jsonify, render_template, redirect, url_for, flash, abort
from flask_login import login_required, current_user

from app.database import get_db
from app.forms import MpesaPaymentForm

logger = logging.getLogger(__name__)
payment_bp = Blueprint("payment", __name__, url_prefix="/payment")

RECIPIENT_PHONE = "0725136053"  # Your personal M-Pesa number


# ─────────────────────────────────────────────────────────────────────────────
# Customer: Payment Page
# ─────────────────────────────────────────────────────────────────────────────

@payment_bp.route("/mpesa/<booking_id>", methods=["GET", "POST"])
@login_required
def mpesa_pay(booking_id: str):
    db = get_db()
    try:
        booking = db.bookings.find_one({"_id": ObjectId(booking_id)})
    except Exception:
        booking = None

    if not booking or booking["user_id"] != current_user.id:
        abort(404)

    if booking.get("payment_status") == "paid":
        flash("This booking has already been paid for.", "info")
        return redirect(url_for("user.booking_detail", booking_id=booking_id))

    if booking["status"] not in ("approved",):
        flash("Payment is only available for approved bookings.", "warning")
        return redirect(url_for("user.booking_detail", booking_id=booking_id))

    vehicle = db.vehicles.find_one({"_id": ObjectId(booking["vehicle_id"])})
    form = MpesaPaymentForm()

    # Pre-fill phone from user profile
    if request.method == "GET" and current_user.phone:
        ph = current_user.phone.strip().replace(" ", "").replace("-", "")
        if ph.startswith("+254"):
            ph = "0" + ph[4:]
        elif ph.startswith("254") and not ph.startswith("0"):
            ph = "0" + ph[3:]
        form.phone.data = ph

    if form.validate_on_submit():
        txn_code = form.transaction_code.data.strip().upper()
        phone    = form.phone.data.strip()

        # Check this transaction code hasn't been used before
        existing = db.bookings.find_one({"mpesa_transaction_code": txn_code})
        if existing and str(existing["_id"]) != booking_id:
            flash("This transaction code has already been used for another booking.", "danger")
        else:
            db.bookings.update_one(
                {"_id": ObjectId(booking_id)},
                {"$set": {
                    "payment_status": "pending_payment",
                    "mpesa_transaction_code": txn_code,
                    "mpesa_phone": phone,
                    "updated_at": datetime.now(timezone.utc),
                }}
            )
            # Notify admin
            _notify_admin_new_payment(db, booking, txn_code, phone)

            flash("Payment submitted! Our team will verify and confirm shortly.", "success")
            return redirect(url_for("payment.mpesa_status_page", booking_id=booking_id))

    return render_template(
        "payment/mpesa.html",
        booking=booking,
        vehicle=vehicle,
        form=form,
        recipient_phone=RECIPIENT_PHONE,
        title="Pay with M-Pesa",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Customer: Status Page
# ─────────────────────────────────────────────────────────────────────────────

@payment_bp.route("/mpesa/status/<booking_id>")
@login_required
def mpesa_status_page(booking_id: str):
    db = get_db()
    try:
        booking = db.bookings.find_one({"_id": ObjectId(booking_id)})
    except Exception:
        booking = None

    if not booking or booking["user_id"] != current_user.id:
        abort(404)

    vehicle = db.vehicles.find_one({"_id": ObjectId(booking["vehicle_id"])})
    return render_template(
        "payment/status.html",
        booking=booking,
        vehicle=vehicle,
        title="Payment Status",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Admin: Verify Payment
# ─────────────────────────────────────────────────────────────────────────────

@payment_bp.route("/mpesa/verify/<booking_id>", methods=["POST"])
@login_required
def verify_payment(booking_id: str):
    """Admin manually confirms or rejects a submitted payment."""
    if not current_user.is_admin():
        abort(403)

    db = get_db()
    try:
        booking = db.bookings.find_one({"_id": ObjectId(booking_id)})
    except Exception:
        booking = None

    if not booking:
        abort(404)

    action = request.form.get("action")  # "confirm" or "reject"

    if action == "confirm":
        _mark_paid(db, booking_id, booking.get("mpesa_transaction_code", ""))
        flash("Payment confirmed successfully. Booking marked as paid.", "success")
    elif action == "reject":
        db.bookings.update_one(
            {"_id": ObjectId(booking_id)},
            {"$set": {
                "payment_status": "failed",
                "updated_at": datetime.now(timezone.utc),
            }}
        )
        # Notify customer
        now = datetime.now(timezone.utc)
        db.notifications.insert_one({
            "user_id": booking["user_id"],
            "message": "❌ Your payment could not be verified. Please retry or contact support.",
            "link": url_for("payment.mpesa_pay", booking_id=booking_id),
            "read": False,
            "created_at": now,
        })
        flash("Payment rejected. Customer has been notified.", "warning")
    else:
        flash("Invalid action.", "danger")

    return redirect(url_for("admin.booking_detail", booking_id=booking_id))


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _mark_paid(db, booking_id: str, txn_code: str):
    now = datetime.now(timezone.utc)
    db.bookings.update_one(
        {"_id": ObjectId(booking_id)},
        {"$set": {
            "payment_status": "paid",
            "mpesa_transaction_id": txn_code,
            "paid_at": now,
            "updated_at": now,
        }}
    )
    booking = db.bookings.find_one({"_id": ObjectId(booking_id)})
    if booking:
        vehicle = db.vehicles.find_one({"_id": ObjectId(booking["vehicle_id"])})
        db.notifications.insert_one({
            "user_id": booking["user_id"],
            "message": f"✅ Payment confirmed for {vehicle['name'] if vehicle else 'your booking'}. Amount: KES {booking['total_amount']:,.0f}",
            "link": url_for("user.booking_detail", booking_id=booking_id),
            "read": False,
            "created_at": now,
        })
    logger.info("Booking %s marked as paid. TxnCode: %s", booking_id, txn_code)


def _notify_admin_new_payment(db, booking, txn_code: str, phone: str):
    """Create a notification for all admins when a payment is submitted."""
    now = datetime.now(timezone.utc)
    admins = db.users.find({"role": "admin"})
    for admin in admins:
        db.notifications.insert_one({
            "user_id": str(admin["_id"]),
            "message": f"💰 New payment submitted for booking. Txn: {txn_code} from {phone}. Please verify.",
            "link": url_for("admin.booking_detail", booking_id=str(booking["_id"])),
            "read": False,
            "created_at": now,
        })
