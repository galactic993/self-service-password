<?php

class DormancySchedule
{
    public string $accountId;
    public string $scheduleId;
    public ?string $scheduledDate;
    public bool $targeted;
    public bool $active;
    public ?string $recipient;

    public function __construct(
        string $accountId,
        string $scheduleId,
        ?string $scheduledDate,
        bool $targeted,
        bool $active,
        ?string $recipient = null
    ) {
        $this->accountId = $accountId;
        $this->scheduleId = $scheduleId;
        $this->scheduledDate = $scheduledDate;
        $this->targeted = $targeted;
        $this->active = $active;
        $this->recipient = $recipient;
    }

    public function reference(): string
    {
        return hash('sha256', strlen($this->accountId) . ':' . $this->accountId . $this->scheduleId);
    }

    public function skipReason(DateTimeZone $timezone): ?string
    {
        if ($this->accountId === '' || $this->scheduleId === '') {
            return 'missing_identity';
        }
        if (!$this->targeted) {
            return 'not_targeted';
        }
        if (!$this->active) {
            return 'inactive';
        }
        if (!$this->scheduledDate) {
            return 'missing_scheduled_date';
        }
        if (!preg_match('/\A[0-9]{4}-[0-9]{2}-[0-9]{2}\z/', $this->scheduledDate)) {
            return 'invalid_scheduled_date';
        }

        $scheduledDate = DateTimeImmutable::createFromFormat('!Y-m-d', $this->scheduledDate, $timezone);
        if (!$scheduledDate || $scheduledDate->format('Y-m-d') !== $this->scheduledDate) {
            return 'invalid_scheduled_date';
        }

        $today = (new DateTimeImmutable('now', $timezone))->format('Y-m-d');
        $windowStart = $scheduledDate->modify('-14 days')->format('Y-m-d');
        return ($today >= $windowStart && $today < $this->scheduledDate) ? null : 'outside_window';
    }
}

interface DormancySource
{
    public function timezone(): DateTimeZone;

    /** @return iterable<DormancySchedule> */
    public function candidates(): iterable;

    public function current(string $accountId, string $scheduleId): ?DormancySchedule;
}

function dormancyLog(string $event, array $context = []): void
{
    fwrite(STDOUT, json_encode(
        ['time' => gmdate(DATE_ATOM), 'event' => $event] + $context,
        JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE | JSON_THROW_ON_ERROR
    ) . PHP_EOL);
}

const DORMANCY_RUN_COUNTS = [
    'listed' => 0, 'eligible' => 0, 'skipped' => 0, 'sent' => 0, 'not_accepted' => 0,
    'unknown' => 0, 'source_errors' => 0, 'ledger_errors' => 0, 'configuration_errors' => 0,
];

function dormancySummary(DormancyLedger $ledger, bool $dryRun, array $stats): int
{
    $stats += DORMANCY_RUN_COUNTS;
    $unresolved = null;
    try {
        $rows = $ledger->unresolved();
        $unresolved = count($rows);
        foreach ($rows as $row) {
            dormancyLog('unresolved', $row);
        }
    } catch (Throwable $error) {
        $stats['ledger_errors']++;
        dormancyLog('ledger_error', ['reason' => 'unresolved_lookup_failed']);
    }

    dormancyLog('summary', ['dry_run' => $dryRun, 'unresolved' => $unresolved] + $stats);

    return ($stats['not_accepted'] || $stats['unknown'] || $stats['source_errors']
        || $stats['ledger_errors'] || $stats['configuration_errors'] || $unresolved) ? 1 : 0;
}

function notifyDormancy(DormancySource $source, DormancyLedger $ledger, ?callable $deliver): int
{
    $stats = DORMANCY_RUN_COUNTS;
    $seen = [];

    // Defer iteration itself so a lazy source failure can be distinguished from a ledger or mail failure.
    $candidates = (static function () use ($source) {
        try {
            yield from $source->candidates();
        } catch (Throwable $error) {
            throw new DormancySourceException('candidate_list_unavailable', 0, $error);
        }
    })();

    try {
        try {
            $timezone = $source->timezone();
        } catch (Throwable $error) {
            throw new DormancySourceException('timezone_unavailable', 0, $error);
        }

        foreach ($candidates as $candidate) {
            if (!$candidate instanceof DormancySchedule) {
                throw new DormancySourceException('invalid_candidate');
            }
            $stats['listed']++;
            $reference = $candidate->reference();
            $context = ['schedule_ref' => $reference];
            $reason = $candidate->skipReason($timezone);
            if ($reason === null) {
                try {
                    $state = $ledger->state($candidate);
                } catch (Throwable $error) {
                    $stats['ledger_errors']++;
                    dormancyLog('ledger_error', $context + ['reason' => 'schedule_state_lookup_failed']);
                    break;
                }
                if ($state !== null && $state !== DormancyLedger::NOT_ACCEPTED) {
                    $reason = $state;
                } elseif (isset($seen[$reference])) {
                    $reason = 'duplicate_candidate';
                } else {
                    $seen[$reference] = true;
                    [$current, $reason] = dormancyRefresh($source, $candidate, $timezone);
                }
            }

            if ($reason !== null) {
                $stats['skipped']++;
                dormancyLog('skipped', $context + ['reason' => $reason]);
                continue;
            }

            $stats['eligible']++;
            if ($deliver === null) {
                dormancyLog('would_send', $context);
                continue;
            }

            $attempt = bin2hex(random_bytes(16));
            try {
                $reserved = $ledger->reserve($current, $attempt);
            } catch (Throwable $error) {
                $stats['ledger_errors']++;
                dormancyLog('ledger_error', $context + ['reason' => 'reservation_failed', 'attempt_id' => $attempt]);
                break;
            }
            if (!$reserved) {
                $stats['skipped']++;
                dormancyLog('skipped', $context + ['reason' => 'already_reserved']);
                continue;
            }

            try {
                $result = $deliver($current, $attempt);
            } catch (Throwable $error) {
                $result = DormancyLedger::UNKNOWN;
            }
            $stats[$result]++;
            $delivery = $context + ['attempt_id' => $attempt, 'result' => $result];
            try {
                $ledger->record($attempt, $result);
            } catch (Throwable $error) {
                $stats['ledger_errors']++;
                dormancyLog('ledger_error', $delivery + ['reason' => 'delivery_record_failed']);
                break;
            }
            dormancyLog('delivery', $delivery);
        }
    } catch (DormancySourceException $error) {
        $stats['source_errors']++;
        dormancyLog('source_error', ['reason' => $error->getMessage()]);
    }

    return dormancySummary($ledger, $deliver === null, $stats);
}

class DormancySourceException extends RuntimeException
{
}

function dormancyRefresh(
    DormancySource $source,
    DormancySchedule $candidate,
    DateTimeZone $timezone
): array {
    try {
        $current = $source->current($candidate->accountId, $candidate->scheduleId);
    } catch (Throwable $error) {
        throw new DormancySourceException('current_lookup_unavailable', 0, $error);
    }

    if ($current === null || $current->accountId !== $candidate->accountId || $current->scheduleId !== $candidate->scheduleId) {
        return [null, 'schedule_changed'];
    }
    $reason = $current->skipReason($timezone);
    if ($reason !== null) {
        return [null, $reason];
    }
    if (!$current->recipient) {
        return [null, 'missing_recipient'];
    }
    if (!filter_var($current->recipient, FILTER_VALIDATE_EMAIL)) {
        return [null, 'invalid_recipient'];
    }

    return [$current, null];
}
