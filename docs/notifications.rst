Notifications
=============

Self Service Password can send notifications to user:

* When password is changed
* When password is about to expire

See :ref:`config_mail` to configure mail settings.

Change password notification
----------------------------

Use this option to send a confirmation mail to the user, just after a
successful mail change: 
   
.. code-block:: php

   $notify_on_change = true;

Password expiration notification
--------------------------------

Allow this feature:
   
.. code-block:: php

   $notify_password_expiration = true;

Use will be warned a couple of days before the password expiration, you can configure these intervals:

.. code-block:: php

   $notify_password_expiration_days = array(1, 5, 10, 30);

The script is now able to run:

.. prompt:: bash $

   /usr/share/self-service-password/script/notify_password_expiration.php -h -n -v

Command line options:

* -h: help message
* -n: dry-run (do not send mails)
* -v: verbose mode

You then need to run this script with cron, systemd timer or any other schedular, one time per day.

Account dormancy notification
-----------------------------

The dormancy command sends one notice per account and dormancy schedule.
The notice is eligible from 14 days before the scheduled date through the
day before, in the source's time zone. The command checks eligibility
and the current recipient before each delivery.

Delivery is disabled by default. Configure a source and a persistent
database path in ``conf/config.inc.local.php`` before a dry run. The
command requires PHP's SQLite3 extension and SQLite 3.24 or later.

.. code-block:: php

   $notify_dormancy_enabled = false;
   $notify_dormancy_source = static function () {
       require_once '/path/to/YourDormancySource.php';
       return new YourDormancySource();
   };
   $notify_dormancy_db_path = '/var/lib/self-service-password/dormancy.sqlite';
   $notify_dormancy_service = 'Employee portal';
   $notify_dormancy_continue = 'https://portal.example.test/keep-access';
   $notify_dormancy_contact = 'helpdesk@example.test';

Implement the ``DormancySource`` interface from
``lib/dormancy_notification.inc.php``. Return the source's time zone from
``timezone()`` and candidate ``DormancySchedule`` objects from
``candidates()``. Look up the latest schedule and its recipient by account
and schedule ID in ``current()``. Return ``null`` if the schedule is gone.
Throw on a source outage so monitoring can distinguish an outage from a
missing record. Keep the schedule ID when the date changes. Assign a new
schedule ID when an account becomes a target again.

Keep the database and its adjacent ``.lock`` file in a persistent local
directory writable by the job user. Use the same configured path for
each run. The command uses the existing :ref:`config_mail` settings.

.. code-block:: bash

   php /usr/share/self-service-password/scripts/notify_dormancy.php -h
   php /usr/share/self-service-password/scripts/notify_dormancy.php -n

The dry run checks the source and reads any existing state without sending
mail or writing records. The command writes JSON lines to standard
output with the execution time, counts, delivery results, and skip reasons.
The command sends SMTP ``html`` and ``echo`` debug output to the PHP error log.
The summary's ``sent``, ``not_accepted``, and ``unknown`` fields count
observed outcomes for attempts made in the current run. The ``unresolved``
field counts all open attempts in the ledger at the end of the run.
Its count includes earlier attempts and rows still marked
``in_flight``. A value of ``null`` indicates that the command could
not read the unresolved rows.

A source error, confirmed nonacceptance, unresolved attempt, ledger
error, or overlap with a running job produces a nonzero exit status.
Configure monitoring for both a nonzero exit status and a missing
daily run before enabling delivery.

Before scheduling the command, confirm the production source, recipient
lookup, time zone, run time, database path, and monitoring destination.
Compare a dry run against the production schedules. Verify the stable ID
when a date changes and the new ID when an account becomes a target again.
Verify receipt and the failure alert with a test account before enabling
the daily job.

SMTP failures before submission of the message terminator count as
confirmed nonacceptance. A timeout or disconnect after possible
submission leaves the outcome unknown unless the relay supplied a
complete final response confirming acceptance or rejection.

If the command cannot record an outcome, it logs
``delivery_record_failed`` with the ``attempt_id`` and stops the run.
The next run holds that attempt for reconciliation.

Check the relay logs using the ``attempt_id`` from an ``unresolved`` event
to find the corresponding ``Message-ID``, which contains
``dormancy-<attempt_id>``. When the relay confirms acceptance, record it
with ``--confirm-accepted=ATTEMPT``. When the relay confirms
nonacceptance, run ``--confirm-not-accepted=ATTEMPT``. The next normal
run can retry if the schedule is still eligible. Leave the record
unresolved when the relay outcome remains unclear.

The repository provides ``tests/fixtures/DormancyFixtureSource.php`` and
an acceptance suite that uses a local SMTP relay. Run the suite after
installing Composer dependencies, with Python 3.9 or later and time zone
data available.

.. code-block:: bash

   python3 tests/dormancy_acceptance.py -v
