## 0.1.14

- Start output on the first frame, serialise scene changes and retry controller and MQTT connection failures.
- Honour explicit OFF commands, update overlapping zones and remove previously tracked obsolete zone discovery entries.
- Report requested zone brightness separately from rendered panel brightness so a restored zone is scaled once. Existing panel state files remain readable.
- Leave after-sync choices to Hue and diyHue. No automatic scene restoration is triggered by silence.
