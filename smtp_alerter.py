"""
alerts/smtp_alerter.py — Shared plain-text SMTP alerter
========================================================
All five monitors reuse this single alerter.  Each monitor passes its
own _build_body() output; the transport logic lives here exactly once.

Design decisions:
  - One email per run, never per metric — avoids alert storms on a
    heavily loaded box with 20 failing checks.
  - Plain text only — internal SMTP relays don't need HTML, and plain
    text is readable in any mail client, terminal mailer, or ticketing
    system that ingests email.
  - Non-fatal — a dead relay never aborts a monitoring run.  The disk
    or CPU check result is what matters; the email is best-effort.
  - Timeout=10s — enough for a healthy relay, short enough not to
    block a cron job for minutes if the relay is down.
"""

import logging
import smtplib
import socket
from email.message import EmailMessage
from typing import List


class SmtpAlerter:

    def __init__(
        self,
        smtp_host: str,
        smtp_port: int,
        mail_from: str,
        mail_to: List[str],
        timeout: int = 10,
    ):
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.mail_from = mail_from
        self.mail_to   = mail_to
        self.timeout   = timeout

    def send(self, subject: str, body: str) -> bool:
        """
        Send a plain-text email.
        Returns True on success, False on any error (never raises).
        """
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"]    = self.mail_from
        msg["To"]      = ", ".join(self.mail_to)
        msg.set_content(body)

        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port,
                              timeout=self.timeout) as smtp:
                smtp.ehlo()
                smtp.sendmail(self.mail_from, self.mail_to, msg.as_string())
            logging.info("Alert email sent → %s", ", ".join(self.mail_to))
            return True
        except smtplib.SMTPRecipientsRefused as e:
            logging.warning("Email: recipients refused — %s", e)
        except smtplib.SMTPException as e:
            logging.warning("Email: SMTP error — %s", e)
        except (socket.timeout, OSError) as e:
            logging.warning("Email: cannot reach %s:%d — %s",
                            self.smtp_host, self.smtp_port, e)
        return False
