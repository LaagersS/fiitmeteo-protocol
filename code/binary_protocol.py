import zlib

MESSAGE_TYPES = ["REGISTER", "ACK", "REJECT", "DATA", "RETRANSMIT", "KEEPALIVE"]  # index - number that is sent: REGISTER = 0, ACK = 1, ... (3 bits)
SENSOR_TYPES = ["ThermoNode", "WindSense", "RainDetect", "AirQuality"] # full names of sensor types. index - code that is sent (2 bits)
ID_PREFIXES = ["T", "W", "R", "A"] # first letter of sensor_id (T-01). same order as SENSOR_TYPES: 0 = ThermoNode = T
REASONS = ["INVALID_TOKEN", "DUPLICATE_ID", "UNKNOWN_SENSOR_TYPE", "MALFORMED"] # 2 bits

TYPE_BITS = 3 # message type
FLAG_BITS = 4  # 4 flags
SENSOR_TYPE_BITS = 2  # sensor type
SENSOR_NUM_BITS = 7  # sensor number (max 127)
SEQ_BITS = 16  # seq and ack_for / reject_for / retransmit_seq (max 65535)
TOKEN_BITS = 32 # token - 8 hex chars x 4 bits
REASON_BITS = 2 # REJECT reason
CRC_SIZE = 4  # bytes, CRC-32 at the end of every message

SENSOR_PARAMS = {
    "ThermoNode": [
        ("temperature", -50.0, 60.0, 1),
        ("humidity", 0.0, 100.0, 1),
        ("dew_point", -50.0, 60.0, 1),
        ("pressure", 800.00, 1100.00, 2),
    ],
    "WindSense": [
        ("wind_speed", 0.0, 50.0, 1),
        ("wind_gust", 0.0, 70.0, 1),
        ("wind_direction", 0, 359, 0),
        ("turbulence", 0.0, 1.0, 1),
    ],
    "RainDetect": [
        ("rainfall", 0.0, 500.0, 1),
        ("soil_moisture", 0.0, 100.0, 1),
        ("flood_risk", 0, 3, 0),
        ("rain_duration", 0, 60, 0),
    ],
    "AirQuality": [
        ("co2", 300, 5000, 0),
        ("ozone", 0.0, 500.0, 1),
        ("air_quality_index", 0, 500, 0),
    ],
}


# numbers to bites
class BitWriter:
    def __init__(self):
        self.bits = ""  # for example 011 + 0000 + ...

    # adds the number size bits to the end: add(1, 7) => 0000001
    def add(self, number, size):
        if number < 0 or number >= 2 ** size:
            raise ValueError(f"{number} does not fit in {size} bits")
        self.bits += format(number, f"0{size}b") # b - binary, 0 - add zeros on left

    # 0110... => bytes, zeros at the end up to a full byte
    def to_bytes(self):
        while len(self.bits) % 8 != 0:
            self.bits += "0"
        number = int(self.bits, 2)  # text => number
        size = len(self.bits) // 8  # how many bytes
        return number.to_bytes(size, "big")  # number => bytes


# bites to numbers
class BitReader:
    def __init__(self, data):
        number = int.from_bytes(data, "big")  # bytes => number
        length = len(data) * 8  # how many bits came
        self.bits = format(number, f"0{length}b")  # number => text of 0/1

        self.position = 0  # where next number starts
        self.left = len(self.bits)  # bits that are not read yet

    # takes the next number of given size: "011" => 3
    def take(self, size):
        if size > self.left:
            raise ValueError("message is too short")
        piece = self.bits[self.position:self.position + size]
        self.position += size
        self.left -= size
        return int(piece, 2) # text => number


