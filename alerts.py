"""Email alert sending via SMTP."""
import smtplib
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from config import SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, ALERT_EMAIL

logger = logging.getLogger(__name__)


def send_email(subject: str, body_html: str) -> bool:
    if not SMTP_USER or not SMTP_PASS:
        logger.warning("Email not configured — skipping send. Add SMTP_USER/SMTP_PASS to .env")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = ALERT_EMAIL
        msg.attach(MIMEText(body_html, "html"))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, ALERT_EMAIL, msg.as_string())
        logger.info(f"Email sent: {subject}")
        return True
    except Exception as e:
        logger.error(f"Email failed: {e}")
        return False


def _stock_link(symbol: str) -> str:
    return f'<a href="http://localhost:8001/position/{symbol}" style="color:#00ff88">{symbol}</a>'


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
        <a href="http://localhost:8001/position/{symbol}"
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
        <a href="http://localhost:8001/position/{symbol}"
           style="background:#00ff88;color:#000;padding:8px 16px;text-decoration:none;border-radius:4px;font-weight:bold">
          View Entry Plan →
        </a>
      </p>
      <p style="color:#666;font-size:12px">VAX DCA Screener — this stock has passed all criteria and is ready.</p>
    </div>
    """
    return send_email(subject, body)


def send_exit_alert(symbol: str, name: str, pct_label: str,
                    target_price: float, current_price: float, avg_price: float) -> bool:
    subject = f"📈 VAX EXIT TARGET: {symbol} hit {pct_label} above average"
    body = f"""
    <div style="font-family:sans-serif;background:#1a1a1a;color:#eee;padding:20px;border-radius:8px">
      <h2 style="color:#00aaff">📈 Exit Target Reached — {symbol}</h2>
      <p>{name}</p>
      <table style="width:100%;border-collapse:collapse">
        <tr><td style="padding:6px;color:#aaa">Target Level</td>
            <td style="padding:6px;color:#00aaff;font-weight:bold">{pct_label}</td></tr>
        <tr><td style="padding:6px;color:#aaa">Target Price</td>
            <td style="padding:6px">${target_price:.2f}</td></tr>
        <tr><td style="padding:6px;color:#aaa">Current Price</td>
            <td style="padding:6px">${current_price:.2f}</td></tr>
        <tr><td style="padding:6px;color:#aaa">Average Entry Price</td>
            <td style="padding:6px">${avg_price:.4f}</td></tr>
      </table>
      <p style="margin-top:16px">
        <a href="http://localhost:8001/position/{symbol}"
           style="background:#00aaff;color:#000;padding:8px 16px;text-decoration:none;border-radius:4px">
          View Position →
        </a>
      </p>
    </div>
    """
    return send_email(subject, body)
