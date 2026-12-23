# ScannerIntel Node

Receives radio near you and sends it to the ScannerIntel network.

## What it can receive

Each node does one of two things. The installer asks which one, and you can change it
later with `sudo scannerintel-node --setup`.

**One analog channel**, between about 24 and 1700 MHz: air traffic control, analog
fire/EMS and police dispatch, marine, rail and weather. The server picks the channel
from your location.

**A P25 radio system**, the digital network that police, fire and EMS share in many
counties. You pick the system from a list, or add yours. The node finds the tower it
receives best and uploads finished calls.

It cannot hear encrypted channels, which includes most big-city police, and it does not
support DMR or other digital systems.

## Requirements

- Raspberry Pi 3B+ or newer, or any Debian-based Linux machine. P25 needs a Raspberry
  Pi 4 or newer with a 64-bit system, 3 GB of free space and the official power supply.
- RTL-SDR dongle. The RTL-SDR Blog V4 needs Debian 13 / Raspberry Pi OS "trixie"
  or newer, because older releases ship a driver that does not support it.
- An antenna suited to the channel. Aircraft-tracking (1090 MHz) antennas and
  filters block the voice channels this uses.

## Install

```bash
curl -sSL https://scannerintel.com/install | sudo bash
```

This installs the software, asks for your location and what to receive, and starts the
node. It also starts by itself after a reboot.

```bash
journalctl -u scannerintel-node -f                 # watch the log
sudo bash /opt/scannerintel-node/update.sh         # update
```

When updating from version 1.0.0 or 1.1.0, run the update command twice. The first run
replaces the updater, the second one adds the files for P25.

## P25 mode

```bash
sudo scannerintel-node --setup                     # choose a radio system, or go back to analog
sudo scannerintel-node --test                      # what the node receives right now
journalctl -u scannerintel-p25 -n 50               # messages about the decoder
```

- [Trunk Recorder](https://github.com/TrunkRecorder/trunk-recorder) does the decoding. It
  runs in Docker, which the setup installs if needed. It has no network access and can
  only use the dongle that this node uses.
- After a start, finding the best tower takes a few minutes.
- One dongle covers 2.2 MHz. If a tower uses channels further apart, some calls are
  missed. The node moves to where most calls are, and "My Node" on the website lists the
  channels it cannot cover.
- Encrypted calls are never uploaded. From talkgroups (channels) that ScannerIntel has
  not decided on, it keeps a few sample calls for a day, to find out what they are.
- A system that you add yourself is used after ScannerIntel has confirmed it.
- Listening to police radio is not allowed everywhere. Check the rules where you live.

## Checking the radio in analog mode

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
- `node.fixed_gain`, `node.fixed_squelch`: use these instead of the measured values.
  P25 mode has no squelch
- `radio`: analog or P25. Let `sudo scannerintel-node --setup` write this

## Data use

In analog mode the node sends a continuous stream, with silence when nobody is talking.
Expect about 50 MB a day on a quiet channel and up to 400 MB on a busy one.

In P25 mode it sends only the calls, at about 10 MB per hour of talking.

## Development

```bash
python3 -m unittest discover -s tests
```

The tests need Linux, `ffmpeg`, `python3-yaml` and `python3-requests`. They use a
stand-in for the radio, so no dongle is needed.

## License

MIT