class Codec:

    # T-01 => (0, 1)
    @staticmethod
    def split_id(sensor_id):
        prefix = sensor_id[:2]  # T-01 => T-
        if len(sensor_id) != 4 or prefix[0] not in ID_PREFIXES or prefix[1] != "-":
            raise ValueError(f"bad sensor_id {sensor_id}")
        sensor_type = ID_PREFIXES.index(prefix[0])  # T => 0
        number = int(sensor_id[2:])  # 01 => 1
        return sensor_type, number

    # (0, 1) => T-01
    @staticmethod
    def join_id(sensor_type, number):
        return f"{ID_PREFIXES[sensor_type]}-{number:02d}"

    # 21.3 => 713 (value - minimum, without the decimal point)
    @staticmethod
    def value_to_int(value, minimum, decimals):
        return round((value - minimum) * 10 ** decimals) # move the range to start at 0, remove the decimal point, round

    # 713 -> 21.3
    @staticmethod
    def int_to_value(number, minimum, decimals):
        if decimals == 0:
            return int(minimum + number)
        return round(minimum + number / 10 ** decimals, decimals)

    # how many bits a value needs: the biggest number written in binary
    @staticmethod
    def value_bits(minimum, maximum, decimals):
        biggest = Codec.value_to_int(maximum, minimum, decimals)  # 60.0 => 1100 (biggest number we can send)
        bits = biggest.bit_length()  # 1100 = 10001001100 => 11 digits
        return bits

    # dict -> bytes (header + body + CRC-32)
    @staticmethod
    def encode(message):
        writer = BitWriter()
        message_type = message["type"]
        sensor_type, number = Codec.split_id(message["sensor_id"])

        # header, 32 bits
        # {"type":"DATA", "sensor_id":"T-01", "seq":2} => 011 0000 00 0000001 0000000000000010
        writer.add(MESSAGE_TYPES.index(message_type), TYPE_BITS)
        writer.add(0, FLAG_BITS)  # flags: not used
        writer.add(sensor_type, SENSOR_TYPE_BITS)
        writer.add(number, SENSOR_NUM_BITS)
        writer.add(message["seq"], SEQ_BITS)

        # {"type":"ACK", "seq":101, "sensor_id":"T-01", "token":"9f3a1c2e", "ack_for":1}
        if message_type == "ACK":
            writer.add(int(message["token"], 16), TOKEN_BITS)
            writer.add(message["ack_for"], SEQ_BITS)
        # {"type":"REJECT", "seq":103, "sensor_id":"T-01", "reject_for":9, "reason":"INVALID_TOKEN"}
        elif message_type == "REJECT":
            writer.add(message["reject_for"], SEQ_BITS)
            writer.add(REASONS.index(message["reason"]), REASON_BITS)
        # {"type":"DATA", "seq":2, "sensor_id":"T-01", "token":"9f3a1c2e", "temperature":21.3, "humidity":55.4, "dew_point":11.9, "pressure":1013.25}
        elif message_type == "DATA":
            writer.add(int(message["token"], 16), TOKEN_BITS)
            for name, minimum, maximum, decimals in SENSOR_PARAMS[SENSOR_TYPES[sensor_type]]:
                number = Codec.value_to_int(message[name], minimum, decimals)
                writer.add(number, Codec.value_bits(minimum, maximum, decimals))
        # RETRANSMIT: {"retransmit_seq": 3}
        elif message_type == "RETRANSMIT":
            writer.add(message["retransmit_seq"], SEQ_BITS)
        # KEEPALIVE: {"token": "9f3a1c2e"}
        elif message_type == "KEEPALIVE":
            writer.add(int(message["token"], 16), TOKEN_BITS)

        data = writer.to_bytes()  # header + body as bytes
        crc = zlib.crc32(data)  # CRC-32 of these bytes, one number
        crc_bytes = crc.to_bytes(CRC_SIZE, "big")  # number => 4 bytes
        return data + crc_bytes

    # True if the CRC at the end is right
    @staticmethod
    def crc_ok(data):
        if len(data) <= CRC_SIZE:
            return False
        body = data[:-CRC_SIZE]
        crc_bytes = data[-CRC_SIZE:]  # CRC from the sender
        received_crc = int.from_bytes(crc_bytes, "big")  # 4 bytes => number
        computed_crc = zlib.crc32(body)  # we compute CRC again from what we got
        return computed_crc == received_crc

    # bytes => dict (CRC is not checked here, use crc_ok)
    @staticmethod
    def decode(data):
        reader = BitReader(data[:-CRC_SIZE]) # without crc

        # header, 32 bits
        # 011 0000 00 0000001 0000000000000010 => {"type":"DATA", "sensor_id":"T-01", "seq":2}
        type_code = reader.take(TYPE_BITS)
        if type_code >= len(MESSAGE_TYPES):
            raise ValueError(f"unknown type {type_code}")
        reader.take(FLAG_BITS)  # flags: not used
        sensor_type = reader.take(SENSOR_TYPE_BITS)
        number = reader.take(SENSOR_NUM_BITS)
        message_type = MESSAGE_TYPES[type_code]
        message = {
            "type": message_type,
            "seq": reader.take(SEQ_BITS),
            "sensor_id": Codec.join_id(sensor_type, number),
        }

        # body
        if message_type == "REGISTER":
            message["sensor_type"] = SENSOR_TYPES[sensor_type]
        # ACK: token 32 | ack_for 16 => {"token":"9f3a1c2e", "ack_for":1}
        elif message_type == "ACK":
            message["token"] = format(reader.take(TOKEN_BITS), "08x") # number => 8 hex chars
            message["ack_for"] = reader.take(SEQ_BITS)
        # REJECT: reject_for 16 | reason 2 => {"reject_for":9, "reason":"INVALID_TOKEN"}
        elif message_type == "REJECT":
            message["reject_for"] = reader.take(SEQ_BITS)
            message["reason"] = REASONS[reader.take(REASON_BITS)]
        # DATA: token 32 | values => {"token":"9f3a1c2e", "temperature":21.3, "humidity":55.4, ...}
        elif message_type == "DATA":
            message["token"] = format(reader.take(TOKEN_BITS), "08x") # number => 8 hex chars
            for name, minimum, maximum, decimals in SENSOR_PARAMS[SENSOR_TYPES[sensor_type]]:
                number = reader.take(Codec.value_bits(minimum, maximum, decimals))
                message[name] = Codec.int_to_value(number, minimum, decimals)
        # RETRANSMIT: retransmit_seq 16 => {"retransmit_seq":3}
        elif message_type == "RETRANSMIT":
            message["retransmit_seq"] = reader.take(SEQ_BITS)
        # KEEPALIVE: token 32 => {"token":"9f3a1c2e"}
        elif message_type == "KEEPALIVE":
            message["token"] = format(reader.take(TOKEN_BITS), "08x")

        if reader.left >= 8:
            raise ValueError("message is too long")
        return message
