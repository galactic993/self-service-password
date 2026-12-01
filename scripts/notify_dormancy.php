<?php

if (PHP_SAPI !== 'cli') {
    exit(1);
}

foreach (array_slice($argv, 1) as $argument) {
    if (!preg_match('/\A(?:-[hn]+|--confirm-(?:not-)?accepted=[0-9a-f]{32})\z/', $argument)) {
        fwrite(STDERR, "Invalid option. Use -h for usage.\n");
        exit(1);
    }
}

$options = getopt('hn', ['confirm-not-accepted:', 'confirm-accepted:']);

if (isset($options['h'])) {
    fwrite(STDOUT, "Usage: php " . basename(__FILE__) . " [-h] [-n]\n");
    fwrite(STDOUT, "-h: show this help\n");
    fwrite(STDOUT, "-n: show eligible schedules without sending or writing records\n");
    fwrite(STDOUT, "--confirm-not-accepted=ATTEMPT: allow retry after verifying the relay did not accept the attempt\n");
    fwrite(STDOUT, "--confirm-accepted=ATTEMPT: mark an unresolved attempt accepted after verifying relay records\n");
    exit(0);
}

ini_set('display_errors', 'stderr');

require_once(__DIR__ . '/../lib/dormancy_notification.inc.php');
require_once(__DIR__ . '/../lib/dormancy_ledger.inc.php');
require_once(__DIR__ . '/../conf/config.inc.php');

$dryRun = isset($options['n']);
$reconcile = array_intersect_key($options, array_flip(['confirm-not-accepted', 'confirm-accepted']));
if ($reconcile && ($dryRun || count($reconcile) !== 1 || !is_string(reset($reconcile)))) {
    dormancyLog('error', ['reason' => 'invalid_reconciliation_options']);
    exit(1);
}

dormancyLog('start', ['dry_run' => $dryRun]);
if (!$dryRun && !$reconcile && $notify_dormancy_enabled !== true) {
    dormancyLog('skipped', ['reason' => 'disabled']);
    exit(0);
}
if (!extension_loaded('sqlite3')) {
    dormancyLog('error', ['reason' => 'sqlite3_extension_missing']);
    exit(1);
}
if (!is_string($notify_dormancy_db_path) || strpos($notify_dormancy_db_path, '/') !== 0) {
    dormancyLog('error', ['reason' => 'ledger_path_not_configured']);
    exit(1);
}

umask(0077);
try {
    $ledger = new DormancyLedger($notify_dormancy_db_path, $dryRun);
} catch (DormancyRunInProgress $error) {
    dormancyLog('skipped', ['reason' => 'already_running']);
    exit(1);
} catch (Throwable $error) {
    dormancyLog('error', ['reason' => 'ledger_unavailable']);
    exit(1);
}

try {
    if ($reconcile) {
        $attempt = reset($reconcile);
        $state = isset($reconcile['confirm-accepted']) ? DormancyLedger::SENT : DormancyLedger::NOT_ACCEPTED;
        if (!$ledger->reconcile($attempt, $state)) {
            dormancyLog('error', ['reason' => 'attempt_not_unresolved', 'attempt_id' => $attempt]);
            exit(1);
        }
        dormancyLog('reconciled', ['attempt_id' => $attempt, 'result' => $state]);
        exit(0);
    }

    if (!$notify_dormancy_source instanceof DormancySource && is_callable($notify_dormancy_source)) {
        try {
            $notify_dormancy_source = $notify_dormancy_source();
        } catch (Throwable $error) {
            dormancyLog('source_error', ['reason' => 'source_initialization_failed']);
            exit(dormancySummary($ledger, $dryRun, ['source_errors' => 1]));
        }
    }
    if (!$notify_dormancy_source instanceof DormancySource) {
        dormancyLog('source_error', ['reason' => 'source_not_configured']);
        exit(dormancySummary($ledger, $dryRun, ['source_errors' => 1]));
    }

    $deliver = null;
    if (!$dryRun) {
        $mailStrings = [
            $mail_from, $mail_from_name, $mail_signature, $mail_charset, $mail_contenttype,
            $notify_dormancy_service, $notify_dormancy_continue, $notify_dormancy_contact,
        ];
        if ($mail_protocol === 'smtp') {
            array_push($mailStrings, $mail_smtp_host, $mail_smtp_secure, $mail_smtp_user, $mail_smtp_pass);
        }
        if (in_array($mail_protocol, ['sendmail', 'qmail'], true)) {
            $mailStrings[] = $mail_sendmailpath;
        }

        if (count(array_filter($mailStrings, 'is_string')) !== count($mailStrings)
            || !filter_var($mail_from, FILTER_VALIDATE_EMAIL)
            || !in_array($mail_protocol, ['smtp', 'sendmail', 'qmail', 'mail'], true)
            || trim($notify_dormancy_service) === '' || trim($notify_dormancy_continue) === ''
            || trim($notify_dormancy_contact) === '') {
            dormancyLog('error', ['reason' => 'invalid_mail_configuration']);
            exit(dormancySummary($ledger, $dryRun, ['configuration_errors' => 1]));
        }

        require_once(__DIR__ . '/../vendor/autoload.php');
        require_once(__DIR__ . '/../lib/dormancy_mail.inc.php');

        $smtpDebugOutput = in_array($mail_debug_format, ['html', 'echo'], true) ? 'error_log' : $mail_debug_format;
        $mailer = new DormancyMail(
            $mail_priority,
            $mail_charset,
            $mail_contenttype,
            $mail_wordwrap,
            $mail_sendmailpath,
            $mail_protocol,
            $mail_smtp_debug,
            $smtpDebugOutput,
            $mail_smtp_host,
            $mail_smtp_port,
            $mail_smtp_secure,
            $mail_smtp_autotls,
            $mail_smtp_auth,
            $mail_smtp_user,
            $mail_smtp_pass,
            $mail_smtp_keepalive,
            $mail_smtp_options,
            $mail_smtp_timeout
        );
        $deliver = static function (DormancySchedule $schedule, string $attempt) use (
            $mailer, $mail_from, $mail_from_name, $mail_contenttype, $notify_dormancy_service, $notify_dormancy_continue,
            $notify_dormancy_contact, $mail_signature
        ): string {
            return sendDormancyMail(
                $mailer,
                $mail_from,
                $mail_from_name,
                $mail_contenttype,
                $notify_dormancy_service,
                $notify_dormancy_continue,
                $notify_dormancy_contact,
                $mail_signature,
                $schedule,
                $attempt
            );
        };
    }

    exit(notifyDormancy($notify_dormancy_source, $ledger, $deliver));
} catch (Throwable $error) {
    dormancyLog('error', ['reason' => 'batch_failed']);
    if (!$reconcile) {
        dormancySummary($ledger, $dryRun, []);
    }
    exit(1);
}
