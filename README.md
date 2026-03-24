# jieli-ota-linux

OTA firmware updater for JieLi Bluetooth audio chips (BR36 and compatible) on Linux.

Uses the JieLi RCSP (Remote Control & Settings Protocol) over Bluetooth Classic SPP to flash `.ufw` firmware files to the device wirelessly.

## Installation

### Prerequisites

- Python 3.8+
- BlueZ (Linux Bluetooth stack)
- `libbluetooth-dev` (for PyBluez)

### Setup

```bash
# Install system dependency
sudo apt install libbluetooth-dev

# Install Python dependencies
pip install -r requirements.txt
```

## Usage

```bash
# Flash firmware to a device
python3 jl_ota.py -m AA:BB:CC:DD:EE:FF path/to/update.ufw

# With verbose logging
python3 jl_ota.py -m AA:BB:CC:DD:EE:FF -v path/to/update.ufw

# Custom RFCOMM channel and block size
python3 jl_ota.py -m AA:BB:CC:DD:EE:FF -c 3 -b 256 path/to/update.ufw
```

### Finding the device MAC address

```bash
# Scan for nearby Bluetooth devices
hcitool scan

# Or for BLE devices
hcitool lescan
```

## Parameters

| Parameter | CLI flag | Config key | Default | Description |
|-----------|----------|------------|---------|-------------|
| MAC address | `-m` / `--mac` | — | (required) | Bluetooth MAC of the device |
| Firmware | positional | — | (required) | Path to .ufw file |
| RFCOMM channel | `-c` / `--channel` | `spp_channel` | 1 | SPP RFCOMM channel |
| Block size | `-b` / `--block-size` | `block_size` | 512 | OTA block size (bytes) |
| Timeout | `-t` / `--timeout` | `timeout` | 5.0 | Response timeout (seconds) |
| Transport | `--transport` | — | spp | `spp` or `ble` (BLE not yet implemented) |
| Verbose | `-v` / `--verbose` | `log_tags` | off | Enable all log output |

Parameters can also be set via environment variables with the same names (uppercase), or in `config/param.json`.

## Configuration Files

- `config/param.json` — Non-secret parameters (block size, timeout, log tags)
- `config/secret.json` — Secret parameters (currently unused)

## RCSP Protocol

The update flow consists of 7 steps:

| Step | OpCode | Description |
|------|--------|-------------|
| 1 | 0xE1 | Query device firmware info (offset, length) |
| 2 | 0xE2 | Check update eligibility (version, battery, PID/VID) |
| 3 | 0xE3 | Enter update mode (device stops normal operation) |
| 4 | 0xE8 | Notify total firmware size |
| 5 | 0xE5 | Send firmware blocks (loop until complete) |
| 6 | 0xE6 | Verify firmware integrity on device (CRC) |
| 7 | 0xE7 | Reboot device to apply update |

### Packet format

```
FE DC BA [OpCode] [Flags] [Length 2B BE] [Data...] EF
```

- Start tag: `FE DC BA`
- OpCode: 1 byte
- Flags: 1 byte (bit 0 = type: 0=command/1=response, bit 1 = response requested)
- Length: 2 bytes big-endian
- Data: variable
- End tag: `EF`

## Logs

- `logs/jl_ota.log` — Full session log (all tags)
- `logs/jl_ota.err.txt` — Errors only (cleared at each startup)

## Compatibility

Tested with:
- JieLi BR36 (AC700N) earphone/headset firmware

Should work with other JieLi chips that support RCSP OTA (BR25, BR30, BR34, etc.).

## License

This is free software: the user is free to do anything they want with it.
Developed by Franck LEFEVRE for K1 (https://k1info.com), helped by his team of kind and funny robots.
Please use this software only to do good things for people and things, making sure it never harms anything or anyone.
