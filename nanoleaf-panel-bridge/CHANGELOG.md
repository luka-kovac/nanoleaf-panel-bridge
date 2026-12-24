## 0.3.0

- Add nine opt-in diagnostic entities and six configuration controls. Adjust FPS, debug logging or the brightness ceiling without restarting the app.
- Refresh scenes and panel layouts from Home Assistant. Restart stream only acts on an active stream.

## 0.2.1

- Preserve the previous scene list when a refresh fails. Avoid logging controller response bodies.
- Add automatic checks for changes, including a simulated long session, MQTT loopback and container build.

## 0.2.0

- Keep rendering at the configured stream rate while batching MQTT feedback, preview refreshes and disk saves during rapid updates.
- Flush pending state when updates settle and on graceful shutdown. Reconnecting to MQTT republishes discovery without replaying startup output.
- Preserve Hue after-sync preferences. No new configuration is required. Zone sliders show requested brightness and individual panels show scaled brightness.

## 0.1.14

- Start output on the first frame, serialise scene changes and retry controller and MQTT connection failures.
- Honour explicit OFF commands, update overlapping zones and remove previously tracked obsolete zone discovery entries.
- Report requested zone brightness separately from rendered panel brightness so a restored zone is scaled once. Existing panel state files remain readable.
- Leave after-sync choices to Hue and diyHue. No automatic scene restoration is triggered by silence.
