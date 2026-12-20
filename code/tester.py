import ipaddress
import json
import random
import socket
import threading
import time
from datetime import datetime, timezone

from binary_protocol import Codec, SENSOR_PARAMS

SERVER_IP = "127.0.0.1" # server IP address (127.0.0.1 = this PC)
SERVER_PORT = 9000 # server port
TESTER_PORT = 0 # 0 = the OS chooses a free port
LOG_FILE = "tester.log"
SOURCE = "TESTER"

BUFFER_SIZE = 2048 # max size of one received datagram in bytes

RESPONSE_TIMEOUT = 3 # seconds to wait for the server's answer
SESSION_TIMEOUT = 30 # seconds without any message from the server before the session ends
SOCKET_TIMEOUT = 1 # recvfrom() returns every second, so the thread can stop
MAX_SENDS = 3 # 1 original send + 2 retransmissions
DATA_INTERVAL = 10 # seconds between automatic DATA messages
TIMER_STEP = 0.5 # how often the timer thread checks the sensors
CORRUPT_BYTE = 8 # UAT 3: first byte of the values in DATA (header 4 B + token 4 B)

# log line: TIMESTAMP | TYPE | LEVEL | SOURCE | MESSAGE
class Logger:
    def __init__(self, file_name, console=False):
        self.file_name = file_name
        self.console = console
        self.lock = threading.Lock()

    # current UTC time with milliseconds, for example: 2026-11-20T09:12:03.456Z
    def timestamp(self):
        now = datetime.now(timezone.utc)
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    # builds one log line, appends it to the file and prints it if console is on
    def log(self, log_type, level, source, text):
        line = f"{self.timestamp()} | {log_type} | {level} | {source} | {text}"
        with self.lock:
            with open(self.file_name, "a", encoding="utf-8") as file:
                file.write(line + "\n")
            if self.console:
                print(line)

    # local event (start, error, SENSOR IDLE)
    def system(self, level, source, text):
        self.log("SYSTEM", level, source, text)

    # sent or received protocol message (full content)
    def message(self, level, source, text):
        self.log("MESSAGE", level, source, text)

# one measured value: name, range, decimals
class Param:
    def __init__(self, name, minimum, maximum, decimals):
        self.name = name
        self.minimum = minimum
        self.maximum = maximum
        self.decimals = decimals

    # random value in the range, rounded to the right number of decimals
    def random_value(self):
        value = random.uniform(self.minimum, self.maximum)
        if self.decimals == 0:
            return int(round(value))
        return round(value, self.decimals)

    # сhecks user input
    def parse(self, text):
        try:
            value = float(text)
        except ValueError:
            raise ValueError("must be a number")
        if not self.minimum <= value <= self.maximum:
            raise ValueError(f"must be from {self.minimum} to {self.maximum}")
        if self.decimals == 0:
            if value != int(value):
                raise ValueError("must be an integer")
            return int(value)
        return round(value, self.decimals)

# list of Param for one sensor type, from SENSOR_PARAMS in binary_protocol.py
def make_params(type_name):
    params = []
    for name, minimum, maximum, decimals in SENSOR_PARAMS[type_name]:
        params.append(Param(name, minimum, maximum, decimals))
    return params

# base class, child classes set the type and parameters
class Sensor:
    TYPE_NAME = ""
    ID_PREFIX = ""
    PARAMS = []

    def __init__(self, number):
        self.sensor_id = f"{self.ID_PREFIX}-{number:02d}"
        self.seq = 0
        self.token = None
        self.register_seq = None  # seq of REGISTER, to find its ACK
        self.sending_enabled = False  # auto DATA on or off
        self.next_data_time = 0
        self.pending = None  # DATA that waits for ACK
        self.custom_values = None
        self.corrupt_next = False  # True = damage the next DATA
        self.last_server_time = 0

    # returns the next sequence number of the server
    def next_seq(self):
        self.seq += 1
        return self.seq

    # SOURCE column in the log, for example: TESTER:ThermoNode:T-01
    def source(self):
        return f"TESTER:{self.TYPE_NAME}:{self.sensor_id}"

    # Random values for all parameters of this sensor
    def generate_values(self):
        values = {}
        for param in self.PARAMS:
            values[param.name] = param.random_value()
        return values

