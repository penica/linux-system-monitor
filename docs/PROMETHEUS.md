# Scrape Linux System Monitor with Prometheus

Each machine exposes `metrics/prometheus` below its configured dashboard URL. For a dashboard at `https://workstation.example.org/monitor/`, the scrape path is `/monitor/metrics/prometheus`. The service also serves `http://127.0.0.1:8098/metrics/prometheus` on the monitored host.

In **Settings → Manage sign-in, passkeys and API tokens**, create a read-only token. Store only its value in a file readable by the Prometheus service. Include the scraper's network in the monitor's allowed client networks and use a certificate trusted by Prometheus. Machines have separate accounts and tokens. Use one job per credential, or use separate scrape configurations for individual targets.

```yaml
scrape_configs:
  - job_name: workstation
    scheme: https
    metrics_path: /monitor/metrics/prometheus
    scrape_interval: 15s
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/secrets/workstation-monitor
    static_configs:
      - targets: ['workstation.example.org:443']
```

With Prometheus running, check **Status → Targets** and query `up{job="workstation"}`. The monitor returns HTTP 503 with `Retry-After: 2` until the first host sample completes. Managed HTTPS requires a signed-in session or a valid read token. A missing or revoked token returns HTTP 401.

## Freshness and alerts

The sampler targets a two-second interval. Scrapes reuse its most recent completed snapshot. When that snapshot is more than 30 seconds old, the endpoint still returns HTTP 200 and exposes only build information, sample time, sampling interval and collector state from the last sample. Measurement graphs then show a gap. Use Prometheus's `up` series to detect an unreachable target, and explicit rules for a stalled sampler or a collector reporting a problem.

```yaml
groups:
  - name: linux-system-monitor
    rules:
      - alert: MonitorSampleStalled
        expr: time() - sysmon_sample_timestamp_seconds > 60
        for: 1m
      - alert: MonitorCollectorDegraded
        expr: sysmon_collector_up == 0
        for: 5m
      - alert: MonitorScrapeFailed
        expr: up{job="workstation"} == 0
        for: 5m
```

## Metric reference

Every name below includes the `sysmon_` prefix when queried. The table shows the suffix. All are gauges except the three counters marked below. The native 2.x and 3.x endpoints use the same names, types, units and label keys. Additional families and label values can appear. Unavailable readings are omitted. Prometheus assigns job and instance labels.

| Suffix | Labels | Meaning |
| --- | --- | --- |
| `build_info` | version | Installed release, with value 1 |
| `sample_timestamp_seconds`, `sample_interval_seconds` | — | Unix time of the last completed sample and target interval |
| `collector_up` | collector | Last reported state, 1 for no reported problem and 0 for a reported problem |
| `uptime_seconds`, `cpu_logical_processors` | — | Host uptime and logical processor count |
| `cpu_usage_ratio` | — | Share of aggregate CPU time spent busy, from 0 to 1 |
| `cpu_package_temperature_celsius`, `cpu_core_temperature_max_celsius` | — | Hottest selected physical package or die temperature, and hottest Intel core |
| `cpu_temperature_celsius` | package, kind | Per-device temperature. Kind is `package` for Intel, `die` for AMD Tdie or the hottest CCD, and `control` for AMD Tctl. The control series uses the fan-control scale. |
| `cpu_frequency_hertz`, `cpu_frequency_max_hertz` | — | Mean and highest sampled CPU frequencies |
| `load1`, `load5`, `load15` | — | System load averages over 1, 5 and 15 minutes |
| `memory_total_bytes`, `memory_available_bytes`, `swap_total_bytes`, `swap_used_bytes` | — | RAM and swap capacity and usage |
| `pressure_ratio` | resource, kind | Ten-second average stall fraction for cpu, memory or io and the kernel's some or full category |
| `memory_ecc_errors_total` | type | Counter of correctable or uncorrectable EDAC errors |
| `gpu_info` | gpu, vendor, name, pci | Device identity with value 1. GPU ID is the NVIDIA UUID or Intel PCI address |
| `gpu_utilization_ratio`, `gpu_memory_used_bytes`, `gpu_memory_total_bytes` | gpu, vendor | Device-wide utilization and memory |
| `gpu_process_memory_bytes` | gpu, vendor | Intel memory attributed to observed processes |
| `gpu_engine_utilization_ratio` | gpu, vendor, engine | Intel process engine utilization (ccs, rcs, vcs or bcs) |
| `gpu_temperature_celsius`, `gpu_memory_temperature_celsius`, `gpu_power_watts` | gpu, vendor | Device and memory temperatures, and power |
| `gpu_fan_rotations_per_second`, `gpu_fan_speed_ratio` | gpu, vendor | Intel fan speed in rotations per second, or NVIDIA fraction of maximum fan speed |
| `filesystem_size_bytes`, `filesystem_free_bytes`, `filesystem_used_bytes` | mountpoint | Total space, space available to an unprivileged user, and used space. Reserved blocks can account for a difference. |
| `network_receive_bytes_total`, `network_transmit_bytes_total` | device | Counters of received and transmitted bytes on monitored non-virtual interfaces |

The Intel helper puts device-wide sampling in standby when the terminal and web dashboards are idle. A Prometheus scrape reads the cache without waking the helper. In healthy standby, device-wide utilization and memory readings may be absent and `sysmon_collector_up{collector="gpu_intel"}` stays 1. A stale or failed device or process helper file reports 0. For unattended Intel machines, graph process-attributed engine utilization and memory. Temperature, power and fan readings can also remain available in standby. The NVIDIA helper samples independently when supported. Collector labels include filesystems, services, addresses, top_memory, top_cpu, smart, alerts and applicable GPU collectors. A collector value describes the most recent host sample, including when host sampling stalls.

To graph RAM usage as a percentage, use `100 * (1 - sysmon_memory_available_bytes / sysmon_memory_total_bytes)`. For receive throughput in bytes per second, use `rate(sysmon_network_receive_bytes_total[5m])`. In 3.x, `metrics` exposes the series-label gauge as `linux_system_monitor{series="…"}`. Update queries that used the 2.x family name. [Prometheus exposition formats](https://prometheus.io/docs/instrumenting/exposition_formats/) · [Metric naming and units](https://prometheus.io/docs/practices/naming/)
