# Alert webhook

Linux System Monitor can send JSON events to one operator-configured endpoint. Email remains separately configurable. The webhook starts disabled. A dedicated unprivileged sender performs the network requests. The alert checks continue to use their existing loopback-only network policy.

## Enable and test

On the monitored machine, create the root-owned configuration and open it with your editor. The following commands preserve an existing configuration.

```sh
sudo touch /etc/linux-system-monitor/webhook.json
sudo chown root:root /etc/linux-system-monitor/webhook.json
sudo chmod 600 /etc/linux-system-monitor/webhook.json
sudoedit /etc/linux-system-monitor/webhook.json
```

Enter a JSON object in the editor. The authorization field is optional. Treat the entire URL as a secret if the receiver puts a token in the path or query.

```json
{
  "url": "https://receiver.example.org/monitor-events",
  "authorization": "Bearer REPLACE_IN_EDITOR"
}
```

Use HTTPS with a certificate trusted by the host. A literal loopback IP such as `http://127.0.0.1:8080/events` is supported for a local relay or test. Requests go directly to the configured endpoint. The sender rejects redirects and applies a ten-second deadline.

```sh
sudo linux-system-monitor-webhook enable
sudo linux-system-monitor-webhook test
sudo linux-system-monitor-webhook status
```

The test sends one synthetic event ahead of queued alerts and waits up to fifteen seconds for its result. Exit code 0 confirms receiver acceptance. A failed test is discarded. Exit code 2 means the webhook is disabled. Normal alert events retry independently. The root status command includes the configured destination hostname. In the dashboard's Alerts view, the delivery status shows pending and dropped counts, last success and any current failure. Only root can configure a destination or send a test.

To rotate an authorization header, edit the configuration and run `enable` again. The command validates the draft, saves a separate root-only applied copy and confirms that the sender loaded it. Service restarts use the applied copy. The sender reloads the systemd credential and retries queued events for the same URL. **Changing the URL starts a new delivery history.** Pending events and open occurrences from the previous destination are cleared. Active problems can generate a new alert after confirmation.

```sh
sudo linux-system-monitor-webhook disable
```

Disabling stops delivery and clears pending events and occurrences. The root-owned configuration stays available for reactivation. Package removal stops the service and retains configuration and queue state. Reinstalling an enabled configuration resumes delivery subject to event expiry. Purge removes the webhook configuration, queue, and delivery state. The standard monitor backup excludes the webhook credentials and queue. Reconfigure the destination after restoring on a new host.

## Receiver contract

POST requests carry `Content-Type: application/json`, a product/version User-Agent and an `Idempotency-Key` equal to `event_id`. An HTTP 2xx acknowledges delivery. Use the event ID to deduplicate retries, including a retry after the sender restarts between receiver acceptance and local acknowledgement. Each queued event has its own ID. An alert, its reminders and its resolution share the occurrence ID.

| Field | Meaning |
| --- | --- |
| `schema_version`, `monitor_version` | Payload format (1) and installed package's upstream version |
| `event_id`, `occurrence_id` | Event UUID and incident group UUID |
| `type`, `key` | One of `alert`, `resolved`, `heartbeat`, `unit_failed`, `test`, and the monitor's event key |
| `host`, `message`, `text` | Source hostname, alert message and one-line human summary |
| `since`, `time`, `reminder` | Unix seconds for first observation and event creation, plus whether this is a repeat notification |

Alert messages can include unit names, mount paths and device identifiers. Receivers can ignore additional fields in future compatible releases. [JSON Schema](webhook.schema.json)

A problem opens after the configured number of consecutive observations and resolves after the same number of consecutive absences. Ongoing problems use the configured repeat interval. The opening event, reminders and resolution survive process restarts. The sender also reports weekly monitoring heartbeats and failures signaled through the monitor's systemd notification unit.

The queue holds 200 events. Normal events are delivered in insertion order. An overflow drops the oldest event. Undelivered alerts expire after 24 hours, heartbeats after one hour. Retried requests keep the original ID. Network failures, HTTP 408, 429 and server errors use exponential backoff from a minute, with jitter and a 30-minute cap. The sender honors a valid Retry-After within that cap. HTTP 401, 403, 404 and 410 retain the event for a retry in 30 minutes. For 400, 413, 415 and 422 the sender tries up to three times. Other unsuccessful responses, including redirects, drop the event. Delivery is at least once within those limits. The failure indication clears on a successful delivery.