# Temperature sensor: temperature, humidity, dew point, pressure
class ThermoNode(Sensor):
    TYPE_NAME = "ThermoNode"
    ID_PREFIX = "T"
    PARAMS = make_params("ThermoNode")

# Wind sensor: speed, gust, direction, turbulence
class WindSense(Sensor):
    TYPE_NAME = "WindSense"
    ID_PREFIX = "W"
    PARAMS = make_params("WindSense")

# Rain sensor: rainfall, soil moisture, flood risk, rain duration
class RainDetect(Sensor):
    TYPE_NAME = "RainDetect"
    ID_PREFIX = "R"
    PARAMS = make_params("RainDetect")

# Air sensor: CO2, ozone, air quality index
class AirQuality(Sensor):
    TYPE_NAME = "AirQuality"
    ID_PREFIX = "A"
    PARAMS = make_params("AirQuality")

# DATA waiting for ACK
class PendingMessage:
    def __init__(self, seq, data, text):
        self.seq = seq
        self.data = data  # bytes to send again
        self.text = text  # same message as JSON, only for the log
        self.send_count = 1
        self.sent_time = time.time()

# builds the messages that the tester sends (crc is added later, when sending)
class MessageBuilder:

    # REGISTER: no token yet, server needs the sensor type
    @staticmethod
    def register(sensor, seq):
        return {
            "type": "REGISTER",
            "seq": seq,
            "sensor_id": sensor.sensor_id,
            "sensor_type": sensor.TYPE_NAME,
        }

    # DATA: header fields + measured values
    @staticmethod
    def data(sensor, seq, values):
        message = {
            "type": "DATA",
            "seq": seq,
            "sensor_id": sensor.sensor_id,
            "token": sensor.token,
        }
        message.update(values)
        return message

    # ACK: answer to KEEPALIVE (ack_for = seq of the KEEPALIVE)
    @staticmethod
    def ack(sensor, seq, ack_for):
        return {
            "type": "ACK",
            "seq": seq,
            "sensor_id": sensor.sensor_id,
            "token": sensor.token,
            "ack_for": ack_for,
        }

