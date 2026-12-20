# FIITMeteo Protocol

A custom **binary UDP protocol** for battery-powered IoT weather sensors.
The project has a Python server, a tester that emulates the sensors, and a Wireshark Lua dissector.

It was built as a semester project for the *Computer and Communication Networks* (PKS) course at FIIT STU.

## Why binary?

The sensors run on batteries, so every byte they send costs energy.
The first version of the protocol used JSON. The final version packs every field into the
smallest number of bits it needs:

| Message | JSON | Binary |
|---|---|---|
| DATA (ThermoNode) | 147 B | **18 B** |
| DATA (WindSense) | 141 B | **16 B** |
| DATA (RainDetect) | 140 B | **16 B** |
| DATA (AirQuality) | 116 B | **17 B** |

That is about **8× less data** per measurement.

## Features

- Bit-level encoding of all messages (header + body + CRC-32)
- 4 sensor types: ThermoNode, WindSense, RainDetect, AirQuality
- Sensor registration with a random session token
- ACK for every DATA message, retransmission after a timeout
- CRC-32 integrity check: the server asks for a corrupted message again (RETRANSMIT)
- Duplicate detection by sequence number
- KEEPALIVE when a sensor is idle, session end after missed KEEPALIVEs
- REJECT with a reason: `INVALID_TOKEN`, `DUPLICATE_ID`, `UNKNOWN_SENSOR_TYPE`, `MALFORMED`
- Multithreaded server and tester with interactive menus
- Log files in the format `TIMESTAMP | TYPE | LEVEL | SOURCE | MESSAGE`
- Wireshark dissector that shows every field of the protocol

## Project structure

```
code/
├── binary_protocol.py   # encoder / decoder (BitWriter, BitReader, Codec)
├── server.py            # UDP server
├── tester.py            # emulates the sensors
└── fiitmeteo.lua        # Wireshark dissector
task/
├── PKS_ZADANIE26.pdf      # assignment (Slovak)
├── PKS_ZADANIE26_UKR.pdf  # assignment (Ukrainian translation)
├── PKS-template-2627.docx # documentation template (Word)
└── latex-template/        # documentation template (LaTeX / Typst)
doc.pdf                    # final project documentation (Slovak)
```

## Protocol

### Header (32 bits, in every message)

| Field | Bits | Description |
|---|---|---|
| type | 3 | message type |
| flags | 4 | reserved |
| sensor_type | 2 | 0 = ThermoNode, 1 = WindSense, 2 = RainDetect, 3 = AirQuality |
| sensor_num | 7 | sensor number (`T-01` → type 0, number 1) |
| seq | 16 | sequence number |

Every message ends with a **4-byte CRC-32**.

### Message types

| Code | Type | Body | Size |
|---|---|---|---|
| 0 | REGISTER | – | 8 B |
| 1 | ACK | token (32) + ack_for (16) | 14 B |
| 2 | REJECT | reject_for (16) + reason (2) | 11 B |
| 3 | DATA | token (32) + sensor values | 16–18 B |
| 4 | RETRANSMIT | retransmit_seq (16) | 10 B |
| 5 | KEEPALIVE | token (32) | 12 B |

### Value encoding

Each value is sent as an unsigned integer with only as many bits as its range needs:

```
encoded = round((value - minimum) * 10^decimals)
```

Example: temperature from -50.0 to 60.0 with 1 decimal → 0 to 1100 → **11 bits**.
`21.3 °C` is sent as `(21.3 + 50) * 10 = 713`.

## Running

Requirements: **Python 3.9+**, no external libraries.

```bash
cd code
python3 server.py    # start the server (default port 9000)
python3 tester.py    # in another terminal, start the sensor emulator
```

Both programs ask for an IP address and a port at start (press Enter for the default).
In the tester, choose `1` to register the default sensors (T-01, W-01, R-01, A-01).

### Tester menu

```
(1) register default sensors     (6) change server IP and port
(2) add sensor                   (7) send custom DATA values
(3) show sensors                 (8) corrupt the next DATA of a sensor
(4) DATA sending on/off          (9) end the session of a sensor
(5) console logs on/off          (0) exit
```

### Server menu

```
(1) show sensors
(2) console logs on/off
(3) don't ACK x DATA messages of a sensor   # to test retransmission
(0) exit
```

## Wireshark

1. Copy `fiitmeteo.lua` to the Personal Lua Plugins folder
   (*Wireshark → About Wireshark → Folders*).
2. *Analyze → Reload Lua Plugins*.
3. Capture UDP traffic on port 9000. Packets are shown as **FIITMeteo**.

## License

© 2026 Danylo Halytskyi. All rights reserved.

This code is published for portfolio purposes only.
Copying or reusing it, including for school assignments, is not permitted.
