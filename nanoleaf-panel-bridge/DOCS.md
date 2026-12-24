# Nanoleaf Panel Bridge

Control your Shapes as individual panels, groups or one complete light. The bridge uses MQTT discovery and supports Hue Entertainment updates through diyHue.

## Upgrading from 0.2.0

Keep your existing controller address, token, MQTT login and zones. No re-pairing is needed. The new controls appear on the existing Nanoleaf Shapes device. The nine diagnostic entities start disabled. The panel painter and layout sensors remain available.

## First setup

1. Set up an MQTT broker and the Home Assistant MQTT integration. With the Mosquitto app, leave the broker set to `auto` and both credential fields blank. For an external broker, enter its hostname, port and credentials in Configuration.
2. Start the app and select **Open Web UI**. The page searches for controllers via mDNS. If multicast is unavailable, enter the local IPv4 address shown in your router.
3. Select the controller. Hold its power button for 5–7 seconds until the indicator flashes. Within 30 seconds, click **Pair controller**. The bridge stores the returned token in its private data directory.
4. Check that Controller and MQTT are both online. In **Settings → Devices & services → MQTT**, open Nanoleaf Shapes to find the lights.

For manual pairing, put both the IP and a valid Nanoleaf token in Configuration. Manual credentials take precedence. A controller at a different address requires its own pairing. Consider a DHCP reservation because entity identifiers include the configured address.

The web interface runs through Home Assistant Ingress. No port is published on the host. Guided pairing accepts private LAN IPv4 addresses and excludes the Supervisor network. The API uses port 16021. A broker registered with Supervisor can supply its host, port, login and TLS setting. A manually configured broker uses the existing plain MQTT connection.

## Everyday controls

Use **Open Web UI** or the device’s configuration entities. Changes are saved in app data. Changing a corresponding startup value in Configuration replaces its live override on the next restart. Live adjustments do not edit the Configuration tab.

- **Streaming FPS** controls UDP output from 1 to 60 frames per second. Start with 25. REST mode sends static updates.
- **Global brightness limit** caps controller brightness commands from the bridge at 1–100%. It does not police changes made in other apps. Raising the limit allows brighter future scene requests.
- **Zone brightness** adjusts the multiplier for each configured zone. It preserves the requested brightness of that zone. Panels in overlapping zones are shared, so the most recent command affects all groups containing them.
- **Advanced** includes debug logging, restart stream, panel rediscovery and native effect refresh. Restart stream leaves an idle controller or a native scene alone. Rediscover after adding, removing or moving physical panels.

## Zones

Use panel IDs from Panel Preview. In **Configuration → Edit in YAML**, replace the zones list while retaining the rest of your options.

```yaml
zones:
  - id: top_row
    name: Top row
    panels: [13475, 27059, 63775]
    brightness_multiplier_percent: 70
    max_brightness_percent: 90
```

A request for 80% at a 70% multiplier drives the panels at about 56%. The cap applies after scaling. The zone reports the requested value so diyHue can restore it without applying the multiplier twice. Individual lights show their scaled brightness. If a panel is edited separately, the zone estimates brightness from the panel average.

Both percentage fields accept 0–100 and take priority over the older `brightness_multiplier` and `max_brightness` fields. Existing values retain their meaning, including the legacy cap of 1 for full brightness. Use the new fields for new zones.

## Diagnostics

Select **Settings → Devices & services → Entities**. Filter for the Nanoleaf Shapes device and disabled entities. Open any diagnostic entity you want, enable it in its settings and save. The app’s Advanced panel also displays the measurements without enabling those entities.

| Diagnostic | What it measures |
| --- | --- |
| Controller connectivity | Successful contact with the controller, independent of MQTT availability |
| Active control mode | Standby, native scene, framebuffer, bridge effect or rapid input labelled Entertainment |
| Actual streaming FPS | UDP frames sent per second, without confirmation of receipt |
| Incoming command rate | Light commands received per second, excluding brush and configuration changes |
| Controller response time | Duration of the last successful state request in milliseconds |
| Stream uptime | Seconds since the current stream began |
| Connection recoveries | Failed-to-successful controller connection transitions since startup |
| Last communication error | Last recorded controller or output error type |
| Bridge version | App version |

Rates use up to five seconds of recent activity. The bridge publishes one combined diagnostics message roughly every five seconds. Disabling an entity in Home Assistant does not stop measurement. With state synchronisation off, a read-only connectivity check continues.

## Hue Entertainment

Hue and diyHue decide the after-sync behaviour. Pause keeps the final frame. Off, Last on state and preset commands are honoured. Quiet periods only flush pending feedback and storage. They do not recall another scene.

## Troubleshooting

- **No controllers found** — multicast may be filtered by the container network, Wi-Fi or a VLAN. Use a fixed IP and check the controller is accessible.
- **Pairing failed** — repeat the power-button step and pair within 30 seconds. For a revoked token, supply a fresh manual IP and token in Configuration.
- **Waiting for MQTT** — check the Mosquitto app is running or enter manual broker details. A manual username or password overrides automatic lookup.
- **Missing lights** — confirm MQTT discovery is enabled, then use Rediscover panels. Check the app log for unknown panel IDs.
- **Unexpected dimming** — check controller brightness, global limit, zone multiplier and cap. A zone multiplier of zero intentionally produces black.
