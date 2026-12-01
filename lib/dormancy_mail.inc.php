<?php

use PHPMailer\PHPMailer\SMTP;

class DormancyMail extends \Ltb\Mail
{
    public function send()
    {
        $accepted = parent::send();
        if (!$accepted) {
            $this->ErrorInfo = 'Dormancy notification delivery failed';
        }
        return $accepted;
    }
}

class DormancySmtp extends SMTP
{
    public string $deliveryState = DormancyLedger::NOT_ACCEPTED;

    protected function sendCommand($command, $commandstring, $expect)
    {
        if ($command !== 'DATA END') {
            return parent::sendCommand($command, $commandstring, $expect);
        }

        $this->deliveryState = DormancyLedger::UNKNOWN;
        $ok = parent::sendCommand($command, $commandstring, $expect);
        if (preg_match('/\A([245][0-9]{2})(?:-[^\r\n]*\r\n\1)*(?: [^\r\n]*)?\r\n\z/', $this->getLastReply(), $reply)) {
            if ($ok && $reply[1] === '250') {
                $this->deliveryState = DormancyLedger::SENT;
            } elseif ($this->getError()['error'] === 'DATA END command failed' && $reply[1][0] !== '2') {
                $this->deliveryState = DormancyLedger::NOT_ACCEPTED;
            }
        }

        return $ok;
    }
}

function sendDormancyMail(
    DormancyMail $mailer,
    string $from,
    string $fromName,
    string $contentType,
    string $service,
    string $continuation,
    string $contact,
    string $signature,
    DormancySchedule $schedule,
    string $attempt
): string {
    $smtp = null;
    if ($mailer->Mailer === 'smtp') {
        $smtp = $mailer->getSMTPInstance();
        if (!$smtp instanceof DormancySmtp) {
            $smtp = new DormancySmtp();
            $smtp->Timelimit = $mailer->Timeout;
            $mailer->setSMTPInstance($smtp);
        }
        $smtp->deliveryState = DormancyLedger::NOT_ACCEPTED;
    }

    $fromDomain = substr(strrchr($from, '@'), 1);
    $mailer->MessageID = '<dormancy-' . $attempt . '@' . $fromDomain . '>';
    $body = "対象サービス {$service}\n休眠予定日 {$schedule->scheduledDate}\n"
        . "利用継続の手続き {$continuation}\n問い合わせ先 {$contact}";
    if ($signature !== '') {
        $body .= "\n\n" . $signature;
    }
    $mailer->ContentType = $contentType;
    $html = $contentType === 'text/html'
        ? '<p>' . nl2br(htmlspecialchars($body, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8')) . '</p>'
        : null;
    try {
        $accepted = $mailer->send_mail($schedule->recipient, $from, $fromName, '休眠予定のお知らせ', $body, [], $html);
    } catch (Throwable $error) {
        $accepted = false;
    }

    if ($smtp !== null) {
        if ($smtp->deliveryState !== DormancyLedger::SENT) {
            $smtp->close();
        }
        return $smtp->deliveryState;
    }
    return $accepted ? DormancyLedger::SENT : DormancyLedger::UNKNOWN;
}
