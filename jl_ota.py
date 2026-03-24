#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# This is free software: the user is free to do anything they want with it.
# It was developed by Franck LEFEVRE for the company K1 (https://k1info.com),
# helped by his team of kind and funny robots. Please always use the great
# power of this software only to do good things for people and things,
# making sure that it never harms anything or anyone.
#
# jl_ota.py — JieLi RCSP OTA firmware updater for Linux
#
# Flashes .ufw firmware files to JieLi BR36 (and compatible) Bluetooth
# headsets using the RCSP protocol over SPP (Bluetooth Classic RFCOMM).
#
# 2026-03-24: Initial creation based on RCSP protocol analysis from the
#   JieLi BR36 SDK (apps/common/third_party_profile/jieli/JL_rcsp/).
#   Implements the 7-step OTA update flow:
#   E1 (get info) → E2 (check eligibility) → E3 (enter update mode) →
#   E8 (notify size) → E5 (send blocks) → E6 (verify) → E7 (reboot).

import sys
import os
import time
import struct
import argparse
import json
import logging
from datetime import datetime

# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------
VERSION = "0.0.1"

# ---------------------------------------------------------------------------
# Logging setup — routed through a single function per CLAUDE.md rules
# ---------------------------------------------------------------------------
LOG_TAGS_ENABLED = set()  # Populated from config

