# Application Traffic Analyser

Disables (or re-enables) the Application Traffic Analyser on a Keenetic
router without a firmware update.

The analyser is fed by the `ntce` traffic classification (DPI) engine.
`traffic-analyzer.sh` runs on the router itself, as root, and applies a
saved configuration change:

| Disable | Effect |
| --- | --- |
| `no ntce qos enable` | Stops classification/prioritisation feeding the analyser |
| `ntce stats disable` | Stops the statistics collector behind its charts |
| `no service ntce` | Stops the engine and resets collected data |
| `system configuration save` | Persists the change across reboots |

`enable` reverses all of these (`service ntce`, `ntce qos enable`,
`ntce stats no disable`, then save).

Side effects while disabled: IntelliQoS prioritisation and the
`ntce upstream rate-limit` settings are inert. The QoS category
priorities and rate-limits are kept in the configuration, so
`enable` restores the previous behaviour. `ip traffic-shape` is
unrelated and is left untouched.

## Use

Transfer `traffic-analyzer.sh` to the router (e.g. via the SSH helper)
and run it through the root shell:

```sh
sh traffic-analyzer.sh status
sh traffic-analyzer.sh disable
sh traffic-analyzer.sh enable
```

The script verifies the result with RCI GETs
(`service/ntce`, `ntce/stats`, `ntce/qos`) before reporting success.
Do not use `ndmc -c "service ntce"` as a status probe: it is a setter
and (re)enables the service.
