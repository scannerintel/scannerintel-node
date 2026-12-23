# ScannerIntel Node

Receives one radio channel near you and streams it to the ScannerIntel network.

## What it can receive

Analog voice channels between about 24 and 1700 MHz: air traffic control, analog
fire/EMS and police dispatch, marine, rail and weather. It cannot decode digital
systems (P25, DMR) or anything encrypted, which includes most big-city police.

One node covers one channel at a time. The server picks it from your location.

## Requirements

- Raspberry Pi 3B+ or newer, or any Debian-based Linux machine
- RTL-SDR dongle. The RTL-SDR Blog V4 needs Debian 13 / Raspberry Pi OS "trixie"
  or newer, because older releases ship a driver that does not support it.
- An antenna suited to the channel. Aircraft-tracking (1090 MHz) antennas and
  filters block the voice channels this uses.

## Install

```bash
curl -sSL https://scannerintel.com/install | sudo bash
```

This installs the software, asks for your location, and starts the node. It also
starts by itself after a reboot.

```bash
journalctl -u scannerintel-node -f                 # watch the log
sudo bash /opt/scannerintel-node/update.sh         # update
```

When updating from version 1.0.0, run the update command twice. The first run
replaces the updater itself and stops partway.

## Checking the radio

Only one program can use a radio at a time, so stop the service first:

```bash
sudo systemctl stop scannerintel-node
sudo scannerintel-node --test          # check registration and the radio
sudo scannerintel-node --calibrate     # measure gain and squelch again
sudo systemctl start scannerintel-node
```

## Configuration

Settings are in `/etc/scannerintel/config.yml`. See `config.example.yml` for all of
them. Restart the service after a change.

- `node.device_index`: which radio to use, if you have more than one
- `node.bias_tee`: turn on only for an antenna amplifier that is powered through the cable
- `node.fixed_gain`, `node.fixed_squelch`: use these instead of the measured values

## Data use

The node sends a continuous stream, with silence when nobody is talking. Expect about
50 MB a day on a quiet channel and up to 400 MB on a busy one.

## Development

```bash
python3 -m unittest discover -s tests
```

The tests need Linux, `ffmpeg`, `python3-yaml` and `python3-requests`. They use a
stand-in for the radio, so no dongle is needed.

## License

MIT
