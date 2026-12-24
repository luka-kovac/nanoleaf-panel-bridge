# Bridge checks

Run these commands from the repository root in a Python 3.12 virtual environment.

```sh
python -m pip install -r nanoleaf-panel-bridge/requirements.txt PyYAML
python -m unittest discover -s tests -v
```

The unit tests use a simulated clock and replace the hardware and MQTT interfaces. The 250-command test measures publish calls and state saves over a simulated ten seconds, including the final flush.

## Local network check

```sh
python -m pip install mqttools==0.50.0
python tests/loopback.py
```

This starts an MQTT 5 broker, a simulated HTTP controller, a UDP receiver and a bridge subprocess on loopback with temporary state. It checks frame delivery, final colour, brightness restoration, OFF, native scene selection and shutdown. The printed first-frame time measures local software latency. Real Wi-Fi, the Shapes controller and Home Assistant add their own delays.

## Hardware checks

With two zones and an initially off light, test Pause on last light, Off, Last on state and a preset. Repeat a Last on state cycle with a scaled zone and compare its requested brightness with the individual panels. Check both an explicit stop and a sender disconnect. Select a native scene during a burst, then adjust its brightness without sending a new panel command. Finally, restart the broker and confirm that reconnecting leaves the current lighting unchanged.
