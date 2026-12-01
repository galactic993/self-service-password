"""Drive the PHP CLI with fixture schedules, durable SQLite, and a local SMTP relay."""

import json
import os
import shutil
import sqlite3
import socketserver
import subprocess
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from threading import Event, Thread
import unittest
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
PHP = shutil.which("php")
SUBJECT = "休眠予定のお知らせ"
SERVICE = "受入テストサービス"
CONTINUATION = "https://example.test/continue"
CONTACT = "helpdesk@example.test"
RECIPIENT = "learner@example.test"

CONFIG = """<?php
$notify_dormancy_enabled = getenv('DORMANCY_ENABLED') === '1';
$notify_dormancy_source = static function () {
    if (getenv('DORMANCY_SOURCE_FAILS') === '1') {
        throw new RuntimeException('Fixture source initialization failed');
    }
    require_once getenv('DORMANCY_FIXTURE_CLASS');
    return new DormancyFixtureSource(getenv('DORMANCY_FIXTURE'), getenv('DORMANCY_TIMEZONE'));
};
$notify_dormancy_db_path = getenv('DORMANCY_DB');
$notify_dormancy_service = '受入テストサービス';
$notify_dormancy_continue = 'https://example.test/continue';
$notify_dormancy_contact = 'helpdesk@example.test';
$mail_protocol = 'smtp';
$mail_smtp_host = '127.0.0.1';
$mail_smtp_port = (int) getenv('DORMANCY_PORT');
$mail_smtp_secure = '';
$mail_smtp_autotls = false;
$mail_smtp_timeout = 1;
$mail_contenttype = getenv('DORMANCY_CONTENT_TYPE');
if ($debugFormat = getenv('DORMANCY_SMTP_DEBUG_FORMAT')) {
    $mail_smtp_debug = 2;
    $mail_debug_format = $debugFormat;
}
if ($invalidMailField = getenv('DORMANCY_INVALID_MAIL_FIELD')) {
    $$invalidMailField = null;
}
"""


class RelayHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 relay.example.test ESMTP\r\n")
        recipient = None
        while command := self.rfile.readline():
            operation = command.split(b" ", 1)[0].strip().upper()
            if operation in (b"EHLO", b"HELO", b"MAIL", b"RSET"):
                self.wfile.write(b"250 OK\r\n")
            elif operation == b"RCPT":
                recipient = command.decode().strip()
                if self.server.mode == "reject_recipient":
                    self.wfile.write(b"550 No mailbox for " + command.split(b":", 1)[1])
                else:
                    self.wfile.write(b"250 OK\r\n")
            elif operation == b"DATA":
                self.wfile.write(b"354 Send message\r\n")
                message = bytearray()
                while line := self.rfile.readline():
                    if line == b".\r\n":
                        break
                    message.extend(line)
                else:
                    return
                mode = self.server.mode
                if mode not in ("reject", "drop_unaccepted", "truncate_rejection"):
                    self.server.accepted.append((recipient, bytes(message)))
                self.server.awaiting_ack.set()
                if mode == "reject":
                    self.wfile.write(b"451-Temporary failure\r\n451 Try again later\r\n")
                elif mode == "truncate_rejection":
                    self.wfile.write(b"451")
                    return
                elif mode == "truncate_acceptance":
                    self.wfile.write(b"250")
                    return
                elif mode in ("drop_accepted", "drop_unaccepted"):
                    return
                elif mode == "hold":
                    self.server.release.wait(8)
                    return
                else:
                    self.wfile.write(b"250 2.0.0 Queued\r\n")
            elif operation == b"QUIT":
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"500 Unexpected test command\r\n")


class Relay(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), RelayHandler)
        self.mode = "accept"
        self.accepted = []
        self.awaiting_ack = Event()
        self.release = Event()


