<?php

declare(strict_types=1);

class DormancyFixtureSource implements DormancySource
{
    private string $path;
    private DateTimeZone $timezone;

    public function __construct(string $path, string $timezone)
    {
        $this->path = $path;
        $this->timezone = new DateTimeZone($timezone);
    }

    public function timezone(): DateTimeZone
    {
        return $this->timezone;
    }

    public function candidates(): iterable
    {
        return $this->read('candidates');
    }

    public function current(string $accountId, string $scheduleId): ?DormancySchedule
    {
        foreach ($this->read('current') as $schedule) {
            if ($schedule->accountId === $accountId && $schedule->scheduleId === $scheduleId) {
                return $schedule;
            }
        }
        return null;
    }

    private function read(string $key): iterable
    {
        $json = @file_get_contents($this->path);
        if ($json === false) {
            throw new RuntimeException('Fixture unavailable');
        }
        $rows = json_decode($json, true, 512, JSON_THROW_ON_ERROR);
        $schedules = array_key_exists($key, $rows) ? $rows[$key] : $rows['candidates'];
        if (!is_array($schedules)) {
            throw new RuntimeException('Fixture schedules must be an array');
        }
        foreach ($schedules as $row) {
            yield new DormancySchedule(
                $row['account_id'] ?? '',
                $row['schedule_id'] ?? '',
                $row['scheduled_date'] ?? null,
                $row['targeted'] ?? false,
                $row['active'] ?? false,
                $row['recipient'] ?? null
            );
        }
    }
}
