<?php

class DormancyRunInProgress extends RuntimeException
{
}

class DormancyLedger
{
    public const IN_FLIGHT = 'in_flight';
    public const SENT = 'sent';
    public const NOT_ACCEPTED = 'not_accepted';
    public const UNKNOWN = 'unknown';

    private ?SQLite3 $db = null;
    private $lock;

    public function __construct(string $path, bool $readOnly)
    {
        if ($readOnly && !file_exists($path)) {
            return;
        }

        if (!$readOnly) {
            $this->lock = @fopen($path . '.lock', 'c');
            if (!$this->lock) {
                throw new RuntimeException('ledger_error');
            }
            if (!flock($this->lock, LOCK_EX | LOCK_NB, $wouldBlock)) {
                if ($wouldBlock) {
                    throw new DormancyRunInProgress();
                }
                throw new RuntimeException('ledger_error');
            }
        }

        $this->db = new SQLite3($path, $readOnly ? SQLITE3_OPEN_READONLY : SQLITE3_OPEN_READWRITE | SQLITE3_OPEN_CREATE);
        $this->db->enableExceptions(true);
        $this->db->busyTimeout(5000);

        if (!$readOnly) {
            $this->db->exec('PRAGMA synchronous = FULL');
            $this->db->exec("CREATE TABLE IF NOT EXISTS dormancy_delivery (
                account_id TEXT NOT NULL,
                schedule_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL CHECK (state IN ('in_flight', 'sent', 'not_accepted', 'unknown')),
                PRIMARY KEY (account_id, schedule_id)
            )");
            // The run lock has been acquired, so no previous attempt is still executing.
            $this->db->exec("UPDATE dormancy_delivery SET state = 'unknown' WHERE state = 'in_flight'");
        }
    }

    public function state(DormancySchedule $schedule): ?string
    {
        if ($this->db === null) {
            return null;
        }
        $row = $this->query(
            'SELECT state FROM dormancy_delivery WHERE account_id = :account AND schedule_id = :schedule',
            ['account' => $schedule->accountId, 'schedule' => $schedule->scheduleId]
        )->fetchArray(SQLITE3_ASSOC);

        return $row ? $row['state'] : null;
    }

    public function reserve(DormancySchedule $schedule, string $attempt): bool
    {
        $this->query(
            "INSERT INTO dormancy_delivery (account_id, schedule_id, attempt_id, state)
             VALUES (:account, :schedule, :attempt, 'in_flight')
             ON CONFLICT (account_id, schedule_id) DO UPDATE SET attempt_id = :attempt, state = 'in_flight'
             WHERE dormancy_delivery.state = 'not_accepted'",
            ['account' => $schedule->accountId, 'schedule' => $schedule->scheduleId, 'attempt' => $attempt]
        )->finalize();

        return $this->db->changes() === 1;
    }

    public function record(string $attempt, string $state): void
    {
        if (!$this->transition($attempt, self::IN_FLIGHT, $state)) {
            throw new RuntimeException('ledger_error');
        }
    }

    public function reconcile(string $attempt, string $state): bool
    {
        return $this->transition($attempt, self::UNKNOWN, $state);
    }

    public function unresolved(): array
    {
        if ($this->db === null) {
            return [];
        }

        $result = $this->db->query(
            "SELECT attempt_id, state FROM dormancy_delivery WHERE state IN ('in_flight', 'unknown')"
        );
        $rows = [];
        while ($row = $result->fetchArray(SQLITE3_ASSOC)) {
            $rows[] = $row;
        }

        return $rows;
    }

    private function transition(string $attempt, string $previous, string $state): bool
    {
        $this->query(
            'UPDATE dormancy_delivery SET state = :state WHERE attempt_id = :attempt AND state = :previous',
            ['attempt' => $attempt, 'previous' => $previous, 'state' => $state]
        )->finalize();

        return $this->db->changes() === 1;
    }

    private function query(string $sql, array $params): SQLite3Result
    {
        $statement = $this->db->prepare($sql);
        foreach ($params as $name => $value) {
            $statement->bindValue(':' . $name, $value, SQLITE3_TEXT);
        }

        return $statement->execute();
    }
}