class DormancyAcceptance(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="ssp-dormancy-acceptance-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        for name in ("conf", "scripts"):
            (self.root / name).mkdir()
        self.command = self.root / "scripts" / "notify_dormancy.php"
        shutil.copyfile(ROOT / "scripts" / "notify_dormancy.php", self.command)
        shutil.copyfile(ROOT / "conf" / "config.inc.php", self.root / "conf" / "config.inc.php")
        (self.root / "conf" / "config.inc.local.php").write_text(CONFIG, encoding="utf-8")
        (self.root / "lib").symlink_to(ROOT / "lib", target_is_directory=True)
        (self.root / "vendor").symlink_to(ROOT / "vendor", target_is_directory=True)
        self.relay = Relay()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.addCleanup(self.relay.release.set)
        Thread(target=self.relay.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True).start()
        self.fixture = self.root / "schedules.json"
        self.db = self.root / "delivery.sqlite"
        self.lock = self.root / "delivery.sqlite.lock"
        self.timezone_name = "Asia/Tokyo"
        self.content_type = "text/plain"
        self.debug_format = ""
        self.invalid_mail_field = ""
        self.source_fails = False

    def schedule(self, days, account="account-1", schedule="plan-1", **edits):
        scheduled_date = (datetime.now(ZoneInfo(self.timezone_name)).date() + timedelta(days=days)).isoformat()
        return {
            "account_id": account, "schedule_id": schedule, "scheduled_date": scheduled_date,
            "targeted": True, "active": True, "recipient": RECIPIENT, **edits,
        }

    def schedules(self, *candidates, **overrides):
        self.fixture.write_text(json.dumps({"candidates": candidates, **overrides}), encoding="utf-8")

    def start_batch(self, *options, enabled=True):
        env = {
            **os.environ,
            "DORMANCY_ENABLED": "1" if enabled else "0",
            "DORMANCY_FIXTURE_CLASS": str(ROOT / "tests" / "fixtures" / "DormancyFixtureSource.php"),
            "DORMANCY_FIXTURE": str(self.fixture),
            "DORMANCY_DB": str(self.db),
            "DORMANCY_TIMEZONE": self.timezone_name,
            "DORMANCY_PORT": str(self.relay.server_address[1]),
            "DORMANCY_CONTENT_TYPE": self.content_type,
            "DORMANCY_SMTP_DEBUG_FORMAT": self.debug_format,
            "DORMANCY_INVALID_MAIL_FIELD": self.invalid_mail_field,
            "DORMANCY_SOURCE_FAILS": "1" if self.source_fails else "0",
        }
        return subprocess.Popen(
            [PHP, "-d", "date.timezone=UTC", "-d", "error_log=", str(self.command), *options],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def batch(self, *options, code=0, enabled=True):
        with self.start_batch(*options, enabled=enabled) as process:
            stdout, stderr = process.communicate(timeout=15)
            self.assertEqual(code, process.returncode, (stdout, stderr))
            self.assertNotIn(RECIPIENT, stdout + stderr)
            return [json.loads(line) for line in stdout.splitlines()]

    def summary(self, events, **expected):
        summary, = [item for item in events if item["event"] == "summary"]
        self.assertIn("time", summary)
        for field, count in expected.items():
            self.assertEqual(count, summary[field], events)

    def reasons(self, events):
        return Counter(event["reason"] for event in events if "reason" in event)

    def unresolved(self, events):
        entry, = [item for item in events if item["event"] == "unresolved"]
        self.assertEqual("unknown", entry["state"])
        return entry["attempt_id"]

    def test_given_defaults_when_run_or_help_then_no_delivery(self):
        self.assertIn("-n", subprocess.check_output([PHP, str(self.command), "-h"], text=True))
        self.schedules(self.schedule(14))
        self.assertEqual(Counter(disabled=1), self.reasons(self.batch(enabled=False)))
        self.assertEqual([], self.relay.accepted)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.lock.exists())

    def test_given_window_boundaries_when_batch_runs_then_only_14_and_1_are_eligible(self):
        self.schedules(self.schedule(15))
        self.summary(self.batch(), eligible=0, sent=0)
        self.schedules(self.schedule(14))
        self.summary(self.batch(), eligible=1, sent=1)
        self.schedules(self.schedule(13))
        self.summary(self.batch(), eligible=0, sent=0)
        self.schedules(
            self.schedule(1, "yesterday-window"),
            self.schedule(0, "day-of"),
            self.schedule(-1, "past-date"),
        )
        self.summary(self.batch(), listed=3, eligible=1, sent=1, skipped=2)
        self.assertEqual(2, len(self.relay.accepted))

    def test_given_source_date_differs_from_host_when_checked_then_source_date_applies(self):
        self.timezone_name = "Pacific/Pago_Pago" if datetime.now(timezone.utc).hour < 10 else "Pacific/Kiritimati"
        self.assertNotEqual(datetime.now(timezone.utc).date(), datetime.now(ZoneInfo(self.timezone_name)).date())
        self.schedules(self.schedule(14), self.schedule(15, "later"))
        self.summary(self.batch("-n"), listed=2, eligible=1, skipped=1)

    def test_given_first_run_reschedule_or_recovery_when_in_window_then_sends(self):
        self.schedules(self.schedule(8), self.schedule(30, "rescheduled"))
        self.summary(self.batch(), eligible=1, sent=1)
        self.schedules(self.schedule(4, "rescheduled"))
        self.summary(self.batch(), eligible=1, sent=1)
        self.fixture.unlink()
        failed = self.batch(code=1)
        self.summary(failed, source_errors=1, sent=0)
        self.assertEqual(1, self.reasons(failed)["candidate_list_unavailable"])
        self.schedules(self.schedule(3, "recovered"))
        self.summary(self.batch(), eligible=1, sent=1)
        self.assertEqual(3, len(self.relay.accepted))

    def test_given_same_plan_or_retarget_when_plan_id_changes_then_only_new_plan_sends(self):
        self.schedules(self.schedule(14))
        self.summary(self.batch(), sent=1)
        self.schedules(self.schedule(8))
        self.summary(self.batch(), sent=0)
        self.schedules(self.schedule(4, targeted=False))
        self.summary(self.batch(), sent=0)
        self.schedules(self.schedule(4, schedule="plan-2"))
        self.summary(self.batch(), sent=1)
        self.assertEqual(2, len(self.relay.accepted))

    def test_given_fresh_changes_when_sending_then_rechecks_identity_status_date_and_recipient(self):
        candidates = [self.schedule(7, name) for name in (
            "targeted", "active", "missing", "invalid", "bad-date", "no-date", "future", "changed", "new-recipient",
        )]
        self.schedules(*candidates, current=[
            self.schedule(7, "targeted", targeted=False),
            self.schedule(7, "active", active=False),
            self.schedule(7, "missing", recipient=None),
            self.schedule(7, "invalid", recipient="invalid"),
            self.schedule(7, "bad-date", scheduled_date="2026-02-29"),
            self.schedule(7, "no-date", scheduled_date=None),
            self.schedule(15, "future"),
            self.schedule(7, "changed", schedule="replacement"),
            self.schedule(7, "new-recipient", recipient="fresh@example.test"),
        ])
        events = self.batch()
        self.summary(events, listed=9, eligible=1, sent=1, skipped=8, source_errors=0)
        self.assertEqual(Counter(
            not_targeted=1, inactive=1, missing_recipient=1, invalid_recipient=1,
            invalid_scheduled_date=1, missing_scheduled_date=1, outside_window=1, schedule_changed=1,
        ), self.reasons(events))
        (recipient, _), = self.relay.accepted
        self.assertIn("<fresh@example.test>", recipient)

    def test_given_lookup_failure_when_sending_then_exits_error_distinct_from_missing_data(self):
        self.schedules(self.schedule(8), current=None)
        events = self.batch(code=1)
        self.summary(events, sent=0, source_errors=1, skipped=0)
        self.assertEqual(Counter(current_lookup_unavailable=1), self.reasons(events))
        self.assertEqual([], self.relay.accepted)

    def test_given_dry_run_when_eligible_then_reads_ledger_without_sending_or_creating_records(self):
        self.schedules(self.schedule(12))
        self.summary(self.batch("-n", enabled=False), dry_run=True, eligible=1, sent=0)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.lock.exists())
        self.assertEqual([], self.relay.accepted)
        self.batch()
        before = self.db.read_bytes(), self.db.stat().st_mtime_ns, self.lock.stat().st_mtime_ns
        self.schedules(self.schedule(11), self.schedule(5, "account-2"))
        self.summary(self.batch("-n"), eligible=1, sent=0, skipped=1)
        self.assertEqual(before, (self.db.read_bytes(), self.db.stat().st_mtime_ns, self.lock.stat().st_mtime_ns))
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_eligible_test_account_when_delivered_then_mail_has_four_required_items(self):
        self.content_type = "text/html"
        schedules = [
            self.schedule(14),
            self.schedule(6, "account-2", recipient="another@example.test"),
        ]
        self.schedules(*schedules)
        deliveries = [event for event in self.batch() if event["event"] == "delivery"]
        self.assertEqual(2, len(self.relay.accepted))
        for schedule, delivery, (recipient, raw) in zip(schedules, deliveries, self.relay.accepted):
            self.assertIn(f"<{schedule['recipient']}>", recipient)
            message = BytesParser(policy=policy.default).parsebytes(raw)
            self.assertEqual(SUBJECT, message["Subject"])
            self.assertIn(delivery["attempt_id"], message["Message-ID"])
            for subtype in ("text/plain", "text/html"):
                body = next(part.get_content() for part in message.walk() if part.get_content_type() == subtype)
                for label, value in (("対象サービス", SERVICE), ("休眠予定日", schedule["scheduled_date"]),
                                     ("利用継続の手続き", CONTINUATION), ("問い合わせ先", CONTACT)):
                    self.assertIn(f"{label} {value}", body)

    def test_given_smtp_debug_when_sending_then_debug_stays_off_json_stdout(self):
        for debug_format in ("html", "echo"):
            with self.subTest(debug_format=debug_format):
                self.debug_format = debug_format
                self.schedules(self.schedule(8, f"debug-{debug_format}"))
                with self.start_batch() as process:
                    stdout, stderr = process.communicate(timeout=15)
                    self.assertEqual(0, process.returncode, (stdout, stderr))
                self.assertNotIn("SERVER -> CLIENT:", stdout)
                self.assertIn("SERVER -> CLIENT:", stderr)
                events = [json.loads(line) for line in stdout.splitlines()]
                self.summary(events, sent=1)
        self.assertEqual(2, len(self.relay.accepted))

    def test_given_invalid_mail_strings_when_run_then_no_reservation_is_written(self):
        self.schedules(self.schedule(5))
        for field in (
            "mail_from", "mail_from_name", "mail_signature", "mail_charset", "mail_contenttype",
            "mail_smtp_host", "mail_smtp_secure", "mail_smtp_user", "mail_smtp_pass",
            "notify_dormancy_service", "notify_dormancy_continue", "notify_dormancy_contact",
        ):
            with self.subTest(field=field):
                self.invalid_mail_field = field
                events = self.batch(code=1)
                self.summary(events, configuration_errors=1, unknown=0, unresolved=0)
                self.assertEqual(Counter(invalid_mail_configuration=1), self.reasons(events))
        self.assertEqual([], self.relay.accepted)
        with sqlite3.connect(self.db) as db:
            count, = db.execute("SELECT count(*) FROM dormancy_delivery").fetchone()
        self.assertEqual(0, count)

    def test_given_explicit_rejection_when_retried_then_can_send_once_on_last_eligible_day(self):
        schedule = self.schedule(1)
        self.schedules(schedule, schedule)
        self.relay.mode = "reject"
        self.summary(self.batch(code=1), eligible=1, not_accepted=1, unknown=0, sent=0, skipped=1)
        self.assertEqual([], self.relay.accepted)
        self.relay.mode = "accept"
        self.summary(self.batch(), sent=1)
        self.summary(self.batch(), eligible=0, sent=0)
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_recipient_rejected_when_no_data_was_submitted_then_can_retry(self):
        self.schedules(self.schedule(3))
        self.relay.mode = "reject_recipient"
        self.summary(self.batch(code=1), not_accepted=1, unknown=0)
        self.assertEqual([], self.relay.accepted)
        self.relay.mode = "accept"
        self.summary(self.batch(), sent=1)
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_explicit_rejection_when_window_closes_then_cannot_send(self):
        self.schedules(self.schedule(1))
        self.relay.mode = "reject"
        self.summary(self.batch(code=1), not_accepted=1)
        self.relay.mode = "accept"
        self.schedules(self.schedule(0))
        self.summary(self.batch(), eligible=0, sent=0)
        self.assertEqual([], self.relay.accepted)

    def test_given_accepted_without_ack_when_rerun_then_alerts_even_if_candidate_disappears(self):
        self.schedules(self.schedule(6))
        self.relay.mode = "drop_accepted"
        first = self.batch(code=1)
        self.summary(first, unknown=1, unresolved=1, sent=0)
        attempt = self.unresolved(first)
        self.relay.mode = "accept"
        self.summary(self.batch(code=1), unknown=0, unresolved=1, sent=0)
        self.schedules()
        self.assertEqual(attempt, self.unresolved(self.batch(code=1)))
        self.batch(f"--confirm-accepted={attempt}")
        self.schedules(self.schedule(6))
        self.summary(self.batch(), eligible=0, sent=0, unknown=0, unresolved=0)
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_backlog_when_source_initialization_fails_then_both_are_reported(self):
        self.schedules(self.schedule(6))
        self.relay.mode = "drop_accepted"
        attempt = self.unresolved(self.batch(code=1))
        self.source_fails = True
        events = self.batch(code=1)
        self.assertEqual(Counter(source_initialization_failed=1), self.reasons(events))
        self.assertEqual(attempt, self.unresolved(events))
        self.summary(events, source_errors=1, unknown=0, unresolved=1, eligible=0)

    def test_given_accepted_mail_when_ledger_record_fails_then_attempt_is_reported_and_held(self):
        self.schedules()
        self.batch()
        with sqlite3.connect(self.db) as db:
            db.execute("""
                CREATE TRIGGER fail_record BEFORE UPDATE OF state ON dormancy_delivery
                WHEN OLD.state = 'in_flight' AND NEW.state = 'sent'
                BEGIN SELECT RAISE(ABORT, 'fixture record failure'); END
            """)
        self.schedules(self.schedule(5), self.schedule(5, "account-2"))
        events = self.batch(code=1)
        self.summary(events, listed=1, sent=1, unknown=0, unresolved=1, ledger_errors=1)
        error, = [event for event in events if event["event"] == "ledger_error"]
        pending, = [event for event in events if event["event"] == "unresolved"]
        self.assertEqual("delivery_record_failed", error["reason"])
        self.assertEqual("sent", error["result"])
        self.assertEqual("in_flight", pending["state"])
        self.assertEqual(error["attempt_id"], pending["attempt_id"])
        (_, raw), = self.relay.accepted
        message = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertIn(error["attempt_id"], message["Message-ID"])

        self.schedules(self.schedule(5))
        restarted = self.batch(code=1)
        self.summary(restarted, sent=0, unknown=0, unresolved=1, ledger_errors=0)
        self.assertEqual(error["attempt_id"], self.unresolved(restarted))
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_reservation_failure_when_running_then_reports_counts_and_pending_attempt(self):
        self.schedules(self.schedule(5))
        self.relay.mode = "drop_accepted"
        prior = self.unresolved(self.batch(code=1))
        with sqlite3.connect(self.db) as db:
            db.execute("""
                CREATE TRIGGER fail_reservation BEFORE INSERT ON dormancy_delivery
                WHEN NEW.account_id = 'reservation-fails'
                BEGIN SELECT RAISE(ABORT, 'fixture reservation failure'); END
            """)
        self.relay.mode = "accept"
        self.schedules(self.schedule(5, "success"), self.schedule(5, "reservation-fails"))
        events = self.batch(code=1)
        self.assertEqual(Counter(reservation_failed=1), self.reasons(events))
        self.summary(events, listed=2, eligible=2, sent=1, unknown=0, unresolved=1, ledger_errors=1)
        self.assertEqual(prior, self.unresolved(events))
        self.assertEqual(2, len(self.relay.accepted))

    def test_given_mailer_startup_failure_when_running_then_reports_pending_attempt(self):
        self.schedules(self.schedule(5))
        self.relay.mode = "drop_accepted"
        prior = self.unresolved(self.batch(code=1))
        (self.root / "vendor").unlink()
        events = self.batch(code=1)
        self.assertEqual(Counter(batch_failed=1), self.reasons(events))
        self.summary(events, listed=0, eligible=0, sent=0, unknown=0, unresolved=1)
        self.assertEqual(prior, self.unresolved(events))

    def test_given_partial_reply_when_relay_disconnects_then_never_assumes_acceptance_or_rejection(self):
        self.schedules(self.schedule(3))
        for mode in ("truncate_rejection", "truncate_acceptance"):
            with self.subTest(mode=mode):
                self.relay.mode = mode
                events = self.batch(code=1)
                self.summary(events, unknown=1, not_accepted=0, sent=0)
                confirmation = "not-accepted" if mode == "truncate_rejection" else "accepted"
                self.batch(f"--confirm-{confirmation}={self.unresolved(events)}")
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_confirmed_nonacceptance_when_reconciled_then_only_current_attempt_can_retry(self):
        self.schedules(self.schedule(6))
        self.relay.mode = "drop_unaccepted"
        attempt = self.unresolved(self.batch(code=1))
        self.batch(f"--confirm-not-accepted={attempt}")
        current = self.unresolved(self.batch(code=1))
        self.assertNotEqual(attempt, current)
        self.assertEqual(Counter(attempt_not_unresolved=1),
                         self.reasons(self.batch(f"--confirm-not-accepted={attempt}", code=1)))
        self.batch(f"--confirm-not-accepted={current}")
        self.relay.mode = "accept"
        self.summary(self.batch(), sent=1, unknown=0)
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_smtp_timeout_when_retried_then_remains_unknown_and_does_not_resend(self):
        self.schedules(self.schedule(3))
        self.relay.mode = "hold"
        self.summary(self.batch(code=1), unknown=1, not_accepted=0, sent=0)
        self.relay.mode = "accept"
        self.summary(self.batch(code=1), unknown=0, unresolved=1, eligible=0, sent=0)
        self.assertEqual(1, len(self.relay.accepted))

    def test_given_two_processes_and_interruption_when_restarted_then_single_attempt_and_alert(self):
        self.schedules(self.schedule(8))
        self.relay.mode = "hold"
        with self.start_batch() as first:
            try:
                self.assertTrue(self.relay.awaiting_ack.wait(5))
                self.assertIsNone(first.poll())
                self.assertEqual(Counter(already_running=1), self.reasons(self.batch(code=1)))
                (_, raw), = self.relay.accepted
                message = BytesParser(policy=policy.default).parsebytes(raw)
                attempt = message["Message-ID"].split("@")[0].removeprefix("<dormancy-")
                self.assertEqual(Counter(already_running=1),
                                 self.reasons(self.batch(f"--confirm-not-accepted={attempt}", code=1)))
            finally:
                first.kill()
                first.communicate(timeout=5)
        self.relay.release.set()
        self.relay.mode = "accept"
        events = self.batch(code=1)
        self.summary(events, eligible=0, sent=0, unknown=0, unresolved=1)
        self.assertEqual(attempt, self.unresolved(events))
        self.assertEqual(1, len(self.relay.accepted))


if __name__ == "__main__":
    if not PHP or not (ROOT / "vendor" / "autoload.php").is_file():
        raise SystemExit("Run with PHP, ext-sqlite3 and Composer dependencies installed.")
    unittest.main()