# main tester: socket, receive and timer threads, all emulated sensors
class Tester:
    def __init__(self, server_ip, server_port, tester_port, logger):
        self.logger = logger
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) # (IPv4, UDP)
        try:
            self.sock.bind(("0.0.0.0", tester_port))
        except OSError:
            self.sock.close()
            raise
        self.sock.settimeout(SOCKET_TIMEOUT) # recvfrom() waits max 1 s, so receive_loop can check self.running and stop
        self.port = self.sock.getsockname()[1] # get port
        self.server_address = (server_ip, server_port)
        self.sensors = {}
        self.lock = threading.Lock()
        self.running = False
        self.receive_thread = None
        self.timer_thread = None  # timer thread: DATA every 10 s, resend, session timer

    def start(self):
        self.running = True
        self.receive_thread = threading.Thread(target=self.receive_loop, daemon=True)
        self.receive_thread.start()
        self.timer_thread = threading.Thread(target=self.timer_loop, daemon=True)
        self.timer_thread.start()

    # timer thread: timeouts, retransmissions, DATA every 10 s
    def timer_loop(self):
        while self.running:
            with self.lock:
                now = time.time()  # one fixed time for all sensors in this pass
                for sensor in self.sensors.values():
                    # 30 s without any message from the server: end the session
                    if sensor.token and now - sensor.last_server_time >= SESSION_TIMEOUT:
                        self.end_session(sensor, f"no message from the server for {SESSION_TIMEOUT} s")
                    # no ACK for 3 s: send again or drop
                    self.check_pending(sensor, now)
                    # only one DATA at a time, and only with a token
                    if sensor.pending is not None or not sensor.token:
                        continue
                    # user values first (UAT 2), sent only once
                    if sensor.custom_values is not None:
                        self.send_data(sensor, sensor.custom_values)
                        sensor.custom_values = None
                    # automatic DATA every 10 s
                    elif sensor.sending_enabled and now >= sensor.next_data_time:
                        self.send_data(sensor, sensor.generate_values())
                        sensor.next_data_time = now + DATA_INTERVAL
            time.sleep(TIMER_STEP) # outside the lock

    # receive thread (waiting for packets)
    def receive_loop(self):
        while self.running:
            try:
                data = self.receive()
            except socket.timeout:
                continue
            except ConnectionError:
                continue
            with self.lock:
                self.handle(data)

    # sends bytes (sendto); on error writes ERROR to log, no crash
    def send(self, data):
        try:
            self.sock.sendto(data, self.server_address)
        except OSError as error:
            self.logger.system("ERROR", SOURCE, f"Cannot send to the server: {error}")

    # one packet: raw bytes
    def receive(self):
        data, address = self.sock.recvfrom(BUFFER_SIZE)
        return data

    # dict => bytes (binary codec), sends and logs as JSON; returns bytes (kept for resending)
    def send_message(self, message, source):
        data = Codec.encode(message)
        self.send(data)
        self.logger.message("INFO", source, f"Sent: {json.dumps(message)}")
        return data

    # registers the sensor: resets its state and sends REGISTER
    def register(self, sensor):
        with self.lock:
            self.sensors[sensor.sensor_id] = sensor
            sensor.seq = 0
            sensor.token = None
            sensor.pending = None
            sensor.custom_values = None
            sensor.corrupt_next = False
            message = MessageBuilder.register(sensor, sensor.next_seq())
            sensor.register_seq = message["seq"]
            self.send_message(message, sensor.source())

    # sends one DATA; can corrupt it after the CRC (UAT 3)
    def send_data(self, sensor, values):
        message = MessageBuilder.data(sensor, sensor.next_seq(), values)
        source = sensor.source()

        # normal DATA
        if not sensor.corrupt_next:
            data = self.send_message(message, source)
            sensor.pending = PendingMessage(message["seq"], data, json.dumps(message))
            return

        # corrupted DATA (only once)
        sensor.corrupt_next = False
        data = Codec.encode(message)  # correct bytes, with the CRC of the correct data
        wrong = bytearray(data)  # bytearray = bytes that can be changed
        wrong[CORRUPT_BYTE] = (wrong[CORRUPT_BYTE] + 1) % 256  # change one byte of the values after the CRC
        wrong = bytes(wrong)
        self.send(wrong)  # server will see a wrong crc
        self.logger.message("NOTICE", source, f"Sent corrupted DATA (byte {CORRUPT_BYTE} changed after CRC): {json.dumps(Codec.decode(wrong))}")
        sensor.pending = PendingMessage(message["seq"], data, json.dumps(message))  # resend the correct one

    # answer to RETRANSMIT: send the waiting DATA again
    def resend_requested(self, sensor, retransmit_seq):
        pending = sensor.pending
        source = sensor.source()
        # resend only the DATA that still waits for ACK
        if pending is None or pending.seq != retransmit_seq:
            self.logger.system("DEBUG", source, f"RETRANSMIT for unknown DATA {retransmit_seq}, ignored")
            return
        # max 3 sends in total (timer + RETRANSMIT)
        if pending.send_count >= MAX_SENDS:
            self.logger.system("WARNING", source, f"RETRANSMIT for DATA {pending.seq}, but it was sent {MAX_SENDS} times")
            return
        pending.send_count += 1
        pending.sent_time = time.time()
        self.send(pending.data)
        self.logger.message("WARNING", source, f"Retransmission on request {pending.send_count}/{MAX_SENDS}: {pending.text}")

    # forgets the token, the sensor stops sending
    def end_session(self, sensor, reason):
        sensor.token = None
        sensor.sending_enabled = False
        sensor.pending = None
        sensor.custom_values = None
        sensor.corrupt_next = False
        self.logger.system("WARNING", sensor.source(), f"Session ended: {reason}")

    # no ACK in 3 s: send again, after 3 sends drop
    def check_pending(self, sensor, now):
        pending = sensor.pending
        # nothing waits for ACK, or 3 s did not pass yet
        if pending is None or now - pending.sent_time < RESPONSE_TIMEOUT:
            return
        source = sensor.source()
        # already sent 3 times: drop it
        if pending.send_count >= MAX_SENDS:
            self.logger.system("WARNING", source, f"DATA {pending.seq} dropped, no ACK after {MAX_SENDS} sends")
            sensor.pending = None
            return
        pending.send_count += 1
        pending.sent_time = now  # wait 3 s again
        self.send(pending.data)
        self.logger.message("WARNING", source, f"Retransmission {pending.send_count}/{MAX_SENDS}: {pending.text}")

    # bytes -> dict, checks CRC, then reacts to the type of the server's answer
    def handle(self, data):
        try:
            answer = Codec.decode(data)
        except ValueError as error:
            self.logger.system("ERROR", SOURCE, f"Invalid message from the server ({error}): {data.hex(' ')}")
            return
        text = json.dumps(answer)  # readable form for the log
        # corrupted answer: ignore (our timer will resend DATA if needed)
        if not Codec.crc_ok(data):
            self.logger.system("WARNING", SOURCE, f"Integrity check failed (CRC), ignored: {text}")
            return

        # one socket for all sensors: find the sensor by sensor_id
        sensor = self.sensors.get(answer.get("sensor_id"))
        if sensor is None:
            self.logger.system("WARNING", SOURCE, f"Answer for unknown sensor: {text}")
            return
        source = sensor.source()
        self.logger.message("INFO", source, f"Received: {text}")
        if sensor.token:
            sensor.last_server_time = time.time()

        # ACK to REGISTER: take the token, start automatic DATA
        if answer.get("type") == "ACK" and answer.get("ack_for") == sensor.register_seq:
            sensor.token = answer.get("token")
            sensor.sending_enabled = True
            sensor.next_data_time = 0
            sensor.last_server_time = time.time()
            self.logger.system("INFO", source, f"Registered, token {sensor.token}")
        # ACK to DATA: the DATA is confirmed
        elif answer.get("type") == "ACK":
            if sensor.pending is not None and answer.get("ack_for") == sensor.pending.seq:
                sensor.pending = None
                self.logger.system("INFO", source, f"DATA {answer.get('ack_for')} acknowledged")
            else:
                self.logger.system("DEBUG", source, f"Late or unknown ACK for {answer.get('ack_for')}, ignored")
        # KEEPALIVE: answer ACK (I am alive xd)
        elif answer.get("type") == "KEEPALIVE":
            if sensor.token and answer.get("token") == sensor.token:
                reply = MessageBuilder.ack(sensor, sensor.next_seq(), answer.get("seq"))
                self.send_message(reply, source)
            else:
                self.logger.system("DEBUG", source, "KEEPALIVE ignored, the sensor has no session")
        # RETRANSMIT: send the corrupted DATA again
        elif answer.get("type") == "RETRANSMIT":
            self.logger.system("WARNING", source, f"Server asks to resend DATA {answer.get('retransmit_seq')}")
            self.resend_requested(sensor, answer.get("retransmit_seq"))
        # REJECT: end the session
        elif answer.get("type") == "REJECT":
            self.end_session(sensor, f"rejected, reason {answer.get('reason')}")
        else:
            self.logger.system("WARNING", source, "Unexpected answer")

    # changes the server address; old tokens are not valid on a new server
    def set_server(self, server_ip, server_port):
        with self.lock:
            self.server_address = (server_ip, server_port)
            for sensor in self.sensors.values():
                if sensor.token:
                    self.end_session(sensor, "server changed")
        self.logger.system("INFO", SOURCE, f"Server changed to {server_ip}:{server_port}, sensors must register again")

    # stops both threads, waits for them, then closes the socket
    def quit(self):
        self.running = False
        if self.receive_thread is not None:
            self.receive_thread.join()
        if self.timer_thread is not None:
            self.timer_thread.join()
        self.sock.close()
        self.logger.system("INFO", SOURCE, "Tester closed")