def log_msg(tag, event_id, message):
    """Central logging function. All log output goes through here.
    Each line is prefixed with a timestamp and a [TAG] for filtering.
    Event IDs allow quick location of the log source in code."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"{timestamp} [{tag}] ({event_id:04d}) {message}"
    if not LOG_TAGS_ENABLED or tag in LOG_TAGS_ENABLED:
        print(line)
    # Always write to log file
    try:
        with open(os.path.join("logs", "jl_ota.log"), "a") as f:
            f.write(line + "\n")
    except OSError:
        pass

def log_error(event_id, message):
    """Log an error — always displayed."""
    log_msg("ERROR", event_id, message)
    try:
        with open(os.path.join("logs", "jl_ota.err.txt"), "a") as f:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            f.write(f"{timestamp} ({event_id:04d}) {message}\n")
    except OSError:
        pass

# ---------------------------------------------------------------------------
# RCSP Protocol constants
# ---------------------------------------------------------------------------

# Packet framing
RCSP_START_TAG = bytes([0xFE, 0xDC, 0xBA])
RCSP_END_TAG   = bytes([0xEF])

# OpCodes for OTA update
RCSP_CMD_GET_DEVICE_UPDATE_FILE_INFO  = 0xE1
RCSP_CMD_INQUIRE_IF_CAN_UPDATE       = 0xE2
RCSP_CMD_ENTER_UPDATE_MODE           = 0xE3
RCSP_CMD_EXIT_UPDATE_MODE            = 0xE4
RCSP_CMD_SEND_FW_UPDATE_BLOCK        = 0xE5
RCSP_CMD_GET_REFRESH_FW_STATUS       = 0xE6
RCSP_CMD_SET_DEVICE_REBOOT           = 0xE7
RCSP_CMD_NOTIFY_UPDATE_CONTENT_SIZE  = 0xE8

# Response status
RCSP_STATUS_SUCCESS       = 0x00
RCSP_STATUS_FAIL          = 0x01
RCSP_STATUS_UNKNOWN_CMD   = 0x02
RCSP_STATUS_BUSY          = 0x03
RCSP_STATUS_NO_RESPONSE   = 0x04
RCSP_STATUS_CRC_ERR       = 0x05
RCSP_STATUS_ALL_CRC_ERR   = 0x06
RCSP_STATUS_PARAM_ERR     = 0x07

RCSP_STATUS_NAMES = {
    0x00: "SUCCESS",
    0x01: "FAIL",
    0x02: "UNKNOWN_CMD",
    0x03: "BUSY",
    0x04: "NO_RESPONSE",
    0x05: "CRC_ERR",
    0x06: "ALL_DATA_CRC_ERR",
    0x07: "PARAM_ERR",
}

# Header flags
RCSP_FLAG_RESPONSE_REQUEST = 0x02  # Bit 1: request a response
RCSP_FLAG_TYPE_COMMAND     = 0x00  # Bit 0: command
RCSP_FLAG_TYPE_RESPONSE    = 0x01  # Bit 0: response

# Block transfer
DEFAULT_BLOCK_SIZE = 512  # Bytes per OTA block (configurable)
DEFAULT_TIMEOUT    = 5.0  # Seconds to wait for response


# ---------------------------------------------------------------------------
# RCSP Packet builder / parser
# ---------------------------------------------------------------------------

def rcsp_build_packet(opcode, data=b"", request_response=True):
    """Build an RCSP protocol packet.

    Format: START_TAG(3) + HEADER(2) + LENGTH(2 BE) + DATA(n) + END_TAG(1)
    Header byte 0: opcode
    Header byte 1: flags (bit0=type, bit1=response_request)
    """
    flags = RCSP_FLAG_TYPE_COMMAND
    if request_response:
        flags |= RCSP_FLAG_RESPONSE_REQUEST
    header = bytes([opcode, flags])
    length = struct.pack(">H", len(data))
    packet = RCSP_START_TAG + header + length + data + RCSP_END_TAG
    return packet


def rcsp_parse_response(raw):
    """Parse an RCSP response packet. Returns (opcode, status, data) or None."""
    # Find start tag
    idx = raw.find(RCSP_START_TAG)
    if idx < 0:
        return None
    idx += len(RCSP_START_TAG)

    if len(raw) < idx + 4:  # Need at least header(2) + length(2)
        return None

    opcode = raw[idx]
    flags  = raw[idx + 1]
    length = struct.unpack(">H", raw[idx + 2:idx + 4])[0]
    idx += 4

    if len(raw) < idx + length + 1:  # data + end tag
        return None

    data = raw[idx:idx + length]
    end  = raw[idx + length]

    if end != RCSP_END_TAG[0]:
        log_error(1010, f"Bad end tag: 0x{end:02x}")
        return None

    # First byte of data in a response is typically the status
    status = data[0] if len(data) > 0 else 0xFF
    payload = data[1:] if len(data) > 1 else b""

    return (opcode, status, payload)


# ---------------------------------------------------------------------------
# Transport abstraction
# ---------------------------------------------------------------------------

class SPPTransport:
    """Bluetooth Classic SPP (RFCOMM) transport using PyBluez."""

    def __init__(self, mac_address, channel=1):
        self.mac = mac_address
        self.channel = channel
        self.sock = None

    def connect(self):
        try:
            import bluetooth
        except ImportError:
            log_error(1020, "PyBluez not installed. Run: pip install pybluez")
            raise SystemExit(1)

        log_msg("SPP", 1021, f"Connecting to {self.mac} channel {self.channel}...")
        self.sock = bluetooth.BluetoothSocket(bluetooth.RFCOMM)
        self.sock.connect((self.mac, self.channel))
        self.sock.settimeout(DEFAULT_TIMEOUT)
        log_msg("SPP", 1022, "Connected.")

    def send(self, data):
        if self.sock:
            self.sock.send(data)

    def receive(self, size=1024, timeout=None):
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            return self.sock.recv(size)
        except Exception as e:
            log_error(1025, f"Receive error: {e}")
            return b""

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None
            log_msg("SPP", 1029, "Disconnected.")


class BLETransport:
    """BLE GATT transport using bleak (placeholder for future implementation)."""

    JIELI_SERVICE_UUID = "0000ae00-0000-1000-8000-00805f9b34fb"
    WRITE_CHAR_UUID    = "0000ae01-0000-1000-8000-00805f9b34fb"
    NOTIFY_CHAR_UUID   = "0000ae02-0000-1000-8000-00805f9b34fb"

    def __init__(self, mac_address):
        self.mac = mac_address
        log_error(1030, "BLE transport not yet implemented. Use SPP.")
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# OTA Update engine
# ---------------------------------------------------------------------------

class JieliOTAUpdater:
    """Implements the RCSP OTA update flow."""

    def __init__(self, transport, firmware_path, block_size=DEFAULT_BLOCK_SIZE):
        self.transport = transport
        self.firmware_path = firmware_path
        self.block_size = block_size
        self.firmware_data = None
        self.firmware_size = 0

    def load_firmware(self):
        """Load .ufw firmware file into memory."""
        if not os.path.exists(self.firmware_path):
            log_error(2001, f"Firmware file not found: {self.firmware_path}")
            return False

        with open(self.firmware_path, "rb") as f:
            self.firmware_data = f.read()
        self.firmware_size = len(self.firmware_data)
        log_msg("OTA", 2002, f"Loaded firmware: {self.firmware_path} ({self.firmware_size} bytes)")
        return True

    def send_command(self, opcode, data=b"", timeout=DEFAULT_TIMEOUT):
        """Send an RCSP command and wait for the response."""
        packet = rcsp_build_packet(opcode, data)
        opname = f"0x{opcode:02X}"
        log_msg("OTA", 2010, f"Sending CMD {opname} ({len(data)} bytes payload)")

        self.transport.send(packet)
        raw = self.transport.receive(1024, timeout=timeout)

        if not raw:
            log_error(2011, f"No response for CMD {opname} (timeout={timeout}s)")
            return None

        result = rcsp_parse_response(raw)
        if result is None:
            log_error(2012, f"Failed to parse response for CMD {opname}")
            log_msg("DEBUG", 2013, f"Raw: {raw.hex()}")
            return None

        resp_opcode, status, payload = result
        status_name = RCSP_STATUS_NAMES.get(status, f"0x{status:02X}")
        log_msg("OTA", 2014, f"Response CMD 0x{resp_opcode:02X} status={status_name} "
                              f"payload={payload.hex() if payload else '(empty)'}")
        return result

    def step1_get_device_info(self):
        """E1: Get device firmware info (offset, length)."""
        log_msg("OTA", 2100, "Step 1/7: GET_DEVICE_UPDATE_FILE_INFO")
        result = self.send_command(RCSP_CMD_GET_DEVICE_UPDATE_FILE_INFO)
        if result is None:
            return False
        opcode, status, payload = result
        if status != RCSP_STATUS_SUCCESS:
            log_error(2101, f"Device info query failed: {RCSP_STATUS_NAMES.get(status, '?')}")
            return False
        if len(payload) >= 6:
            offset = struct.unpack(">I", payload[0:4])[0]
            length = struct.unpack(">H", payload[4:6])[0]
            log_msg("OTA", 2102, f"Device reports: offset={offset}, length={length}")
        return True

    def step2_check_eligibility(self):
        """E2: Check if device can be updated."""
        log_msg("OTA", 2200, "Step 2/7: INQUIRE_IF_CAN_UPDATE")
        result = self.send_command(RCSP_CMD_INQUIRE_IF_CAN_UPDATE)
        if result is None:
            return False
        opcode, status, payload = result
        if status != RCSP_STATUS_SUCCESS:
            log_error(2201, f"Device not eligible for update: {RCSP_STATUS_NAMES.get(status, '?')}")
            return False
        log_msg("OTA", 2202, "Device is eligible for update.")
        return True

    def step3_enter_update_mode(self):
        """E3: Enter update mode."""
        log_msg("OTA", 2300, "Step 3/7: ENTER_UPDATE_MODE")
        result = self.send_command(RCSP_CMD_ENTER_UPDATE_MODE)
        if result is None:
            return False
        opcode, status, payload = result
        if status != RCSP_STATUS_SUCCESS:
            log_error(2301, f"Failed to enter update mode: {RCSP_STATUS_NAMES.get(status, '?')}")
            return False
        log_msg("OTA", 2302, "Device entered update mode.")
        return True

    def step4_notify_size(self):
        """E8: Notify total firmware size."""
        log_msg("OTA", 2400, "Step 4/7: NOTIFY_UPDATE_CONTENT_SIZE")
        data = struct.pack(">I", self.firmware_size)
        result = self.send_command(RCSP_CMD_NOTIFY_UPDATE_CONTENT_SIZE, data)
        if result is None:
            return False
        opcode, status, payload = result
        if status != RCSP_STATUS_SUCCESS:
            log_error(2401, f"Size notification failed: {RCSP_STATUS_NAMES.get(status, '?')}")
            return False
        log_msg("OTA", 2402, f"Size notified: {self.firmware_size} bytes.")
        return True

    def step5_send_firmware(self):
        """E5: Send firmware data in blocks."""
        log_msg("OTA", 2500, f"Step 5/7: SEND_FW_UPDATE_BLOCK ({self.firmware_size} bytes, "
                              f"block_size={self.block_size})")
        offset = 0
        total_blocks = (self.firmware_size + self.block_size - 1) // self.block_size
        block_num = 0

        while offset < self.firmware_size:
            remaining = self.firmware_size - offset
            chunk_size = min(self.block_size, remaining)
            chunk = self.firmware_data[offset:offset + chunk_size]

            # Payload: offset(4 BE) + length(2 BE) + data
            header = struct.pack(">IH", offset, chunk_size)
            payload = header + chunk

            block_num += 1
            if block_num % 50 == 1 or block_num == total_blocks:
                pct = (offset + chunk_size) * 100 // self.firmware_size
                log_msg("OTA", 2501, f"Block {block_num}/{total_blocks} "
                                      f"offset={offset} size={chunk_size} ({pct}%)")

            result = self.send_command(RCSP_CMD_SEND_FW_UPDATE_BLOCK, payload,
                                        timeout=10.0)
            if result is None:
                log_error(2502, f"Block {block_num} transfer failed at offset {offset}")
                return False

            opcode, status, resp_payload = result
            if status != RCSP_STATUS_SUCCESS:
                log_error(2503, f"Block {block_num} rejected: "
                                f"{RCSP_STATUS_NAMES.get(status, '?')}")
                return False

            offset += chunk_size

        log_msg("OTA", 2504, f"All {total_blocks} blocks sent successfully.")
        return True

    def step6_verify(self):
        """E6: Verify firmware was received correctly."""
        log_msg("OTA", 2600, "Step 6/7: GET_REFRESH_FW_STATUS")
        result = self.send_command(RCSP_CMD_GET_REFRESH_FW_STATUS, timeout=30.0)
        if result is None:
            return False
        opcode, status, payload = result
        if status != RCSP_STATUS_SUCCESS:
            log_error(2601, f"Verification failed: {RCSP_STATUS_NAMES.get(status, '?')}")
            return False
        log_msg("OTA", 2602, "Firmware verified successfully on device.")
        return True

    def step7_reboot(self):
        """E7: Reboot the device to apply update."""
        log_msg("OTA", 2700, "Step 7/7: SET_DEVICE_REBOOT")
        result = self.send_command(RCSP_CMD_SET_DEVICE_REBOOT, timeout=5.0)
        # Device may disconnect before responding — that's OK
        if result is not None:
            opcode, status, payload = result
            log_msg("OTA", 2701, f"Reboot response: {RCSP_STATUS_NAMES.get(status, '?')}")
        else:
            log_msg("OTA", 2702, "No reboot response (device probably rebooting). Normal.")
        log_msg("OTA", 2703, "Update complete. Device is rebooting.")
        return True

    def run(self):
        """Execute the full OTA update sequence."""
        log_msg("OTA", 2000, "=" * 50)
        log_msg("OTA", 2000, f"JieLi OTA Updater v{VERSION}")
        log_msg("OTA", 2000, f"Firmware: {self.firmware_path}")
        log_msg("OTA", 2000, "=" * 50)

        if not self.load_firmware():
            return False

        steps = [
            self.step1_get_device_info,
            self.step2_check_eligibility,
            self.step3_enter_update_mode,
            self.step4_notify_size,
            self.step5_send_firmware,
            self.step6_verify,
            self.step7_reboot,
        ]

        for step_fn in steps:
            if not step_fn():
                log_error(2900, f"Update ABORTED at {step_fn.__name__}")
                # Try to exit update mode gracefully
                try:
                    self.send_command(RCSP_CMD_EXIT_UPDATE_MODE, timeout=2.0)
                except Exception:
                    pass
                return False

        return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def load_config():
    """Load configuration from config/param.json."""
    config = {
        "version": VERSION,
        "block_size": DEFAULT_BLOCK_SIZE,
        "timeout": DEFAULT_TIMEOUT,
        "log_tags": [],
        "spp_channel": 1,
    }
    config_path = os.path.join("config", "param.json")
    if os.path.exists(config_path):
        try:
            with open(config_path) as f:
                user_cfg = json.load(f)
            config.update(user_cfg)
        except Exception as e:
            log_error(3001, f"Failed to load {config_path}: {e}")
    return config


def main():
    config = load_config()

    parser = argparse.ArgumentParser(
        description=f"JieLi RCSP OTA Firmware Updater v{config['version']}",
        epilog="Example: jl_ota.py -m AA:BB:CC:DD:EE:FF firmware.ufw"
    )
    parser.add_argument("firmware", help="Path to .ufw firmware file")
    parser.add_argument("-m", "--mac", required=True,
                        help="Bluetooth MAC address of the device")
    parser.add_argument("-c", "--channel", type=int,
                        default=config.get("spp_channel", 1),
                        help="SPP RFCOMM channel (default: %(default)s)")
    parser.add_argument("-b", "--block-size", type=int,
                        default=config.get("block_size", DEFAULT_BLOCK_SIZE),
                        help="OTA block size in bytes (default: %(default)s)")
    parser.add_argument("-t", "--timeout", type=float,
                        default=config.get("timeout", DEFAULT_TIMEOUT),
                        help="Response timeout in seconds (default: %(default)s)")
    parser.add_argument("--transport", choices=["spp", "ble"], default="spp",
                        help="Transport type (default: spp)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Enable all log tags")

    args = parser.parse_args()

    # Setup logging
    os.makedirs("logs", exist_ok=True)
    # Clear error log on startup
    err_path = os.path.join("logs", "jl_ota.err.txt")
    with open(err_path, "w") as f:
        f.write("")

    global LOG_TAGS_ENABLED, DEFAULT_TIMEOUT
    if args.verbose:
        LOG_TAGS_ENABLED = set()  # Empty = all enabled
    elif config.get("log_tags"):
        LOG_TAGS_ENABLED = set(config["log_tags"])

    DEFAULT_TIMEOUT = args.timeout

    log_msg("INIT", 3010, f"JieLi OTA Updater v{config['version']}")
    log_msg("INIT", 3011, f"Device: {args.mac}, Transport: {args.transport}, "
                           f"Channel: {args.channel}")

    # Create transport
    if args.transport == "spp":
        transport = SPPTransport(args.mac, args.channel)
    else:
        transport = BLETransport(args.mac)

    # Connect
    try:
        transport.connect()
    except Exception as e:
        log_error(3020, f"Connection failed: {e}")
        return 1

    # Run update
    updater = JieliOTAUpdater(transport, args.firmware, args.block_size)
    try:
        success = updater.run()
    except KeyboardInterrupt:
        log_msg("OTA", 3030, "Interrupted by user.")
        try:
            updater.send_command(RCSP_CMD_EXIT_UPDATE_MODE, timeout=2.0)
        except Exception:
            pass
        success = False
    except Exception as e:
        log_error(3031, f"Unexpected error: {e}")
        success = False
    finally:
        transport.close()

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
