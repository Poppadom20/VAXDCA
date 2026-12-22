"""Email alert sending via SMTP."""
import os
import smtplib
import logging
import requests
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from config import SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, ALERT_EMAIL

logger = logging.getLogger(__name__)


def app_url() -> str:
    """Public address of the app, for links in emails."""
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
    return os.getenv("APP_URL") or (f"https://{domain}" if domain else "http://localhost:8001")


def email_method():
    """'resend' (works on Railway), 'smtp', or None if nothing is set up."""
    if os.getenv("RESEND_API_KEY", "").strip():
        return "resend"
    if SMTP_USER and SMTP_PASS:
        return "smtp"
    return None


def deliver(subject: str, body_html: str):
    """Send an email. Returns (sent, error message)."""
    method = email_method()
    if method is None:
        return False, "Email isn't set up. Add RESEND_API_KEY in Railway's variables."
    try:
        if method == "resend":
            # Sent over HTTPS: Railway blocks ordinary email (SMTP) on its smaller plans
            r = requests.post(
                "https://api.resend.com/emails", timeout=20,
                headers={"Authorization": f"Bearer {os.getenv('RESEND_API_KEY', '').strip()}"},
                json={"from": os.getenv("EMAIL_FROM", "VAX DCA <onboarding@resend.dev>"),
                      "to": [ALERT_EMAIL], "subject": subject, "html": body_html})
            if r.status_code >= 300:
                return False, f"Resend refused it ({r.status_code}): {r.text[:200]}"
        else:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = SMTP_USER
            msg["To"] = ALERT_EMAIL
            msg.attach(MIMEText(body_html, "html"))
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.sendmail(SMTP_USER, ALERT_EMAIL, msg.as_string())
        logger.info(f"Email sent: {subject}")
        return True, ""
    except Exception as e:
        logger.error(f"Email failed: {e}")
        return False, str(e)[:200]


def send_email(subject: str, body_html: str) -> bool:
    return deliver(subject, body_html)[0]


def _stock_link(symbol: str) -> str:
    return f'<a href="{app_url()}/position/{symbol}" style="color:#00ff88">{symbol}</a>'


def send_approaching_alert(symbol: str, name: str, drop_pct: float,
                           ready_threshold_pct: float, mrh_price: float,
                           current_price: float) -> bool:
    subject = f"⚠️ VAX APPROACHING: {symbol} at {drop_pct*100:.1f}% drop"
    body = f"""
    <div style="font-family:sans-serif;background:#1a1a1a;color:#eee;padding:20px;border-radius:8px">
      <h2 style="color:#f0a500">⚠️ Approaching Ready — {symbol}</h2>
      <p>{name}</p>
      <table style="width:100%;border-collapse:collapse">
        <tr><td style="padding:6px;color:#aaa">Current Drop from MRH</td>
            <td style="padding:6px;color:#f0a500;font-weight:bold">{drop_pct*100:.1f}%</td></tr>
        <tr><td style="padding:6px;color:#aaa">Ready Threshold</td>
            <td style="padding:6px">{ready_threshold_pct*100:.1f}%</td></tr>
        <tr><td style="padding:6px;color:#aaa">Most Recent High</td>
            <td style="padding:6px">${mrh_price:.2f}</td></tr>
        <tr><td style="padding:6px;color:#aaa">Current Price</td>
            <td style="padding:6px">${current_price:.2f}</td></tr>
      </table>
      <p style="margin-top:16px">
        <a href="{app_url()}/position/{symbol}"
           style="background:#f0a500;color:#000;padding:8px 16px;text-decoration:none;border-radius:4px">
          View Calculator →
        </a>
      </p>
      <p style="color:#666;font-size:12px">VAX DCA Screener — pre-place your limit orders now.</p>
    </div>
    """
    return send_email(subject, body)