class AddressInput:
    @staticmethod
    def ask_ip(prompt, default):
        while True:
            text = input(f"{prompt} [{default}]: ").strip()
            if text == "":
                return default
            try:
                ipaddress.IPv4Address(text)
                return text
            except ValueError:
                print("Invalid IPv4 address, example: 192.168.1.10")

    @staticmethod
    def ask_port(prompt, default, minimum=1):
        while True:
            text = input(f"{prompt} [{default}]: ").strip()
            if text == "":
                return default
            try:
                port = int(text)
            except ValueError:
                print("Port must be an integer")
                continue
            if minimum <= port <= 65535:
                return port
            print(f"Port must be from {minimum} to 65535")


class TesterMenu:
    SENSOR_CLASSES = {"1": ThermoNode, "2": WindSense, "3": RainDetect, "4": AirQuality}

    def __init__(self, tester, logger):
        self.tester = tester
        self.logger = logger

    def print_menu(self):
        print()
        print("(1) - register default sensors (T-01, W-01, R-01, A-01)")
        print("(2) - add sensor")
        print("(3) - show sensors")
        print("(4) - DATA sending on/off for a sensor")
        print("(5) - console logs on/off")
        print("(6) - change server IP and port")
        print("(7) - send custom DATA values")
        print("(8) - corrupt the next DATA of a sensor")
        print("(9) - end the session of a sensor")
        print("(0) - exit")
        print("(m) - show this menu")

    def run(self):
        self.print_menu()
        while True:
            choice = input("Choice (m - menu): ").strip()
            if choice in ("m", ""):
                self.print_menu()
            elif choice == "1":
                self.register_default()
            elif choice == "2":
                self.add_sensor()
            elif choice == "3":
                self.show_sensors()
            elif choice == "4":
                self.toggle_data()
            elif choice == "5":
                self.toggle_console()
            elif choice == "6":
                self.change_server()
            elif choice == "7":
                self.send_custom()
            elif choice == "8":
                self.corrupt_next()
            elif choice == "9":
                self.end_session()
            elif choice == "0":
                break
            else:
                print("Unknown choice")

    # UAT 1: registers one sensor of each type
    def register_default(self):
        for sensor in [ThermoNode(1), WindSense(1), RainDetect(1), AirQuality(1)]:
            self.add(sensor)

    # registers a sensor (or a known one again), not twice with a token
    def add(self, sensor):
        existing = self.tester.sensors.get(sensor.sensor_id)
        if existing is not None:
            if existing.token:
                print(f"Sensor {sensor.sensor_id} is already registered")
                return
            sensor = existing
        self.tester.register(sensor)
        print(f"{sensor.sensor_id}: registration sent")

    # P10: adds a sensor of any type and number (example: second ThermoNode T-02)
    def add_sensor(self):
        print("1 - ThermoNode, 2 - WindSense, 3 - RainDetect, 4 - AirQuality")
        sensor_class = self.SENSOR_CLASSES.get(input("Type: ").strip())
        if sensor_class is None:
            print("Unknown type")
            return
        try:
            number = int(input("Number (1-99): "))
        except ValueError:
            print("Number must be an integer")
            return
        if not 1 <= number <= 99:
            print("Number must be from 1 to 99")
            return
        self.add(sensor_class(number))

    # prints all sensors: ID, type, token, DATA on/off
    def show_sensors(self):
        with self.tester.lock:
            sensors = list(self.tester.sensors.values())
        if not sensors:
            print("No sensors")
        for sensor in sensors:
            status = f"token {sensor.token}" if sensor.token else "not registered"
            data = "DATA on" if sensor.sending_enabled else "DATA off"
            print(f"{sensor.sensor_id}  {sensor.TYPE_NAME}  {status}  {data}")

    # asks for a sensor ID and returns the sensor (or None)
    def choose_sensor(self):
        sensor_id = input("Sensor ID (e.g. T-01): ").strip().upper()
        sensor = self.tester.sensors.get(sensor_id)
        if sensor is None:
            print(f"No sensor {sensor_id}")
        return sensor

    # UAT 4a: automatic DATA on/off (off = sensor goes IDLE on the server)
    def toggle_data(self):
        sensor = self.choose_sensor()
        if sensor is None:
            return
        with self.tester.lock:
            sensor.sending_enabled = not sensor.sending_enabled
            sensor.next_data_time = 0
        state = "on" if sensor.sending_enabled else "off"
        self.logger.system("INFO", sensor.source(), f"DATA sending {state}")
        print(f"{sensor.sensor_id}: DATA sending {state}")

    # UAT 4b: forgets the token, so the server stops getting answers
    def end_session(self):
        sensor = self.choose_sensor()
        if sensor is None:
            return
        if not sensor.token:
            print(f"{sensor.sensor_id} is not registered")
            return
        with self.tester.lock:
            self.tester.end_session(sensor, "ended by the user")
        print(f"{sensor.sensor_id}: session ended, register it again with 1 or 2")

    # UAT 3: the next DATA of the sensor will be corrupted
    def corrupt_next(self):
        sensor = self.choose_sensor()
        if sensor is None:
            return
        if not sensor.token:
            print(f"{sensor.sensor_id} is not registered")
            return
        with self.tester.lock:
            sensor.corrupt_next = True
        self.logger.system("NOTICE", sensor.source(), "Next DATA will be corrupted")
        print(f"{sensor.sensor_id}: next DATA will be corrupted")

    # UAT 2: asks for custom values, the timer thread sends them as one DATA
    def send_custom(self):
        sensor = self.choose_sensor()
        if sensor is None:
            return
        if not sensor.token:
            print(f"{sensor.sensor_id} is not registered")
            return
        values = {}
        for param in sensor.PARAMS:
            values[param.name] = self.ask_value(param)
        with self.tester.lock:
            sensor.custom_values = values
        self.logger.system("INFO", sensor.source(), f"Custom DATA queued: {json.dumps(values)}")
        print(f"{sensor.sensor_id}: custom DATA will be sent")

    @staticmethod
    def ask_value(param):
        while True:
            text = input(f"{param.name} ({param.minimum} .. {param.maximum}): ").strip()
            try:
                return param.parse(text)
            except ValueError as error:
                print(f"Invalid value, {error}")

    # P13: changes server IP and port, sensors must register again
    def change_server(self):
        server_ip, server_port = self.tester.server_address
        server_ip = AddressInput.ask_ip("Server IP", server_ip)
        server_port = AddressInput.ask_port("Server port", server_port)
        self.tester.set_server(server_ip, server_port)
        print(f"Sending to server {server_ip}:{server_port}, register the sensors again (1 or 2)")

    # P15: console logs on/off (the log file is always written)
    def toggle_console(self):
        self.logger.console = not self.logger.console
        print(f"Console logs: {'on' if self.logger.console else 'off'}")


# Asks again if the port is busy
def create_tester(logger):
    server_ip = AddressInput.ask_ip("Server IP", SERVER_IP)
    server_port = AddressInput.ask_port("Server port", SERVER_PORT)
    while True:
        tester_port = AddressInput.ask_port("Tester port (0 = automatic)", TESTER_PORT, minimum=0)
        try:
            tester = Tester(server_ip, server_port, tester_port, logger)
        except OSError as error:
            logger.system("ERROR", SOURCE, f"Cannot bind port {tester_port}: {error}")
            print(f"Cannot use port {tester_port} ({error.strerror}), try another port")
            continue
        logger.system("INFO", SOURCE, f"Tester on port {tester.port}, server {server_ip}:{server_port}")
        print(f"Tester on port {tester.port}, sending to server {server_ip}:{server_port}")
        return tester


if __name__ == "__main__":
    logger = Logger(LOG_FILE)
    tester = None
    try:
        tester = create_tester(logger)
        tester.start()
        TesterMenu(tester, logger).run()
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        if tester is not None:
            tester.quit()
