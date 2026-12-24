# Nanoleaf Panel Bridge

A bridge to expose Nanoleaf Shapes panels as individual panels in Home Assistant as MQTT lights.

[![Open your Home Assistant instance and show the add app repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fluka-kovac%2Fnanoleaf-panel-bridge)

## Getting started

Install the app from this repository. Start Mosquitto and configure the MQTT integration in Home Assistant. Start the bridge and select **Open Web UI** to find and pair a Shapes controller. Existing installations can keep their current credentials and zones.

Adjust streaming FPS, global brightness limit and zone multipliers live. Advanced settings include stream restart, panel rediscovery, scene refresh and debugging. Nine optional diagnostic entities start disabled.

See the [setup, controls and troubleshooting guide](nanoleaf-panel-bridge/DOCS.md) for pairing, manual configuration, percentage-based zones and diagnostics.

The custom panel painter card JS should be copied to `/config/www/nanoleaf-panel-painter-card.js` and added as a resource (`/local/nanoleaf-panel-painter-card.js`) to be used in a dashboard.

## Hue Entertainment and after-sync settings

Version 0.4.0 works with existing options and saved panel settings. The bridge starts output on the first command. A single worker sends the latest frame at the configured stream rate. REST mode still sends static frames.

Hue and diyHue choose what happens when sync ends. The bridge applies incoming commands for Off, Last on state or a preset. Pause on last light leaves the final frame running. A pause in traffic never triggers a local scene recall. The existing `render_on_startup` preference applies only on the first broker connection after launch.

Three panel, zone or whole-light updates within 250 ms trigger reduced reporting. During continuous updates, ordinary MQTT feedback is batched about twice a second, SVG previews about once a second and panel settings are saved about every two seconds. Power changes can publish sooner. After 600 ms of quiet, the bridge flushes pending feedback and state. An abrupt power loss can lose the latest unsaved changes.

A zone slider shows the requested brightness. The individual panel lights and framebuffer show brightness after the multiplier and cap. For example, a zone set to 80% with a multiplier of 0.7 drives its panels at about 56%. Restoring the zone to 80% produces the same result. If panels were edited individually or loaded from an older state file, the bridge estimates the zone setting from their average brightness. An earlier capped request cannot always be reconstructed.

## Notes

This add-on will expose Nanoleaf Shapes as MQTT lights for Home Assistant as both individual panels with the individual panel ID ("Nanoleaf Shapes Panel ####') for per-panel control, and as a single "full" light like the default integration, allowing saved effects (Scenes) to be used.

A framebuffer is saved to store the per-panel settings and make it look pretty in HA and restore state as needed.

The default control mode of Nanoleaf Shapes is as an effect with extControl using UDP, streaming the colour/brightness info to the panel. Optionally this can be changed to use REST (not as performant for rapid colour/brightness changes). The add-on will change between modes when selecting a Scene with the full panel if required.

It will try to display the panel layout and IDs as an image, and optionally the repo includes a custom card for interactive "painting" of the panels.

Additionally, zones can be defined as groups of panels in the config.yaml using the panel IDs. This exposes the zone as a single light to HA. For example, two zones for the top and bottom of the panel can be set separately. Zones can have a max brightness or brightness multiplier set to reduce how bright they are.

My primary use for this was to enable functionality with Entertainment Zones in diyhue. This has only been tested with the Nanoleaf Hexagons, feedback appreciated.

### Options

Common options are listed below. The Configuration tab includes descriptions and ranges.

| Configurable Options                   | Description                                                     |
| -------------------------------------- |:---------------------------------------------------------------:|
| output_mode                            | stream UDP or rest REST mode                                    |
| stream_fps                             | Number of UDP frames to send per second                         |
| stream_transition_time                 | Raw transition value written to each panel packet                    |
| render_on_startup                      | Turn Nanoleaf on to saved state on startup                      |
| global_brightness_value                | 0-100 set overrides default Nanoleaf integration brightness max |
| sync_global_state                      | Poll controller power, brightness and native effect       |
| global_sync_interval_seconds           | Seconds between controller polls              |
| brightness_multiplier_percent | Zone scaling from 0 to 100 percent |
| max_brightness_percent | Zone brightness cap from 0 to 100 percent |
| global_brightness_limit | Upper limit for controller brightness commands from the bridge |
| brightness_multiplier                  | 0-1 multiplier for how bright each zone can get                 |
| max_brightness                         | Integer cap, 1 means full, 2–100 percent, 101–255 raw                   |
| layout_preview_panel_radius_multiplier | Set distance for panel shapes in preview card                   |

For manual setup, adapt the following example and replace the panel IDs with your own.

```
nanoleaf_ip: 192.168.xxx.xxx
nanoleaf_token: TOKEN
mqtt_host: core-mosquitto
mqtt_port: 1883
mqtt_user: USERNAME
mqtt_password: PASSWORD
output_mode: stream
stream_fps: 25
stream_transition_time: 1
render_on_startup: false
global_brightness_value: 100
remember_effect_brightness: true
sync_global_state: false
global_sync_interval_seconds: 5
enable_bridge_effects: true
sparkle_effect_name: Framebuffer Sparkle
sparkle_interval_seconds: 1
sparkle_min_multiplier: 0.2
sparkle_max_multiplier: 1
sparkle_smoothing: 0.9
sparkle_blaze_speed: 0.25
sparkle_blaze_spatial_scale: 0.01
sparkle_blaze_secondary_amount: 0.35
enable_layout_preview: true
layout_preview_debounce_seconds: 0.25
layout_preview_padding: 53
layout_preview_panel_radius_multiplier: 0.5
layout_preview_min_panel_radius: 18
layout_preview_labels: true
layout_preview_background: "#101418"
layout_preview_stroke: "#d7dde5"
enable_painter_brush: true
painter_brush_name: Panel Painter Brush
painter_brush_default_brightness: 255
painter_brush_default_color: "#ffffff"
zones:
  - name: Top Row
    id: nanoleaf_top_row
    panels:
      - 13475
      - 27059
      - 63775
      - 62872
      - 7593
    brightness_multiplier_percent: 70
    max_brightness_percent: 100
  - name: Bottom Row
    id: nanoleaf_bottom_row
    panels:
      - 36421
      - 48544
      - 19012
      - 19960
    brightness_multiplier_percent: 70
    max_brightness_percent: 100
```

Please note this was created with the help of AI, my programming skills are not this good.