def send_ready_alert(symbol: str, name: str, drop_pct: float,
                     ready_threshold_pct: float, mrh_price: float,
                     current_price: float, calculator_pct: int) -> bool:
    subject = f"🟢 VAX READY: {symbol} — {calculator_pct}% calculator triggered"
    body = f"""
    <div style="font-family:sans-serif;background:#1a1a1a;color:#eee;padding:20px;border-radius:8px">
      <h2 style="color:#00ff88">🟢 READY TO INVEST — {symbol}</h2>
      <p>{name}</p>
      <table style="width:100%;border-collapse:collapse">
        <tr><td style="padding:6px;color:#aaa">Current Drop from MRH</td>
            <td style="padding:6px;color:#00ff88;font-weight:bold">{drop_pct*100:.1f}%</td></tr>
        <tr><td style="padding:6px;color:#aaa">Ready Threshold (hit!)</td>
            <td style="padding:6px">{ready_threshold_pct*100:.1f}%</td></tr>
        <tr><td style="padding:6px;color:#aaa">Calculator Type</td>
            <td style="padding:6px">{calculator_pct}%</td></tr>
        <tr><td style="padding:6px;color:#aaa">Most Recent High</td>
            <td style="padding:6px">${mrh_price:.2f}</td></tr>
        <tr><td style="padding:6px;color:#aaa">Current Price</td>
            <td style="padding:6px">${current_price:.2f}</td></tr>
      </table>
      <p style="margin-top:16px">
        <a href="{app_url()}/position/{symbol}"
           style="background:#00ff88;color:#000;padding:8px 16px;text-decoration:none;border-radius:4px;font-weight:bold">
          View Entry Plan →
        </a>
      </p>
      <p style="color:#666;font-size:12px">VAX DCA Screener — this stock has passed all criteria and is ready.</p>
    </div>
    """
    return send_email(subject, body)


def send_stop_alert(symbol: str, name: str, stop: float, old_stop,
                    current_price: float, avg_price: float) -> bool:
    action = f"Raise your stop from ${old_stop:,.2f} to" if old_stop else "Set a stop at"
    subject = f"🛡️ VAX STOP: {symbol} — {'raise' if old_stop else 'set'} to ${stop:,.2f}"
    body = f"""
    <div style="font-family:sans-serif;background:#1a1a1a;color:#fff;padding:24px;border-radius:8px">
      <h2 style="color:#00aaff">{action} ${stop:,.2f}</h2>
      <p>{symbol} {name} has closed far enough above your average since your last buy.</p>
      <p>Average ${avg_price:,.2f} · Now ${current_price:,.2f} ({(current_price / avg_price - 1) * 100:+.1f}%)</p>
      <p>If another stock is ready and you need the slot or cash, you can sell instead.</p>
      <a href="{app_url()}/position/{symbol}"
         style="background:#00aaff;color:#000;padding:8px 16px;text-decoration:none;border-radius:4px">View Position →</a>
    </div>
    """
    return send_email(subject, body)


def send_order_alert(symbol: str, kind: str, shares: float, level: float, current_price: float) -> bool:
    if kind == "buy":
        subject = f"🔵 VAX BUY ORDER: {symbol} reached ${level:,.2f}"
        heading = f"Your buy limit at ${level:,.2f} has been reached"
        todo = "Check it filled in Trading 212, then upload the screenshot."
    else:
        subject = f"🔴 VAX STOP HIT: {symbol} reached ${level:,.2f}"
        heading = f"Your stop at ${level:,.2f} has been reached"
        todo = "Check it sold in Trading 212, then record the sale."
    body = f"""
    <div style="font-family:sans-serif;background:#1a1a1a;color:#fff;padding:24px;border-radius:8px">
      <h2 style="color:#00aaff">{heading}</h2>
      <p>{symbol} · {shares:,.4f} shares · price now ${current_price:,.2f}</p>
      <p>{todo}</p>
      <a href="{app_url()}/import"
         style="background:#00aaff;color:#000;padding:8px 16px;text-decoration:none;border-radius:4px">Record it →</a>
    </div>
    """
    return send_email(subject, body)
